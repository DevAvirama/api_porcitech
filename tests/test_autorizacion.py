"""
T2 / M-20 — Pruebas de autorización por ruta (S1, S2, S3).

Corren sin PostgreSQL ni best.pt: `get_db` se sustituye por `FakeSession` y toda
la E/S de visión por dobles (ver `conftest.py`).

Los casos que hoy fallan por un defecto conocido van en `xfail(strict=True,
raises=AssertionError)`: un error de configuración del test (excepción distinta
de AssertionError) se reporta como fallo, no como xfail; y cuando el defecto se
corrija la prueba pasará (XPASS) y el modo estricto obligará a retirar la marca.
Cada grupo tiene un control que pasa hoy con el mismo montaje.
"""
import re
import uuid

import pytest

from main import app
from tests.fakes import (
    bearer,
    nuevo_animal,
    nuevo_corral,
    nuevo_usuario,
    pares_metodo_ruta,
    token_acceso,
    token_reset,
)

API = "/api/v1"


def _xfail(defecto: str, reason: str):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"{defecto}: {reason}")


XFAIL_S1 = _xfail("S1/C-01", "la ruta no exige Depends(get_current_user); se corrige en S1 (Ola 1)")
XFAIL_S2 = _xfail("S2/A-01", "el token de reset se acepta como token de acceso; se corrige en S2 (Ola 1)")
XFAIL_S3 = _xfail("S3/A-02", "falta RBAC o existe fallback anónimo; se corrige en S3 (Ola 1)")
XFAIL_QR = _xfail("S1/C-01", "/animales/qr devuelve la ficha completa sin token; se corrige en S1 (Ola 1)")


# ---------------------------------------------------------------------------
# S1 · Barrido de rutas sin token
# ---------------------------------------------------------------------------
# Rutas que por diseño no exigen autenticación.
ALLOWLIST_PUBLICA = {
    ("GET", "/"),
    ("GET", "/health"),
    ("GET", f"{API}/status"),
    ("POST", f"{API}/auth/login"),
    ("POST", f"{API}/auth/forgot-password"),
    ("POST", f"{API}/auth/reset-password"),
    # Pública con ficha reducida (decisión 0.2); se prueba aparte más abajo.
    ("GET", f"{API}/animales/qr/{{codigo_qr}}"),
}

# Rutas que hoy responden sin token (sondeo del 2026-11-29 en ENVIRONMENT=development).
# Cada una es un xfail estricto: al protegerla, hay que quitarla de esta lista.
BRECHAS_S1_CONOCIDAS = {
    ("DELETE", f"{API}/pesajes/{{id_registro}}"),
    ("GET", f"{API}/alimentacion/conversion-alimenticia"),
    ("GET", f"{API}/alimentacion/planes"),
    ("GET", f"{API}/alimentacion/raciones"),
    ("GET", f"{API}/animales"),
    ("GET", f"{API}/animales/{{id}}"),
    ("GET", f"{API}/corrales"),
    ("GET", f"{API}/corrales/auditoria-vacios"),
    ("GET", f"{API}/corrales/{{id}}"),
    ("GET", f"{API}/dashboard/alerts"),
    ("GET", f"{API}/dashboard/kpis"),
    ("GET", f"{API}/dashboard/recent-activity"),
    ("GET", f"{API}/inventario/categorias"),
    ("GET", f"{API}/inventario/items"),
    ("GET", f"{API}/inventario/items/{{id}}"),
    ("GET", f"{API}/inventario/lotes/alertas-vencimiento"),
    ("GET", f"{API}/inventario/movimientos"),
    ("GET", f"{API}/pesajes/animal/{{animal_id}}"),
    ("GET", f"{API}/pesajes/calibracion"),
    ("GET", f"{API}/pesajes/corral/{{corral_id}}/gmd"),
    ("GET", f"{API}/pesajes/stream/live"),
    ("GET", f"{API}/pesajes/stream/status"),
    ("GET", f"{API}/reproduccion/destetes"),
    ("GET", f"{API}/reproduccion/partos"),
    ("GET", f"{API}/reproduccion/servicios"),
    ("GET", f"{API}/sanidad/alertas-retiro"),
    ("GET", f"{API}/sanidad/bioseguridad/ejecuciones"),
    ("GET", f"{API}/sanidad/bioseguridad/protocolos"),
    ("GET", f"{API}/sanidad/tratamientos"),
    ("POST", f"{API}/alimentacion/raciones"),
    ("POST", f"{API}/inventario/items"),
    ("POST", f"{API}/inventario/movimientos"),
    ("POST", f"{API}/pesajes/calibrar-aruco"),
    ("POST", f"{API}/pesajes/camara-rtsp"),
    ("POST", f"{API}/pesajes/capturar-en-vivo"),
    ("POST", f"{API}/pesajes/manual"),
    ("POST", f"{API}/pesajes/stream/config"),
    ("POST", f"{API}/pesajes/vision"),
    ("POST", f"{API}/reproduccion/destetes"),
    ("POST", f"{API}/reproduccion/partos"),
    ("POST", f"{API}/reproduccion/servicios"),
    ("POST", f"{API}/sanidad/bioseguridad/ejecuciones"),
    ("POST", f"{API}/sanidad/tratamientos"),
    ("PUT", f"{API}/reproduccion/servicios/{{id}}"),
}

# FastAPI ≥0.14x guarda los routers incluidos como `_IncludedRouter`, así que
# `app.routes` no los aplana: el inventario sale del esquema OpenAPI.
RUTAS = pares_metodo_ruta(app.openapi())


def _url(ruta: str) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), ruta)


def _casos_barrido():
    for metodo, ruta in RUTAS:
        if (metodo, ruta) in ALLOWLIST_PUBLICA:
            continue
        marcas = [XFAIL_S1] if (metodo, ruta) in BRECHAS_S1_CONOCIDAS else []
        yield pytest.param(metodo, ruta, marks=marcas, id=f"{metodo} {ruta}")


def test_listas_s1_referencian_rutas_existentes():
    existentes = set(RUTAS)
    assert not (ALLOWLIST_PUBLICA - existentes), f"Allowlist obsoleta: {ALLOWLIST_PUBLICA - existentes}"
    assert not (BRECHAS_S1_CONOCIDAS - existentes), f"Brechas obsoletas: {BRECHAS_S1_CONOCIDAS - existentes}"
    assert not (ALLOWLIST_PUBLICA & BRECHAS_S1_CONOCIDAS)


@pytest.mark.parametrize("metodo,ruta", list(_casos_barrido()))
def test_s1_ruta_exige_autenticacion(client, db, entorno, metodo, ruta):
    # En development el fallback anónimo no enmascara la falta de dependencia de auth.
    entorno("development")
    resp = client.request(metodo, _url(ruta))
    assert resp.status_code == 401 and db.usos == 0, (
        f"{metodo} {ruta} respondió {resp.status_code} sin token y tocó la BD {db.usos} vez/veces"
    )


# ---------------------------------------------------------------------------
# S1 · /animales/qr/{codigo}: pública con ficha reducida
# ---------------------------------------------------------------------------
CAMPOS_QR_VISIBLES = {"codigo_qr", "codigo_arete", "raza", "sexo", "fecha_nacimiento", "estado"}
CAMPOS_QR_OCULTOS = {"id", "corral_codigo", "peso_actual_kg", "id_padre", "id_madre", "foto_url", "created_at"}


@pytest.fixture
def animal_qr(db):
    corral = nuevo_corral()
    animal = nuevo_animal(corral)
    db.sembrar(corral, animal)
    return animal


def test_qr_publico_responde_sin_token(client, animal_qr):
    resp = client.get(f"{API}/animales/qr/{animal_qr.codigo_qr}")
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["codigo_qr"] == animal_qr.codigo_qr
    assert cuerpo["codigo_arete"] == animal_qr.codigo_arete
    assert cuerpo["raza"] == animal_qr.raza


@XFAIL_QR
def test_qr_anonimo_devuelve_solo_ficha_reducida(client, animal_qr):
    resp = client.get(f"{API}/animales/qr/{animal_qr.codigo_qr}")
    assert resp.status_code == 200, resp.text
    campos = set(resp.json())
    filtrados = campos & CAMPOS_QR_OCULTOS
    assert not filtrados, f"La ficha anónima expone campos privados: {sorted(filtrados)}"
    assert campos == CAMPOS_QR_VISIBLES, f"Campos inesperados: {sorted(campos ^ CAMPOS_QR_VISIBLES)}"


def test_qr_con_token_devuelve_ficha_completa(client, db, animal_qr):
    usuario = nuevo_usuario("operario")
    db.sembrar(usuario)
    resp = client.get(f"{API}/animales/qr/{animal_qr.codigo_qr}", headers=bearer(token_acceso(usuario)))
    assert resp.status_code == 200, resp.text
    assert CAMPOS_QR_VISIBLES | CAMPOS_QR_OCULTOS <= set(resp.json())


# ---------------------------------------------------------------------------
# S2 · El token de restablecimiento no es un token de acceso
# ---------------------------------------------------------------------------
@pytest.fixture
def admin(db):
    usuario = nuevo_usuario("administrador")
    db.sembrar(usuario)
    return usuario


def test_s2_control_token_de_acceso_autentica(client, admin):
    resp = client.get(f"{API}/auth/me", headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    assert resp.json()["email"] == admin.email


@XFAIL_S2
def test_s2_token_reset_rechazado_en_get_current_user(client, admin):
    resp = client.get(f"{API}/auth/me", headers=bearer(token_reset(admin)))
    assert resp.status_code == 401, f"/auth/me aceptó un token de reset ({resp.status_code})"


def test_s2_control_sin_token_en_produccion_es_401(client):
    resp = client.delete(f"{API}/pesajes/{uuid.uuid4()}")
    assert resp.status_code == 401, resp.text


@XFAIL_S2
def test_s2_token_reset_rechazado_en_get_current_user_optional(client, admin):
    resp = client.delete(f"{API}/pesajes/{uuid.uuid4()}", headers=bearer(token_reset(admin)))
    assert resp.status_code == 401, (
        f"DELETE /pesajes aceptó un token de reset como identidad ({resp.status_code})"
    )


# ---------------------------------------------------------------------------
# S3 · RBAC en mutaciones sensibles y sin fallback anónimo
# ---------------------------------------------------------------------------
IMAGEN = {"file": ("foto.jpg", b"\xff\xd8\xff\xe0prueba", "image/jpeg")}


def _peticion(client, accion: str, headers=None):
    ids = {"id_cerdo": str(uuid.uuid4()), "corral_id": str(uuid.uuid4())}
    if accion == "calibrar-aruco":
        return client.post(f"{API}/pesajes/calibrar-aruco", files=IMAGEN, headers=headers)
    if accion == "stream/config":
        return client.post(f"{API}/pesajes/stream/config", json={"channel": 1}, headers=headers)
    if accion == "delete-pesaje":
        return client.delete(f"{API}/pesajes/{uuid.uuid4()}", headers=headers)
    if accion == "vision":
        return client.post(f"{API}/pesajes/vision", files=IMAGEN, data={"persistir": "false"}, headers=headers)
    if accion == "manual":
        return client.post(f"{API}/pesajes/manual", json={**ids, "peso_kg": 80.0}, headers=headers)
    if accion == "capturar-en-vivo":
        return client.post(f"{API}/pesajes/capturar-en-vivo", json={**ids, "persistir": False}, headers=headers)
    if accion == "camara-rtsp":
        return client.post(f"{API}/pesajes/camara-rtsp", json={**ids, "persistir": False}, headers=headers)
    raise ValueError(accion)


MUTACIONES_RESTRINGIDAS = ["calibrar-aruco", "stream/config", "delete-pesaje"]


@pytest.mark.parametrize("accion", MUTACIONES_RESTRINGIDAS)
def test_s3_control_administrador_no_recibe_403(client, admin, accion):
    resp = _peticion(client, accion, headers=bearer(token_acceso(admin)))
    assert resp.status_code not in (401, 403), f"{accion}: {resp.status_code} {resp.text}"


@XFAIL_S3
@pytest.mark.parametrize("accion", MUTACIONES_RESTRINGIDAS)
def test_s3_operario_recibe_403(client, db, accion):
    operario = nuevo_usuario("operario")
    db.sembrar(operario)
    resp = _peticion(client, accion, headers=bearer(token_acceso(operario)))
    assert resp.status_code == 403, f"El operario ejecutó {accion} ({resp.status_code})"


ACCIONES_ANONIMAS = MUTACIONES_RESTRINGIDAS + ["vision", "manual", "capturar-en-vivo", "camara-rtsp"]


def _casos_anonimos():
    for accion in ACCIONES_ANONIMAS:
        yield pytest.param("production", accion, id=f"production-{accion}")
        yield pytest.param("development", accion, marks=[XFAIL_S3], id=f"development-{accion}")


@pytest.mark.parametrize("env,accion", list(_casos_anonimos()))
def test_s3_anonimo_recibe_401_en_cualquier_entorno(client, db, entorno, env, accion):
    entorno(env)
    resp = _peticion(client, accion)
    assert resp.status_code == 401, (
        f"[{env}] {accion} anónimo respondió {resp.status_code}; BD usada {db.usos} vez/veces (fallback)"
    )


def test_s3_control_stream_live_responde_con_token(client, admin):
    resp = client.get(f"{API}/pesajes/stream/live", headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("multipart/x-mixed-replace")


@XFAIL_S3
def test_s3_stream_live_no_modifica_pixels_per_cm(client, dahua, admin):
    resp = client.get(f"{API}/pesajes/stream/live?pixels_per_cm=42", headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    cambios = [c for c in dahua.llamadas_update_config if c.get("pixels_per_cm") is not None]
    assert not cambios, f"Un GET de /stream/live cambió la calibración global: {cambios}"
