"""
S7 / A-09 — Timeouts y executor dedicado para la IA.

- `EjecutorIA`: hilos propios (`porcitech-ia-*`), cola acotada (503 inmediato al
  llenarse) y `asyncio.wait_for` (503 + `Retry-After` al vencer el plazo); la
  plaza se libera cuando el hilo termina, no cuando el cliente deja de esperar.
- Endpoints de pesaje: 503 con `Retry-After` en menos de timeout + margen y la
  API (`/health`) sigue respondiendo con la IA bloqueada.
- Captura RTSP: FFmpeg con `timeout` (no `stimeout`) y CAP_PROP_*_TIMEOUT_MSEC.
- La inferencia del MJPEG se pausa durante una captura.
"""
import asyncio
import os
import threading
import time
import uuid

import numpy as np
import pytest

from app.core import ia_executor
from app.core.config import settings
from app.core.ia_executor import EjecutorIA, IAOcupada, IATiempoAgotado
from tests.fakes import RESULTADO_INFERENCIA, bearer, nuevo_usuario, token_acceso

API = "/api/v1"
JPEG = b"\xff\xd8\xff\xe0prueba"  # el decodificador es un doble en `client`


# ---------------------------------------------------------------------------
# EjecutorIA
# ---------------------------------------------------------------------------
def test_ejecuta_en_hilo_dedicado():
    ejecutor = EjecutorIA(1, 0)
    try:
        nombre = asyncio.run(ejecutor.ejecutar(lambda: threading.current_thread().name, timeout=5))
        assert nombre.startswith(ia_executor.PREFIJO_HILOS_IA)
        assert ejecutor.en_curso == 0
    finally:
        ejecutor.cerrar()


def test_propaga_excepciones_de_la_inferencia():
    ejecutor = EjecutorIA(1, 0)

    def _falla():
        raise ValueError("sin cerdo")

    try:
        with pytest.raises(ValueError, match="sin cerdo"):
            asyncio.run(ejecutor.ejecutar(_falla, timeout=5))
        assert ejecutor.en_curso == 0
    finally:
        ejecutor.cerrar()


def test_timeout_responde_a_tiempo_y_libera_la_plaza_al_terminar_el_hilo():
    ejecutor = EjecutorIA(1, 0)
    liberar = threading.Event()
    try:
        inicio = time.monotonic()
        with pytest.raises(IATiempoAgotado) as exc:
            asyncio.run(ejecutor.ejecutar(liberar.wait, 10, timeout=0.2))
        assert time.monotonic() - inicio < 1.5
        assert exc.value.retry_after == 1

        # El hilo sigue ocupado: la plaza no se ha liberado y un nuevo trabajo se rechaza.
        assert ejecutor.en_curso == 1
        with pytest.raises(IAOcupada):
            asyncio.run(ejecutor.ejecutar(lambda: 1, timeout=1))

        liberar.set()
        for _ in range(100):
            if ejecutor.en_curso == 0:
                break
            time.sleep(0.01)
        assert ejecutor.en_curso == 0
        assert asyncio.run(ejecutor.ejecutar(lambda: 42, timeout=1)) == 42
    finally:
        liberar.set()
        ejecutor.cerrar()


def test_cola_llena_rechaza_al_instante():
    ejecutor = EjecutorIA(max_workers=1, max_cola=2)
    liberar = threading.Event()

    async def _escenario():
        tareas = [asyncio.create_task(ejecutor.ejecutar(liberar.wait, 10, timeout=5)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert ejecutor.en_curso == 3
        inicio = time.monotonic()
        with pytest.raises(IAOcupada) as exc:
            await ejecutor.ejecutar(lambda: 1, timeout=5)
        assert time.monotonic() - inicio < 0.1
        assert exc.value.retry_after == 5
        liberar.set()
        return await asyncio.gather(*tareas)

    try:
        assert asyncio.run(_escenario()) == [True, True, True]
        assert ejecutor.en_curso == 0
    finally:
        liberar.set()
        ejecutor.cerrar()


def test_timeout_por_defecto_es_30_s():
    assert settings.IA_TIMEOUT_SECONDS == 30.0


def test_ejecutor_de_captura_rtsp_separado_del_de_ia():
    assert ia_executor.ejecutor_captura is not ia_executor.ejecutor_ia
    assert ia_executor.ejecutor_captura.prefijo_hilos == "porcitech-rtsp"
    ejecutor = EjecutorIA(1, 0, prefijo_hilos="prueba-rtsp", mensaje_timeout="cámara muda {timeout:.0f}")
    try:
        with pytest.raises(IATiempoAgotado, match="cámara muda 0"):
            asyncio.run(ejecutor.ejecutar(time.sleep, 1.0, timeout=0.1))
    finally:
        ejecutor.cerrar()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@pytest.fixture
def ia_bloqueada(client, db, monkeypatch):
    """Executor de 1 plaza, timeout de 0.3 s y una inferencia que no termina hasta `liberar`."""
    from app.api.v1.endpoints import pesajes

    ejecutor = EjecutorIA(max_workers=1, max_cola=0)
    liberar = threading.Event()
    llamadas = []

    def _inferencia_lenta(*args, **kwargs):
        llamadas.append(threading.current_thread().name)
        liberar.wait(10)
        return dict(RESULTADO_INFERENCIA)

    monkeypatch.setattr(pesajes, "ejecutor_ia", ejecutor)
    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferencia_lenta)
    monkeypatch.setattr(settings, "IA_TIMEOUT_SECONDS", 0.3)
    usuario = nuevo_usuario("operario")
    db.sembrar(usuario)
    try:
        yield client, bearer(token_acceso(usuario)), ejecutor, llamadas
    finally:
        liberar.set()
        ejecutor.cerrar()


def _post_vision(client, headers):
    return client.post(
        f"{API}/pesajes/vision",
        files={"file": ("foto.jpg", JPEG, "image/jpeg")},
        data={"persistir": "false"},
        headers=headers,
    )


def test_vision_503_con_retry_after_si_la_ia_no_termina(ia_bloqueada):
    client, headers, _, llamadas = ia_bloqueada
    inicio = time.monotonic()
    resp = _post_vision(client, headers)
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "1"
    assert time.monotonic() - inicio < 2.0
    assert llamadas and llamadas[0].startswith(ia_executor.PREFIJO_HILOS_IA)


def test_health_responde_con_la_ia_bloqueada(ia_bloqueada):
    client, headers, ejecutor, _ = ia_bloqueada
    assert _post_vision(client, headers).status_code == 503
    assert ejecutor.en_curso == 1  # el hilo de IA sigue ocupado
    inicio = time.monotonic()
    resp = client.get("/health")
    assert resp.status_code == 200, resp.text
    assert time.monotonic() - inicio < 1.0


def test_vision_503_inmediato_con_la_cola_llena(ia_bloqueada):
    client, headers, ejecutor, llamadas = ia_bloqueada
    assert _post_vision(client, headers).status_code == 503  # ocupa la única plaza
    inicio = time.monotonic()
    resp = _post_vision(client, headers)
    assert resp.status_code == 503
    assert "Retry-After" in resp.headers
    assert time.monotonic() - inicio < 0.3
    assert len(llamadas) == 1  # la segunda petición no llegó a la IA


def test_vision_pausa_la_inferencia_en_vivo(client, db, dahua):
    usuario = nuevo_usuario("operario")
    db.sembrar(usuario)
    resp = _post_vision(client, bearer(token_acceso(usuario)))
    assert resp.status_code == 200, resp.text
    assert dahua.pausas == 1


def test_capturar_en_vivo_503_si_la_captura_no_termina(ia_bloqueada, dahua, monkeypatch, db):
    client, headers, _, _ = ia_bloqueada
    liberar = threading.Event()
    monkeypatch.setattr(dahua, "capture_snapshot", lambda *a, **k: liberar.wait(10))
    try:
        resp = client.post(
            f"{API}/pesajes/capturar-en-vivo",
            json={"id_cerdo": str(uuid.uuid4()), "corral_id": str(uuid.uuid4()), "persistir": False},
            headers=headers,
        )
        assert resp.status_code == 503, resp.text
        assert "Retry-After" in resp.headers
    finally:
        liberar.set()


def test_camara_rtsp_503_si_la_camara_no_responde(client, db, monkeypatch):
    from app.api.v1.endpoints import pesajes

    async def _camara_permitida(valor, *, es_url=False):
        return valor

    ejecutor = EjecutorIA(1, 0, prefijo_hilos="prueba-rtsp")
    monkeypatch.setattr(pesajes, "ejecutor_captura", ejecutor)
    monkeypatch.setattr(pesajes, "_validar_camara", _camara_permitida)
    monkeypatch.setattr(settings, "DAHUA_RTSP_URL", "rtsp://192.0.2.10:554/cam")
    monkeypatch.setattr(settings, "RTSP_CAPTURA_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(pesajes, "capturar_fotograma_v380_sync", lambda url: time.sleep(2))
    usuario = nuevo_usuario("operario")
    db.sembrar(usuario)

    inicio = time.monotonic()
    resp = client.post(
        f"{API}/pesajes/camara-rtsp",
        json={"id_cerdo": str(uuid.uuid4()), "corral_id": str(uuid.uuid4()), "persistir": False},
        headers=bearer(token_acceso(usuario)),
    )
    assert resp.status_code == 503, resp.text
    assert resp.headers["Retry-After"] == "1"
    assert time.monotonic() - inicio < 1.5
    ejecutor.cerrar()


# ---------------------------------------------------------------------------
# RTSP / FFmpeg
# ---------------------------------------------------------------------------
def test_opciones_ffmpeg_usan_timeout_y_no_stimeout():
    from app.vision import dahua_stream, rtsp_client  # noqa: F401 (ambos fijan la variable al importarse)

    opciones = os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"]
    assert "stimeout" not in opciones
    assert "rtsp_transport;tcp" in opciones
    assert f"timeout;{settings.RTSP_OPEN_TIMEOUT_MS * 1000}" in opciones


class _CapturaFalsa:
    def __init__(self, url, api, params):
        self.url, self.api, self.params = url, api, params
        self.propiedades = {}
        self.liberada = False

    def set(self, prop, valor):
        self.propiedades[prop] = valor

    def isOpened(self):
        return False

    def release(self):
        self.liberada = True


def test_abrir_captura_rtsp_fija_timeouts_de_apertura_y_lectura(monkeypatch):
    import cv2

    from app.vision import rtsp_client

    creadas = []

    def _fabrica(url, api, params):
        creadas.append(_CapturaFalsa(url, api, params))
        return creadas[-1]

    monkeypatch.setattr(rtsp_client.cv2, "VideoCapture", _fabrica)
    with pytest.raises(ConnectionError):
        rtsp_client.capturar_fotograma_dahua_sync("rtsp://usuario:clave@192.0.2.10:554/cam")

    cap = creadas[0]
    params = dict(zip(cap.params[::2], cap.params[1::2]))
    assert cap.api == cv2.CAP_FFMPEG
    assert params[cv2.CAP_PROP_OPEN_TIMEOUT_MSEC] == settings.RTSP_OPEN_TIMEOUT_MS
    assert params[cv2.CAP_PROP_READ_TIMEOUT_MSEC] == settings.RTSP_READ_TIMEOUT_MS
    assert cap.propiedades[cv2.CAP_PROP_BUFFERSIZE] == 1
    assert cap.liberada


# ---------------------------------------------------------------------------
# Pausa de la inferencia en vivo
# ---------------------------------------------------------------------------
def test_pausa_inferencia_en_vivo_anidada():
    from app.vision.dahua_stream import DahuaStreamManager

    manager = DahuaStreamManager()
    assert not manager.inferencia_en_vivo_pausada
    with manager.pausa_inferencia_en_vivo():
        with manager.pausa_inferencia_en_vivo():
            assert manager.inferencia_en_vivo_pausada
        assert manager.inferencia_en_vivo_pausada
    assert not manager.inferencia_en_vivo_pausada


def test_capture_snapshot_pausa_el_hilo_en_vivo(monkeypatch):
    from app.vision.dahua_stream import DahuaStreamManager

    manager = DahuaStreamManager()
    vistos = []
    monkeypatch.setattr(manager, "_capture_snapshot", lambda *a: vistos.append(manager.inferencia_en_vivo_pausada) or {})
    manager.capture_snapshot(object())
    assert vistos == [True]
    assert not manager.inferencia_en_vivo_pausada


def test_hilo_en_vivo_no_infiere_durante_la_pausa(monkeypatch):
    from app.vision.dahua_stream import DahuaStreamManager

    manager = DahuaStreamManager()
    manager.yolo_model = object()
    manager.raw_frame = np.zeros((8, 8, 3), dtype=np.uint8)
    manager.connected = True
    inferencias = []
    monkeypatch.setattr(
        manager, "_procesar_morfometria_en_vivo", lambda frame: inferencias.append(1) or (frame, {})
    )

    manager._running = True
    hilo = threading.Thread(target=manager._inference_loop, daemon=True)
    try:
        with manager.pausa_inferencia_en_vivo():
            hilo.start()
            time.sleep(0.3)
            assert inferencias == []
        for _ in range(100):
            if inferencias:
                break
            time.sleep(0.01)
        assert inferencias
    finally:
        manager._running = False
        manager._stop_event.set()
        hilo.join(timeout=2)
