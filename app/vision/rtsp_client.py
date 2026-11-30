import logging
import os
import time
from urllib.parse import urlparse, urlunparse

import cv2
import numpy as np

from app.core.config import settings

logger = logging.getLogger(__name__)

# RTSP de Dahua sobre TCP con timeout de socket (S7/A-09). FFmpeg >= 5 eliminó
# `stimeout`: la opción vigente del demuxer RTSP es `timeout` (microsegundos).
OPCIONES_FFMPEG_RTSP = f"rtsp_transport;tcp|timeout;{int(settings.RTSP_OPEN_TIMEOUT_MS) * 1000}"
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = OPCIONES_FFMPEG_RTSP


def abrir_captura_rtsp(rtsp_url: str) -> cv2.VideoCapture:
    """Abre la captura FFmpeg con timeouts de apertura y lectura (no se cuelga si la cámara calla)."""
    parametros = [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(settings.RTSP_OPEN_TIMEOUT_MS),
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(settings.RTSP_READ_TIMEOUT_MS),
    ]
    cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG, parametros)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


def mask_rtsp_url(rtsp_url: str) -> str:
    """Enmascara credenciales embebidas en una URL RTSP antes de loguear o responder."""
    try:
        parsed = urlparse(rtsp_url)
        if parsed.username or parsed.password:
            host = parsed.hostname or ""
            port = f":{parsed.port}" if parsed.port else ""
            netloc = f"***:***@{host}{port}"
            return urlunparse(parsed._replace(netloc=netloc))
        return rtsp_url
    except Exception:
        return "rtsp://***"


def capturar_fotograma_dahua_sync(
    rtsp_url: str,
    warmup_grabs: int = 10,
    timeout_sec: float = 6.0,
) -> np.ndarray:
    """
    Se conecta al flujo RTSP de la cámara industrial Dahua TPC-BF,
    drena los paquetes acumulados para obtener el frame más reciente y lo retorna.
    """
    inicio = time.monotonic()
    safe_url = mask_rtsp_url(rtsp_url)
    cap = abrir_captura_rtsp(rtsp_url)
    try:
        if not cap.isOpened():
            raise ConnectionError(
                f"No se pudo conectar a la cámara RTSP ({safe_url}). "
                "Verifique alimentación eléctrica, conectividad de red y credenciales."
            )

        for _ in range(warmup_grabs):
            if (time.monotonic() - inicio) > timeout_sec:
                break
            cap.grab()

        exito, frame = cap.retrieve()
        if not exito or frame is None or frame.size == 0:
            exito, frame = cap.read()
            if not exito or frame is None or frame.size == 0:
                raise ValueError("Fotograma RTSP vacío o corrupto.")
        return frame
    finally:
        cap.release()


# Alias retrocompatible
capturar_fotograma_v380_sync = capturar_fotograma_dahua_sync
