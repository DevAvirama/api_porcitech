import asyncio
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
import jwt
from passlib.context import CryptContext
from app.core.config import settings

# Contexto seguro de Bcrypt
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
ALGORITHM = "HS256"

# Claim `typ` (S2/A-01): cada JWT declara su propósito y solo se acepta donde corresponde.
TYP_ACCESS = "access"
TYP_PASSWORD_RESET = "password_reset"
TYP_STREAM_TICKET = "stream_ticket"

# Vigencia del ticket del MJPEG (S5/A-04): solo para abrir la conexión del <img>.
STREAM_TICKET_TTL_SECONDS = 60


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifica si la contraseña en texto plano coincide con el hash almacenado."""
    return pwd_context.verify(plain_password, hashed_password)


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """Verifica la contraseña en un hilo separado para no bloquear el event loop de asyncio."""
    return await asyncio.to_thread(pwd_context.verify, plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    """Genera el hash Bcrypt para una contraseña."""
    return pwd_context.hash(password)


async def get_password_hash_async(password: str) -> str:
    """Genera el hash Bcrypt en un hilo separado para no bloquear el event loop de asyncio."""
    return await asyncio.to_thread(pwd_context.hash, password)



def create_access_token(
    data: Dict[str, Any],
    expires_delta: Optional[timedelta] = None,
) -> str:
    """
    Crea un token JWT de sesión con tiempo de expiración y claims personalizados (sub, email, rol).
    `typ` siempre es "access" y no puede sobrescribirse desde `data`.
    """
    to_encode = data.copy()
    now = datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode.update({
        "typ": TYP_ACCESS,
        "exp": expire,
        "iat": now,
    })
    encoded_jwt = jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def _decodificar_jwt(token: str) -> Optional[Dict[str, Any]]:
    """Valida firma y vigencia de cualquier JWT propio, sin mirar su propósito."""
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    """
    Decodifica un token de SESIÓN; retorna el payload o None si es inválido, expirado o de
    otro propósito (reset de contraseña, ticket de stream, o emitido antes de S2 sin `typ`).
    """
    payload = _decodificar_jwt(token)
    if not payload or payload.get("typ") != TYP_ACCESS or "purpose" in payload:
        return None
    return payload


def create_stream_ticket(user_id: str, password_hash: str) -> str:
    """
    Emite un ticket de un solo propósito (`typ=stream_ticket`, 60 s) para que el <img> del
    MJPEG, que no puede enviar cabeceras, abra `/pesajes/stream/live?ticket=...`.
    `decode_access_token` lo rechaza, así que no sirve en ningún otro endpoint.
    Lleva `pwd_fp` como la sesión: un cambio de contraseña también lo invalida.
    """
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "typ": TYP_STREAM_TICKET,
        "pwd_fp": compute_password_fingerprint(password_hash),
        "iat": now,
        "exp": now + timedelta(seconds=STREAM_TICKET_TTL_SECONDS),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_stream_ticket(token: str) -> Optional[Dict[str, Any]]:
    """Valida un ticket de stream vigente; None si es de otro propósito, vencido o inválido."""
    payload = _decodificar_jwt(token)
    if not payload or payload.get("typ") != TYP_STREAM_TICKET or not payload.get("sub"):
        return None
    return payload


def compute_password_fingerprint(password_hash: str) -> str:
    """
    Huella corta del hash de contraseña actual (`pwd_fp`). Va en la sesión, el ticket de
    stream y el token de recuperación: al cambiar la contraseña cambia el hash y todos
    dejan de valer (revocación sin columna nueva en BD, S8/M-21). No revela el hash: es
    un SHA-256 truncado de un hash bcrypt con sal.
    """
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def create_session_token(usuario: Any) -> str:
    """Token de sesión de `/auth/login`: identidad por `sub` (UUID) y `pwd_fp` del hash actual."""
    return create_access_token(
        data={
            "sub": str(usuario.id),
            "email": usuario.email,
            "rol": usuario.rol,
            "nombre": usuario.nombre,
            "apellido": usuario.apellido,
            "pwd_fp": compute_password_fingerprint(usuario.password_hash),
        }
    )


def password_fingerprint_matches(payload: Dict[str, Any], password_hash: str) -> bool:
    """True si el `pwd_fp` del token corresponde al hash vigente (comparación en tiempo constante)."""
    huella = payload.get("pwd_fp")
    if not isinstance(huella, str) or not huella:
        return False
    return hmac.compare_digest(huella, compute_password_fingerprint(password_hash))


def create_password_reset_token(
    user_id: str,
    email: str,
    password_hash: str,
    expires_minutes: Optional[int] = None,
) -> str:
    """
    Crea un token JWT temporal de un solo uso para restablecimiento de contraseña (HU02).
    """
    minutes = expires_minutes or settings.PASSWORD_RESET_EXPIRE_MINUTES
    now = datetime.now(timezone.utc)
    expire = now + timedelta(minutes=minutes)
    payload = {
        "sub": str(user_id),
        "email": email,
        "typ": TYP_PASSWORD_RESET,
        "purpose": "password_reset",
        "pwd_fp": compute_password_fingerprint(password_hash),
        "iat": now,
        "exp": expire,
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_password_reset_token(token: str) -> Optional[Dict[str, Any]]:
    """Decodifica y valida que el token corresponda a un flujo vigente de password_reset."""
    payload = _decodificar_jwt(token)
    if not payload or payload.get("purpose") != "password_reset":
        return None
    if not payload.get("sub") or not payload.get("pwd_fp"):
        return None
    return payload
