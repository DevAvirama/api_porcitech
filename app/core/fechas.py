"""Fechas de los pesajes (Ola 2 · 2.5 — D5-BE/M-05, decisión E).

Los clientes deben enviar ISO 8601 con zona (`...Z` o `-05:00`). Una fecha **sin
zona** no se rechaza: se interpreta como hora local de la granja
(`ZONA_HORARIA_GRANJA`, `America/Bogota` por defecto) y se registra un aviso por
cada normalización, para detectar qué cliente sigue enviándolas así. Antes se
guardaba como UTC y un pesaje de las 20:00 de Bogotá caía en el día siguiente.

`tiempo_captura` (hora de la foto en el dispositivo) además no puede estar más de
`MARGEN_FUTURO_CAPTURA` en el futuro: un reloj desajustado movería el pesaje a un
día que todavía no ha ocurrido. El error 422 lleva `type: "tiempo_captura_futuro"`.
"""
import logging
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Annotated, Optional
from zoneinfo import ZoneInfo

from pydantic import AfterValidator
from pydantic_core import PydanticCustomError

from app.core.config import settings

logger = logging.getLogger(__name__)

MARGEN_FUTURO_CAPTURA = timedelta(minutes=10)


@lru_cache(maxsize=8)
def _zona(nombre: str) -> ZoneInfo:
    return ZoneInfo(nombre)


def zona_granja() -> ZoneInfo:
    return _zona(settings.ZONA_HORARIA_GRANJA)


def normalizar_fecha(valor: datetime, campo: str = "fecha") -> datetime:
    """Devuelve `valor` con zona; si viene sin zona la asume hora local de la granja."""
    if valor.tzinfo is not None and valor.tzinfo.utcoffset(valor) is not None:
        return valor
    zona = zona_granja()
    normalizada = valor.replace(tzinfo=zona)
    logger.warning(
        "Fecha sin zona horaria en '%s' (%s): se interpreta como %s → %s",
        campo,
        valor.isoformat(),
        zona.key,
        normalizada.isoformat(),
    )
    return normalizada


def validar_no_futura(valor: datetime, campo: str, ahora: Optional[datetime] = None) -> datetime:
    """Rechaza fechas más de `MARGEN_FUTURO_CAPTURA` por delante del reloj del servidor."""
    ahora = ahora or datetime.now(timezone.utc)
    if valor - ahora > MARGEN_FUTURO_CAPTURA:
        minutos = int(MARGEN_FUTURO_CAPTURA.total_seconds() // 60)
        raise PydanticCustomError(
            "tiempo_captura_futuro",
            "{campo} está más de {minutos} min en el futuro ({valor}); revise la hora del dispositivo.",
            {"campo": campo, "minutos": minutos, "valor": valor.isoformat()},
        )
    return valor


def _tiempo_pesaje(valor: datetime) -> datetime:
    return normalizar_fecha(valor, "tiempo")


def _tiempo_captura(valor: datetime) -> datetime:
    return validar_no_futura(normalizar_fecha(valor, "tiempo_captura"), "tiempo_captura")


# Tipos comunes para los esquemas y los parámetros Form de los pesajes.
FechaPesaje = Annotated[datetime, AfterValidator(_tiempo_pesaje)]
FechaCaptura = Annotated[datetime, AfterValidator(_tiempo_captura)]
