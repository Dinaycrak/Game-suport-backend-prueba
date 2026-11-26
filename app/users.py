from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
import psycopg

from app.db import get_connection
from app.dependencies import get_current_user, hash_password, require_roles
from app.errors import server_error

router = APIRouter(prefix="/users", tags=["Users"])

RoleNameType = Literal["ADMIN", "HELPER", "CUSTOMER"]
AccountStatusType = Literal["ACTIVE", "SUSPENDED"]

# strip_whitespace evita que "   " pase min_length y luego quede vacio.
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class UserRoleUpdate(BaseModel):
    role_name: RoleNameType
    reason: Reason | None = None


class UserStatusUpdate(BaseModel):
    account_status: AccountStatusType
    status_reason: Reason | None = None


class UserCreate(BaseModel):
    full_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=100)]
    email: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=5, max_length=150, pattern=EMAIL_PATTERN)
    ]
    password: str = Field(..., min_length=8, max_length=72)
    role_name: RoleNameType = "CUSTOMER"


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------
@router.get("/me")
def get_me(current_user: dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.account_status, r.name AS role, u.created_at
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (current_user["id"],),
            )
            return cur.fetchone()
    finally:
        conn.close()


@router.get("")
def list_users(
    role: RoleNameType | None = None,
    account_status: Literal["ACTIVE", "BLOCKED", "SUSPENDED"] | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(require_roles("ADMIN", "HELPER")),
):
    where, params = [], []
    if role:
        where.append("r.name = %s")
        params.append(role)
    if account_status:
        where.append("u.account_status = %s")
        params.append(account_status)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT u.id, u.full_name, u.email, u.account_status, u.status_reason,
                       r.name AS role, u.created_at
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                {where_sql}
                ORDER BY u.id
                LIMIT %s OFFSET %s;
                """,
                (*params, limit, offset),
            )
            users = cur.fetchall()
            cur.execute(
                f"SELECT COUNT(*) AS total FROM public.users u JOIN public.roles r ON u.role_id = r.id {where_sql};",
                tuple(params),
            )
            total = cur.fetchone()["total"]
        return {"total": total, "limit": limit, "offset": offset, "users": users}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Crear usuario de soporte (antes solo se podia con seed_data.py)
# ---------------------------------------------------------------------------
@router.post("", status_code=201)
def create_user(
    payload: UserCreate,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM public.roles WHERE name = %s;", (payload.role_name,))
            role_row = cur.fetchone()
            if not role_row:
                raise HTTPException(status_code=400, detail="Role does not exist in the database")

            try:
                cur.execute(
                    """
                    INSERT INTO public.users (full_name, email, password_hash, role_id, account_status)
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    RETURNING id, full_name, email, account_status, role_id, created_at;
                    """,
                    (
                        payload.full_name,
                        payload.email.lower(),
                        hash_password(payload.password),
                        role_row["id"],
                    ),
                )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(status_code=409, detail="A user with that email already exists")
            created = cur.fetchone()
        conn.commit()
        return {**created, "role": payload.role_name}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error creating user", exc)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Cambiar rol
# ---------------------------------------------------------------------------
@router.patch("/{user_id}/role")
def update_user_role(
    user_id: int,
    payload: UserRoleUpdate,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] != "ADMIN":
        raise HTTPException(status_code=403, detail="Only ADMIN can update user roles")

    # Evita que el unico ADMIN se quite el rol a si mismo y deje el sistema sin administrador.
    if user_id == current_user["id"]:
        raise HTTPException(status_code=400, detail="You cannot change your own role")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name
                FROM public.roles
                WHERE UPPER(name) = UPPER(%s);
                """,
                (payload.role_name,),
            )
            role_row = cur.fetchone()
            if not role_row:
                raise HTTPException(status_code=400, detail="Invalid role name")

            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.account_status, u.role_id, r.name AS current_role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (user_id,),
            )
            user_row = cur.fetchone()
            if not user_row:
                raise HTTPException(status_code=404, detail="User not found")

            if user_row["current_role"] == role_row["name"]:
                raise HTTPException(
                    status_code=400,
                    detail=f"User already has the role '{role_row['name']}'",
                )

            cur.execute(
                """
                UPDATE public.users
                SET role_id = %s
                WHERE id = %s
                RETURNING id, full_name, email, account_status, status_reason, role_id, created_at;
                """,
                (role_row["id"], user_id),
            )
            updated_user = cur.fetchone()

            notification_msg = (
                f"Your support role was updated from {user_row['current_role']} "
                f"to {role_row['name']}."
            )
            cur.execute(
                """
                INSERT INTO public.notifications (user_id, ticket_id, message, is_read)
                VALUES (%s, NULL, %s, false);
                """,
                (user_id, notification_msg[:255]),
            )

        conn.commit()
        return {
            **updated_user,
            "previous_role": user_row["current_role"],
            "new_role": role_row["name"],
            "reason": payload.reason,
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating user role", exc)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Cambiar estado de la cuenta
# ---------------------------------------------------------------------------
@router.patch("/{user_id}/status")
def update_user_status(
    user_id: int,
    payload: UserStatusUpdate,
    current_user: dict = Depends(get_current_user),
):
    actor_role = current_user["role"]
    if actor_role not in ("ADMIN", "HELPER"):
        raise HTTPException(status_code=403, detail="Insufficient permissions to update user status")

    # Nadie debe poder suspender su propia cuenta (un ADMIN se auto-bloquearia).
    if user_id == current_user["id"] and payload.account_status != "ACTIVE":
        raise HTTPException(status_code=400, detail="You cannot suspend your own account")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.account_status, u.status_reason, r.name AS target_role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (user_id,),
            )
            target_user = cur.fetchone()
            if not target_user:
                raise HTTPException(status_code=404, detail="User not found")

            if actor_role == "HELPER":
                if payload.account_status != "ACTIVE":
                    raise HTTPException(
                        status_code=403,
                        detail="HELPER can only set account status to ACTIVE",
                    )
                if target_user["target_role"] != "CUSTOMER":
                    raise HTTPException(
                        status_code=403,
                        detail="HELPER can only activate CUSTOMER accounts",
                    )

            next_reason = (
                None
                if payload.account_status == "ACTIVE"
                else (payload.status_reason or "Account suspended.")
            )

            cur.execute(
                """
                UPDATE public.users
                SET account_status = %s,
                    status_reason = %s
                WHERE id = %s
                RETURNING id, full_name, email, account_status, status_reason, created_at;
                """,
                (payload.account_status, next_reason, user_id),
            )
            updated_user = cur.fetchone()

            msg = (
                "Your support account has been activated."
                if payload.account_status == "ACTIVE"
                else f"Your support account has been suspended. Reason: {next_reason}"
            )
            cur.execute(
                """
                INSERT INTO public.notifications (user_id, ticket_id, message, is_read)
                VALUES (%s, NULL, %s, false);
                """,
                (user_id, msg[:255]),
            )

        conn.commit()
        return {
            **updated_user,
            "role": target_user["target_role"],
            "previous_status": target_user["account_status"],
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating user status", exc)
    finally:
        conn.close()
