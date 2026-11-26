from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
import psycopg

from app.db import get_connection
from app.dependencies import hash_password, require_roles
from app.errors import server_error

router = APIRouter(prefix="/players", tags=["Players"])

# Mismos patrones que los CHECK de la tabla public.players.
PLAYER_CODE_PATTERN = r"^[A-Za-z0-9*_$\-%?¿]{10}$"
NICKNAME_PATTERN = r"^@[A-Za-z0-9_]+$"

PlayerStatusFilter = Literal["ACTIVE", "IN_REST", "BLOCKED", "SUSPENDED"]


class PlayerCreate(BaseModel):
    player_code: Annotated[str, StringConstraints(pattern=PLAYER_CODE_PATTERN)]
    nickname: Annotated[str, StringConstraints(pattern=NICKNAME_PATTERN, max_length=50)]
    game_username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=60)]
    password: str = Field(..., min_length=8, max_length=72)


@router.get("")
def list_players(
    player_status: PlayerStatusFilter | None = None,
    q: str | None = Query(default=None, min_length=1, max_length=60, description="Busca en codigo, nickname y usuario"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(require_roles("ADMIN", "HELPER")),
):
    where, params = [], []
    if player_status:
        where.append("player_status = %s")
        params.append(player_status)
    if q:
        like = f"%{q.strip()}%"
        where.append("(player_code ILIKE %s OR nickname ILIKE %s OR game_username ILIKE %s)")
        params.extend([like, like, like])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, player_code, nickname, game_username, player_status,
                       status_reason, created_at, updated_at
                FROM public.players
                {where_sql}
                ORDER BY id
                LIMIT %s OFFSET %s;
                """,
                (*params, limit, offset),
            )
            players = cur.fetchall()
            cur.execute(f"SELECT COUNT(*) AS total FROM public.players {where_sql};", tuple(params))
            total = cur.fetchone()["total"]
        return {"total": total, "limit": limit, "offset": offset, "players": players}
    finally:
        conn.close()


@router.get("/{player_id}")
def get_player(
    player_id: int,
    current_user: dict = Depends(require_roles("ADMIN", "HELPER")),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, player_code, nickname, game_username, player_status,
                       status_reason, created_at, updated_at
                FROM public.players
                WHERE id = %s;
                """,
                (player_id,),
            )
            player = cur.fetchone()
            if not player:
                raise HTTPException(status_code=404, detail="Player not found")

            cur.execute(
                """
                SELECT current_status, COUNT(*) AS total
                FROM public.tickets
                WHERE player_id = %s
                GROUP BY current_status
                ORDER BY current_status;
                """,
                (player_id,),
            )
            tickets_by_status = {row["current_status"]: row["total"] for row in cur.fetchall()}

            cur.execute(
                "SELECT COALESCE(MAX(suspended_appeal_attempts), 0) AS attempts FROM public.tickets WHERE player_id = %s;",
                (player_id,),
            )
            attempts = cur.fetchone()["attempts"]
        return {
            **player,
            "tickets_by_status": tickets_by_status,
            "suspended_appeal_attempts": attempts,
        }
    finally:
        conn.close()


@router.post("", status_code=201)
def create_player(
    payload: PlayerCreate,
    current_user: dict = Depends(require_roles("ADMIN")),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO public.players (player_code, nickname, game_username, password_hash, player_status)
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    RETURNING id, player_code, nickname, game_username, player_status, created_at;
                    """,
                    (
                        payload.player_code,
                        payload.nickname,
                        payload.game_username,
                        hash_password(payload.password),
                    ),
                )
            except psycopg.errors.UniqueViolation:
                raise HTTPException(
                    status_code=409,
                    detail="player_code, nickname or game_username already exists",
                )
            created = cur.fetchone()
        conn.commit()
        return created
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error creating player", exc)
    finally:
        conn.close()
