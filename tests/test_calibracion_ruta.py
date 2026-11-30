"""
O2 — Ruta de `calibracion_camara.json` en un volumen propio.

En producción CAMERA_CALIBRATION_PATH apunta a /app/calibracion (volumen
`porcitech_calibracion`). Se escribe siempre ahí; si aún no existe, se lee la copia
de `weights/` que viaja en la imagen.
"""
import json
from pathlib import Path

import pytest

from app.core.config import Settings, settings
from app.vision import pipeline

RAIZ_BACKEND = Path(pipeline.__file__).resolve().parents[2]


def _escribir(ruta: Path, ppc: float) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text(json.dumps({"pixels_per_cm_base1280": ppc, "marcador_id": 0}), encoding="utf-8")


@pytest.fixture
def rutas(tmp_path, monkeypatch):
    """Volumen y respaldo de la imagen en directorios temporales (nunca toca weights/)."""
    volumen = tmp_path / "calibracion" / "calibracion_camara.json"
    respaldo = tmp_path / "imagen" / "weights" / "calibracion_camara.json"
    monkeypatch.setattr(settings, "CAMERA_CALIBRATION_PATH", str(volumen))
    monkeypatch.setattr(pipeline, "RUTA_CALIBRACION_RESPALDO", str(respaldo))
    return volumen, respaldo


def test_valor_por_defecto_es_la_ruta_de_weights():
    assert Settings.model_fields["CAMERA_CALIBRATION_PATH"].default == "weights/calibracion_camara.json"


def test_ruta_relativa_se_resuelve_desde_la_raiz_del_backend(monkeypatch):
    monkeypatch.setattr(settings, "CAMERA_CALIBRATION_PATH", "weights/calibracion_camara.json")
    assert pipeline._resolve_calibration_path() == RAIZ_BACKEND / "weights" / "calibracion_camara.json"
    # Sin volumen configurado solo hay una ruta (no se lee dos veces el mismo archivo).
    assert pipeline.rutas_lectura_calibracion() == [RAIZ_BACKEND / "weights" / "calibracion_camara.json"]


def test_ruta_absoluta_se_respeta(monkeypatch):
    monkeypatch.setattr(settings, "CAMERA_CALIBRATION_PATH", "/app/calibracion/calibracion_camara.json")
    assert pipeline._resolve_calibration_path() == Path("/app/calibracion/calibracion_camara.json")
    assert pipeline.rutas_lectura_calibracion() == [
        Path("/app/calibracion/calibracion_camara.json"),
        RAIZ_BACKEND / "weights" / "calibracion_camara.json",
    ]


def test_ruta_vacia_cae_en_weights(monkeypatch):
    monkeypatch.setattr(settings, "CAMERA_CALIBRATION_PATH", "")
    assert pipeline._resolve_calibration_path() == RAIZ_BACKEND / "weights" / "calibracion_camara.json"


def test_volumen_vacio_lee_el_respaldo_de_la_imagen(rutas):
    volumen, respaldo = rutas
    _escribir(respaldo, 6.6)
    assert not volumen.exists()
    assert pipeline.cargar_calibracion_persistente()["pixels_per_cm_base1280"] == 6.6


def test_el_volumen_tiene_prioridad_sobre_el_respaldo(rutas):
    volumen, respaldo = rutas
    _escribir(respaldo, 6.6)
    _escribir(volumen, 7.25)
    assert pipeline.cargar_calibracion_persistente()["pixels_per_cm_base1280"] == 7.25


def test_volumen_corrupto_cae_en_el_respaldo(rutas):
    volumen, respaldo = rutas
    _escribir(respaldo, 6.6)
    volumen.parent.mkdir(parents=True)
    volumen.write_text("{no es json", encoding="utf-8")
    assert pipeline.cargar_calibracion_persistente()["pixels_per_cm_base1280"] == 6.6


def test_sin_ningun_archivo_devuelve_none(rutas):
    assert pipeline.cargar_calibracion_persistente() is None


def test_guardar_escribe_en_el_volumen_y_no_en_weights(rutas):
    volumen, respaldo = rutas
    _escribir(respaldo, 6.6)
    antes = respaldo.read_text(encoding="utf-8")

    datos = pipeline.guardar_calibracion_persistente(8.1, 10.0, 3, "1920x1080")

    assert json.loads(volumen.read_text(encoding="utf-8"))["pixels_per_cm_base1280"] == 8.1
    assert respaldo.read_text(encoding="utf-8") == antes
    assert pipeline.cargar_calibracion_persistente()["pixels_per_cm_base1280"] == datos["pixels_per_cm_base1280"]
    assert not list(volumen.parent.glob(".calib_*.tmp"))
