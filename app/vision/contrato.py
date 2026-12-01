"""Contrato aditivo de los pesajes por visión (Ola 2 · 2.3, D2).

Valores y reglas compartidos por los endpoints de `pesajes.py`:
- `fuente_captura`: de dónde viene la imagen (se guarda en `registro_pesos`).
- `escala_medida`: si la escala cm/px se midió para ESTA captura (o es la calibración
  ArUco de la cámara fija), a diferencia de un valor de fábrica o de una escala histórica sin medición.
- `version_modelo`: huella de los pesos YOLO/XGBoost que produjeron el peso.
- `metadatos_captura`: objeto JSON pequeño con datos del dispositivo (focal, resolución…).
"""
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Dict, Optional, Set

from app.core.config import settings

FUENTE_DAHUA_EN_VIVO = "dahua_en_vivo"
FUENTE_CAMARA_RTSP = "camara_rtsp"
FUENTE_WEB_UPLOAD = "web_upload"
FUENTE_MOVIL_N1 = "movil_n1"
FUENTE_MANUAL = "manual"

FUENTES_CAPTURA = {FUENTE_DAHUA_EN_VIVO, FUENTE_CAMARA_RTSP, FUENTE_WEB_UPLOAD, FUENTE_MOVIL_N1, FUENTE_MANUAL}
# Las que un cliente puede declarar al subir una foto a /vision.
FUENTES_SUBIDA = {FUENTE_WEB_UPLOAD, FUENTE_MOVIL_N1}
FUENTES_CAMARA_FIJA = {FUENTE_DAHUA_EN_VIVO, FUENTE_CAMARA_RTSP}

METADATOS_MAX_BYTES = 4096
METADATOS_MAX_CLAVES = 30
METADATOS_MAX_TEXTO = 200
# Claves numéricas conocidas y su rango válido (abierto por la izquierda).
METADATOS_NUMERICOS = {
    "focal_mm": (0.0, 100.0),
    "focal_35mm_eq": (0.0, 300.0),
    "ancho_px": (0.0, 20000.0),
    "alto_px": (0.0, 20000.0),
}


def camaras_fijas() -> Set[str]:
    """Cámaras fijas registradas que pueden tener calibración guardada (V3)."""
    return {settings.CAMARA_FIJA_ID}


class MetadatosInvalidos(ValueError):
    pass


def fuente_por_defecto_subida(modo_movil: bool) -> str:
    return FUENTE_MOVIL_N1 if modo_movil else FUENTE_WEB_UPLOAD


def escala_es_medida(metodo_calibracion: Optional[str], fuente_captura: Optional[str]) -> bool:
    """True solo con ArUco detectado en la imagen, o con la calibración ArUco guardada de la cámara fija."""
    if metodo_calibracion == "aruco_en_vivo":
        return True
    return metodo_calibracion == "aruco_guardado" and fuente_captura in FUENTES_CAMARA_FIJA


# V7: el peso por visión no está validado contra báscula (sección 4 del plan).
ADVERTENCIA_HUXLEY = (
    "Peso estimado con la ecuación alométrica de Huxley, no calibrada contra báscula: "
    "úselo como referencia, no como peso oficial."
)
ADVERTENCIA_XGBOOST = (
    "Peso estimado con un modelo XGBoost entrenado con datos sintéticos y no validado contra "
    "báscula: úselo como referencia, no como peso oficial."
)


def advertencia_peso(algoritmo_peso: Optional[str]) -> str:
    return ADVERTENCIA_XGBOOST if algoritmo_peso == "xgboost" else ADVERTENCIA_HUXLEY


def estado_xgboost(xgb_model: Any, habilitado: Optional[bool] = None) -> str:
    """'cargado' | 'desactivado' (VISION_XGBOOST_HABILITADO=false) | 'no_disponible'."""
    if xgb_model is not None:
        return "cargado"
    habilitado = settings.VISION_XGBOOST_HABILITADO if habilitado is None else habilitado
    return "no_disponible" if habilitado else "desactivado"


def huella_archivo(ruta: Optional[str]) -> Optional[str]:
    """Primeros 8 hex del SHA-256 del archivo, o None si no existe."""
    if not ruta:
        return None
    path = Path(ruta)
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for bloque in iter(lambda: fh.read(1 << 20), b""):
            h.update(bloque)
    return h.hexdigest()[:8]


def version_modelo(huellas: Optional[Dict[str, Optional[str]]], algoritmo_peso: Optional[str]) -> str:
    huellas = huellas or {}
    partes = [f"yolo-{huellas.get('yolo') or 'desconocido'}"]
    if algoritmo_peso == "xgboost":
        partes.append(f"xgb-{huellas.get('xgb') or 'desconocido'}")
    else:
        partes.append("huxley")
    return "+".join(partes)


def parsear_metadatos_captura(crudo: Optional[str]) -> Optional[Dict[str, Any]]:
    """Valida el JSON de `metadatos_captura` (objeto plano, pequeño, valores escalares)."""
    if crudo is None or not crudo.strip():
        return None
    if len(crudo.encode("utf-8")) > METADATOS_MAX_BYTES:
        raise MetadatosInvalidos(f"metadatos_captura supera {METADATOS_MAX_BYTES} bytes.")
    try:
        datos = json.loads(crudo)
    except json.JSONDecodeError as exc:
        raise MetadatosInvalidos("metadatos_captura no es JSON válido.") from exc
    if not isinstance(datos, dict):
        raise MetadatosInvalidos("metadatos_captura debe ser un objeto JSON.")
    if len(datos) > METADATOS_MAX_CLAVES:
        raise MetadatosInvalidos(f"metadatos_captura admite como máximo {METADATOS_MAX_CLAVES} claves.")
    for clave, valor in datos.items():
        if len(clave) > 64:
            raise MetadatosInvalidos("Las claves de metadatos_captura admiten como máximo 64 caracteres.")
        if valor is None or isinstance(valor, bool):
            continue
        if isinstance(valor, (int, float)):
            if not math.isfinite(valor):
                raise MetadatosInvalidos(f"metadatos_captura.{clave} no es un número finito.")
            if clave in METADATOS_NUMERICOS:
                minimo, maximo = METADATOS_NUMERICOS[clave]
                if not (minimo < valor <= maximo):
                    raise MetadatosInvalidos(f"metadatos_captura.{clave} fuera de rango ({minimo}, {maximo}].")
            continue
        if isinstance(valor, str):
            if len(valor) > METADATOS_MAX_TEXTO:
                raise MetadatosInvalidos(f"metadatos_captura.{clave} supera {METADATOS_MAX_TEXTO} caracteres.")
            if clave in METADATOS_NUMERICOS:
                raise MetadatosInvalidos(f"metadatos_captura.{clave} debe ser numérico.")
            continue
        raise MetadatosInvalidos(f"metadatos_captura.{clave} debe ser texto, número, booleano o null.")
    return datos
