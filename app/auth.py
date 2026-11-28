from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pydantic import BaseModel

from app.common import ADMIN_ROLES
from app.db import get_connection
from app.dependencies import (
    ALGORITHM,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    SECRET_KEY,
    get_current_user,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])
security = HTTPBearer()


def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


class LoginRequest(BaseModel):
    email: str
    password: str


@router.post("/login")
def login(payload: LoginRequest):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.password_hash,
                       u.account_status, r.name AS role_name
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.email = %s;
                """,
                (payload.email.strip().lower(),),
            )
            user = cur.fetchone()
            if not user or not verify_password(payload.password, user["password_hash"]):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid email or password.",
                )

            if user["account_status"] != "ACTIVE":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Account is {user['account_status'].lower()}. Login denied.",
                )

            cur.execute(
                "SELECT in_maintenance, maintenance_message FROM public.system_settings WHERE id = 1;"
            )
            settings = cur.fetchone()
            if settings and settings["in_maintenance"]:
                if user["role_name"] not in ADMIN_ROLES:
                    msg = settings["maintenance_message"] or "In Maintenance"
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail=msg,
                    )

            token = create_access_token({"sub": str(user["id"]), "role": user["role_name"]})
            return {
                "access_token": token,
                "token_type": "bearer",
                "user": {
                    "id": user["id"],
                    "full_name": user["full_name"],
                    "email": user["email"],
                    "role": user["role_name"],
                    "account_status": user["account_status"],
                },
            }
    finally:
        conn.close()


@router.get("/me")
def me(current_user: dict = Depends(get_current_user)):
    return current_user