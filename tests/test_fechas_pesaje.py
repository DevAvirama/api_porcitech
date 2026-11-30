"""D5 estricto en /manual y /vision, con margen de futuro para capturas."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from app.core.config import Settings
from app.core.fechas import MARGEN_FUTURO_CAPTURA, validar_no_futura
from app.models.pesaje import RegistroPeso
from app.schemas.pesaje import PesajeManualCreate
from tests.fakes import bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

pytestmark = pytest.mark.usefixtures("persistencia_ia_habilitada")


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


@pytest.mark.parametrize(("crear", "campo"), [(_manual, "tiempo"), (_vision, "tiempo_captura")])
def test_fecha_sin_zona_da_422_legible(client, db, escenario, crear, campo):
    resp = crear(client, escenario, "2026-10-31T20:00:00")
    assert resp.status_code == 422, resp.text
    cuerpo = resp.json()
    assert cuerpo["codigo"] == "fecha_sin_zona_horaria"
    assert campo in cuerpo["detail"] and "-05:00" in cuerpo["detail"]
    assert _registros(db) == []


@pytest.mark.parametrize(("crear", "estado"), [(_manual, 201), (_vision, 200)])
@pytest.mark.parametrize("fecha", ["2026-11-01T01:00:00Z", "2026-10-31T20:00:00-05:00", "2026-11-01T03:00:00+02:00"])
def test_fecha_con_zona_conserva_el_instante(client, db, escenario, crear, estado, fecha):
    resp = crear(client, escenario, fecha)
    assert resp.status_code == estado, resp.text
    (registro,) = _registros(db)
    assert registro.tiempo == datetime(2026, 11, 1, 1, 0, tzinfo=timezone.utc)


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
