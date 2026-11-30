"""
Dobles de prueba para ejecutar la API sin PostgreSQL ni pesos YOLO.

`FakeSession` imita la parte de `AsyncSession` que usan los endpoints: guarda
objetos ORM en memoria y resuelve `select(Entidad).where(...)` comparando los
parámetros ligados (str/UUID) contra las columnas de cada objeto, respetando
`order_by` por columna y `limit`; `delete(Entidad).where(...)` quita las filas que
coinciden. No interpreta más SQL: basta para identidad (email, id_local, código QR)
y devuelve vacío en el resto, lo que permite medir si un endpoint llega a tocar la BD.
"""
import contextlib
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple, Type

import numpy as np

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql import operators
from sqlalchemy.sql.dml import Delete
from sqlalchemy.sql.elements import Null

from app.core.security import create_password_reset_token, create_session_token
from app.models.animal import Animal
from app.models.corral import Corral
from app.models.user import Usuario

AHORA = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


class FakeResult:
    def __init__(self, filas: List[Any]):
        self._filas = list(filas)

    def unique(self):
        return self

    def scalars(self):
        return self

    def mappings(self):
        return self

    def all(self):
        return list(self._filas)

    def first(self):
        return self._filas[0] if self._filas else None

    def scalar_one_or_none(self):
        return self.first()

    def scalar(self):
        return self.first()

    def __iter__(self):
        return iter(self._filas)


def _valores_columnas(obj: Any) -> List[Any]:
    mapper = sa_inspect(obj).mapper
    return [getattr(obj, attr.key, None) for attr in mapper.column_attrs]


def _ordenar(filas: List[Any], clausulas: Any) -> List[Any]:
    """Aplica `ORDER BY col [DESC]` por nombre de atributo (NULL primero en DESC, como PG)."""
    for clausula in reversed(list(clausulas)):
        descendente = getattr(clausula, "modifier", None) is operators.desc_op
        columna = getattr(clausula, "element", clausula)
        clave = getattr(columna, "key", None)
        if clave is None:
            continue
        filas = sorted(
            filas,
            key=lambda o: (getattr(o, clave, None) is not None, getattr(o, clave, None) or 0)
            if descendente
            else (getattr(o, clave, None) is None, getattr(o, clave, None) or 0),
            reverse=descendente,
        )
    return filas


def _filtros(stmt: Any) -> List[Any]:
    return [v for v in stmt.compile().params.values() if isinstance(v, (str, uuid.UUID))]


def _coincide(param: Any, valores: List[Any]) -> bool:
    for valor in valores:
        if isinstance(param, str) and isinstance(valor, str):
            if param.casefold() == valor.casefold():
                return True
        elif valor == param:
            return True
    return False


class FakeSession:
    """Sesión asíncrona en memoria. `usos` cuenta cada acceso a la BD."""

    def __init__(self):
        self.objetos: Dict[Type, List[Any]] = {}
        self.anadidos: List[Any] = []
        self.usos = 0
        self.commits = 0

    # -- siembra ---------------------------------------------------------
    def sembrar(self, *objs: Any) -> None:
        for obj in objs:
            self.objetos.setdefault(type(obj), []).append(obj)

    def de_tipo(self, cls: Type) -> List[Any]:
        return list(self.objetos.get(cls, []))

    # -- API de AsyncSession --------------------------------------------
    async def execute(self, stmt: Any, params: Optional[dict] = None) -> FakeResult:
        self.usos += 1
        if isinstance(stmt, Delete):
            return self._borrar(stmt)
        descripciones = getattr(stmt, "column_descriptions", None)
        if not descripciones or len(descripciones) != 1:
            return FakeResult([])
        entidad = descripciones[0].get("entity")
        # Solo consultas de entidad completa (select(Usuario)), no de columnas.
        if entidad is None or descripciones[0].get("expr") is not entidad:
            return FakeResult([])
        filtros = _filtros(stmt)
        campos_nulos = [
            criterio.left.key
            for criterio in stmt._where_criteria
            if getattr(criterio, "operator", None) is operators.is_ and isinstance(criterio.right, Null)
        ]
        filas = [
            obj for obj in self.objetos.get(entidad, [])
            if getattr(obj, "deleted_at", None) is None
            and all(_coincide(f, _valores_columnas(obj)) for f in filtros)
            and all(getattr(obj, campo) is None for campo in campos_nulos)
        ]
        filas = _ordenar(filas, getattr(stmt, "_order_by_clauses", ()))
        limite = getattr(stmt, "_limit", None)
        if isinstance(limite, int):
            filas = filas[:limite]
        return FakeResult(filas)

    def _borrar(self, stmt: Delete) -> FakeResult:
        filtros = _filtros(stmt)
        for cls, objs in self.objetos.items():
            if getattr(getattr(cls, "__table__", None), "name", None) == stmt.table.name:
                self.objetos[cls] = [
                    o for o in objs if not all(_coincide(f, _valores_columnas(o)) for f in filtros)
                ]
        return FakeResult([])

    async def get(self, cls: Type, ident: Any) -> Any:
        self.usos += 1
        for obj in self.objetos.get(cls, []):
            if getattr(obj, "id", None) == ident:
                return obj
        return None

    def add(self, obj: Any) -> None:
        self.usos += 1
        self.anadidos.append(obj)
        self.sembrar(obj)

    def add_all(self, objs: List[Any]) -> None:
        for obj in objs:
            self.add(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass

    async def flush(self) -> None:
        pass

    async def refresh(self, obj: Any, *args: Any, **kwargs: Any) -> None:
        pass

    async def delete(self, obj: Any) -> None:
        self.usos += 1

    async def close(self) -> None:
        pass


# -- fábricas de entidades -------------------------------------------------
def nuevo_usuario(rol: str, email: Optional[str] = None) -> Usuario:
    return Usuario(
        id=uuid.uuid4(),
        nombre="Prueba",
        apellido=rol.capitalize(),
        email=email or f"{rol}@porcitech.test",
        password_hash="$2b$12$hash.de.prueba.no.valido",
        rol=rol,
        activo=True,
        created_at=AHORA,
        deleted_at=None,
    )


def nuevo_corral() -> Corral:
    return Corral(id=uuid.uuid4(), codigo="LOTE-T2", capacidad_maxima=20, activo=True, deleted_at=None)


def nuevo_animal(corral: Optional[Corral] = None) -> Animal:
    return Animal(
        id=uuid.uuid4(),
        codigo_arete="ARETE-T2",
        codigo_qr="QR-T2-0001",
        nombre_alias="Pinta",
        sexo="hembra",
        raza="Landrace",
        fecha_nacimiento=date(2026, 5, 1),
        estado="engorde",
        corral_id=corral.id if corral else None,
        id_padre=uuid.uuid4(),
        id_madre=uuid.uuid4(),
        peso_actual_kg=Decimal("80.50"),
        foto_url="https://porcitech.test/foto.jpg",
        created_at=AHORA,
        deleted_at=None,
    )


# -- tokens ----------------------------------------------------------------
def token_acceso(usuario: Usuario) -> str:
    """Mismo token que emite `/auth/login` (incluye `pwd_fp`)."""
    return create_session_token(usuario)


def token_reset(usuario: Usuario) -> str:
    return create_password_reset_token(str(usuario.id), usuario.email, usuario.password_hash)


def bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# -- resultado de inferencia fijo -----------------------------------------
RESULTADO_INFERENCIA: Dict[str, Any] = {
    "peso_estimado_kg": 82.4,
    "confianza": 0.91,
    "area_cm2": 3500.0,
    "largo_cm": 110.0,
    "ancho_cm": 32.0,
    "bbox": {"x1": 10, "y1": 10, "x2": 200, "y2": 120},
    "imagen_anotada_base64": "data:image/jpeg;base64,AAAA",
    "pixels_per_cm_utilizado": 15.2,
    "aruco_detectado": True,
    "metodo_calibracion": "aruco",
    "angulo_vista": "cenital",
}


class FakeDahuaManager:
    """Sustituye a `dahua_stream_manager`: registra llamadas, sin red ni hilos."""

    def __init__(self):
        self.yolo_model = object()
        self.llamadas_update_config: List[Dict[str, Any]] = []
        self.pausas = 0
        self.ultima_resolucion = None
        self.fotograma = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.peticiones_fotograma: List[Dict[str, Any]] = []
        self.capturas: List[Dict[str, Any]] = []

    def set_model(self, *args: Any, **kwargs: Any) -> None:
        pass

    @contextlib.contextmanager
    def pausa_inferencia_en_vivo(self):
        self.pausas += 1
        yield

    def update_config(self, **kwargs: Any) -> None:
        self.llamadas_update_config.append(kwargs)

    def obtener_fotograma(self, *args: Any, **kwargs: Any):
        self.peticiones_fotograma.append(kwargs)
        return self.fotograma.copy()

    def get_status(self) -> Dict[str, Any]:
        return {
            "connected": False,
            "camera_ip": "192.0.2.10",
            "camera_port": 554,
            "channel": 1,
            "subtype": 0,
            "channel_name": "Óptico",
            "fps": 0.0,
            "active_clients": 0,
            "last_error": None,
            "metrics": {"detectado": False},
        }

    def generate_mjpeg_stream(self):
        yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8\xff\xd9\r\n"

    def capture_snapshot(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.capturas.append(kwargs)
        return dict(RESULTADO_INFERENCIA)


def pares_metodo_ruta(openapi: Dict[str, Any]) -> List[Tuple[str, str]]:
    return sorted(
        (metodo.upper(), ruta)
        for ruta, operaciones in openapi["paths"].items()
        for metodo in operaciones
    )
