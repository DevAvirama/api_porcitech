# Informe de precisión — Fase T0 (línea base)

> Esqueleto de PLAN_MEJORAS §4.8. Las cifras de este informe sustituyen a las
> estimaciones de las auditorías en cualquier comunicación al usuario final.

## 1. Identificación

| Campo | Valor |
|---|---|
| Fase | T0 · línea base (producción actual, sin cambios) |
| Fechas de las sesiones | |
| Lugar | |
| Responsables | |
| Commit del backend en producción | |
| Versión de la app móvil | |
| Modelo YOLO (`best.pt`) / XGBoost | |
| Calibración Dahua activa (px/cm y fecha) | |

## 2. Verificación de la báscula

| Sesión | Báscula | Masa patrón | Lectura inicio | Lectura fin | Desvío máx. |
|---|---|---|---|---|---|
| | | | | | |

## 3. Muestra por banda y canal

Animales distintos con al menos una captura aceptada (meta T0: ≥6 por banda, ≥30 en total).

| Banda (kg) | `dahua` | `movil_camara` | `movil_galeria` | `web_upload` |
|---|---|---|---|---|
| 20–40 | | | | |
| 40–60 | | | | |
| 60–80 | | | | |
| 80–100 | | | | |
| 100–120 | | | | |

## 4. Métricas por canal (§4.5)

Pegar aquí la salida de:

```
python -m validacion.metricas ruta/capturas.csv > metricas_T0.md
```

Indicar el archivo `capturas.csv` usado (ruta y fecha) y las filas excluidas por
errores de validación, con su motivo.

## 5. Bland–Altman

Un gráfico por canal: `Ŵ − W` contra `W`, con sesgo y límites ±1.96·DE.
Comentar si el sesgo crece con la talla (sesgo proporcional).

## 6. Casos rechazados

| Canal | Escena / motivo | n | Rechazadas | Comentario |
|---|---|---|---|---|
| | | | | |

Incluir también capturas válidas que el sistema rechazó (no son escenas de rechazo) y
su `motivo_rechazo`.

## 7. Comparación con las auditorías

T0 no tiene fase anterior: comparar contra las estimaciones de `AUDITORIA_VISION_IA.md`
(artefactos −70 %, 52/147 kg, HUD ≠ guardado, etc.) e indicar cuáles se confirman,
cuáles se corrigen y cuáles no se pudieron medir.

| Hallazgo de la auditoría | Estimación | Medido en T0 | Conclusión |
|---|---|---|---|
| | | | |

## 8. Observaciones y desviaciones del protocolo

- Condiciones de §4.4 que no se pudieron ejecutar y por qué.
- Animales con comida o agua entre pesaje y captura (`alimento_entre = si`).
- Cualquier cambio de despliegue durante las sesiones.
