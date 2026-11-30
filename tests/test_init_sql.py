"""`init.sql` no debe sobrescribir usuarios existentes (PLAN_MEJORAS S0).

`scripts/init_db.py` ejecuta `init.sql` en cada arranque de `porcitech-api`. Si la
semilla de `usuarios` usa `ON CONFLICT ... DO UPDATE`, cada reinicio devuelve la
contraseña del administrador semilla a un valor publicado en el repositorio.

- La prueba estática corre siempre (también en CI, sin PostgreSQL).
- La de integración solo corre con `PORCITECH_TEST_DATABASE_URL` apuntando a una
  base PostgreSQL + TimescaleDB DESECHABLE (el script crea tablas y semillas), p. ej.
  `postgresql://postgres:postgres@localhost:5433/porcitech_test`.
"""
import asyncio
import os
import re
from pathlib import Path

import pytest

INIT_SQL = Path(__file__).resolve().parents[1] / "scripts" / "init.sql"
ADMIN_SEMILLA_ID = "b1eebc99-9c0b-4ef8-bb6d-6bb9bd380a22"


def _sin_comentarios(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def _inserts_de_usuarios(sql: str) -> list[str]:
    return re.findall(r"INSERT\s+INTO\s+usuarios\b.*?;", _sin_comentarios(sql), re.IGNORECASE | re.DOTALL)


def test_semilla_de_usuarios_existe():
    assert _inserts_de_usuarios(INIT_SQL.read_text(encoding="utf-8")), "init.sql ya no siembra usuarios"


@pytest.mark.parametrize("sentencia", _inserts_de_usuarios(INIT_SQL.read_text(encoding="utf-8")))
def test_semilla_de_usuarios_no_sobrescribe_existentes(sentencia):
    assert re.search(r"ON\s+CONFLICT\b[^;]*\bDO\s+NOTHING", sentencia, re.IGNORECASE), (
        "La semilla de usuarios debe usar ON CONFLICT DO NOTHING"
    )
    assert not re.search(r"DO\s+UPDATE", sentencia, re.IGNORECASE)


def test_ningun_upsert_toca_password_hash():
    for clausula in re.findall(
        r"DO\s+UPDATE\s+SET(.*?);", _sin_comentarios(INIT_SQL.read_text(encoding="utf-8")), re.IGNORECASE | re.DOTALL
    ):
        assert "password_hash" not in clausula.lower()


@pytest.mark.skipif(
    not os.getenv("PORCITECH_TEST_DATABASE_URL"),
    reason="Requiere PORCITECH_TEST_DATABASE_URL (PostgreSQL + TimescaleDB desechable)",
)
def test_reejecutar_init_sql_conserva_usuario_modificado():
    asyncpg = pytest.importorskip("asyncpg")
    url = os.environ["PORCITECH_TEST_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    sql = INIT_SQL.read_text(encoding="utf-8").replace("\r\n", "\n")
    cambios = ("$2b$12$" + "x" * 53, "Nombre Cambiado", "admin-propio@example.com")

    async def escenario():
        conn = await asyncpg.connect(url)
        try:
            await conn.execute(sql)
            await conn.execute(
                "UPDATE usuarios SET password_hash = $1, nombre = $2, email = $3 WHERE id = $4",
                *cambios,
                ADMIN_SEMILLA_ID,
            )
            await conn.execute(sql)  # simula un reinicio de porcitech-api
            return await conn.fetchrow(
                "SELECT password_hash, nombre, email,"
                " (SELECT count(*) FROM usuarios WHERE email = 'admin@sigep.com') AS recreadas"
                " FROM usuarios WHERE id = $1",
                ADMIN_SEMILLA_ID,
            )
        finally:
            await conn.close()

    fila = asyncio.run(escenario())
    assert (fila["password_hash"], fila["nombre"], fila["email"]) == cambios
    # Con el correo cambiado, la semilla tampoco debe recrear una segunda cuenta admin.
    assert fila["recreadas"] == 0
