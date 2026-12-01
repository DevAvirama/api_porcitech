"""
`animales.peso_actual_kg` derivado de `registro_pesos` (Ola 2 · D4/A-11).

El peso actual es el del pesaje con mayor `tiempo` (hora de la medición), no el
último que llegó al servidor: sincronizar un pesaje antiguo desde la cola offline
no debe pisar uno más reciente. Sin pesajes queda en `NULL` (decisión G), nunca 0.

Concurrencia: la fila del animal se bloquea con `SELECT ... FOR UPDATE` antes de
leer el pesaje más reciente. Dos transacciones que pesan el mismo cerdo se
serializan en ese candado; como en READ COMMITTED cada sentencia toma una foto
nueva, la segunda ve el pesaje ya confirmado de la primera y el resultado final
es el mismo sin importar el orden de los COMMIT.
"""
import uuid
from decimal import Decimal
from typing import Optional

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.animal import Animal
from app.models.pesaje import RegistroPeso


def _a_decimal(peso_kg) -> Decimal:
    return Decimal(str(round(float(peso_kg), 2)))


async def recalcular_peso_actual(db: AsyncSession, id_cerdo: uuid.UUID) -> Optional[Decimal]:
    """Fija `peso_actual_kg` con el pesaje principal más reciente por `tiempo`.

    Las estimaciones con `id_pesaje_bascula` son evidencia de otra medición y
    quedan excluidas del cálculo (CV13).

    Debe llamarse dentro de la transacción que inserta o borra el pesaje, después
    de `add`/`delete` y antes del `COMMIT`.
    Devuelve el nuevo valor (`None` si el animal no tiene pesajes o no existe).
    """
    res = await db.execute(select(Animal).where(Animal.id == id_cerdo).with_for_update(of=Animal))
    animal = res.scalars().first()
    if animal is None:
        return None

    # La sesión usa autoflush=False. Enviar el pesaje antes de consultar el historial.
    await db.flush()
    res = await db.execute(
        select(RegistroPeso)
        .where(RegistroPeso.id_cerdo == id_cerdo, RegistroPeso.id_pesaje_bascula.is_(None))
        .order_by(desc(RegistroPeso.tiempo), desc(RegistroPeso.created_at))
        .limit(1)
    )
    ultimo = res.scalars().first()
    animal.peso_actual_kg = _a_decimal(ultimo.peso_kg) if ultimo is not None else None
    return animal.peso_actual_kg
