import cv2
import numpy as np
import pytest

from app.vision.pipeline import detectar_marcador_aruco, RechazoVision
from app.vision.tablero import detectar_tablero


def escena(ids=(10, 11, 12, 13), lado=120, desplazar=0):
    img = np.full((440, 440), 255, np.uint8)
    dic = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
    for i, (x, y) in zip(ids, [(40, 40), (280, 40), (280, 280), (40 + desplazar, 280)]):
        img[y:y+lado, x:x+lado] = cv2.aruco.generateImageMarker(dic, i, lado)
    return img


@pytest.mark.parametrize("perspectiva", [False, True])
def test_homografia(perspectiva):
    img = escena()
    if perspectiva:
        img = cv2.warpPerspective(img, np.array([[1., .06, 3], [.02, 1., 4], [.00015, .0001, 1]]),
                                  (480, 480), borderValue=255)
    medida = detectar_tablero(img)
    plano = medida["esquinas_3d"][:, None, :2]
    puntos = cv2.perspectiveTransform(plano, medida["homografia"])[:, 0]
    assert puntos.shape == (16, 2)
    assert np.linalg.norm(puntos - medida["esquinas_2d"], axis=1).max() <= 1
    if not perspectiva:
        assert medida["pixels_per_cm_medido"] == pytest.approx(10, abs=.05)
    assert detectar_marcador_aruco(cv2.cvtColor(img, cv2.COLOR_GRAY2BGR), tablero_requerido=True)["marcador_id"] == 10


@pytest.mark.parametrize("opciones", [
    {"ids": (10,)}, {"ids": (10, 11, 12)}, {"ids": (10, 11, 12, 30)},
    {"ids": (10, 11, 12, 12)}, {"lado": 60}, {"desplazar": 8},
])
def test_rechaza_tablero_sin_caer_en_escala_individual(opciones):
    with pytest.raises(RechazoVision):
        detectar_marcador_aruco(cv2.cvtColor(escena(**opciones), cv2.COLOR_GRAY2BGR), tablero_requerido=True)


def test_marcador_heredado():
    img = cv2.cvtColor(escena(ids=(0,)), cv2.COLOR_GRAY2BGR)
    assert detectar_marcador_aruco(img)["marcador_id"] == 0
