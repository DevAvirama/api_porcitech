"""
Límite de intentos con slowapi (S8/M-13) para login y recuperación de contraseña.

Clave por IP de cliente. En producción la API solo es accesible a través de Caddy
(`expose`, sin puerto publicado), así que el par TCP es la IP del proxy: cuando el
par es una dirección privada o de loopback se usa la última entrada de
`X-Forwarded-For` (la que añade el proxy). Si el par es público (API expuesta sin
proxy), la cabecera se ignora para que no se pueda falsear.

Almacenamiento en memoria: vale para un único proceso de uvicorn (el despliegue
actual). Con varios workers o réplicas habría que usar Redis (`RATE_LIMIT_STORAGE_URI`).
"""
import ipaddress
import math
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from app.core.config import settings


def _es_red_interna(ip: str) -> bool:
    try:
        direccion = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return direccion.is_private or direccion.is_loopback


def ip_cliente(request: Request) -> str:
    par = request.client.host if request.client else ""
    if _es_red_interna(par):
        reenviada = request.headers.get("x-forwarded-for", "")
        candidatas = [ip.strip() for ip in reenviada.split(",") if ip.strip()]
        if candidatas:
            return candidatas[-1]
    return par or "desconocido"


limiter = Limiter(
    key_func=ip_cliente,
    storage_uri=settings.RATE_LIMIT_STORAGE_URI,
    enabled=settings.RATE_LIMIT_ENABLED,
    headers_enabled=False,
)


async def manejar_limite_excedido(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """429 con `Retry-After` (segundos hasta que se renueva la ventana)."""
    retry_after = 60
    limite = getattr(exc, "limit", None)
    estado = getattr(request.state, "view_rate_limit", None)
    if limite is not None and estado is not None:
        try:
            reinicio, _restantes = limiter.limiter.get_window_stats(estado[0], *estado[1])
            retry_after = max(1, math.ceil(reinicio - time.time()))
        except Exception:
            pass
    return JSONResponse(
        status_code=429,
        content={"detail": "Demasiados intentos. Espere un momento antes de volver a intentarlo."},
        headers={"Retry-After": str(retry_after)},
    )
