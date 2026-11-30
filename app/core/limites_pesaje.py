"""Reglas comunes de los pesajes (Ola 2 · 2.6 — D7-BE/M-01, M-03, M-18; decisión F).

Fuente única del rango de peso aceptado: `/manual`, los tres endpoints de visión y el
pipeline usan estas constantes, y `GET /api/v1/pesajes/limites` las publica para que
web y móvil validen con el mismo rango (Ola 4).
"""
PESO_MIN_KG: float = 0.5  # lechón recién nacido
PESO_MAX_KG: float = 500.0  # máximo fisiológico (antes PESO_MAXIMO_FISIOLOGICO_KG del pipeline)

# Animales que ya no están en la granja: no se les registran pesajes (422 `animal_inactivo`).
# Mismo criterio que el tablero y los corrales.
ESTADOS_ANIMAL_INACTIVOS = ("vendido", "muerto", "descarte")


def peso_en_rango(peso_kg: float) -> bool:
    return PESO_MIN_KG <= peso_kg <= PESO_MAX_KG
