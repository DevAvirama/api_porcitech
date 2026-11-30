"""
T3 / M-20 — Imágenes doradas del pipeline de visión.

Fija la salida numérica ACTUAL de `ejecutar_inferencia_morfometrica_sync` sobre
escenas sintéticas congeladas (`tests/golden/escenas/*.png`). Es una prueba de
regresión, no de exactitud. Desde V1 (Ola 3) E04 y E05 ya no tienen la distorsión
V-01: E04 coincide con E01 y E05 mide el mismo cerdo de engorde. Cualquier cambio que mueva un peso o una medida dorada
más de un 1 % (o cambie el algoritmo, el método de calibración o el ángulo) falla.

Si el cambio es intencional (Ola 3: V1, V5…; Prioridad 2: CV1…), regenere con
`python -m tests.golden.generar --esperados` en un commit propio que explique el
motivo e incluya la tabla de diferencias que imprime el comando.

YOLO y la calibración persistida se sustituyen por dobles (ver `escenas.py`).
"""
import json

import pytest

from tests.golden.escenas import (
    CAMPOS_EXACTOS,
    CAMPOS_NUMERICOS,
    ESCENAS,
    ESCENAS_POR_ID,
    RUTA_ESPERADOS,
    TABLERO_IDS,
    TOLERANCIA_REL,
    ejecutar,
)

ESPERADOS = json.loads(RUTA_ESPERADOS.read_text(encoding="utf-8"))["escenas"]


def test_catalogo_y_esperados_coinciden():
    assert set(ESCENAS_POR_ID) == set(ESPERADOS), (
        "Catálogo y esperados.json difieren; ejecute `python -m tests.golden.generar --esperados`"
    )


@pytest.mark.parametrize("escena", [e for e in ESCENAS if e.error is None], ids=lambda e: e.id)
def test_escena_dorada(escena):
    esperado = ESPERADOS[escena.id]["resultado"]
    obtenido = ejecutar(escena)

    for campo in CAMPOS_EXACTOS:
        assert obtenido[campo] == esperado[campo], f"{escena.id}.{campo}: {obtenido[campo]!r} != {esperado[campo]!r}"

    if escena.tablero:
        # El orden de detección entre los 4 marcadores puede variar con OpenCV.
        assert obtenido["aruco_id"] in TABLERO_IDS, f"{escena.id}.aruco_id: {obtenido['aruco_id']}"
    else:
        assert obtenido["aruco_id"] == esperado["aruco_id"]

    desvios = {
        campo: (esperado[campo], obtenido[campo])
        for campo in CAMPOS_NUMERICOS
        if obtenido[campo] != pytest.approx(esperado[campo], rel=TOLERANCIA_REL)
    }
    assert not desvios, f"{escena.id} se movió más de {TOLERANCIA_REL:.0%} (esperado, obtenido): {desvios}"


@pytest.mark.parametrize("escena", [e for e in ESCENAS if e.error is not None], ids=lambda e: e.id)
def test_escena_de_rechazo(escena):
    assert "error" in ESPERADOS[escena.id], f"{escena.id} debería estar registrada como rechazo"
    with pytest.raises(ValueError, match=escena.error):
        ejecutar(escena)
