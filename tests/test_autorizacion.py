"""
T2 / M-20 — Pruebas de autorización por ruta (S1, S2, S3, S5).

Corren sin PostgreSQL ni best.pt: `get_db` se sustituye por `FakeSession` y toda
la E/S de visión por dobles (ver `conftest.py`).

Nacieron en la Ola 0 con los defectos marcados como `xfail(strict=True)`; la Ola 1
(S1–S3) los corrigió y retiró todas las marcas: cualquier regresión falla en CI.
Cada grupo tiene un control positivo con el mismo montaje.
"""
import re
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.core.config import settings
from app.core.security import ALGORITHM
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

# FastAPI ≥0.14x guarda los routers incluidos como `_IncludedRouter`, así que
# `app.routes` no los aplana: el inventario sale del esquema OpenAPI.
RUTAS = pares_metodo_ruta(app.openapi())


def _url(ruta: str) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), ruta)


def _casos_barrido():
    for metodo, ruta in RUTAS:
        if (metodo, ruta) in ALLOWLIST_PUBLICA:
            continue
        yield pytest.param(metodo, ruta, id=f"{metodo} {ruta}")


def test_allowlist_s1_referencia_rutas_existentes():
    existentes = set(RUTAS)
    assert not (ALLOWLIST_PUBLICA - existentes), f"Allowlist obsoleta: {ALLOWLIST_PUBLICA - existentes}"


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
CAMPOS_QR_OCULTOS = {
    "id", "corral_codigo", "peso_actual_kg", "id_padre", "id_madre", "foto_url", "created_at",
    "nombre_alias", "corral_id",
}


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


def test_s2_token_reset_rechazado_en_get_current_user(client, admin):
    resp = client.get(f"{API}/auth/me", headers=bearer(token_reset(admin)))
    assert resp.status_code == 401, f"/auth/me aceptó un token de reset ({resp.status_code})"


def test_s2_control_sin_token_en_produccion_es_401(client):
    resp = client.delete(f"{API}/pesajes/{uuid.uuid4()}")
    assert resp.status_code == 401, resp.text


def test_s2_token_reset_rechazado_en_get_current_user_optional(client, admin):
    resp = client.delete(f"{API}/pesajes/{uuid.uuid4()}", headers=bearer(token_reset(admin)))
    assert resp.status_code == 401, (
        f"DELETE /pesajes aceptó un token de reset como identidad ({resp.status_code})"
    )


def test_s2_token_de_sesion_heredado_sin_typ_rechazado(client, admin):
    """Tokens emitidos antes de S2 (sin `typ`) dejan de valer: todos vuelven a iniciar sesión."""
    ahora = datetime.now(timezone.utc)
    heredado = jwt.encode(
        {"sub": str(admin.id), "email": admin.email, "rol": admin.rol, "iat": ahora,
         "exp": ahora + timedelta(minutes=30)},
        settings.SECRET_KEY,
        algorithm=ALGORITHM,
    )
    resp = client.get(f"{API}/auth/me", headers=bearer(heredado))
    assert resp.status_code == 401, resp.text


def test_s2_token_de_sesion_no_sirve_para_reset_password(client, admin):
    resp = client.post(
        f"{API}/auth/reset-password", json={"token": token_acceso(admin), "new_password": "OtraClave123"}
    )
    assert resp.status_code == 400, resp.text
    assert admin.password_hash == "$2b$12$hash.de.prueba.no.valido"


def test_s2_control_token_reset_sigue_restableciendo(client, db, admin):
    hash_anterior = admin.password_hash
    resp = client.post(
        f"{API}/auth/reset-password", json={"token": token_reset(admin), "new_password": "OtraClave123"}
    )
    assert resp.status_code == 200, resp.text
    assert admin.password_hash != hash_anterior and db.commits == 1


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


@pytest.mark.parametrize("accion", MUTACIONES_RESTRINGIDAS)
def test_s3_operario_recibe_403(client, db, accion):
    operario = nuevo_usuario("operario")
    db.sembrar(operario)
    resp = _peticion(client, accion, headers=bearer(token_acceso(operario)))
    assert resp.status_code == 403, f"El operario ejecutó {accion} ({resp.status_code})"


@pytest.mark.parametrize(("accion", "esperado_403"), [
    ("calibrar-aruco", True),
    ("stream/config", True),
    ("delete-pesaje", False),
])
def test_s3_veterinario_solo_puede_borrar_pesajes(client, db, accion, esperado_403):
    veterinario = nuevo_usuario("veterinario")
    db.sembrar(veterinario)
    resp = _peticion(client, accion, headers=bearer(token_acceso(veterinario)))
    if esperado_403:
        assert resp.status_code == 403, f"El veterinario ejecutó {accion} ({resp.status_code})"
    else:
        assert resp.status_code not in (401, 403), f"{accion}: {resp.status_code} {resp.text}"


def test_s3_no_queda_fallback_anonimo_en_deps():
    import app.api.deps as deps

    assert not hasattr(deps, "resolve_user_or_fallback")


ACCIONES_ANONIMAS = MUTACIONES_RESTRINGIDAS + ["vision", "manual", "capturar-en-vivo", "camara-rtsp"]


def _casos_anonimos():
    for accion in ACCIONES_ANONIMAS:
        yield pytest.param("production", accion, id=f"production-{accion}")
        # Desde S1 el router corta con 401 antes de llegar al fallback anónimo de deps.py
        # (que S3 elimina del código).
        yield pytest.param("development", accion, id=f"development-{accion}")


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


def test_s3_stream_live_no_modifica_pixels_per_cm(client, dahua, admin):
    resp = client.get(f"{API}/pesajes/stream/live?pixels_per_cm=42", headers=bearer(token_acceso(admin)))
    assert resp.status_code == 200, resp.text
    cambios = [c for c in dahua.llamadas_update_config if c.get("pixels_per_cm") is not None]
    assert not cambios, f"Un GET de /stream/live cambió la calibración global: {cambios}"


# ---------------------------------------------------------------------------
# S5 · Ticket de stream (typ=stream_ticket, 60 s) para el <img> del MJPEG
# ---------------------------------------------------------------------------
def _ticket(client, usuario) -> str:
    resp = client.post(f"{API}/pesajes/stream/ticket", headers=bearer(token_acceso(usuario)))
    assert resp.status_code == 200, resp.text
    assert resp.json()["expira_en_s"] == 60
    return resp.json()["ticket"]


def test_s5_ticket_exige_sesion(client):
    assert client.post(f"{API}/pesajes/stream/ticket").status_code == 401


def test_s5_stream_live_abre_con_ticket_sin_cabecera(client, dahua, admin):
    resp = client.get(f"{API}/pesajes/stream/live", params={"ticket": _ticket(client, admin)})
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("multipart/x-mixed-replace")


@pytest.mark.parametrize(
    "metodo,ruta",
    [("GET", "/auth/me"), ("GET", "/pesajes/stream/status"), ("GET", "/animales"), ("DELETE", "/pesajes/{id}")],
)
def test_s5_ticket_rechazado_en_otros_endpoints(client, db, admin, metodo, ruta):
    ticket = _ticket(client, admin)
    resp = client.request(metodo, _url(f"{API}{ruta}"), headers=bearer(ticket))
    assert resp.status_code == 401, f"{metodo} {ruta} aceptó un ticket de stream ({resp.status_code})"


def test_s5_ticket_vencido_rechazado(client, dahua, admin):
    pasado = datetime.now(timezone.utc) - timedelta(seconds=120)
    vencido = jwt.encode(
        {"sub": str(admin.id), "typ": "stream_ticket", "iat": pasado, "exp": pasado + timedelta(seconds=60)},
        settings.SECRET_KEY,
        algorithm=ALGORITHM,
    )
    resp = client.get(f"{API}/pesajes/stream/live", params={"ticket": vencido})
    assert resp.status_code == 401, resp.text


def test_s5_token_de_sesion_no_sirve_como_ticket(client, dahua, admin):
    resp = client.get(f"{API}/pesajes/stream/live", params={"ticket": token_acceso(admin)})
    assert resp.status_code == 401, resp.text


def test_s5_cookie_de_sesion_ya_no_abre_el_stream(client, dahua, admin):
    client.cookies.set("token", token_acceso(admin))
    try:
        resp = client.get(f"{API}/pesajes/stream/live")
    finally:
        client.cookies.clear()
    assert resp.status_code == 401, resp.text
