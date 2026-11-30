"""
V7-BE / V-04, C-03, P0-6 — XGBoost desactivado por defecto.

- `VISION_XGBOOST_HABILITADO=False` en todos los entornos: el *lifespan* no carga el
  modelo y el peso sale de Huxley.
- `/health` reporta `xgboost_estado: "desactivado"`; `GET /calibracion` `xgboost_activo=false`.
- Toda respuesta de visión incluye `advertencia` ("no calibrada contra báscula").
- El pipeline sigue aceptando `xgb_model` (laboratorio / modo sombra; escena dorada E02).
"""
from pathlib import Path

import pytest

from app.core import lifespan
from app.core.config import Settings
from app.vision import contrato
from tests.fakes import bearer, nuevo_usuario, token_acceso
from tests.golden.escenas import ESCENAS_POR_ID, ejecutar

RUTA_XGB = str(Path(lifespan.__file__).resolve().parents[2] / "weights" / "modelo_peso_xgboost.json")


def test_flag_apagada_por_defecto(monkeypatch):
    monkeypatch.delenv("VISION_XGBOOST_HABILITADO", raising=False)
    assert Settings(_env_file=None).VISION_XGBOOST_HABILITADO is False


def test_lifespan_no_carga_xgboost_con_la_flag_apagada(monkeypatch):
    def _prohibido(*args, **kwargs):
        raise AssertionError("no debe leerse el modelo")

    monkeypatch.setattr(lifespan.os.path, "exists", _prohibido)
    assert lifespan.cargar_modelo_xgboost(RUTA_XGB, habilitado=False) == (None, "desactivado")


def test_lifespan_carga_xgboost_solo_si_se_habilita():
    booster, estado = lifespan.cargar_modelo_xgboost(RUTA_XGB, habilitado=True)
    assert booster is not None and estado == "cargado"
    assert lifespan.cargar_modelo_xgboost("/no/existe.json", habilitado=True) == (None, "no_disponible")


@pytest.mark.parametrize(
    ("modelo", "habilitado", "estado"),
    [(None, False, "desactivado"), (None, True, "no_disponible"), (object(), True, "cargado")],
)
def test_estado_xgboost(modelo, habilitado, estado):
    assert contrato.estado_xgboost(modelo, habilitado) == estado


def test_pipeline_conserva_xgb_model_para_laboratorio():
    assert ejecutar(ESCENAS_POR_ID["E02"])["algoritmo_peso"] == "xgboost"


def test_health_reporta_xgboost_desactivado(client):
    resp = client.get("/health")
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["xgboost_estado"] == "desactivado"
    assert cuerpo["xgboost_loaded"] is False


def test_vision_incluye_advertencia_y_calibracion_informa_xgboost_inactivo(client, db):
    operario = nuevo_usuario("operario")
    db.sembrar(operario)
    headers = bearer(token_acceso(operario))
    resp = client.post(
        "/api/v1/pesajes/vision",
        files={"file": ("c.jpg", b"\xff\xd8\xff\xe0x", "image/jpeg")},
        data={"persistir": "false"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["advertencia"] == contrato.ADVERTENCIA_HUXLEY
    assert "no calibrada contra báscula" in resp.json()["advertencia"]
    assert client.get("/api/v1/pesajes/calibracion", headers=headers).json()["xgboost_activo"] is False


def test_advertencia_para_xgboost():
    assert "datos sintéticos" in contrato.advertencia_peso("xgboost")
