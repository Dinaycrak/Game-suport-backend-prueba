from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.db import get_connection
from app.dependencies import (
    create_access_token,
    get_current_user,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["Auth"])


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=150)
    password: str = Field(..., min_length=1, max_length=200)


@router.post("/login")
def login(payload: LoginRequest):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.password_hash, u.account_status,
                       u.status_reason, r.name AS role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE LOWER(u.email) = LOWER(%s);
                """,
                (payload.email.strip(),),
            )
            user = cur.fetchone()

            cur.execute(
                "SELECT in_maintenance, maintenance_message FROM public.system_settings WHERE id = 1;"
            )
            sys_settings = cur.fetchone()

        if not user or not verify_password(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")

        if user["account_status"] != "ACTIVE":
            raise HTTPException(
                status_code=403,
                detail=f"Account is {user['account_status'].lower()}. Login denied.",
            )

        if (
            sys_settings
            and sys_settings["in_maintenance"]
            and user["role"] not in ("ADMIN", "OWNER")
        ):
            raise HTTPException(
                status_code=503,
                detail=sys_settings["maintenance_message"] or "In Maintenance",
            )

        token = create_access_token({"sub": str(user["id"]), "role": user["role"]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "user_id": user["id"],
            "full_name": user["full_name"],
            "email": user["email"],
            "role": user["role"],
            "account_status": user["account_status"],
        }
    finally:
        conn.close()


@router.get("/me")
def me(current_user: dict = Depends(get_current_user)):
    """Perfil, rol y estado de la cuenta autenticada."""
    return {
        "id": current_user["id"],
        "full_name": current_user["full_name"],
        "email": current_user["email"],
        "role": current_user["role"],
        "account_status": current_user["account_status"],
        "status_reason": current_user["status_reason"],
    }
