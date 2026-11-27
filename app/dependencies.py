import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import bcrypt
from dotenv import load_dotenv
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from app.db import get_connection

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)

logger = logging.getLogger("game_support")

_DEV_SECRET = "secret-key-for-dev-only"
SECRET_KEY = os.getenv("JWT_SECRET") or os.getenv("JWT_SECRET_KEY") or _DEV_SECRET
if SECRET_KEY == _DEV_SECRET:
    logger.warning(
        "JWT_SECRET no esta definido: se usa la clave de desarrollo. "
        "Define JWT_SECRET en el .env antes de desplegar."
    )

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 1440

security = HTTPBearer()


def hash_password(plain_password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(plain_password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            password_hash.encode("utf-8"),
        )
    except ValueError:
        # Hash corrupto o contrasena de mas de 72 bytes: se trata como "no coincide"
        # en lugar de devolver un error 500.
        return False


def create_access_token(data: dict[str, Any]) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    token = credentials.credentials
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload.get("sub"))
    except (JWTError, TypeError, ValueError):
        # TypeError/ValueError: token sin "sub" o con un "sub" que no es numerico.
        raise HTTPException(status_code=401, detail="Invalid authentication token")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT in_maintenance, maintenance_message FROM public.system_settings WHERE id = 1;"
            )
            sys_settings = cur.fetchone()

            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.account_status, u.status_reason,
                       r.name AS role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (user_id,),
            )
            user = cur.fetchone()

        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        # Solo ACTIVE puede operar; una cuenta SUSPENDED es rechazada en cada peticion,
        # aunque su token siga vigente.
        if user["account_status"] != "ACTIVE":
            raise HTTPException(
                status_code=403,
                detail=f"Account is {user['account_status'].lower()}. Access denied.",
            )

        # En mantenimiento solo pueden operar ADMIN y OWNER.
        if (
            sys_settings
            and sys_settings["in_maintenance"]
            and user["role"] not in ("ADMIN", "OWNER")
        ):
            raise HTTPException(
                status_code=503,
                detail=sys_settings["maintenance_message"] or "In Maintenance",
            )

        return user
    finally:
        conn.close()


def require_roles(*allowed_roles: str):
    """Dependencia reutilizable: exige que el usuario tenga uno de los roles dados.

    Uso:  current_user: dict = Depends(require_roles("ADMIN", "HELPER"))
    """

    def checker(current_user: dict = Depends(get_current_user)) -> dict:
        if current_user["role"] not in allowed_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Requires one of these roles: {', '.join(allowed_roles)}",
            )
        return current_user

    return checker
