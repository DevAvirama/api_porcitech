"""
Executor dedicado y acotado para la inferencia de IA (S7/A-09).

- Un `ThreadPoolExecutor` propio de tamaño fijo: la IA no compite con el pool por
  defecto de `asyncio.to_thread` (BD, archivos, DNS) ni lo agota.
- Cola acotada: como máximo `IA_MAX_WORKERS + IA_MAX_COLA` trabajos ocupan el
  executor; el siguiente se rechaza al instante (`IAOcupada`). Un trabajo libera su
  plaza cuando su hilo termina de verdad, no cuando el cliente deja de esperar, así
  que un timeout no permite acumular hilos en segundo plano.
- `asyncio.wait_for` con `IA_TIMEOUT_SECONDS` (o el tope que se pase): la petición recibe `IATiempoAgotado`
  y la API responde 503 + `Retry-After` en lugar de colgarse.
"""
import asyncio
import functools
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional, TypeVar

from app.core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

PREFIJO_HILOS_IA = "porcitech-ia"


class IANoDisponible(Exception):
    """Base: la IA no puede atender ahora (la API responde 503 + Retry-After)."""

    def __init__(self, mensaje: str, retry_after: int):
        super().__init__(mensaje)
        self.retry_after = retry_after


class IAOcupada(IANoDisponible):
    """La cola de inferencia está llena."""


class IATiempoAgotado(IANoDisponible):
    """La inferencia no terminó dentro de `IA_TIMEOUT_SECONDS`."""


class EjecutorIA:
    def __init__(
        self,
        max_workers: int,
        max_cola: int,
        prefijo_hilos: str = PREFIJO_HILOS_IA,
        mensaje_ocupado: str = "El servicio de estimación visual está ocupado. Intente de nuevo en unos segundos.",
        mensaje_timeout: str = "La estimación visual superó el tiempo máximo de {timeout:.0f} s. Intente de nuevo.",
    ):
        self.prefijo_hilos = prefijo_hilos
        self.mensaje_ocupado = mensaje_ocupado
        self.mensaje_timeout = mensaje_timeout
        self.max_workers = max(1, int(max_workers))
        self.capacidad = self.max_workers + max(0, int(max_cola))
        self._executor: Optional[ThreadPoolExecutor] = None
        self._lock = threading.Lock()
        self._en_curso = 0

    @property
    def en_curso(self) -> int:
        with self._lock:
            return self._en_curso

    def _obtener_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self.max_workers, thread_name_prefix=self.prefijo_hilos
                )
            return self._executor

    def _reservar(self) -> bool:
        with self._lock:
            if self._en_curso >= self.capacidad:
                return False
            self._en_curso += 1
            return True

    def _liberar(self, _futuro: Any = None) -> None:
        with self._lock:
            self._en_curso = max(0, self._en_curso - 1)

    async def ejecutar(
        self,
        func: Callable[..., T],
        *args: Any,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> T:
        timeout = float(settings.IA_TIMEOUT_SECONDS if timeout is None else timeout)
        retry_after = max(1, int(round(timeout)))
        if not self._reservar():
            raise IAOcupada(self.mensaje_ocupado, retry_after)
        try:
            futuro = self._obtener_executor().submit(functools.partial(func, *args, **kwargs))
        except BaseException:
            self._liberar()
            raise
        futuro.add_done_callback(self._liberar)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(futuro), timeout=timeout)
        except asyncio.TimeoutError:
            # El hilo sigue hasta terminar (no se puede interrumpir); su plaza se libera entonces.
            logger.warning("Trabajo en %s superó %.1f s; se responde 503 al cliente.", self.prefijo_hilos, timeout)
            raise IATiempoAgotado(self.mensaje_timeout.format(timeout=timeout), retry_after) from None

    def cerrar(self) -> None:
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


ejecutor_ia = EjecutorIA(settings.IA_MAX_WORKERS, settings.IA_MAX_COLA)

# Capturas RTSP puntuales (/camara-rtsp): E/S bloqueante de FFmpeg en hilos propios, para
# que una cámara que no responde no agote el pool por defecto de asyncio.to_thread.
ejecutor_captura = EjecutorIA(
    max_workers=2,
    max_cola=2,
    prefijo_hilos="porcitech-rtsp",
    mensaje_ocupado="Hay demasiadas capturas de cámara en curso. Intente de nuevo en unos segundos.",
    mensaje_timeout="La cámara RTSP no respondió en {timeout:.0f} s. Intente de nuevo.",
)
