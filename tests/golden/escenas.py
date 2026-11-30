"""
T3 / M-20 — Catálogo de escenas doradas del pipeline de visión.

Cada escena es una imagen sintética (piso, tablero fiducial y uno o dos cerdos)
más los parámetros con que se llama a `ejecutar_inferencia_morfometrica_sync`.
Las imágenes se guardan como PNG en `tests/golden/escenas/` (entradas congeladas)
y los resultados en `tests/golden/esperados.json`. Ambos se regeneran con
`python -m tests.golden.generar` (ver ese módulo).

Tablero (geometría de CV1): cuadrado blanco de 40×40 cm con cuatro marcadores
`DICT_4X4_50` de 12 cm, IDs 10–13, uno por esquina con 2 cm de margen.

Cada cerdo se pinta con un color BGR exclusivo; su máscara se recupera por
igualdad exacta de color, de modo que basta un PNG por escena.
"""
import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest import mock

import cv2
import numpy as np

from app.vision import pipeline
from tests.yolo_falso import resultado_yolo_falso

DIR_GOLDEN = Path(__file__).resolve().parent
DIR_ESCENAS = DIR_GOLDEN / "escenas"
RUTA_ESPERADOS = DIR_GOLDEN / "esperados.json"
RUTA_XGBOOST = DIR_GOLDEN.parents[1] / "weights" / "modelo_peso_xgboost.json"

# --- Tablero fiducial (CV1) --------------------------------------------------
TABLERO_LADO_CM = 40.0
TABLERO_MARCADOR_CM = 12.0
TABLERO_MARGEN_CM = 2.0
TABLERO_IDS = (10, 11, 12, 13)  # sup-izq, sup-der, inf-izq, inf-der
TABLERO_DICCIONARIO = cv2.aruco.DICT_4X4_50

COLOR_PISO = (70, 90, 100)
COLOR_TABLERO = (255, 255, 255)
COLORES_CERDO = ((180, 160, 200), (150, 175, 140))

# --- Siluetas dorsales: (largo_cm, ancho_cm) ----------------------------------
TALLAS_CM: Dict[str, Tuple[float, float]] = {
    "lechon": (60.0, 20.0),
    "levante": (90.0, 28.0),
    "engorde": (115.0, 34.0),
    "corto": (90.0, 55.0),  # proporción de vista lateral/oblicua
    "diminuto": (10.0, 4.0),  # por debajo de MIN_AREA_PIXELES
    "pequeno": (40.0, 14.0),  # segundo cerdo con < 30 % del área de un engorde (V8)
}


@dataclass(frozen=True)
class Cerdo:
    talla: str
    centro_px: Tuple[int, int]
    angulo_deg: float = 0.0  # 0 = eje largo horizontal, hocico a la derecha
    confianza: float = 0.95


@dataclass(frozen=True)
class Escena:
    id: str
    descripcion: str
    ancho: int
    alto: int
    ppc: float  # px/cm reales de la imagen
    cerdos: Tuple[Cerdo, ...]
    tablero: bool = True
    con_mascara: bool = True
    usar_xgboost: bool = False
    calibracion_guardada: Optional[Dict[str, Any]] = None
    kwargs: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None  # fragmento del ValueError esperado

    @property
    def ruta_png(self) -> Path:
        return DIR_ESCENAS / f"{self.id}.png"


ESCENAS: Tuple[Escena, ...] = (
    Escena("E01", "Cenital, tablero, 1280x720, engorde (Huxley)", 1280, 720, 7.0,
           (Cerdo("engorde", (820, 420)),)),
    Escena("E02", "E01 con modelo XGBoost", 1280, 720, 7.0,
           (Cerdo("engorde", (820, 420)),), usar_xgboost=True),
    Escena("E03", "Cenital, tablero, 1280x720, lechón", 1280, 720, 9.0,
           (Cerdo("lechon", (850, 400)),)),
    Escena("E04", "Vertical 720x1280 con tablero (V1: mismo cerdo y escala que E01)", 720, 1280, 7.0,
           (Cerdo("engorde", (380, 840), angulo_deg=90.0),)),
    Escena("E05", "Móvil 3024x4032, tablero", 3024, 4032, 18.0,
           (Cerdo("engorde", (1520, 2700)),)),
    Escena("E06", "Cámara fija sin tablero ni calibración", 1280, 720, 7.0,
           (Cerdo("engorde", (640, 360)),), tablero=False,
           kwargs={"camara_id": "dahua_principal"}, error="no tiene una calibración ArUco aplicable"),
    Escena("E07", "Sin tablero, calibración guardada 6.6", 1280, 720, 7.0,
           (Cerdo("engorde", (640, 360)),), tablero=False,
           calibracion_guardada={"pixels_per_cm_base1280": 6.6, "marcador_id": 0},
           # V3: la calibración guardada solo se aplica a fotogramas de la cámara fija.
           kwargs={"camara_id": "dahua_principal"}),
    Escena("E08", "Foto subida sin tablero", 1280, 720, 7.0,
           (Cerdo("engorde", (640, 360)),), tablero=False, error="No se pudo medir la escala"),
    Escena("E09", "Silueta corta con angulo_vista=auto (V6: cenital, sin factores de vista)", 1280, 720, 7.0,
           (Cerdo("corto", (820, 400)),), kwargs={"angulo_vista": "auto"}),
    Escena("E10", "Sin máscara: bbox x FACTOR_OCUPACION_DORSAL", 1280, 720, 7.0,
           (Cerdo("engorde", (820, 420)),), con_mascara=False),
    Escena("E11", "Dos cerdos grandes (V8: multiples_cerdos)", 1280, 720, 5.0,
           (Cerdo("engorde", (800, 180), confianza=0.80), Cerdo("levante", (640, 540), confianza=0.93)),
           error="más de un cerdo"),
    Escena("E12", "Segundo cerdo < 30 % y separado: gana el central aunque tenga menor confianza", 1280, 720, 7.0,
           (Cerdo("engorde", (720, 420), confianza=0.80), Cerdo("pequeno", (1100, 120), confianza=0.95))),
    Escena("R01", "Cerdo tocando el borde con validar_bordes=True", 1280, 720, 7.0,
           (Cerdo("engorde", (1000, 420)),), kwargs={"validar_bordes": True}, error="toca el borde"),
    Escena("R02", "Cerdo por debajo de MIN_AREA_PIXELES", 1280, 720, 5.0,
           (Cerdo("diminuto", (800, 400)),), error="tamaño suficiente"),
    Escena("R03", "Cerdo pequeño en contacto con el sujeto (V8: cerdos_en_contacto)", 1280, 720, 7.0,
           (Cerdo("engorde", (720, 420), confianza=0.80), Cerdo("pequeno", (720, 591), confianza=0.95)),
           error="en contacto"),
    Escena("R04", "Vista lateral explícita (V6: vista_no_cenital)", 1280, 720, 7.0,
           (Cerdo("engorde", (820, 420)),), kwargs={"angulo_vista": "lateral"}, error="vista cenital"),
)

ESCENAS_POR_ID = {e.id: e for e in ESCENAS}

# Campos numéricos comparados con tolerancia relativa y campos exactos.
CAMPOS_NUMERICOS = (
    "peso_estimado_kg",
    "peso_huxley_referencia_kg",
    "largo_cm",
    "ancho_cm",
    "ancho_toracico_cm",
    "area_cm2",
    "pixels_per_cm_utilizado",
)
CAMPOS_EXACTOS = ("algoritmo_peso", "metodo_calibracion", "angulo_vista", "aruco_detectado")
TOLERANCIA_REL = 0.01  # criterio de aceptación de T3


# --- Dibujo ------------------------------------------------------------------
def silueta_dorsal_cm(largo_cm: float, ancho_cm: float, puntos: int = 120) -> np.ndarray:
    """Contorno dorsal centrado en el origen: cuerpo superelíptico que se afina hacia el hocico."""
    t = np.linspace(0.0, 1.0, puntos // 2)
    cuerpo = np.clip(1.0 - np.abs(2.0 * t - 1.0) ** 3, 0.0, 1.0) ** (1.0 / 3.0)
    cabeza = 1.0 - 0.45 * np.clip((t - 0.7) / 0.3, 0.0, 1.0)
    medio_ancho = 0.5 * ancho_cm * cuerpo * cabeza
    x = (t - 0.5) * largo_cm
    superior = np.stack([x, -medio_ancho], axis=1)
    inferior = np.stack([x[::-1], medio_ancho[::-1]], axis=1)
    return np.vstack([superior, inferior])


def _poligono_px(cerdo: Cerdo, ppc: float) -> np.ndarray:
    largo, ancho = TALLAS_CM[cerdo.talla]
    pts = silueta_dorsal_cm(largo, ancho) * ppc
    a = np.deg2rad(cerdo.angulo_deg)
    rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    pts = pts @ rot.T + np.asarray(cerdo.centro_px, dtype=np.float64)
    return np.round(pts).astype(np.int32)


def _dibujar_tablero(img: np.ndarray, ppc: float, origen_px: Tuple[int, int]) -> Tuple[int, int, int, int]:
    lado = int(round(TABLERO_LADO_CM * ppc))
    lado_marcador = int(round(TABLERO_MARCADOR_CM * ppc))
    margen = int(round(TABLERO_MARGEN_CM * ppc))
    x0, y0 = origen_px
    img[y0:y0 + lado, x0:x0 + lado] = COLOR_TABLERO
    diccionario = cv2.aruco.getPredefinedDictionary(TABLERO_DICCIONARIO)
    lejos = lado - margen - lado_marcador
    for marcador_id, (dx, dy) in zip(TABLERO_IDS, ((margen, margen), (lejos, margen), (margen, lejos), (lejos, lejos))):
        marcador = cv2.aruco.generateImageMarker(diccionario, marcador_id, lado_marcador)
        img[y0 + dy:y0 + dy + lado_marcador, x0 + dx:x0 + dx + lado_marcador] = marcador[..., None]
    return x0, y0, x0 + lado, y0 + lado


def renderizar(escena: Escena) -> np.ndarray:
    img = np.empty((escena.alto, escena.ancho, 3), dtype=np.uint8)
    img[:] = COLOR_PISO
    caja_tablero = None
    if escena.tablero:
        caja_tablero = _dibujar_tablero(img, escena.ppc, (20, 20))
    for cerdo, color in zip(escena.cerdos, COLORES_CERDO):
        poligono = _poligono_px(cerdo, escena.ppc)
        if caja_tablero is not None:
            x1, y1, x2, y2 = caja_tablero
            px, py = poligono[:, 0], poligono[:, 1]
            solapa = (px.min() < x2) and (px.max() > x1) and (py.min() < y2) and (py.max() > y1)
            assert not solapa, f"{escena.id}: el cerdo tapa el tablero"
        cv2.fillPoly(img, [poligono], color, lineType=cv2.LINE_8)
    return img


# --- Lectura y ejecución -----------------------------------------------------
def cargar_png(escena: Escena) -> np.ndarray:
    img = cv2.imread(str(escena.ruta_png), cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(f"Falta {escena.ruta_png}; ejecute `python -m tests.golden.generar --escenas`")
    return img


def contornos_desde_imagen(escena: Escena, img: np.ndarray) -> List[Tuple[np.ndarray, float]]:
    detecciones = []
    for cerdo, color in zip(escena.cerdos, COLORES_CERDO):
        mascara = np.all(img == np.array(color, dtype=np.uint8), axis=2).astype(np.uint8) * 255
        contornos, _ = cv2.findContours(mascara, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        assert contornos, f"{escena.id}: no se encontró la silueta de color {color}"
        principal = max(contornos, key=cv2.contourArea)
        detecciones.append((principal.reshape(-1, 2).astype(np.float32), cerdo.confianza))
    return detecciones


def cargar_xgboost():
    import xgboost as xgb

    booster = xgb.Booster()
    booster.load_model(str(RUTA_XGBOOST))
    return booster


@contextlib.contextmanager
def _dobles(escena: Escena, detecciones) -> Iterator[None]:
    resultado = resultado_yolo_falso(detecciones, con_mascara=escena.con_mascara)
    with mock.patch.object(pipeline, "predict_yolo_safe", lambda model, img_bgr, conf=0.45, **kw: resultado), \
         mock.patch.object(pipeline, "cargar_calibracion_persistente", lambda: escena.calibracion_guardada):
        yield


def ejecutar(escena: Escena, img: Optional[np.ndarray] = None) -> Dict[str, Any]:
    """Ejecuta el pipeline real sobre la escena con YOLO y la calibración en disco sustituidos."""
    img = cargar_png(escena) if img is None else img
    detecciones = contornos_desde_imagen(escena, img)
    kwargs = {"angulo_vista": "cenital", "tamano_marcador_cm": TABLERO_MARCADOR_CM, **escena.kwargs}
    xgb_model = cargar_xgboost() if escena.usar_xgboost else None
    with _dobles(escena, detecciones):
        return pipeline.ejecutar_inferencia_morfometrica_sync(model=None, img_bgr=img, xgb_model=xgb_model, **kwargs)


def resumir(resultado: Dict[str, Any]) -> Dict[str, Any]:
    campos = CAMPOS_NUMERICOS + CAMPOS_EXACTOS + ("aruco_id",)
    return {c: resultado.get(c) for c in campos}
