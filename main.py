import asyncio
import logging
from typing import Dict, Optional

from fastapi import FastAPI, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from slowapi.errors import RateLimitExceeded

from app.core.config import es_produccion, settings
from app.core.errores import ErrorConCodigo, manejar_error_con_codigo
from app.core.lifespan import lifespan
from app.core.rate_limit import limiter, manejar_limite_excedido
from app.api.deps import get_db
from app.api.v1.api import api_router
from app.vision.contrato import estado_xgboost

logger = logging.getLogger(__name__)

def rutas_documentacion(produccion: bool) -> Dict[str, Optional[str]]:
    """S8/M-14: Swagger/ReDoc/OpenAPI solo fuera de producción (el esquema enumeraba toda la API)."""
    if produccion:
        return {"openapi_url": None, "docs_url": None, "redoc_url": None}
    return {
        "openapi_url": f"{settings.API_V1_STR}/openapi.json",
        "docs_url": f"{settings.API_V1_STR}/docs",
        "redoc_url": f"{settings.API_V1_STR}/redoc",
    }


_RUTAS_DOCS = rutas_documentacion(es_produccion())

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="API RESTful de PorciTech para Gestión Integral Porcina, Visión Artificial y Analítica TimescaleDB",
    lifespan=lifespan,
    **_RUTAS_DOCS,
)

# Límite de intentos en login y recuperación de contraseña (S8/M-13).
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, manejar_limite_excedido)
# Errores con `codigo` estable para web/móvil (Ola 2): {"detail": texto, "codigo": id}.
app.add_exception_handler(ErrorConCodigo, manejar_error_con_codigo)

# CORS (S8/M-14): solo orígenes explícitos; la regex es opcional (producción la limita a
# sus subdominios) y los métodos/cabeceras se reducen a los que usa el cliente web.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_origin_regex=settings.CORS_ORIGIN_REGEX or None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Accept-Language"],
    expose_headers=["Content-Disposition", "Retry-After"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """
    Manejador global de excepciones para garantizar que, incluso ante fallos no capturados,
    FastAPI adjunte siempre cabeceras CORS y devuelva JSON con detalle en lugar de provocar 'Failed to fetch'.
    """
    logger.exception(f"Unhandled error en {request.method} {request.url.path}: {exc}")
    is_prod = settings.ENVIRONMENT.lower() == "production"
    detail = "Error interno del servidor." if is_prod else str(exc)
    return JSONResponse(
        status_code=500,
        content={"detail": detail},
    )


# Registro del APIRouter maestro bajo el prefijo configurado (/api/v1)
app.include_router(api_router, prefix=settings.API_V1_STR)


@app.get("/", tags=["Raíz"])
async def root():
    return {
        "app": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "docs": _RUTAS_DOCS["docs_url"],
        "health": "/health",
    }


@app.get("/health", tags=["Salud y Diagnóstico"])
async def health_check(db: AsyncSession = Depends(get_db)):
    """
    Endpoint de validación de salud:
    Ejecuta SELECT 1 sobre la sesión asíncrona de base de datos para confirmar conectividad real.
    """
    try:
        result = await db.execute(text("SELECT 1"))
        result.scalar()
        from app.vision.pipeline import cargar_calibracion_persistente
        calib = await asyncio.to_thread(cargar_calibracion_persistente)
        return {
            "status": "online",
            "database": "connected",
            "service": f"{settings.PROJECT_NAME} v{settings.VERSION}",
            "ai_vision_loaded": hasattr(app.state, "yolo_model") and app.state.yolo_model is not None,
            "xgboost_loaded": hasattr(app.state, "xgb_model") and app.state.xgb_model is not None,
            # V7: 'desactivado' (VISION_XGBOOST_HABILITADO=false) | 'cargado' | 'no_disponible'
            "xgboost_estado": getattr(app.state, "xgboost_estado", None)
            or estado_xgboost(getattr(app.state, "xgb_model", None)),
            "aruco_calibration_loaded": calib is not None,
        }
    except Exception as exc:
        logger.exception("Error de conectividad en /health: %s", exc)
        is_prod = settings.ENVIRONMENT.lower() == "production"
        error_msg = "Base de datos no disponible." if is_prod else str(exc)
        return JSONResponse(
            status_code=503,
            content={
                "status": "degraded",
                "database": "disconnected",
                "error": error_msg,
                "service": f"{settings.PROJECT_NAME} v{settings.VERSION}",
            },
        )

