"""
Allowlist de cámaras (S4/A-03): el backend solo se conecta a cámaras registradas en
configuración, nunca a una URL o host arbitrario enviado por el cliente (SSRF).

Permitidas = `CAMARAS_PERMITIDAS` (IPs, CIDR o nombres, separados por comas) + el host
de `DAHUA_CAMERA_IP` y de las URL `DAHUA_*_RTSP_URL`. Los nombres se resuelven por DNS y
se valida cada IP resultante; loopback, enlace local (metadatos cloud), no especificada
y multicast se rechazan siempre, aunque estén listadas.
"""
import ipaddress
import socket
from typing import Iterable, List, Set, Union
from urllib.parse import urlparse

from app.core.config import settings

Red = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
IP = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


class CamaraNoPermitida(ValueError):
    """El host o la URL de cámara no está en la allowlist o apunta a un rango prohibido."""


def _resolver(host: str) -> Set[IP]:
    """IPs de un host (literal o nombre DNS). Lanza CamaraNoPermitida si no resuelve."""
    limpio = (host or "").strip().strip("[]")
    if not limpio or any(c.isspace() or c in "@/?#" for c in limpio):
        raise CamaraNoPermitida("Dirección de cámara inválida.")
    try:
        return {ipaddress.ip_address(limpio)}
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(limpio, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        raise CamaraNoPermitida(f"El host de cámara '{limpio}' no se puede resolver.")
    return {ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos}


def _host_de_url(url: str) -> str:
    return urlparse((url or "").strip()).hostname or ""


def _entradas_configuradas() -> List[str]:
    entradas = [e.strip() for e in (settings.CAMARAS_PERMITIDAS or "").split(",") if e.strip()]
    entradas.append(settings.DAHUA_CAMERA_IP)
    for url in (settings.DAHUA_RTSP_URL, settings.DAHUA_SUBSTREAM_RTSP_URL, settings.DAHUA_THERMAL_RTSP_URL):
        entradas.append(_host_de_url(url))
    return [e for e in entradas if e]


def redes_permitidas(entradas: Iterable[str] = None) -> List[Red]:
    """Convierte la allowlist en redes; un nombre que no resuelve simplemente no aporta redes."""
    redes: List[Red] = []
    for entrada in (_entradas_configuradas() if entradas is None else entradas):
        try:
            redes.append(ipaddress.ip_network(entrada, strict=False))
            continue
        except ValueError:
            pass
        try:
            redes.extend(ipaddress.ip_network(ip) for ip in _resolver(entrada))
        except CamaraNoPermitida:
            continue
    return redes


def _prohibida(ip: IP) -> bool:
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast


def validar_host_camara(host: str) -> str:
    """Devuelve el host limpio si TODAS sus IPs están permitidas; si no, CamaraNoPermitida."""
    limpio = (host or "").strip()
    ips = _resolver(limpio)
    if any(_prohibida(ip) for ip in ips):
        raise CamaraNoPermitida("La cámara apunta a un rango loopback, de enlace local o reservado.")
    redes = redes_permitidas()
    no_listadas = [str(ip) for ip in ips if not any(ip in red for red in redes)]
    if no_listadas:
        raise CamaraNoPermitida(
            f"La cámara '{limpio}' no está registrada (CAMARAS_PERMITIDAS / DAHUA_CAMERA_IP)."
        )
    return limpio


def validar_url_rtsp(url: str) -> str:
    """Valida esquema rtsp/rtsps y que el host esté en la allowlist."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() not in ("rtsp", "rtsps") or not parsed.hostname:
        raise CamaraNoPermitida("La URL de la cámara debe usar rtsp:// o rtsps:// con host válido.")
    validar_host_camara(parsed.hostname)
    return url
