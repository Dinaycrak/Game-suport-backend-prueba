from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
import psycopg

from app.db import get_connection
from app.dependencies import create_access_token, verify_password

router = APIRouter(prefix="/auth", tags=["Auth"])


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=150)
    password: str = Field(..., min_length=1)


class PlayerLoginRequest(BaseModel):
    game_username: str = Field(..., min_length=1, max_length=60)
    password: str = Field(..., min_length=1)


def _get_maintenance_state(conn: psycopg.Connection) -> tuple[bool, str]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT in_maintenance, maintenance_message
            FROM public.system_settings
            WHERE id = 1;
            """
        )
        row = cur.fetchone()
    if not row:
        return False, "In Maintenance"
    return bool(row["in_maintenance"]), row["maintenance_message"] or "In Maintenance"


@router.post("/login")
def login(payload: LoginRequest):
    conn = get_connection()
    try:
        in_maintenance, maintenance_msg = _get_maintenance_state(conn)

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.full_name, u.email, u.password_hash, u.account_status, r.name AS role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE LOWER(u.email) = LOWER(%s);
                """,
                (payload.email.strip(),),
            )
            user = cur.fetchone()

        if not user or not verify_password(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")

        # La base permite ACTIVE, BLOCKED y SUSPENDED. Solo ACTIVE puede entrar.
        if user["account_status"] != "ACTIVE":
            raise HTTPException(
                status_code=403,
                detail=f"Account is {user['account_status'].lower()}. Login denied.",
            )

        if in_maintenance and user["role"] != "ADMIN":
            raise HTTPException(status_code=503, detail=maintenance_msg)

        token = create_access_token({"sub": str(user["id"]), "role": user["role"]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "role": user["role"],
            "full_name": user["full_name"],
        }
    finally:
        conn.close()


@router.post("/player-login")
def player_login(payload: PlayerLoginRequest):
    conn = get_connection()
    try:
        in_maintenance, maintenance_msg = _get_maintenance_state(conn)
        if in_maintenance:
            raise HTTPException(status_code=503, detail=maintenance_msg)

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, player_code, nickname, game_username, password_hash, player_status, status_reason
                FROM public.players
                WHERE game_username = %s;
                """,
                (payload.game_username.strip(),),
            )
            player = cur.fetchone()

        if not player or not verify_password(payload.password, player["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid game credentials")

        activation_code = (
            player["player_code"][-4:] if player["player_status"] == "IN_REST" else None
        )

        return {
            "player_id": player["id"],
            "nickname": player["nickname"],
            "player_code": player["player_code"],
            "player_status": player["player_status"],
            "status_reason": player["status_reason"],
            "activation_code": activation_code,
        }
    finally:
        conn.close()