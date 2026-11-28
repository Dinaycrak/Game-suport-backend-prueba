import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError, jwt
from pydantic import BaseModel
from app.db import get_connection

router = APIRouter(prefix="/auth", tags=["auth"])
security = HTTPBearer()


def _verify_password(plain_password: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False

    if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
        try:
            import bcrypt

            return bcrypt.checkpw(
                plain_password.encode("utf-8"),
                stored_hash.encode("utf-8"),
            )
        except Exception:
            return False

    try:
        from passlib.context import CryptContext

        pwd_context = CryptContext(schemes=["bcrypt", "pbkdf2_sha256"], deprecated="auto")
        if pwd_context.identify(stored_hash):
            return pwd_context.verify(plain_password, stored_hash)
    except Exception:
        pass

    if ":" in stored_hash and stored_hash.count("$") == 0:
        parts = stored_hash.split(":")
        if len(parts) == 2 and all(len(p) == 64 for p in parts):
            salt, digest = parts
            computed = hashlib.sha256(f"{salt}{plain_password}".encode("utf-8")).hexdigest()
            return hmac.compare_digest(computed, digest)

    if len(stored_hash) == 64 and all(c in "0123456789abcdefABCDEF" for c in stored_hash):
        computed = hashlib.sha256(plain_password.encode("utf-8")).hexdigest()
        return hmac.compare_digest(computed.lower(), stored_hash.lower())

    return hmac.compare_digest(stored_hash, plain_password)


def create_access_token(data: dict, expires_delta: timedelta = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(hours=8))
    to_encode.update({"exp": expire})
    secret = os.getenv("JWT_SECRET", "secreto_desarrollo")
    return jwt.encode(to_encode, secret, algorithm="HS256")


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    secret = os.getenv("JWT_SECRET", "secreto_desarrollo")
    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
        user_id_raw = payload.get("sub")
        if not user_id_raw:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials.",
            )
        user_id = int(user_id_raw)
    except (JWTError, ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.email, u.account_status, r.name AS role_name
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (user_id,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User not found.",
                )

            if row["account_status"] == "SUSPENDED":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Account is suspended. Login denied.",
                )

            return {
                "id": row["id"],
                "email": row["email"],
                "role": row["role_name"],
                "account_status": row["account_status"],
            }


class LoginRequest(BaseModel):
    email: str
    password: str


@router.post("/login")
def login(payload: LoginRequest):
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.email, u.password_hash, u.account_status, r.name AS role_name
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.email = %s;
                """,
                (payload.email,),
            )
            user = cur.fetchone()
            if not user or not _verify_password(payload.password, user["password_hash"]):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid email or password.",
                )

            if user["account_status"] == "SUSPENDED":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Account is suspended. Login denied.",
                )

            cur.execute(
                "SELECT in_maintenance, maintenance_message FROM public.system_settings WHERE id = 1;"
            )
            settings = cur.fetchone()
            if settings and settings["in_maintenance"]:
                if user["role_name"] not in ("OWNER", "ADMIN"):
                    msg = settings["maintenance_message"] or "System is currently under maintenance."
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
                    "email": user["email"],
                    "role": user["role_name"],
                    "account_status": user["account_status"],
                },
            }


@router.get("/me")
def me(current_user: dict = Depends(get_current_user)):
    return current_user