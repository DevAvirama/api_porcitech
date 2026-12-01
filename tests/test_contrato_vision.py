"""Ola 2 · 2.3 — Contrato aditivo de los pesajes por visión (D2).

- `/vision` acepta `fuente_captura`, `inclinacion_deg`, `id_pesaje_bascula` y
  `metadatos_captura` (JSON con la focal, resolución, modelo…), todos opcionales.
- La respuesta añade `fuente_captura`, `escala_medida`, `motivo_rechazo`,
  `incertidumbre_kg` y `version_modelo` sin quitar campos existentes.
- Todo pesaje `vision_ai` nuevo llena las columnas de D2.
- Los errores nuevos llevan `{"detail": texto, "codigo": id}`; las validaciones de la
  petición ocurren antes de invocar YOLO.
"""
import json
import uuid
from datetime import datetime, timezone

import pytest

from app.api.v1.endpoints import pesajes
from app.models.pesaje import RegistroPeso, RegistroPesoIdempotencia
from app.vision import contrato
from tests.fakes import RESULTADO_INFERENCIA, bearer, nuevo_animal, nuevo_corral, nuevo_usuario, token_acceso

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


@pytest.fixture
def inferencia(monkeypatch):
    """Inferencia falsa configurable; cuenta las llamadas a YOLO."""
    estado = {"llamadas": 0, "resultado": dict(RESULTADO_INFERENCIA)}

    def _inferir(*args, **kwargs):
        estado["llamadas"] += 1
        return dict(estado["resultado"])

    monkeypatch.setattr(pesajes, "ejecutar_inferencia_morfometrica_sync", _inferir)
    return estado


def _enviar(client, escenario, **extra):
    data = {"id_cerdo": str(escenario["animal"].id), "persistir": "true", **extra}
    return client.post(URL, files=IMAGEN, data=data, headers=escenario["headers"])


def _registros(db):
    return [o for o in db.anadidos if isinstance(o, RegistroPeso)]


# ---------------------------------------------------------------------------
# Columnas de D2 y campos nuevos de la respuesta
# ---------------------------------------------------------------------------
def test_vision_llena_columnas_d2_y_responde_campos_nuevos(client, db, escenario, inferencia):
    inferencia["resultado"].update(
        metodo_calibracion="aruco_en_vivo", algoritmo_peso="xgboost", angulo_vista="cenital"
    )
    meta = {"focal_mm": 4.2, "focal_35mm_eq": 26, "ancho_px": 3024, "alto_px": 4032, "modelo": "Pixel 7"}
    resp = _enviar(
        client,
        escenario,
        modo_movil="true",
        inclinacion_deg="4.5",
        metadatos_captura=json.dumps(meta),
    )
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["fuente_captura"] == "movil_n1"
    assert cuerpo["escala_medida"] is True
    assert cuerpo["motivo_rechazo"] is None
    assert cuerpo["incertidumbre_kg"] is None
    assert cuerpo["version_modelo"] == "yolo-desconocido+xgb-desconocido"
    assert cuerpo["metodo_calibracion"] == "aruco_en_vivo"
    # Campos existentes intactos (contrato aditivo).
    for campo in ("peso_estimado_kg", "peso_estimado", "imagen_anotada_base64", "pixels_per_cm_utilizado", "fuente"):
        assert campo in cuerpo

    (registro,) = _registros(db)
    assert registro.metodo == "vision_ai"
    assert registro.metodo_calibracion == "aruco_en_vivo"
    assert registro.algoritmo_peso == "xgboost"
    assert registro.angulo_vista == "cenital"
    assert registro.fuente_captura == "movil_n1"
    assert registro.inclinacion_deg == 4.5
    assert registro.metadatos_captura == meta
    assert registro.version_modelo == cuerpo["version_modelo"]
    assert registro.incertidumbre_kg is None and registro.id_pesaje_bascula is None


def test_vision_sin_campos_nuevos_conserva_valores_por_defecto(client, db, escenario, inferencia):
    """Un cliente viejo (sin campos nuevos) sigue funcionando y deja trazabilidad mínima."""
    inferencia["resultado"].pop("metodo_calibracion")
    resp = _enviar(client, escenario)
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["fuente_captura"] == "web_upload"
    assert cuerpo["escala_medida"] is False
    assert cuerpo["metodo_calibracion"] == "fabrica_cenital"
    assert cuerpo["version_modelo"] == "yolo-desconocido+huxley"
    (registro,) = _registros(db)
    assert registro.fuente_captura == "web_upload"
    assert registro.metodo_calibracion == "fabrica_cenital"
    assert registro.algoritmo_peso == "alomorfico_huxley"
    assert registro.metadatos_captura is None and registro.inclinacion_deg is None


def test_version_modelo_usa_las_huellas_del_arranque(client, db, escenario, inferencia):
    from main import app

    app.state.huellas_modelo = {"yolo": "abcd1234", "xgb": "ef567890"}
    try:
        inferencia["resultado"]["algoritmo_peso"] = "xgboost"
        resp = _enviar(client, escenario)
    finally:
        del app.state.huellas_modelo
    assert resp.status_code == 200, resp.text
    assert resp.json()["version_modelo"] == "yolo-abcd1234+xgb-ef567890"
    assert _registros(db)[0].version_modelo == "yolo-abcd1234+xgb-ef567890"


def test_capturar_en_vivo_registra_fuente_dahua_y_escala_guardada(client, db, escenario, dahua, monkeypatch):
    monkeypatch.setattr(
        dahua, "capture_snapshot", lambda *a, **k: {**RESULTADO_INFERENCIA, "metodo_calibracion": "aruco_guardado"}
    )
    resp = client.post(
        "/api/v1/pesajes/capturar-en-vivo",
        json={"id_cerdo": str(escenario["animal"].id), "corral_id": str(escenario["corral"].id)},
        headers=escenario["headers"],
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["fuente_captura"] == "dahua_en_vivo"
    assert resp.json()["escala_medida"] is True
    (registro,) = _registros(db)
    assert registro.fuente_captura == "dahua_en_vivo" and registro.metodo_calibracion == "aruco_guardado"


def test_reintento_devuelve_los_campos_nuevos_guardados(client, db, escenario, inferencia, monkeypatch):
    inferencia["resultado"]["metodo_calibracion"] = "aruco_en_vivo"
    id_local = str(uuid.uuid4())
    r1 = _enviar(client, escenario, id_local=id_local, modo_movil="true")
    assert r1.status_code == 200, r1.text
    monkeypatch.setattr(pesajes.settings, "MOVIL_PESAJE_IA_PERSISTIR", False)
    r2 = _enviar(
        client, escenario, id_local=id_local, modo_movil="true", tiempo_captura="2026-10-01T20:00:00"
    )
    assert r2.status_code == 200, r2.text
    c1, c2 = r1.json(), r2.json()
    assert c2["reintento"] is True and inferencia["llamadas"] == 1
    for campo in ("fuente_captura", "escala_medida", "version_modelo", "metodo_calibracion", "incertidumbre_kg"):
        assert c2[campo] == c1[campo], campo


# ---------------------------------------------------------------------------
# Validación de la petición (antes de YOLO) y formato de error con `codigo`
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "extra,codigo",
    [
        ({"fuente_captura": "dahua_en_vivo"}, "fuente_captura_invalida"),
        ({"fuente_captura": "satelite"}, "fuente_captura_invalida"),
        ({"metadatos_captura": "no-json"}, "metadatos_captura_invalidos"),
        ({"metadatos_captura": "[1, 2]"}, "metadatos_captura_invalidos"),
        ({"metadatos_captura": json.dumps({"focal_mm": -3})}, "metadatos_captura_invalidos"),
        ({"metadatos_captura": json.dumps({"focal_mm": "4.2"})}, "metadatos_captura_invalidos"),
        ({"metadatos_captura": json.dumps({"anidado": {"a": 1}})}, "metadatos_captura_invalidos"),
        ({"metadatos_captura": json.dumps({"x": "y" * 5000})}, "metadatos_captura_invalidos"),
    ],
)
def test_peticion_invalida_es_422_con_codigo_sin_invocar_yolo(client, db, escenario, inferencia, extra, codigo):
    resp = _enviar(client, escenario, **extra)
    assert resp.status_code == 422, resp.text
    cuerpo = resp.json()
    assert cuerpo["codigo"] == codigo
    assert isinstance(cuerpo["detail"], str) and cuerpo["detail"]
    assert inferencia["llamadas"] == 0 and _registros(db) == []


@pytest.mark.parametrize("valor", ["-1", "90.5", "abc"])
def test_inclinacion_fuera_de_rango_es_422(client, escenario, inferencia, valor):
    resp = _enviar(client, escenario, inclinacion_deg=valor)
    assert resp.status_code == 422, resp.text
    assert inferencia["llamadas"] == 0


def _pesaje(escenario, metodo, animal=None):
    return RegistroPeso(
        tiempo=datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc),
        id_registro=uuid.uuid4(),
        id_cerdo=(animal or escenario["animal"]).id,
        corral_id=escenario["corral"].id,
        peso_kg=84.0,
        metodo=metodo,
        sync_status="synced",
    )


def test_id_pesaje_bascula_valido_queda_enlazado(client, db, escenario, inferencia):
    bascula = _pesaje(escenario, "bascula_digital")
    db.sembrar(bascula)
    resp = _enviar(client, escenario, id_pesaje_bascula=str(bascula.id_registro))
    assert resp.status_code == 200, resp.text
    (registro,) = _registros(db)
    assert registro.id_pesaje_bascula == bascula.id_registro


@pytest.mark.parametrize("caso", ["inexistente", "es_ia", "otro_animal"])
def test_id_pesaje_bascula_invalido_es_422_sin_invocar_yolo(client, db, escenario, inferencia, caso):
    if caso == "inexistente":
        objetivo = uuid.uuid4()
    elif caso == "es_ia":
        ref = _pesaje(escenario, "vision_ai")
        db.sembrar(ref)
        objetivo = ref.id_registro
    else:
        otro = nuevo_animal(escenario["corral"])
        ref = _pesaje(escenario, "manual", animal=otro)
        db.sembrar(otro, ref)
        objetivo = ref.id_registro
    resp = _enviar(client, escenario, id_pesaje_bascula=str(objetivo))
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "pesaje_bascula_invalido"
    assert inferencia["llamadas"] == 0 and _registros(db) == []


def test_pesaje_anulado_lleva_codigo(client, db, escenario, inferencia, monkeypatch):
    monkeypatch.setattr(pesajes.settings, "WEB_PESAJE_FOTO_HABILITADO", False)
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
    assert resp.status_code == 404
    assert resp.json()["codigo"] == "pesaje_anulado"
    assert inferencia["llamadas"] == 0


def test_peso_fuera_de_rango_lleva_codigo(client, db, escenario, inferencia):
    inferencia["resultado"]["peso_estimado_kg"] = 900.0
    resp = _enviar(client, escenario)
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "peso_fuera_de_rango"
    assert _registros(db) == []


@pytest.mark.parametrize("valor", ["7.0", "500", "no-numérico", ""])
def test_vision_rechaza_el_campo_retirado_pixels_per_cm(client, escenario, inferencia, valor):
    resp = _enviar(client, escenario, pixels_per_cm=valor, persistir="false")
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == resp.json()["motivo_rechazo"] == "pixels_per_cm_retirado"
    assert "ArUco" in resp.json()["detail"]
    assert inferencia["llamadas"] == 0


@pytest.mark.parametrize("ruta", ["capturar-en-vivo", "camara-rtsp", "stream/config"])
def test_dahua_rechaza_el_campo_retirado_pixels_per_cm(client, db, escenario, dahua, ruta):
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    resp = client.post(
        f"/api/v1/pesajes/{ruta}",
        json={"id_cerdo": str(escenario["animal"].id), "pixels_per_cm": 7.0},
        headers=bearer(token_acceso(admin)),
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["codigo"] == "pixels_per_cm_retirado"
    assert not dahua.capturas and not dahua.llamadas_update_config


# ---------------------------------------------------------------------------
# Unidades de `app/vision/contrato.py`
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "metodo,fuente,esperado",
    [
        ("aruco_en_vivo", "movil_n1", True),
        ("aruco_en_vivo", "web_upload", True),
        ("aruco_guardado", "dahua_en_vivo", True),
        ("aruco_guardado", "camara_rtsp", True),
        ("aruco_guardado", "web_upload", False),
        ("manual_parametro", "dahua_en_vivo", False),
        ("fabrica_cenital", "dahua_en_vivo", False),
        ("adaptativo_movil", "movil_n1", False),
        (None, None, False),
    ],
)
def test_escala_es_medida(metodo, fuente, esperado):
    assert contrato.escala_es_medida(metodo, fuente) is esperado


def test_version_modelo_combina_huellas_y_algoritmo():
    huellas = {"yolo": "11111111", "xgb": "22222222"}
    assert contrato.version_modelo(huellas, "xgboost") == "yolo-11111111+xgb-22222222"
    assert contrato.version_modelo(huellas, "alomorfico_huxley") == "yolo-11111111+huxley"
    assert contrato.version_modelo(None, "xgboost") == "yolo-desconocido+xgb-desconocido"


def test_huella_archivo(tmp_path):
    archivo = tmp_path / "pesos.bin"
    archivo.write_bytes(b"porcitech")
    huella = contrato.huella_archivo(str(archivo))
    assert huella is not None and len(huella) == 8 and int(huella, 16) >= 0
    assert contrato.huella_archivo(str(tmp_path / "no-existe")) is None
    assert contrato.huella_archivo(None) is None


def test_parsear_metadatos_captura_acepta_vacio_y_objeto_plano():
    assert contrato.parsear_metadatos_captura(None) is None
    assert contrato.parsear_metadatos_captura("  ") is None
    datos = {"focal_mm": 4.2, "modelo": "Pixel 7", "hdr": False, "iso": None}
    assert contrato.parsear_metadatos_captura(json.dumps(datos)) == datos


@pytest.mark.parametrize(
    ("web", "movil", "campos", "permitido"),
    [
        (False, True, {}, False),
        (True, False, {}, True),
        (False, True, {"fuente_captura": "web_upload"}, False),
        (True, False, {"modo_movil": "true"}, False),
        (False, True, {"modo_movil": "true"}, True),
        (True, False, {"fuente_captura": "movil_n1"}, False),
        (True, False, {"fuente_captura": "web_upload", "modo_movil": "true"}, False),
    ],
)
def test_v11_persistencia_por_canal(client, db, escenario, inferencia, monkeypatch, web, movil, campos, permitido):
    monkeypatch.setattr(pesajes.settings, "WEB_PESAJE_FOTO_HABILITADO", web)
    monkeypatch.setattr(pesajes.settings, "MOVIL_PESAJE_IA_PERSISTIR", movil)
    resp = _enviar(client, escenario, **campos)
    if permitido:
        assert resp.status_code == 200, resp.text
        assert resp.json()["persistido"] is True
        assert len(_registros(db)) == inferencia["llamadas"] == 1
    else:
        assert resp.status_code == 422, resp.text
        cuerpo = resp.json()
        assert cuerpo["codigo"] == cuerpo["motivo_rechazo"] == "persistencia_ia_deshabilitada"
        assert "persistir=false" in cuerpo["detail"]
        assert _registros(db) == []
        assert inferencia["llamadas"] == 0


@pytest.mark.parametrize("fuente", ["web_upload", "movil_n1"])
def test_v11_vista_previa_disponible_con_flags_apagadas(client, db, escenario, monkeypatch, fuente):
    monkeypatch.setattr(pesajes.settings, "WEB_PESAJE_FOTO_HABILITADO", False)
    monkeypatch.setattr(pesajes.settings, "MOVIL_PESAJE_IA_PERSISTIR", False)
    resp = _enviar(client, escenario, fuente_captura=fuente, persistir="false")
    assert resp.status_code == 200, resp.text
    assert resp.json()["persistido"] is False
    assert _registros(db) == []


def test_v11_no_restringe_captura_dahua(client, db, escenario, monkeypatch):
    monkeypatch.setattr(pesajes.settings, "WEB_PESAJE_FOTO_HABILITADO", False)
    monkeypatch.setattr(pesajes.settings, "MOVIL_PESAJE_IA_PERSISTIR", False)
    resp = client.post(
        "/api/v1/pesajes/capturar-en-vivo",
        json={"id_cerdo": str(escenario["animal"].id)},
        headers=escenario["headers"],
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["persistido"] is True
    assert _registros(db)[0].fuente_captura == "dahua_en_vivo"
