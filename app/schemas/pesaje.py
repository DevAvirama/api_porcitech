from datetime import datetime
from typing import Optional, Dict, Any
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.fechas import FechaPesaje


class BoundingBoxSchema(BaseModel):
    x_min: int = Field(..., description="Coordenada X mínima del recuadro")
    y_min: int = Field(..., description="Coordenada Y mínima del recuadro")
    x_max: int = Field(..., description="Coordenada X máxima del recuadro")
    y_max: int = Field(..., description="Coordenada Y máxima del recuadro")


class InferenciaVisionResponse(BaseModel):
    detectado: bool = Field(..., description="Indica si se detectó el cerdo en la imagen")
    confianza: Optional[float] = Field(None, description="Nivel de certeza de la detección (0.0 a 1.0)")
    peso_estimado_kg: Optional[float] = Field(None, description="Peso estimado en kg mediante alometría dorsal")
    area_cm2: Optional[float] = Field(None, description="Área superficial dorsal calculada en cm²")
    largo_cm: Optional[float] = Field(None, description="Longitud cabeza-cola en cm")
    ancho_cm: Optional[float] = Field(None, description="Ancho torácico dorsal en cm")
    bbox: Optional[BoundingBoxSchema] = Field(None, description="Recuadro delimitador en píxeles")
    mensaje: Optional[str] = Field(None, description="Mensaje explicativo o estado de inferencia")
    id_registro_persistido: Optional[UUID] = Field(None, description="UUID del registro generado en TimescaleDB si persistió")
    tiempo_registro: Optional[datetime] = Field(None, description="Marca de tiempo asignada al pesaje")
    imagen_anotada_base64: Optional[str] = Field(None, description="Imagen de evidencia anotada (data URI JPEG)")


CORRAL_OPCIONAL = (
    "UUID del corral (opcional). Se usa el corral del animal en el servidor; "
    "el enviado solo cuenta si el animal no tiene corral."
)


class PesajeCamaraRTSPRequest(BaseModel):
    id_cerdo: UUID = Field(..., description="UUID del cerdo pesado")
    corral_id: Optional[UUID] = Field(None, description=CORRAL_OPCIONAL)
    pixels_per_cm: Optional[float] = Field(None, gt=1.0, le=100.0)
    tamano_marcador_cm: float = Field(10.0, gt=1.0, le=100.0)
    validar_bordes: bool = Field(
        False, description="Ignorado desde V8 (se acepta por compatibilidad): el borde se valida siempre"
    )
    persistir: bool = True
    id_local: Optional[UUID] = Field(None, description="UUID v4 del cliente para idempotencia (D1)")

    @model_validator(mode="before")
    @classmethod
    def _rechazar_rtsp_url(cls, data):
        # S4/A-03: la cámara la fija la configuración del servidor, nunca el cliente.
        if isinstance(data, dict) and data.get("rtsp_url") is not None:
            raise ValueError("rtsp_url ya no se acepta: la cámara se configura en el servidor (DAHUA_RTSP_URL).")
        return data


class PesajeCapturaEnVivoRequest(BaseModel):
    id_cerdo: UUID = Field(..., description="UUID del cerdo pesado")
    corral_id: Optional[UUID] = Field(None, description=CORRAL_OPCIONAL)
    persistir: bool = True
    pixels_per_cm: Optional[float] = Field(None, gt=1.0, le=100.0)
    validar_bordes: bool = Field(
        False, description="Ignorado desde V8 (se acepta por compatibilidad): el borde se valida siempre"
    )
    channel: Optional[int] = Field(
        1, ge=1, le=2, description="1 = óptico; 2 (térmico) → 422 canal_termico (V10). No cambia el stream en vivo."
    )
    subtype: Optional[int] = Field(0, ge=0, le=1, description="0 = principal; 1 = substream")
    id_local: Optional[UUID] = Field(None, description="UUID v4 del cliente para idempotencia (D1)")


class DahuaStreamConfigRequest(BaseModel):
    camera_ip: Optional[str] = Field(None, min_length=3, max_length=120)
    camera_port: Optional[int] = Field(None, ge=1, le=65535)
    camera_user: Optional[str] = Field(None, max_length=64)
    camera_password: Optional[str] = Field(None, max_length=128)
    channel: Optional[int] = Field(None, ge=1, le=2)
    subtype: Optional[int] = Field(None, ge=0, le=1)
    pixels_per_cm: Optional[float] = Field(None, gt=1.0, le=100.0)


class DahuaLiveMetrics(BaseModel):
    detectado: bool = False
    peso_estimado_kg: Optional[float] = None
    confianza: Optional[float] = None
    area_cm2: Optional[float] = None
    largo_cm: Optional[float] = None
    ancho_cm: Optional[float] = None
    total_detectados: int = 0
    mensaje: Optional[str] = None
    timestamp: Optional[str] = None
    metodo_calibracion: Optional[str] = Field(None, description="Escala usada por el HUD (V5, igual que la captura)")
    motivo_rechazo: Optional[str] = Field(None, description="Por qué el HUD no muestra peso (mismo código que la captura)")


class DahuaLiveStatusResponse(BaseModel):
    connected: bool
    camera_ip: str
    camera_port: int
    channel: int
    subtype: int
    channel_name: str
    fps: float
    active_clients: int
    last_error: Optional[str] = None
    metrics: DahuaLiveMetrics


class PesajeVisionResponse(BaseModel):
    detectado: bool = True
    fuente: str = Field(..., description="'archivo' o 'camara_rtsp'")
    peso_estimado_kg: float
    peso_estimado: Optional[float] = None
    algoritmo_peso: Optional[str] = Field(None, description="'xgboost' o 'alomorfico_huxley'")
    peso_huxley_referencia_kg: Optional[float] = None
    metodo_calibracion: str = Field(
        ...,
        description=(
            "Siempre presente (V9): 'aruco_en_vivo' | 'aruco_guardado' | 'manual_parametro' | "
            "'adaptativo_movil' | 'fabrica_cenital' | 'no_registrado' (reintento de un pesaje anterior a la Ola 2)"
        ),
    )
    angulo_vista: Optional[str] = Field(None, description="Siempre 'cenital' (V6: las vistas lateral u oblicua se rechazan con 422)")
    pixels_per_cm_utilizado: Optional[float] = None
    aruco_detectado: bool = False
    aruco_id: Optional[int] = None
    confianza: float
    area_cm2: float
    largo_cm: float
    ancho_cm: float
    ancho_toracico_cm: Optional[float] = None
    bbox: Optional[Dict[str, Any]] = None
    imagen_anotada_base64: Optional[str] = None
    persistido: bool = False
    id_registro_persistido: Optional[UUID] = None
    tiempo_registro: Optional[datetime] = None
    peso_actual_kg: Optional[float] = None
    reintento: bool = Field(False, description="True si el id_local ya estaba registrado: se devuelve el pesaje guardado sin repetir la inferencia")
    fuente_captura: Optional[str] = Field(
        None, description="'dahua_en_vivo' | 'camara_rtsp' | 'web_upload' | 'movil_n1'"
    )
    escala_medida: bool = Field(
        False,
        description="True si la escala cm/px se midió en esta captura (ArUco) o es la calibración ArUco de la cámara fija",
    )
    motivo_rechazo: Optional[str] = Field(
        None, description="Código del motivo si la captura no es utilizable (p. ej. 'escala_no_determinable', V2)"
    )
    incertidumbre_kg: Optional[float] = Field(None, description="Incertidumbre del peso estimado (null hasta E4)")
    version_modelo: Optional[str] = Field(None, description="Huella de los pesos que produjeron el peso (yolo-<sha8>+xgb-<sha8>|huxley)")
    advertencia: Optional[str] = Field(
        None, description="V7: el peso no está calibrado contra báscula (referencia, no peso oficial)"
    )
    mensaje: Optional[str] = None

    @model_validator(mode="after")
    def populate_alias_fields(self):
        if self.peso_estimado is None:
            self.peso_estimado = self.peso_estimado_kg
        return self


class CalibracionArUcoResponse(BaseModel):
    status: str = "ok"
    mensaje: str
    pixels_per_cm_base1280: float
    pixels_per_cm_medido: float
    tamano_marcador_cm: float
    marcador_id: int
    diccionario_aruco: str
    resolucion_captura: str
    fecha_calibracion: str
    imagen_anotada_base64: str
    camara_id: Optional[str] = Field(None, description="Cámara fija a la que pertenece la calibración (V3)")
    origen: Optional[str] = Field(None, description="'subida' (foto enviada) | 'camara' (fotograma tomado por el servidor)")


class CalibracionEstadoResponse(BaseModel):
    calibrado: bool
    pixels_per_cm_base1280: float
    tamano_marcador_cm: Optional[float] = None
    marcador_id: Optional[int] = None
    diccionario_aruco: Optional[str] = None
    resolucion_calibracion: Optional[str] = None
    fecha_calibracion: Optional[str] = None
    yolo_activo: bool
    xgboost_activo: bool
    camara_id: Optional[str] = Field(None, description="Cámara fija dueña de la calibración (V3)")
    operador: Optional[str] = None
    origen: Optional[str] = None


class PesajeDeleteResponse(BaseModel):
    id_registro: UUID
    id_cerdo: UUID
    peso_actual_kg: Optional[float] = Field(None, description="Peso del pesaje restante más reciente; null si no queda ninguno (D4)")
    mensaje: str


class PesajeManualCreate(BaseModel):
    id_cerdo: UUID = Field(..., description="UUID del cerdo pesado")
    corral_id: Optional[UUID] = Field(None, description=CORRAL_OPCIONAL)
    peso_kg: float = Field(
        ..., gt=0, description="Peso en kg; el servidor admite PESO_MIN_KG–PESO_MAX_KG (GET /pesajes/limites)"
    )
    metodo: Optional[str] = Field("manual", description="Método utilizado ('manual', 'bascula_digital' o 'vision_ai')")
    tiempo: Optional[FechaPesaje] = Field(
        None,
        description="Marca de tiempo del pesaje en ISO 8601 con zona (por omisión, hora actual). "
        "Sin zona se interpreta como hora local de la granja (ZONA_HORARIA_GRANJA).",
    )
    observaciones: Optional[str] = Field(None, description="Observaciones adicionales")
    id_local: Optional[UUID] = Field(None, description="UUID v4 local para idempotencia offline")


class PesajeResponse(BaseModel):
    id_registro: UUID
    tiempo: datetime
    id_cerdo: UUID
    corral_id: UUID
    peso_kg: float
    metodo: str
    confianza_ia: Optional[float] = None
    area_cm2: Optional[float] = None
    largo_cm: Optional[float] = None
    ancho_cm: Optional[float] = None
    bbox: Optional[Dict[str, Any]] = None
    foto_evidencia_url: Optional[str] = None
    observaciones: Optional[str] = None
    sync_status: str
    created_at: datetime
    cerdo_alias: Optional[str] = None
    cerdo_arete: Optional[str] = None
    corral_codigo: Optional[str] = None
    reintento: bool = Field(False, description="True si el id_local ya estaba registrado (no se creó un pesaje nuevo)")

    model_config = ConfigDict(from_attributes=True)


class LimitesPesajeResponse(BaseModel):
    peso_min_kg: float = Field(..., description="Peso mínimo aceptado (kg)")
    peso_max_kg: float = Field(..., description="Peso máximo aceptado (kg)")
    margen_futuro_captura_min: int = Field(..., description="Minutos que tiempo_captura puede adelantarse al reloj del servidor")
    zona_horaria_granja: str = Field(..., description="Zona IANA de la granja")
    web_pesaje_foto_habilitado: bool = Field(..., description="Permite guardar pesajes de fotos subidas desde la web")
    movil_pesaje_ia_persistir: bool = Field(..., description="Permite guardar estimaciones de IA desde móvil")


class GMDDiariaItem(BaseModel):
    fecha: datetime = Field(..., description="Fecha de agregación del pesaje")
    corral_id: UUID = Field(..., description="UUID del corral asociado")
    total_pesajes: int = Field(..., description="Cantidad total de pesajes en la fecha")
    peso_promedio_kg: float = Field(..., description="Peso promedio de los cerdos en kg")
    peso_minimo_kg: float = Field(..., description="Peso mínimo registrado en kg")
    peso_maximo_kg: float = Field(..., description="Peso máximo registrado en kg")
    gmd_kg: Optional[float] = Field(None, description="Ganancia media diaria en kg respecto al día anterior")
    variacion_porcentual: Optional[float] = Field(None, description="Variación porcentual de peso respecto al día anterior")

    model_config = ConfigDict(from_attributes=True)
