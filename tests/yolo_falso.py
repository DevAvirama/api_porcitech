"""
Doble de los resultados de Ultralytics YOLO para probar el pipeline sin `best.pt`.

`resultado_yolo_falso` devuelve la misma estructura que `predict_yolo_safe`:
una lista con un resultado que expone `boxes.xyxy`, `boxes.conf` (tensores con
`.cpu().numpy()`) y `masks.xy` (contornos en píxeles), o `masks=None`.
"""
from types import SimpleNamespace
from typing import Iterable, Tuple

import numpy as np


class _Tensor:
    """Imita la interfaz `.cpu().numpy()` de los tensores de Ultralytics."""

    def __init__(self, valor):
        self._valor = np.asarray(valor, dtype=np.float32)

    def cpu(self):
        return self

    def numpy(self):
        return self._valor


class _Boxes:
    def __init__(self, xyxy, conf):
        self.xyxy = [_Tensor(v) for v in xyxy]
        self.conf = [_Tensor(c) for c in conf]

    def __len__(self):
        return len(self.xyxy)


def resultado_yolo_falso(detecciones: Iterable[Tuple[np.ndarray, float]], con_mascara: bool = True):
    """`detecciones`: pares (contorno Nx2 en píxeles, confianza)."""
    detecciones = list(detecciones)
    xyxy = []
    for contorno, _ in detecciones:
        x1, y1 = contorno.min(axis=0)
        x2, y2 = contorno.max(axis=0)
        xyxy.append([x1, y1, x2, y2])
    masks = SimpleNamespace(xy=[c for c, _ in detecciones]) if con_mascara else None
    return [SimpleNamespace(boxes=_Boxes(xyxy, [conf for _, conf in detecciones]), masks=masks)]
