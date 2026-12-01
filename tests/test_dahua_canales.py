"""
V10 / M-08 — Canal térmico y capturas que no tocan el stream en vivo.

- Captura en el canal 2 (térmico) → 422 `canal_termico` (`/capturar-en-vivo`, y
  `/camara-rtsp` si `DAHUA_RTSP_URL` apunta al canal 2). El HUD no infiere en el térmico.
- Una captura nunca llama a `update_config`: si el canal/subtipo pedido no es el del
  stream activo, se abre una conexión RTSP puntual y el MJPEG sigue igual (ver el
  térmico y capturar en el canal 1 no reinicia el stream).
"""
import uuid

import numpy as np
import pytest

import app.vision.dahua_stream as dahua_stream
from app.api.v1.endpoints import pesajes
from app.core.config import settings
from app.vision import pipeline
from app.vision.dahua_stream import DahuaStreamManager
from tests.fakes import bearer, nuevo_usuario, token_acceso

API = "/api/v1/pesajes"


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@pytest.fixture
def headers(db):
    operario = nuevo_usuario("operario")
    db.sembrar(operario)
    return bearer(token_acceso(operario))


def _capturar(client, headers, **extra):
    return client.post(
        f"{API}/capturar-en-vivo",
        json={"id_cerdo": str(uuid.uuid4()), "persistir": False, **extra},
        headers=headers,
    )


def test_captura_en_canal_termico_da_422(client, headers, dahua):
    resp = _capturar(client, headers, channel=2)
    assert resp.status_code == 422, resp.text
    cuerpo = resp.json()
    assert cuerpo["codigo"] == cuerpo["motivo_rechazo"] == "canal_termico"
    assert "térmico" in cuerpo["detail"]
    assert dahua.capturas == [] and dahua.llamadas_update_config == []


@pytest.mark.parametrize(("canal", "subtipo"), [(1, 0), (1, 1), (None, None)])
def test_captura_no_cambia_la_configuracion_del_stream(client, headers, dahua, canal, subtipo):
    resp = _capturar(client, headers, channel=canal, subtype=subtipo)
    assert resp.status_code == 200, resp.text
    assert dahua.llamadas_update_config == []
    (captura,) = dahua.capturas
    assert (captura["channel"], captura["subtype"]) == (canal, subtipo)


def test_rechazo_canal_termico_dentro_de_la_captura_da_422(client, headers, dahua, monkeypatch):
    def _termico(*args, **kwargs):
        raise pipeline.RechazoVision("canal_termico", dahua_stream.MENSAJE_CANAL_TERMICO)

    monkeypatch.setattr(dahua, "capture_snapshot", _termico)
    resp = _capturar(client, headers, channel=None)
    assert resp.status_code == 422 and resp.json()["motivo_rechazo"] == "canal_termico"


async def _identidad(valor, **kwargs):
    return valor


@pytest.mark.parametrize(("canal", "esperado"), [(2, 422), (1, 200)])
def test_camara_rtsp_en_canal_termico_da_422(client, headers, monkeypatch, canal, esperado):
    monkeypatch.setattr(
        settings, "DAHUA_RTSP_URL", f"rtsp://192.0.2.10:554/cam/realmonitor?channel={canal}&subtype=0"
    )
    monkeypatch.setattr(pesajes, "_validar_camara", _identidad)
    monkeypatch.setattr(pesajes, "capturar_fotograma_v380_sync", lambda *a, **k: np.zeros((720, 1280, 3), np.uint8))
    resp = client.post(f"{API}/camara-rtsp", json={"id_cerdo": str(uuid.uuid4()), "persistir": False}, headers=headers)
    assert resp.status_code == esperado, resp.text
    if esperado == 422:
        assert resp.json()["codigo"] == "canal_termico"


@pytest.mark.parametrize(
    ("url", "canal"),
    [
        ("rtsp://h:554/cam/realmonitor?channel=2&subtype=0", 2),
        ("rtsp://u:p@h:554/cam/realmonitor?subtype=1&channel=1", 1),
        ("rtsp://h:554/stream1", None),
        ("rtsp://h/cam?channel=x", None),
    ],
)
def test_canal_de_url_rtsp(url, canal):
    assert pesajes._canal_de_url_rtsp(url) == canal


# ---------------------------------------------------------------------------
# Gestor Dahua (sin red: captura RTSP falsa)
# ---------------------------------------------------------------------------
class _CapturaFalsa:
    def __init__(self, frame):
        self._frame = frame

    def isOpened(self):
        return True

    def grab(self):
        return True

    def retrieve(self):
        return True, self._frame.copy()

    def read(self):
        return True, self._frame.copy()

    def release(self):
        pass


@pytest.fixture
def gestor(monkeypatch):
    g = DahuaStreamManager()
    g.camera_ip = "192.0.2.10"
    urls = []

    def _abrir(url, *args, **kwargs):
        urls.append(url)
        return _CapturaFalsa(np.full((576, 704, 3), 7, dtype=np.uint8))

    monkeypatch.setattr(dahua_stream, "abrir_captura_rtsp", _abrir)
    monkeypatch.setattr(g, "restart", lambda: pytest.fail("una captura no debe reiniciar el stream"))
    g.urls_rtsp = urls
    return g


def _stream_activo(g, canal, subtipo, frame):
    import time

    g.channel, g.subtype = canal, subtipo
    g.connected = True
    g.raw_frame = frame
    g.last_frame_time = time.time()
    g.ultima_resolucion = (frame.shape[1], frame.shape[0])


def test_viendo_el_termico_capturar_canal_1_abre_rtsp_puntual_sin_reiniciar(gestor):
    _stream_activo(gestor, 2, 0, np.zeros((1080, 1920, 3), dtype=np.uint8))
    frame = gestor.obtener_fotograma(1, 1)
    assert frame.shape == (576, 704, 3)
    (url,) = gestor.urls_rtsp
    assert "channel=1&subtype=1" in url
    assert (gestor.channel, gestor.subtype) == (2, 0)
    # La referencia de aspecto (V3) sigue siendo la del stream activo, no la del puntual.
    assert gestor.ultima_resolucion == (1920, 1080)


def test_mismo_stream_fresco_usa_el_fotograma_en_vivo(gestor):
    vivo = np.full((1080, 1920, 3), 3, dtype=np.uint8)
    _stream_activo(gestor, 1, 0, vivo)
    assert np.array_equal(gestor.obtener_fotograma(1, 0), vivo)
    assert np.array_equal(gestor.obtener_fotograma(), vivo)
    assert gestor.urls_rtsp == []


def test_sin_canal_explicito_y_stream_termico_se_rechaza(gestor):
    _stream_activo(gestor, 2, 0, np.zeros((1080, 1920, 3), dtype=np.uint8))
    with pytest.raises(pipeline.RechazoVision) as info:
        gestor.obtener_fotograma()
    assert info.value.codigo == "canal_termico"
    with pytest.raises(pipeline.RechazoVision):
        gestor.capture_snapshot(object())
    assert gestor.urls_rtsp == []


def test_hud_no_infiere_en_el_canal_termico(gestor, monkeypatch):
    gestor.channel = 2
    gestor.yolo_model = object()
    monkeypatch.setattr(pipeline, "predict_yolo_safe", lambda *a, **k: pytest.fail("sin YOLO en el térmico"))
    _, metricas = gestor._procesar_morfometria_en_vivo(np.zeros((720, 1280, 3), dtype=np.uint8))
    assert metricas["detectado"] is False
    assert metricas["motivo_rechazo"] == "canal_termico"
