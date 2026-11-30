"""
Ola 3 — Rechazos del pipeline de visión con `motivo_rechazo`.

V2 / V-02, A-07, P0-2: con `VISION_REQUIERE_ESCALA_MEDIDA` encendida, sin escala medida
(ArUco en la imagen o calibración de la cámara fija) la API responde 422
`escala_no_determinable`: nunca la escala adaptativa (139/147/52 kg) ni la de fábrica ni un
`pixels_per_cm` manual. Con la flag apagada (Ola 3) la conducta no cambia.

Todo rechazo del pipeline (`RechazoVision`) llega al cliente como
`{"detail": texto, "codigo": id, "motivo_rechazo": id}` con 422.
"""
import numpy as np
import pytest

from app.api.v1.endpoints import pesajes
from app.core.config import settings
from app.models.pesaje import RegistroPeso
from app.vision import pipeline
from tests.fakes import bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso
from tests.golden.escenas import ESCENAS_POR_ID, ejecutar

API = "/api/v1/pesajes"
IMAGEN = {"file": ("cerdo.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}
FIJA = "dahua_principal"


@pytest.fixture
def flag_escala(monkeypatch):
    def _fijar(valor: bool) -> None:
        monkeypatch.setattr(settings, "VISION_REQUIERE_ESCALA_MEDIDA", valor)

    return _fijar


def _escena(eid, **kwargs):
    escena = ESCENAS_POR_ID[eid]
    if kwargs:
        from dataclasses import replace

        escena = replace(escena, kwargs={**escena.kwargs, **kwargs})
    return escena


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
def test_flag_apagada_por_defecto_conserva_la_escala_adaptativa(flag_escala):
    flag_escala(False)
    resultado = ejecutar(_escena("E08"))
    assert resultado["metodo_calibracion"] == "adaptativo_movil"


@pytest.mark.parametrize(
    ("eid", "kwargs"),
    [
        pytest.param("E08", {}, id="movil-sin-marcador-adaptativo"),
        pytest.param("E06", {}, id="pixels_per_cm-manual"),
        pytest.param("E07", {"camara_id": None}, id="calibracion-guardada-en-foto-subida"),
    ],
)
def test_flag_encendida_rechaza_sin_escala_medida(flag_escala, eid, kwargs):
    flag_escala(True)
    with pytest.raises(pipeline.RechazoVision) as info:
        ejecutar(_escena(eid, **kwargs))
    assert info.value.codigo == "escala_no_determinable"
    assert "marcador" in str(info.value)


def test_flag_encendida_rechaza_la_camara_fija_sin_calibracion(flag_escala):
    flag_escala(True)
    from dataclasses import replace

    escena = replace(ESCENAS_POR_ID["E07"], calibracion_guardada=None)
    with pytest.raises(pipeline.RechazoVision, match="Calibre la cámara") as info:
        ejecutar(escena)
    assert info.value.codigo == "escala_no_determinable"


@pytest.mark.parametrize(
    ("eid", "metodo"),
    [("E01", "aruco_en_vivo"), ("E05", "aruco_en_vivo"), ("E07", "aruco_guardado")],
)
def test_flag_encendida_admite_escala_medida(flag_escala, eid, metodo):
    flag_escala(True)
    assert ejecutar(ESCENAS_POR_ID[eid])["metodo_calibracion"] == metodo


def test_rechazo_antes_de_invocar_yolo(flag_escala, monkeypatch):
    flag_escala(True)
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: None)

    def _yolo_prohibido(*args, **kwargs):
        raise AssertionError("YOLO no debe ejecutarse sin escala medida")

    monkeypatch.setattr(pipeline, "predict_yolo_safe", _yolo_prohibido)
    lienzo = np.full((720, 1280, 3), 90, dtype=np.uint8)
    with pytest.raises(pipeline.RechazoVision):
        pipeline.ejecutar_inferencia_morfometrica_sync(model=None, img_bgr=lienzo, modo_movil=True)


@pytest.mark.parametrize(("eid", "codigo"), [("R01", "cerdo_en_borde"), ("R02", "area_insuficiente")])
def test_rechazos_existentes_llevan_codigo(eid, codigo):
    with pytest.raises(pipeline.RechazoVision) as info:
        ejecutar(ESCENAS_POR_ID[eid])
    assert info.value.codigo == codigo
    assert isinstance(info.value, ValueError)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@pytest.fixture
def escenario(db):
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    operario = nuevo_usuario("operario")
    db.sembrar(corral, animal, operario)
    return {"animal": animal, "headers": bearer(token_acceso(operario))}


def test_vision_movil_sin_marcador_con_flag_da_422_y_no_persiste(client, db, escenario, flag_escala, monkeypatch):
    """Criterio de V2: foto móvil sin marcador → 422 con motivo_rechazo; nunca 139/147/52 kg."""
    flag_escala(True)
    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", pipeline.ejecutar_inferencia_morfometrica_sync)
    monkeypatch.setattr(pipeline, "cargar_calibracion_persistente", lambda: {"pixels_per_cm_base1280": 6.6})
    monkeypatch.setattr(
        pesajes, "decodificar_bytes_imagen_sync", lambda *a, **k: np.full((1280, 720, 3), 90, dtype=np.uint8)
    )
    resp = client.post(
        f"{API}/vision",
        files=IMAGEN,
        data={"id_cerdo": str(escenario["animal"].id), "persistir": "true", "modo_movil": "true"},
        headers=escenario["headers"],
    )
    assert resp.status_code == 422, resp.text
    cuerpo = resp.json()
    assert cuerpo["codigo"] == "escala_no_determinable"
    assert cuerpo["motivo_rechazo"] == "escala_no_determinable"
    assert isinstance(cuerpo["detail"], str) and "marcador" in cuerpo["detail"]
    assert not [o for o in db.anadidos if isinstance(o, RegistroPeso)]


def test_rechazo_del_pipeline_en_vision_lleva_codigo_y_motivo(client, escenario, monkeypatch):
    def _rechazar(*args, **kwargs):
        raise pipeline.RechazoVision("cerdo_en_borde", "El porcino toca el borde del encuadre.")

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _rechazar)
    resp = client.post(f"{API}/vision", files=IMAGEN, data={"persistir": "false"}, headers=escenario["headers"])
    assert resp.status_code == 422
    assert resp.json() == {
        "detail": "El porcino toca el borde del encuadre.",
        "codigo": "cerdo_en_borde",
        "motivo_rechazo": "cerdo_en_borde",
    }


def test_rechazo_en_captura_en_vivo_lleva_codigo_y_motivo(client, escenario, dahua, monkeypatch):
    def _rechazar(*args, **kwargs):
        raise pipeline.RechazoVision("escala_no_determinable", "Sin escala medida.")

    monkeypatch.setattr(dahua, "capture_snapshot", _rechazar)
    resp = client.post(
        f"{API}/capturar-en-vivo",
        json={"id_cerdo": str(escenario["animal"].id), "persistir": False},
        headers=escenario["headers"],
    )
    assert resp.status_code == 422
    assert resp.json()["motivo_rechazo"] == "escala_no_determinable"


def test_error_con_codigo_sin_motivo_conserva_el_formato_de_la_ola_2(client, escenario):
    resp = client.post(
        f"{API}/vision", files=IMAGEN, data={"persistir": "false", "fuente_captura": "satelite"},
        headers=escenario["headers"],
    )
    assert resp.status_code == 422
    assert set(resp.json()) == {"detail", "codigo"}


def test_value_error_generico_conserva_detail_de_texto(client, escenario, monkeypatch):
    """Un ValueError que no es RechazoVision sigue siendo 422 con solo `detail`."""
    def _fallo(*args, **kwargs):
        raise ValueError("El factor de calibración pixels_per_cm debe ser mayor a 0.")

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _fallo)
    resp = client.post(f"{API}/vision", files=IMAGEN, data={"persistir": "false"}, headers=escenario["headers"])
    assert resp.status_code == 422
    assert resp.json() == {"detail": "El factor de calibración pixels_per_cm debe ser mayor a 0."}
