"""
S8 / M-12, M-13, M-14, M-21 — Configuración segura, límite de intentos y revocación.

- Arranque fail-fast en producción con SECRET_KEY de ejemplo o débil.
- Sin credenciales de cámara admin/admin123 por defecto.
- slowapi en /auth/login y recuperación (429 + Retry-After), sin romper TestClient.
- Contraseña mínima de 10 y `current_password` al cambiar la propia.
- `pwd_fp` en la sesión y el ticket de stream; identidad solo por `sub`.
- CORS sin regex por defecto; enlace de reset siempre con FRONTEND_BASE_URL;
  Swagger/OpenAPI desactivado en producción.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from app.core import config
from app.core.config import Settings, settings, validar_configuracion_produccion
from app.core.security import (
    ALGORITHM,
    compute_password_fingerprint,
    create_stream_ticket,
    get_password_hash,
)
from tests.fakes import bearer, nuevo_usuario, token_acceso

API = "/api/v1"
CLAVE_FUERTE = "9f2c4e8a1b7d3f6e0a5c9b2d4f8e1a7c3b6d0f9e2a4c8b1d"


def _cfg(**valores):
    base = {"ENVIRONMENT": "production", "SECRET_KEY": CLAVE_FUERTE}
    base.update(valores)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------------------
# Fail-fast de SECRET_KEY
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "clave",
    [
        pytest.param(config._DEV_SECRET_KEY, id="ejemplo-del-repo"),
        pytest.param("", id="vacia"),
        pytest.param("changeme", id="changeme"),
        pytest.param("corta-de-31-caracteres-xxxxxxxx", id="31-caracteres"),
        pytest.param("a" * 64, id="sin-variedad"),
    ],
)
def test_produccion_no_arranca_con_secret_key_insegura(clave):
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        validar_configuracion_produccion(_cfg(SECRET_KEY=clave))


@pytest.mark.parametrize("clave", [CLAVE_FUERTE, "ci-solo-pruebas-no-usar-en-produccion"])
def test_produccion_arranca_con_secret_key_propia(clave):
    validar_configuracion_produccion(_cfg(SECRET_KEY=clave))


def test_desarrollo_tolera_la_clave_de_ejemplo():
    validar_configuracion_produccion(_cfg(ENVIRONMENT="development", SECRET_KEY=config._DEV_SECRET_KEY))


def test_lifespan_aborta_antes_de_cargar_modelos(monkeypatch):
    from app.core import lifespan as modulo_lifespan

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "SECRET_KEY", config._DEV_SECRET_KEY)
    cargas = []
    monkeypatch.setattr(modulo_lifespan.os.path, "exists", lambda *a: cargas.append(a) or False)

    async def _arrancar():
        async with modulo_lifespan.lifespan(FastAPI()):
            pass

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        asyncio.run(_arrancar())
    assert cargas == []


# ---------------------------------------------------------------------------
# Sin credenciales por defecto
# ---------------------------------------------------------------------------
def test_settings_sin_credenciales_de_camara_por_defecto():
    for nombre in ("DAHUA_CAMERA_USER", "DAHUA_CAMERA_PASSWORD", "DAHUA_RTSP_URL",
                   "DAHUA_SUBSTREAM_RTSP_URL", "DAHUA_THERMAL_RTSP_URL"):
        assert Settings.model_fields[nombre].default == "", nombre


def test_codigo_sin_admin123():
    raiz = Path(__file__).resolve().parents[1]
    archivos = list((raiz / "app").rglob("*.py")) + [raiz / "main.py", raiz / "deploy" / "docker-compose.yml"]
    con_clave = [str(a.relative_to(raiz)) for a in archivos if "admin123" in a.read_text(encoding="utf-8")]
    assert con_clave == []


def test_rtsp_sin_credenciales_no_inventa_usuario(monkeypatch):
    from app.vision.dahua_stream import DahuaStreamManager

    monkeypatch.setattr(settings, "DAHUA_CAMERA_USER", "")
    monkeypatch.setattr(settings, "DAHUA_CAMERA_PASSWORD", "")
    url = DahuaStreamManager().build_rtsp_url()
    assert "@" not in url and "admin" not in url


def test_rtsp_codifica_credenciales(monkeypatch):
    from app.vision.dahua_stream import DahuaStreamManager

    monkeypatch.setattr(settings, "DAHUA_CAMERA_USER", "operador")
    monkeypatch.setattr(settings, "DAHUA_CAMERA_PASSWORD", "p@ss:word/1")
    assert "operador:p%40ss%3Aword%2F1@" in DahuaStreamManager().build_rtsp_url()


# ---------------------------------------------------------------------------
# Límite de intentos (slowapi)
# ---------------------------------------------------------------------------
def _login(client, email="nadie@porcitech.me", password="incorrecta-123", **kwargs):
    return client.post(f"{API}/auth/login", json={"email": email, "password": password}, **kwargs)


def test_login_limitado_por_ip_con_retry_after(client):
    for _ in range(10):
        assert _login(client).status_code == 400
    resp = _login(client)
    assert resp.status_code == 429, resp.text
    assert 1 <= int(resp.headers["Retry-After"]) <= 60
    assert "Demasiados intentos" in resp.json()["detail"]


def test_x_forwarded_for_de_un_par_publico_no_evade_el_limite(client):
    # El par de TestClient ("testclient") no es una red interna: la cabecera se ignora.
    for i in range(10):
        assert _login(client, headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code == 400
    assert _login(client, headers={"X-Forwarded-For": "203.0.113.99"}).status_code == 429


def test_limite_se_reinicia_entre_pruebas(client):
    assert _login(client).status_code == 400


def test_recuperacion_limitada(client):
    for _ in range(5):
        resp = client.post(f"{API}/auth/forgot-password", json={"email": "nadie@porcitech.me"})
        assert resp.status_code == 200
    resp = client.post(f"{API}/auth/forgot-password", json={"email": "nadie@porcitech.me"})
    assert resp.status_code == 429 and "Retry-After" in resp.headers


def _peticion(par: str, xff: str = None) -> Request:
    cabeceras = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request({"type": "http", "client": (par, 1234), "headers": cabeceras, "method": "POST", "path": "/"})


@pytest.mark.parametrize(
    "par,xff,esperada",
    [
        ("172.18.0.5", "8.8.8.8", "8.8.8.8"),  # Caddy en la red de Docker
        ("127.0.0.1", "1.1.1.1, 8.8.8.8", "8.8.8.8"),  # la última la añade el proxy
        ("172.18.0.5", None, "172.18.0.5"),
        ("8.8.8.8", "10.0.0.1", "8.8.8.8"),  # par público: cabecera ignorada
    ],
)
def test_ip_cliente_detras_del_proxy(par, xff, esperada):
    from app.core.rate_limit import ip_cliente

    assert ip_cliente(_peticion(par, xff)) == esperada


# ---------------------------------------------------------------------------
# pwd_fp e identidad por `sub`
# ---------------------------------------------------------------------------
@pytest.fixture
def operario(db):
    # email-validator rechaza el TLD reservado .test que usan los demás dobles.
    usuario = nuevo_usuario("operario", email="operario@porcitech.me")
    usuario.password_hash = get_password_hash("ClaveActual-2026")
    db.sembrar(usuario)
    return usuario


def test_login_emite_pwd_fp_y_sub(client, operario):
    resp = _login(client, operario.email, "ClaveActual-2026")
    assert resp.status_code == 200, resp.text
    payload = jwt.decode(resp.json()["access_token"], settings.SECRET_KEY, algorithms=[ALGORITHM])
    assert payload["sub"] == str(operario.id)
    assert payload["pwd_fp"] == compute_password_fingerprint(operario.password_hash)
    me = client.get(f"{API}/auth/me", headers=bearer(resp.json()["access_token"]))
    assert me.status_code == 200 and me.json()["id"] == str(operario.id)


def _token(usuario, **cambios):
    ahora = datetime.now(timezone.utc)
    payload = {
        "sub": str(usuario.id),
        "email": usuario.email,
        "typ": "access",
        "pwd_fp": compute_password_fingerprint(usuario.password_hash),
        "iat": ahora,
        "exp": ahora + timedelta(minutes=30),
    }
    payload.update(cambios)
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, settings.SECRET_KEY, algorithm=ALGORITHM)


@pytest.mark.parametrize(
    "cambios",
    [
        pytest.param({"pwd_fp": None}, id="sin-pwd_fp"),
        pytest.param({"pwd_fp": "0000000000000000"}, id="pwd_fp-ajeno"),
        pytest.param({"sub": None}, id="solo-email"),
        pytest.param({"sub": "operario@porcitech.test"}, id="sub-no-uuid"),
    ],
)
def test_token_sin_pwd_fp_valido_o_sin_sub_es_401(client, operario, cambios):
    resp = client.get(f"{API}/auth/me", headers=bearer(_token(operario, **cambios)))
    assert resp.status_code == 401, resp.text


def test_identidad_por_sub_ignora_el_email_del_token(client, db, operario):
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    resp = client.get(f"{API}/auth/me", headers=bearer(_token(operario, email=admin.email)))
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == str(operario.id) and resp.json()["rol"] == "operario"


def _cambiar_clave(client, usuario, token, **cuerpo):
    return client.put(f"{API}/usuarios/{usuario.id}", json=cuerpo, headers=bearer(token))


def test_cambio_de_clave_propia_exige_current_password(client, operario):
    token = token_acceso(operario)
    hash_anterior = operario.password_hash
    assert _cambiar_clave(client, operario, token, password="NuevaClave-2027").status_code == 400
    resp = _cambiar_clave(client, operario, token, password="NuevaClave-2027", current_password="equivocada-1")
    assert resp.status_code == 400 and "actual" in resp.json()["detail"]
    assert operario.password_hash == hash_anterior


def test_cambio_de_clave_propia_revoca_las_sesiones(client, operario):
    token = token_acceso(operario)
    ticket = create_stream_ticket(str(operario.id), operario.password_hash)
    resp = _cambiar_clave(
        client, operario, token, password="NuevaClave-2027", current_password="ClaveActual-2026"
    )
    assert resp.status_code == 200, resp.text
    assert client.get(f"{API}/auth/me", headers=bearer(token)).status_code == 401
    assert client.get(f"{API}/pesajes/stream/live", params={"ticket": ticket}).status_code == 401
    assert _login(client, operario.email, "NuevaClave-2027").status_code == 200


def test_admin_cambia_la_clave_de_otro_sin_current_password(client, db, operario):
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    sesion_operario = token_acceso(operario)
    resp = _cambiar_clave(client, operario, token_acceso(admin), password="Restablecida-2027")
    assert resp.status_code == 200, resp.text
    assert client.get(f"{API}/auth/me", headers=bearer(sesion_operario)).status_code == 401


def test_admin_tambien_confirma_su_propia_clave(client, db):
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    assert _cambiar_clave(client, admin, token_acceso(admin), password="NuevaClave-2027").status_code == 400


@pytest.mark.parametrize(
    "metodo,ruta,cuerpo",
    [
        ("PUT", "/usuarios/{id}", {"password": "Corta-123", "current_password": "ClaveActual-2026"}),
        ("POST", "/usuarios", {"nombre": "A", "apellido": "B", "email": "x@porcitech.test", "password": "Corta-123"}),
    ],
)
def test_contrasena_minima_de_10(client, db, operario, metodo, ruta, cuerpo):
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    token = token_acceso(operario if metodo == "PUT" else admin)
    resp = client.request(metodo, API + ruta.format(id=operario.id), json=cuerpo, headers=bearer(token))
    assert resp.status_code == 422, resp.text


def test_reset_exige_10_caracteres(client, operario):
    from tests.fakes import token_reset

    resp = client.post(f"{API}/auth/reset-password", json={"token": token_reset(operario), "new_password": "Corta-123"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# CORS, enlace de reset y documentación
# ---------------------------------------------------------------------------
def _preflight(client, origen):
    return client.options(
        f"{API}/auth/login",
        headers={"Origin": origen, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type"},
    )


def test_cors_rechaza_origen_de_una_etiqueta(client):
    assert settings.CORS_ORIGIN_REGEX == "" or "porcitech" in settings.CORS_ORIGIN_REGEX
    resp = _preflight(client, "http://atacante")
    assert "access-control-allow-origin" not in resp.headers


def test_cors_acepta_origen_configurado(client):
    origen = settings.CORS_ORIGINS[0]
    resp = _preflight(client, origen)
    assert resp.headers.get("access-control-allow-origin") == origen


def test_enlace_de_reset_usa_siempre_frontend_base_url(client, db, operario, monkeypatch):
    from app.api.v1.endpoints import auth

    enviados = []
    monkeypatch.setattr(auth, "send_password_reset_email", lambda **k: enviados.append(k))
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://porcitech.me")
    resp = client.post(
        f"{API}/auth/forgot-password",
        json={"email": operario.email},
        headers={"Origin": settings.CORS_ORIGINS[0]},
    )
    assert resp.status_code == 200
    assert enviados and enviados[0]["reset_url"].startswith("https://porcitech.me/reset-password?token=")


def test_documentacion_desactivada_en_produccion():
    from main import rutas_documentacion

    assert rutas_documentacion(True) == {"openapi_url": None, "docs_url": None, "redoc_url": None}
    assert rutas_documentacion(False)["docs_url"] == f"{API}/docs"


def test_documentacion_de_la_app_segun_entorno_de_arranque(client):
    """El entorno se evalúa al importar `main` (`client` cambia ENVIRONMENT después)."""
    import main

    resp = client.get(f"{API}/openapi.json")
    if main._RUTAS_DOCS["openapi_url"] is None:
        assert main.app.openapi_url is None and resp.status_code == 404
        assert client.get(f"{API}/docs").status_code == 404
    else:
        assert resp.status_code == 200
