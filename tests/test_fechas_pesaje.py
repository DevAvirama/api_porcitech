"""
Ola 2 · 2.5 — D5-BE/M-05 (decisión E): fechas de pesaje sin zona horaria.

- `tiempo` (/manual) y `tiempo_captura` (/vision) sin zona se interpretan como hora
  de la granja (`ZONA_HORARIA_GRANJA`, America/Bogota) y se registra un aviso.
- Con zona se respetan tal cual.
- `tiempo_captura` más de 10 min en el futuro → 422 `tiempo_captura_futuro`.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from app.core.config import Settings, settings
from app.core.fechas import MARGEN_FUTURO_CAPTURA, normalizar_fecha, validar_no_futura
from app.models.pesaje import RegistroPeso
from app.schemas.pesaje import PesajeManualCreate
from tests.fakes import bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

pytestmark = pytest.mark.usefixtures("persistencia_ia_habilitada")


BOGOTA = ZoneInfo("America/Bogota")
LOGGER = "app.core.fechas"


@pytest.fixture
def escenario(db):
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    operario = nuevo_usuario("operario")
    db.sembrar(corral, animal, operario)
    return {"animal": animal, "corral": corral, "headers": bearer(token_acceso(operario))}


def _registros(db):
    return [o for o in db.anadidos if isinstance(o, RegistroPeso)]


# ---------------------------------------------------------------------------
# Unidad
# ---------------------------------------------------------------------------
def test_fecha_sin_zona_se_interpreta_en_bogota_y_se_registra(caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resultado = normalizar_fecha(datetime(2026, 10, 31, 20, 0), "tiempo")
    assert resultado.utcoffset() == timedelta(hours=-5)
    assert resultado.astimezone(timezone.utc) == datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc)
    avisos = [r for r in caplog.records if r.name == LOGGER]
    assert len(avisos) == 1 and "tiempo" in avisos[0].getMessage() and "America/Bogota" in avisos[0].getMessage()


def test_pesaje_a_las_20_de_bogota_cae_en_su_dia_local():
    """El caso de M-05: antes se guardaba como 20:00 UTC (15:00 en Bogotá) o caía al día siguiente."""
    resultado = normalizar_fecha(datetime(2026, 10, 31, 20, 0))
    assert resultado.astimezone(BOGOTA).date().isoformat() == "2026-10-31"
    assert resultado.astimezone(BOGOTA).hour == 20


def test_fecha_con_zona_no_se_toca_ni_se_registra(caplog):
    original = datetime(2026, 10, 31, 20, 0, tzinfo=timezone.utc)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert normalizar_fecha(original) is original
    assert not [r for r in caplog.records if r.name == LOGGER]


def test_zona_configurable(monkeypatch):
    monkeypatch.setattr(settings, "ZONA_HORARIA_GRANJA", "Europe/Madrid")
    resultado = normalizar_fecha(datetime(2026, 7, 1, 12, 0))
    assert resultado.utcoffset() == timedelta(hours=2)


def test_zona_invalida_falla_al_arrancar():
    with pytest.raises(ValidationError, match="ZONA_HORARIA_GRANJA"):
        Settings(ZONA_HORARIA_GRANJA="Marte/Olympus_Mons")


def test_margen_de_futuro_es_de_10_minutos():
    assert MARGEN_FUTURO_CAPTURA == timedelta(minutes=10)


@pytest.mark.parametrize("minutos,acepta", [(-60, True), (0, True), (9, True), (10, True), (11, False), (120, False)])
def test_validar_no_futura(minutos, acepta):
    ahora = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    valor = ahora + timedelta(minutes=minutos)
    if acepta:
        assert validar_no_futura(valor, "tiempo_captura", ahora) == valor
    else:
        with pytest.raises(PydanticCustomError) as exc:
            validar_no_futura(valor, "tiempo_captura", ahora)
        assert exc.value.type == "tiempo_captura_futuro"


def test_esquema_manual_normaliza_tiempo_sin_zona():
    p = PesajeManualCreate(
        id_cerdo=uuid.uuid4(), corral_id=uuid.uuid4(), peso_kg=80.0, tiempo="2026-10-31T20:00:00"
    )
    assert p.tiempo.astimezone(timezone.utc) == datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc)


def test_esquema_manual_no_rechaza_tiempo_futuro():
    """El tope de futuro es solo para tiempo_captura (decisión E)."""
    futuro = datetime.now(timezone.utc) + timedelta(days=1)
    p = PesajeManualCreate(id_cerdo=uuid.uuid4(), corral_id=uuid.uuid4(), peso_kg=80.0, tiempo=futuro)
    assert p.tiempo == futuro


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def _manual(client, escenario, tiempo):
    return client.post(
        "/api/v1/pesajes/manual",
        json={
            "id_cerdo": str(escenario["animal"].id),
            "corral_id": str(escenario["corral"].id),
            "peso_kg": 85.0,
            "tiempo": tiempo,
        },
        headers=escenario["headers"],
    )


def _vision(client, escenario, tiempo_captura):
    return client.post(
        "/api/v1/pesajes/vision",
        files={"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")},
        data={"id_cerdo": str(escenario["animal"].id), "persistir": "true", "tiempo_captura": tiempo_captura},
        headers=escenario["headers"],
    )


def test_manual_sin_zona_guarda_hora_de_bogota(client, db, escenario, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = _manual(client, escenario, "2026-10-31T20:00:00")
    assert resp.status_code == 201, resp.text
    (registro,) = _registros(db)
    assert registro.tiempo == datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc)
    assert datetime.fromisoformat(resp.json()["tiempo"]) == registro.tiempo
    assert any("tiempo" in r.getMessage() for r in caplog.records if r.name == LOGGER)


def test_manual_con_z_se_respeta(client, db, escenario):
    resp = _manual(client, escenario, "2026-10-31T20:00:00Z")
    assert resp.status_code == 201, resp.text
    (registro,) = _registros(db)
    assert registro.tiempo == datetime(2026, 10, 31, 20, 0, tzinfo=timezone.utc)


def test_vision_tiempo_captura_sin_zona_se_normaliza(client, db, escenario, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = _vision(client, escenario, "2026-10-31T08:15:00")
    assert resp.status_code == 200, resp.text
    (registro,) = _registros(db)
    assert registro.tiempo == datetime(2026, 10, 31, 13, 15, tzinfo=timezone.utc)
    assert any("tiempo_captura" in r.getMessage() for r in caplog.records if r.name == LOGGER)


def test_vision_tiempo_captura_cercano_en_el_futuro_se_acepta(client, db, escenario):
    """Tolerancia de 10 min para relojes ligeramente adelantados."""
    resp = _vision(client, escenario, (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
    assert resp.status_code == 200, resp.text
    assert len(_registros(db)) == 1


def test_vision_tiempo_captura_futuro_da_422_sin_persistir(client, db, escenario):
    resp = _vision(client, escenario, (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat())
    assert resp.status_code == 422, resp.text
    (error,) = resp.json()["detail"]
    assert error["type"] == "tiempo_captura_futuro"
    assert "tiempo_captura" in error["loc"]
    assert _registros(db) == []


def test_vision_tiempo_captura_futuro_sin_zona_tambien_se_rechaza(client, db, escenario):
    """La comprobación de futuro se hace tras normalizar: +2 h de Bogotá sin zona."""
    local = (datetime.now(BOGOTA) + timedelta(hours=2)).replace(tzinfo=None, microsecond=0)
    resp = _vision(client, escenario, local.isoformat())
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["type"] == "tiempo_captura_futuro"
