#!/usr/bin/env bash
# Restaura un respaldo de respaldo_bd.sh en una base NUEVA del mismo contenedor.
#
#   deploy/restaurar_bd.sh respaldos/porcitech_db_<UTC>.dump [--base NOMBRE]
#
# Nunca sobrescribe la base de producción (POSTGRES_DB del contenedor) ni una base
# existente. Exige la misma versión de TimescaleDB que el respaldo y, al final,
# compara los conteos por tabla con los metadatos (.txt).
# Reemplazar producción por la base restaurada es un procedimiento manual:
# deploy/OPERACION.md.
set -euo pipefail

CONTENEDOR_BD="${CONTENEDOR_BD:-porcitech-db}"
ARCHIVO=""
NUEVA="porcitech_restaurada_$(date -u +%Y%m%d%H%M%S)"

uso() { sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
error() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --base) NUEVA="${2:?falta NOMBRE}"; shift 2 ;;
        -h|--help) uso 0 ;;
        -*) echo "Opción desconocida: $1" >&2; uso 2 ;;
        *) [ -z "$ARCHIVO" ] || uso 2; ARCHIVO="$1"; shift ;;
    esac
done
[ -n "$ARCHIVO" ] || uso 2
[ -f "$ARCHIVO" ] || error "no existe $ARCHIVO"
[[ "$NUEVA" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] || error "nombre de base inválido: $NUEVA (minúsculas, dígitos y _)"
METADATOS="${ARCHIVO%.dump}.txt"
[ -f "$METADATOS" ] || error "faltan los metadatos $METADATOS (versión de TimescaleDB y conteos)"

[ "$(docker inspect -f '{{.State.Running}}' "$CONTENEDOR_BD" 2>/dev/null)" = "true" ] \
    || error "el contenedor '$CONTENEDOR_BD' no está en ejecución"
PGUSUARIO="$(docker exec "$CONTENEDOR_BD" printenv POSTGRES_USER 2>/dev/null || echo postgres)"
PGBASE="$(docker exec "$CONTENEDOR_BD" printenv POSTGRES_DB 2>/dev/null || echo porcitech_db)"
sql() { local base="$1"; shift; docker exec -i "$CONTENEDOR_BD" psql -X -q -v ON_ERROR_STOP=1 -At -U "$PGUSUARIO" -d "$base" -c "$1"; }

[ "$NUEVA" != "$PGBASE" ] || error "'$NUEVA' es la base de producción; este script solo restaura en una base nueva"
[ "$NUEVA" != "postgres" ] && [[ "$NUEVA" != template* ]] || error "'$NUEVA' es una base del sistema"
[ -z "$(sql postgres "SELECT 1 FROM pg_database WHERE datname = '$NUEVA'")" ] \
    || error "la base '$NUEVA' ya existe; elija otro nombre con --base"

if [ -f "$ARCHIVO.sha256" ]; then
    echo "[*] Verificando sha256"
    ( cd "$(dirname "$ARCHIVO")" && sha256sum -c --quiet "$(basename "$ARCHIVO").sha256" ) \
        || error "el sha256 no coincide: archivo dañado o modificado"
else
    echo "[!] Sin $ARCHIVO.sha256: no se verifica la integridad"
fi

VERSION_TS="$(sed -n 's/^timescaledb_version=//p' "$METADATOS")"
[ -n "$VERSION_TS" ] || error "los metadatos no indican timescaledb_version"
[ -n "$(sql postgres "SELECT 1 FROM pg_available_extension_versions
        WHERE name = 'timescaledb' AND version = '$VERSION_TS'")" ] \
    || error "la imagen de '$CONTENEDOR_BD' no trae TimescaleDB $VERSION_TS (la del respaldo). Use una imagen
       timescale/timescaledb con esa versión; ver deploy/OPERACION.md"

echo "[*] Creando la base '$NUEVA' con TimescaleDB $VERSION_TS"
# template0: template1 de la imagen ya trae timescaledb y su versión debe ser la del respaldo.
sql postgres "CREATE DATABASE \"$NUEVA\" TEMPLATE template0"
TERMINADO=0
trap '[ "$TERMINADO" = 1 ] || { echo "ERROR: la base '"'"'$NUEVA'"'"' quedó incompleta o sin verificar; elimínela con:" >&2;
      echo "  docker exec $CONTENEDOR_BD dropdb -U $PGUSUARIO $NUEVA" >&2; }' EXIT
sql "$NUEVA" "CREATE EXTENSION timescaledb VERSION '$VERSION_TS'"
sql "$NUEVA" "SELECT timescaledb_pre_restore()" >/dev/null

echo "[*] pg_restore (puede tardar)"
docker exec -i "$CONTENEDOR_BD" pg_restore -U "$PGUSUARIO" -d "$NUEVA" --exit-on-error < "$ARCHIVO"
sql "$NUEVA" "SELECT timescaledb_post_restore()" >/dev/null

echo "[*] Comparando conteos con $METADATOS"
CONTEO_SQL="SELECT table_name || '=' || (xpath('/row/c/text()', query_to_xml(
    format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text
  FROM information_schema.tables
  WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
  ORDER BY table_name"
ESPERADO="$(sed -n 's/^conteo\.//p' "$METADATOS")"
OBTENIDO="$(sql "$NUEVA" "$CONTEO_SQL")"
if [ "$ESPERADO" != "$OBTENIDO" ]; then
    echo "ERROR: los conteos no coinciden (izquierda: respaldo, derecha: restaurada):" >&2
    diff <(echo "$ESPERADO") <(echo "$OBTENIDO") >&2 || true
    exit 1
fi
TERMINADO=1

echo "[OK] '$NUEVA' restaurada: $(echo "$OBTENIDO" | wc -l | tr -d ' ') tablas con los mismos conteos que el respaldo."
echo "     Producción ('$PGBASE') no se modificó. Para reemplazarla: deploy/OPERACION.md"
