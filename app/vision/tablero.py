"""Geometría del tablero en cm (TL, TR, BR, BL; +Y hacia arriba)."""
import json
from pathlib import Path

import cv2
import numpy as np

ESPECIFICACION = json.loads(Path(__file__).with_suffix(".json").read_text())
ESQUINAS = {int(k): v for k, v in ESPECIFICACION["esquinas_cm"].items()}
DICCIONARIO = ESPECIFICACION["diccionario"]


class TableroInvalido(ValueError):
    pass


def detectar_tablero(gris):
    params = cv2.aruco.DetectorParameters()
    params.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    dic = cv2.aruco.getPredefinedDictionary(getattr(cv2.aruco, DICCIONARIO))
    esquinas, ids, _ = cv2.aruco.ArucoDetector(dic, params).detectMarkers(gris)
    if ids is None or not set(ids.ravel()).intersection(ESQUINAS):
        return None
    if sorted(ids.ravel()) != sorted(ESQUINAS):
        raise TableroInvalido("Se requieren los cuatro IDs del tablero, sin duplicados ni IDs adicionales.")
    por_id = dict(zip(ids.ravel(), esquinas))
    imagen = np.array([por_id[i].reshape(4, 2) for i in ESQUINAS])
    for quad in imagen:
        lados = np.linalg.norm(np.roll(quad, -1, axis=0) - quad, axis=1)
        if not cv2.isContourConvex(quad) or lados.min() < 80:
            raise TableroInvalido("Cada marcador debe ser convexo y medir al menos 80 px por lado.")
    objeto = np.array(list(ESQUINAS.values()), np.float32).reshape(16, 3)
    puntos = imagen.reshape(16, 2)
    H, _ = cv2.findHomography(objeto[:, :2], puntos, method=0)
    if H is None or not np.isfinite(H).all():
        raise TableroInvalido("No se pudo calcular la homografía.")
    proyectados = cv2.perspectiveTransform(objeto[:, None, :2], H)[:, 0]
    if np.linalg.norm(proyectados - puntos, axis=1).max() > 1:
        raise TableroInvalido("El error de reproyección supera 1 px.")
    # Escala lineal equivalente por área en el centro del plano.
    jacobiano = (H[:2, :2] - np.outer(H[:2, 2], H[2, :2]) / H[2, 2]) / H[2, 2]
    return dict(esquinas_2d=puntos, esquinas_3d=objeto, homografia=H,
                pixels_per_cm_medido=float(np.sqrt(abs(np.linalg.det(jacobiano)))))
