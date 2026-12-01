"""
Ola 2 · 2.4 — D4/A-11: `animales.peso_actual_kg` = pesaje más reciente por `tiempo`.

- Sincronizar un pesaje antiguo (cola offline) no cambia `peso_actual_kg`.
- Borrar el único pesaje deja `NULL` (decisión G), no 0.
- La fila del animal se bloquea con `SELECT ... FOR UPDATE` antes de leer el último pesaje.
"""
import asyncio
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.api.v1.endpoints import pesajes
from app.models.animal import Animal
from app.models.pesaje import RegistroPeso, RegistroPesoIdempotencia
from app.services.peso_actual import recalcular_peso_actual
from tests.fakes import FakeSession, bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

pytestmark = pytest.mark.usefixtures("persistencia_ia_habilitada")


RECIENTE = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
ANTIGUO = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


def _pesaje(animal, corral, tiempo, peso, **extra):
    return RegistroPeso(
        tiempo=tiempo,
        id_registro=uuid.uuid4(),
        id_cerdo=animal.id,
        corral_id=corral.id,
        peso_kg=peso,
        metodo="manual",
        sync_status="synced",
        **extra,
    )


@pytest.fixture
def escenario(db):
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    operario = nuevo_usuario("operario")
    admin = nuevo_usuario("administrador", email="admin@porcitech.test")
    db.sembrar(corral, animal, operario, admin)
    return {
        "animal": animal,
        "corral": corral,
        "headers": bearer(token_acceso(operario)),
        "admin": bearer(token_acceso(admin)),
    }


# ---------------------------------------------------------------------------
# Unidad: recalcular_peso_actual
# ---------------------------------------------------------------------------
class SesionQueGraba(FakeSession):
    def __init__(self):
        super().__init__()
        self.sentencias = []

    async def execute(self, stmt, params=None):
        self.sentencias.append(stmt)
        return await super().execute(stmt, params)


def test_bloquea_la_fila_del_animal_antes_de_leer_el_ultimo_pesaje():
    db = SesionQueGraba()
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    db.sembrar(animal, _pesaje(animal, corral, RECIENTE, 90.0))

    asyncio.run(recalcular_peso_actual(db, animal.id))

    sql = [str(s.compile(dialect=postgresql.dialect())) for s in db.sentencias]
    assert "FROM animales" in sql[0] and sql[0].rstrip().endswith("FOR UPDATE OF animales"), sql[0]
    assert "FROM registro_pesos" in sql[1] and "ORDER BY registro_pesos.tiempo DESC" in sql[1], sql[1]
    assert "FOR UPDATE" not in sql[1]


def test_incluye_el_pesaje_pendiente_con_autoflush_desactivado():
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    pesaje = _pesaje(animal, corral, RECIENTE, 90.0)

    class SesionSinAutoflush(FakeSession):
        async def flush(self):
            self.sembrar(pesaje)

    db = SesionSinAutoflush()
    db.sembrar(animal)
    assert asyncio.run(recalcular_peso_actual(db, animal.id)) == Decimal("90.00")


def test_usa_el_pesaje_mas_reciente_por_tiempo_no_el_ultimo_insertado():
    db = FakeSession()
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    db.sembrar(animal, _pesaje(animal, corral, RECIENTE, 95.25), _pesaje(animal, corral, ANTIGUO, 60.0))

    assert asyncio.run(recalcular_peso_actual(db, animal.id)) == Decimal("95.25")
    assert animal.peso_actual_kg == Decimal("95.25")


@pytest.mark.parametrize("con_pesaje_bascula", [True, False])
def test_ignora_la_estimacion_enlazada_a_bascula(con_pesaje_bascula):
    db = FakeSession()
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    bascula = _pesaje(animal, corral, ANTIGUO, 83.0)
    evidencia = _pesaje(animal, corral, RECIENTE, 125.0, id_pesaje_bascula=bascula.id_registro)
    evidencia.metodo = "vision_ai"
    db.sembrar(animal, evidencia)
    if con_pesaje_bascula:
        db.sembrar(bascula)

    esperado = Decimal("83.00") if con_pesaje_bascula else None
    assert asyncio.run(recalcular_peso_actual(db, animal.id)) == esperado
    assert animal.peso_actual_kg == esperado


def test_redondea_a_dos_decimales():
    db = FakeSession()
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    db.sembrar(animal, _pesaje(animal, corral, RECIENTE, 82.456))
    assert asyncio.run(recalcular_peso_actual(db, animal.id)) == Decimal("82.46")


def test_sin_pesajes_queda_null_no_cero():
    db = FakeSession()
    animal = nuevo_animal(nuevo_corral())
    db.sembrar(animal)
    assert asyncio.run(recalcular_peso_actual(db, animal.id)) is None
    assert animal.peso_actual_kg is None


def test_ignora_pesajes_de_otros_animales():
    db = FakeSession()
    corral = nuevo_corral()
    animal, otro = nuevo_animal(corral), nuevo_animal(corral)
    db.sembrar(animal, otro, _pesaje(otro, corral, RECIENTE, 120.0), _pesaje(animal, corral, ANTIGUO, 70.0))
    assert asyncio.run(recalcular_peso_actual(db, animal.id)) == Decimal("70.00")


def test_animal_inexistente_devuelve_none():
    assert asyncio.run(recalcular_peso_actual(FakeSession(), uuid.uuid4())) is None


def test_conflicto_de_id_local_en_el_flush_del_recalculo_devuelve_el_ganador(monkeypatch):
    """El primer INSERT sale en el flush del recálculo: el conflicto de PK puede saltar ahí."""
    db = FakeSession()
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    id_local = uuid.uuid4()
    ganador = _pesaje(animal, corral, RECIENTE, 88.0, id_local=id_local)
    db.sembrar(
        animal,
        ganador,
        RegistroPesoIdempotencia(
            id_local=id_local, id_registro=ganador.id_registro, tiempo=ganador.tiempo, id_cerdo=animal.id
        ),
    )

    async def _conflicto(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    monkeypatch.setattr(pesajes, "recalcular_peso_actual", _conflicto)
    assert asyncio.run(pesajes._confirmar_pesaje(db, id_local, animal.id)) is ganador
    assert db.commits == 0


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
def _manual(client, escenario, tiempo, peso):
    return client.post(
        "/api/v1/pesajes/manual",
        json={
            "id_cerdo": str(escenario["animal"].id),
            "corral_id": str(escenario["corral"].id),
            "peso_kg": peso,
            "tiempo": tiempo,
        },
        headers=escenario["headers"],
    )


def test_manual_sincronizar_pesaje_antiguo_no_cambia_peso_actual(client, db, escenario):
    db.sembrar(_pesaje(escenario["animal"], escenario["corral"], RECIENTE, 95.0))
    resp = _manual(client, escenario, ANTIGUO.isoformat(), 60.0)
    assert resp.status_code == 201, resp.text
    assert escenario["animal"].peso_actual_kg == Decimal("95.00")


def test_manual_pesaje_nuevo_actualiza_peso_actual(client, db, escenario):
    db.sembrar(_pesaje(escenario["animal"], escenario["corral"], ANTIGUO, 60.0))
    resp = _manual(client, escenario, RECIENTE.isoformat(), 97.5)
    assert resp.status_code == 201, resp.text
    assert escenario["animal"].peso_actual_kg == Decimal("97.50")


def test_vision_con_captura_antigua_devuelve_el_peso_actual_vigente(client, db, escenario):
    db.sembrar(_pesaje(escenario["animal"], escenario["corral"], RECIENTE, 99.0))
    resp = client.post(
        "/api/v1/pesajes/vision",
        files={"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")},
        data={
            "id_cerdo": str(escenario["animal"].id),
            "persistir": "true",
            "tiempo_captura": ANTIGUO.isoformat(),
        },
        headers=escenario["headers"],
    )
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["persistido"] is True and cuerpo["peso_estimado_kg"] == 82.4
    assert cuerpo["peso_actual_kg"] == 99.0
    assert escenario["animal"].peso_actual_kg == Decimal("99.00")


def test_borrar_el_unico_pesaje_deja_peso_actual_null(client, db, escenario):
    unico = _pesaje(escenario["animal"], escenario["corral"], RECIENTE, 90.0)
    db.sembrar(unico)
    resp = client.delete(f"/api/v1/pesajes/{unico.id_registro}", headers=escenario["admin"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["peso_actual_kg"] is None
    assert escenario["animal"].peso_actual_kg is None


def test_borrar_el_mas_reciente_vuelve_al_anterior_por_tiempo(client, db, escenario):
    animal, corral = escenario["animal"], escenario["corral"]
    reciente = _pesaje(animal, corral, RECIENTE, 90.0)
    db.sembrar(_pesaje(animal, corral, ANTIGUO, 55.0), reciente, _pesaje(animal, corral, datetime(2026, 11, 1, tzinfo=timezone.utc), 72.3))
    resp = client.delete(f"/api/v1/pesajes/{reciente.id_registro}", headers=escenario["admin"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["peso_actual_kg"] == 72.3
    assert animal.peso_actual_kg == Decimal("72.30")
    assert reciente not in db.de_tipo(RegistroPeso)


def test_borrar_un_pesaje_antiguo_no_cambia_peso_actual(client, db, escenario):
    animal, corral = escenario["animal"], escenario["corral"]
    antiguo = _pesaje(animal, corral, ANTIGUO, 55.0)
    db.sembrar(antiguo, _pesaje(animal, corral, RECIENTE, 90.0))
    resp = client.delete(f"/api/v1/pesajes/{antiguo.id_registro}", headers=escenario["admin"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["peso_actual_kg"] == 90.0
    assert isinstance(db.de_tipo(Animal)[0].peso_actual_kg, Decimal)
