"""
V8 / V-10, P0-7 — Un solo sujeto válido por escena.

- El sujeto es el cerdo más cercano al centro (no el de mayor confianza).
- 422 `multiples_cerdos` si otro cerdo tiene área > 30 % del sujeto; `cerdos_en_contacto`
  si otra máscara queda a ≤ 3 px; `cerdo_en_borde` si el sujeto toca el borde (6 px).
- `validar_bordes` se acepta pero se ignora: el borde se valida siempre.
- Sin reintento con `conf=0.22`.
"""
from dataclasses import replace

import cv2
import numpy as np
import pytest

from app.vision import pipeline
from tests.golden.escenas import COLORES_CERDO, ESCENAS_POR_ID, cargar_png, ejecutar
from tests.yolo_falso import resultado_yolo_falso


def _silueta(x1, y1, x2, y2, conf=0.9, area=None):
    contorno = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]], dtype=np.int32)
    return {
        "confianza": conf,
        "x1": float(x1),
        "y1": float(y1),
        "x2": float(x2),
        "y2": float(y2),
        "contorno_pts": contorno,
        "area_px2": float(area if area is not None else (x2 - x1) * (y2 - y1)),
        "centro": ((x1 + x2) / 2.0, (y1 + y2) / 2.0),
    }


def test_sujeto_central_aunque_tenga_menor_confianza():
    resultado = ejecutar(ESCENAS_POR_ID["E12"])
    assert resultado["confianza"] == pytest.approx(0.80)
    assert resultado["peso_estimado_kg"] == pytest.approx(ejecutar(ESCENAS_POR_ID["E01"])["peso_estimado_kg"])


@pytest.mark.parametrize(("proporcion", "rechaza"), [(0.30, False), (0.31, True)])
def test_umbral_del_segundo_cerdo_es_30_por_ciento(proporcion, rechaza):
    sujeto = _silueta(500, 300, 800, 420, conf=0.5)
    otro = _silueta(50, 50, 150, 150, conf=0.99, area=sujeto["area_px2"] * proporcion)
    if rechaza:
        with pytest.raises(pipeline.RechazoVision) as info:
            pipeline.seleccionar_sujeto([otro, sujeto], 1280, 720)
        assert info.value.codigo == "multiples_cerdos"
    else:
        principal, otras = pipeline.seleccionar_sujeto([otro, sujeto], 1280, 720)
        assert principal is sujeto and otras == [otro]


def test_dos_cerdos_grandes_es_multiples_cerdos():
    with pytest.raises(pipeline.RechazoVision) as info:
        ejecutar(ESCENAS_POR_ID["E11"])
    assert info.value.codigo == "multiples_cerdos"


def test_r03_es_contacto_por_dilatacion_sin_solape():
    """Las siluetas de R03 no se solapan: las separa una franja de 1–3 px que la dilatación cubre."""
    escena = ESCENAS_POR_ID["R03"]
    img = cargar_png(escena)
    mascaras = [np.all(img == np.array(c, dtype=np.uint8), axis=2).astype(np.uint8) for c in COLORES_CERDO]
    assert not np.any(mascaras[0] & mascaras[1])
    nucleo = np.ones((3, 3), dtype=np.uint8)  # 1 px de dilatación no basta para tocarse
    assert not np.any(cv2.dilate(mascaras[0], nucleo) & mascaras[1])
    with pytest.raises(pipeline.RechazoVision) as info:
        ejecutar(escena)
    assert info.value.codigo == "cerdos_en_contacto"


def test_sin_dilatacion_r03_se_aceptaria(monkeypatch):
    """Control: la regla de contacto es la que rechaza R03 (el pequeño ocupa < 30 %)."""
    monkeypatch.setattr(pipeline, "DILATACION_CONTACTO_PX", 0)
    assert ejecutar(ESCENAS_POR_ID["R03"])["confianza"] == pytest.approx(0.80)


def test_contacto_sin_mascara_usa_las_cajas():
    a = _silueta(100, 100, 300, 200)
    b = _silueta(302, 120, 400, 180)
    a["contorno_pts"] = b["contorno_pts"] = None
    assert pipeline.siluetas_en_contacto(a, b, 1280, 720)
    b2 = _silueta(310, 120, 400, 180)
    b2["contorno_pts"] = None
    assert not pipeline.siluetas_en_contacto(a, b2, 1280, 720)


def test_borde_se_valida_aunque_validar_bordes_sea_false():
    escena = replace(ESCENAS_POR_ID["R01"], kwargs={"validar_bordes": False})
    with pytest.raises(pipeline.RechazoVision) as info:
        ejecutar(escena)
    assert info.value.codigo == "cerdo_en_borde"


def test_borde_solo_importa_para_el_sujeto():
    sujeto = _silueta(500, 300, 800, 420)
    pequeno_en_borde = _silueta(0, 0, 60, 40)
    principal, _ = pipeline.seleccionar_sujeto([pequeno_en_borde, sujeto], 1280, 720)
    assert principal is sujeto


def test_sin_reintento_con_umbral_bajo(monkeypatch):
    umbrales = []

    def _yolo(model, img_bgr, conf=0.45, **kwargs):
        umbrales.append(conf)
        return resultado_yolo_falso([])

    monkeypatch.setattr(pipeline, "predict_yolo_safe", _yolo)
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: None)
    with pytest.raises(pipeline.RechazoVision) as info:
        pipeline.ejecutar_inferencia_morfometrica_sync(model=None, img_bgr=np.zeros((720, 1280, 3), np.uint8))
    assert info.value.codigo == "sin_deteccion"
    assert umbrales == [0.45]
