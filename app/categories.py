from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StringConstraints
import psycopg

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


class CategoryUpdate(BaseModel):
    name: CategoryName | None = None
    description: CategoryDescription | None = None
    is_active: bool | None = None


@router.get("")
def list_categories(
    include_inactive: bool = False,
    current_user: dict = Depends(get_current_user),
):
    """Lista las categorias. Un CUSTOMER solo ve las activas (las unicas con las
    que puede crear tickets); HELPER y ADMIN pueden pedir tambien las inactivas."""
    show_inactive = include_inactive and current_user["role"] in ("ADMIN", "HELPER")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, description, is_active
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
    current_user: dict = Depends(require_roles("ADMIN")),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO public.categories (name, description, is_active)
                    VALUES (%s, %s, %s)
                    RETURNING id, name, description, is_active;
                    """,
                    (payload.name, payload.description, payload.is_active),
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
    current_user: dict = Depends(require_roles("ADMIN")),
):
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="No fields to update")
    if "name" in changes and changes["name"] is None:
        raise HTTPException(status_code=400, detail="name cannot be null")
    if "is_active" in changes and changes["is_active"] is None:
        raise HTTPException(status_code=400, detail="is_active cannot be null")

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
                    RETURNING id, name, description, is_active;
                    """,
                    (*changes.values(), category_id),
                )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(status_code=409, detail="A category with that name already exists")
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
