"""Los KPI de peso y GMD conservan los datos disponibles y devuelven null si faltan."""

from decimal import Decimal

import pytest
from sqlalchemy.sql.elements import TextClause

from tests.fakes import FakeResult, bearer, nuevo_usuario, token_acceso


@pytest.mark.parametrize(
    ("promedio", "gmd", "esperado"),
    [
        (None, None, (None, None)),
        (Decimal("83.126"), None, (83.13, None)),
        (Decimal("87.45"), Decimal("1.246"), (87.45, 1.25)),
        (None, Decimal("0"), (None, 0.0)),
    ],
)
def test_dashboard_serializa_los_kpis_disponibles(client, db, monkeypatch, promedio, gmd, esperado):
    usuario = nuevo_usuario("operario")
    db.sembrar(usuario)
    ejecutar_real = db.execute

    async def ejecutar(stmt, params=None):
        if isinstance(stmt, TextClause):
            return FakeResult([{"peso_promedio": promedio, "gmd_promedio": gmd}])
        return await ejecutar_real(stmt, params)

    monkeypatch.setattr(db, "execute", ejecutar)
    resp = client.get("/api/v1/dashboard/kpis", headers=bearer(token_acceso(usuario)))
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert (cuerpo["peso_promedio_granja_kg"], cuerpo["gmd_promedio_kg"]) == esperado
