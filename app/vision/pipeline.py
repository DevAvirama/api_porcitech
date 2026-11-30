import base64
import io
import json
import logging
import os
import tempfile
import threading
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError
from ultralytics import YOLO

from app.core.config import settings
from app.core.limites_pesaje import PESO_MAX_KG

logger = logging.getLogger(__name__)

_CALIBRATION_LOCK = threading.Lock()
_YOLO_INFER_LOCK = threading.Lock()

DEFAULT_REF_WIDTH = settings.DEFAULT_REF_WIDTH
DEFAULT_PIXELS_PER_CM_AT_1280 = settings.DEFAULT_PIXELS_PER_CM_AT_1280
COEF_ALOMETRICO_A = settings.COEF_ALOMETRICO_A
EXPONENTE_ALOMETRICO_B = settings.EXPONENTE_ALOMETRICO_B
FACTOR_OCUPACION_DORSAL = settings.FACTOR_OCUPACION_DORSAL
MIN_AREA_PIXELES = 3000.0
PESO_MAXIMO_FISIOLOGICO_KG = PESO_MAX_KG  # D7: fuente única en app/core/limites_pesaje.py
DEFAULT_MARKER_SIZE_CM = settings.ARUCO_MARKER_SIZE_CM

# V3: la calibración guardada solo vale para su cámara fija y para fotogramas con la misma
# relación de aspecto (±1 %). La resolución puede diferir: la escala base 1280 se lleva
# al ancho del fotograma (p. ej. calibrada en 1280x720, aplicada al stream 1920x1080).
TOLERANCIA_ASPECTO_CALIBRACION = 0.01
# Resolución nominal del stream principal de la Dahua TPC-BF, usada como referencia de
# aspecto cuando aún no se ha leído ningún fotograma ni hay calibración con resolución.
RESOLUCION_NOMINAL_CAMARA_FIJA = (1920, 1080)

# Límites de imagen (S6/A-08). Se comprueban con la cabecera, antes de decodificar.
MAX_IMAGE_PIXELS = 40_000_000  # 40 MP (una foto de móvil de 12 MP ocupa 4032x3024)
MAX_LADO_INFERENCIA_PX = 2048  # lado mayor con que se entrega la imagen a YOLO
# Pillow solo avisa entre 1x y 2x de este valor (y falla por encima); la decodificación
# convierte el aviso en error, así que nunca se descomprime una imagen de más de 40 MP.
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

_FIRMAS_IMAGEN = (
    (b"\xff\xd8\xff", "JPEG"),
    (b"\x89PNG\r\n\x1a\n", "PNG"),
)

# DICT_4X4_100 incluye los IDs 0..49 de DICT_4X4_50 y cumple HU20/HU21
ARUCO_DICTIONARIES = [
    ("DICT_4X4_100", cv2.aruco.DICT_4X4_100),
    ("DICT_4X4_50", cv2.aruco.DICT_4X4_50),
    ("DICT_5X5_100", cv2.aruco.DICT_5X5_100),
]


# O2: en producción CAMERA_CALIBRATION_PATH apunta a un volumen propio
# (/app/calibracion/calibracion_camara.json) para que la calibración sobreviva a recrear el
# contenedor sin montar nada sobre weights/ (best.pt y el modelo XGBoost viajan en la imagen).
# Si el volumen aún está vacío, se lee la copia de la imagen; las escrituras van siempre a
# la ruta configurada.
RUTA_CALIBRACION_RESPALDO = "weights/calibracion_camara.json"


def _ruta_absoluta(ruta: str) -> Path:
    if os.path.isabs(ruta):
        return Path(ruta)
    backend_root = Path(__file__).resolve().parent.parent.parent
    return backend_root / ruta


def _resolve_calibration_path() -> Path:
    """Ruta de la calibración vigente: donde se escribe y lo primero que se lee."""
    return _ruta_absoluta(settings.CAMERA_CALIBRATION_PATH or RUTA_CALIBRACION_RESPALDO)


def rutas_lectura_calibracion() -> List[Path]:
    """Orden de lectura: la ruta configurada y, si es otra, la copia de `weights/` de la imagen."""
    rutas = [_resolve_calibration_path()]
    respaldo = _ruta_absoluta(RUTA_CALIBRACION_RESPALDO)
    if respaldo not in rutas:
        rutas.append(respaldo)
    return rutas


def _leer_calibracion(calib_path: Path) -> Optional[Dict[str, Any]]:
    if not calib_path.exists():
        return None
    try:
        with open(calib_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        ppc = float(data.get("pixels_per_cm_base1280", 0) or 0)
        if isinstance(data, dict) and ppc > 0:
            return data
    except Exception as exc:
        logger.warning("No se pudo leer calibración persistente %s: %s", calib_path, exc)
    return None


def cargar_calibracion_persistente() -> Optional[Dict[str, Any]]:
    """Carga la calibración métrica ArUco (ruta configurada; si falta, la copia de la imagen)."""
    with _CALIBRATION_LOCK:
        for indice, calib_path in enumerate(rutas_lectura_calibracion()):
            data = _leer_calibracion(calib_path)
            if data is not None:
                if indice > 0:
                    logger.info(
                        "Calibración leída del respaldo de la imagen %s (aún no hay archivo en %s).",
                        calib_path,
                        _resolve_calibration_path(),
                    )
                return data
    return None


def guardar_calibracion_persistente(
    pixels_per_cm_1280: float,
    tamano_marcador_cm: float,
    marcador_id: int,
    resolucion: str,
    diccionario: str = "DICT_4X4_100",
    camara_id: Optional[str] = None,
    operador: Optional[str] = None,
    origen: str = "subida",
) -> Dict[str, Any]:
    """Persiste atómicamente la calibración métrica ArUco en CAMERA_CALIBRATION_PATH (volumen en producción).

    V3: la calibración pertenece a `camara_id` (por omisión la cámara fija) y registra quién
    la hizo (`operador`) y de dónde salió el fotograma (`origen`: "subida" o "camara").
    """
    calib_path = _resolve_calibration_path()
    calib_path.parent.mkdir(parents=True, exist_ok=True)
    datos = {
        "camara_id": camara_id or settings.CAMARA_FIJA_ID,
        "pixels_per_cm_base1280": round(float(pixels_per_cm_1280), 4),
        "tamano_marcador_cm": float(tamano_marcador_cm),
        "marcador_id": int(marcador_id),
        "diccionario_aruco": diccionario,
        "resolucion_calibracion": resolucion,
        "ancho_referencia": DEFAULT_REF_WIDTH,
        "fecha_calibracion": datetime.now(timezone.utc).isoformat(),
        "operador": operador,
        "origen": origen,
        "estado": "calibrado",
    }
    with _CALIBRATION_LOCK:
        fd, tmp_path = tempfile.mkstemp(
            dir=str(calib_path.parent),
            prefix=".calib_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(datos, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, calib_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    return datos


def camara_de_calibracion(calib: Dict[str, Any]) -> str:
    """Cámara dueña de una calibración; un JSON heredado sin `camara_id` es de la cámara fija."""
    return str(calib.get("camara_id") or settings.CAMARA_FIJA_ID)


def parsear_resolucion(texto: Any) -> Optional[Tuple[int, int]]:
    """"1280x720" -> (1280, 720); None si no se puede interpretar."""
    try:
        ancho, alto = (int(v) for v in str(texto).lower().split("x", 1))
    except (TypeError, ValueError):
        return None
    return (ancho, alto) if ancho > 0 and alto > 0 else None


def aspecto_compatible(ancho: int, alto: int, ref_ancho: int, ref_alto: int) -> bool:
    """Misma relación de aspecto (±1 %) entre un fotograma y su referencia."""
    if min(ancho, alto, ref_ancho, ref_alto) <= 0:
        return False
    aspecto, aspecto_ref = ancho / float(alto), ref_ancho / float(ref_alto)
    return abs(aspecto / aspecto_ref - 1.0) <= TOLERANCIA_ASPECTO_CALIBRACION


def calibracion_aplicable(
    calib: Optional[Dict[str, Any]], camara_id: Optional[str], ancho: int, alto: int
) -> Tuple[bool, str]:
    """¿Se puede usar la calibración guardada para este fotograma? (aplicable, motivo)."""
    if not calib or not calib.get("pixels_per_cm_base1280"):
        return False, "no hay calibración guardada"
    if not camara_id:
        return False, "la imagen no proviene de una cámara fija"
    duena = camara_de_calibracion(calib)
    if duena != camara_id:
        return False, f"la calibración es de la cámara {duena!r}, no de {camara_id!r}"
    referencia = parsear_resolucion(calib.get("resolucion_calibracion"))
    if referencia is not None and not aspecto_compatible(ancho, alto, *referencia):
        return False, (
            f"el fotograma {ancho}x{alto} no tiene la relación de aspecto de la calibración "
            f"{referencia[0]}x{referencia[1]}"
        )
    return True, "ok"


def resolve_pig_class_ids(model: Any) -> Optional[List[int]]:
    """Resuelve los IDs de clase correspondientes a porcino en el modelo YOLO."""
    names = getattr(model, "names", None)
    if isinstance(names, dict):
        matched = [
            int(k)
            for k, v in names.items()
            if "pig" in str(v).lower() or "cerdo" in str(v).lower() or "porcin" in str(v).lower()
        ]
        return matched if matched else None
    if isinstance(names, (list, tuple)):
        matched = [
            idx
            for idx, v in enumerate(names)
            if "pig" in str(v).lower() or "cerdo" in str(v).lower() or "porcin" in str(v).lower()
        ]
        return matched if matched else None
    return None


def predict_yolo_safe(
    model: Any,
    source: np.ndarray,
    conf: float = 0.45,
    imgsz: Optional[int] = None,
) -> Any:
    """Ejecuta model.predict protegido por lock de hilos y filtrado por clase porcina."""
    pig_classes = resolve_pig_class_ids(model)
    kwargs: Dict[str, Any] = {"source": source, "conf": conf, "verbose": False}
    if imgsz is not None:
        kwargs["imgsz"] = imgsz
    if pig_classes is not None:
        kwargs["classes"] = pig_classes
    with _YOLO_INFER_LOCK:
        return model.predict(**kwargs)


class RechazoVision(ValueError):
    """La imagen no permite un peso válido. La API responde 422 con
    `{"detail", "codigo", "motivo_rechazo"}` (Ola 3). Hereda de ValueError para que los
    llamadores que ya tratan ValueError como 422 sigan funcionando."""

    def __init__(self, codigo: str, mensaje: str) -> None:
        super().__init__(mensaje)
        self.codigo = codigo


class ImagenNoValida(ValueError):
    """El contenido no es un JPEG/PNG decodificable (la API responde 422)."""


class ImagenDemasiadoGrande(ImagenNoValida):
    """La imagen declara más de MAX_IMAGE_PIXELS píxeles (la API responde 413)."""


def detectar_formato_imagen(file_bytes: bytes) -> str:
    """Devuelve "JPEG" o "PNG" según el número mágico; no confía en el content-type del cliente."""
    for firma, formato in _FIRMAS_IMAGEN:
        if file_bytes.startswith(firma):
            return formato
    raise ImagenNoValida("El archivo enviado no es una imagen JPEG o PNG válida.")


def decodificar_bytes_imagen_sync(
    file_bytes: bytes,
    max_lado: int = MAX_LADO_INFERENCIA_PX,
) -> np.ndarray:
    """
    Decodifica un JPEG/PNG a BGR con rotación EXIF y lado mayor <= `max_lado` (S6/A-08).

    Las dimensiones se leen de la cabecera y se rechazan (>40 MP) antes de descomprimir.
    Con ArUco la escala se mide en la propia imagen y las escalas base 1280 se convierten
    por el ancho (V1), así que reducirla no cambia las medidas en cm (solo su resolución).
    """
    formato = detectar_formato_imagen(file_bytes)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(file_bytes), formats=[formato]) as pil_img:
                ancho, alto = pil_img.size
                if ancho <= 0 or alto <= 0:
                    raise ImagenNoValida("La imagen enviada no tiene dimensiones válidas.")
                if ancho * alto > MAX_IMAGE_PIXELS:
                    raise ImagenDemasiadoGrande(
                        f"La imagen tiene {ancho}x{alto} píxeles; el máximo es "
                        f"{MAX_IMAGE_PIXELS // 1_000_000} MP."
                    )
                if formato == "JPEG":
                    # El decodificador JPEG puede reducir 1/2, 1/4 u 1/8 al descomprimir: menos RAM.
                    escala = max_lado / float(max(ancho, alto))
                    if escala < 1.0:
                        pil_img.draft("RGB", (int(ancho * escala), int(alto * escala)))
                pil_corregida = ImageOps.exif_transpose(pil_img)
                if pil_corregida.mode != "RGB":
                    pil_corregida = pil_corregida.convert("RGB")
                if max(pil_corregida.size) > max_lado:
                    pil_corregida.thumbnail((max_lado, max_lado), Image.Resampling.LANCZOS)
                rgb_arr = np.asarray(pil_corregida, dtype=np.uint8)
    except ImagenNoValida:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ImagenDemasiadoGrande(
            f"La imagen supera el máximo de {MAX_IMAGE_PIXELS // 1_000_000} MP."
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError) as exc:
        raise ImagenNoValida("El archivo enviado no es una imagen JPEG o PNG válida.") from exc

    if rgb_arr.ndim != 3 or rgb_arr.shape[2] != 3 or rgb_arr.size == 0:
        raise ImagenNoValida("El archivo enviado no es una imagen JPEG o PNG válida.")
    return cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR)


def detectar_marcador_aruco(
    frame: np.ndarray,
    tamano_marcador_cm: float = DEFAULT_MARKER_SIZE_CM,
    diccionario_id: Optional[int] = None,
    dibujar: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Detecta un marcador fiducial ArUco (DICT_4X4_100 / DICT_4X4_50) en el fotograma
    y calcula el factor de escala exacto px/cm normalizado a base 1280px.
    """
    if frame is None or frame.size == 0 or tamano_marcador_cm <= 0:
        return None

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    detector_params = cv2.aruco.DetectorParameters()

    candidates = (
        [("CUSTOM", diccionario_id)]
        if diccionario_id is not None
        else ARUCO_DICTIONARIES
    )

    for dict_name, dict_const in candidates:
        try:
            aruco_dict = cv2.aruco.getPredefinedDictionary(dict_const)
            detector = cv2.aruco.ArucoDetector(aruco_dict, detector_params)
            esquinas, ids, _ = detector.detectMarkers(gray)
        except Exception:
            continue

        if ids is not None and len(esquinas) > 0:
            pts = esquinas[0][0]
            marker_id = int(ids.flatten()[0])

            lado_px_1 = float(np.linalg.norm(pts[0] - pts[1]))
            lado_px_2 = float(np.linalg.norm(pts[1] - pts[2]))
            lado_px_3 = float(np.linalg.norm(pts[2] - pts[3]))
            lado_px_4 = float(np.linalg.norm(pts[3] - pts[0]))
            lado_px_promedio = (lado_px_1 + lado_px_2 + lado_px_3 + lado_px_4) / 4.0

            if lado_px_promedio > 10.0:
                ppc_medido = float(lado_px_promedio / tamano_marcador_cm)
                _, ancho = frame.shape[:2]
                ppc_base1280 = ppc_medido / (ancho / float(DEFAULT_REF_WIDTH))

                if dibujar:
                    cv2.aruco.drawDetectedMarkers(frame, esquinas, ids, borderColor=(255, 255, 0))
                    cv2.putText(
                        frame,
                        f"Escala: {ppc_medido:.2f} px/cm",
                        (int(pts[0][0]), max(int(pts[0][1]) - 15, 25)),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.65,
                        (255, 255, 0),
                        2,
                    )

                return {
                    "pixels_per_cm_medido": round(ppc_medido, 4),
                    "pixels_per_cm_base1280": round(ppc_base1280, 4),
                    "marcador_id": marker_id,
                    "diccionario": dict_name,
                    "lado_px_promedio": round(lado_px_promedio, 2),
                }

    return None


@dataclass(frozen=True)
class EscalaResuelta:
    """Escala métrica de UNA imagen (V1/V-01): px/cm en la resolución recibida y su origen."""

    ppc_efectivo: float  # px/cm en la imagen tal como llegó
    base_ppc_1280: float  # la misma escala referida a 1280 px de ancho
    metodo: str  # aruco_en_vivo | manual_parametro | aruco_guardado | fabrica_cenital
    aruco_detectado: bool = False
    aruco_id: Optional[int] = None


def ppc_para_ancho(base_ppc_1280: float, ancho_px: int) -> float:
    """Lleva una escala referida a 1280 px de ANCHO a una imagen de `ancho_px`.

    Es la inversa exacta de cómo se guarda (`ppc_medido / (ancho / 1280)`), así que solo
    es válida para fotogramas con la misma relación de aspecto que la calibración (V3).
    """
    return float(base_ppc_1280) * (float(ancho_px) / float(DEFAULT_REF_WIDTH))


def resolver_escala(
    img: np.ndarray,
    tamano_marcador_cm: float = DEFAULT_MARKER_SIZE_CM,
    pixels_per_cm_override: Optional[float] = None,
    dibujar: bool = True,
    camara_id: Optional[str] = None,
) -> EscalaResuelta:
    """Única fuente de la escala px/cm del pipeline (V1): `/vision`, capturas Dahua/RTSP y HUD.

    Prioridad: ArUco en la imagen > override explícito > calibración guardada > fábrica.
    Con ArUco se usa el px/cm MEDIDO en esta imagen, sin normalizar por el ancho ni
    desnormalizar por el lado mayor (ese par de conversiones era el defecto V-01 en fotos
    verticales: −45 % a −70 % de peso).

    V3: la calibración guardada solo se usa si `camara_id` es la cámara fija que la generó
    y el fotograma tiene su relación de aspecto. Las fotos subidas (`camara_id=None`)
    nunca la usan.
    """
    alto, ancho = img.shape[:2]
    resultado_aruco = detectar_marcador_aruco(img, tamano_marcador_cm=tamano_marcador_cm, dibujar=dibujar)
    if resultado_aruco is not None:
        return EscalaResuelta(
            ppc_efectivo=float(resultado_aruco["pixels_per_cm_medido"]),
            base_ppc_1280=float(resultado_aruco["pixels_per_cm_base1280"]),
            metodo="aruco_en_vivo",
            aruco_detectado=True,
            aruco_id=resultado_aruco["marcador_id"],
        )

    metodo = "fabrica_cenital"
    base_ppc = float(DEFAULT_PIXELS_PER_CM_AT_1280)
    aruco_id: Optional[int] = None
    if pixels_per_cm_override and pixels_per_cm_override > 0:
        base_ppc = float(pixels_per_cm_override)
        metodo = "manual_parametro"
    else:
        calib = cargar_calibracion_persistente()
        aplicable, motivo = calibracion_aplicable(calib, camara_id, ancho, alto)
        if aplicable:
            base_ppc = float(calib["pixels_per_cm_base1280"])
            metodo = "aruco_guardado"
            aruco_id = calib.get("marcador_id")
        elif camara_id and calib:
            logger.warning("Calibración guardada no aplicable a la cámara %s: %s.", camara_id, motivo)
    return EscalaResuelta(
        ppc_efectivo=ppc_para_ancho(base_ppc, ancho),
        base_ppc_1280=base_ppc,
        metodo=metodo,
        aruco_id=aruco_id,
    )


def calcular_momentos_hu(contorno: np.ndarray) -> List[float]:
    """Calcula los 7 Momentos Invariantes de Hu en escala logarítmica simétrica."""
    m = cv2.moments(contorno)
    hu = cv2.HuMoments(m).flatten()
    hu_log: List[float] = []
    for h in hu:
        if abs(h) > 1e-15:
            hu_log.append(round(-float(np.sign(h) * np.log10(abs(h))), 4))
        else:
            hu_log.append(0.0)
    return hu_log


def calcular_ancho_toracico_px(contorno: np.ndarray, largo_px: float, ancho_px: float) -> float:
    """
    Calcula el ancho torácico dorsal mediante corte transversal en la franja
    anterior-media de la caja torácica (entre el 30% y 45% de la longitud corporal).
    """
    try:
        rect = cv2.minAreaRect(contorno)
        (cx, cy), (w, h), angulo = rect

        if w < h:
            angulo += 90.0

        mat_rot = cv2.getRotationMatrix2D((cx, cy), angulo, 1.0)
        pts = contorno.reshape(-1, 2)
        pts_rot = cv2.transform(np.array([pts]), mat_rot)[0]

        x_min, x_max = np.min(pts_rot[:, 0]), np.max(pts_rot[:, 0])
        longitud_real = x_max - x_min
        if longitud_real <= 0:
            return float(ancho_px)

        x_inicio = x_min + 0.30 * longitud_real
        x_fin = x_min + 0.45 * longitud_real
        pts_torax = pts_rot[(pts_rot[:, 0] >= x_inicio) & (pts_rot[:, 0] <= x_fin)]

        if len(pts_torax) >= 2:
            ancho_torax_px = float(np.max(pts_torax[:, 1]) - np.min(pts_torax[:, 1]))
            if 0.4 * ancho_px <= ancho_torax_px <= 1.4 * ancho_px:
                return round(ancho_torax_px, 2)

        return round(float(ancho_px) * 0.92, 2)
    except Exception:
        return round(float(ancho_px) * 0.92, 2)


def _estimar_peso_hibrido(
    xgb_model: Optional[Any],
    vector_xgboost: List[float],
    area_cm2: float,
) -> Dict[str, Any]:
    """
    Ejecuta regresión con XGBoost entrenado (12 features morfométricas) con
    fallback automático a la ecuación alométrica de Huxley si XGBoost no está cargado
    o retorna un valor fuera de rango fisiológico.
    """
    peso_huxley = round(COEF_ALOMETRICO_A * (area_cm2 ** EXPONENTE_ALOMETRICO_B), 2)

    if xgb_model is not None:
        try:
            import xgboost as xgb

            dmatrix = xgb.DMatrix(np.array([vector_xgboost], dtype=np.float32))
            peso_predicho = float(xgb_model.predict(dmatrix)[0])
            if 1.0 <= peso_predicho <= PESO_MAXIMO_FISIOLOGICO_KG:
                return {
                    "peso_estimado_kg": round(peso_predicho, 2),
                    "algoritmo_peso": "xgboost",
                    "peso_huxley_referencia_kg": peso_huxley,
                }
        except Exception as exc:
            logger.warning("Fallo en predicción XGBoost (%s); usando fallback Huxley.", exc)

    return {
        "peso_estimado_kg": peso_huxley,
        "algoritmo_peso": "alomorfico_huxley",
        "peso_huxley_referencia_kg": peso_huxley,
    }


# V6 / V-07, P0-5: solo vista cenital. Se eliminaron los factores 0.84/0.72 que "convertían"
# una silueta lateral u oblicua en dorsal y la autoclasificación de la vista: no hay forma
# física de obtener el área dorsal desde otra vista con un factor fijo.
ALIAS_VISTA_CENITAL = frozenset({"", "auto", "cenital", "superior", "top", "dorsal"})
ALIAS_VISTA_NO_CENITAL = frozenset(
    {"lateral", "perfil", "side", "oblicuo", "3/4", "tres_cuartos", "diagonal", "libre"}
)


def normalizar_angulo_vista(angulo: Optional[str]) -> str:
    """Devuelve "cenital" o lanza RechazoVision("vista_no_cenital") para una vista lateral u oblicua.

    `auto`, `superior`, nulo y cualquier valor no reconocido se tratan como cenital.
    """
    limpio = (angulo or "").strip().lower()
    if limpio in ALIAS_VISTA_NO_CENITAL:
        raise RechazoVision(
            "vista_no_cenital",
            f"La vista '{angulo}' no permite estimar el peso: tome la foto desde arriba (vista cenital), "
            "con el cerdo completo y el lomo de frente a la cámara.",
        )
    if limpio not in ALIAS_VISTA_CENITAL:
        logger.warning("angulo_vista no reconocido %r; se trata como cenital.", angulo)
    return "cenital"


# V8 / V-10, P0-7: escena con un solo sujeto válido.
MARGEN_BORDE_PX = 6.0  # el sujeto no puede tocar el borde (validación siempre activa)
UMBRAL_SEGUNDO_CERDO = 0.30  # otro cerdo con área > 30 % del sujeto → escena ambigua
DILATACION_CONTACTO_PX = 3  # máscaras a ≤ 3 px se consideran en contacto


def extraer_siluetas(resultados: Any) -> List[Dict[str, Any]]:
    """Convierte la salida de YOLO en siluetas con área ≥ MIN_AREA_PIXELES (en píxeles)."""
    if not resultados or len(resultados[0].boxes) == 0:
        raise RechazoVision(
            "sin_deteccion",
            "No se detectó ningún ejemplar porcino en la fotografía. "
            "Intente enfocar al animal completo con mejor iluminación.",
        )
    res = resultados[0]
    boxes = res.boxes
    tiene_mascaras = res.masks is not None and len(res.masks.xy) > 0
    siluetas: List[Dict[str, Any]] = []
    for idx in range(len(boxes)):
        confianza = float(boxes.conf[idx].cpu().numpy())
        x1, y1, x2, y2 = [float(v) for v in boxes.xyxy[idx].cpu().numpy()]
        contorno_pts = None
        if tiene_mascaras and idx < len(res.masks.xy) and len(res.masks.xy[idx]) >= 3:
            contorno_pts = np.array(res.masks.xy[idx], dtype=np.int32)
            area_px2 = float(cv2.contourArea(contorno_pts))
            if area_px2 < MIN_AREA_PIXELES:
                continue
            (_, _), (dim1_px, dim2_px), _ = cv2.minAreaRect(contorno_pts)
            largo_px = float(max(dim1_px, dim2_px))
            ancho_px = float(min(dim1_px, dim2_px))
            ancho_torax_px = calcular_ancho_toracico_px(contorno_pts, largo_px, ancho_px)
            momentos_hu = calcular_momentos_hu(contorno_pts)
            momentos = cv2.moments(contorno_pts)
            centro = (
                (momentos["m10"] / momentos["m00"], momentos["m01"] / momentos["m00"])
                if momentos["m00"] > 0
                else ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
            )
        else:
            dx_px = max(x2 - x1, 1.0)
            dy_px = max(y2 - y1, 1.0)
            area_bbox = float(dx_px * dy_px)
            if area_bbox < MIN_AREA_PIXELES:
                continue
            largo_px = float(max(dx_px, dy_px))
            ancho_px = float(min(dx_px, dy_px))
            area_px2 = area_bbox * FACTOR_OCUPACION_DORSAL
            ancho_torax_px = float(ancho_px * 0.92)
            momentos_hu = [0.0] * 7
            centro = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
        siluetas.append(
            {
                "confianza": round(confianza, 4),
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "contorno_pts": contorno_pts,
                "area_px2": area_px2,
                "largo_px": largo_px,
                "ancho_px": ancho_px,
                "ancho_torax_px": ancho_torax_px,
                "momentos_hu": momentos_hu,
                "centro": centro,
            }
        )
    if not siluetas:
        raise RechazoVision(
            "area_insuficiente", "No se detectó ningún ejemplar porcino con tamaño suficiente en la imagen."
        )
    return siluetas


def _toca_borde(silueta: Dict[str, Any], ancho: int, alto: int) -> bool:
    m = MARGEN_BORDE_PX
    return (
        silueta["x1"] <= m
        or silueta["y1"] <= m
        or silueta["x2"] >= (ancho - m)
        or silueta["y2"] >= (alto - m)
    )


def _mascara_silueta(silueta: Dict[str, Any], forma: Tuple[int, int]) -> np.ndarray:
    mascara = np.zeros(forma, dtype=np.uint8)
    if silueta["contorno_pts"] is not None:
        cv2.fillPoly(mascara, [silueta["contorno_pts"]], 255)
    else:
        cv2.rectangle(
            mascara,
            (int(silueta["x1"]), int(silueta["y1"])),
            (int(silueta["x2"]), int(silueta["y2"])),
            255,
            thickness=-1,
        )
    return mascara


def siluetas_en_contacto(a: Dict[str, Any], b: Dict[str, Any], ancho: int, alto: int) -> bool:
    """True si la máscara de `b` queda a ≤ DILATACION_CONTACTO_PX de la de `a`."""
    d = DILATACION_CONTACTO_PX
    if (
        a["x2"] + d < b["x1"]
        or b["x2"] + d < a["x1"]
        or a["y2"] + d < b["y1"]
        or b["y2"] + d < a["y1"]
    ):
        return False
    nucleo = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * d + 1, 2 * d + 1))
    dilatada = cv2.dilate(_mascara_silueta(a, (alto, ancho)), nucleo)
    return bool(np.any(cv2.bitwise_and(dilatada, _mascara_silueta(b, (alto, ancho)))))


def seleccionar_sujeto(
    siluetas: List[Dict[str, Any]], ancho: int, alto: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Elige el cerdo a pesar y valida la escena (V8). Devuelve (sujeto, otros cerdos pequeños).

    - Sujeto: el más cercano al centro de la imagen (no el de mayor confianza); a igual
      distancia, el de mayor confianza.
    - Rechazos (RechazoVision): `cerdo_en_borde` si el sujeto toca el borde (margen 6 px,
      siempre activo); `multiples_cerdos` si otro cerdo tiene área > 30 % del sujeto;
      `cerdos_en_contacto` si otro cerdo (aunque sea pequeño) toca su máscara (3 px).
    """
    cx, cy = ancho / 2.0, alto / 2.0
    ordenadas = sorted(
        siluetas,
        key=lambda s: (
            round(((s["centro"][0] - cx) ** 2 + (s["centro"][1] - cy) ** 2) ** 0.5, 3),
            -s["confianza"],
        ),
    )
    principal, otras = ordenadas[0], ordenadas[1:]
    if _toca_borde(principal, ancho, alto):
        raise RechazoVision(
            "cerdo_en_borde", "El porcino toca el borde del encuadre. Capture cuando esté centrado."
        )
    for otra in otras:
        proporcion = otra["area_px2"] / max(principal["area_px2"], 1.0)
        if proporcion > UMBRAL_SEGUNDO_CERDO:
            raise RechazoVision(
                "multiples_cerdos",
                f"Hay más de un cerdo en la imagen (otro ocupa el {proporcion * 100:.0f} % del área del "
                "cerdo central). Aísle al animal que va a pesar y vuelva a capturar.",
            )
    for otra in otras:
        if siluetas_en_contacto(principal, otra, ancho, alto):
            raise RechazoVision(
                "cerdos_en_contacto",
                "El cerdo a pesar está en contacto con otro animal y su silueta no se puede separar. "
                "Sepárelos y vuelva a capturar.",
            )
    return principal, otras


def _dibujar_silueta(
    img: np.ndarray, silueta: Dict[str, Any], color: Tuple[int, int, int], etiqueta: Optional[str]
) -> None:
    if silueta["contorno_pts"] is not None:
        cv2.polylines(img, [silueta["contorno_pts"]], isClosed=True, color=color, thickness=3)
    cv2.rectangle(
        img,
        (int(silueta["x1"]), int(silueta["y1"])),
        (int(silueta["x2"]), int(silueta["y2"])),
        color,
        3,
    )
    if etiqueta:
        cv2.putText(
            img,
            etiqueta,
            (int(silueta["x1"]), max(int(silueta["y1"]) - 10, 24)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            color,
            2,
        )


# V5: HUD en vivo y captura usan el mismo umbral y el mismo tamaño de entrada de YOLO.
CONF_INFERENCIA = 0.45
IMGSZ_INFERENCIA = 640


def analizar_fotograma(
    model: Any,
    img_bgr: np.ndarray,
    *,
    pixels_per_cm_override: Optional[float] = None,
    conf_threshold: float = CONF_INFERENCIA,
    xgb_model: Optional[Any] = None,
    tamano_marcador_cm: float = DEFAULT_MARKER_SIZE_CM,
    angulo_vista: Optional[str] = "cenital",
    modo_movil: bool = False,
    camara_id: Optional[str] = None,
    marcador_requerido: bool = False,
    img_anotada: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    """Núcleo único de la estimación (V5): lo usan `/vision`, las capturas Dahua/RTSP y el HUD.

    Escala (V1/V3/V2/V9) → vista cenital (V6) → YOLO (`conf` 0,45, `imgsz` 640) → sujeto y
    validación de la escena (V8) → medidas y peso. No codifica imágenes: si se pasa
    `img_anotada`, solo dibuja ahí el marcador ArUco detectado.

    Devuelve {"resultado": dict de la respuesta (sin imagen), "principal": silueta medida,
    "otras": cerdos pequeños aceptados}. Lanza RechazoVision si no hay un peso válido.
    """
    alto_orig, ancho_orig = img_bgr.shape[:2]
    angulo_final = normalizar_angulo_vista(angulo_vista)  # V6: 422 vista_no_cenital antes de todo

    # 1. Escala métrica (V1): una sola función para todos los canales.
    escala = resolver_escala(
        img_anotada if img_anotada is not None else img_bgr,
        tamano_marcador_cm=tamano_marcador_cm,
        pixels_per_cm_override=pixels_per_cm_override,
        dibujar=img_anotada is not None,
        camara_id=camara_id,
    )
    metodo_calibracion = escala.metodo
    base_ppc = escala.base_ppc_1280
    aruco_detectado = escala.aruco_detectado
    aruco_id = escala.aruco_id
    pixels_per_cm_efectivo = escala.ppc_efectivo
    # V2: "si la escala no se midió en esta captura, o en esta cámara fija calibrada, no hay
    # peso". Con la flag encendida se rechaza antes de invocar YOLO; nunca se llega a la
    # escala adaptativa ni a la de fábrica.
    escala_medida = aruco_detectado or (metodo_calibracion == "aruco_guardado" and camara_id is not None)
    if marcador_requerido and not aruco_detectado:
        raise RechazoVision(
            "marcador_no_detectado",
            f"No se detectó el marcador ArUco de {tamano_marcador_cm:g} cm en la foto. Verifique que esté "
            "completo, plano, enfocado, bien iluminado y sin reflejos, y vuelva a capturar.",
        )
    if settings.VISION_REQUIERE_ESCALA_MEDIDA and not escala_medida:
        if camara_id:
            mensaje = (
                f"La cámara {camara_id} no tiene una calibración ArUco aplicable a este fotograma y no "
                "hay marcador en la escena: no se estima un peso sin escala medida. Calibre la cámara."
            )
        else:
            mensaje = (
                "No se pudo medir la escala de esta foto: incluya el marcador ArUco (tablero) completo "
                "y visible junto al cerdo. No se estima un peso sin escala medida."
            )
        raise RechazoVision("escala_no_determinable", mensaje)
    # Relación imagen/1280 implícita en la escala (solo la usa la escala adaptativa heredada).
    factor_resolucion = pixels_per_cm_efectivo / base_ppc if base_ppc > 0 else 0.0
    if pixels_per_cm_efectivo <= 0:
        raise ValueError("El factor de calibración pixels_per_cm debe ser mayor a 0.")

    # 2. Detección y segmentación (V8: un solo umbral, sin reintento con conf=0.22).
    resultados = predict_yolo_safe(model, img_bgr, conf=conf_threshold, imgsz=IMGSZ_INFERENCIA)
    siluetas = extraer_siluetas(resultados)
    principal_sil, otras = seleccionar_sujeto(siluetas, ancho_orig, alto_orig)

    # 3. Medidas del sujeto elegido.
    ppc_local = pixels_per_cm_efectivo
    metodo_local = metodo_calibracion
    largo_px = principal_sil["largo_px"]
    # Escala adaptativa heredada (solo móvil sin referencia y con la flag de V2 apagada;
    # se elimina en la Ola 5): ajusta la escala si el largo implícito sale de 58–132 cm.
    if modo_movil and not aruco_detectado and pixels_per_cm_override is None:
        largo_norm_1280 = largo_px / max(factor_resolucion, 0.25)
        largo_implicito_cm = largo_norm_1280 / max(base_ppc, 0.1)
        if largo_implicito_cm > 132.0:
            ppc_local = (largo_norm_1280 / 118.0) * factor_resolucion
            metodo_local = "adaptativo_movil"
        elif largo_implicito_cm < 58.0:
            ppc_local = (largo_norm_1280 / 74.0) * factor_resolucion
            metodo_local = "adaptativo_movil"

    largo_cm = round(largo_px / ppc_local, 2)
    ancho_cm = round(principal_sil["ancho_px"] / ppc_local, 2)
    ancho_toracico_cm = round(principal_sil["ancho_torax_px"] / ppc_local, 2)
    area_cm2 = round(principal_sil["area_px2"] / (ppc_local ** 2), 2)
    ratio_aspecto = round(largo_cm / max(ancho_cm, 0.01), 2)
    vector_xgboost = [area_cm2, largo_cm, ancho_cm, ancho_toracico_cm, ratio_aspecto] + principal_sil["momentos_hu"]
    # Solo usar XGBoost cuando existe máscara real de segmentación (evita alimentar Hu=[0]*7)
    est = _estimar_peso_hibrido(
        xgb_model if principal_sil["contorno_pts"] is not None else None,
        vector_xgboost,
        area_cm2,
    )
    principal = {
        **principal_sil,
        "peso_estimado_kg": est["peso_estimado_kg"],
        "algoritmo_peso": est["algoritmo_peso"],
        "peso_huxley_referencia_kg": est["peso_huxley_referencia_kg"],
        "area_cm2": area_cm2,
        "largo_cm": largo_cm,
        "ancho_cm": ancho_cm,
        "ancho_toracico_cm": ancho_toracico_cm,
        "metodo_calibracion": metodo_local,
        "ppc_efectivo": ppc_local,
    }

    ppc_final = float(ppc_local)
    resultado = {
        "peso_estimado_kg": principal["peso_estimado_kg"],
        "algoritmo_peso": principal["algoritmo_peso"],
        "peso_huxley_referencia_kg": principal["peso_huxley_referencia_kg"],
        "metodo_calibracion": metodo_local,
        "angulo_vista": angulo_final,
        "pixels_per_cm_utilizado": round(ppc_final, 3),
        "aruco_detectado": aruco_detectado,
        "aruco_id": aruco_id,
        "confianza": principal["confianza"],
        "area_cm2": principal["area_cm2"],
        "largo_cm": principal["largo_cm"],
        "ancho_cm": principal["ancho_cm"],
        "ancho_toracico_cm": principal["ancho_toracico_cm"],
        "bbox": {
            "x1": round(principal["x1"], 1),
            "y1": round(principal["y1"], 1),
            "x2": round(principal["x2"], 1),
            "y2": round(principal["y2"], 1),
            "resolucion": f"{ancho_orig}x{alto_orig}",
            "pixels_per_cm": round(ppc_final, 3),
            "algoritmo_peso": principal["algoritmo_peso"],
            "metodo_calibracion": metodo_local,
            "angulo_vista": angulo_final,
            "aruco_detectado": aruco_detectado,
            "aruco_id": aruco_id,
            "ancho_toracico_cm": principal["ancho_toracico_cm"],
        },
    }
    return {"resultado": resultado, "principal": principal, "otras": otras}


def ejecutar_inferencia_morfometrica_sync(
    model: YOLO,
    img_bgr: np.ndarray,
    pixels_per_cm_override: Optional[float] = None,
    conf_threshold: float = CONF_INFERENCIA,
    validar_bordes: bool = False,
    xgb_model: Optional[Any] = None,
    tamano_marcador_cm: float = DEFAULT_MARKER_SIZE_CM,
    angulo_vista: Optional[str] = "auto",
    modo_movil: bool = False,
    camara_id: Optional[str] = None,
    marcador_requerido: bool = False,
) -> Dict[str, Any]:
    """Inferencia morfométrica de un fotograma con imagen anotada (`analizar_fotograma` + JPEG).

    `camara_id`: cámara fija de la que proviene el fotograma (Dahua/RTSP); None para fotos
    subidas, que nunca usan la calibración guardada (V3).
    `marcador_requerido`: el cliente fotografió el marcador; si no se detecta se rechaza
    (422 `marcador_no_detectado`) en vez de degradar en silencio a otra escala (V9).
    `validar_bordes`: se acepta por compatibilidad y se ignora; el borde se valida siempre (V8).
    """
    img_anotada = img_bgr.copy()
    analisis = analizar_fotograma(
        model,
        img_bgr,
        pixels_per_cm_override=pixels_per_cm_override,
        conf_threshold=conf_threshold,
        xgb_model=xgb_model,
        tamano_marcador_cm=tamano_marcador_cm,
        angulo_vista=angulo_vista,
        modo_movil=modo_movil,
        camara_id=camara_id,
        marcador_requerido=marcador_requerido,
        img_anotada=img_anotada,
    )
    principal = analisis["principal"]

    # Anotación: el sujeto en verde con su peso; otros cerdos pequeños (<30 %) en gris.
    for otra in analisis["otras"]:
        _dibujar_silueta(img_anotada, otra, (148, 163, 184), None)
    etiqueta = f"Porcino: {principal['confianza']*100:.0f}% | {principal['peso_estimado_kg']} kg"
    _dibujar_silueta(img_anotada, principal, (16, 185, 129), etiqueta)

    _, buffer_jpg = cv2.imencode(".jpg", img_anotada, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    imagen_base64 = f"data:image/jpeg;base64,{base64.b64encode(buffer_jpg).decode('utf-8')}"
    return {**analisis["resultado"], "imagen_anotada_base64": imagen_base64}
