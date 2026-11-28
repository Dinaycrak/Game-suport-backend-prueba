import time
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints

from app.common import STAFF_ROLES
from app.db import get_connection
from app.dependencies import get_current_user, hash_password, require_roles, verify_password
from app.errors import server_error

router = APIRouter(prefix="/players", tags=["Players"])

# Mismos patrones que los CHECK de la tabla public.players.
PLAYER_CODE_PATTERN = r"^[A-Za-z0-9*_$\-%?¿]{10}$"
NICKNAME_PATTERN = r"^@[A-Za-z0-9_]+$"

PlayerStatusFilter = Literal["ACTIVE", "IN_REST", "BLOCKED", "SUSPENDED"]

# Anti fuerza bruta del login de jugador: maximo 5 fallos cada 5 minutos por cuenta de soporte.
# (En memoria: vale para un solo proceso. Con varios workers habria que moverlo a la base.)
_FAILED_ATTEMPTS: dict[int, list[float]] = {}
_MAX_FAILURES = 5
_WINDOW_SECONDS = 300


def _recent_failures(user_id: int) -> list[float]:
    now = time.monotonic()
    recent = [t for t in _FAILED_ATTEMPTS.get(user_id, []) if now - t < _WINDOW_SECONDS]
    _FAILED_ATTEMPTS[user_id] = recent
    return recent


def _is_valid_player_password(plain_password: str, stored_hash: str | None) -> bool:
    if not stored_hash:
        return False
    try:
        return bool(verify_password(plain_password, stored_hash))
    except Exception:
        return False


class VerifyCredentials(BaseModel):
    game_username: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=200)


class PlayerCreate(BaseModel):
    player_code: Annotated[str, StringConstraints(pattern=PLAYER_CODE_PATTERN)]
    nickname: Annotated[str, StringConstraints(pattern=NICKNAME_PATTERN, max_length=50)]
    game_username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=60)]
    password: str = Field(..., min_length=8, max_length=72)


class PlayerStatusUpdate(BaseModel):
    player_status: PlayerStatusFilter
    status_reason: str | None = Field(default=None, max_length=255)


# ---------------------------------------------------------------------------
# Login secundario: "Get your player code"
# ---------------------------------------------------------------------------
@router.post("/verify-credentials")
def verify_credentials(
    payload: VerifyCredentials,
    current_user: dict = Depends(get_current_user),
):
    """Valida las credenciales del jugador en el juego y devuelve UNICAMENTE su
    player_code y su @nickname. Ese codigo es obligatorio para crear tickets."""
    if len(_recent_failures(current_user["id"])) >= _MAX_FAILURES:
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Try again in a few minutes.",
        )

    lookup_username = payload.game_username.strip()

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT player_code, nickname, password_hash
                FROM public.players
                WHERE LOWER(game_username) = LOWER(%s)
                LIMIT 1;
                """,
                (lookup_username,),
            )
            player = cur.fetchone()

        if not player or not _is_valid_player_password(payload.password, player.get("password_hash")):
            _FAILED_ATTEMPTS.setdefault(current_user["id"], []).append(time.monotonic())
            raise HTTPException(status_code=401, detail="Invalid game username or password")

        _FAILED_ATTEMPTS.pop(current_user["id"], None)
        return {"player_code": player["player_code"], "nickname": player["nickname"]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------
@router.get("")
def list_players(
    player_status: PlayerStatusFilter | None = None,
    q: str | None = Query(
        default=None,
        min_length=1,
        max_length=60,
        description="Busca en codigo, nickname y usuario",
    ),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(require_roles(*STAFF_ROLES)),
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


@router.get("/{player_code}")
def get_player(
    player_code: str,
    current_user: dict = Depends(get_current_user),
):
    """Perfil y estado del jugador. Cualquier usuario autenticado ve lo basico
    (codigo, nickname, estado y motivo); el staff ve ademas datos internos."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, player_code, nickname, game_username, player_status,
                       status_reason, created_at, updated_at
                FROM public.players
                WHERE player_code = %s;
                """,
                (player_code,),
            )
            player = cur.fetchone()
            if not player:
                raise HTTPException(status_code=404, detail="Player not found")

            basic = {
                "player_code": player["player_code"],
                "nickname": player["nickname"],
                "player_status": player["player_status"],
                "status_reason": player["status_reason"],
            }
            if current_user["role"] not in STAFF_ROLES:
                return basic

            cur.execute(
                """
                SELECT current_status, COUNT(*) AS total
                FROM public.tickets
                WHERE player_id = %s
                GROUP BY current_status
                ORDER BY current_status;
                """,
                (player["id"],),
            )
            tickets_by_status = {row["current_status"]: row["total"] for row in cur.fetchall()}

            cur.execute(
                "SELECT COALESCE(MAX(suspended_appeal_attempts), 0) AS attempts FROM public.tickets WHERE player_id = %s;",
                (player["id"],),
            )
            attempts = cur.fetchone()["attempts"]

        return {
            **basic,
            "id": player["id"],
            "game_username": player["game_username"],
            "created_at": player["created_at"],
            "updated_at": player["updated_at"],
            "tickets_by_status": tickets_by_status,
            "suspended_appeal_attempts": attempts,
        }
    finally:
        conn.close()


@router.get("/{player_code}/status-history")
def player_status_history(
    player_code: str,
    current_user: dict = Depends(require_roles(*STAFF_ROLES)),
):
    """Auditoria: todos los cambios de estado del jugador."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM public.players WHERE player_code = %s;", (player_code,))
            player = cur.fetchone()
            if not player:
                raise HTTPException(status_code=404, detail="Player not found")
            cur.execute(
                """
                SELECT h.id, h.previous_status, h.new_status, h.reason, h.changed_at,
                       h.changed_by_user_id, u.full_name AS changed_by_name
                FROM public.player_status_history h
                LEFT JOIN public.users u ON h.changed_by_user_id = u.id
                WHERE h.player_id = %s
                ORDER BY h.id DESC;
                """,
                (player["id"],),
            )
            return {"player_code": player_code, "history": cur.fetchall()}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Actualizar estado del jugador (STAFF: ADMIN, HELPER, OWNER)
# ---------------------------------------------------------------------------
def _apply_player_status_update(
    player_code: str,
    payload: PlayerStatusUpdate,
    current_user: dict,
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, player_code, nickname, game_username, player_status, status_reason
                FROM public.players
                WHERE player_code = %s;
                """,
                (player_code,),
            )
            player = cur.fetchone()
            if not player:
                raise HTTPException(status_code=404, detail="Player not found")

            prev_status = player["player_status"]
            cleaned_reason = payload.status_reason.strip() if payload.status_reason else None
            next_reason = (
                None
                if payload.player_status == "ACTIVE"
                else (cleaned_reason or f"Status set to {payload.player_status}")
            )

            cur.execute(
                """
                UPDATE public.players
                SET player_status = %s,
                    status_reason = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id, player_code, nickname, game_username, player_status,
                          status_reason, created_at, updated_at;
                """,
                (payload.player_status, next_reason, player["id"]),
            )
            updated = cur.fetchone()

            changed_by_id = current_user.get("id")
            if isinstance(changed_by_id, int):
                cur.execute(
                    """
                    INSERT INTO public.player_status_history
                        (player_id, previous_status, new_status, reason, changed_by_user_id)
                    VALUES (%s, %s, %s, %s, %s);
                    """,
                    (
                        player["id"],
                        prev_status,
                        payload.player_status,
                        next_reason,
                        changed_by_id,
                    ),
                )
        conn.commit()
        return updated
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating player status", exc)
    finally:
        conn.close()


@router.patch("/{player_code}/status")
def patch_player_status(
    player_code: str,
    payload: PlayerStatusUpdate,
    current_user: dict = Depends(require_roles(*STAFF_ROLES)),
):
    return _apply_player_status_update(player_code, payload, current_user)


@router.put("/{player_code}/status")
def put_player_status(
    player_code: str,
    payload: PlayerStatusUpdate,
    current_user: dict = Depends(require_roles(*STAFF_ROLES)),
):
    return _apply_player_status_update(player_code, payload, current_user)


# ---------------------------------------------------------------------------
# Crear jugador (los jugadores normalmente vienen del juego; util para pruebas)
# ---------------------------------------------------------------------------
@router.post("", status_code=201)
def create_player(
    payload: PlayerCreate,
    current_user: dict = Depends(require_roles("ADMIN", "OWNER")),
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