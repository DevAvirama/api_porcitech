"""
V5 / A-06, V-06 — El peso del HUD en vivo es el que se guarda.

El HUD (`DahuaStreamManager._procesar_morfometria_en_vivo`) y la captura
(`capture_snapshot`) usan la misma función (`pipeline.analizar_fotograma`): ArUco,
calibración de la cámara fija, vista cenital, reglas de escena de V8 y YOLO con `conf`
0,45 e `imgsz` 640. Para el mismo fotograma, el peso difiere ≤ 1 % (de hecho es igual),
y si la captura rechazaría el fotograma, el HUD no muestra peso sino el mismo motivo.

YOLO se sustituye por las detecciones de las escenas doradas; no hay red ni hilos.
"""
from dataclasses import replace

import pytest

import app.vision.dahua_stream as dahua_stream
from app.core.config import settings
from app.vision import pipeline
from app.vision.dahua_stream import DahuaStreamManager
from tests.golden.escenas import ESCENAS_POR_ID, cargar_png, contornos_desde_imagen
from tests.yolo_falso import resultado_yolo_falso

TOLERANCIA = 0.01


@pytest.fixture
def gestor():
    g = DahuaStreamManager()
    g.yolo_model = object()
    return g


@pytest.fixture
def preparar(monkeypatch, gestor):
    """Fija la escena (detecciones de YOLO + calibración guardada) y devuelve el fotograma."""
    llamadas_yolo = []

    def _preparar(escena, calibracion="de_la_escena"):
        img = cargar_png(escena)
        detecciones = contornos_desde_imagen(escena, img)
        resultado = resultado_yolo_falso(detecciones, con_mascara=escena.con_mascara)

        def _yolo(model, img_bgr, conf=0.45, imgsz=None, **kwargs):
            llamadas_yolo.append({"conf": conf, "imgsz": imgsz})
            return resultado

        calib = escena.calibracion_guardada if calibracion == "de_la_escena" else calibracion
        monkeypatch.setattr(pipeline, "predict_yolo_safe", _yolo)
        monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: calib)
        monkeypatch.setattr(gestor, "obtener_fotograma", lambda *a, **k: img.copy())
        return img

    _preparar.llamadas_yolo = llamadas_yolo
    return _preparar


def _hud(gestor, img):
    _, metricas = gestor._procesar_morfometria_en_vivo(img.copy())
    return metricas


@pytest.mark.parametrize(
    ("eid", "metodo"),
    [
        ("E01", "aruco_en_vivo"),
        ("E03", "aruco_en_vivo"),
        ("E07", "aruco_guardado"),
        ("E10", "aruco_en_vivo"),
        ("E12", "aruco_en_vivo"),
    ],
)
def test_peso_del_hud_igual_al_guardado(gestor, preparar, eid, metodo):
    img = preparar(ESCENAS_POR_ID[eid])
    metricas = _hud(gestor, img)
    captura = gestor.capture_snapshot(gestor.yolo_model)
    assert metricas["detectado"] is True, metricas
    assert metricas["peso_estimado_kg"] == pytest.approx(captura["peso_estimado_kg"], rel=TOLERANCIA)
    assert metricas["metodo_calibracion"] == captura["metodo_calibracion"] == metodo
    assert metricas["area_cm2"] == pytest.approx(captura["area_cm2"], rel=TOLERANCIA)
    assert metricas["motivo_rechazo"] is None


def test_hud_y_captura_usan_el_mismo_umbral_e_imgsz(gestor, preparar):
    img = preparar(ESCENAS_POR_ID["E01"])
    _hud(gestor, img)
    gestor.capture_snapshot(gestor.yolo_model)
    assert preparar.llamadas_yolo == [{"conf": 0.45, "imgsz": 640}] * 2


@pytest.mark.parametrize(
    ("eid", "codigo"),
    [("E11", "multiples_cerdos"), ("R03", "cerdos_en_contacto"), ("R01", "cerdo_en_borde"), ("R02", "area_insuficiente")],
)
def test_hud_muestra_el_mismo_rechazo_que_la_captura(gestor, preparar, eid, codigo):
    img = preparar(ESCENAS_POR_ID[eid])
    metricas = _hud(gestor, img)
    assert metricas["detectado"] is False and metricas["peso_estimado_kg"] is None
    assert metricas["motivo_rechazo"] == codigo
    with pytest.raises(pipeline.RechazoVision) as info:
        gestor.capture_snapshot(gestor.yolo_model)
    assert info.value.codigo == codigo


def test_validar_bordes_false_en_la_captura_no_evita_el_rechazo(gestor, preparar):
    img = preparar(ESCENAS_POR_ID["R01"])
    assert _hud(gestor, img)["motivo_rechazo"] == "cerdo_en_borde"
    with pytest.raises(pipeline.RechazoVision):
        gestor.capture_snapshot(gestor.yolo_model, None, False)


def test_hud_y_captura_no_usan_calibracion_con_otro_aspecto(gestor, preparar):
    escena = ESCENAS_POR_ID["E07"]
    img = preparar(escena, calibracion={"pixels_per_cm_base1280": 6.6, "resolucion_calibracion": "704x576"})
    metricas = _hud(gestor, img)
    captura = gestor.capture_snapshot(gestor.yolo_model)
    assert metricas["metodo_calibracion"] == captura["metodo_calibracion"] == "fabrica_cenital"
    assert metricas["peso_estimado_kg"] == pytest.approx(captura["peso_estimado_kg"], rel=TOLERANCIA)


def test_override_de_stream_config_se_aplica_igual_en_hud_y_captura(gestor, preparar):
    img = preparar(replace(ESCENAS_POR_ID["E07"], calibracion_guardada=None))
    gestor.pixels_per_cm = 7.0
    metricas = _hud(gestor, img)
    captura = gestor.capture_snapshot(gestor.yolo_model)
    assert metricas["metodo_calibracion"] == captura["metodo_calibracion"] == "manual_parametro"
    assert metricas["peso_estimado_kg"] == pytest.approx(captura["peso_estimado_kg"], rel=TOLERANCIA)
    # El override de la petición manda sobre el de /stream/config.
    assert gestor.capture_snapshot(gestor.yolo_model, 6.0)["pixels_per_cm_utilizado"] == pytest.approx(6.0)


def test_captura_fuerza_vista_cenital_sin_modo_movil_y_camara_fija(gestor, monkeypatch):
    recibidos = {}

    def _inferir(**kwargs):
        recibidos.update(kwargs)
        return {"peso_estimado_kg": 80.0}

    monkeypatch.setattr(dahua_stream, "ejecutar_inferencia_morfometrica_sync", _inferir)
    monkeypatch.setattr(gestor, "obtener_fotograma", lambda *a, **k: object())
    gestor.capture_snapshot(gestor.yolo_model)
    assert recibidos["angulo_vista"] == "cenital"
    assert recibidos["modo_movil"] is False
    assert recibidos["camara_id"] == settings.CAMARA_FIJA_ID
    assert recibidos["conf_threshold"] == 0.45


def test_hud_sin_cerdo_busca_silueta(gestor, monkeypatch):
    import numpy as np

    monkeypatch.setattr(pipeline, "predict_yolo_safe", lambda *a, **k: resultado_yolo_falso([]))
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: None)
    metricas = _hud(gestor, np.zeros((720, 1280, 3), dtype=np.uint8))
    assert metricas["motivo_rechazo"] == "sin_deteccion"
    assert metricas["mensaje"] == "Buscando silueta dorsal de porcino..."
