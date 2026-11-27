import logging
import os

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from app.auth import router as auth_router
from app.categories import router as categories_router
from app.db import get_connection
from app.notifications import router as notifications_router
from app.players import router as players_router
from app.reports import router as reports_router
from app.system import router as system_router
from app.tickets import router as tickets_router
from app.users import router as users_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("game_support")

app = FastAPI(title="Game Support System API", version="1.0.0")

# CORS: sin esto un frontend web (React, Vue, etc.) en otro origen no puede llamar a la API.
# Define CORS_ORIGINS en el .env separado por comas, p. ej. "http://localhost:5173,https://mi-front.com".
_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(players_router)
app.include_router(categories_router)
app.include_router(tickets_router)
app.include_router(notifications_router)
app.include_router(reports_router)
app.include_router(system_router)


@app.get("/")
def root():
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT in_maintenance, maintenance_message FROM public.system_settings WHERE id = 1;"
            )
            system_settings = cur.fetchone() or {
                "in_maintenance": False,
                "maintenance_message": "In Maintenance",
            }

        return {
            "status": "ok",
            "service": "Game Support System Backend",
            "in_maintenance": system_settings["in_maintenance"],
            "maintenance_message": system_settings["maintenance_message"],
        }
    except Exception:
        # Antes se devolvia str(exc) al cliente (podia incluir datos de la conexion).
        logger.exception("Error en GET /")
        return {
            "status": "degraded",
            "service": "Game Support System Backend",
            "in_maintenance": False,
            "error": "Database unavailable",
        }
    finally:
        if conn is not None:
            conn.close()


@app.get("/health/db")
def health_db():
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT in_maintenance, maintenance_message FROM public.system_settings WHERE id = 1;"
            )
            system_settings = cur.fetchone() or {
                "in_maintenance": False,
                "maintenance_message": "In Maintenance",
            }

            cur.execute("SELECT id, name FROM public.roles ORDER BY id;")
            roles = cur.fetchall()

            cur.execute("SELECT id, name, is_active FROM public.categories ORDER BY id;")
            categories = cur.fetchall()

        return {
            "database": "connected",
            "in_maintenance": system_settings["in_maintenance"],
            "maintenance_message": system_settings["maintenance_message"],
            "roles": roles,
            "categories": categories,
        }
    except Exception:
        logger.exception("Error en GET /health/db")
        raise HTTPException(status_code=500, detail="Database error")
    finally:
        if conn is not None:
            conn.close()
