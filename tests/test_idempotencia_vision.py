"""
T2 / M-20 — Idempotencia de los pesajes (D1, parte de backend). Ola 2 · 2.2.

`/vision` acepta `id_local: UUID` y `tiempo_captura: datetime`, serializa con
`lock_id_local` y busca antes de insertar. La unicidad global de `id_local` vive en
`registro_pesos_idempotencia` (la hipertabla no admite un índice único sin `tiempo`):

- un reintento con un `id_local` ya registrado se resuelve ANTES de invocar YOLO y
  devuelve el pesaje guardado con `reintento: true` y sin imagen anotada;
- un `id_local` cuyo pesaje se anuló devuelve 404 (la cola móvil lo marca como
  `conflicto` y deja de reintentar), también antes de invocar YOLO.

La atomicidad real bajo concurrencia y la migración se prueban contra TimescaleDB en
`tests/test_migracion_ola2.py`. La parte móvil de D1 es de la Ola 4.
"""
import uuid
from datetime import datetime, timezone

import pytest

from app.api.v1.endpoints import pesajes
from app.models.pesaje import RegistroPeso, RegistroPesoIdempotencia
from tests.fakes import bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

pytestmark = pytest.mark.usefixtures("persistencia_ia_habilitada")


URL = "/api/v1/pesajes/vision"
IMAGEN = {"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}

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


def test_d1_reenvio_con_mismo_id_local_crea_un_solo_registro(client, db, escenario):
    id_local = str(uuid.uuid4())
    r1 = _enviar(client, escenario, id_local=id_local)
    r2 = _enviar(client, escenario, id_local=id_local)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    registros = _registros(db)
    assert len(registros) == 1, f"El reintento con el mismo id_local creó {len(registros)} registros"
    assert r1.json()["id_registro_persistido"] == r2.json()["id_registro_persistido"]


def test_d1_persiste_hora_de_captura(client, db, escenario):
    captura = "2026-10-31T08:15:00-05:00"
    resp = _enviar(client, escenario, id_local=str(uuid.uuid4()), tiempo_captura=captura)
    assert resp.status_code == 200, resp.text
    (registro,) = _registros(db)
    assert registro.tiempo == datetime.fromisoformat(captura), (
        f"Se guardó {registro.tiempo.isoformat()} en lugar de la hora de captura {captura}"
    )


def test_d1_id_local_invalido_es_422(client, db, escenario):
    resp = _enviar(client, escenario, id_local="no-es-uuid")
    assert resp.status_code == 422, f"id_local inválido aceptado ({resp.status_code}); registros={len(_registros(db))}"


def test_d1_serializa_con_lock_id_local(client, escenario, monkeypatch):
    bloqueados = []

    async def _espia(db, id_local):
        bloqueados.append(id_local)

    monkeypatch.setattr(pesajes, "lock_id_local", _espia)
    id_local = uuid.uuid4()
    resp = _enviar(client, escenario, id_local=str(id_local))
    assert resp.status_code == 200, resp.text
    assert bloqueados == [id_local], f"lock_id_local recibió {bloqueados}"


# ---------------------------------------------------------------------------
# Ola 2 · 2.2 — reintentos y anulados se resuelven antes de YOLO
# ---------------------------------------------------------------------------
@pytest.fixture
def contador_ia(monkeypatch):
    from tests.fakes import RESULTADO_INFERENCIA

    llamadas = []

    def _inferencia(*args, **kwargs):
        llamadas.append(1)
        return dict(RESULTADO_INFERENCIA)

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferencia)
    return llamadas


def test_reintento_no_invoca_yolo_y_devuelve_el_pesaje_guardado(client, db, escenario, contador_ia):
    id_local = str(uuid.uuid4())
    captura = "2026-10-31T08:15:00-05:00"
    r1 = _enviar(client, escenario, id_local=id_local, tiempo_captura=captura)
    r2 = _enviar(client, escenario, id_local=id_local, tiempo_captura=captura)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    assert len(contador_ia) == 1, "El reintento volvió a ejecutar la inferencia"
    c1, c2 = r1.json(), r2.json()
    assert c1["reintento"] is False and c1["imagen_anotada_base64"]
    assert c2["reintento"] is True
    assert c2["imagen_anotada_base64"] is None
    assert c2["persistido"] is True
    assert c2["id_registro_persistido"] == c1["id_registro_persistido"]
    assert c2["peso_estimado_kg"] == c1["peso_estimado_kg"] == c2["peso_estimado"]
    assert datetime.fromisoformat(c2["tiempo_registro"]) == datetime.fromisoformat(captura)
    (idem,) = db.de_tipo(RegistroPesoIdempotencia)
    assert str(idem.id_local) == id_local and str(idem.id_registro) == c1["id_registro_persistido"]


def test_reintento_de_pesaje_anulado_es_404_sin_invocar_yolo(client, db, escenario, contador_ia):
    id_local = uuid.uuid4()
    db.sembrar(
        RegistroPesoIdempotencia(
            id_local=id_local,
            id_registro=uuid.uuid4(),
            tiempo=datetime(2026, 10, 1, tzinfo=timezone.utc),
            id_cerdo=escenario["animal"].id,
            anulado_en=datetime(2026, 10, 2, tzinfo=timezone.utc),
        )
    )
    resp = _enviar(client, escenario, id_local=str(id_local))
    assert resp.status_code == 404, resp.text
    assert "anulado" in resp.json()["detail"]
    assert contador_ia == [] and _registros(db) == []


def test_id_local_sin_pesaje_existente_se_trata_como_anulado(client, db, escenario, contador_ia):
    """Pesaje borrado antes de la Ola 2 (sin marca): tampoco se resucita."""
    id_local = uuid.uuid4()
    db.sembrar(
        RegistroPesoIdempotencia(
            id_local=id_local,
            id_registro=uuid.uuid4(),
            tiempo=datetime(2026, 10, 1, tzinfo=timezone.utc),
            id_cerdo=escenario["animal"].id,
        )
    )
    resp = _enviar(client, escenario, id_local=str(id_local))
    assert resp.status_code == 404, resp.text
    assert contador_ia == []


def test_sin_persistir_ignora_id_local(client, db, escenario, contador_ia):
    id_local = str(uuid.uuid4())
    for _ in range(2):
        resp = _enviar(client, escenario, id_local=id_local, persistir="false")
        assert resp.status_code == 200 and resp.json()["persistido"] is False
    assert len(contador_ia) == 2 and _registros(db) == []
    assert db.de_tipo(RegistroPesoIdempotencia) == []


def test_carrera_resuelta_al_persistir_devuelve_el_pesaje_ganador(client, db, escenario, contador_ia, monkeypatch):
    """La comprobación definitiva va bajo `lock_id_local`: si otra petición ganó, no se inserta."""
    id_local = uuid.uuid4()
    ganador = RegistroPeso(
        tiempo=datetime(2026, 10, 31, 13, 15, tzinfo=timezone.utc),
        id_registro=uuid.uuid4(),
        id_cerdo=escenario["animal"].id,
        corral_id=escenario["corral"].id,
        peso_kg=81.0,
        metodo="vision_ai",
        confianza_ia=0.9,
        area_cm2=3400.0,
        largo_cm=108.0,
        ancho_cm=31.0,
        id_local=id_local,
        sync_status="synced",
    )

    async def _gana_otra_peticion(db_, id_local_):
        db.sembrar(
            ganador,
            RegistroPesoIdempotencia(
                id_local=id_local, id_registro=ganador.id_registro, tiempo=ganador.tiempo, id_cerdo=ganador.id_cerdo
            ),
        )

    monkeypatch.setattr(pesajes, "lock_id_local", _gana_otra_peticion)
    resp = _enviar(client, escenario, id_local=str(id_local))
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["reintento"] is True and cuerpo["id_registro_persistido"] == str(ganador.id_registro)
    assert cuerpo["peso_estimado_kg"] == 81.0
    assert _registros(db) == []


def test_capturar_en_vivo_acepta_id_local(client, db, escenario):
    id_local = str(uuid.uuid4())
    cuerpo = {
        "id_cerdo": str(escenario["animal"].id),
        "corral_id": str(escenario["corral"].id),
        "id_local": id_local,
    }
    r1 = client.post("/api/v1/pesajes/capturar-en-vivo", json=cuerpo, headers=escenario["headers"])
    r2 = client.post("/api/v1/pesajes/capturar-en-vivo", json=cuerpo, headers=escenario["headers"])
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    assert r2.json()["reintento"] is True
    assert r1.json()["id_registro_persistido"] == r2.json()["id_registro_persistido"]
    assert len(_registros(db)) == 1


# ---------------------------------------------------------------------------
# /manual y DELETE
# ---------------------------------------------------------------------------
def _manual(client, escenario, id_local):
    return client.post(
        "/api/v1/pesajes/manual",
        json={
            "id_cerdo": str(escenario["animal"].id),
            "corral_id": str(escenario["corral"].id),
            "peso_kg": 85.0,
            "tiempo": "2026-10-31T08:15:00-05:00",
            "id_local": id_local,
        },
        headers=escenario["headers"],
    )


def test_manual_reintento_usa_la_tabla_de_idempotencia(client, db, escenario):
    id_local = str(uuid.uuid4())
    r1, r2 = _manual(client, escenario, id_local), _manual(client, escenario, id_local)
    assert r1.status_code == 201 and r2.status_code == 201, (r1.text, r2.text)
    assert r1.json()["reintento"] is False and r2.json()["reintento"] is True
    assert r1.json()["id_registro"] == r2.json()["id_registro"]
    assert len(_registros(db)) == 1 and len(db.de_tipo(RegistroPesoIdempotencia)) == 1


def test_borrar_pesaje_marca_id_local_anulado_y_el_reintento_da_404(client, db, escenario):
    id_local = str(uuid.uuid4())
    creado = _manual(client, escenario, id_local).json()
    vet = nuevo_usuario("veterinario", email="vet@porcitech.test")
    db.sembrar(vet)
    resp = client.delete(f"/api/v1/pesajes/{creado['id_registro']}", headers=bearer(token_acceso(vet)))
    assert resp.status_code == 200, resp.text
    (idem,) = db.de_tipo(RegistroPesoIdempotencia)
    assert idem.anulado_en is not None
    reintento = _manual(client, escenario, id_local)
    assert reintento.status_code == 404, reintento.text


def test_borrar_duplicado_heredado_no_anula_el_pesaje_indexado(client, db, escenario):
    """Bases previas pueden tener dos pesajes con el mismo id_local: solo se anula si es el indexado."""
    id_local = uuid.uuid4()
    comun = dict(id_cerdo=escenario["animal"].id, corral_id=escenario["corral"].id, peso_kg=80.0,
                 metodo="manual", id_local=id_local, sync_status="synced")
    indexado = RegistroPeso(tiempo=datetime(2026, 10, 1, tzinfo=timezone.utc), id_registro=uuid.uuid4(), **comun)
    duplicado = RegistroPeso(tiempo=datetime(2026, 10, 2, tzinfo=timezone.utc), id_registro=uuid.uuid4(), **comun)
    idem = RegistroPesoIdempotencia(
        id_local=id_local, id_registro=indexado.id_registro, tiempo=indexado.tiempo, id_cerdo=indexado.id_cerdo
    )
    admin = nuevo_usuario("administrador", email="admin@porcitech.test")
    db.sembrar(duplicado, idem, admin)
    resp = client.delete(f"/api/v1/pesajes/{duplicado.id_registro}", headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    assert idem.anulado_en is None
