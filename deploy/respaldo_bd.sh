#!/usr/bin/env bash
# Respaldo lógico de PostgreSQL + TimescaleDB del contenedor de PorciTech.
#
#   deploy/respaldo_bd.sh [--destino DIR] [--retener-dias N]
#
# Genera en DIR (por defecto ./respaldos):
#   porcitech_db_<UTC>.dump                      pg_dump -Fc, verificado con pg_restore --list
#   porcitech_db_<UTC>.dump.sha256
#   porcitech_db_<UTC>.txt                       metadatos (versiones, conteos por tabla)
#   porcitech_db_<UTC>.calibracion_camara.json   si existe en el contenedor de la API
#                                                (CAMERA_CALIBRATION_PATH o weights/)
#
# El respaldo contiene hashes de contraseñas: se crea con permisos 600.
# Contenedores: CONTENEDOR_BD (porcitech-db) y CONTENEDOR_API (porcitech-api).
# Detalles y restauración: deploy/OPERACION.md
set -euo pipefail

CONTENEDOR_BD="${CONTENEDOR_BD:-porcitech-db}"
CONTENEDOR_API="${CONTENEDOR_API:-porcitech-api}"
DESTINO="respaldos"
RETENER_DIAS=""

uso() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
error() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --destino) DESTINO="${2:?falta DIR}"; shift 2 ;;
        --retener-dias) RETENER_DIAS="${2:?falta N}"; shift 2 ;;
        -h|--help) uso 0 ;;
        *) echo "Opción desconocida: $1" >&2; uso 2 ;;
    esac
done
if [ -n "$RETENER_DIAS" ] && ! [[ "$RETENER_DIAS" =~ ^[1-9][0-9]*$ ]]; then
    error "--retener-dias debe ser un entero ≥1"
fi

corriendo() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = "true" ]; }
corriendo "$CONTENEDOR_BD" || error "el contenedor '$CONTENEDOR_BD' no está en ejecución"

PGUSUARIO="$(docker exec "$CONTENEDOR_BD" printenv POSTGRES_USER 2>/dev/null || echo postgres)"
PGBASE="$(docker exec "$CONTENEDOR_BD" printenv POSTGRES_DB 2>/dev/null || echo porcitech_db)"
sql() { docker exec -i "$CONTENEDOR_BD" psql -X -q -v ON_ERROR_STOP=1 -At -U "$PGUSUARIO" -d "$PGBASE" -c "$1"; }

umask 077
mkdir -p "$DESTINO"
SELLO="$(date -u +%Y%m%dT%H%M%SZ)"
BASE="$DESTINO/porcitech_db_$SELLO"
PARCIAL="$BASE.dump.parcial"
trap 'rm -f "$PARCIAL"' EXIT

echo "[*] pg_dump de '$PGBASE' en '$CONTENEDOR_BD' → $BASE.dump"
# TimescaleDB emite avisos de "circular foreign-key constraints" en sus tablas
# internas: son esperados y no afectan la restauración con pre/post_restore.
docker exec "$CONTENEDOR_BD" pg_dump -U "$PGUSUARIO" -d "$PGBASE" -Fc > "$PARCIAL"
[ -s "$PARCIAL" ] || error "pg_dump generó un archivo vacío"

echo "[*] Verificando el archivo con pg_restore --list"
OBJETOS="$(docker exec -i "$CONTENEDOR_BD" pg_restore --list < "$PARCIAL" | grep -vc '^;')" \
    || error "pg_restore no pudo leer el respaldo"
mv "$PARCIAL" "$BASE.dump"
( cd "$DESTINO" && sha256sum "$(basename "$BASE.dump")" > "$(basename "$BASE.dump").sha256" )

echo "[*] Escribiendo metadatos"
CONTEO_SQL="SELECT table_name || '=' || (xpath('/row/c/text()', query_to_xml(
    format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text
  FROM information_schema.tables
  WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
  ORDER BY table_name"
{
    echo "fecha_utc=$SELLO"
    echo "archivo=$(basename "$BASE.dump")"
    echo "sha256=$(cut -d' ' -f1 "$BASE.dump.sha256")"
    echo "bytes=$(wc -c < "$BASE.dump" | tr -d ' ')"
    echo "objetos_pg_restore=$OBJETOS"
    echo "contenedor=$CONTENEDOR_BD"
    echo "imagen=$(docker inspect -f '{{.Config.Image}}' "$CONTENEDOR_BD")"
    echo "imagen_id=$(docker inspect -f '{{.Image}}' "$CONTENEDOR_BD")"
    echo "base=$PGBASE"
    echo "usuario=$PGUSUARIO"
    echo "postgres_version=$(sql 'SHOW server_version')"
    echo "timescaledb_version=$(sql "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")"
    sql "$CONTEO_SQL" | sed 's/^/conteo./'
} > "$BASE.txt"

# Calibración de la cámara (O2): primero la ruta configurada en el contenedor
# (CAMERA_CALIBRATION_PATH, volumen porcitech_calibracion) y, si no existe, la copia de
# weights/ (despliegues anteriores a O2 o volumen aún vacío).
CALIBRACION_COPIADA=""
if corriendo "$CONTENEDOR_API"; then
    RUTA_CONFIGURADA="$(docker exec "$CONTENEDOR_API" sh -c \
        'p="${CAMERA_CALIBRATION_PATH:-weights/calibracion_camara.json}"; case "$p" in /*) echo "$p";; *) echo "/app/$p";; esac' \
        2>/dev/null || true)"
    for RUTA_CALIBRACION in "$RUTA_CONFIGURADA" /app/weights/calibracion_camara.json; do
        [ -n "$RUTA_CALIBRACION" ] || continue
        if docker exec "$CONTENEDOR_API" test -f "$RUTA_CALIBRACION" 2>/dev/null; then
            docker cp "$CONTENEDOR_API:$RUTA_CALIBRACION" "$BASE.calibracion_camara.json" >/dev/null
            chmod 600 "$BASE.calibracion_camara.json"
            echo "[*] Copiada la calibración de la cámara ($RUTA_CALIBRACION)"
            CALIBRACION_COPIADA=1
            break
        fi
    done
fi
if [ -z "$CALIBRACION_COPIADA" ]; then
    echo "[!] Sin calibracion_camara.json en '$CONTENEDOR_API' (contenedor detenido o sin calibrar)"
fi

if [ -n "$RETENER_DIAS" ]; then
    echo "[*] Eliminando respaldos con más de $RETENER_DIAS días en $DESTINO"
    find "$DESTINO" -maxdepth 1 -type f -name 'porcitech_db_*' -mtime "+$((RETENER_DIAS - 1))" \
        ! -name "porcitech_db_${SELLO}*" -print -delete
fi

echo "[OK] Respaldo completo: $BASE.dump ($(du -h "$BASE.dump" | cut -f1), $OBJETOS objetos)"
echo "     Cópielo fuera de la VM (ver deploy/OPERACION.md)."
