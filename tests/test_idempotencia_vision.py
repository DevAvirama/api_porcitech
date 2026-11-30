"""
T2 / M-20 — Idempotencia de POST /pesajes/vision (D1, parte de backend).

`/vision` debe aceptar `id_local: UUID` y `tiempo_captura: datetime` (con zona),
serializar con `lock_id_local` y buscar antes de insertar, como `/manual`. Hoy
ignora ambos campos: cada reintento de la cola offline crea un pesaje nuevo con
la hora del servidor. Los casos van en `xfail(strict=True, raises=AssertionError)`.

Fuera de alcance (requiere PostgreSQL, prueba de integración posterior):
- Atomicidad real bajo concurrencia (`pg_advisory_xact_lock`).
- Índice único de `id_local`: PLAN_MEJORAS (D1) pide un índice único parcial,
  pero `registro_pesos` es hipertabla y TimescaleDB exige incluir `tiempo` en
  cualquier índice único (ver `app/core/idempotency.py`). Pendiente de resolver
  antes de la Ola 2.
- Parte móvil de D1 (`receiveTimeout`, cola offline).
"""
import uuid
from datetime import datetime

import pytest

from app.api.v1.endpoints import pesajes
from app.models.pesaje import RegistroPeso
from tests.fakes import bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

URL = "/api/v1/pesajes/vision"
IMAGEN = {"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}

XFAIL_D1 = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="D1/C-04: /vision ignora id_local y tiempo_captura; se corrige en D1-BE (Ola 2)",
)


@pytest.fixture
def escenario(db):
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    operario = nuevo_usuario("operario")
    db.sembrar(corral, animal, operario)
    return {"animal": animal, "corral": corral, "headers": bearer(token_acceso(operario))}


def _enviar(client, escenario, **extra):
    data = {"id_cerdo": str(escenario["animal"].id), "persistir": "true", **extra}
    return client.post(URL, files=IMAGEN, data=data, headers=escenario["headers"])


def _registros(db):
    return [o for o in db.anadidos if isinstance(o, RegistroPeso)]


def test_d1_control_envio_sin_id_local_persiste_una_vez(client, db, escenario):
    resp = _enviar(client, escenario)
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["persistido"] is True
    assert len(_registros(db)) == 1
    assert str(_registros(db)[0].id_registro) == cuerpo["id_registro_persistido"]


@XFAIL_D1
def test_d1_reenvio_con_mismo_id_local_crea_un_solo_registro(client, db, escenario):
    id_local = str(uuid.uuid4())
    r1 = _enviar(client, escenario, id_local=id_local)
    r2 = _enviar(client, escenario, id_local=id_local)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    registros = _registros(db)
    assert len(registros) == 1, f"El reintento con el mismo id_local creó {len(registros)} registros"
    assert r1.json()["id_registro_persistido"] == r2.json()["id_registro_persistido"]


@XFAIL_D1
def test_d1_persiste_hora_de_captura(client, db, escenario):
    captura = "2026-10-31T08:15:00-05:00"
    resp = _enviar(client, escenario, id_local=str(uuid.uuid4()), tiempo_captura=captura)
    assert resp.status_code == 200, resp.text
    (registro,) = _registros(db)
    assert registro.tiempo == datetime.fromisoformat(captura), (
        f"Se guardó {registro.tiempo.isoformat()} en lugar de la hora de captura {captura}"
    )


@XFAIL_D1
def test_d1_id_local_invalido_es_422(client, db, escenario):
    resp = _enviar(client, escenario, id_local="no-es-uuid")
    assert resp.status_code == 422, f"id_local inválido aceptado ({resp.status_code}); registros={len(_registros(db))}"


@XFAIL_D1
def test_d1_serializa_con_lock_id_local(client, escenario, monkeypatch):
    bloqueados = []

    async def _espia(db, id_local):
        bloqueados.append(id_local)

    monkeypatch.setattr(pesajes, "lock_id_local", _espia)
    id_local = uuid.uuid4()
    resp = _enviar(client, escenario, id_local=str(id_local))
    assert resp.status_code == 200, resp.text
    assert bloqueados == [id_local], f"lock_id_local recibió {bloqueados}"
