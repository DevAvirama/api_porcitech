import uuid
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional
from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    decode_access_token,
    decode_stream_ticket,
    password_fingerprint_matches,
)
from app.db.session import get_db
from app.models.user import Usuario


# Esquema de autenticación Bearer para tokens JWT en cabeceras HTTP
security_scheme = HTTPBearer(auto_error=True)


async def _usuario_del_token(payload: Dict[str, Any], db: AsyncSession) -> Optional[Usuario]:
    """
    Resuelve el usuario de un token ya decodificado (S8/M-21):
    - identidad solo por `sub` (UUID); el `email` del token se ignora (puede haber cambiado);
    - `pwd_fp` debe coincidir con el hash vigente: cambiar o restablecer la contraseña
      revoca todas las sesiones y tickets emitidos antes.
    Devuelve None si el token no identifica a un usuario vigente (no comprueba `activo`).
    """
    try:
        user_uuid = uuid.UUID(str(payload.get("sub")))
    except (ValueError, TypeError):
        return None
    result = await db.execute(
        select(Usuario).where(Usuario.id == user_uuid, Usuario.deleted_at.is_(None))
    )
    user = result.scalar_one_or_none()
    if user is None or not password_fingerprint_matches(payload, user.password_hash):
        return None
    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security_scheme),
    db: AsyncSession = Depends(get_db),
) -> Usuario:
    """
    Dependencia que extrae y valida el token Bearer JWT, obteniendo la instancia del
    usuario activo directamente desde PostgreSQL.
    """
    payload = decode_access_token(credentials.credentials)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = await _usuario_del_token(payload, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión no válida. Inicie sesión de nuevo.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.activo:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Usuario inactivo en el sistema",
        )

    return user


def require_roles(allowed_roles: List[str]) -> Callable:
    """
    Fábrica de dependencias para Control de Acceso Basado en Roles (RBAC).
    Ejemplo: Depends(require_roles(["administrador", "veterinario"]))
    """
    async def role_dependency(
        current_user: Usuario = Depends(get_current_user),
    ) -> Usuario:
        if current_user.rol not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permiso insuficiente. Requiere uno de los siguientes roles: {', '.join(allowed_roles)}",
            )
        return current_user

    return role_dependency


optional_security_scheme = HTTPBearer(auto_error=False)


async def get_current_user_optional(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_security_scheme),
    db: AsyncSession = Depends(get_db),
) -> Optional[Usuario]:
    """
    Dependencia opcional: Si se provee token Bearer, lo valida y retorna el usuario.
    Si no se envía cabecera de autorización, retorna None sin arrojar 401.
    """
    if not credentials or not credentials.credentials:
        return None

    payload = decode_access_token(credentials.credentials)
    if not payload:
        return None

    user = await _usuario_del_token(payload, db)
    if user and user.activo:
        return user
    return None


async def get_usuario_stream(
    ticket: Optional[str] = Query(None, description="Ticket de stream (POST /pesajes/stream/ticket), 60 s"),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_security_scheme),
    db: AsyncSession = Depends(get_db),
) -> Usuario:
    """
    Autenticación del MJPEG (S5/A-04). El <img> no puede enviar cabeceras: usa `?ticket=`
    (typ=stream_ticket, 60 s). Un cliente que sí puede, envía `Authorization: Bearer`.
    El ticket solo se valida al abrir la conexión; un token de sesión en `?ticket=` se rechaza.
    """
    no_autorizado = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Ticket de stream inválido o vencido",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if ticket:
        payload = decode_stream_ticket(ticket)
    elif credentials and credentials.credentials:
        payload = decode_access_token(credentials.credentials)
    else:
        payload = None
    if not payload:
        raise no_autorizado

    user = await _usuario_del_token(payload, db)
    if not user or not user.activo:
        raise no_autorizado
    return user


__all__ = [
    "get_db",
    "get_current_user",
    "get_current_user_optional",
    "get_usuario_stream",
    "require_roles",
    "security_scheme",
    "optional_security_scheme",
]
