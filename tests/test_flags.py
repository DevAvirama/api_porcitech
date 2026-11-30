"""Feature flags de visión (PLAN_MEJORAS §3, tarea 0.5).

Los valores por defecto deben preservar la conducta actual hasta que V2/V11 las
enciendan. `_env_file=None` evita que un `.env` local altere la prueba.
"""
import pytest

from app.core.config import Settings

FLAGS = (
    "VISION_REQUIERE_ESCALA_MEDIDA",
    "WEB_PESAJE_FOTO_HABILITADO",
    "MOVIL_PESAJE_IA_PERSISTIR",
    "VISION_XGBOOST_HABILITADO",
)


@pytest.fixture
def sin_flags_en_entorno(monkeypatch):
    for nombre in FLAGS:
        monkeypatch.delenv(nombre, raising=False)
    return monkeypatch


def test_valores_por_defecto_preservan_conducta_actual(sin_flags_en_entorno):
    s = Settings(_env_file=None)
    assert s.VISION_REQUIERE_ESCALA_MEDIDA is False
    assert s.WEB_PESAJE_FOTO_HABILITADO is True
    assert s.MOVIL_PESAJE_IA_PERSISTIR is True
    # V7 (Ola 3): XGBoost apagado en todos los entornos.
    assert s.VISION_XGBOOST_HABILITADO is False


@pytest.mark.parametrize("nombre", FLAGS)
@pytest.mark.parametrize(("crudo", "esperado"), [("true", True), ("1", True), ("false", False), ("0", False)])
def test_flag_se_lee_del_entorno(sin_flags_en_entorno, nombre, crudo, esperado):
    sin_flags_en_entorno.setenv(nombre, crudo)
    assert getattr(Settings(_env_file=None), nombre) is esperado
