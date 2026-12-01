"""Validación de fechas de pesaje enviadas por los clientes (D5)."""

from datetime import datetime, timedelta, timezone
from typing import Optional

from pydantic_core import PydanticCustomError

from app.core.errores import ErrorConCodigo

MARGEN_FUTURO_CAPTURA = timedelta(minutes=10)


def exigir_zona_horaria(valor: datetime, campo: str) -> None:
    if valor.utcoffset() is None:
        raise ErrorConCodigo(
            422,
            "fecha_sin_zona_horaria",
            f"{campo} debe incluir zona horaria en formato ISO 8601, por ejemplo Z o -05:00.",
        )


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
