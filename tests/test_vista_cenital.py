"""
V6-BE / V-07, P0-5 — Solo vista cenital.

- Sin factores de vista (0.84/0.72) ni autoclasificación: ninguna respuesta aplica un
  factor ≠ 1 y `angulo_vista` es siempre "cenital".
- `auto`, `superior`, nulo (y valores no reconocidos) se tratan como cenital.
- `lateral`/`oblicuo` explícitos → 422 `vista_no_cenital` de inmediato (sin flag), sin
  leer la imagen ni invocar YOLO. Son las opciones "Lateral" y "3/4 Oblicuo" del móvil.
"""
import pytest

from app.api.v1.endpoints import pesajes
from app.vision import pipeline
from tests.fakes import RESULTADO_INFERENCIA, bearer, nuevo_usuario, token_acceso
from tests.golden.escenas import ESCENAS_POR_ID, ejecutar

API = "/api/v1/pesajes/vision"
IMAGEN = {"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}


@pytest.mark.parametrize("valor", [None, "", "auto", "AUTO", "cenital", "superior", "top", "dorsal", " Cenital "])
def test_alias_cenitales(valor):
    assert pipeline.normalizar_angulo_vista(valor) == "cenital"


def test_valor_no_reconocido_se_trata_como_cenital(caplog):
    assert pipeline.normalizar_angulo_vista("cualquiera") == "cenital"
    assert "no reconocido" in caplog.text


@pytest.mark.parametrize("valor", ["lateral", "oblicuo", "Lateral", "perfil", "3/4", "tres_cuartos", "libre"])
def test_vistas_no_cenitales_se_rechazan(valor):
    with pytest.raises(pipeline.RechazoVision) as info:
        pipeline.normalizar_angulo_vista(valor)
    assert info.value.codigo == "vista_no_cenital"


def test_sin_factores_de_vista_en_el_pipeline():
    assert not hasattr(pipeline, "_VIEWPOINT_FACTORS")
    assert not hasattr(pipeline, "_inferir_angulo_vista")


def test_silueta_corta_en_auto_se_mide_como_cenital_sin_factores():
    """E09 (90×55 cm) antes salía 'lateral' con área ×0.72; ahora mide su tamaño real."""
    resultado = ejecutar(ESCENAS_POR_ID["E09"])
    assert resultado["angulo_vista"] == "cenital"
    assert resultado["largo_cm"] == pytest.approx(90.0, rel=0.02)
    assert resultado["ancho_cm"] == pytest.approx(55.0, rel=0.02)


@pytest.fixture
def operario_headers(db):
    operario = nuevo_usuario("operario")
    db.sembrar(operario)
    return bearer(token_acceso(operario))


@pytest.fixture
def espias(monkeypatch):
    llamadas = {"inferencia": 0, "decodificacion": 0}

    def _inferir(*args, **kwargs):
        llamadas["inferencia"] += 1
        return dict(RESULTADO_INFERENCIA)

    def _decodificar(*args, **kwargs):
        llamadas["decodificacion"] += 1
        import numpy as np

        return np.zeros((720, 1280, 3), dtype=np.uint8)

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferir)
    monkeypatch.setattr(pesajes, "decodificar_bytes_imagen_sync", _decodificar)
    return llamadas


@pytest.mark.parametrize("valor", ["lateral", "oblicuo"])
def test_vision_lateral_u_oblicua_da_422_de_inmediato(client, operario_headers, espias, valor):
    resp = client.post(API, files=IMAGEN, data={"persistir": "false", "angulo_vista": valor}, headers=operario_headers)
    assert resp.status_code == 422, resp.text
    cuerpo = resp.json()
    assert cuerpo["codigo"] == cuerpo["motivo_rechazo"] == "vista_no_cenital"
    assert "cenital" in cuerpo["detail"]
    assert espias == {"inferencia": 0, "decodificacion": 0}


@pytest.mark.parametrize("valor", [None, "auto", "cenital"])
def test_vision_cenital_o_auto_sigue_funcionando(client, operario_headers, espias, valor):
    data = {"persistir": "false"}
    if valor is not None:
        data["angulo_vista"] = valor
    resp = client.post(API, files=IMAGEN, data=data, headers=operario_headers)
    assert resp.status_code == 200, resp.text
    assert espias["inferencia"] == 1
