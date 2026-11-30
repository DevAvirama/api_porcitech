import uuid
from decimal import Decimal
from typing import List, Optional, Union
from urllib.parse import unquote, urlparse
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.idempotency import lock_id_local
from app.api.deps import get_current_user, get_current_user_optional, get_db, require_roles
from app.models.animal import Animal
from app.models.corral import Corral
from app.models.user import Usuario
from app.schemas.animal import AnimalCreate, AnimalFichaPublica, AnimalResponse, AnimalUpdate

# `router` se registra con autenticación obligatoria en api.py; `router_publico` solo
# contiene la consulta de trazabilidad por QR, que responde sin sesión con ficha reducida.
router = APIRouter()
router_publico = APIRouter()

ESTADOS_INACTIVOS_CORRAL = ("vendido", "muerto", "descarte")


def _extraer_codigo_qr(raw: str) -> str:
    """
    Normaliza lo leído de una chapeta: si es la URL del pasaporte público
    (ej. http://host:3000/trace/QR-2024-002?x=1) devuelve solo 'QR-2024-002'.
    """
    code = unquote((raw or "").strip())
    if "/trace/" in code:
        code = code.split("/trace/", 1)[1]
    elif code.lower().startswith(("http://", "https://")):
        code = urlparse(code).path.rstrip("/").rsplit("/", 1)[-1]
    return code.split("?", 1)[0].split("#", 1)[0].strip("/ ").strip()


async def _validar_corral_y_capacidad(
    db: AsyncSession,
    corral_id: uuid.UUID,
    exclude_animal_id: Optional[uuid.UUID] = None,
) -> Corral:
    """
    Bloquea la fila del corral con SELECT ... FOR UPDATE, verifica que exista y esté activo,
    y valida que su ocupación actual no haya alcanzado capacidad_maxima.
    """
    corral_query = (
        select(Corral)
        .where(
            Corral.id == corral_id,
            Corral.deleted_at.is_(None),
        )
        .with_for_update()
    )
    corral = (await db.execute(corral_query)).scalar_one_or_none()
    if not corral:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El corral con ID '{corral_id}' no existe o ha sido dado de baja.",
        )
    if not corral.activo:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El corral '{corral.codigo}' se encuentra inactivo y no admite asignación de animales.",
        )

    count_query = select(func.count(Animal.id)).where(
        Animal.corral_id == corral_id,
        Animal.deleted_at.is_(None),
        Animal.estado.notin_(ESTADOS_INACTIVOS_CORRAL),
    )
    if exclude_animal_id is not None:
        count_query = count_query.where(Animal.id != exclude_animal_id)

    ocupacion_actual = int((await db.execute(count_query)).scalar() or 0)
    if ocupacion_actual >= corral.capacidad_maxima:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"El corral '{corral.codigo}' ha alcanzado su capacidad máxima "
                f"({ocupacion_actual}/{corral.capacidad_maxima} animales)."
            ),
        )
    return corral


@router.get(
    "",
    response_model=List[AnimalResponse],
    summary="Listar animales con filtros",
    description="Retorna el censo de animales con filtros opcionales de búsqueda, corral, estado y sexo.",
)
async def list_animales(
    search: Optional[str] = Query(None, description="Búsqueda por arete, alias o raza"),
    corral_id: Optional[uuid.UUID] = Query(None, description="Filtrar por corral asignado"),
    estado: Optional[str] = Query(None, description="Filtrar por estado o etapa productiva"),
    sexo: Optional[str] = Query(None, description="Filtrar por sexo: 'macho' o 'hembra'"),
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Límite de registros a retornar"),
    offset: int = Query(0, ge=0, description="Desplazamiento para paginación"),
    db: AsyncSession = Depends(get_db),
) -> List[AnimalResponse]:
    query = (
        select(Animal)
        .options(joinedload(Animal.corral))
        .where(Animal.deleted_at.is_(None))
    )

    if isinstance(search, str) and search.strip():
        term = f"%{search.strip()}%"
        query = query.where(
            or_(
                Animal.codigo_arete.ilike(term),
                Animal.nombre_alias.ilike(term),
                Animal.raza.ilike(term),
                Animal.codigo_qr.ilike(term),
            )
        )

    if isinstance(corral_id, uuid.UUID):
        query = query.where(Animal.corral_id == corral_id)

    if isinstance(estado, str) and estado != "all":
        query = query.where(Animal.estado == estado)

    if isinstance(sexo, str) and sexo != "all":
        query = query.where(Animal.sexo == sexo)

    query = query.order_by(Animal.created_at.desc(), Animal.codigo_arete.asc())

    if isinstance(limit, int):
        query = query.limit(limit)
    if isinstance(offset, int) and offset > 0:
        query = query.offset(offset)

    result = await db.execute(query)
    animales = result.unique().scalars().all()
    return [AnimalResponse.model_validate(a) for a in animales]


@router_publico.get(
    "/qr/{codigo_qr:path}",
    response_model=Union[AnimalResponse, AnimalFichaPublica],
    summary="Consultar animal por código QR o arete",
    description=(
        "Endpoint público de trazabilidad. Acepta el código directo o la URL completa del pasaporte "
        "(/trace/<codigo>). Sin token válido devuelve la ficha reducida (6 campos); con token, la completa."
    ),
)
async def get_animal_by_qr(
    codigo_qr: str,
    db: AsyncSession = Depends(get_db),
    current_user: Optional[Usuario] = Depends(get_current_user_optional),
) -> Union[AnimalResponse, AnimalFichaPublica]:
    clean_code = _extraer_codigo_qr(codigo_qr)

    # Búsqueda principal por código QR o arete (insensible a mayúsculas/minúsculas)
    query = (
        select(Animal)
        .options(joinedload(Animal.corral))
        .where(
            Animal.deleted_at.is_(None),
            or_(
                func.lower(Animal.codigo_qr) == clean_code.lower(),
                func.lower(Animal.codigo_arete) == clean_code.lower(),
            ),
        )
    )
    result = await db.execute(query)
    animal = result.unique().scalar_one_or_none()

    if not animal:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró ningún animal registrado con el código '{clean_code}'.",
        )

    if current_user is None:
        return AnimalFichaPublica.model_validate(animal)
    return AnimalResponse.model_validate(animal)


@router.get(
    "/{id}",
    response_model=AnimalResponse,
    summary="Obtener detalle de un animal por UUID",
    description="Retorna la ficha técnica y genealógica completa del animal.",
)
async def get_animal(
    id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> AnimalResponse:
    query = (
        select(Animal)
        .options(joinedload(Animal.corral))
        .where(Animal.id == id, Animal.deleted_at.is_(None))
    )
    result = await db.execute(query)
    animal = result.unique().scalar_one_or_none()

    if not animal:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Animal no encontrado o inactivo",
        )

    return AnimalResponse.model_validate(animal)


@router.post(
    "",
    response_model=AnimalResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar nuevo animal",
    description="Crea un animal en PostgreSQL validando que el arete y QR sean únicos y que el corral exista y tenga capacidad disponible.",
)
async def create_animal(
    animal_in: AnimalCreate,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> AnimalResponse:
    if animal_in.id_local:
        await lock_id_local(db, animal_in.id_local)
        idem_q = (
            select(Animal)
            .options(joinedload(Animal.corral))
            .where(Animal.id_local == animal_in.id_local, Animal.deleted_at.is_(None))
            .limit(1)
        )
        idem_existing = (await db.execute(idem_q)).scalar_one_or_none()
        if idem_existing:
            return AnimalResponse.model_validate(idem_existing)

    arete_clean = animal_in.codigo_arete.strip()
    qr_clean = animal_in.codigo_qr.strip() if animal_in.codigo_qr else f"QR-{arete_clean}"

    # 1. Validar arete o QR duplicados
    dup_query = select(Animal).where(
        Animal.deleted_at.is_(None),
        or_(
            func.lower(Animal.codigo_arete) == arete_clean.lower(),
            func.lower(Animal.codigo_qr) == qr_clean.lower(),
        ),
    )
    existing = (await db.execute(dup_query)).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Ya existe un animal registrado con el arete '{arete_clean}' o QR '{qr_clean}'.",
        )

    # 2. Validar existencia, vigencia y capacidad del corral si se asigna uno
    if animal_in.corral_id:
        await _validar_corral_y_capacidad(db, animal_in.corral_id)

    peso_dec = Decimal(str(animal_in.peso_actual_kg)) if animal_in.peso_actual_kg is not None else Decimal("0.00")

    animal = Animal(
        codigo_arete=arete_clean,
        codigo_qr=qr_clean,
        nombre_alias=animal_in.nombre_alias.strip() if animal_in.nombre_alias else None,
        sexo=animal_in.sexo,
        raza=animal_in.raza.strip(),
        fecha_nacimiento=animal_in.fecha_nacimiento,
        estado=animal_in.estado,
        corral_id=animal_in.corral_id,
        peso_actual_kg=peso_dec,
        foto_url=animal_in.foto_url,
        id_padre=animal_in.id_padre,
        id_madre=animal_in.id_madre,
        id_local=animal_in.id_local,
    )

    db.add(animal)
    await db.commit()

    # Recargar con la relación del corral unida
    reload_query = (
        select(Animal)
        .options(joinedload(Animal.corral))
        .where(Animal.id == animal.id)
    )
    reloaded_animal = (await db.execute(reload_query)).scalar_one()
    return AnimalResponse.model_validate(reloaded_animal)


@router.put(
    "/{id}",
    response_model=AnimalResponse,
    summary="Actualizar animal",
    description="Modifica los datos del animal validando capacidad disponible en caso de traslado de corral.",
)
async def update_animal(
    id: uuid.UUID,
    animal_in: AnimalUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(get_current_user),
) -> AnimalResponse:
    query = (
        select(Animal)
        .options(joinedload(Animal.corral))
        .where(Animal.id == id, Animal.deleted_at.is_(None))
    )
    result = await db.execute(query)
    animal = result.scalar_one_or_none()

    if not animal:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Animal no encontrado para actualizar",
        )

    update_data = animal_in.model_dump(exclude_unset=True)

    # Validar arete si cambió
    if "codigo_arete" in update_data and update_data["codigo_arete"]:
        arete_clean = update_data["codigo_arete"].strip()
        dup_arete = select(Animal).where(
            func.lower(Animal.codigo_arete) == arete_clean.lower(),
            Animal.id != id,
            Animal.deleted_at.is_(None),
        )
        if (await db.execute(dup_arete)).scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El arete '{arete_clean}' ya está en uso por otro animal.",
            )
        animal.codigo_arete = arete_clean

    # Validar corral si cambió
    if "corral_id" in update_data:
        cid = update_data["corral_id"]
        if cid is not None and cid != animal.corral_id:
            await _validar_corral_y_capacidad(db, cid, exclude_animal_id=id)
        animal.corral_id = cid


    for field, val in update_data.items():
        if field not in ("codigo_arete", "corral_id"):
            if field == "peso_actual_kg" and val is not None:
                val = Decimal(str(val))
            setattr(animal, field, val)

    await db.commit()

    # Recargar con el corral
    reload_query = (
        select(Animal)
        .options(joinedload(Animal.corral))
        .where(Animal.id == id)
    )
    reloaded = (await db.execute(reload_query)).scalar_one()
    return AnimalResponse.model_validate(reloaded)


@router.delete(
    "/{id}",
    summary="Eliminar animal (Soft Delete)",
    description="Aplica borrado lógico al animal y preserva el histórico de pesajes.",
)
async def delete_animal(
    id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: Usuario = Depends(require_roles(["administrador", "veterinario"])),
):
    query = select(Animal).where(Animal.id == id, Animal.deleted_at.is_(None))
    result = await db.execute(query)
    animal = result.scalar_one_or_none()

    if not animal:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Animal no encontrado para eliminar",
        )

    animal.deleted_at = func.clock_timestamp()
    await db.commit()
    return {"message": f"Animal con arete '{animal.codigo_arete}' eliminado lógicamente con éxito."}
