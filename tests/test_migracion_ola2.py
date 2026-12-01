"""Ola 2 · 2.1 — Migración *expand* de `registro_pesos` (D2, D1, `vision_ai` canónico).

`scripts/init_db.py` ejecuta `init.sql` en cada arranque, así que la migración debe
ser idempotente y segura sobre una base de producción existente:

- columnas nuevas de D2, nulables y sin valor por defecto (solo metadatos);
- `registro_pesos_idempotencia`: tabla normal con PK `id_local` (la hipertabla no
  admite un índice único sin `tiempo`), rellenada solo al crearse, conservando el
  pesaje más antiguo si hay `id_local` repetidos;
- `ia_vision` → `vision_ai` en los datos y contracción del enum (Ola 5).

Las pruebas estáticas corren siempre. La de integración necesita
`PORCITECH_TEST_DATABASE_URL` hacia un PostgreSQL + TimescaleDB DESECHABLE.
"""
import asyncio
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.models.pesaje import RegistroPeso, RegistroPesoIdempotencia

INIT_SQL = Path(__file__).resolve().parents[1] / "scripts" / "init.sql"
SQL = INIT_SQL.read_text(encoding="utf-8")

COLUMNAS_D2 = {
    "metodo_calibracion": "TEXT",
    "algoritmo_peso": "TEXT",
    "fuente_captura": "TEXT",
    "angulo_vista": "TEXT",
    "inclinacion_deg": "DOUBLE PRECISION",
    "incertidumbre_kg": "DOUBLE PRECISION",
    "version_modelo": "TEXT",
    "id_pesaje_bascula": "UUID",
    "metadatos_captura": "JSONB",
}


def _sin_comentarios(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


@pytest.mark.parametrize("columna,tipo", sorted(COLUMNAS_D2.items()))
def test_columna_d2_se_agrega_nulable_e_idempotente(columna, tipo):
    patron = rf"ALTER\s+TABLE\s+registro_pesos\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+{columna}\s+{tipo}\s*;"
    assert re.search(patron, _sin_comentarios(SQL), re.IGNORECASE), f"Falta {columna} {tipo} (nulable, sin DEFAULT)"


def test_modelo_orm_refleja_columnas_d2():
    columnas = RegistroPeso.__table__.columns
    for nombre in COLUMNAS_D2:
        assert nombre in columnas, f"RegistroPeso no mapea {nombre}"
        assert columnas[nombre].nullable


def test_tabla_idempotencia_tiene_pk_id_local():
    tabla = RegistroPesoIdempotencia.__table__
    assert [c.name for c in tabla.primary_key.columns] == ["id_local"]
    assert {"id_registro", "tiempo", "id_cerdo", "anulado_en"} <= set(tabla.columns.keys())
    assert re.search(r"CREATE\s+TABLE\s+registro_pesos_idempotencia\s*\(\s*id_local\s+UUID\s+PRIMARY\s+KEY", SQL, re.I)


def test_relleno_de_idempotencia_solo_al_crear_la_tabla():
    """El relleno recorre toda la hipertabla: no debe repetirse en cada arranque."""
    bloque = re.search(
        r"IF\s+to_regclass\('public\.registro_pesos_idempotencia'\)\s+IS\s+NULL\s+THEN(.*?)END\s+IF;\s*END\s+\$\$",
        SQL,
        re.IGNORECASE | re.DOTALL,
    )
    assert bloque, "El CREATE TABLE y el relleno deben ir dentro del IF de tabla inexistente"
    assert re.search(r"INSERT\s+INTO\s+registro_pesos_idempotencia", bloque.group(1), re.I)
    assert re.search(r"DISTINCT\s+ON\s*\(\s*id_local\s*\)", bloque.group(1), re.I)


def test_enum_sql_y_orm_solo_admiten_metodos_canonicos():
    definiciones = re.findall(r"CREATE TYPE metodo_pesaje_enum AS ENUM \(([^)]+)\)", SQL)
    assert definiciones == ["'manual', 'vision_ai', 'bascula_digital'"] * 2
    assert RegistroPeso.__table__.c.metodo.type.enums == ["manual", "vision_ai", "bascula_digital"]


def test_no_hay_indice_unico_de_id_local_en_la_hipertabla():
    assert not re.search(r"UNIQUE\s+INDEX[^;]*ON\s+registro_pesos\s*\(\s*id_local", _sin_comentarios(SQL), re.I)


# ---------------------------------------------------------------------------
# Integración contra TimescaleDB desechable
# ---------------------------------------------------------------------------
@pytest.mark.skipif(
    not os.getenv("PORCITECH_TEST_DATABASE_URL"),
    reason="Requiere PORCITECH_TEST_DATABASE_URL (PostgreSQL + TimescaleDB desechable)",
)
def test_migracion_sobre_base_existente_con_duplicados_e_ia_vision():
    asyncpg = pytest.importorskip("asyncpg")
    url = os.environ["PORCITECH_TEST_DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    sql = SQL.replace("\r\n", "\n")
    base = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    id_dup, id_unico = uuid.uuid4(), uuid.uuid4()

    async def escenario():
        conn = await asyncpg.connect(url)
        try:
            await conn.execute(sql)  # base nueva
            await conn.execute(sql)  # reinicio: idempotente

            assert await conn.fetchval("SELECT enum_range(NULL::metodo_pesaje_enum)::text") == (
                "{manual,vision_ai,bascula_digital}"
            )
            # Reconstruye el enum anterior y simula además una instalación pendiente del backfill D1.
            await conn.execute("ALTER TYPE metodo_pesaje_enum ADD VALUE 'ia_vision' BEFORE 'bascula_digital'")
            await conn.execute("DROP TABLE registro_pesos_idempotencia")
            corral = await conn.fetchval(
                "INSERT INTO corrales (codigo, fase, capacidad_maxima)"
                " VALUES ($1, (enum_range(NULL::tipo_fase_corral_enum))[1], 10) RETURNING id",
                f"T-{uuid.uuid4().hex[:8]}",
            )
            animal = await conn.fetchval(
                "INSERT INTO animales (codigo_arete, codigo_qr, sexo, raza, fecha_nacimiento, corral_id)"
                " VALUES ($1, $1, (enum_range(NULL::sexo_animal_enum))[1], 'Landrace', '2026-06-01', $2)"
                " RETURNING id",
                f"A-{uuid.uuid4().hex[:8]}",
                corral,
            )
            filas = [  # (tiempo, id_local, metodo, created_at)
                (base + timedelta(days=9), id_dup, "manual", base + timedelta(days=9)),
                (base, id_dup, "manual", base),  # el más antiguo: debe ganar
                (base + timedelta(days=20), id_unico, "ia_vision", base + timedelta(days=20)),
                (base + timedelta(days=21), None, "ia_vision", base + timedelta(days=21)),
            ]
            ids = []
            for tiempo, id_local, metodo, creado in filas:
                ids.append(
                    await conn.fetchval(
                        "INSERT INTO registro_pesos (tiempo, id_cerdo, corral_id, peso_kg, metodo, id_local, created_at)"
                        " VALUES ($1, $2, $3, 50, $4::metodo_pesaje_enum, $5, $6) RETURNING id_registro",
                        tiempo, animal, corral, metodo, id_local, creado,
                    )
                )

            await conn.execute(sql)  # backfill D1 y contracción D6
            await conn.execute(sql)  # reinicio posterior

            # El arranque de la API lee el esquema desde conexiones nuevas. La
            # sesión anterior puede tener consultas preparadas con el OID del enum eliminado.
            await conn.close()
            conn = await asyncpg.connect(url)
            assert await conn.fetchval("SELECT enum_range(NULL::metodo_pesaje_enum)::text") == (
                "{manual,vision_ai,bascula_digital}"
            )
            assert await conn.fetchval("SELECT to_regtype('metodo_pesaje_enum_anterior') IS NULL")
            columnas = {
                r["column_name"]: (r["data_type"], r["is_nullable"])
                for r in await conn.fetch(
                    "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
                    " WHERE table_name = 'registro_pesos'"
                )
            }
            aux = {
                r["id_local"]: r
                for r in await conn.fetch("SELECT * FROM registro_pesos_idempotencia WHERE id_cerdo = $1", animal)
            }
            metodos = [r["metodo"] for r in await conn.fetch(
                "SELECT metodo::text FROM registro_pesos WHERE id_cerdo = $1", animal
            )]
            total = await conn.fetchval("SELECT count(*) FROM registro_pesos WHERE id_cerdo = $1", animal)
            hipertabla = await conn.fetchval(
                "SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_name = 'registro_pesos'"
            )
            return columnas, aux, metodos, total, hipertabla, ids
        finally:
            await conn.close()

    columnas, aux, metodos, total, hipertabla, ids = asyncio.run(escenario())

    for nombre in COLUMNAS_D2:
        assert nombre in columnas, f"Falta la columna {nombre}"
        assert columnas[nombre][1] == "YES"
    assert hipertabla == 1
    assert total == 4, "La migración no debe borrar pesajes (los duplicados se conservan)"
    assert set(aux) == {id_dup, id_unico}
    assert aux[id_dup]["id_registro"] == ids[1], "Debe indexarse el pesaje más antiguo del id_local repetido"
    assert aux[id_dup]["tiempo"] == datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    assert aux[id_unico]["id_registro"] == ids[2]
    assert all(r["anulado_en"] is None for r in aux.values())
    assert "ia_vision" not in metodos and metodos.count("vision_ai") == 2
