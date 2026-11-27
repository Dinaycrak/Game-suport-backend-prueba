from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, StringConstraints

from app.common import ADMIN_ROLES
from app.db import get_connection
from app.dependencies import require_roles
from app.errors import server_error

router = APIRouter(prefix="/system", tags=["System"])

MaintenanceMessage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=255)]


class MaintenanceUpdate(BaseModel):
    in_maintenance: bool
    maintenance_message: MaintenanceMessage | None = None


@router.get("/maintenance")
def get_maintenance():
    """Publico a proposito: el frontend necesita saber si hay mantenimiento
    antes de que el usuario inicie sesion."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT in_maintenance, maintenance_message, updated_at FROM public.system_settings WHERE id = 1;"
            )
            row = cur.fetchone()
        return row or {"in_maintenance": False, "maintenance_message": "In Maintenance", "updated_at": None}
    finally:
        conn.close()


@router.patch("/maintenance")
def update_maintenance(
    payload: MaintenanceUpdate,
    current_user: dict = Depends(require_roles(*ADMIN_ROLES)),
):
    """Activa o desactiva el modo mantenimiento. Antes la unica forma era editar
    la tabla system_settings a mano en la base de datos."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # UPSERT: si la fila id = 1 no existe todavia, se crea.
            cur.execute(
                """
                INSERT INTO public.system_settings (id, in_maintenance, maintenance_message, updated_at)
                VALUES (1, %s, COALESCE(%s, 'In Maintenance'), CURRENT_TIMESTAMP)
                ON CONFLICT (id) DO UPDATE
                SET in_maintenance = EXCLUDED.in_maintenance,
                    maintenance_message = COALESCE(%s, public.system_settings.maintenance_message),
                    updated_at = CURRENT_TIMESTAMP
                RETURNING in_maintenance, maintenance_message, updated_at;
                """,
                (payload.in_maintenance, payload.maintenance_message, payload.maintenance_message),
            )
            row = cur.fetchone()
        conn.commit()
        return row
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating maintenance mode", exc)
    finally:
        conn.close()
