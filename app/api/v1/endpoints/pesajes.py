import asyncio
import base64
import logging
import os
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, urlparse
import cv2
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic_core import PydanticCustomError
from sqlalchemy import delete, desc, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.errores import ErrorConCodigo
from app.core.fechas import MARGEN_FUTURO_CAPTURA, exigir_zona_horaria, validar_no_futura
from app.core.limites_pesaje import ESTADOS_ANIMAL_INACTIVOS, PESO_MAX_KG, PESO_MIN_KG, peso_en_rango
from app.core.idempotency import lock_id_local
from app.api.deps import (
    get_current_user,
    get_db,
    get_usuario_stream,
    require_roles,
)
from app.core.camaras import CamaraNoPermitida, validar_host_camara, validar_url_rtsp
from app.core.config import settings
from app.core.ia_executor import IANoDisponible, ejecutor_captura, ejecutor_ia
from app.core.security import STREAM_TICKET_TTL_SECONDS, create_stream_ticket
from app.models.animal import Animal
from app.models.corral import Corral
from app.models.pesaje import RegistroPeso, RegistroPesoIdempotencia
from app.models.user import Usuario
from app.services.peso_actual import recalcular_peso_actual
from app.schemas.pesaje import (
    CalibracionArUcoResponse,
    CalibracionEstadoResponse,
    DahuaLiveStatusResponse,
    DahuaStreamConfigRequest,
    GMDDiariaItem,
    LimitesPesajeResponse,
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
    RESOLUCION_NOMINAL_CAMARA_FIJA,
    ImagenDemasiadoGrande,
    RechazoVision,
    normalizar_angulo_vista,
    aspecto_compatible,
    camara_de_calibracion,
    cargar_calibracion_persistente,
    decodificar_bytes_imagen_sync,
    detectar_marcador_aruco,
    ejecutar_inferencia_morfometrica_sync,
    guardar_calibracion_persistente,
    parsear_resolucion,
)
from app.vision.contrato import (
    FUENTE_CAMARA_RTSP,
    FUENTE_DAHUA_EN_VIVO,
    FUENTE_MOVIL_N1,
    FUENTE_WEB_UPLOAD,
    FUENTES_SUBIDA,
    MetadatosInvalidos,
    advertencia_peso,
    camaras_fijas,
    escala_es_medida,
    fuente_por_defecto_subida,
    parsear_metadatos_captura,
    version_modelo,
)
from app.vision.rtsp_client import capturar_fotograma_v380_sync
from app.vision.dahua_stream import CANAL_TERMICO, MENSAJE_CANAL_TERMICO, dahua_stream_manager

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


# ---------------------------------------------------------------------------
# Idempotencia de pesajes por `id_local` (D1). La hipertabla no admite un índice
# único sobre `id_local`, así que la unicidad global vive en la tabla normal
# `registro_pesos_idempotencia` (PK `id_local`), que además marca los anulados.
# ---------------------------------------------------------------------------
MSG_PESAJE_ANULADO = (
    "El pesaje con este id_local fue anulado; el reintento no lo vuelve a registrar."
)


async def _buscar_pesaje_por_id_local(db: AsyncSession, id_local: uuid.UUID) -> Optional[RegistroPeso]:
    """Devuelve el pesaje ya registrado con `id_local`, `None` si es nuevo, o 404 si se anuló."""
    res = await db.execute(
        select(RegistroPesoIdempotencia).where(RegistroPesoIdempotencia.id_local == id_local).limit(1)
    )
    idem = res.scalars().first()
    if idem is None:
        return None
    if idem.anulado_en is None:
        res = await db.execute(
            select(RegistroPeso)
            .where(
                RegistroPeso.tiempo == idem.tiempo,
                RegistroPeso.id_registro == idem.id_registro,
                RegistroPeso.id_cerdo == idem.id_cerdo,
            )
            .limit(1)
        )
        registro = res.scalars().first()
        if registro is not None:
            return registro
    # Anulado (o borrado sin marca antes de la Ola 2): el reintento no lo resucita.
    raise ErrorConCodigo(status.HTTP_404_NOT_FOUND, "pesaje_anulado", MSG_PESAJE_ANULADO)


def _registrar_id_local(db: AsyncSession, id_local: Optional[uuid.UUID], registro: RegistroPeso) -> None:
    if id_local is None:
        return
    db.add(
        RegistroPesoIdempotencia(
            id_local=id_local,
            id_registro=registro.id_registro,
            tiempo=registro.tiempo,
            id_cerdo=registro.id_cerdo,
        )
    )


async def _confirmar_pesaje(
    db: AsyncSession, id_local: Optional[uuid.UUID], id_cerdo: uuid.UUID
) -> Optional[RegistroPeso]:
    """Recalcula `peso_actual_kg` (D4) y confirma la inserción.

    Si otra petición ganó la PK de `id_local`, devuelve su pesaje. El recálculo va dentro
    del `try`: su autoflush es el primer INSERT y puede ser él quien dispare el conflicto.
    """
    try:
        await recalcular_peso_actual(db, id_cerdo)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if id_local is None:
            raise
        existente = await _buscar_pesaje_por_id_local(db, id_local)
        if existente is None:
            raise
        return existente
    return None


# ---------------------------------------------------------------------------
# Reglas comunes de todo pesaje (D7-BE): animal activo, corral, rango de peso.
# ---------------------------------------------------------------------------
async def _resolver_animal_y_corral(
    db: AsyncSession,
    id_cerdo: uuid.UUID,
    corral_id: Optional[uuid.UUID],
    *,
    avisar_discrepancia: bool = True,
) -> Tuple[Animal, Corral]:
    """Animal existente y activo, y el corral donde se registra el pesaje.

    El corral es el del animal en el servidor; si el cliente envía otro se ignora con un
    aviso en el log (decisión F). Solo si el animal no tiene corral se usa el enviado.
    """
    animal = await db.get(Animal, id_cerdo)
    if not animal or animal.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No se encontró el animal con ID {id_cerdo}.")
    if animal.estado in ESTADOS_ANIMAL_INACTIVOS:
        raise ErrorConCodigo(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "animal_inactivo",
            f"El animal {animal.codigo_arete} está en estado '{animal.estado}': no se le registran pesajes.",
        )

    if animal.corral_id is not None:
        if corral_id is not None and corral_id != animal.corral_id and avisar_discrepancia:
            logger.warning(
                "Pesaje del animal %s: corral_id enviado %s distinto del corral del animal %s; se usa el del servidor.",
                id_cerdo,
                corral_id,
                animal.corral_id,
            )
        corral_destino = animal.corral_id
    else:
        corral_destino = corral_id
    if corral_destino is None:
        raise ErrorConCodigo(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "corral_requerido",
            "El animal no tiene corral asignado: envíe corral_id para registrar el pesaje.",
        )

    corral = await db.get(Corral, corral_destino)
    if not corral or corral.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No se encontró el corral con ID {corral_destino}.")
    return animal, corral


def _validar_peso(peso: float, *, estimado: bool = False) -> None:
    if peso_en_rango(peso):
        return
    if estimado:
        detalle = (
            f"Peso estimado fuera de rango fisiológico ({peso} kg; admitido {PESO_MIN_KG}–{PESO_MAX_KG} kg). "
            "Revise el marcador ArUco o la calibración de la cámara."
        )
    else:
        detalle = f"peso_kg debe estar entre {PESO_MIN_KG} y {PESO_MAX_KG} kg (recibido {peso})."
    raise ErrorConCodigo(status.HTTP_422_UNPROCESSABLE_ENTITY, "peso_fuera_de_rango", detalle)


async def _persistir_pesaje_vision(
    db: AsyncSession,
    id_cerdo: uuid.UUID,
    corral_id: Optional[uuid.UUID],
    resultado: Dict[str, Any],
    *,
    id_local: Optional[uuid.UUID] = None,
    tiempo_captura: Optional[datetime] = None,
    captura: Optional[Dict[str, Any]] = None,
) -> Any:
    """Inserta el pesaje de visión. Devuelve un dict, o el `RegistroPeso` previo si es un reintento."""
    if id_local is not None:
        await lock_id_local(db, id_local)
        existente = await _buscar_pesaje_por_id_local(db, id_local)
        if existente is not None:
            return existente

    peso = float(resultado["peso_estimado_kg"])
    _validar_peso(peso, estimado=True)
    # El aviso de corral distinto ya salió en las comprobaciones previas.
    animal, corral = await _resolver_animal_y_corral(db, id_cerdo, corral_id, avisar_discrepancia=False)

    tiempo = tiempo_captura or datetime.now(timezone.utc)
    nuevo_id = uuid.uuid4()
    ppc_usado = resultado.get("pixels_per_cm_utilizado")
    obs_ia = "Pesaje automático por cámara cenital"
    if ppc_usado:
        obs_ia += f" ({ppc_usado} px/cm)"
    if resultado.get("aruco_detectado"):
        obs_ia += " · Escala calibrada en vivo"

    registro = RegistroPeso(
        tiempo=tiempo,
        id_registro=nuevo_id,
        id_cerdo=id_cerdo,
        corral_id=corral.id,
        peso_kg=peso,
        metodo="vision_ai",
        confianza_ia=resultado["confianza"],
        area_cm2=resultado["area_cm2"],
        largo_cm=resultado["largo_cm"],
        ancho_cm=resultado["ancho_cm"],
        bbox=resultado["bbox"],
        observaciones=obs_ia,
        id_local=id_local,
        sync_status="synced",
        **_columnas_d2(resultado, captura or {}),
    )
    db.add(registro)
    _registrar_id_local(db, id_local, registro)
    existente = await _confirmar_pesaje(db, id_local, id_cerdo)
    if existente is not None:
        return existente
    peso_actual = animal.peso_actual_kg
    return {
        "id_registro": nuevo_id,
        "tiempo": tiempo,
        "peso_actual_kg": float(peso_actual) if peso_actual is not None else None,
    }


async def _comprobaciones_previas(
    db: AsyncSession,
    id_local: Optional[uuid.UUID],
    fuente: str,
    *,
    id_cerdo: uuid.UUID,
    corral_id: Optional[uuid.UUID] = None,
    id_pesaje_bascula: Optional[uuid.UUID] = None,
) -> Optional[PesajeVisionResponse]:
    """Todo lo que se resuelve con la BD ANTES de capturar o invocar YOLO (sin candado).

    - `id_local` ya registrado: devuelve la respuesta guardada (`reintento: true`);
      anulado: 404 `pesaje_anulado`.
    - Animal existente y activo (422 `animal_inactivo`) y corral resoluble (D7).
    - `id_pesaje_bascula`: debe ser un pesaje de báscula del mismo animal (422).
    Si sigue adelante, cierra la transacción de lectura para no retenerla durante la
    inferencia; todo se repite (con `lock_id_local`) al persistir.
    """
    reintento = await _reintento_vision(db, id_local, fuente)
    if reintento is not None:
        return reintento
    await _validar_persistencia_vision(db, id_cerdo, corral_id, id_pesaje_bascula)
    return None


async def _reintento_vision(
    db: AsyncSession, id_local: Optional[uuid.UUID], fuente: str
) -> Optional[PesajeVisionResponse]:
    if id_local is not None:
        registro = await _buscar_pesaje_por_id_local(db, id_local)
        if registro is not None:
            return await _respuesta_vision_reintento(db, registro, fuente)
    return None


async def _validar_persistencia_vision(
    db: AsyncSession, id_cerdo: uuid.UUID, corral_id: Optional[uuid.UUID], id_pesaje_bascula: Optional[uuid.UUID]
) -> None:
    await _resolver_animal_y_corral(db, id_cerdo, corral_id)
    if id_pesaje_bascula is not None:
        await _validar_pesaje_bascula(db, id_pesaje_bascula, id_cerdo)
    await db.rollback()


async def _validar_pesaje_bascula(
    db: AsyncSession, id_pesaje_bascula: uuid.UUID, id_cerdo: Optional[uuid.UUID]
) -> None:
    """`id_pesaje_bascula` no puede ser FK (PK compuesta de la hipertabla): se valida aquí."""
    res = await db.execute(
        select(RegistroPeso)
        .where(RegistroPeso.id_registro == id_pesaje_bascula, RegistroPeso.id_cerdo == id_cerdo)
        .limit(1)
    )
    referencia = res.scalars().first()
    if referencia is None or referencia.metodo not in ("manual", "bascula_digital"):
        raise ErrorConCodigo(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "pesaje_bascula_invalido",
            "id_pesaje_bascula debe ser un pesaje manual o de báscula del mismo animal.",
        )


def _metadatos_resultado(resultado: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "algoritmo_peso": resultado.get("algoritmo_peso") or "alomorfico_huxley",
        "metodo_calibracion": resultado.get("metodo_calibracion") or "fabrica_cenital",
        "angulo_vista": resultado.get("angulo_vista"),
        "incertidumbre_kg": resultado.get("incertidumbre_kg"),
    }


def _columnas_d2(resultado: Dict[str, Any], captura: Dict[str, Any]) -> Dict[str, Any]:
    """Columnas de D2 que se llenan en todo pesaje `vision_ai` nuevo."""
    return {
        **_metadatos_resultado(resultado),
        "fuente_captura": captura.get("fuente_captura"),
        "inclinacion_deg": captura.get("inclinacion_deg"),
        "id_pesaje_bascula": captura.get("id_pesaje_bascula"),
        "metadatos_captura": captura.get("metadatos_captura"),
        "version_modelo": captura.get("version_modelo"),
    }


def _captura(request: Request, resultado: Dict[str, Any], fuente_captura: str, **extra: Any) -> Dict[str, Any]:
    algoritmo = _metadatos_resultado(resultado)["algoritmo_peso"]
    huellas = getattr(request.app.state, "huellas_modelo", None)
    return {"fuente_captura": fuente_captura, "version_modelo": version_modelo(huellas, algoritmo), **extra}


async def _respuesta_vision_reintento(db: AsyncSession, registro: RegistroPeso, fuente: str) -> PesajeVisionResponse:
    animal = await db.get(Animal, registro.id_cerdo)
    peso_actual = animal.peso_actual_kg if animal is not None else None
    return PesajeVisionResponse(
        detectado=True,
        fuente=fuente,
        peso_estimado_kg=float(registro.peso_kg),
        algoritmo_peso=registro.algoritmo_peso,
        metodo_calibracion=registro.metodo_calibracion or "no_registrado",
        angulo_vista=registro.angulo_vista,
        confianza=float(registro.confianza_ia or 0.0),
        area_cm2=float(registro.area_cm2 or 0.0),
        largo_cm=float(registro.largo_cm or 0.0),
        ancho_cm=float(registro.ancho_cm or 0.0),
        bbox=registro.bbox,
        imagen_anotada_base64=None,
        persistido=True,
        id_registro_persistido=registro.id_registro,
        tiempo_registro=registro.tiempo,
        peso_actual_kg=float(peso_actual) if peso_actual is not None else None,
        fuente_captura=registro.fuente_captura,
        escala_medida=escala_es_medida(registro.metodo_calibracion, registro.fuente_captura),
        incertidumbre_kg=registro.incertidumbre_kg,
        version_modelo=registro.version_modelo,
        advertencia=advertencia_peso(registro.algoritmo_peso),
        reintento=True,
        mensaje="Pesaje ya registrado con este id_local; no se repitió la inferencia.",
    )


async def _responder_vision(
    db: AsyncSession, resultado: Dict[str, Any], fuente: str, persistencia: Any, captura: Dict[str, Any]
) -> PesajeVisionResponse:
    if isinstance(persistencia, RegistroPeso):  # otra petición con el mismo id_local ganó la carrera
        return await _respuesta_vision_reintento(db, persistencia, fuente)
    return _construir_respuesta_vision(resultado, fuente, persistencia, captura)


def _construir_respuesta_vision(
    resultado: Dict[str, Any],
    fuente: str,
    persistencia: Optional[Dict[str, Any]],
    captura: Optional[Dict[str, Any]] = None,
) -> PesajeVisionResponse:
    captura = captura or {}
    meta = _metadatos_resultado(resultado)
    algoritmo = meta["algoritmo_peso"]
    metodo_cal = meta["metodo_calibracion"]
    angulo_vista = meta["angulo_vista"]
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
        fuente_captura=captura.get("fuente_captura"),
        escala_medida=escala_es_medida(metodo_cal, captura.get("fuente_captura")),
        motivo_rechazo=None,
        incertidumbre_kg=meta["incertidumbre_kg"],
        version_modelo=captura.get("version_modelo"),
        advertencia=advertencia_peso(algoritmo),
        mensaje=f"Detección y estimación de peso exitosa ({angulo_vista or 'cenital'}).",
    )


MAX_IMAGE_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB


async def _leer_y_decodificar_imagen(file: UploadFile) -> Any:
    """Lee la subida con tope de bytes y la decodifica fuera del event loop (S6/A-08).

    400 vacía · 413 >15 MB o >40 MP · 422 si no es JPEG/PNG real (número mágico).
    """
    contenido = await file.read(MAX_IMAGE_UPLOAD_BYTES + 1)
    if not contenido:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El archivo de imagen está vacío.")
    if len(contenido) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="La imagen supera el tamaño máximo permitido (15 MB).",
        )
    try:
        return await asyncio.to_thread(decodificar_bytes_imagen_sync, contenido)
    except ImagenDemasiadoGrande as exc:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


async def _validar_camara(valor: str, *, es_url: bool = False) -> str:
    """Allowlist de cámaras (S4/A-03) con resolución DNS fuera del event loop; 422 si no está."""
    try:
        return await asyncio.to_thread(validar_url_rtsp if es_url else validar_host_camara, valor)
    except CamaraNoPermitida as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


def _con_pausa_en_vivo(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Corre en el hilo de IA con la inferencia del MJPEG en pausa (S7/A-09)."""
    with dahua_stream_manager.pausa_inferencia_en_vivo():
        return func(*args, **kwargs)


async def _inferir(func: Any, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """Inferencia en el executor dedicado con tope de 30 s: 503 + Retry-After si no hay hueco
    o no termina; 422 si la imagen no permite estimar el peso."""
    try:
        return await ejecutor_ia.ejecutar(_con_pausa_en_vivo, func, *args, **kwargs)
    except IANoDisponible as exc:
        raise _http_503(exc)
    except RechazoVision as exc:
        raise _http_rechazo(exc)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


def _canal_de_url_rtsp(url: str) -> Optional[int]:
    """Canal Dahua de una URL `.../cam/realmonitor?channel=N&subtype=M` (None si no lo indica)."""
    valores = parse_qs(urlparse(url).query).get("channel")
    try:
        return int(valores[0]) if valores else None
    except ValueError:
        return None


def _http_rechazo(exc: RechazoVision) -> ErrorConCodigo:
    """422 `{"detail", "codigo", "motivo_rechazo"}` para un rechazo del pipeline (Ola 3)."""
    return ErrorConCodigo(
        status.HTTP_422_UNPROCESSABLE_ENTITY, exc.codigo, str(exc), motivo_rechazo=exc.codigo
    )


def _validar_sin_override_escala(campos: Mapping[str, Any]) -> None:
    if "pixels_per_cm" in campos:
        raise _http_rechazo(RechazoVision(
            "pixels_per_cm_retirado",
            "pixels_per_cm ya no se acepta. Use un marcador ArUco o la calibración de la cámara fija.",
        ))


def _http_503(exc: IANoDisponible) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=str(exc),
        headers={"Retry-After": str(exc.retry_after)},
    )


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
            camara_id=camara_de_calibracion(calib),
            operador=calib.get("operador"),
            origen=calib.get("origen"),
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


def _resolucion_referencia_camara_fija() -> Tuple[int, int]:
    """Aspecto de referencia de la cámara fija: último fotograma leído > calibración vigente > nominal."""
    ultima = getattr(dahua_stream_manager, "ultima_resolucion", None)
    if ultima:
        return tuple(ultima)
    calib = cargar_calibracion_persistente()
    if calib and camara_de_calibracion(calib) == settings.CAMARA_FIJA_ID:
        referencia = parsear_resolucion(calib.get("resolucion_calibracion"))
        if referencia is not None:
            return referencia
    return RESOLUCION_NOMINAL_CAMARA_FIJA


@router.post(
    "/calibrar-aruco",
    response_model=CalibracionArUcoResponse,
    summary="Calibrar la escala cm/px de una cámara fija con marcador ArUco (HU21, V3)",
    description=(
        "Detecta un marcador ArUco (DICT_4X4_100 / DICT_4X4_50) y guarda la calibración de la cámara "
        "fija `camara_id` (por omisión `CAMARA_FIJA_ID`) con su resolución, diccionario, fecha, operador "
        "y origen. Con `desde_camara=true` el servidor toma el fotograma de la propia cámara (recomendado); "
        "una foto subida debe tener la relación de aspecto de la cámara (422 "
        "`calibracion_aspecto_incompatible`). La calibración nunca se aplica a fotos subidas a /vision."
    ),
)
async def calibrar_con_aruco(
    file: Optional[UploadFile] = File(None, description="Foto cenital de la cámara fija con el marcador ArUco visible"),
    tamano_marcador_cm: float = Form(DEFAULT_MARKER_SIZE_CM, gt=1.0, le=100.0),
    camara_id: Optional[str] = Form(None, description="Cámara fija que se calibra (por omisión CAMARA_FIJA_ID)"),
    desde_camara: bool = Form(False, description="true: el servidor captura el fotograma de la cámara fija (sin file)"),
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(SOLO_ADMIN),
) -> CalibracionArUcoResponse:
    camara = (camara_id or "").strip() or settings.CAMARA_FIJA_ID
    if camara not in camaras_fijas():
        raise ErrorConCodigo(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "camara_desconocida",
            f"camara_id debe ser una cámara fija registrada: {', '.join(sorted(camaras_fijas()))}.",
        )

    if desde_camara:
        origen = "camara"
        try:
            # Siempre el stream principal óptico (canal 1, subtipo 0): el substream tiene otra
            # relación de aspecto y su calibración no valdría para las capturas (V3/V10).
            frame = await ejecutor_captura.ejecutar(
                dahua_stream_manager.obtener_fotograma,
                channel=1,
                subtype=0,
                timeout=settings.RTSP_CAPTURA_TIMEOUT_SECONDS,
            )
        except IANoDisponible as exc:
            raise _http_503(exc)
        except (ConnectionError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    else:
        if file is None:
            raise ErrorConCodigo(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "imagen_requerida",
                "Envíe la foto de la cámara fija con el marcador (file) o use desde_camara=true.",
            )
        origen = "subida"
        frame = await _leer_y_decodificar_imagen(file)
        alto_foto, ancho_foto = frame.shape[:2]
        referencia = await asyncio.to_thread(_resolucion_referencia_camara_fija)
        if not aspecto_compatible(ancho_foto, alto_foto, *referencia):
            # V3: una foto de móvil (vertical o 4:3) no puede redefinir la escala de la Dahua.
            raise ErrorConCodigo(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "calibracion_aspecto_incompatible",
                f"La foto ({ancho_foto}x{alto_foto}) no tiene la relación de aspecto de la cámara {camara} "
                f"({referencia[0]}x{referencia[1]}). Calibre con un fotograma de esa cámara o use desde_camara=true.",
            )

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
        camara_id=camara,
        operador=current_user.email,
        origen=origen,
    )
    # V3: ya no se fija una escala global en el gestor; se descarta el override manual para
    # que el HUD y las capturas lean la calibración nueva del archivo.
    # Auditoría de quién calibra (S3/A-02); el operador queda también en el JSON (V3).
    logger.warning(
        "Calibración ArUco aplicada por usuario=%s (%s, rol=%s) a la cámara %s (%s): %.3f px/cm, resolución=%s, marcador=%s",
        current_user.id,
        current_user.email,
        current_user.rol,
        camara,
        origen,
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
        camara_id=camara,
        origen=origen,
    )


@router.post(
    "/vision",
    response_model=PesajeVisionResponse,
    summary="Estimar peso desde fotografía (UploadFile)",
    description=(
        "Decodifica la imagen en RAM, detecta ArUco para calibración cm/px, segmenta con YOLO y estima el peso. "
        "Solo vista cenital (V6); los rechazos responden 422 {detail, codigo, motivo_rechazo}."
    ),
)
async def estimar_peso_vision(
    request: Request,
    file: UploadFile = File(..., description="Fotografía cenital (desde arriba) del cerdo completo"),
    id_cerdo: Optional[uuid.UUID] = Form(None),
    corral_id: Optional[uuid.UUID] = Form(None),
    tamano_marcador_cm: float = Form(DEFAULT_MARKER_SIZE_CM, gt=1.0, le=100.0, description="Lado del marcador ArUco en cm (1, 100]"),
    angulo_vista: str = Form(
        "auto",
        description="Solo vista cenital (V6): 'auto' | 'cenital' | 'superior'; 'lateral' u 'oblicuo' → 422 vista_no_cenital",
    ),
    modo_movil: bool = Form(False),
    marcador_requerido: bool = Form(
        False,
        description="true: la foto incluye el marcador; si no se detecta → 422 marcador_no_detectado (V9)",
    ),
    persistir: bool = Form(True),
    id_local: Optional[uuid.UUID] = Form(None, description="UUID v4 del cliente para idempotencia (D1)"),
    tiempo_captura: Optional[datetime] = Form(
        None,
        description="Hora de la captura en el dispositivo (ISO 8601 con zona horaria obligatoria). "
        "Más de 10 min en el futuro → 422 tiempo_captura_futuro.",
    ),
    fuente_captura: Optional[str] = Form(None, description="'web_upload' | 'movil_n1' (por omisión según modo_movil)"),
    inclinacion_deg: Optional[float] = Form(None, ge=0.0, le=90.0, description="Inclinación del dispositivo (IMU), grados"),
    id_pesaje_bascula: Optional[uuid.UUID] = Form(None, description="Pesaje de báscula del mismo animal al que se enlaza la foto"),
    metadatos_captura: Optional[str] = Form(None, description="Objeto JSON: focal_mm, focal_35mm_eq, ancho_px, alto_px, modelo…"),
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> PesajeVisionResponse:

    va_a_persistir = persistir and id_cerdo is not None
    if va_a_persistir:
        reintento = await _reintento_vision(db, id_local, "archivo")
        if reintento is not None:
            return reintento

    formulario = await request.form()
    if tiempo_captura is not None:
        exigir_zona_horaria(tiempo_captura, "tiempo_captura")
        try:
            validar_no_futura(tiempo_captura, "tiempo_captura")
        except PydanticCustomError as exc:
            raise RequestValidationError([{
                "type": exc.type,
                "loc": ("body", "tiempo_captura"),
                "msg": str(exc),
                "input": formulario.get("tiempo_captura"),
                "ctx": exc.context,
            }]) from exc

    _validar_sin_override_escala(formulario)

    try:
        normalizar_angulo_vista(angulo_vista)  # V6: rechazo inmediato, sin leer la imagen ni invocar YOLO
    except RechazoVision as exc:
        raise _http_rechazo(exc)

    fuente_captura = (fuente_captura or "").strip().lower() or fuente_por_defecto_subida(modo_movil)
    if fuente_captura not in FUENTES_SUBIDA:
        raise ErrorConCodigo(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "fuente_captura_invalida",
            f"fuente_captura debe ser una de: {', '.join(sorted(FUENTES_SUBIDA))}.",
        )
    if va_a_persistir and (
        (fuente_captura == FUENTE_WEB_UPLOAD and not settings.WEB_PESAJE_FOTO_HABILITADO)
        or ((modo_movil or fuente_captura == FUENTE_MOVIL_N1) and not settings.MOVIL_PESAJE_IA_PERSISTIR)
    ):
        codigo = "persistencia_ia_deshabilitada"
        raise ErrorConCodigo(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            codigo,
            "El guardado de estimaciones por IA está deshabilitado para este canal. Use persistir=false para una vista previa.",
            motivo_rechazo=codigo,
        )

    try:
        metadatos = parsear_metadatos_captura(metadatos_captura)
    except MetadatosInvalidos as exc:
        raise ErrorConCodigo(status.HTTP_422_UNPROCESSABLE_ENTITY, "metadatos_captura_invalidos", str(exc))

    if va_a_persistir:
        await _validar_persistencia_vision(db, id_cerdo, corral_id, id_pesaje_bascula)

    model = _obtener_modelo(request)
    xgb_model = getattr(request.app.state, "xgb_model", None)
    img_bgr = await _leer_y_decodificar_imagen(file)
    resultado = await _inferir(
        ejecutar_inferencia_morfometrica_sync,
        model,
        img_bgr,
        xgb_model=xgb_model,
        tamano_marcador_cm=tamano_marcador_cm,
        angulo_vista=angulo_vista,
        marcador_requerido=marcador_requerido,
    )

    captura = _captura(
        request,
        resultado,
        fuente_captura,
        inclinacion_deg=inclinacion_deg,
        id_pesaje_bascula=id_pesaje_bascula,
        metadatos_captura=metadatos,
    )
    persistencia = None
    if va_a_persistir:
        persistencia = await _persistir_pesaje_vision(
            db, id_cerdo, corral_id, resultado, id_local=id_local, tiempo_captura=tiempo_captura, captura=captura
        )

    return await _responder_vision(db, resultado, "archivo", persistencia, captura)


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
        "ticket": create_stream_ticket(str(current_user.id), current_user.password_hash),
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
    _validar_sin_override_escala(request.query_params)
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
    request: Request,
    payload: DahuaStreamConfigRequest,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(SOLO_ADMIN),
):
    _validar_sin_override_escala(await request.json())
    logger.warning(
        "Configuración de stream Dahua modificada por usuario=%s (%s): canal=%s subtipo=%s ip=%s",
        current_user.id, current_user.email, payload.channel, payload.subtype, payload.camera_ip,
    )
    safe_ip = await _validar_camara(payload.camera_ip) if payload.camera_ip else None
    await asyncio.to_thread(
        dahua_stream_manager.update_config,
        ip=safe_ip,
        port=payload.camera_port,
        user=payload.camera_user,
        password=payload.camera_password,
        channel=payload.channel,
        subtype=payload.subtype,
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

    _validar_sin_override_escala(await request.json())
    if payload.channel == CANAL_TERMICO:
        raise _http_rechazo(RechazoVision("canal_termico", MENSAJE_CANAL_TERMICO))

    if payload.persistir:
        previa = await _comprobaciones_previas(
            db, payload.id_local, "dahua_en_vivo", id_cerdo=payload.id_cerdo, corral_id=payload.corral_id
        )
        if previa is not None:
            return previa

    model = _obtener_modelo(request)

    # V10: una captura nunca cambia la configuración del stream en vivo (antes llamaba a
    # update_config y reiniciaba el MJPEG). Si el canal/subtipo pedido no es el del stream,
    # capture_snapshot abre una conexión RTSP puntual. Pausa la inferencia en vivo.
    try:
        resultado = await ejecutor_ia.ejecutar(
            dahua_stream_manager.capture_snapshot,
            model,
            validar_bordes=payload.validar_bordes,
            channel=payload.channel,
            subtype=payload.subtype,
        )
    except IANoDisponible as exc:
        raise _http_503(exc)
    except RechazoVision as exc:
        raise _http_rechazo(exc)
    except (ConnectionError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    captura = _captura(request, resultado, FUENTE_DAHUA_EN_VIVO)
    persistencia = None
    if payload.persistir:
        persistencia = await _persistir_pesaje_vision(
            db, payload.id_cerdo, payload.corral_id, resultado, id_local=payload.id_local, captura=captura
        )

    return await _responder_vision(db, resultado, "dahua_en_vivo", persistencia, captura)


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

    _validar_sin_override_escala(await request.json())
    # S4/A-03: solo la cámara configurada en el servidor (el cliente ya no envía rtsp_url).
    rtsp_url = (settings.DAHUA_RTSP_URL or os.getenv("V380_RTSP_URL") or "").strip()
    if not rtsp_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No está configurada DAHUA_RTSP_URL en el servidor.",
        )
    await _validar_camara(rtsp_url, es_url=True)
    if _canal_de_url_rtsp(rtsp_url) == CANAL_TERMICO:
        raise _http_rechazo(RechazoVision("canal_termico", MENSAJE_CANAL_TERMICO))

    if payload.persistir:
        previa = await _comprobaciones_previas(
            db, payload.id_local, "camara_rtsp", id_cerdo=payload.id_cerdo, corral_id=payload.corral_id
        )
        if previa is not None:
            return previa

    model = _obtener_modelo(request)
    xgb_model = getattr(request.app.state, "xgb_model", None)
    try:
        frame_bgr = await ejecutor_captura.ejecutar(
            capturar_fotograma_v380_sync,
            rtsp_url,
            timeout=settings.RTSP_CAPTURA_TIMEOUT_SECONDS,
        )
    except IANoDisponible as exc:
        raise _http_503(exc)
    except (ConnectionError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))

    resultado = await _inferir(
        ejecutar_inferencia_morfometrica_sync,
        model,
        frame_bgr,
        validar_bordes=payload.validar_bordes,
        xgb_model=xgb_model,
        tamano_marcador_cm=payload.tamano_marcador_cm,
        camara_id=settings.CAMARA_FIJA_ID,
    )

    captura = _captura(request, resultado, FUENTE_CAMARA_RTSP)
    persistencia = None
    if payload.persistir:
        persistencia = await _persistir_pesaje_vision(
            db, payload.id_cerdo, payload.corral_id, resultado, id_local=payload.id_local, captura=captura
        )

    return await _responder_vision(db, resultado, "camara_rtsp", persistencia, captura)


@router.get(
    "/limites",
    response_model=LimitesPesajeResponse,
    summary="Límites de validación de los pesajes",
    description="Rango de peso aceptado y reglas de fecha que aplica el servidor; web y móvil validan con estos valores.",
)
async def obtener_limites_pesaje() -> LimitesPesajeResponse:
    return LimitesPesajeResponse(
        peso_min_kg=PESO_MIN_KG,
        peso_max_kg=PESO_MAX_KG,
        margen_futuro_captura_min=int(MARGEN_FUTURO_CAPTURA.total_seconds() // 60),
        zona_horaria_granja=settings.ZONA_HORARIA_GRANJA,
        web_pesaje_foto_habilitado=settings.WEB_PESAJE_FOTO_HABILITADO,
        movil_pesaje_ia_persistir=settings.MOVIL_PESAJE_IA_PERSISTIR,
    )


@router.delete(
    "/{id_registro}",
    response_model=PesajeDeleteResponse,
    summary="Anular un pesaje anómalo",
    description="Elimina la fila de registro_pesos y recalcula animales.peso_actual_kg con el pesaje restante más reciente (null si no queda ninguno).",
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
    if pesaje.id_local is not None:
        # D1: marcar el id_local como anulado para que un reintento tardío no lo recree.
        # Solo si apunta a ESTE pesaje (bases previas pueden tener id_local repetidos).
        idem_res = await db.execute(
            select(RegistroPesoIdempotencia)
            .where(RegistroPesoIdempotencia.id_local == pesaje.id_local)
            .limit(1)
        )
        idem = idem_res.scalars().first()
        if idem is None:
            db.add(
                RegistroPesoIdempotencia(
                    id_local=pesaje.id_local,
                    id_registro=pesaje.id_registro,
                    tiempo=pesaje.tiempo,
                    id_cerdo=pesaje.id_cerdo,
                    anulado_en=datetime.now(timezone.utc),
                )
            )
        elif idem.id_registro == pesaje.id_registro and idem.anulado_en is None:
            idem.anulado_en = datetime.now(timezone.utc)

    await db.execute(
        delete(RegistroPeso).where(
            RegistroPeso.id_registro == id_registro,
            RegistroPeso.tiempo == pesaje.tiempo,
        )
    )

    # D4: el más reciente por `tiempo` entre los restantes; sin pesajes → NULL (decisión G).
    nuevo_peso = await recalcular_peso_actual(db, id_cerdo)

    await db.commit()
    return PesajeDeleteResponse(
        id_registro=id_registro,
        id_cerdo=id_cerdo,
        peso_actual_kg=float(nuevo_peso) if nuevo_peso is not None else None,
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

    if pesaje_in.tiempo is not None:
        exigir_zona_horaria(pesaje_in.tiempo, "tiempo")

    if pesaje_in.id_local:
        await lock_id_local(db, pesaje_in.id_local)
        existente = await _buscar_pesaje_por_id_local(db, pesaje_in.id_local)
        if existente is not None:
            return await _respuesta_manual_reintento(db, existente)

    # 1. Rango de peso común (D7) y animal activo con su corral (el del servidor manda)
    _validar_peso(float(pesaje_in.peso_kg))
    animal, corral = await _resolver_animal_y_corral(db, pesaje_in.id_cerdo, pesaje_in.corral_id)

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
        corral_id=corral.id,
        peso_kg=float(pesaje_in.peso_kg),
        metodo=metodo_val,
        observaciones=pesaje_in.observaciones,
        id_local=pesaje_in.id_local,
        sync_status="synced",
    )
    db.add(nuevo_registro)
    _registrar_id_local(db, pesaje_in.id_local, nuevo_registro)

    # 4. peso_actual_kg = pesaje más reciente por `tiempo` (D4), no el último en llegar
    existente = await _confirmar_pesaje(db, pesaje_in.id_local, pesaje_in.id_cerdo)
    if existente is not None:
        return await _respuesta_manual_reintento(db, existente)

    return PesajeResponse(
        id_registro=nuevo_id,
        tiempo=tiempo_pesaje,
        id_cerdo=pesaje_in.id_cerdo,
        corral_id=corral.id,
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


async def _respuesta_manual_reintento(db: AsyncSession, registro: RegistroPeso) -> PesajeResponse:
    animal = await db.get(Animal, registro.id_cerdo)
    corral = await db.get(Corral, registro.corral_id)
    return PesajeResponse(
        id_registro=registro.id_registro,
        tiempo=registro.tiempo,
        id_cerdo=registro.id_cerdo,
        corral_id=registro.corral_id,
        peso_kg=float(registro.peso_kg),
        metodo="vision_ai" if registro.metodo == "ia_vision" else registro.metodo,
        confianza_ia=float(registro.confianza_ia) if registro.confianza_ia is not None else None,
        area_cm2=float(registro.area_cm2) if registro.area_cm2 is not None else None,
        largo_cm=float(registro.largo_cm) if registro.largo_cm is not None else None,
        ancho_cm=float(registro.ancho_cm) if registro.ancho_cm is not None else None,
        bbox=registro.bbox,
        foto_evidencia_url=registro.foto_evidencia_url,
        observaciones=registro.observaciones,
        sync_status=registro.sync_status,
        created_at=registro.created_at or registro.tiempo,
        cerdo_alias=animal.nombre_alias if animal else None,
        cerdo_arete=animal.codigo_arete if animal else None,
        corral_codigo=corral.codigo if corral else None,
        reintento=True,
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
