#!/usr/bin/env bash
# Inventario de tokens y credenciales activos (solo lectura; informe Markdown en stdout).
#
#   deploy/inventario_tokens.sh [--minutos N] > inventario_<fecha>.md
#
# Los JWT no se guardan en la base: no se pueden listar uno por uno. El informe da
# su vigencia efectiva, los logins y pedidos de recuperación en los logs de la
# ventana (por defecto ACCESS_TOKEN_EXPIRE_MINUTES), los usuarios que pueden tener
# un token válido y el estado de las credenciales: "ejemplo del repositorio",
# "propia" o "vacía". NUNCA imprime un secreto ni un hash.
# Contenedores: CONTENEDOR_BD (porcitech-db) y CONTENEDOR_API (porcitech-api).
set -euo pipefail

CONTENEDOR_BD="${CONTENEDOR_BD:-porcitech-db}"
CONTENEDOR_API="${CONTENEDOR_API:-porcitech-api}"
INIT_SQL="$(cd "$(dirname "$0")/.." && pwd)/scripts/init.sql"
MINUTOS=""

uso() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }
while [ $# -gt 0 ]; do
    case "$1" in
        --minutos) MINUTOS="${2:?falta N}"; shift 2 ;;
        -h|--help) uso 0 ;;
        *) echo "Opción desconocida: $1" >&2; uso 2 ;;
    esac
done
if [ -n "$MINUTOS" ] && ! [[ "$MINUTOS" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR: --minutos debe ser un entero ≥1" >&2; exit 2
fi

corriendo() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = "true" ]; }
API_OK=false; BD_OK=false
corriendo "$CONTENEDOR_API" && API_OK=true
corriendo "$CONTENEDOR_BD" && BD_OK=true

# SHA-256 de los valores de ejemplo publicados en el repositorio (config.py, compose,
# .env.example). El script no contiene ningún valor en claro: cada contenedor calcula
# sha256(valor) y lo compara con esta lista. Un valor que coincide con cualquiera de
# ellos se reporta como "ejemplo del repositorio".
HASHES_EJEMPLO="be8b5b14c8b9b0db1b812d31cdb726d94fce9d33afe09af776fac9755896ea67"  # SECRET_KEY de desarrollo (config.py)
HASHES_EJEMPLO+=" a942b37ccfaf5a813b1432caa209a43b9d144e47ad0de1549c289c253e556cd5" # contraseña PostgreSQL de los compose
HASHES_EJEMPLO+=" 240be518fabd2724ddb6f04eeb1da5967448d7e831c08c8fa822809f74c720a9" # contraseña de fábrica de la cámara

# Clasifica las credenciales dentro del contenedor de la API. Solo salen claves y
# estados (ejemplo/propia/vacía) y números; los valores nunca salen del contenedor.
PY_API="$(cat <<'PY'
import hashlib
import logging
import os
from urllib.parse import urlsplit

logging.disable(logging.CRITICAL)
from app.core import config

s = config.settings
EJEMPLOS = set(os.environ.get("HASHES_EJEMPLO", "").split())


def estado(valor):
    if not valor:
        return "vacía"
    huella = hashlib.sha256(valor.encode("utf-8")).hexdigest()
    return "ejemplo del repositorio" if huella in EJEMPLOS else "propia"


def clave_url(url):
    return urlsplit(url or "").password or ""


largo = "sí" if len(s.SECRET_KEY or "") >= 32 else "no"
print("access_min=" + str(s.ACCESS_TOKEN_EXPIRE_MINUTES))
print("reset_min=" + str(s.PASSWORD_RESET_EXPIRE_MINUTES))
print("environment=" + s.ENVIRONMENT)
print("SECRET_KEY=" + estado(s.SECRET_KEY))
print("SECRET_KEY_largo_suficiente=" + largo)
print("DATABASE_URL (contraseña)=" + estado(clave_url(s.DATABASE_URL)))
print("DAHUA_CAMERA_PASSWORD=" + estado(s.DAHUA_CAMERA_PASSWORD))
print("DAHUA_RTSP_URL (contraseña)=" + estado(clave_url(s.DAHUA_RTSP_URL)))
print("SMTP_PASSWORD=" + estado(s.SMTP_PASSWORD))
PY
)"

API_DATOS=""
if $API_OK; then
    API_DATOS="$(docker exec -i -w /app -e HASHES_EJEMPLO="$HASHES_EJEMPLO" "$CONTENEDOR_API" python - <<<"$PY_API" 2>/dev/null || true)"
fi
dato() { sed -n "s/^$1=//p" <<<"$API_DATOS"; }

ACCESS_MIN="$(dato access_min)"
RESET_MIN="$(dato reset_min)"
VENTANA="${MINUTOS:-${ACCESS_MIN:-1440}}"

echo "# Inventario de tokens y credenciales — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo
echo "Contenedores: API \`$CONTENEDOR_API\` $($API_OK && echo "en ejecución" || echo "**no disponible**") · "\
"BD \`$CONTENEDOR_BD\` $($BD_OK && echo "en ejecución" || echo "**no disponible**")."

echo
echo "## 1. Vigencia de los tokens"
echo
if [ -n "$API_DATOS" ]; then
    echo "| Token | Vigencia | Notas |"
    echo "|---|---|---|"
    echo "| Sesión (login) | ${ACCESS_MIN} min | Sin revocación: vale hasta que expira o cambia \`SECRET_KEY\`. |"
    echo "| Recuperación de contraseña | ${RESET_MIN} min | Hoy también sirve como token de sesión (A-01, se corrige con S2). |"
    echo
    echo "\`ENVIRONMENT\` = \`$(dato environment)\`."
else
    echo "No disponible (la API no está en ejecución o no respondió)."
fi

echo
echo "## 2. Tokens emitidos en los últimos $VENTANA min (logs de \`$CONTENEDOR_API\`)"
echo
if $API_OK; then
    LOGS="$(docker logs --since "${VENTANA}m" "$CONTENEDOR_API" 2>&1 || true)"
    contar() { grep -cE "$1" <<<"$LOGS" || true; }
    INICIO="$(docker inspect -f '{{.State.StartedAt}}' "$CONTENEDOR_API")"
    echo "| Evento | Cantidad |"
    echo "|---|---|"
    echo "| Logins exitosos (\`POST /api/v1/auth/login\` 200) | $(contar '"POST /api/v1/auth/login[^"]*" 200') |"
    echo "| Logins fallidos (401) | $(contar '"POST /api/v1/auth/login[^"]*" 401') |"
    echo "| Pedidos de recuperación (\`/auth/forgot-password\`) | $(contar '"POST /api/v1/auth/forgot-password[^"]*"') |"
    echo "| Restablecimientos exitosos (\`/auth/reset-password\` 200) | $(contar '"POST /api/v1/auth/reset-password[^"]*" 200') |"
    echo
    echo "Limitaciones: los logs empiezan en el último arranque del contenedor (\`$INICIO\`); si fue"
    echo "hace menos de $VENTANA min, la cuenta es parcial. Uvicorn corre sin \`--proxy-headers\`, así"
    echo "que la IP registrada es la de Caddy. Cada login puede ser el mismo usuario varias veces."
else
    echo "No disponible."
fi

echo
echo "## 3. Usuarios que pueden tener un token válido"
echo
if $BD_OK; then
    PGUSUARIO="$(docker exec "$CONTENEDOR_BD" printenv POSTGRES_USER 2>/dev/null || echo postgres)"
    PGBASE="$(docker exec "$CONTENEDOR_BD" printenv POSTGRES_DB 2>/dev/null || echo porcitech_db)"
    sql() { docker exec -i "$CONTENEDOR_BD" psql -X -q -v ON_ERROR_STOP=1 -At -F '|' -U "$PGUSUARIO" -d "$PGBASE" "$@"; }

    echo "\`get_current_user\` rechaza usuarios inactivos o eliminados, así que solo cuentan los activos."
    echo
    echo "| Rol | Activos | Inactivos o eliminados |"
    echo "|---|---|---|"
    sql -c "SELECT rol, count(*) FILTER (WHERE activo AND deleted_at IS NULL),
                   count(*) FILTER (WHERE NOT activo OR deleted_at IS NOT NULL)
            FROM usuarios GROUP BY rol ORDER BY rol" | sed 's/|/ | /g; s/^/| /; s/$/ |/'

    echo
    echo "### Contraseñas de semilla de \`scripts/init.sql\`"
    echo
    if [ -f "$INIT_SQL" ]; then
        HASHES="$(grep -oE "\\\$2[aby]\\\$[0-9]{2}\\\$[./A-Za-z0-9]{53}" "$INIT_SQL" | sort -u | paste -sd, - || true)"
        if [ -n "$HASHES" ]; then
            SEMILLA="$(sql -v hashes="$HASHES" <<'SQL'
SELECT email, rol, CASE WHEN activo AND deleted_at IS NULL THEN 'activo' ELSE 'inactivo' END
FROM usuarios WHERE password_hash = ANY (string_to_array(:'hashes', ','))
ORDER BY email;
SQL
)"
            if [ -n "$SEMILLA" ]; then
                echo "**Atención:** estas cuentas conservan el hash de contraseña publicado en el repositorio:"
                echo
                echo "| Email | Rol | Estado |"
                echo "|---|---|---|"
                sed 's/|/ | /g; s/^/| /; s/$/ |/' <<<"$SEMILLA"
                echo
                echo "\`scripts/init_db.py\` vuelve a ejecutar \`init.sql\` en cada arranque de la API y su"
                echo "\`ON CONFLICT ... DO UPDATE SET password_hash\` restablece esa contraseña: cambiarla desde"
                echo "la aplicación no basta mientras eso no se corrija."
            else
                echo "Ningún usuario conserva un hash de contraseña de \`init.sql\`."
            fi
        else
            echo "\`init.sql\` no contiene hashes bcrypt."
        fi
    else
        echo "No se encontró \`$INIT_SQL\`; no se pudo comprobar."
    fi
else
    echo "No disponible."
fi

echo
echo "## 4. Credenciales (sin valores)"
echo
echo "| Credencial | Estado |"
echo "|---|---|"
if [ -n "$API_DATOS" ]; then
    for clave in "SECRET_KEY" "SECRET_KEY_largo_suficiente" "DATABASE_URL (contraseña)" \
                 "DAHUA_CAMERA_PASSWORD" "DAHUA_RTSP_URL (contraseña)" "SMTP_PASSWORD"; do
        echo "| \`$clave\` | $(dato "$clave") |"
    done
else
    echo "| Credenciales de la API | no disponible |"
fi
if $BD_OK; then
    # sha256 y comparación dentro del contenedor; solo sale "ejemplo"/"propia"/"vacía".
    PG_ESTADO="$(docker exec "$CONTENEDOR_BD" sh -c '
        if [ -z "$POSTGRES_PASSWORD" ]; then echo vacía; exit; fi
        command -v sha256sum >/dev/null 2>&1 || { echo "no verificable (sin sha256sum)"; exit; }
        h="$(printf %s "$POSTGRES_PASSWORD" | sha256sum | cut -d" " -f1)"
        case " $1 " in *" $h "*) echo "ejemplo del repositorio" ;; *) echo propia ;; esac
    ' _ "$HASHES_EJEMPLO" 2>/dev/null || echo "no disponible")"
    echo "| \`POSTGRES_PASSWORD\` | $PG_ESTADO |"
fi

echo
echo "## 5. Fuera de los contenedores (revisión manual)"
echo
echo "- [ ] \`vm-porcitech_key.pem\` fuera del árbol del proyecto y con *passphrase* (S10)."
echo "- [ ] API key de Gemini de \`vision-artificial\` enviada por cabecera, no en la URL (S10)."
echo "- [ ] \`.env\` de la VM con permisos 600 y fuera de cualquier repositorio."
echo "- [ ] Credenciales del panel de la cámara Dahua distintas de las de fábrica."

echo
echo "## 6. Impacto en la Ola 1"
echo
echo "- **S2** (claim \`typ\`) y una rotación de \`SECRET_KEY\` (**S8**) invalidan **todos** los tokens"
echo "  de la sección 2: anunciar el cierre de sesión; el móvil maneja el 401 y reintenta tras el login."
echo "- Desplegar cuando la ventana de la sección 2 tenga menos actividad."
