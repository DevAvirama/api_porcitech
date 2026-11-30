# Operación: respaldos, calibración de la cámara, migraciones, visión e inventario de tokens

Scripts para la VM de producción (Linux, `docker compose -f docker-compose.prod.yml`).
Trabajan sobre los contenedores por nombre, igual en `docker-compose.prod.yml` y en
`deploy/docker-compose.yml`:

| Variable | Valor por defecto | Contenedor |
|---|---|---|
| `CONTENEDOR_BD` | `porcitech-db` | PostgreSQL 16 + TimescaleDB |
| `CONTENEDOR_API` | `porcitech-api` | FastAPI (calibración de la cámara, configuración efectiva) |

No leen el `.env`: el usuario y la base salen del entorno del propio contenedor.
Ejecutarlos desde la raíz del despliegue (donde está `docker-compose.prod.yml`), por ejemplo
`porcitech-backend/deploy/respaldo_bd.sh`.

## Respaldo

```bash
porcitech-backend/deploy/respaldo_bd.sh                     # → ./respaldos/
porcitech-backend/deploy/respaldo_bd.sh --destino /srv/respaldos --retener-dias 14
```

Genera, con permisos 600 (el respaldo contiene hashes de contraseñas):

| Archivo | Contenido |
|---|---|
| `porcitech_db_<UTC>.dump` | `pg_dump -Fc` hecho **dentro** del contenedor (mismas versiones de cliente y servidor), verificado con `pg_restore --list`. |
| `….dump.sha256` | Suma de verificación. |
| `….txt` | Imagen y versión de PostgreSQL y **TimescaleDB**, y conteo de filas de cada tabla. `restaurar_bd.sh` lo necesita. |
| `….calibracion_camara.json` | Calibración de la cámara de la API: `CAMERA_CALIBRATION_PATH` (volumen `porcitech_calibracion`, desde O2) o, si no existe, `weights/calibracion_camara.json`. |

`pg_dump` muestra avisos `there are circular foreign-key constraints` sobre tablas
internas de TimescaleDB: son esperados.

`--retener-dias N` borra de `--destino` solo archivos `porcitech_db_*` con N días o más;
nunca el respaldo recién creado.

### Respaldo diario con cron

```cron
# m h dom mon dow   (hora de la VM)
30 2 * * *  cd /home/azureuser/porcitech && porcitech-backend/deploy/respaldo_bd.sh --destino /home/azureuser/respaldos --retener-dias 14 >> /home/azureuser/respaldos/respaldo.log 2>&1
```

### Sacar los respaldos de la VM

Un respaldo que solo está en la VM no sirve si se pierde la VM. Desde el equipo del
administrador:

```bash
scp 'porcitech:/home/azureuser/respaldos/porcitech_db_*' ./respaldos-porcitech/
cd respaldos-porcitech && sha256sum -c porcitech_db_<UTC>.dump.sha256
```

## Calibración de la cámara en volumen (O2)

Desde la Ola 1 la API guarda `calibracion_camara.json` en el volumen `porcitech_calibracion`,
montado en `/app/calibracion` (`CAMERA_CALIBRATION_PATH=/app/calibracion/calibracion_camara.json`).
No se monta nada sobre `/app/weights`: `best.pt` y el modelo XGBoost siguen viajando en la imagen.
Si el volumen está vacío, la API lee la copia de `weights/` que trae la imagen; la primera
calibración nueva ya se escribe en el volumen.

### Migración única (antes de recrear `porcitech-api` con el compose nuevo)

Hasta O2 la calibración vivía en la capa escribible del contenedor y se perdía al recrearlo.
Con los compose ya actualizados en la VM, y **con el contenedor antiguo todavía en marcha**,
desde la raíz del despliegue, un solo comando la copia al volumen (lo crea con las etiquetas
de Compose):

```bash
docker cp porcitech-api:/app/weights/calibracion_camara.json - | docker compose -f docker-compose.prod.yml run --rm --no-deps -T --entrypoint tar api -xf - -C /app/calibracion
```

Comprobarlo y, después, recrear la API:

```bash
docker compose -f docker-compose.prod.yml run --rm --no-deps --entrypoint cat api /app/calibracion/calibracion_camara.json
docker compose -f docker-compose.prod.yml up -d --build api
docker exec porcitech-api curl -s http://127.0.0.1:8000/health   # "aruco_calibration_loaded": true
```

Si el contenedor antiguo ya no tiene el archivo, no hace falta copiar nada: la imagen trae
`weights/calibracion_camara.json` con la misma escala que producción (6.6 px/cm base 1280,
calibrada el 2026-11-09) y se usa hasta la próxima calibración.

## Restauración (prueba o recuperación)

```bash
porcitech-backend/deploy/restaurar_bd.sh respaldos/porcitech_db_<UTC>.dump
porcitech-backend/deploy/restaurar_bd.sh respaldos/porcitech_db_<UTC>.dump --base porcitech_prueba
```

Restaura **siempre en una base nueva** (por defecto `porcitech_restaurada_<fecha>`) del
mismo contenedor y nunca toca la de producción. Pasos: verifica el sha256, comprueba que la
imagen tenga la **misma versión de TimescaleDB** que el respaldo, crea la base con
`CREATE EXTENSION timescaledb VERSION '<del respaldo>'`, ejecuta
`timescaledb_pre_restore()` → `pg_restore` → `timescaledb_post_restore()` y compara los
conteos con el `.txt`.

Probar un respaldo reciente al menos una vez al mes y borrar después la base de prueba:

```bash
docker exec porcitech-db dropdb -U postgres porcitech_restaurada_<fecha>
```

### Versión de TimescaleDB

Desde la Ola 1 (O1) los compose fijan la imagen que corre en producción, por etiqueta **y**
digest:

```
timescale/timescaledb:2.32.0-pg16@sha256:2f87efeaec6fbdd3ba4a6993b921c05d069cd8e980792cb23c7c5f32a6fe68a7
```

(PostgreSQL 16.15, extensión `timescaledb` 2.32.0). Con el digest, `docker compose pull` ya no
cambia la versión por sorpresa. Un respaldo solo se restaura con una imagen que traiga su
versión (el `.txt` la indica en `timescaledb_version`); si el script la rechaza, levantar un
contenedor temporal con `timescale/timescaledb:<version>-pg16` y restaurar ahí.

Subir de versión es una migración planificada: respaldo → cambiar etiqueta y digest en
`deploy/docker-compose.yml` y `docker-compose.prod.yml` → `docker compose -f docker-compose.prod.yml up -d db`
→ `docker exec -it porcitech-db psql -X -U postgres -d porcitech_db -c "ALTER EXTENSION timescaledb UPDATE;"`
→ comprobar con `SELECT extversion FROM pg_extension WHERE extname = 'timescaledb';`.

### Reemplazar producción por una base restaurada (manual)

Solo tras restaurar con el script **y** revisar los datos:

1. Respaldar el estado actual: `porcitech-backend/deploy/respaldo_bd.sh`.
2. Detener la API para que nadie escriba: `docker compose -f docker-compose.prod.yml stop api`.
3. Renombrar las bases (desde la base `postgres`, sin conexiones abiertas a ninguna de las dos):

   ```bash
   docker exec -it porcitech-db psql -U postgres -d postgres
   ```
   ```sql
   SELECT pg_terminate_backend(pid) FROM pg_stat_activity
    WHERE datname IN ('porcitech_db', 'porcitech_restaurada_<fecha>') AND pid <> pg_backend_pid();
   ALTER DATABASE porcitech_db RENAME TO porcitech_db_anterior_<fecha>;
   ALTER DATABASE porcitech_restaurada_<fecha> RENAME TO porcitech_db;
   ```
4. Si hubo calibración en el respaldo (va al volumen, O2):
   `docker cp respaldos/porcitech_db_<UTC>.calibracion_camara.json porcitech-api:/app/calibracion/calibracion_camara.json`
5. Arrancar la API: `docker compose -f docker-compose.prod.yml start api` y revisar
   `docker compose -f docker-compose.prod.yml logs -f api`.
   **Ojo:** al arrancar, `scripts/init_db.py` vuelve a ejecutar `init.sql` sobre la base.
   Desde S0 (Ola 1) la semilla de `usuarios` usa `ON CONFLICT DO NOTHING`: no modifica
   usuarios existentes (contraseña, nombre ni correo). Tras el primer despliegue con S0,
   cambiar la contraseña de `admin@sigep.com` en producción y confirmar con
   `inventario_tokens.sh` que ninguna cuenta conserva un hash de semilla.
6. Conservar `porcitech_db_anterior_<fecha>` hasta confirmar que todo funciona; después,
   `dropdb`.

## Despliegue de la Ola 2 (migración de `registro_pesos`)

La migración va dentro de `scripts/init.sql`, que `scripts/init_db.py` ejecuta en cada arranque
de `porcitech-api` **antes** de levantar uvicorn: si falla, el contenedor se detiene sin servir
peticiones. Es una migración *expand* (solo agrega) e idempotente:

- 9 columnas nulables en `registro_pesos` (`metodo_calibracion`, `algoritmo_peso`,
  `fuente_captura`, `angulo_vista`, `inclinacion_deg`, `incertidumbre_kg`, `version_modelo`,
  `id_pesaje_bascula`, `metadatos_captura`) con `ADD COLUMN IF NOT EXISTS`, sin `DEFAULT`: es un
  cambio solo de metadatos, no reescribe *chunks*; más el índice parcial
  `idx_registro_pesos_pesaje_bascula`.
- `UPDATE registro_pesos SET metodo = 'vision_ai' WHERE metodo = 'ia_vision'` (el valor sale del
  enum en la Ola 5).
- Tabla `registro_pesos_idempotencia` (PK `id_local`), creada y rellenada **solo si no existe**.
  Si hay `id_local` repetidos se indexa el pesaje más antiguo. El `NOTICE` con el número de
  duplicados **no aparece en los logs** (asyncpg no los imprime): por eso se cuenta antes.

La API anterior sigue funcionando sobre la base migrada (ignora las columnas nuevas), así que el
orden es: respaldo → desplegar → verificar.

### 1. Antes de desplegar

```bash
porcitech-backend/deploy/respaldo_bd.sh          # obligatorio: único camino de vuelta para los datos
docker exec -i porcitech-db psql -X -U postgres -d porcitech_db <<'SQL'
SELECT count(*) AS pesajes,
       count(*) FILTER (WHERE metodo = 'ia_vision') AS ia_vision,
       count(id_local) AS con_id_local,
       count(id_local) - count(DISTINCT id_local) AS id_local_repetidos
FROM registro_pesos;
SELECT count(*) AS animales_peso_desfasado
FROM animales a
JOIN LATERAL (SELECT peso_kg FROM registro_pesos r WHERE r.id_cerdo = a.id
              ORDER BY tiempo DESC, created_at DESC LIMIT 1) u ON true
WHERE a.deleted_at IS NULL AND a.peso_actual_kg IS DISTINCT FROM round(u.peso_kg::numeric, 2);
SQL
```

Anotar los números. `id_local_repetidos > 0` no impide desplegar (se conserva el más antiguo),
pero conviene revisar esos pesajes después. `animales_peso_desfasado` son animales cuyo
`peso_actual_kg` no coincide con su pesaje más reciente (A-11): la API nueva lo corrige en el
siguiente pesaje o borrado de cada animal (ver paso 4 para hacerlo de una vez).

`ZONA_HORARIA_GRANJA` vale `America/Bogota` por defecto; solo hay que agregarla al
`environment:` del servicio `api` en los compose si la granja está en otra zona.

### 2. Desplegar

```bash
docker compose -f docker-compose.prod.yml up -d --build api
docker compose -f docker-compose.prod.yml logs --tail 80 api   # "[✓] Inicialización completada exitosamente"
docker exec porcitech-api curl -s http://127.0.0.1:8000/health
```

Si los logs muestran `[-] Error al ejecutar DDL`, la API no arrancó. Revisar el error y el
estado con las consultas del paso 3 antes de reintentar; como todo el script es idempotente,
tras corregir la causa el siguiente arranque completa lo que faltara. Si hay que servir ya,
volver a la imagen anterior (paso 5).

### 3. Verificar

```bash
docker exec -i porcitech-db psql -X -U postgres -d porcitech_db <<'SQL'
SELECT count(*) AS columnas_d2 FROM information_schema.columns
 WHERE table_name = 'registro_pesos' AND column_name IN ('metodo_calibracion','algoritmo_peso',
   'fuente_captura','angulo_vista','inclinacion_deg','incertidumbre_kg','version_modelo',
   'id_pesaje_bascula','metadatos_captura');                                  -- 9
SELECT count(*) FILTER (WHERE metodo = 'ia_vision') AS ia_vision FROM registro_pesos;  -- 0
SELECT (SELECT count(*) FROM registro_pesos_idempotencia) AS indexados,
       (SELECT count(DISTINCT id_local) FROM registro_pesos) AS id_local_distintos;      -- iguales recién migrado
SQL
```

Con una sesión válida (por ejemplo, desde el navegador o con un token de `/auth/login`):

```bash
curl -s -H "Authorization: Bearer <token>" https://<dominio>/api/v1/pesajes/limites
# {"peso_min_kg":0.5,"peso_max_kg":500.0,"margen_futuro_captura_min":10,"zona_horaria_granja":"America/Bogota"}
```

Prueba funcional mínima: registrar un pesaje manual de un animal de prueba y comprobar que su
`peso_actual_kg` es el del pesaje más reciente por fecha; borrarlo y comprobar que vuelve al
anterior. Vigilar en los logs los avisos `Fecha sin zona horaria` y `corral_id enviado …
distinto`: indican qué cliente sigue enviando fechas sin zona o un corral desactualizado
(se corrige en la Ola 4).

### 4. (Opcional) Sincronizar `peso_actual_kg` existente

Solo si el paso 1 mostró animales desfasados y se quiere corregirlos ya. No toca a los animales
sin pesajes (conservan el peso inicial de su ficha):

```bash
docker exec -i porcitech-db psql -X -U postgres -d porcitech_db <<'SQL'
BEGIN;
UPDATE animales a SET peso_actual_kg = round(u.peso_kg::numeric, 2), updated_at = now()
FROM (SELECT DISTINCT ON (id_cerdo) id_cerdo, peso_kg FROM registro_pesos
      ORDER BY id_cerdo, tiempo DESC, created_at DESC) u
WHERE u.id_cerdo = a.id AND a.deleted_at IS NULL
  AND a.peso_actual_kg IS DISTINCT FROM round(u.peso_kg::numeric, 2);
-- Revisar el número de filas; COMMIT si coincide con el conteo del paso 1, si no ROLLBACK.
COMMIT;
SQL
```

### 5. Volver atrás

La migración no se deshace: la imagen anterior funciona con las columnas y la tabla nuevas.
Basta con desplegar la imagen o el commit anterior de `porcitech-api`. Dos efectos a tener en
cuenta mientras corra la versión anterior:

- No escribe en `registro_pesos_idempotencia`. Al volver a la Ola 2, completar la tabla con los
  `id_local` nuevos:

  ```sql
  INSERT INTO registro_pesos_idempotencia (id_local, id_registro, tiempo, id_cerdo, created_at)
  SELECT DISTINCT ON (id_local) id_local, id_registro, tiempo, id_cerdo, created_at
  FROM registro_pesos WHERE id_local IS NOT NULL
  ORDER BY id_local, created_at, tiempo
  ON CONFLICT (id_local) DO NOTHING;
  ```
- Vuelve a fijar `peso_actual_kg` con el último pesaje recibido y deja `0` al borrar el único
  pesaje; el paso 4 lo corrige después.

Restaurar el respaldo solo si se perdieron datos, siguiendo "Reemplazar producción por una base
restaurada".

## Despliegue de la Ola 3 (visión: escala, escena y cámara fija)

La Ola 3 no migra la base: cambia cómo se estima el peso por visión. Los pesajes `ia_vision`
anteriores al despliegue **no son comparables** con los nuevos (ver "Historial" más abajo).

### Qué verán los usuarios

Las fotos o capturas que antes daban un peso dudoso ahora reciben un `422` con
`{"detail", "codigo", "motivo_rechazo"}`. `detail` es el mensaje para el operario; web y móvil
ya lo muestran.

| `motivo_rechazo` | Cuándo | Qué hacer |
|---|---|---|
| `vista_no_cenital` | El cliente envía `angulo_vista=lateral`/`oblicuo` (selector del móvil). `auto`, `superior` o sin valor se toman como cenital. | Fotografiar desde arriba y elegir "Cenital"/"Auto". |
| `sin_deteccion` | YOLO no ve ningún cerdo (`conf` 0,45, sin reintento a 0,22). | Encuadrar el cerdo completo, con luz. |
| `area_insuficiente` | La silueta detectada es demasiado pequeña. | Acercar la cámara. |
| `cerdo_en_borde` | El cerdo central queda a ≤ 6 px del borde. Se valida siempre: `validar_bordes` se ignora. | Encuadrarlo completo. |
| `multiples_cerdos` | Otro cerdo ocupa > 30 % del área del cerdo central. | Dejar un solo cerdo en la zona de pesaje. |
| `cerdos_en_contacto` | Otro animal está a ≤ 3 px del cerdo central (se tocan). | Separarlos. |
| `canal_termico` | Captura en el canal 2 de la Dahua (térmico), o `DAHUA_RTSP_URL` con `channel=2`. | Capturar con el canal 1 (óptico). |
| `marcador_no_detectado` | El cliente pidió `marcador_requerido=true` y no se vio el ArUco. | Marcador completo, plano, enfocado. |
| `escala_no_determinable` | Solo con `VISION_REQUIERE_ESCALA_MEDIDA=true`: no hay ArUco ni calibración aplicable. | Ver la flag. |

Otros cambios visibles:

- El HUD en vivo usa la misma función que la captura: el peso que muestra es el que se guarda,
  y si la captura se rechazaría, el HUD no muestra peso sino el motivo.
- Capturar ya no reinicia el stream en vivo de los demás clientes. Si se pide otro
  canal/subtipo, la API abre una conexión RTSP puntual.
- XGBoost está apagado: todo peso sale de Huxley y la respuesta trae `advertencia`
  ("no calibrada contra báscula").

Hasta la Ola 4 (V4-WEB), la web envía siempre `pixels_per_cm`, así que sus capturas Dahua
quedan como `manual_parametro`. En el móvil, el selector conserva las opciones "Lateral" y
"3/4 Oblicuo" (V6-MOV), que ahora dan 422.

### Flags (todas apagadas en todos los entornos)

| Variable | Valor | Efecto |
|---|---|---|
| `VISION_REQUIERE_ESCALA_MEDIDA` | `false` | En `true`, sin ArUco en la escena ni calibración aplicable de la cámara fija no hay peso (`escala_no_determinable`). También rechaza el `pixels_per_cm` manual. Se enciende en la Ola 5, cuando web y móvil envíen el marcador. |
| `VISION_XGBOOST_HABILITADO` | `false` | En `true`, carga `weights/modelo_peso_xgboost.json`. Ese modelo está entrenado con datos sintéticos de Huxley: no encender sin un modelo validado contra báscula. |
| `CAMARA_FIJA_ID` | `dahua_principal` | Cámara dueña de la calibración guardada. Las fotos subidas a `/vision` nunca usan esa calibración. |

### 1. Desplegar y verificar

```bash
docker compose -f docker-compose.prod.yml up -d --build api
docker exec porcitech-api curl -s http://127.0.0.1:8000/health
# ... "xgboost_loaded": false, "xgboost_estado": "desactivado", "aruco_calibration_loaded": true
```

### 2. Regenerar la calibración desde la cámara (stream principal)

La calibración solo se aplica a fotogramas con la misma relación de aspecto que el de
calibración (±1 %). La calibración heredada (6.6 px/cm base 1280, 1280×720, sin `camara_id`)
se asigna a la cámara fija y sigue aplicándose a 1920×1080 mientras no se regenere. Aun así,
se midió con otra ruta y otra resolución, así que hay que repetirla:

1. Colocar el marcador ArUco (`ARUCO_MARKER_SIZE_CM`, 10 cm por defecto) plano, completo y
   sin reflejos, en el centro de la zona de pesaje y en el plano donde se para el cerdo.
2. Con una sesión de administrador:

   ```bash
   curl -s -X POST -H "Authorization: Bearer <token-admin>" \
     -F desde_camara=true -F tamano_marcador_cm=10 \
     https://<dominio>/api/v1/pesajes/calibrar-aruco | head -c 600
   ```

   Con `desde_camara=true` la API toma el fotograma del **stream principal óptico**
   (canal 1, `subtype=0`), aunque el visor en vivo esté en el substream o en el térmico, y no
   reinicia el stream.
3. Comprobar en la respuesta (y después en `GET /api/v1/pesajes/calibracion`):
   - `resolucion_captura`: `1920x1080`, o la del stream principal;
   - `origen`: `camara`;
   - `camara_id`: `dahua_principal`.

**No calibrar desde el substream** (`subtype=1`, 704×576, relación 1,22) ni con una foto del
móvil:

- Las capturas salen del stream principal (16:9, relación 1,78). Una calibración del substream
  no tendría su aspecto y la API la descartaría, cayendo a `fabrica_cenital`.
- Además, el substream escala el sensor 16:9 a 4:3 con píxeles no cuadrados: la escala
  horizontal y la vertical difieren, y el área en cm² saldría mal aunque el aspecto coincidiera.
- Una foto subida con otro aspecto se rechaza con `calibracion_aspecto_incompatible`.

Recalibrar cada vez que se mueva la cámara, cambie el zoom o cambie la resolución del stream
principal.

### Historial

Los pesajes `ia_vision` anteriores al despliegue no son comparables con los nuevos:

- usaban los factores de vista 0,84/0,72 y la autoclasificación lateral/oblicua;
- XGBoost sintético;
- otra conversión de escala para fotos que no eran de 1280 px de ancho;
- otro cerdo cuando había varios.

Anotar la fecha y hora del despliegue y avisar a los usuarios. Para separar los dos periodos:

- columna `tiempo`;
- `version_modelo`: `yolo-…+huxley` frente a `yolo-…+xgb-…` (la XGBoost ya no aparece);
- `angulo_vista`: desde la Ola 3, siempre `cenital`.

No mezclarlos en curvas de crecimiento ni en promedios.

### 3. Volver atrás

Desplegar la imagen o el commit anterior de `porcitech-api`. No hay cambios en la base. El
JSON de calibración nuevo conserva los campos de antes (`pixels_per_cm_base1280`,
`resolucion_calibracion`, …) y añade `camara_id`, `operador` y `origen`. La versión anterior
vuelve a aplicar la calibración a todas las fuentes y a usar XGBoost si encuentra el archivo.

## Despliegue de la Ola 5 (contracción de pesajes)

Producción tiene tres usuarios y alrededor de 65 pesajes históricos. Completar la
adopción de los clientes de la Ola 4, el drenado de las colas v1 y la
recalibración de la Dahua antes de poner en marcha la API de la Ola 5.

### Antes de la ventana de mantenimiento

1. **Desplegar Web y distribuir el APK de la Ola 4.** Construir la Web desde la
   versión aprobada de la Ola 4 y desplegarla con
   `docker compose -f docker-compose.prod.yml up -d --no-deps --build frontend`.
   Instalar el APK de esa versión y comprobar el inicio de sesión con los tres
   usuarios. Conservar el APK que creó la cola de cada dispositivo hasta confirmar
   la sincronización.
2. **Drenar las colas offline v1 con la API anterior.** Conectar cada dispositivo y
   sincronizar. Revisar pendientes, reintentos y errores de la migración v1→v2.
   Contrastar en el servidor los pesajes sincronizados y sus `id_local`. Resolver
   errores antes de seguir y conservar el respaldo local v1 hasta confirmar la
   conciliación. Registrar versión instalada y saldo de pendientes por usuario.
3. **Recalibrar la Dahua.** En el canal óptico 1, stream principal (`subtype=0`),
   confirmar **1920×1080**. Colocar el ArUco plano, visible y medido en el piso
   de la zona de pesaje. En la Web, un administrador usa «Calibrar desde cámara»
   (`POST /api/v1/pesajes/calibrar-aruco`, `desde_camara=true` y
   `tamano_marcador_cm` real). Confirmar `resolucion_captura=1920x1080`,
   `camara_id=dahua_principal` y `origen=camara`. Confirmar en
   `GET /api/v1/pesajes/calibracion` que la calibración quedó guardada y hacer
   una captura de prueba en el mismo stream.

### Ventana y cambio de versión

4. **Congelar escrituras y respaldar.** Avisar a los tres usuarios de la hora de
   corte y registrar la versión de Web y API, las variables de despliegue y el
   conteo inicial. Desde la raíz de la VM, conservar la imagen anterior y copiar
   la calibración mientras la API sigue activa. Guardar estos archivos con
   acceso restringido.

   ```bash
   docker image tag "$(docker inspect --format '{{.Image}}' porcitech-api)" porcitech-api:pre-ola5
   umask 077
   mkdir -p respaldos
   docker cp porcitech-api:/app/calibracion/calibracion_camara.json respaldos/pre-ola5.calibracion_camara.json
   chmod 600 respaldos/pre-ola5.calibracion_camara.json
   docker compose -f docker-compose.prod.yml stop api
   porcitech-backend/deploy/respaldo_bd.sh
   ```

   El script hace `pg_dump -Fc` y verifica el catálogo con `pg_restore --list`.
   Anotar la ruta del `.dump`, copiar fuera de la VM el respaldo con su checksum
   y metadatos, y verificar el SHA-256. Con la API detenida, comparar el total y
   el desglose por método con el inventario previo.

   ```sql
   SELECT metodo::text, count(*) FROM registro_pesos GROUP BY 1 ORDER BY 1;
   SELECT count(*) FROM registro_pesos_idempotencia WHERE anulado_en IS NOT NULL;
   ```

5. **Desplegar la Ola 5.** Usar la revisión aprobada del backend. En
   `docker-compose.prod.yml`, añadir estas entradas al entorno del servicio `api`
   y revisar que el `.env` de la VM tenga los valores efectivos del corte.

   ```yaml
   environment:
     - VISION_REQUIERE_ESCALA_MEDIDA=${VISION_REQUIERE_ESCALA_MEDIDA:-true}
     - WEB_PESAJE_FOTO_HABILITADO=${WEB_PESAJE_FOTO_HABILITADO:-false}
     - MOVIL_PESAJE_IA_PERSISTIR=${MOVIL_PESAJE_IA_PERSISTIR:-false}
     - ZONA_HORARIA_GRANJA=${ZONA_HORARIA_GRANJA:-America/Bogota}
   ```

   ```bash
   docker compose -f docker-compose.prod.yml up -d --no-deps --build api
   docker compose -f docker-compose.prod.yml logs --tail=100 api
   docker exec porcitech-api curl -fsS http://127.0.0.1:8000/health
   ```

   `scripts/init_db.py` aplica `scripts/init.sql` al arrancar la API. La
   operación toma un bloqueo exclusivo y convierte los registros
   `ia_vision` a `vision_ai` al sustituir el tipo. La comprobación evita repetir
   la sustitución en arranques posteriores.

6. **Verificar antes de reabrir a los usuarios.** Confirmar una API saludable,
   la calibración cargada y el contrato con una sesión autorizada.

   - `SELECT enum_range(NULL::metodo_pesaje_enum);` devuelve
     `{manual,vision_ai,bascula_digital}`. Repetir los conteos del paso 4.
     `vision_ai` debe sumar sus filas anteriores y las de `ia_vision`.
   - `GET /api/v1/pesajes/limites` devuelve ambas flags de persistencia en
     `false` y la zona configurada. Una foto con ArUco funciona con
     `persistir=false`. Guardar una foto nueva por Web o móvil devuelve
     `422 persistencia_ia_deshabilitada`. Confirmar que la Dahua puede estimar
     con la calibración y que HUD y captura coinciden en el mismo fotograma.
   - Probar un pesaje manual con `Z` u offset y una fecha sin zona
     (`422 fecha_sin_zona_horaria`). Una captura nueva sin escala medida devuelve
     `422 escala_no_determinable`.
   - Verificar que el dashboard representa la ausencia de pesos o GMD con
     `null` en la API. Registrar quién verificó el corte y cuándo se reanudó el uso.

### Reversión desde el respaldo anterior al corte

1. Detener la API con
   `docker compose -f docker-compose.prod.yml stop api`. Conservar la BD posterior
   al corte y registrar las operaciones que se aceptaron después del respaldo.
2. Restaurar el `.dump` del paso 4 con
   `porcitech-backend/deploy/restaurar_bd.sh <ruta-del-dump> --base porcitech_pre_ola5`.
   El script verifica el respaldo, prepara TimescaleDB y restaura en la base nueva.
   Comparar conteos y revisar el enum anterior antes de cambiar de base.
3. Hacer el intercambio de bases descrito en el paso 3 de «Reemplazar producción
   por una base restaurada». Usar `porcitech_pre_ola5` como base restaurada y
   conservar la base de la Ola 5 bajo el nombre de la copia anterior. Recuperar
   la configuración previa y copiar `pre-ola5.calibracion_camara.json` al volumen.
4. Arrancar la imagen `porcitech-api:pre-ola5` contra la base restaurada.
   En un archivo Compose auxiliar, fijar `services.api.image: porcitech-api:pre-ola5`
   y arrancar con ambos archivos
   (`docker compose -f docker-compose.prod.yml -f <archivo-auxiliar> up -d --no-build --no-deps api`).
   Comprobar salud, acceso, pesaje manual y captura Dahua. Conciliar las
   operaciones posteriores al respaldo con la copia retenida antes de reabrir.

## Inventario de tokens y credenciales

```bash
porcitech-backend/deploy/inventario_tokens.sh > inventario_$(date -u +%Y%m%d).md
porcitech-backend/deploy/inventario_tokens.sh --minutos 60
```

Solo lectura. **No imprime secretos ni hashes**: compara dentro de los contenedores y
reporta "ejemplo del repositorio", "propia" o "vacía". Contenido:

1. Vigencia efectiva de los tokens de sesión y de recuperación.
2. Logins exitosos y fallidos, pedidos de recuperación y restablecimientos en la ventana
   (por defecto, la vigencia del token de sesión), contados en `docker logs`. Es una
   estimación: los logs empiezan en el último arranque del contenedor y la IP es la de Caddy.
3. Usuarios activos por rol (los únicos cuyo token sigue siendo aceptado) y cuentas que
   conservan un hash de contraseña publicado en `scripts/init.sql`.
4. Estado de `SECRET_KEY` (y si tiene ≥32 caracteres), contraseña de `DATABASE_URL`,
   `POSTGRES_PASSWORD`, credenciales de la cámara y `SMTP_PASSWORD`.
5. Lista de revisión manual de lo que está fuera de los contenedores.

Ejecutarlo **antes de desplegar S2 o de rotar `SECRET_KEY` (S8)**: ambos invalidan todos los
tokens vigentes, y el informe dice a quién avisar y cuánta actividad hay en la ventana.
