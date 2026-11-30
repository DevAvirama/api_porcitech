import json
import logging
from typing import List, Union
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_SECRET_KEY = "clave_secreta_jwt_porcitech_desarrollo_sena_2026"


class Settings(BaseSettings):
    PROJECT_NAME: str = "PorciTech API"
    VERSION: str = "1.0.0"
    # Seguro por defecto: en "production" no hay fallback anónimo en mutaciones.
    # Para desarrollo local defina ENVIRONMENT=development en .env.
    ENVIRONMENT: str = "production"
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str = _DEV_SECRET_KEY
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/porcitech_db"
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT: float = 30.0
    DB_POOL_RECYCLE: int = 1800
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://192.168.32.134:3000",
    ]
    # S8/M-14: sin regex por defecto (la anterior aceptaba cualquier nombre de una etiqueta,
    # p. ej. http://atacante). Producción la fija a sus subdominios en docker-compose.
    CORS_ORIGIN_REGEX: str = ""
    YOLO_WEIGHTS_PATH: str = "weights/best.pt"
    XGBOOST_WEIGHTS_PATH: str = "weights/modelo_peso_xgboost.json"
    # O2: en Docker apunta al volumen `porcitech_calibracion` (/app/calibracion/...); si ese
    # archivo aún no existe se lee weights/calibracion_camara.json de la imagen.
    CAMERA_CALIBRATION_PATH: str = "weights/calibracion_camara.json"
    ARUCO_MARKER_SIZE_CM: float = 10.0
    # V3: identificador de la cámara fija (Dahua) dueña de la calibración guardada. La
    # calibración solo se aplica a fotogramas de esa cámara; un JSON heredado sin
    # `camara_id` se asigna a ella.
    CAMARA_FIJA_ID: str = "dahua_principal"

    # =========================================================================
    # Configuración de Cámara Dahua TPC-BF (Bi-spectrum Térmica y Óptica)
    # =========================================================================
    DAHUA_CAMERA_IP: str = "192.168.1.108"
    DAHUA_CAMERA_PORT: int = 554
    # S8/M-12: sin credenciales por defecto; se definen en el .env del servidor.
    DAHUA_CAMERA_USER: str = ""
    DAHUA_CAMERA_PASSWORD: str = ""
    DAHUA_RTSP_URL: str = ""
    DAHUA_SUBSTREAM_RTSP_URL: str = ""
    DAHUA_THERMAL_RTSP_URL: str = ""
    # S4/A-03: cámaras adicionales permitidas (IPs, CIDR o nombres, separados por comas).
    # DAHUA_CAMERA_IP y los hosts de DAHUA_*_RTSP_URL siempre están permitidos.
    CAMARAS_PERMITIDAS: str = ""

    # =========================================================================
    # Límites de la inferencia de IA y de la captura RTSP (S7/A-09)
    # =========================================================================
    IA_TIMEOUT_SECONDS: float = 30.0  # tope por petición → 503 + Retry-After
    IA_MAX_WORKERS: int = 1  # hilos del executor dedicado (YOLO se serializa igualmente)
    IA_MAX_COLA: int = 4  # trabajos en espera; el siguiente recibe 503 al instante
    RTSP_OPEN_TIMEOUT_MS: int = 5000  # CAP_PROP_OPEN_TIMEOUT_MSEC y `timeout` de FFmpeg
    RTSP_READ_TIMEOUT_MS: int = 5000  # CAP_PROP_READ_TIMEOUT_MSEC
    RTSP_CAPTURA_TIMEOUT_SECONDS: float = 15.0  # tope total de una captura RTSP puntual

    # Parámetros de Calibración Geométrica y Alométrica
    DEFAULT_REF_WIDTH: int = 1280
    DEFAULT_PIXELS_PER_CM_AT_1280: float = 15.2
    COEF_ALOMETRICO_A: float = 0.0245
    EXPONENTE_ALOMETRICO_B: float = 1.052
    FACTOR_OCUPACION_DORSAL: float = 0.76

    # =========================================================================
    # Feature flags de visión (PLAN_MEJORAS §3). Los valores por defecto
    # preservan la conducta actual.
    # =========================================================================
    # V2 / Ola 5: sin referencia medida (ArUco/tablero en la imagen, o calibración de la
    # cámara fija) responder 422 `escala_no_determinable` en lugar de usar escala
    # adaptativa, de fábrica o un pixels_per_cm manual. Se consulta en cada inferencia
    # (pipeline.ejecutar_inferencia_morfometrica_sync). Encender solo en la Ola 5, cuando
    # la web ya no envíe pixels_per_cm (V4) y el móvil maneje el 422 (V9-MOV).
    VISION_REQUIERE_ESCALA_MEDIDA: bool = False
    # V7 / V-04, C-03: el XGBoost de weights/ se entrenó con datos sintéticos generados por
    # la propia fórmula de Huxley (≈61 kg constantes por debajo de ~59 kg, satura en
    # ≈183 kg). Apagado en todos los entornos: el peso sale de Huxley con la advertencia
    # "no calibrado contra báscula". La función del pipeline sigue aceptando `xgb_model`
    # para laboratorio y modo sombra. Volver a encender solo con un modelo validado (E4).
    VISION_XGBOOST_HABILITADO: bool = False
    # V11: pestaña de pesaje por foto subida en la web. Pasa a false en V11 y
    # solo vuelve a true tras superar la puerta T2.
    WEB_PESAJE_FOTO_HABILITADO: bool = True
    # V11 / D3: el móvil guarda el peso estimado por IA como registro `vision_ai`.
    # En false el móvil pasa a modo recolección (foto + peso de báscula).
    MOVIL_PESAJE_IA_PERSISTIR: bool = True

    # =========================================================================
    # Zona horaria de la granja (Ola 2 · D5, decisión E): las fechas de pesaje sin
    # zona se interpretan en esta zona (nombre IANA) en lugar de UTC.
    # =========================================================================
    ZONA_HORARIA_GRANJA: str = "America/Bogota"

    # =========================================================================
    # Configuración SMTP Transaccional y Recuperación de Contraseña (HU02)
    # =========================================================================
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = "no-reply@porcitech.local"
    SMTP_USE_TLS: bool = True
    FRONTEND_BASE_URL: str = "http://localhost:3000"
    PASSWORD_RESET_EXPIRE_MINUTES: int = 30

    # =========================================================================
    # Límite de intentos (S8/M-13, slowapi). Formato de `limits`: "10/minute;50/hour".
    # =========================================================================
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_STORAGE_URI: str = "memory://"
    RATE_LIMIT_LOGIN: str = "10/minute;50/hour"
    RATE_LIMIT_RECUPERACION: str = "5/minute;20/hour"

    @field_validator("ZONA_HORARIA_GRANJA")
    @classmethod
    def _zona_horaria_valida(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"ZONA_HORARIA_GRANJA no es una zona IANA válida: {v!r}") from exc
        return v

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v.startswith("[") and v.endswith("]"):
                try:
                    return json.loads(v)
                except Exception:
                    pass
            return [i.strip() for i in v.split(",") if i.strip()]
        elif isinstance(v, (list, tuple)):
            return [str(i) for i in v]
        return v

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()

# Valores que nunca deben firmar tokens en producción (S8/M-12).
SECRET_KEYS_INSEGURAS = {
    _DEV_SECRET_KEY,
    "",
    "changeme",
    "change-me",
    "secret",
    "secret_key",
    "supersecret",
    "your-secret-key",
    "tu_clave_secreta",
}
SECRET_KEY_LARGO_MINIMO = 32


def es_produccion(cfg: "Settings" = settings) -> bool:
    return (cfg.ENVIRONMENT or "").strip().lower() == "production"


def problemas_configuracion_produccion(cfg: "Settings" = settings) -> List[str]:
    """Errores que impiden arrancar en producción (lista vacía si la configuración es segura)."""
    problemas: List[str] = []
    clave = cfg.SECRET_KEY or ""
    if clave.strip().lower() in SECRET_KEYS_INSEGURAS or clave == _DEV_SECRET_KEY:
        problemas.append("SECRET_KEY usa un valor de ejemplo o vacío.")
    elif len(clave) < SECRET_KEY_LARGO_MINIMO:
        problemas.append(f"SECRET_KEY tiene {len(clave)} caracteres; el mínimo es {SECRET_KEY_LARGO_MINIMO}.")
    elif len(set(clave)) < 8:
        problemas.append("SECRET_KEY tiene muy poca variedad de caracteres.")
    return problemas


def validar_configuracion_produccion(cfg: "Settings" = settings) -> None:
    """Fail-fast del arranque (lifespan): en producción, aborta si la configuración es insegura."""
    if not es_produccion(cfg):
        return
    problemas = problemas_configuracion_produccion(cfg)
    if problemas:
        raise RuntimeError(
            "Configuración insegura para ENVIRONMENT=production: "
            + " ".join(problemas)
            + " Defina SECRET_KEY con un valor aleatorio propio (p. ej. `openssl rand -hex 32`)."
        )


if es_produccion() and problemas_configuracion_produccion():
    # Aviso temprano al importar; el arranque real lo detiene `validar_configuracion_produccion`.
    logging.getLogger("porcitech.config").warning(
        "Configuración insegura en producción: %s", " ".join(problemas_configuracion_produccion())
    )
