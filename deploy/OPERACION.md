# Operación: respaldos, calibración de la cámara e inventario de tokens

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
