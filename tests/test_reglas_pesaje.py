"""
Ola 2 · 2.6 — D7-BE (M-01, M-03, M-18; decisión F).

- `corral_id` opcional en /manual, /capturar-en-vivo y /camara-rtsp (ya lo era en
  /vision). Manda el corral del animal en el servidor; si el cliente envía otro se
  ignora con aviso en el log. Solo si el animal no tiene corral se usa el enviado.
- `PESO_MIN_KG = 0.5` y `PESO_MAX_KG = 500.0` en un solo lugar, aplicados también a
  /manual, y publicados en `GET /api/v1/pesajes/limites`.
- Animal vendido/muerto/descarte → 422 `animal_inactivo` (antes de invocar YOLO).
"""
import logging
import uuid
from datetime import datetime, timezone

import pytest

from app.api.v1.endpoints import pesajes
from app.core import limites_pesaje
from app.core.config import settings
from app.core.limites_pesaje import PESO_MAX_KG, PESO_MIN_KG
from app.models.pesaje import RegistroPeso, RegistroPesoIdempotencia
from app.schemas.pesaje import PesajeCamaraRTSPRequest, PesajeCapturaEnVivoRequest, PesajeManualCreate
from app.vision import pipeline
from tests.fakes import RESULTADO_INFERENCIA, bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

pytestmark = pytest.mark.usefixtures("persistencia_ia_habilitada")


API = "/api/v1/pesajes"
IMAGEN = {"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}
LOGGER = "app.api.v1.endpoints.pesajes"


@pytest.fixture
def escenario(db):
    corral = nuevo_corral()
    otro_corral = nuevo_corral()
    animal = nuevo_animal(corral)
    operario = nuevo_usuario("operario")
    db.sembrar(corral, otro_corral, animal, operario)
    return {
        "animal": animal,
        "corral": corral,
        "otro_corral": otro_corral,
        "headers": bearer(token_acceso(operario)),
    }


@pytest.fixture
def inferencia(monkeypatch):
    estado = {"llamadas": 0, "resultado": dict(RESULTADO_INFERENCIA)}

    def _inferir(*args, **kwargs):
        estado["llamadas"] += 1
        return dict(estado["resultado"])

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferir)
    return estado


def _registros(db):
    return [o for o in db.anadidos if isinstance(o, RegistroPeso)]


def _manual(client, escenario, **campos):
    cuerpo = {"id_cerdo": str(escenario["animal"].id), "peso_kg": 85.0, **campos}
    return client.post(f"{API}/manual", json=cuerpo, headers=escenario["headers"])


def _vision(client, escenario, **extra):
    data = {"id_cerdo": str(escenario["animal"].id), "persistir": "true", **extra}
    return client.post(f"{API}/vision", files=IMAGEN, data=data, headers=escenario["headers"])


# ---------------------------------------------------------------------------
# Límites centralizados
# ---------------------------------------------------------------------------
def test_limites_centralizados():
    assert (PESO_MIN_KG, PESO_MAX_KG) == (0.5, 500.0)
    assert pipeline.PESO_MAXIMO_FISIOLOGICO_KG == PESO_MAX_KG
    assert limites_pesaje.peso_en_rango(0.5) and limites_pesaje.peso_en_rango(500.0)
    assert not limites_pesaje.peso_en_rango(0.49) and not limites_pesaje.peso_en_rango(500.01)


def test_endpoint_limites(client, escenario):
    resp = client.get(f"{API}/limites", headers=escenario["headers"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "peso_min_kg": 0.5,
        "peso_max_kg": 500.0,
        "margen_futuro_captura_min": 10,
        "zona_horaria_granja": settings.ZONA_HORARIA_GRANJA,
        "web_pesaje_foto_habilitado": settings.WEB_PESAJE_FOTO_HABILITADO,
        "movil_pesaje_ia_persistir": settings.MOVIL_PESAJE_IA_PERSISTIR,
    }


def test_endpoint_limites_exige_sesion(client):
    assert client.get(f"{API}/limites").status_code == 401


@pytest.mark.parametrize("peso", [0.49, 500.5, 900.0])
def test_manual_fuera_de_rango_da_422_con_codigo(client, db, escenario, peso):
    resp = _manual(client, escenario, peso_kg=peso)
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "peso_fuera_de_rango"
    assert _registros(db) == []


@pytest.mark.parametrize("peso", [0.5, 500.0])
def test_manual_acepta_los_extremos(client, db, escenario, peso):
    resp = _manual(client, escenario, peso_kg=peso)
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("peso", [0.3, 600.0])
def test_vision_estimado_fuera_de_rango_no_se_persiste(client, db, escenario, inferencia, peso):
    inferencia["resultado"]["peso_estimado_kg"] = peso
    resp = _vision(client, escenario)
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "peso_fuera_de_rango"
    assert _registros(db) == []


# ---------------------------------------------------------------------------
# corral_id opcional
# ---------------------------------------------------------------------------
def test_esquemas_aceptan_corral_id_nulo():
    id_cerdo = uuid.uuid4()
    assert PesajeManualCreate(id_cerdo=id_cerdo, peso_kg=80.0).corral_id is None
    assert PesajeCapturaEnVivoRequest(id_cerdo=id_cerdo).corral_id is None
    assert PesajeCamaraRTSPRequest(id_cerdo=id_cerdo).corral_id is None


def test_manual_sin_corral_usa_el_del_animal(client, db, escenario):
    resp = _manual(client, escenario)
    assert resp.status_code == 201, resp.text
    assert resp.json()["corral_id"] == str(escenario["corral"].id)
    assert _registros(db)[0].corral_id == escenario["corral"].id


def test_manual_corral_distinto_usa_el_del_servidor_y_avisa(client, db, escenario, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = _manual(client, escenario, corral_id=str(escenario["otro_corral"].id))
    assert resp.status_code == 201, resp.text
    assert resp.json()["corral_id"] == str(escenario["corral"].id)
    assert resp.json()["corral_codigo"] == escenario["corral"].codigo
    avisos = [r.getMessage() for r in caplog.records if r.name == LOGGER and "corral_id" in r.getMessage()]
    assert len(avisos) == 1 and str(escenario["otro_corral"].id) in avisos[0]


def test_manual_mismo_corral_no_avisa(client, db, escenario, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = _manual(client, escenario, corral_id=str(escenario["corral"].id))
    assert resp.status_code == 201, resp.text
    assert not [r for r in caplog.records if r.name == LOGGER and "corral_id" in r.getMessage()]


def test_animal_sin_corral_usa_el_enviado(client, db, escenario):
    escenario["animal"].corral_id = None
    resp = _manual(client, escenario, corral_id=str(escenario["otro_corral"].id))
    assert resp.status_code == 201, resp.text
    assert _registros(db)[0].corral_id == escenario["otro_corral"].id


def test_animal_sin_corral_y_sin_corral_id_da_422(client, db, escenario):
    escenario["animal"].corral_id = None
    resp = _manual(client, escenario)
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "corral_requerido"
    assert _registros(db) == []


def test_corral_inexistente_da_404(client, db, escenario):
    escenario["animal"].corral_id = None
    resp = _manual(client, escenario, corral_id=str(uuid.uuid4()))
    assert resp.status_code == 404, resp.text


def test_vision_corral_distinto_avisa_una_sola_vez(client, db, escenario, inferencia, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = _vision(client, escenario, corral_id=str(escenario["otro_corral"].id))
    assert resp.status_code == 200, resp.text
    assert _registros(db)[0].corral_id == escenario["corral"].id
    avisos = [r for r in caplog.records if r.name == LOGGER and "corral_id" in r.getMessage()]
    assert len(avisos) == 1


def test_capturar_en_vivo_sin_corral_id(client, db, escenario):
    resp = client.post(
        f"{API}/capturar-en-vivo", json={"id_cerdo": str(escenario["animal"].id)}, headers=escenario["headers"]
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["persistido"] is True
    assert _registros(db)[0].corral_id == escenario["corral"].id


# ---------------------------------------------------------------------------
# Animal activo
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("estado", ["vendido", "muerto", "descarte"])
def test_manual_animal_inactivo_da_422(client, db, escenario, estado):
    escenario["animal"].estado = estado
    resp = _manual(client, escenario)
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "animal_inactivo"
    assert estado in resp.json()["detail"]
    assert _registros(db) == []


@pytest.mark.parametrize("estado", ["activo", "engorde", "cuarentena", "enfermo", "gestacion"])
def test_manual_estados_vigentes_se_aceptan(client, db, escenario, estado):
    escenario["animal"].estado = estado
    assert _manual(client, escenario).status_code == 201


def test_vision_animal_inactivo_da_422_sin_invocar_yolo(client, db, escenario, inferencia):
    escenario["animal"].estado = "vendido"
    resp = _vision(client, escenario)
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "animal_inactivo"
    assert inferencia["llamadas"] == 0
    assert _registros(db) == []


def test_vision_sin_persistir_no_valida_el_animal(client, db, escenario, inferencia):
    """La estimación sin guardar (persistir=false) sigue disponible."""
    escenario["animal"].estado = "vendido"
    resp = _vision(client, escenario, persistir="false")
    assert resp.status_code == 200, resp.text
    assert resp.json()["persistido"] is False


def test_capturar_en_vivo_animal_inactivo_da_422_sin_capturar(client, db, escenario, dahua, monkeypatch):
    escenario["animal"].estado = "muerto"

    def _no_capturar(*a, **k):
        raise AssertionError("no debe capturar")

    monkeypatch.setattr(dahua, "capture_snapshot", _no_capturar)
    resp = client.post(
        f"{API}/capturar-en-vivo", json={"id_cerdo": str(escenario["animal"].id)}, headers=escenario["headers"]
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "animal_inactivo"


def test_camara_rtsp_animal_inactivo_da_422_sin_capturar(client, db, escenario, monkeypatch):
    escenario["animal"].estado = "descarte"
    monkeypatch.setattr(settings, "DAHUA_RTSP_URL", "rtsp://192.0.2.10:554/cam/realmonitor")

    async def _camara_ok(valor, **kwargs):
        return valor

    monkeypatch.setattr(pesajes, "_validar_camara", _camara_ok)
    resp = client.post(f"{API}/camara-rtsp", json={"id_cerdo": str(escenario["animal"].id)}, headers=escenario["headers"])
    # La captura falsa daría 503: un 422 demuestra que se rechazó antes de capturar.
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "animal_inactivo"


def test_reintento_de_id_local_se_resuelve_aunque_el_animal_ya_no_este_activo(client, db, escenario):
    """El pesaje ya existía: un reintento devuelve el guardado en vez de 422."""
    id_local = uuid.uuid4()
    previo = RegistroPeso(
        tiempo=datetime(2026, 10, 30, tzinfo=timezone.utc),
        id_registro=uuid.uuid4(),
        id_cerdo=escenario["animal"].id,
        corral_id=escenario["corral"].id,
        peso_kg=81.0,
        metodo="manual",
        id_local=id_local,
        sync_status="synced",
    )
    db.sembrar(
        previo,
        RegistroPesoIdempotencia(
            id_local=id_local, id_registro=previo.id_registro, tiempo=previo.tiempo, id_cerdo=previo.id_cerdo
        ),
    )
    escenario["animal"].estado = "vendido"
    resp = _manual(client, escenario, id_local=str(id_local))
    assert resp.status_code == 201, resp.text
    assert resp.json()["reintento"] is True and resp.json()["id_registro"] == str(previo.id_registro)


def test_manual_rechaza_metodo_ia_vision_retirado(client, db, escenario):
    resp = _manual(client, escenario, metodo="ia_vision")
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"][0]["loc"] == ["body", "metodo"]
    assert _registros(db) == []


@pytest.mark.parametrize("metodo", ["manual", "vision_ai", "bascula_digital"])
def test_manual_conserva_metodos_canonicos(client, escenario, metodo):
    resp = _manual(client, escenario, metodo=metodo)
    assert resp.status_code == 201, resp.text
    assert resp.json()["metodo"] == metodo
