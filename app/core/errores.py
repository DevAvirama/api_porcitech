"""Errores HTTP con código estable para los clientes (Ola 2 · 2.3).

Formato del cuerpo: `{"detail": "<texto legible>", "codigo": "<identificador>"}`.
Los rechazos del pipeline de visión (Ola 3) añaden `"motivo_rechazo"` con el mismo
identificador: `{"detail", "codigo", "motivo_rechazo"}`.
`detail` sigue siendo texto para no romper a los clientes que ya lo muestran tal cual;
`codigo` permite a web y móvil reaccionar sin analizar el mensaje (p. ej.
`escala_no_determinable` en V2, `pesaje_anulado` en la cola offline).
"""
from typing import Dict, Optional

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


class ErrorConCodigo(HTTPException):
    def __init__(
        self,
        status_code: int,
        codigo: str,
        detail: str,
        headers: Optional[Dict[str, str]] = None,
        motivo_rechazo: Optional[str] = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.codigo = codigo
        self.motivo_rechazo = motivo_rechazo


async def manejar_error_con_codigo(request: Request, exc: ErrorConCodigo) -> JSONResponse:
    contenido = {"detail": exc.detail, "codigo": exc.codigo}
    if getattr(exc, "motivo_rechazo", None):
        contenido["motivo_rechazo"] = exc.motivo_rechazo
    return JSONResponse(
        status_code=exc.status_code,
        content=contenido,
        headers=exc.headers,
    )
