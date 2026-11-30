# Validación de precisión contra báscula

Registro de campo y cálculo de métricas del protocolo de PLAN_MEJORAS §4. Se usa
primero para la **fase T0 (línea base)**, que mide producción **tal como está hoy**, y
se reutiliza en T1, T2 y T3.

| Archivo | Uso |
|---|---|
| `plantillas/sesiones.csv` | Una fila por sesión de campo (báscula, versiones desplegadas). |
| `plantillas/capturas.csv` | Una fila por captura: verdad de terreno, condiciones y respuesta del sistema. |
| `plantillas/informe_T0.md` | Esqueleto del informe de la fase (§4.8). |
| `metricas.py` | Valida `capturas.csv` y calcula las métricas de §4.5 por canal. |

Copie las plantillas fuera del repositorio (por ejemplo `datos/T0/`) antes de llenarlas:
los datos de campo **no** se versionan aquí.

## Formato

- Las plantillas usan `;` como separador para que Excel en español las abra en columnas.
  `metricas.py` acepta también `,`, y decimales con coma (`52,5`) o con punto (`52.5`).
- Guardar como **CSV UTF-8**. Una fila por captura; no combinar celdas ni agregar filas de totales.
- Horas en **UTC**, ISO 8601: `2026-12-03T14:05:00Z` (o `2026-12-03 14:05`, que se toma como UTC).
- Sí/no: `si` / `no`.

## Antes de cada sesión

1. **Báscula** (resolución ≤0.5 kg): pesar dos masas patrón conocidas (por ejemplo 20 kg
   y 50 kg) al **inicio y al final**; anotar masa y lectura en `sesiones.csv`.
2. Anotar el **commit del backend en producción**, la versión de la app móvil y la
   calibración Dahua activa (px/cm y fecha, de `GET /api/v1/pesajes/calibracion`).
3. Identificar cada animal por su **UUID o QR**, nunca por la posición en el corral.

## Durante la sesión

- Pesar en báscula y capturar con **≤1 h** de diferencia. Si el animal comió o bebió entre
  ambos, `alimento_entre = si`.
- **5 repeticiones** (`repeticion` 1–5) por cada combinación de condiciones aplicable al canal:

| Variable | Niveles | Canales |
|---|---|---|
| `distancia_m` (cinta o láser) | 1.2 / 1.6 / 2.0 | `movil_*`, `web_upload` |
| `inclinacion_deg` respecto a la vertical | 0 / 5 / 8 (15 → escena de rechazo `inclinacion_15`) | `movil_*`, `web_upload` |
| `orientacion` | `vertical` / `horizontal` | `movil_*`, `web_upload` |
| Vía de captura | `movil_camara` / `movil_galeria` (columna `canal`) | móvil |
| `postura` | `recta` / `girada` (cabeza) | todos |
| Dahua | 3 sesiones en días distintos | `dahua` |
| `altura_lomo_cm` | con regla, en ≥30 animales | todos |

- **Escenas de rechazo** (`escena_rechazo`): `solape` (dos cerdos), `borde` (cerdo cortado),
  `sin_marcador`, `termico`, `inclinacion_15`. Se registran aunque el sistema actual entregue
  un peso: precisamente eso es lo que T0 debe dejar medido. En estas filas
  `peso_bascula_kg` y las horas son opcionales.
- Muestra piloto (T0): **≥30 animales**, ≥6 en cada banda 20–40, 40–60, 60–80, 80–100 y 100–120 kg.

## Columnas de `capturas.csv`

| Columna | Obligatoria | Contenido |
|---|---|---|
| `id_sesion` | sí | Igual que en `sesiones.csv`. |
| `id_captura` | sí | Único en todo el archivo. |
| `id_animal` | sí | UUID o código QR del animal. |
| `peso_bascula_kg` | sí¹ | Peso de báscula (verdad de terreno). |
| `hora_bascula_utc`, `hora_captura_utc` | sí¹ | Separadas ≤60 min. |
| `alimento_entre` | no | `si` / `no`. |
| `canal` | sí | `dahua`, `movil_camara`, `movil_galeria`, `web_upload`. |
| `dispositivo_o_camara` | recomendada | Modelo del teléfono o `camara_id`. |
| `resolucion` | recomendada | Por ejemplo `3024x4032`. |
| `focal_mm` | no | EXIF / Camera2, si se puede leer. |
| `orientacion` | según canal | `vertical` / `horizontal`. |
| `distancia_m` | según canal | Distancia cámara–lomo medida. |
| `inclinacion_deg` | según canal | Inclinación medida (IMU o nivel). |
| `theta_pnp_deg` | no | **Vacía en T0**: PnP no existe hasta CV3. |
| `postura` | recomendada | `recta` / `girada`. |
| `repeticion` | recomendada | 1 a 5. |
| `escena_rechazo` | no | Vacía en capturas normales. |
| `altura_lomo_cm` | no | Medida con regla (submuestra). |
| `peso_estimado_kg` | si `aceptado = si` | Peso que **mostró** el sistema (anotar también si difiere del guardado). |
| `aceptado` | sí | `si` si el sistema entregó un peso; `no` si lo rechazó o falló. |
| `motivo_rechazo` | no | Mensaje del sistema cuando `aceptado = no`. |
| `metodo_calibracion` | recomendada | Lo que reporte la app/API (ArUco, fábrica, adaptativo…). |
| `pixels_per_cm` | no | Escala reportada, si está visible. |
| `version_pipeline`, `version_modelo` | recomendada | Si la API las expone; si no, el commit de `sesiones.csv`. |
| `ruta_foto` | recomendada | Dónde quedó la imagen original. |
| `observaciones` | no | Texto libre. |

¹ Opcional en escenas de rechazo.

**Limitación de T0:** producción todavía no guarda `fuente_captura`, `inclinacion_deg`
ni `id_pesaje_bascula` (llegan con D2/CV13), así que estos datos se anotan **a mano** en
campo. Desde la Ola 2 la mayoría podrá exportarse de la base de datos.

## Calcular las métricas

```
python -m validacion.metricas datos/T0/capturas.csv > datos/T0/metricas_T0.md
```

Desde la raíz de `porcitech-backend`. Solo usa la biblioteca estándar de Python ≥3.9.

- Las filas con errores (columna faltante, `canal` inválido, ventana >1 h, número mal
  escrito…) se listan en el informe y en la terminal, y **se excluyen** del cálculo;
  el código de salida es 1. Corrija y vuelva a ejecutar.
- Por canal: MAE, MAPE con IC 95 % (*bootstrap* remuestreando **animales**, semilla
  fija), P90 de |e|, sesgo global y por banda, RMSE, Bland–Altman (sesgo y límites ±1.96·DE),
  cobertura, repetibilidad (CV de capturas con las mismas condiciones) e invariancia a
  distancia, orientación e inclinación (dispersión del peso medio entre niveles, con el
  resto de condiciones fijas).
- Rechazo correcto por canal y escena.
- Tabla de referencia contra los umbrales de §4.6. En T0 **no** se espera cumplirlos:
  la tabla sirve para comparar fases.
- Los gráficos Bland–Altman no se generan aquí.
