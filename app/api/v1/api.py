from fastapi import APIRouter, Depends
from app.api.v1.endpoints import (
    alimentacion,
    animales,
    auth,
    corrales,
    dashboard,
    inventario,
    pesajes,
    reportes,
    reproduccion,
    sanidad,
    usuarios,
)
from app.api.deps import get_current_user

api_router = APIRouter()

# S1/C-01: toda ruta exige sesión salvo las excepciones explícitas:
# - auth: login, forgot-password y reset-password son públicas (me/logout ya exigen token).
# - animales.router_publico: /animales/qr/{codigo} con ficha reducida sin sesión.
# - pesajes.router_stream: /pesajes/stream/live exige ticket de stream o Bearer (S5).
# - /status (abajo), y / y /health en main.py.
# tests/test_autorizacion.py recorre todas las rutas y falla si una nueva queda abierta.
PROTEGIDO = [Depends(get_current_user)]

# Registro de routers modulares v1
api_router.include_router(auth.router, prefix="/auth", tags=["Autenticación"])
api_router.include_router(usuarios.router, prefix="/usuarios", tags=["Usuarios"], dependencies=PROTEGIDO)
api_router.include_router(corrales.router, prefix="/corrales", tags=["Corrales"], dependencies=PROTEGIDO)
# El router público va antes para que /qr/... nunca lo capture una ruta protegida.
api_router.include_router(animales.router_publico, prefix="/animales", tags=["Animales"])
api_router.include_router(animales.router, prefix="/animales", tags=["Animales"], dependencies=PROTEGIDO)
# /pesajes/stream/live se autentica con ticket de stream o Bearer (get_usuario_stream). [S5]
api_router.include_router(pesajes.router_stream, prefix="/pesajes", tags=["Pesajes"])
api_router.include_router(pesajes.router, prefix="/pesajes", tags=["Pesajes"], dependencies=PROTEGIDO)
api_router.include_router(dashboard.router, prefix="/dashboard", tags=["Dashboard"], dependencies=PROTEGIDO)
api_router.include_router(inventario.router, prefix="/inventario", tags=["Inventario"], dependencies=PROTEGIDO)
api_router.include_router(
    sanidad.router, prefix="/sanidad", tags=["Sanidad y Bioseguridad"], dependencies=PROTEGIDO
)
api_router.include_router(
    alimentacion.router, prefix="/alimentacion", tags=["Alimentación"], dependencies=PROTEGIDO
)
api_router.include_router(
    reproduccion.router, prefix="/reproduccion", tags=["Reproducción"], dependencies=PROTEGIDO
)
api_router.include_router(reportes.router, prefix="/reportes", tags=["Reportes Oficiales"], dependencies=PROTEGIDO)


@api_router.get("/status", tags=["Sistema"])
async def api_status():
    return {
        "status": "online",
        "api_version": "v1",
        "message": "Router central v1 de PorciTech inicializado y operativo",
    }
