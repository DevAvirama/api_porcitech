"""
T1 / P0-10 — Invariancia de la escala métrica ArUco frente a la resolución.

Se renderiza un marcador ArUco sintético a un px/cm conocido y un "cerdo"
rectangular de largo conocido; YOLO se sustituye por un doble que devuelve esa
máscara. El largo en cm que reporta `ejecutar_inferencia_morfometrica_sync`
debe ser el real (±0.5 %) en 1280x720, 720x1280 y 3024x4032.

Las resoluciones verticales fallaban por el defecto V-01 (normalización por
ancho y desnormalización por lado mayor). V1 (Ola 3) lo corrige con
`pipeline.resolver_escala`: con ArUco se usa el px/cm medido en la propia imagen.
"""
import cv2
import numpy as np
import pytest

from app.core.config import settings
from app.vision import pipeline
from tests.yolo_falso import resultado_yolo_falso

# Marcador grande para que el sesgo de ±1 px del detector (esquinas en el centro
# del píxel de borde) quede por debajo de la tolerancia.
TAMANO_MARCADOR_CM = 25.0
LARGO_CERDO_CM = 60.0
ANCHO_CERDO_CM = 22.0
TOLERANCIA_REL = 0.005  # ±0.5 %

def _resultado_yolo_falso(contorno):
    return resultado_yolo_falso([(contorno, 0.95)])


def _escena_sintetica(ancho, alto, ppc, cerdo_vertical):
    """Devuelve (imagen BGR, contorno del cerdo) con un marcador ArUco a `ppc` px/cm."""
    img = np.full((alto, ancho, 3), 255, dtype=np.uint8)

    lado_marcador_px = int(round(TAMANO_MARCADOR_CM * ppc))
    diccionario = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    marcador = cv2.aruco.generateImageMarker(diccionario, 7, lado_marcador_px)
    margen = lado_marcador_px // 4
    img[margen:margen + lado_marcador_px, margen:margen + lado_marcador_px] = marcador[..., None]

    largo_px = int(round(LARGO_CERDO_CM * ppc))
    ancho_px = int(round(ANCHO_CERDO_CM * ppc))
    w, h = (ancho_px, largo_px) if cerdo_vertical else (largo_px, ancho_px)
    x1 = (ancho - w) // 2
    y1 = alto - h - margen
    x2, y2 = x1 + w, y1 + h
    assert y1 > margen + lado_marcador_px or x1 > margen + lado_marcador_px, "el cerdo tapa el marcador"
    # Silueta de exactamente w x h píxeles; el contorno se extrae como lo haría
    # una máscara de segmentación (centros de los píxeles de borde).
    mascara = np.zeros((alto, ancho), dtype=np.uint8)
    cv2.rectangle(mascara, (x1, y1), (x2 - 1, y2 - 1), 255, thickness=-1)
    img[mascara > 0] = (170, 170, 170)
    contornos, _ = cv2.findContours(mascara, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return img, contornos[0].reshape(-1, 2).astype(np.float32)


@pytest.mark.parametrize(
    ("ancho", "alto", "ppc", "cerdo_vertical"),
    [
        pytest.param(1280, 720, 12.0, False, id="1280x720-horizontal"),
        pytest.param(720, 1280, 10.0, True, id="720x1280-vertical"),
        pytest.param(3024, 4032, 30.0, False, id="3024x4032-vertical"),
    ],
)
def test_largo_cm_invariante_a_la_resolucion(monkeypatch, ancho, alto, ppc, cerdo_vertical):
    img, contorno = _escena_sintetica(ancho, alto, ppc, cerdo_vertical)

    monkeypatch.setattr(
        pipeline,
        "predict_yolo_safe",
        lambda model, img_bgr, conf=0.45, **kw: _resultado_yolo_falso(contorno),
    )
    # Aisla la prueba de cualquier calibración persistida en disco.
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: None)

    resultado = pipeline.ejecutar_inferencia_morfometrica_sync(
        model=None,
        img_bgr=img,
        xgb_model=None,
        tamano_marcador_cm=TAMANO_MARCADOR_CM,
        angulo_vista="cenital",
        modo_movil=False,
    )

    assert resultado["aruco_detectado"] is True, "el marcador sintético debe detectarse"
    assert resultado["metodo_calibracion"] == "aruco_en_vivo"
    assert resultado["largo_cm"] == pytest.approx(LARGO_CERDO_CM, rel=TOLERANCIA_REL)
    assert resultado["ancho_cm"] == pytest.approx(ANCHO_CERDO_CM, rel=TOLERANCIA_REL * 2)


def test_v1_escala_aruco_es_la_medida_en_la_imagen(monkeypatch):
    """V1: con marcador, `pixels_per_cm_utilizado` es el px/cm medido, sin factores de resolución."""
    img, contorno = _escena_sintetica(720, 1280, 10.0, True)
    monkeypatch.setattr(pipeline, "predict_yolo_safe", lambda model, img_bgr, conf=0.45, **kw: _resultado_yolo_falso(contorno))
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: None)
    resultado = pipeline.ejecutar_inferencia_morfometrica_sync(
        model=None, img_bgr=img, tamano_marcador_cm=TAMANO_MARCADOR_CM, angulo_vista="cenital"
    )
    assert resultado["pixels_per_cm_utilizado"] == pytest.approx(10.0, rel=TOLERANCIA_REL)


def test_resolver_escala_base1280_se_convierte_por_el_ancho(monkeypatch):
    """Override y calibración guardada están referidos a 1280 px de ancho (como se guardan)."""
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: {"pixels_per_cm_base1280": 6.6})
    lienzo = np.full((1080, 1920, 3), 255, dtype=np.uint8)
    escala = pipeline.resolver_escala(
        lienzo, pixels_per_cm_override=None, dibujar=False, camara_id=settings.CAMARA_FIJA_ID
    )
    assert escala.metodo == "aruco_guardado"
    assert escala.ppc_efectivo == pytest.approx(6.6 * 1920 / 1280)
    escala = pipeline.resolver_escala(lienzo, pixels_per_cm_override=7.0, dibujar=False)
    assert escala.metodo == "manual_parametro"
    assert escala.ppc_efectivo == pytest.approx(7.0 * 1920 / 1280)
