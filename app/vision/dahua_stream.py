import asyncio
import contextlib
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, Iterator, Optional, Tuple
from urllib.parse import quote

import cv2
import numpy as np

from app.core.config import settings
from app.vision.pipeline import (
    CONF_INFERENCIA,
    RechazoVision,
    analizar_fotograma,
    ejecutar_inferencia_morfometrica_sync,
)
from app.vision.rtsp_client import abrir_captura_rtsp, mask_rtsp_url

logger = logging.getLogger(__name__)

MAX_STREAM_CLIENTS = 10

# V10 / M-08: el canal 2 de la TPC-BF es térmico; su imagen no sirve para la morfometría.
CANAL_TERMICO = 2
MENSAJE_CANAL_TERMICO = (
    "El canal 2 (térmico) no permite estimar el peso: capture con el canal 1 (óptico)."
)


class DahuaStreamManager:
    """
    Gestor de transmisión en tiempo real de la cámara industrial Dahua TPC-BF.

    1. Lector desacoplado en segundo plano que drena el buffer RTSP continuamente (0 lag).
    2. Inferencia en vivo thread-safe con XGBoost/Huxley alineada con la captura final.
    3. HUD visual y caché compartida de codificación JPEG para múltiples clientes MJPEG.
    4. Parada limpia con Event + join y pausa real por inactividad sin reconexiones fantasma.
    """

    def __init__(self):
        # Sin credenciales por defecto (S8/M-12): vienen solo del .env del servidor.
        self.camera_ip: str = settings.DAHUA_CAMERA_IP
        self.camera_port: int = settings.DAHUA_CAMERA_PORT
        self.camera_user: str = settings.DAHUA_CAMERA_USER or ""
        self.camera_password: str = settings.DAHUA_CAMERA_PASSWORD or ""
        self.channel: int = 1
        self.subtype: int = 0
        # Override manual de escala fijado por un administrador en /stream/config. La
        # calibración ArUco guardada NO se copia aquí (V3): se resuelve por fotograma.
        self.pixels_per_cm: Optional[float] = None
        # Resolución (ancho, alto) del último fotograma leído; referencia de aspecto (V3).
        self.ultima_resolucion: Optional[Tuple[int, int]] = None

        # Estados de control y sincronización
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._running = False
        self._read_thread: Optional[threading.Thread] = None
        self._infer_thread: Optional[threading.Thread] = None
        self._active_clients: int = 0
        self._last_client_access: float = 0.0
        # Capturas/inferencias puntuales en curso: mientras > 0 el hilo en vivo no usa YOLO (S7)
        self._capturas_en_curso: int = 0

        # Almacenamiento de frames, caché JPEG y métricas
        self.raw_frame: Optional[np.ndarray] = None
        self.annotated_frame: Optional[np.ndarray] = None
        self._frame_seq: int = 0
        self._cached_jpeg_seq: int = -1
        self._cached_jpeg_bytes: Optional[bytes] = None
        self.connected: bool = False
        self.fps: float = 0.0
        self.last_frame_time: float = 0.0
        self.last_error: Optional[str] = None

        # Métricas de la inferencia en vivo
        self.latest_metrics: Dict[str, Any] = {
            "detectado": False,
            "peso_estimado_kg": None,
            "confianza": None,
            "area_cm2": None,
            "largo_cm": None,
            "ancho_cm": None,
            "total_detectados": 0,
            "mensaje": "Iniciando conexión con cámara Dahua...",
            "timestamp": None,
        }

        # Referencia al modelo YOLO y XGBoost (suministrada desde app.state)
        self.yolo_model: Any = None
        self.yolo_lock: Optional[asyncio.Lock] = None
        self.xgb_model: Any = None

    def set_model(
        self,
        model: Any,
        yolo_lock: Optional[asyncio.Lock] = None,
        xgb_model: Any = None,
    ):
        """Asigna la instancia en memoria de los modelos YOLO y XGBoost."""
        self.yolo_model = model
        self.yolo_lock = yolo_lock
        if xgb_model is not None:
            self.xgb_model = xgb_model

    @contextlib.contextmanager
    def pausa_inferencia_en_vivo(self) -> Iterator[None]:
        """Pausa la inferencia del MJPEG mientras se atiende una captura o foto (S7/A-09).

        El hilo en vivo comparte el lock de YOLO; sin la pausa, cada pesaje esperaría
        detrás de un fotograma del stream. Admite capturas anidadas o simultáneas.
        """
        with self._lock:
            self._capturas_en_curso += 1
        try:
            yield
        finally:
            with self._lock:
                self._capturas_en_curso = max(0, self._capturas_en_curso - 1)

    @property
    def inferencia_en_vivo_pausada(self) -> bool:
        with self._lock:
            return self._capturas_en_curso > 0

    def _override_escala(self) -> Optional[float]:
        """Override manual de /stream/config (admin); None = la escala la resuelve el pipeline."""
        with self._lock:
            ppc = self.pixels_per_cm
        return float(ppc) if ppc and ppc > 0 else None

    def limpiar_override_escala(self) -> None:
        """Tras una calibración ArUco nueva, la escala vuelve a salir del archivo (V3)."""
        with self._lock:
            self.pixels_per_cm = None

    def update_config(
        self,
        ip: Optional[str] = None,
        port: Optional[int] = None,
        user: Optional[str] = None,
        password: Optional[str] = None,
        channel: Optional[int] = None,
        subtype: Optional[int] = None,
        pixels_per_cm: Optional[float] = None,
    ):
        """Actualiza parámetros de red o canales y reinicia la conexión si hubo cambios de stream."""
        changed_stream = False
        with self._lock:
            if ip and ip != self.camera_ip:
                self.camera_ip = ip
                changed_stream = True
            if port and port != self.camera_port:
                self.camera_port = port
                changed_stream = True
            if user and user != self.camera_user:
                self.camera_user = user
                changed_stream = True
            if password is not None and password != "" and password != self.camera_password:
                self.camera_password = password
                changed_stream = True
            if channel is not None and channel != self.channel:
                self.channel = channel
                changed_stream = True
            if subtype is not None and subtype != self.subtype:
                self.subtype = subtype
                changed_stream = True
            if pixels_per_cm and pixels_per_cm > 0:
                self.pixels_per_cm = float(pixels_per_cm)

        if changed_stream and self._running:
            logger.info("Cambio de parámetros de streaming Dahua. Reiniciando hilo de captura...")
            self.restart()

    def build_rtsp_url(self, channel: Optional[int] = None, subtype: Optional[int] = None) -> str:
        """Construye la URL canónica RTSP oficial de Dahua."""
        with self._lock:
            ch = channel if channel is not None else self.channel
            sub = subtype if subtype is not None else self.subtype
            creds = ""
            if self.camera_user or self.camera_password:
                creds = f"{quote(self.camera_user, safe='')}:{quote(self.camera_password, safe='')}@"
            return f"rtsp://{creds}{self.camera_ip}:{self.camera_port}/cam/realmonitor?channel={ch}&subtype={sub}"

    def start(self):
        """Inicia los hilos de lectura RTSP e inferencia en vivo."""
        with self._lifecycle_lock:
            with self._lock:
                if self._running:
                    return
                self._stop_event.clear()
                self._running = True
                self._last_client_access = time.time()

                self._read_thread = threading.Thread(
                    target=self._read_loop,
                    name="DahuaRTSPReader",
                    daemon=True,
                )
                self._read_thread.start()

                self._infer_thread = threading.Thread(
                    target=self._inference_loop,
                    name="DahuaLiveInference",
                    daemon=True,
                )
                self._infer_thread.start()
            safe_url = mask_rtsp_url(self.build_rtsp_url(self.channel, self.subtype))
            logger.info("Hilos de transmisión Dahua iniciados -> %s", safe_url)

    def stop(self):
        """Detiene de forma limpia los hilos de captura esperando su finalización."""
        with self._lifecycle_lock:
            with self._lock:
                if not self._running and self._read_thread is None and self._infer_thread is None:
                    return
                self._running = False
                self._stop_event.set()
                self.connected = False
                read_t = self._read_thread
                infer_t = self._infer_thread
                self._read_thread = None
                self._infer_thread = None

            current = threading.current_thread()
            if read_t is not None and read_t is not current and read_t.is_alive():
                read_t.join(timeout=6.0)
            if infer_t is not None and infer_t is not current and infer_t.is_alive():
                infer_t.join(timeout=3.0)

            with self._lock:
                self.raw_frame = None
                self.annotated_frame = None
                self._cached_jpeg_bytes = None
                self._cached_jpeg_seq = -1

    def restart(self):
        """Reinicia limpiamente el ciclo de captura RTSP sin dejar hilos huérfanos."""
        self.stop()
        self.start()

    def _read_loop(self):
        """Hilo continuo: mantiene la conexión RTSP abierta y drena el buffer sin acumular retraso."""
        reconnect_delay = 2.0
        while self._running and not self._stop_event.is_set():
            url = self.build_rtsp_url()
            cap = abrir_captura_rtsp(url)
            idle_paused = False

            try:
                if not cap.isOpened():
                    with self._lock:
                        self.connected = False
                        self.last_error = f"No se pudo conectar a Dahua RTSP en {self.camera_ip}:{self.camera_port}."
                    logger.warning(
                        "Error abriendo stream Dahua: %s. Reintentando en %.1fs...",
                        self.last_error,
                        reconnect_delay,
                    )
                    self._stop_event.wait(timeout=reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 1.5, 30.0)
                    continue

                reconnect_delay = 2.0
                with self._lock:
                    self.connected = True
                    self.last_error = None
                logger.info("Conexión RTSP Dahua establecida exitosamente en %s (Canal %s).", self.camera_ip, self.channel)

                frame_count = 0
                start_time = time.monotonic()

                while self._running and not self._stop_event.is_set():
                    ret = cap.grab()
                    if not ret:
                        logger.warning("Fallo en cap.grab() de Dahua. Stream interrumpido.")
                        break

                    ret, frame = cap.retrieve()
                    if not ret or frame is None or frame.size == 0:
                        continue

                    now = time.monotonic()
                    frame_count += 1
                    elapsed = now - start_time
                    if elapsed >= 1.0:
                        self.fps = round(frame_count / elapsed, 1)
                        frame_count = 0
                        start_time = now

                    with self._lock:
                        self.raw_frame = frame
                        self.ultima_resolucion = (int(frame.shape[1]), int(frame.shape[0]))
                        self._frame_seq += 1
                        self.last_frame_time = time.time()
                        self.connected = True
                        should_pause = (
                            self._active_clients <= 0
                            and (time.time() - self._last_client_access) > 45.0
                        )

                    if should_pause:
                        logger.info("Sin clientes activos en stream Dahua. Deteniendo lectura para conservar recursos.")
                        idle_paused = True
                        with self._lock:
                            self._running = False
                            self._stop_event.set()
                            self.raw_frame = None
                            self.annotated_frame = None
                            self._cached_jpeg_bytes = None
                            self._cached_jpeg_seq = -1
                        break

                    time.sleep(0.01)

            except Exception as e:
                logger.exception("Excepción en bucle de lectura Dahua: %s", e)
            finally:
                cap.release()
                with self._lock:
                    self.connected = False

            if idle_paused:
                break

            if self._running and not self._stop_event.is_set():
                self._stop_event.wait(timeout=reconnect_delay)
                reconnect_delay = min(reconnect_delay * 1.5, 30.0)

    def _inference_loop(self):
        """Hilo de inferencia YOLO: calcula en tiempo real métricas morfométricas sobre el último frame."""
        while self._running and not self._stop_event.is_set():
            raw = None
            with self._lock:
                if self.raw_frame is not None and self.connected and self._capturas_en_curso == 0:
                    raw = self.raw_frame.copy()

            if raw is None or self.yolo_model is None:
                self._stop_event.wait(timeout=0.1)
                continue

            try:
                annotated, metrics = self._procesar_morfometria_en_vivo(raw)
                with self._lock:
                    self.annotated_frame = annotated
                    self.latest_metrics = metrics
                    self._frame_seq += 1
            except Exception as exc:
                logger.debug("Error procesando inferencia en vivo: %s", exc)

            self._stop_event.wait(timeout=0.18)

    def _procesar_morfometria_en_vivo(self, frame: np.ndarray) -> Tuple[np.ndarray, Dict[str, Any]]:
        """HUD en vivo (V5): la MISMA función de análisis que la captura (`analizar_fotograma`):
        ArUco, calibración de la cámara fija, vista cenital, reglas de escena de V8 y YOLO con
        `conf` 0,45 e `imgsz` 640. Si el fotograma se rechazaría al capturar, el HUD no muestra
        peso sino el motivo.
        """
        alto_orig, ancho_orig = frame.shape[:2]
        img_anotada = frame.copy()
        canal_nombre = "Canal 1 - Óptico RGB" if self.channel == 1 else "Canal 2 - Sensor Térmico"
        resolucion_str = f"{ancho_orig}x{alto_orig}"
        es_termico = self.channel == CANAL_TERMICO
        metricas: Dict[str, Any] = {
            "detectado": False,
            "peso_estimado_kg": None,
            "confianza": None,
            "area_cm2": None,
            "largo_cm": None,
            "ancho_cm": None,
            "total_detectados": 0,
            "metodo_calibracion": None,
            "motivo_rechazo": None,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if es_termico:
            # V10: sin inferencia sobre la imagen térmica (la captura la rechazaría igual).
            self._dibujar_hud_base(img_anotada, canal_nombre, resolucion_str, False)
            return img_anotada, {**metricas, "mensaje": MENSAJE_CANAL_TERMICO, "motivo_rechazo": "canal_termico"}

        try:
            analisis = analizar_fotograma(
                self.yolo_model,
                frame,
                pixels_per_cm_override=self._override_escala(),
                conf_threshold=CONF_INFERENCIA,
                xgb_model=self.xgb_model,
                angulo_vista="cenital",
                modo_movil=False,
                camara_id=settings.CAMARA_FIJA_ID,
                img_anotada=img_anotada,
            )
        except RechazoVision as exc:
            self._dibujar_hud_base(img_anotada, canal_nombre, resolucion_str, False)
            mensaje = "Buscando silueta dorsal de porcino..." if exc.codigo == "sin_deteccion" else str(exc)
            return img_anotada, {**metricas, "mensaje": mensaje, "motivo_rechazo": exc.codigo}

        resultado = analisis["resultado"]
        principal = analisis["principal"]
        color_bgr = (16, 185, 129)
        for otra in analisis["otras"]:
            x1, y1, x2, y2 = (int(otra[k]) for k in ("x1", "y1", "x2", "y2"))
            cv2.rectangle(img_anotada, (x1, y1), (x2, y2), (148, 163, 184), 2)

        x1, y1, x2, y2 = (int(principal[k]) for k in ("x1", "y1", "x2", "y2"))
        if principal["contorno_pts"] is not None:
            cv2.polylines(img_anotada, [principal["contorno_pts"]], isClosed=True, color=color_bgr, thickness=3)
        cv2.rectangle(img_anotada, (x1, y1), (x2, y2), color_bgr, 3)
        etiqueta = f"Porcino {principal['confianza']*100:.1f}% | {resultado['peso_estimado_kg']} kg"
        etiqueta_sub = (
            f"Area: {resultado['area_cm2']} cm2 | L:{resultado['largo_cm']}cm A:{resultado['ancho_cm']}cm"
        )
        y_base = max(y1 - 12, 45)
        cv2.rectangle(img_anotada, (x1, y_base - 38), (x1 + 340, y_base + 6), (15, 23, 42), -1)
        cv2.rectangle(img_anotada, (x1, y_base - 38), (x1 + 340, y_base + 6), color_bgr, 2)
        cv2.putText(img_anotada, etiqueta, (x1 + 8, y_base - 18), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)
        cv2.putText(img_anotada, etiqueta_sub, (x1 + 8, y_base - 2), cv2.FONT_HERSHEY_SIMPLEX, 0.42, color_bgr, 1)
        self._dibujar_hud_base(img_anotada, canal_nombre, resolucion_str, True, resultado["peso_estimado_kg"])

        return img_anotada, {
            **metricas,
            "detectado": True,
            "peso_estimado_kg": resultado["peso_estimado_kg"],
            "confianza": round(resultado["confianza"], 4),
            "area_cm2": resultado["area_cm2"],
            "largo_cm": resultado["largo_cm"],
            "ancho_cm": resultado["ancho_cm"],
            "bbox": resultado["bbox"],
            "total_detectados": 1 + len(analisis["otras"]),
            "metodo_calibracion": resultado["metodo_calibracion"],
            "mensaje": (
                f"Ejemplar detectado: {resultado['peso_estimado_kg']} kg ({resultado['confianza']*100:.1f}%)"
            ),
        }

    def _dibujar_hud_base(
        self,
        img: np.ndarray,
        canal_nombre: str,
        resolucion: str,
        detectado: bool,
        peso_kg: Optional[float] = None,
    ):
        """Dibuja encabezado de estado tipo CCTV profesional."""
        cv2.rectangle(img, (0, 0), (img.shape[1], 44), (10, 15, 29), -1)
        cv2.line(img, (0, 44), (img.shape[1], 44), (51, 65, 85), 1)

        cv2.circle(img, (22, 22), 7, (0, 0, 230), -1)
        cv2.putText(img, "REC", (35, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2)

        info_cctv = f"DAHUA TPC-BF | {canal_nombre} | {resolucion} | {self.fps} FPS"
        cv2.putText(img, info_cctv, (90, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (203, 213, 225), 1)

        if detectado and peso_kg is not None:
            texto_estado = f"EJEMPLAR DETECTADO: {peso_kg:.2f} KG [LISTO PARA CAPTURA]"
            cv2.putText(
                img,
                texto_estado,
                (max(img.shape[1] - 520, 10), 27),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (16, 185, 129),
                2,
            )
        else:
            texto_estado = "BUSCANDO ENCUADRE CENITAL..."
            cv2.putText(
                img,
                texto_estado,
                (max(img.shape[1] - 380, 10), 27),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                (245, 158, 11),
                1,
            )

    def get_latest_jpeg(self) -> Optional[bytes]:
        """Obtiene el último fotograma codificado en JPEG reutilizando caché por secuencia."""
        with self._lock:
            self._last_client_access = time.time()
            if (
                self._cached_jpeg_bytes is not None
                and self._cached_jpeg_seq == self._frame_seq
            ):
                return self._cached_jpeg_bytes
            frame = self.annotated_frame if self.annotated_frame is not None else self.raw_frame
            seq = self._frame_seq

        if frame is None:
            return None

        exito, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if not exito:
            return None
        jpg_bytes = buffer.tobytes()

        with self._lock:
            if seq >= self._cached_jpeg_seq:
                self._cached_jpeg_bytes = jpg_bytes
                self._cached_jpeg_seq = seq
        return jpg_bytes

    async def generate_mjpeg_stream(self) -> AsyncGenerator[bytes, None]:
        """
        Generador asíncrono MJPEG compatible con FastAPI StreamingResponse
        sin bloquear hilos del threadpool por cada cliente.
        """
        with self._lock:
            if self._active_clients >= MAX_STREAM_CLIENTS:
                raise RuntimeError("Se alcanzó el límite máximo de clientes simultáneos de video en vivo.")
            self._active_clients += 1
            self._last_client_access = time.time()

        await asyncio.to_thread(self.start)

        try:
            for _ in range(50):
                with self._lock:
                    has_frame = self.raw_frame is not None
                if has_frame:
                    break
                await asyncio.sleep(0.05)

            blank_frame = None

            while True:
                jpeg_bytes = await asyncio.to_thread(self.get_latest_jpeg)
                if jpeg_bytes is None:
                    if blank_frame is None:
                        canvas = np.zeros((480, 854, 3), dtype=np.uint8)
                        cv2.putText(
                            canvas,
                            "Conectando con Dahua TPC-BF...",
                            (180, 240),
                            cv2.FONT_HERSHEY_SIMPLEX,
                            0.75,
                            (16, 185, 129),
                            2,
                        )
                        _, buf = cv2.imencode(".jpg", canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
                        blank_frame = buf.tobytes()
                    jpeg_bytes = blank_frame

                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + jpeg_bytes + b"\r\n"
                )
                await asyncio.sleep(0.05)
        finally:
            with self._lock:
                self._active_clients = max(0, self._active_clients - 1)
                self._last_client_access = time.time()
            logger.info("Cliente desconectado de streaming Dahua. Clientes activos: %s", self._active_clients)

    def capture_snapshot(
        self,
        model: Any,
        pixels_per_cm_override: Optional[float] = None,
        validar_bordes: bool = False,
        channel: Optional[int] = None,
        subtype: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Captura un fotograma fresco (o conexión directa RTSP si el stream no está activo/fresco)
        y ejecuta inferencia morfométrica estricta, con la inferencia en vivo en pausa.

        V10: `channel`/`subtype` piden un stream concreto sin cambiar la configuración del
        stream en vivo; el canal térmico se rechaza (RechazoVision `canal_termico`).
        """
        with self.pausa_inferencia_en_vivo():
            return self._capture_snapshot(model, pixels_per_cm_override, validar_bordes, channel, subtype)

    def obtener_fotograma(self, channel: Optional[int] = None, subtype: Optional[int] = None) -> np.ndarray:
        """Fotograma fresco de la cámara fija sin tocar la configuración del stream en vivo (V10).

        Si el canal/subtipo pedido (por omisión, el del stream) es el del stream activo y su
        último fotograma tiene ≤2 s, se usa ese; si no, se abre una conexión RTSP puntual a
        ese canal/subtipo. El canal 2 (térmico) se rechaza con `canal_termico`.
        """
        frame_to_process = None
        with self._lock:
            canal = self.channel if channel is None else int(channel)
            subtipo = self.subtype if subtype is None else int(subtype)
            mismo_stream = (canal, subtipo) == (self.channel, self.subtype)
            is_fresh = (
                mismo_stream
                and self.connected
                and self.raw_frame is not None
                and (time.time() - self.last_frame_time) <= 2.0
            )
            if is_fresh:
                frame_to_process = self.raw_frame.copy()
        if canal == CANAL_TERMICO:
            raise RechazoVision("canal_termico", MENSAJE_CANAL_TERMICO)

        if frame_to_process is None:
            url = self.build_rtsp_url(canal, subtipo)
            safe_url = mask_rtsp_url(url)
            inicio = time.monotonic()
            cap = abrir_captura_rtsp(url)
            try:
                if not cap.isOpened():
                    raise ConnectionError(f"No se pudo conectar a la cámara Dahua ({safe_url}).")
                for _ in range(8):
                    if (time.monotonic() - inicio) > 6.0:
                        break
                    cap.grab()
                ret, frame = cap.retrieve()
                if not ret or frame is None:
                    ret, frame = cap.read()
                if not ret or frame is None or frame.size == 0:
                    raise ValueError("Fotograma Dahua vacío o corrupto.")
                frame_to_process = frame
            finally:
                cap.release()
            if mismo_stream:
                with self._lock:
                    self.ultima_resolucion = (int(frame_to_process.shape[1]), int(frame_to_process.shape[0]))
        return frame_to_process

    def _capture_snapshot(
        self,
        model: Any,
        pixels_per_cm_override: Optional[float],
        validar_bordes: bool,
        channel: Optional[int] = None,
        subtype: Optional[int] = None,
    ) -> Dict[str, Any]:
        frame_to_process = self.obtener_fotograma(channel, subtype)

        # V5: mismos parámetros que el HUD. El override de la petición manda; si no viene, el
        # de /stream/config (el mismo que usa el HUD); si tampoco, ArUco/calibración del pipeline.
        override = pixels_per_cm_override if pixels_per_cm_override and pixels_per_cm_override > 0 else None
        return ejecutar_inferencia_morfometrica_sync(
            model=model,
            img_bgr=frame_to_process,
            pixels_per_cm_override=override if override is not None else self._override_escala(),
            conf_threshold=CONF_INFERENCIA,
            validar_bordes=validar_bordes,
            xgb_model=self.xgb_model,
            angulo_vista="cenital",
            modo_movil=False,
            camara_id=settings.CAMARA_FIJA_ID,
        )

    def get_status(self) -> Dict[str, Any]:
        """Retorna el estado de conexión y métricas en vivo en formato JSON."""
        with self._lock:
            return {
                "connected": self.connected,
                "camera_ip": self.camera_ip,
                "camera_port": self.camera_port,
                "channel": self.channel,
                "subtype": self.subtype,
                "channel_name": (
                    "Canal 1 - Óptico RGB (1080P)"
                    if (self.channel == 1 and self.subtype == 0)
                    else "Canal 1 - Óptico Substream"
                    if (self.channel == 1 and self.subtype == 1)
                    else "Canal 2 - Sensor Térmico"
                ),
                "fps": self.fps,
                "active_clients": self._active_clients,
                "last_error": self.last_error,
                "metrics": self.latest_metrics,
            }


# Instancia Singleton global para compartir entre routers y lifespan
dahua_stream_manager = DahuaStreamManager()
