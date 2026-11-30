"""S4 / A-03 — Allowlist de cámaras: sin `rtsp_url` del cliente y sin hosts arbitrarios.

DNS simulado: `socket.getaddrinfo` se sustituye para que las pruebas no dependan de la
red ni de que exista un host `db` (en Docker Compose resolvería a la base de datos).
"""
import socket
import uuid

import pytest

from app.core import camaras
from app.core.camaras import CamaraNoPermitida, validar_host_camara, validar_url_rtsp
from app.core.config import settings
from tests.fakes import bearer, nuevo_usuario, token_acceso

API = "/api/v1"
DNS_FALSO = {
    "db": "172.18.0.2",  # contenedor PostgreSQL en la red de Docker Compose
    "camara-corral.local": "10.20.0.7",
    "metadata.interna": "169.254.169.254",
}


@pytest.fixture(autouse=True)
def dns_y_config(monkeypatch):
    def getaddrinfo(host, *args, **kwargs):
        if host not in DNS_FALSO:
            raise socket.gaierror(f"host desconocido: {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (DNS_FALSO[host], 0))]

    monkeypatch.setattr(camaras.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(settings, "CAMARAS_PERMITIDAS", "")
    monkeypatch.setattr(settings, "DAHUA_CAMERA_IP", "192.168.1.108")
    url = "rtsp://u:p@192.168.1.108:554/cam/realmonitor?channel=1&subtype=0"
    for nombre in ("DAHUA_RTSP_URL", "DAHUA_SUBSTREAM_RTSP_URL", "DAHUA_THERMAL_RTSP_URL"):
        monkeypatch.setattr(settings, nombre, url)
    return monkeypatch


# ---------------------------------------------------------------------------
# Unidad
# ---------------------------------------------------------------------------
def test_camara_configurada_permitida():
    assert validar_host_camara("192.168.1.108") == "192.168.1.108"
    assert validar_url_rtsp(settings.DAHUA_RTSP_URL)


@pytest.mark.parametrize(
    "host",
    ["db", "10.0.0.5", "192.168.1.1", "8.8.8.8", "127.0.0.1", "localhost", "169.254.169.254",
     "metadata.interna", "host-inexistente", "", "a b", "user@192.168.1.108"],
)
def test_hosts_no_registrados_rechazados(host):
    with pytest.raises(CamaraNoPermitida):
        validar_host_camara(host)


@pytest.mark.parametrize("url", ["rtsp://db:5432", "rtsp://10.0.0.5/stream", "http://192.168.1.108/", "rtsp://"])
def test_urls_no_registradas_rechazadas(url):
    with pytest.raises(CamaraNoPermitida):
        validar_url_rtsp(url)


def test_allowlist_por_cidr_y_por_nombre(dns_y_config):
    dns_y_config.setattr(settings, "CAMARAS_PERMITIDAS", "10.0.0.0/24, camara-corral.local")
    assert validar_host_camara("10.0.0.5") == "10.0.0.5"
    assert validar_host_camara("camara-corral.local") == "camara-corral.local"
    assert validar_host_camara("10.20.0.7") == "10.20.0.7"
    with pytest.raises(CamaraNoPermitida):
        validar_host_camara("10.0.1.5")


def test_rangos_prohibidos_aunque_esten_listados(dns_y_config):
    dns_y_config.setattr(settings, "CAMARAS_PERMITIDAS", "127.0.0.1, 169.254.0.0/16, metadata.interna")
    for host in ("127.0.0.1", "169.254.169.254", "metadata.interna"):
        with pytest.raises(CamaraNoPermitida):
            validar_host_camara(host)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@pytest.fixture
def admin_headers(db):
    admin = nuevo_usuario("administrador")
    db.sembrar(admin)
    return bearer(token_acceso(admin))


def _ids():
    return {"id_cerdo": str(uuid.uuid4()), "corral_id": str(uuid.uuid4()), "persistir": False}


@pytest.mark.parametrize("rtsp_url", ["rtsp://db:5432", "rtsp://10.0.0.5/stream", "rtsp://192.168.1.108/x"])
def test_camara_rtsp_rechaza_rtsp_url_del_cliente(client, admin_headers, rtsp_url):
    resp = client.post(f"{API}/pesajes/camara-rtsp", json={**_ids(), "rtsp_url": rtsp_url}, headers=admin_headers)
    assert resp.status_code == 422, resp.text


def test_camara_rtsp_usa_la_camara_configurada(client, admin_headers):
    # El doble de RTSP (conftest) lanza ConnectionError: llegar a 503 prueba que se usó la
    # URL del servidor y que pasó la allowlist.
    resp = client.post(f"{API}/pesajes/camara-rtsp", json=_ids(), headers=admin_headers)
    assert resp.status_code == 503, resp.text


def test_camara_rtsp_sin_url_configurada_es_503(client, admin_headers, dns_y_config):
    dns_y_config.setattr(settings, "DAHUA_RTSP_URL", "")
    resp = client.post(f"{API}/pesajes/camara-rtsp", json=_ids(), headers=admin_headers)
    assert resp.status_code == 503, resp.text


def test_rtsp_url_fuera_del_esquema_openapi():
    from main import app

    esquema = app.openapi()["components"]["schemas"]["PesajeCamaraRTSPRequest"]
    assert "rtsp_url" not in esquema["properties"]


@pytest.mark.parametrize("ip", ["db", "10.0.0.5", "127.0.0.1", "169.254.169.254"])
def test_stream_config_rechaza_host_no_registrado(client, admin_headers, dahua, ip):
    resp = client.post(f"{API}/pesajes/stream/config", json={"camera_ip": ip}, headers=admin_headers)
    assert resp.status_code == 422, resp.text
    assert not [c for c in dahua.llamadas_update_config if c.get("ip")]


def test_stream_config_acepta_camara_registrada(client, admin_headers):
    resp = client.post(f"{API}/pesajes/stream/config", json={"camera_ip": "192.168.1.108"}, headers=admin_headers)
    assert resp.status_code == 200, resp.text
