from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints

from app.common import ROLE_RANK, create_notification, record_user_role_change, set_user_status
from app.db import get_connection
from app.dependencies import get_current_user, hash_password, require_roles
from app.errors import server_error

router = APIRouter(prefix="/users", tags=["Users"])

RoleFilterType = Literal["OWNER", "ADMIN", "HELPER", "CUSTOMER"]
AssignableRoleType = Literal["ADMIN", "HELPER", "CUSTOMER"]
AccountStatusType = Literal["ACTIVE", "SUSPENDED"]

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


class UserRoleUpdate(BaseModel):
    role_name: AssignableRoleType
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
    role_name: AssignableRoleType = "HELPER"


@router.get("/me")
def get_me(current_user: dict = Depends(get_current_user)):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.account_status, u.status_reason,
                       r.name AS role, u.created_at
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
    role: RoleFilterType | None = None,
    account_status: AccountStatusType | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(require_roles("HELPER", "ADMIN", "OWNER")),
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


@router.get("/{user_id}/status-history")
def user_status_history(
    user_id: int,
    current_user: dict = Depends(require_roles("ADMIN", "OWNER")),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM public.users WHERE id = %s;", (user_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="User not found")
            cur.execute(
                """
                SELECT h.id, h.previous_status, h.new_status, h.reason, h.changed_at,
                       h.changed_by_user_id, cu.full_name AS changed_by_name
                FROM public.user_status_history h
                LEFT JOIN public.users cu ON h.changed_by_user_id = cu.id
                WHERE h.user_id = %s
                ORDER BY h.id DESC;
                """,
                (user_id,),
            )
            return {"user_id": user_id, "history": cur.fetchall()}
    finally:
        conn.close()


@router.get("/{user_id}/role-history")
def user_role_history(
    user_id: int,
    current_user: dict = Depends(require_roles("OWNER")),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM public.users WHERE id = %s;", (user_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="User not found")
            cur.execute(
                """
                SELECT h.id,
                       pr.name AS previous_role,
                       nr.name AS new_role,
                       h.reason,
                       h.changed_at,
                       h.changed_by_user_id,
                       cu.full_name AS changed_by_name
                FROM public.user_role_history h
                LEFT JOIN public.roles pr ON h.previous_role_id = pr.id
                JOIN public.roles nr ON h.new_role_id = nr.id
                LEFT JOIN public.users cu ON h.changed_by_user_id = cu.id
                WHERE h.user_id = %s
                ORDER BY h.id DESC;
                """,
                (user_id,),
            )
            return {"user_id": user_id, "history": cur.fetchall()}
    finally:
        conn.close()


@router.post("", status_code=201)
def create_user(
    payload: UserCreate,
    current_user: dict = Depends(require_roles("ADMIN", "OWNER")),
):
    if ROLE_RANK[payload.role_name] >= ROLE_RANK[current_user["role"]]:
        raise HTTPException(
            status_code=403,
            detail=f"{current_user['role']} cannot create {payload.role_name} accounts",
        )
    if current_user["role"] == "ADMIN" and payload.role_name == "CUSTOMER":
        raise HTTPException(
            status_code=403,
            detail="ADMIN cannot create CUSTOMER accounts",
        )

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


@router.patch("/{user_id}/role")
def update_user_role(
    user_id: int,
    payload: UserRoleUpdate,
    current_user: dict = Depends(require_roles("OWNER")),
):
    if user_id == current_user["id"]:
        raise HTTPException(status_code=400, detail="You cannot change your own role")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM public.roles WHERE name = %s;", (payload.role_name,))
            role_row = cur.fetchone()
            if not role_row:
                raise HTTPException(status_code=400, detail="Invalid role name")

            cur.execute(
                """
                SELECT u.id, u.account_status, u.role_id, r.name AS current_role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s
                FOR UPDATE OF u;
                """,
                (user_id,),
            )
            user_row = cur.fetchone()
            if not user_row:
                raise HTTPException(status_code=404, detail="User not found")

            if user_row["current_role"] == "OWNER":
                raise HTTPException(status_code=403, detail="The OWNER account cannot be modified")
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

            record_user_role_change(
                cur,
                user_id,
                user_row["role_id"],
                role_row["id"],
                current_user["id"],
                payload.reason,
            )

            create_notification(
                cur,
                user_id,
                None,
                f"Your support role was updated from {user_row['current_role']} to {role_row['name']}.",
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


@router.patch("/{user_id}/status")
def update_user_status(
    user_id: int,
    payload: UserStatusUpdate,
    current_user: dict = Depends(require_roles("HELPER", "ADMIN", "OWNER")),
):
    actor_role = current_user["role"]

    if user_id == current_user["id"]:
        raise HTTPException(status_code=400, detail="You cannot change the status of your own account")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.account_status, r.name AS target_role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (user_id,),
            )
            target = cur.fetchone()
            if not target:
                raise HTTPException(status_code=404, detail="User not found")

            if target["target_role"] == "OWNER":
                raise HTTPException(status_code=403, detail="The OWNER account status cannot be changed")

            if actor_role == "HELPER":
                if payload.account_status != "ACTIVE":
                    raise HTTPException(status_code=403, detail="HELPER can only set account status to ACTIVE")
                if target["target_role"] != "CUSTOMER":
                    raise HTTPException(status_code=403, detail="HELPER can only activate CUSTOMER accounts")
            elif ROLE_RANK[target["target_role"]] >= ROLE_RANK[actor_role]:
                raise HTTPException(
                    status_code=403,
                    detail=f"{actor_role} cannot change the status of {target['target_role']} accounts",
                )

            if target["account_status"] == payload.account_status:
                raise HTTPException(
                    status_code=400,
                    detail=f"Account is already {payload.account_status}",
                )

            reason = payload.status_reason or (
                "Account reactivated." if payload.account_status == "ACTIVE" else "Account suspended."
            )
            previous = set_user_status(cur, user_id, payload.account_status, reason, current_user["id"])

            cur.execute(
                """
                SELECT id, full_name, email, account_status, status_reason, created_at
                FROM public.users WHERE id = %s;
                """,
                (user_id,),
            )
            updated_user = cur.fetchone()

            create_notification(
                cur,
                user_id,
                None,
                "Your support account has been activated."
                if payload.account_status == "ACTIVE"
                else f"Your support account has been suspended. Reason: {reason}",
            )

        conn.commit()
        return {**updated_user, "role": target["target_role"], "previous_status": previous}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating user status", exc)
    finally:
        conn.close()