"""
V3 / V-12, P0-3, P0-9 — La calibración guardada pertenece a una cámara fija.

- Solo se aplica a fotogramas de la cámara fija que la generó (`camara_id`) y con su
  relación de aspecto (±1 %); la resolución puede diferir (1280x720 → 1920x1080).
- Las fotos subidas a /vision nunca la usan.
- Un JSON heredado sin `camara_id` se asigna a `CAMARA_FIJA_ID`.
- `calibrar-aruco` es por `camara_id`, guarda operador y origen, rechaza fotos con otro
  aspecto (una foto de móvil no altera la escala de la Dahua) y ya no fija una escala
  global en el gestor del stream.
"""
import json
import logging
from pathlib import Path

import numpy as np
import pytest

from app.api.v1.endpoints import pesajes
from app.core.config import settings
from app.vision import pipeline
from app.vision.dahua_stream import DahuaStreamManager
from tests.fakes import bearer, nuevo_usuario, token_acceso

API = "/api/v1/pesajes"
FIJA = "dahua_principal"
CALIB_1280 = {"pixels_per_cm_base1280": 6.6, "marcador_id": 0, "resolucion_calibracion": "1280x720"}
IMAGEN = {"file": ("foto.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}
RAIZ_BACKEND = Path(pipeline.__file__).resolve().parents[2]


def _lienzo(ancho, alto):
    return np.full((alto, ancho, 3), 255, dtype=np.uint8)


# ---------------------------------------------------------------------------
# Reglas de aplicabilidad
# ---------------------------------------------------------------------------
def test_camara_fija_por_defecto():
    assert settings.CAMARA_FIJA_ID == FIJA


@pytest.mark.parametrize(
    ("calib", "camara", "ancho", "alto", "aplicable"),
    [
        pytest.param(CALIB_1280, FIJA, 1280, 720, True, id="misma-resolucion"),
        pytest.param(CALIB_1280, FIJA, 1920, 1080, True, id="mismo-aspecto-otra-resolucion"),
        pytest.param(CALIB_1280, FIJA, 704, 576, False, id="substream-otro-aspecto"),
        pytest.param(CALIB_1280, FIJA, 720, 1280, False, id="vertical"),
        pytest.param(CALIB_1280, None, 1280, 720, False, id="foto-subida"),
        pytest.param({**CALIB_1280, "camara_id": "otra"}, FIJA, 1280, 720, False, id="otra-camara"),
        pytest.param({"pixels_per_cm_base1280": 6.6}, FIJA, 1920, 1080, True, id="heredado-sin-resolucion"),
        pytest.param(None, FIJA, 1280, 720, False, id="sin-calibracion"),
    ],
)
def test_calibracion_aplicable(calib, camara, ancho, alto, aplicable):
    assert pipeline.calibracion_aplicable(calib, camara, ancho, alto)[0] is aplicable


def test_tolerancia_de_aspecto_es_1_por_ciento():
    assert pipeline.aspecto_compatible(1280, 727, 1280, 720)  # +0.96 %
    assert not pipeline.aspecto_compatible(1280, 730, 1280, 720)  # −1.4 %


def test_json_heredado_sin_camara_id_es_de_la_camara_fija():
    assert pipeline.camara_de_calibracion({"pixels_per_cm_base1280": 6.6}) == FIJA
    assert pipeline.camara_de_calibracion({"camara_id": "otra"}) == "otra"


# ---------------------------------------------------------------------------
# resolver_escala
# ---------------------------------------------------------------------------
@pytest.fixture
def con_calibracion(monkeypatch):
    def _fijar(calib):
        monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: calib)

    return _fijar


def test_foto_subida_nunca_usa_la_calibracion_guardada(con_calibracion):
    con_calibracion(CALIB_1280)
    escala = pipeline.resolver_escala(_lienzo(1280, 720), dibujar=False, camara_id=None)
    assert escala.metodo == "fabrica_cenital"
    assert escala.base_ppc_1280 == pytest.approx(pipeline.DEFAULT_PIXELS_PER_CM_AT_1280)


def test_camara_fija_usa_su_calibracion_en_otra_resolucion(con_calibracion):
    con_calibracion(CALIB_1280)
    escala = pipeline.resolver_escala(_lienzo(1920, 1080), dibujar=False, camara_id=FIJA)
    assert escala.metodo == "aruco_guardado"
    assert escala.ppc_efectivo == pytest.approx(6.6 * 1920 / 1280)


def test_camara_fija_con_otro_aspecto_no_usa_la_calibracion_y_avisa(con_calibracion, caplog):
    con_calibracion(CALIB_1280)
    with caplog.at_level(logging.WARNING, logger="app.vision.pipeline"):
        escala = pipeline.resolver_escala(_lienzo(704, 576), dibujar=False, camara_id=FIJA)
    assert escala.metodo == "fabrica_cenital"
    assert "no aplicable" in caplog.text


def test_calibracion_de_produccion_versionada_aplica_a_la_dahua_1080p(con_calibracion):
    """weights/calibracion_camara.json (heredado, sin camara_id) sigue valiendo para la Dahua."""
    calib = json.loads((RAIZ_BACKEND / "weights" / "calibracion_camara.json").read_text(encoding="utf-8"))
    assert "camara_id" not in calib
    con_calibracion(calib)
    escala = pipeline.resolver_escala(_lienzo(1920, 1080), dibujar=False, camara_id=FIJA)
    assert escala.metodo == "aruco_guardado"
    assert escala.ppc_efectivo == pytest.approx(6.6 * 1.5)


# ---------------------------------------------------------------------------
# Archivo de calibración
# ---------------------------------------------------------------------------
def test_guardar_calibracion_registra_camara_operador_y_origen(tmp_path, monkeypatch):
    ruta = tmp_path / "calibracion" / "calibracion_camara.json"
    monkeypatch.setattr(settings, "CAMERA_CALIBRATION_PATH", str(ruta))
    pipeline.guardar_calibracion_persistente(
        6.9, 12.0, 10, "1920x1080", "DICT_4X4_50", camara_id=FIJA, operador="admin@porcitech.test", origen="camara"
    )
    datos = json.loads(ruta.read_text(encoding="utf-8"))
    for campo, valor in {
        "camara_id": FIJA,
        "resolucion_calibracion": "1920x1080",
        "diccionario_aruco": "DICT_4X4_50",
        "operador": "admin@porcitech.test",
        "origen": "camara",
        "pixels_per_cm_base1280": 6.9,
    }.items():
        assert datos[campo] == valor, campo
    assert datos["fecha_calibracion"]


# ---------------------------------------------------------------------------
# HUD del gestor Dahua (sin red ni hilos)
# ---------------------------------------------------------------------------
def test_hud_solo_usa_la_calibracion_con_su_aspecto(monkeypatch):
    import app.vision.dahua_stream as dahua_stream

    monkeypatch.setattr(dahua_stream, "cargar_calibracion_persistente", lambda: CALIB_1280)
    gestor = DahuaStreamManager()
    assert gestor.pixels_per_cm is None
    assert gestor._effective_base_ppc(1920, 1080) == pytest.approx(6.6)
    assert gestor._effective_base_ppc(704, 576) == pytest.approx(pipeline.DEFAULT_PIXELS_PER_CM_AT_1280)
    gestor.pixels_per_cm = 7.5
    assert gestor._effective_base_ppc(704, 576) == pytest.approx(7.5)
    gestor.limpiar_override_escala()
    assert gestor.pixels_per_cm is None


# ---------------------------------------------------------------------------
# POST /calibrar-aruco
# ---------------------------------------------------------------------------
@pytest.fixture
def admin(db):
    usuario = nuevo_usuario("administrador")
    db.sembrar(usuario)
    return usuario


@pytest.fixture
def guardados(monkeypatch):
    llamadas = []

    def _guardar(*args, **kwargs):
        llamadas.append((args, kwargs))
        return {"fecha_calibracion": "2026-11-30T12:00:00+00:00"}

    monkeypatch.setattr(pesajes, "guardar_calibracion_persistente", _guardar)
    return llamadas


def _foto(monkeypatch, ancho, alto):
    monkeypatch.setattr(pesajes, "decodificar_bytes_imagen_sync", lambda *a, **k: _lienzo(ancho, alto))


@pytest.mark.parametrize(("ancho", "alto"), [(720, 1280), (4032, 3024), (2048, 1536)])
def test_foto_de_movil_no_altera_la_escala_de_la_dahua(client, admin, dahua, guardados, monkeypatch, ancho, alto):
    _foto(monkeypatch, ancho, alto)
    resp = client.post(f"{API}/calibrar-aruco", files=IMAGEN, headers=bearer(token_acceso(admin)))
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "calibracion_aspecto_incompatible"
    assert guardados == []
    assert dahua.overrides_limpiados == 0 and dahua.llamadas_update_config == []


def test_foto_16_9_de_la_camara_fija_se_guarda_con_metadatos(client, admin, dahua, guardados, monkeypatch):
    _foto(monkeypatch, 1920, 1080)
    resp = client.post(f"{API}/calibrar-aruco", files=IMAGEN, headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["camara_id"] == FIJA and cuerpo["origen"] == "subida"
    (args, kwargs), = guardados
    assert args[3] == "1920x1080"
    assert kwargs == {"camara_id": FIJA, "operador": admin.email, "origen": "subida"}
    # Ya no se fija una escala global en el gestor: se descarta el override.
    assert dahua.overrides_limpiados == 1
    assert all("pixels_per_cm" not in c for c in dahua.llamadas_update_config)


def test_referencia_de_aspecto_es_el_ultimo_fotograma_de_la_camara(client, admin, dahua, guardados, monkeypatch):
    dahua.ultima_resolucion = (704, 576)
    _foto(monkeypatch, 1920, 1080)
    resp = client.post(f"{API}/calibrar-aruco", files=IMAGEN, headers=bearer(token_acceso(admin)))
    assert resp.status_code == 422 and resp.json()["codigo"] == "calibracion_aspecto_incompatible"
    _foto(monkeypatch, 704, 576)
    resp = client.post(f"{API}/calibrar-aruco", files=IMAGEN, headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text


def test_desde_camara_usa_el_fotograma_del_servidor(client, admin, dahua, guardados):
    resp = client.post(
        f"{API}/calibrar-aruco", data={"desde_camara": "true"}, headers=bearer(token_acceso(admin))
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["origen"] == "camara"
    (args, kwargs), = guardados
    assert args[3] == "1280x720" and kwargs["origen"] == "camara"


def test_desde_camara_sin_conexion_es_503(client, admin, dahua, guardados, monkeypatch):
    def _sin_camara():
        raise ConnectionError("No se pudo conectar a la cámara Dahua.")

    monkeypatch.setattr(dahua, "obtener_fotograma", _sin_camara)
    resp = client.post(f"{API}/calibrar-aruco", data={"desde_camara": "true"}, headers=bearer(token_acceso(admin)))
    assert resp.status_code == 503, resp.text
    assert guardados == []


def test_camara_desconocida_es_422(client, admin, guardados):
    resp = client.post(
        f"{API}/calibrar-aruco", files=IMAGEN, data={"camara_id": "movil"}, headers=bearer(token_acceso(admin))
    )
    assert resp.status_code == 422 and resp.json()["codigo"] == "camara_desconocida"
    assert guardados == []


def test_sin_imagen_ni_desde_camara_es_422(client, admin, guardados):
    resp = client.post(f"{API}/calibrar-aruco", data={"tamano_marcador_cm": "10"}, headers=bearer(token_acceso(admin)))
    assert resp.status_code == 422 and resp.json()["codigo"] == "imagen_requerida"


def test_estado_de_calibracion_informa_la_camara(client, admin, monkeypatch):
    monkeypatch.setattr(pesajes, "cargar_calibracion_persistente", lambda *a, **k: dict(CALIB_1280))
    resp = client.get(f"{API}/calibracion", headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    assert resp.json()["camara_id"] == FIJA


def test_vision_no_pasa_camara_y_camara_rtsp_si(client, admin, monkeypatch):
    """/vision (foto subida) infiere sin camara_id; /camara-rtsp con la cámara fija."""
    import uuid

    from tests.fakes import RESULTADO_INFERENCIA

    llamadas = []

    def _inferir(*args, **kwargs):
        llamadas.append(kwargs.get("camara_id"))
        return dict(RESULTADO_INFERENCIA)

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferir)
    monkeypatch.setattr(pesajes, "capturar_fotograma_v380_sync", lambda *a, **k: _lienzo(1280, 720))
    monkeypatch.setattr(settings, "DAHUA_RTSP_URL", "rtsp://192.0.2.10:554/cam/realmonitor?channel=1&subtype=0")
    monkeypatch.setattr(pesajes, "_validar_camara", _async_identidad)
    headers = bearer(token_acceso(admin))
    resp = client.post(f"{API}/vision", files=IMAGEN, data={"persistir": "false"}, headers=headers)
    assert resp.status_code == 200, resp.text
    resp = client.post(
        f"{API}/camara-rtsp", json={"id_cerdo": str(uuid.uuid4()), "persistir": False}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert llamadas == [None, FIJA]


async def _async_identidad(valor, **kwargs):
    return valor
