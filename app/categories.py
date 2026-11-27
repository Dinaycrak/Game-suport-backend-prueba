from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints

from app.common import ADMIN_ROLES, STAFF_ROLES
from app.db import get_connection
from app.dependencies import get_current_user, require_roles
from app.errors import server_error

router = APIRouter(prefix="/categories", tags=["Categories"])

CategoryName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=100)]
CategoryDescription = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class CategoryCreate(BaseModel):
    name: CategoryName
    description: CategoryDescription | None = None
    is_active: bool = True
    # is_appeal / is_activation definen el TIPO de peticion y activan las reglas de negocio.
    is_appeal: bool = False
    is_activation: bool = False


class CategoryUpdate(BaseModel):
    name: CategoryName | None = None
    description: CategoryDescription | None = None
    is_active: bool | None = None
    is_appeal: bool | None = None
    is_activation: bool | None = None


COLUMNS = "id, name, description, is_active, is_appeal, is_activation"


@router.get("")
def list_categories(
    include_inactive: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """Lista las categorias. Un CUSTOMER solo ve las activas (las unicas con las
    que puede crear tickets); el staff puede pedir tambien las inactivas."""
    show_inactive = include_inactive and current_user["role"] in STAFF_ROLES
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {COLUMNS}
                FROM public.categories
                WHERE (%s OR is_active = TRUE)
                ORDER BY id;
                """,
                (show_inactive,),
            )
            return {"categories": cur.fetchall()}
    finally:
        conn.close()


@router.post("", status_code=201)
def create_category(
    payload: CategoryCreate,
    current_user: dict = Depends(require_roles(*ADMIN_ROLES)),
):
    if payload.is_appeal and payload.is_activation:
        raise HTTPException(status_code=400, detail="A category cannot be both appeal and activation")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    f"""
                    INSERT INTO public.categories (name, description, is_active, is_appeal, is_activation)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING {COLUMNS};
                    """,
                    (payload.name, payload.description, payload.is_active, payload.is_appeal, payload.is_activation),
                )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(status_code=409, detail="A category with that name already exists")
            created = cur.fetchone()
        conn.commit()
        return created
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error creating category", exc)
    finally:
        conn.close()


@router.patch("/{category_id}")
def update_category(
    category_id: int,
    payload: CategoryUpdate,
    current_user: dict = Depends(require_roles(*ADMIN_ROLES)),
):
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="No fields to update")
    for column in ("name", "is_active", "is_appeal", "is_activation"):
        if column in changes and changes[column] is None:
            raise HTTPException(status_code=400, detail=f"{column} cannot be null")

    # Los nombres de columna salen del propio modelo (no del cliente), asi que es seguro.
    set_sql = ", ".join(f"{column} = %s" for column in changes)

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    f"""
                    UPDATE public.categories
                    SET {set_sql}
                    WHERE id = %s
                    RETURNING {COLUMNS};
                    """,
                    (*changes.values(), category_id),
                )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(status_code=409, detail="A category with that name already exists")
            except psycopg.errors.CheckViolation:
                raise HTTPException(status_code=400, detail="A category cannot be both appeal and activation")
            updated = cur.fetchone()
            if not updated:
                raise HTTPException(status_code=404, detail="Category not found")
        conn.commit()
        return updated
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating category", exc)
    finally:
        conn.close()
