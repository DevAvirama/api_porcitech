import asyncio
import base64
import ipaddress
import logging
import os
import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import cv2
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, desc, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.idempotency import lock_id_local
from app.api.deps import (
    get_current_user,
    get_db,
    get_usuario_stream,
    require_roles,
)
from app.core.security import STREAM_TICKET_TTL_SECONDS, create_stream_ticket
from app.models.animal import Animal
from app.models.corral import Corral
from app.models.pesaje import RegistroPeso
from app.models.user import Usuario
from app.schemas.pesaje import (
    CalibracionArUcoResponse,
    CalibracionEstadoResponse,
    DahuaLiveStatusResponse,
    DahuaStreamConfigRequest,
    GMDDiariaItem,
    PesajeCamaraRTSPRequest,
    PesajeCapturaEnVivoRequest,
    PesajeDeleteResponse,
    PesajeManualCreate,
    PesajeResponse,
    PesajeVisionResponse,
)
from app.vision.pipeline import (
    DEFAULT_MARKER_SIZE_CM,
    DEFAULT_PIXELS_PER_CM_AT_1280,
    PESO_MAXIMO_FISIOLOGICO_KG,
    cargar_calibracion_persistente,
    decodificar_bytes_imagen_sync,
    detectar_marcador_aruco,
    ejecutar_inferencia_morfometrica_sync,
    guardar_calibracion_persistente,
)
from app.vision.rtsp_client import capturar_fotograma_v380_sync
from app.vision.dahua_stream import dahua_stream_manager

logger = logging.getLogger(__name__)

router = APIRouter()

# RBAC de mutaciones sensibles de visión (S3/A-02)
SOLO_ADMIN = require_roles(["administrador"])
ADMIN_O_VETERINARIO = require_roles(["administrador", "veterinario"])

# Solo /stream/live: se registra sin la dependencia global de api.py porque el <img> del
# MJPEG no envía cabeceras; se autentica con `get_usuario_stream` (ticket o Bearer). [S5]
router_stream = APIRouter()


# ---------------------------------------------------------------------------
# Utilidades internas de visión artificial
# ---------------------------------------------------------------------------
def _obtener_modelo(request: Request) -> Any:
    model = getattr(request.app.state, "model", None) or getattr(request.app.state, "yolo_model", None)
    if model is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="El servicio de estimación visual de peso no está disponible en este momento.",
        )
    return model


async def _persistir_pesaje_vision(
    db: AsyncSession,
    id_cerdo: uuid.UUID,
    corral_id: Optional[uuid.UUID],
    resultado: Dict[str, Any],
) -> Dict[str, Any]:
    peso = float(resultado["peso_estimado_kg"])
    if peso <= 0 or peso > PESO_MAXIMO_FISIOLOGICO_KG:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Peso estimado fuera de rango fisiológico ({peso} kg). No se persistió. "
                "Revise el factor de calibración pixels_per_cm o la altura de la cámara."
            ),
        )

    animal = await db.get(Animal, id_cerdo)
    if not animal or animal.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No se encontró el animal con ID {id_cerdo}.")

    target_corral_id = corral_id or animal.corral_id
    corral = await db.get(Corral, target_corral_id) if target_corral_id else None
    if not corral or corral.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No se encontró el corral con ID {target_corral_id}.")

    tiempo = datetime.now(timezone.utc)
    nuevo_id = uuid.uuid4()
    ppc_usado = resultado.get("pixels_per_cm_utilizado")
    obs_ia = "Pesaje automático por cámara cenital"
    if ppc_usado:
        obs_ia += f" ({ppc_usado} px/cm)"
    if resultado.get("aruco_detectado"):
        obs_ia += " · Escala calibrada en vivo"

    db.add(
        RegistroPeso(
            tiempo=tiempo,
            id_registro=nuevo_id,
            id_cerdo=id_cerdo,
            corral_id=target_corral_id,
            peso_kg=peso,
            metodo="vision_ai",
            confianza_ia=resultado["confianza"],
            area_cm2=resultado["area_cm2"],
            largo_cm=resultado["largo_cm"],
            ancho_cm=resultado["ancho_cm"],
            bbox=resultado["bbox"],
            observaciones=obs_ia,
            sync_status="synced",
        )
    )
    animal.peso_actual_kg = Decimal(str(round(peso, 2)))
    await db.commit()
    return {"id_registro": nuevo_id, "tiempo": tiempo, "peso_actual_kg": round(peso, 2)}


def _construir_respuesta_vision(
    resultado: Dict[str, Any], fuente: str, persistencia: Optional[Dict[str, Any]]
) -> PesajeVisionResponse:
    algoritmo = resultado.get("algoritmo_peso") or "alomorfico_huxley"
    metodo_cal = resultado.get("metodo_calibracion") or "fabrica_cenital"
    angulo_vista = resultado.get("angulo_vista")
    return PesajeVisionResponse(
        detectado=True,
        fuente=fuente,
        peso_estimado_kg=resultado["peso_estimado_kg"],
        algoritmo_peso=algoritmo,
        peso_huxley_referencia_kg=resultado.get("peso_huxley_referencia_kg"),
        metodo_calibracion=metodo_cal,
        angulo_vista=angulo_vista,
        pixels_per_cm_utilizado=resultado.get("pixels_per_cm_utilizado"),
        aruco_detectado=bool(resultado.get("aruco_detectado", False)),
        aruco_id=resultado.get("aruco_id"),
        confianza=resultado["confianza"],
        area_cm2=resultado["area_cm2"],
        largo_cm=resultado["largo_cm"],
        ancho_cm=resultado["ancho_cm"],
        ancho_toracico_cm=resultado.get("ancho_toracico_cm"),
        bbox=resultado["bbox"],
        imagen_anotada_base64=resultado["imagen_anotada_base64"],
        persistido=persistencia is not None,
        id_registro_persistido=persistencia["id_registro"] if persistencia else None,
        tiempo_registro=persistencia["tiempo"] if persistencia else None,
        peso_actual_kg=persistencia["peso_actual_kg"] if persistencia else None,
        mensaje=f"Detección y estimación de peso exitosa ({angulo_vista or 'cenital'}).",
    )


MAX_IMAGE_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB


def _validate_camera_host(host: str) -> str:
    """Valida que el host/IP de cámara sea válido y no apunte a loopback o metadata cloud."""
    clean = (host or "").strip()
    if not clean or any(c.isspace() or c in "@/?" for c in clean):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dirección de cámara inválida.",
        )
    if clean.lower() == "localhost":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No se permite conectar cámaras a direcciones loopback.",
        )
    try:
        ip_obj = ipaddress.ip_address(clean)
        if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La IP de la cámara apunta a un rango reservado o de enlace local no permitido.",
            )
    except ValueError:
        pass
    return clean


def _validate_rtsp_url(rtsp_url: str) -> str:
    """Valida esquema RTSP/RTSPS y previene SSRF hacia loopback/metadata."""
    parsed = urlparse(rtsp_url)
    if parsed.scheme.lower() not in ("rtsp", "rtsps") or not parsed.hostname:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La URL de la cámara debe usar estrictamente el protocolo rtsp:// o rtsps:// con host válido.",
        )
    _validate_camera_host(parsed.hostname)
    return rtsp_url


def _encode_jpeg_b64(frame: Any, quality: int = 88) -> str:
    _, buffer_jpg = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    return f"data:image/jpeg;base64,{base64.b64encode(buffer_jpg).decode('utf-8')}"


@router.get(
    "/calibracion",
    response_model=CalibracionEstadoResponse,
    summary="Estado de calibración ArUco y motores de IA (HU21)",
    description="Retorna la escala espacial px/cm activa (ArUco persistido o fábrica) y estado de los modelos YOLO y XGBoost.",
)
async def obtener_estado_calibracion(request: Request) -> CalibracionEstadoResponse:
    calib = await asyncio.to_thread(cargar_calibracion_persistente)
    yolo_ok = (getattr(request.app.state, "yolo_model", None) or getattr(request.app.state, "model", None)) is not None
    xgb_ok = getattr(request.app.state, "xgb_model", None) is not None
    if calib:
        return CalibracionEstadoResponse(
            calibrado=True,
            pixels_per_cm_base1280=float(calib.get("pixels_per_cm_base1280", DEFAULT_PIXELS_PER_CM_AT_1280)),
            tamano_marcador_cm=calib.get("tamano_marcador_cm"),
            marcador_id=calib.get("marcador_id"),
            diccionario_aruco=calib.get("diccionario_aruco", "DICT_4X4_100"),
            resolucion_calibracion=calib.get("resolucion_calibracion"),
            fecha_calibracion=calib.get("fecha_calibracion"),
            yolo_activo=yolo_ok,
            xgboost_activo=xgb_ok,
        )
    return CalibracionEstadoResponse(
        calibrado=False,
        pixels_per_cm_base1280=float(DEFAULT_PIXELS_PER_CM_AT_1280),
        yolo_activo=yolo_ok,
        xgboost_activo=xgb_ok,
    )


@router.post(
    "/calibrar-aruco",
    response_model=CalibracionArUcoResponse,
    summary="Calibrar escala métrica cm/px con marcador ArUco (HU21)",
    description="Detecta un marcador ArUco (DICT_4X4_100 / DICT_4X4_50) en una foto cenital, guarda calibracion_camara.json y actualiza el factor px/cm.",
)
async def calibrar_con_aruco(
    file: UploadFile = File(..., description="Fotografía cenital con marcador ArUco visible"),
    tamano_marcador_cm: float = Form(DEFAULT_MARKER_SIZE_CM, gt=1.0, le=100.0),
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(SOLO_ADMIN),
) -> CalibracionArUcoResponse:
    contenido = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
    if not contenido:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El archivo de imagen está vacío.")
    if len(contenido) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="La imagen supera los 15 MB.")

    try:
        frame = await asyncio.to_thread(decodificar_bytes_imagen_sync, contenido)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    resultado = await asyncio.to_thread(detectar_marcador_aruco, frame, tamano_marcador_cm, None, True)
    if resultado is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "No se detectó el patrón de calibración en la imagen. "
                "Verifique iluminación, enfoque y que el patrón esté plano y completo."
            ),
        )

    alto, ancho = frame.shape[:2]
    resolucion_str = f"{ancho}x{alto}"
    datos_guardados = await asyncio.to_thread(
        guardar_calibracion_persistente,
        resultado["pixels_per_cm_base1280"],
        tamano_marcador_cm,
        resultado["marcador_id"],
        resolucion_str,
        resultado["diccionario"],
    )
    await asyncio.to_thread(
        dahua_stream_manager.update_config,
        pixels_per_cm=resultado["pixels_per_cm_base1280"],
    )
    # Auditoría de quién calibra (S3/A-02); V3 llevará el operador al JSON de calibración.
    logger.warning(
        "Calibración ArUco aplicada por usuario=%s (%s, rol=%s): %.3f px/cm, resolución=%s, marcador=%s",
        current_user.id,
        current_user.email,
        current_user.rol,
        resultado["pixels_per_cm_base1280"],
        resolucion_str,
        resultado["marcador_id"],
    )

    img_b64 = await asyncio.to_thread(_encode_jpeg_b64, frame, 88)

    return CalibracionArUcoResponse(
        status="ok",
        mensaje=(
            f"Calibración de cámara exitosa. "
            f"Escala guardada: {resultado['pixels_per_cm_base1280']:.3f} px/cm."
        ),
        pixels_per_cm_base1280=round(resultado["pixels_per_cm_base1280"], 3),
        pixels_per_cm_medido=round(resultado["pixels_per_cm_medido"], 3),
        tamano_marcador_cm=tamano_marcador_cm,
        marcador_id=resultado["marcador_id"],
        diccionario_aruco=resultado["diccionario"],
        resolucion_captura=resolucion_str,
        fecha_calibracion=datos_guardados["fecha_calibracion"],
        imagen_anotada_base64=img_b64,
    )


@router.post(
    "/vision",
    response_model=PesajeVisionResponse,
    summary="Estimar peso desde fotografía (UploadFile)",
    description="Decodifica la imagen en RAM, detecta ArUco para calibración cm/px, segmenta con YOLO y estima el peso con XGBoost/Huxley.",
)
async def estimar_peso_vision(
    request: Request,
    file: UploadFile = File(..., description="Fotografía del cerdo desde cualquier ángulo"),
    id_cerdo: Optional[uuid.UUID] = Form(None),
    corral_id: Optional[uuid.UUID] = Form(None),
    pixels_per_cm: Optional[float] = Form(None),
    tamano_marcador_cm: float = Form(DEFAULT_MARKER_SIZE_CM),
    angulo_vista: str = Form("auto"),
    modo_movil: bool = Form(False),
    persistir: bool = Form(True),
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> PesajeVisionResponse:

    if pixels_per_cm is not None and not (1.0 < pixels_per_cm <= 100.0):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="pixels_per_cm debe estar en (1, 100].")

    model = _obtener_modelo(request)
    xgb_model = getattr(request.app.state, "xgb_model", None)
    contenido = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
    if not contenido:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El archivo de imagen está vacío.")
    if len(contenido) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="La imagen supera el tamaño máximo permitido (15 MB).",
        )

    yolo_lock: Optional[asyncio.Lock] = getattr(request.app.state, "yolo_lock", None)
    try:
        img_bgr = await asyncio.to_thread(decodificar_bytes_imagen_sync, contenido)
        if yolo_lock is not None:
            async with yolo_lock:
                resultado = await asyncio.to_thread(
                    ejecutar_inferencia_morfometrica_sync,
                    model,
                    img_bgr,
                    pixels_per_cm,
                    0.45,
                    False,
                    xgb_model,
                    tamano_marcador_cm,
                    angulo_vista,
                    modo_movil,
                )
        else:
            resultado = await asyncio.to_thread(
                ejecutar_inferencia_morfometrica_sync,
                model,
                img_bgr,
                pixels_per_cm,
                0.45,
                False,
                xgb_model,
                tamano_marcador_cm,
                angulo_vista,
                modo_movil,
            )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    persistencia = None
    if persistir and id_cerdo:
        persistencia = await _persistir_pesaje_vision(db, id_cerdo, corral_id, resultado)

    return _construir_respuesta_vision(resultado, "archivo", persistencia)


@router.post(
    "/stream/ticket",
    summary="Emitir ticket de un solo propósito para el MJPEG en vivo",
    description=(
        "Devuelve un JWT `typ=stream_ticket` de 60 s para `GET /stream/live?ticket=...`. "
        "Pedir uno nuevo cada vez que se monta o reconecta el <img>; no sirve en otros endpoints."
    ),
)
async def emitir_stream_ticket(current_user: Usuario = Depends(get_current_user)) -> Dict[str, Any]:
    return {
        "ticket": create_stream_ticket(str(current_user.id)),
        "expira_en_s": STREAM_TICKET_TTL_SECONDS,
    }


@router_stream.get(
    "/stream/live",
    summary="Streaming de video en vivo (MJPEG) desde la cámara Dahua con IA",
    description="Transmite un flujo multipart/x-mixed-replace JPEG en vivo con HUD e inferencia morfométrica en tiempo real.",
)
async def live_stream_dahua(
    request: Request,
    channel: int = Query(1, ge=1, le=2, description="Canal (1=Óptico, 2=Térmico)"),
    subtype: int = Query(0, ge=0, le=1, description="Subtipo (0=Principal 1080P, 1=Substream fluido)"),
    current_user: Usuario = Depends(get_usuario_stream),
):
    # Un GET de lectura no modifica la calibración global (S3/A-02): `pixels_per_cm` ya no se
    # acepta aquí (FastAPI ignora el parámetro si un cliente viejo lo sigue enviando).
    model = getattr(request.app.state, "yolo_model", None) or getattr(request.app.state, "model", None)
    xgb_model = getattr(request.app.state, "xgb_model", None)
    if model and dahua_stream_manager.yolo_model is None:
        yolo_lock = getattr(request.app.state, "yolo_lock", None)
        dahua_stream_manager.set_model(model, yolo_lock, xgb_model)

    await asyncio.to_thread(
        dahua_stream_manager.update_config,
        channel=channel,
        subtype=subtype,
    )

    return StreamingResponse(
        dahua_stream_manager.generate_mjpeg_stream(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "Connection": "close",
        },
    )


@router.get(
    "/stream/status",
    response_model=DahuaLiveStatusResponse,
    summary="Estado de la conexión y métricas en vivo de la cámara Dahua",
    description="Retorna el peso estimado instantáneo, nivel de confianza, dimensiones dorsales y FPS.",
)
async def get_stream_status(
    request: Request,
    current_user: Usuario = Depends(get_current_user),
):
    model = getattr(request.app.state, "yolo_model", None) or getattr(request.app.state, "model", None)
    xgb_model = getattr(request.app.state, "xgb_model", None)
    if model and dahua_stream_manager.yolo_model is None:
        yolo_lock = getattr(request.app.state, "yolo_lock", None)
        dahua_stream_manager.set_model(model, yolo_lock, xgb_model)

    return await asyncio.to_thread(dahua_stream_manager.get_status)


@router.post(
    "/stream/config",
    summary="Actualizar configuración de la cámara Dahua",
)
async def update_stream_config(
    payload: DahuaStreamConfigRequest,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(SOLO_ADMIN),
):
    logger.warning(
        "Configuración de stream Dahua modificada por usuario=%s (%s): canal=%s subtipo=%s ip=%s ppc=%s",
        current_user.id, current_user.email, payload.channel, payload.subtype,
        payload.camera_ip, payload.pixels_per_cm,
    )
    safe_ip = _validate_camera_host(payload.camera_ip) if payload.camera_ip else None
    await asyncio.to_thread(
        dahua_stream_manager.update_config,
        ip=safe_ip,
        port=payload.camera_port,
        user=payload.camera_user,
        password=payload.camera_password,
        channel=payload.channel,
        subtype=payload.subtype,
        pixels_per_cm=payload.pixels_per_cm,
    )
    status_data = await asyncio.to_thread(dahua_stream_manager.get_status)
    return {"message": "Configuración de streaming actualizada", "status": status_data}


@router.post(
    "/capturar-en-vivo",
    response_model=PesajeVisionResponse,
    summary="Capturar y registrar el peso actual desde el video en vivo",
    description="Toma el fotograma del animal encuadrado, calcula el peso final y lo persiste en TimescaleDB.",
)
async def capturar_peso_en_vivo(
    request: Request,
    payload: PesajeCapturaEnVivoRequest,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> PesajeVisionResponse:

    model = _obtener_modelo(request)

    if payload.channel or payload.subtype is not None:
        await asyncio.to_thread(
            dahua_stream_manager.update_config,
            channel=payload.channel,
            subtype=payload.subtype,
        )

    try:
        resultado = await asyncio.to_thread(
            dahua_stream_manager.capture_snapshot,
            model,
            payload.pixels_per_cm,
            payload.validar_bordes,
        )
    except (ConnectionError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    persistencia = None
    if payload.persistir:
        persistencia = await _persistir_pesaje_vision(db, payload.id_cerdo, payload.corral_id, resultado)

    return _construir_respuesta_vision(resultado, "dahua_en_vivo", persistencia)


@router.post(
    "/camara-rtsp",
    response_model=PesajeVisionResponse,
    summary="Capturar y estimar peso desde cámara Dahua TPC-BF (RTSP/TCP)",
    description="Drena el buffer RTSP, captura el fotograma en vivo y ejecuta la inferencia sin bloquear el event loop.",
)
async def estimar_peso_camara_rtsp(
    request: Request,
    payload: PesajeCamaraRTSPRequest,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> PesajeVisionResponse:

    rtsp_url = (payload.rtsp_url or getattr(settings, "DAHUA_RTSP_URL", None) or os.getenv("DAHUA_RTSP_URL") or os.getenv("V380_RTSP_URL") or "").strip()
    if not rtsp_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No se indicó rtsp_url ni está configurada DAHUA_RTSP_URL.",
        )
    _validate_rtsp_url(rtsp_url)

    model = _obtener_modelo(request)
    xgb_model = getattr(request.app.state, "xgb_model", None)
    try:
        frame_bgr = await asyncio.to_thread(capturar_fotograma_v380_sync, rtsp_url)
    except (ConnectionError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))

    yolo_lock: Optional[asyncio.Lock] = getattr(request.app.state, "yolo_lock", None)
    try:
        if yolo_lock is not None:
            async with yolo_lock:
                resultado = await asyncio.to_thread(
                    ejecutar_inferencia_morfometrica_sync,
                    model,
                    frame_bgr,
                    payload.pixels_per_cm,
                    0.45,
                    payload.validar_bordes,
                    xgb_model,
                    payload.tamano_marcador_cm,
                )
        else:
            resultado = await asyncio.to_thread(
                ejecutar_inferencia_morfometrica_sync,
                model,
                frame_bgr,
                payload.pixels_per_cm,
                0.45,
                payload.validar_bordes,
                xgb_model,
                payload.tamano_marcador_cm,
            )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    persistencia = None
    if payload.persistir:
        persistencia = await _persistir_pesaje_vision(db, payload.id_cerdo, payload.corral_id, resultado)

    return _construir_respuesta_vision(resultado, "camara_rtsp", persistencia)


@router.delete(
    "/{id_registro}",
    response_model=PesajeDeleteResponse,
    summary="Anular un pesaje anómalo",
    description="Elimina la fila de registro_pesos y recalcula animales.peso_actual_kg con el pesaje restante más reciente.",
)
async def delete_pesaje(
    id_registro: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(ADMIN_O_VETERINARIO),
) -> PesajeDeleteResponse:

    result = await db.execute(select(RegistroPeso).where(RegistroPeso.id_registro == id_registro).limit(1))
    pesaje = result.scalars().first()
    if not pesaje:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No existe el pesaje {id_registro}.")

    id_cerdo = pesaje.id_cerdo
    await db.execute(
        delete(RegistroPeso).where(
            RegistroPeso.id_registro == id_registro,
            RegistroPeso.tiempo == pesaje.tiempo,
        )
    )

    ultimo = await db.execute(
        select(RegistroPeso.peso_kg)
        .where(RegistroPeso.id_cerdo == id_cerdo)
        .order_by(desc(RegistroPeso.tiempo))
        .limit(1)
    )
    peso_restante = ultimo.scalar_one_or_none()
    nuevo_peso = round(float(peso_restante), 2) if peso_restante is not None else 0.00

    animal = await db.get(Animal, id_cerdo)
    if animal:
        animal.peso_actual_kg = Decimal(str(nuevo_peso))

    await db.commit()
    return PesajeDeleteResponse(
        id_registro=id_registro,
        id_cerdo=id_cerdo,
        peso_actual_kg=nuevo_peso,
        mensaje="Pesaje anulado y peso actual recalculado.",
    )


@router.post(
    "/manual",
    response_model=PesajeResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar pesaje manual o por báscula digital",
    description="Inserta una medición física en la hipertabla TimescaleDB registro_pesos y actualiza el peso actual del cerdo.",
)
async def create_pesaje_manual(
    pesaje_in: PesajeManualCreate,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> PesajeResponse:

    if pesaje_in.id_local:
        await lock_id_local(db, pesaje_in.id_local)
        idem_res = await db.execute(
            select(RegistroPeso).where(RegistroPeso.id_local == pesaje_in.id_local).limit(1)
        )
        existing_peso = idem_res.scalar_one_or_none()
        if existing_peso:
            animal_ex = await db.get(Animal, existing_peso.id_cerdo)
            corral_ex = await db.get(Corral, existing_peso.corral_id)
            return PesajeResponse(
                id_registro=existing_peso.id_registro,
                tiempo=existing_peso.tiempo,
                id_cerdo=existing_peso.id_cerdo,
                corral_id=existing_peso.corral_id,
                peso_kg=float(existing_peso.peso_kg),
                metodo=existing_peso.metodo,
                confianza_ia=float(existing_peso.confianza_ia) if existing_peso.confianza_ia is not None else None,
                area_cm2=float(existing_peso.area_cm2) if existing_peso.area_cm2 is not None else None,
                largo_cm=float(existing_peso.largo_cm) if existing_peso.largo_cm is not None else None,
                ancho_cm=float(existing_peso.ancho_cm) if existing_peso.ancho_cm is not None else None,
                bbox=existing_peso.bbox,
                foto_evidencia_url=existing_peso.foto_evidencia_url,
                observaciones=existing_peso.observaciones,
                sync_status=existing_peso.sync_status,
                created_at=existing_peso.created_at,
                cerdo_alias=animal_ex.nombre_alias if animal_ex else None,
                cerdo_arete=animal_ex.codigo_arete if animal_ex else None,
                corral_codigo=corral_ex.codigo if corral_ex else None,
            )

    # 1. Validar existencia del animal
    animal = await db.get(Animal, pesaje_in.id_cerdo)
    if not animal or animal.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró el animal con ID {pesaje_in.id_cerdo}.",
        )

    # 2. Validar existencia del corral
    corral = await db.get(Corral, pesaje_in.corral_id)
    if not corral or corral.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró el corral con ID {pesaje_in.corral_id}.",
        )

    # 3. Formatear y persistir registro en TimescaleDB
    tiempo_pesaje = pesaje_in.tiempo or datetime.now(timezone.utc)
    raw_metodo = (pesaje_in.metodo or "manual").strip().lower()
    if raw_metodo == "ia_vision":
        metodo_val = "vision_ai"
    elif raw_metodo in ("manual", "bascula_digital", "vision_ai"):
        metodo_val = raw_metodo
    else:
        metodo_val = "manual"
    nuevo_id = uuid.uuid4()

    nuevo_registro = RegistroPeso(
        tiempo=tiempo_pesaje,
        id_registro=nuevo_id,
        id_cerdo=pesaje_in.id_cerdo,
        corral_id=pesaje_in.corral_id,
        peso_kg=float(pesaje_in.peso_kg),
        metodo=metodo_val,
        observaciones=pesaje_in.observaciones,
        id_local=pesaje_in.id_local,
        sync_status="synced",
    )
    db.add(nuevo_registro)

    # 4. Actualización en tabla animales
    animal.peso_actual_kg = Decimal(str(round(pesaje_in.peso_kg, 2)))

    await db.commit()

    return PesajeResponse(
        id_registro=nuevo_id,
        tiempo=tiempo_pesaje,
        id_cerdo=pesaje_in.id_cerdo,
        corral_id=pesaje_in.corral_id,
        peso_kg=float(pesaje_in.peso_kg),
        metodo=metodo_val,
        confianza_ia=None,
        area_cm2=None,
        largo_cm=None,
        ancho_cm=None,
        bbox=None,
        foto_evidencia_url=None,
        observaciones=pesaje_in.observaciones,
        sync_status="synced",
        created_at=tiempo_pesaje,
        cerdo_alias=animal.nombre_alias,
        cerdo_arete=animal.codigo_arete,
        corral_codigo=corral.codigo,
    )


@router.get(
    "/animal/{animal_id}",
    response_model=List[PesajeResponse],
    summary="Historial de pesajes de un animal",
    description="Retorna todas las mediciones registradas en la serie temporal para un cerdo, ordenadas cronológicamente de la más reciente a la más antigua.",
)
async def get_pesajes_by_animal(
    animal_id: uuid.UUID,
    limit: Optional[int] = Query(100, ge=1, le=500, description="Número máximo de registros a retornar"),
    offset: int = Query(0, ge=0, description="Desplazamiento para paginación"),
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> List[PesajeResponse]:
    animal = await db.get(Animal, animal_id)
    if not animal:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró el animal con ID {animal_id}.",
        )

    query = (
        select(RegistroPeso)
        .options(joinedload(RegistroPeso.corral))
        .where(RegistroPeso.id_cerdo == animal_id)
        .order_by(desc(RegistroPeso.tiempo))
    )

    if isinstance(limit, int):
        query = query.limit(limit)
    if isinstance(offset, int) and offset > 0:
        query = query.offset(offset)

    result = await db.execute(query)
    registros = result.scalars().all()

    response_list: List[PesajeResponse] = []
    for reg in registros:
        response_list.append(
            PesajeResponse(
                id_registro=reg.id_registro,
                tiempo=reg.tiempo,
                id_cerdo=reg.id_cerdo,
                corral_id=reg.corral_id,
                peso_kg=reg.peso_kg,
                metodo=reg.metodo,
                confianza_ia=reg.confianza_ia,
                area_cm2=reg.area_cm2,
                largo_cm=reg.largo_cm,
                ancho_cm=reg.ancho_cm,
                bbox=reg.bbox,
                foto_evidencia_url=reg.foto_evidencia_url,
                observaciones=reg.observaciones,
                sync_status=reg.sync_status,
                created_at=reg.created_at,
                cerdo_alias=animal.nombre_alias,
                cerdo_arete=animal.codigo_arete,
                corral_codigo=reg.corral.codigo if reg.corral else None,
            )
        )

    return response_list


@router.get(
    "/corral/{corral_id}/gmd",
    response_model=List[GMDDiariaItem],
    summary="Serie temporal de GMD por corral",
    description="Consulta la vista continua de TimescaleDB con la evolución diaria de peso y Ganancia Media Diaria, con filtro opcional por período.",
)
async def get_corral_gmd(
    corral_id: uuid.UUID,
    limite: int = Query(30, ge=1, le=365, description="Número máximo de días a consultar"),
    fecha_inicio: Optional[date] = Query(None, description="Fecha inicial del período (YYYY-MM-DD)"),
    fecha_fin: Optional[date] = Query(None, description="Fecha final del período (YYYY-MM-DD)"),
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> List[GMDDiariaItem]:
    start_dt = datetime.combine(fecha_inicio, time.min, tzinfo=timezone.utc) if fecha_inicio else None
    end_dt = (
        datetime.combine(fecha_fin, time.min, tzinfo=timezone.utc) + timedelta(days=1)
        if fecha_fin
        else None
    )

    params: Dict[str, Any] = {
        "corral_id": str(corral_id),
        "limite": limite,
    }
    date_filters = []
    if start_dt is not None:
        date_filters.append("fecha >= :start_dt")
        params["start_dt"] = start_dt
    if end_dt is not None:
        date_filters.append("fecha < :end_dt")
        params["end_dt"] = end_dt

    extra_where_and = (" AND " + " AND ".join(date_filters)) if date_filters else ""
    fallback_where = ("WHERE " + " AND ".join(date_filters)) if date_filters else ""

    # 1. Consulta primaria sobre la vista continua de TimescaleDB
    query = text(
        f"""
        SELECT fecha, corral_id, total_pesajes, peso_promedio_kg, peso_minimo_kg, peso_maximo_kg, gmd_kg, variacion_porcentual
        FROM vista_gmd_diaria_corral
        WHERE corral_id = :corral_id{extra_where_and}
        ORDER BY fecha DESC
        LIMIT :limite;
        """
    )
    result = await db.execute(query, params)
    rows = result.mappings().all()

    # 2. Si la vista analítica no tiene datos aún (por ventana de agregación), fallback dinámico sobre registro_pesos
    if not rows:
        fallback_query = text(
            f"""
            WITH diarios AS (
                SELECT 
                    date_trunc('day', tiempo) AS fecha,
                    corral_id,
                    COUNT(*)::bigint AS total_pesajes,
                    ROUND(AVG(peso_kg)::numeric, 3) AS peso_promedio_kg,
                    ROUND(MIN(peso_kg)::numeric, 2) AS peso_minimo_kg,
                    ROUND(MAX(peso_kg)::numeric, 2) AS peso_maximo_kg
                FROM registro_pesos
                WHERE corral_id = :corral_id
                GROUP BY date_trunc('day', tiempo), corral_id
            ),
            con_gmd AS (
                SELECT 
                    fecha,
                    corral_id,
                    total_pesajes,
                    peso_promedio_kg,
                    peso_minimo_kg,
                    peso_maximo_kg,
                    CASE
                        WHEN LAG(peso_promedio_kg) OVER (ORDER BY fecha) IS NOT NULL
                             AND LAG(fecha) OVER (ORDER BY fecha) IS NOT NULL
                             AND EXTRACT(EPOCH FROM (fecha - LAG(fecha) OVER (ORDER BY fecha))) > 0
                        THEN ROUND(
                            ((peso_promedio_kg - LAG(peso_promedio_kg) OVER (ORDER BY fecha))
                            / GREATEST(1::numeric, (EXTRACT(EPOCH FROM (fecha - LAG(fecha) OVER (ORDER BY fecha))) / 86400.0)::numeric))::numeric,
                            3
                        )
                        ELSE NULL
                    END AS gmd_kg,
                    CASE 
                        WHEN LAG(peso_promedio_kg) OVER (ORDER BY fecha) > 0 
                        THEN ROUND(((peso_promedio_kg - LAG(peso_promedio_kg) OVER (ORDER BY fecha)) / LAG(peso_promedio_kg) OVER (ORDER BY fecha) * 100)::numeric, 2)
                        ELSE 0.00
                    END AS variacion_porcentual
                FROM diarios
            )
            SELECT fecha, corral_id, total_pesajes, peso_promedio_kg, peso_minimo_kg, peso_maximo_kg, gmd_kg, variacion_porcentual
            FROM con_gmd
            {fallback_where}
            ORDER BY fecha DESC
            LIMIT :limite;
            """
        )
        fallback_res = await db.execute(fallback_query, params)
        rows = fallback_res.mappings().all()

    return [
        GMDDiariaItem(
            fecha=r["fecha"],
            corral_id=r["corral_id"],
            total_pesajes=int(r["total_pesajes"]),
            peso_promedio_kg=float(r["peso_promedio_kg"]) if r["peso_promedio_kg"] is not None else 0.0,
            peso_minimo_kg=float(r["peso_minimo_kg"]) if r["peso_minimo_kg"] is not None else 0.0,
            peso_maximo_kg=float(r["peso_maximo_kg"]) if r["peso_maximo_kg"] is not None else 0.0,
            gmd_kg=float(r["gmd_kg"]) if r["gmd_kg"] is not None else None,
            variacion_porcentual=float(r["variacion_porcentual"]) if r["variacion_porcentual"] is not None else None,
        )
        for r in rows
    ]
