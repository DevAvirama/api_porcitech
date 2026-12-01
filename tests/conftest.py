"""Configuración común de pytest para porcitech-backend."""
import sys
from pathlib import Path

import numpy as np
import pytest

# Permite `import app...` al ejecutar pytest desde la raíz del repositorio.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def db():
    from tests.fakes import FakeSession

    return FakeSession()


@pytest.fixture
def persistencia_ia_habilitada(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WEB_PESAJE_FOTO_HABILITADO", True)
    monkeypatch.setattr(settings, "MOVIL_PESAJE_IA_PERSISTIR", True)


@pytest.fixture
def dahua(monkeypatch):
    """Sustituye toda la E/S de visión: cámara, RTSP, YOLO y archivo de calibración."""
    from app.api.v1.endpoints import pesajes
    from tests.fakes import RESULTADO_INFERENCIA, FakeDahuaManager

    manager = FakeDahuaManager()
    monkeypatch.setattr(pesajes, "dahua_stream_manager", manager)
    monkeypatch.setattr(
        pesajes, "ejecutar_inferencia_morfometrica_sync", lambda *a, **k: dict(RESULTADO_INFERENCIA)
    )
    monkeypatch.setattr(
        pesajes, "decodificar_bytes_imagen_sync", lambda *a, **k: np.zeros((48, 64, 3), dtype=np.uint8)
    )
    monkeypatch.setattr(
        pesajes,
        "detectar_marcador_aruco",
        lambda *a, **k: {
            "pixels_per_cm_base1280": 15.2,
            "pixels_per_cm_medido": 15.2,
            "marcador_id": 0,
            "diccionario": "DICT_4X4_50",
        },
    )

    # Nunca escribir weights/calibracion_camara.json desde una prueba.
    def _guardar_falso(*args, **kwargs):
        return {"fecha_calibracion": "2026-11-01T12:00:00+00:00"}

    monkeypatch.setattr(pesajes, "guardar_calibracion_persistente", _guardar_falso)
    monkeypatch.setattr(pesajes, "cargar_calibracion_persistente", lambda *a, **k: None)

    def _rtsp_falso(*args, **kwargs):
        raise ConnectionError("RTSP deshabilitado en pruebas")

    monkeypatch.setattr(pesajes, "capturar_fotograma_v380_sync", _rtsp_falso)
    return manager


@pytest.fixture
def entorno(monkeypatch):
    """Devuelve una función para fijar `settings.ENVIRONMENT` durante la prueba."""
    from app.core.config import settings

    def _fijar(valor: str) -> None:
        monkeypatch.setattr(settings, "ENVIRONMENT", valor)

    return _fijar


@pytest.fixture
def client(db, dahua, entorno):
    """
    TestClient sin `with`: no se ejecuta el lifespan, así que no se carga best.pt
    ni se abre conexión a PostgreSQL. `get_db` entrega la FakeSession.
    """
    from fastapi.testclient import TestClient

    from app.api.deps import get_db
    from main import app

    async def _get_db_falso():
        yield db

    entorno("production")
    app.dependency_overrides[get_db] = _get_db_falso
    estado_previo = {k: getattr(app.state, k, None) for k in ("model", "yolo_model", "xgb_model", "yolo_lock")}
    app.state.model = object()
    app.state.yolo_model = None
    app.state.xgb_model = None
    app.state.yolo_lock = None
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.pop(get_db, None)
        for k, v in estado_previo.items():
            setattr(app.state, k, v)


@pytest.fixture(autouse=True)
def _reiniciar_limite_de_intentos():
    """slowapi guarda los contadores en memoria del proceso: cada prueba empieza de cero."""
    from app.core.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()
