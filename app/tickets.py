from typing import Annotated, Literal
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
import psycopg

from app.db import get_connection
from app.dependencies import get_current_user
from app.errors import server_error

router = APIRouter(prefix="/tickets", tags=["Tickets"])

PriorityType = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
# SUSPENDED ya no se puede poner a mano: es un estado que maneja el sistema
# cuando el jugador pasa a SUSPENDED (y lo restaura cuando deja de estarlo).
StaffStatusType = Literal[
    "ASSIGNED",
    "IN_PROGRESS",
    "RESOLVED",
    "REJECTED",
    "CLOSED",
]
PlayerStatusType = Literal["ACTIVE", "IN_REST", "BLOCKED", "SUSPENDED"]
TicketStatusType = Literal[
    "REGISTERED", "ASSIGNED", "IN_PROGRESS", "RESOLVED",
    "CLOSED", "REJECTED", "REOPENED", "SUSPENDED",
]

# Transiciones permitidas cuando HELPER/ADMIN cambian el estado a mano.
# Reabrir se hace SOLO por /reopen (que cuenta las reaperturas, maximo 3).
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "REGISTERED": {"ASSIGNED", "IN_PROGRESS", "REJECTED"},
    "ASSIGNED": {"IN_PROGRESS", "RESOLVED", "REJECTED", "CLOSED"},
    "REOPENED": {"ASSIGNED", "IN_PROGRESS", "RESOLVED", "REJECTED", "CLOSED"},
    "IN_PROGRESS": {"RESOLVED", "REJECTED", "CLOSED"},
    "RESOLVED": {"CLOSED"},
    "CLOSED": set(),
    "REJECTED": set(),
    "SUSPENDED": set(),
}

# Estados en los que NO se puede asignar un ticket (estan terminados o congelados).
NON_ASSIGNABLE_STATUSES = ("RESOLVED", "CLOSED", "REJECTED", "SUSPENDED")

# Prefijo comun de las notas que genera el sistema al rechazar un intento de
# apelacion sobre un jugador suspendido. Se usa para NO contarlas como
# "apelacion real" en la regla de apelacion duplicada.
REJECTED_APPEAL_PREFIX = "Rejected appeal attempt"

# strip_whitespace: "   " (3 espacios) ya no pasa min_length=3 para luego quedar vacio
# y romper el CHECK de ticket_history.reason_or_note (error 500).
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=150)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=4000)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]


class TicketCreate(BaseModel):
    title: Title
    description: Description
    priority: PriorityType = "MEDIUM"
    category_id: int = Field(..., gt=0)
    player_code: str = Field(..., min_length=10, max_length=10)
    is_appeal: bool = False
    is_activation: bool = False


class TicketAssign(BaseModel):
    assignee_id: int | None = Field(default=None, gt=0)
    note: Note


class TicketNoteCreate(BaseModel):
    note: Note
    is_appeal: bool = False


class TicketReopen(BaseModel):
    reason: Note


class TicketStatusUpdate(BaseModel):
    new_status: StaffStatusType
    reason_or_note: Note
    suspend_requester_account: bool = False
    suspension_reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)] | None = None


class PlayerStatusUpdate(BaseModel):
    player_status: PlayerStatusType
    status_reason: Note


def _create_notification(
    cur: psycopg.Cursor,
    user_id: int,
    ticket_id: int | None,
    message: str,
) -> None:
    cur.execute(
        """
        INSERT INTO public.notifications (user_id, ticket_id, message, is_read)
        VALUES (%s, %s, %s, false);
        """,
        (user_id, ticket_id, message[:255]),
    )


def _is_appeal_request(category_name: str, is_appeal_flag: bool) -> bool:
    return is_appeal_flag or "appeal" in category_name.strip().lower()


def _is_activation_request(category_name: str, is_activation_flag: bool) -> bool:
    return is_activation_flag or "activation" in category_name.strip().lower()


def _player_already_appealed(cur: psycopg.Cursor, player_id: int) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM public.ticket_history h
        JOIN public.tickets t ON h.ticket_id = t.id
        WHERE t.player_id = %s
          AND h.event_type = 'APPEAL'
          AND h.reason_or_note NOT LIKE %s
        LIMIT 1;
        """,
        (player_id, REJECTED_APPEAL_PREFIX + "%"),
    )
    return cur.fetchone() is not None


def _get_current_suspended_appeal_attempts(cur: psycopg.Cursor, player_id: int) -> int:
    cur.execute(
        """
        SELECT COALESCE(MAX(suspended_appeal_attempts), 0) AS max_attempts
        FROM public.tickets
        WHERE player_id = %s;
        """,
        (player_id,),
    )
    row = cur.fetchone()
    return int(row["max_attempts"]) if row else 0


def _generate_unique_ticket_code(cur: psycopg.Cursor, base_id: int) -> str:
    candidate = base_id
    while True:
        code = f"TCK-{candidate:05d}"
        cur.execute("SELECT 1 FROM public.tickets WHERE code = %s LIMIT 1;", (code,))
        if cur.fetchone() is None:
            return code
        candidate += 1


def _record_suspended_appeal_attempt(
    cur: psycopg.Cursor,
    actor_id: int,
    category_id: int,
    player_id: int,
    player_code: str,
    title: str,
    description: str,
    existing_ticket_id: int | None = None,
) -> int:
    current_max = _get_current_suspended_appeal_attempts(cur, player_id)
    next_attempt = current_max + 1

    if existing_ticket_id is not None:
        cur.execute(
            """
            UPDATE public.tickets
            SET suspended_appeal_attempts = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s;
            """,
            (next_attempt, existing_ticket_id),
        )
        cur.execute(
            """
            UPDATE public.tickets
            SET suspended_appeal_attempts = %s
            WHERE player_id = %s;
            """,
            (next_attempt, player_id),
        )
        cur.execute(
            """
            INSERT INTO public.ticket_history (
                ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
            )
            VALUES (%s, %s, 'APPEAL', 'SUSPENDED', 'SUSPENDED', %s);
            """,
            (
                existing_ticket_id,
                actor_id,
                f"{REJECTED_APPEAL_PREFIX} ({next_attempt}/3) for suspended player {player_code}: {description.strip()}",
            ),
        )
        return next_attempt

    temp_code = f"TMP-{uuid4().hex[:12]}"
    cur.execute(
        """
        INSERT INTO public.tickets (
            code, title, description, priority, current_status, final_resolution,
            requester_id, category_id, player_id, reopen_count, suspended_appeal_attempts
        )
        VALUES (%s, %s, %s, 'LOW', 'REJECTED', %s, %s, %s, %s, 0, %s)
        RETURNING id;
        """,
        (
            temp_code,
            title.strip(),
            description.strip(),
            f"Rejected suspended player appeal attempt ({next_attempt}/3).",
            actor_id,
            category_id,
            player_id,
            next_attempt,
        ),
    )
    inserted_id = cur.fetchone()["id"]
    final_code = _generate_unique_ticket_code(cur, inserted_id)

    cur.execute(
        """
        UPDATE public.tickets
        SET code = %s,
            suspended_appeal_attempts = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s;
        """,
        (final_code, next_attempt, inserted_id),
    )
    cur.execute(
        """
        UPDATE public.tickets
        SET suspended_appeal_attempts = %s
        WHERE player_id = %s;
        """,
        (next_attempt, player_id),
    )

    cur.execute(
        """
        INSERT INTO public.ticket_history (
            ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
        )
        VALUES (%s, %s, 'APPEAL', NULL, 'REJECTED', %s);
        """,
        (
            inserted_id,
            actor_id,
            f"{REJECTED_APPEAL_PREFIX} ({next_attempt}/3) for suspended player {player_code}.",
        ),
    )
    return next_attempt


def _suspend_support_account_for_duplicate_appeal(
    conn: psycopg.Connection,
    cur: psycopg.Cursor,
    user_id: int,
    player_code: str,
) -> None:
    reason = f"Attempted a second appeal for player {player_code} after it was already appealed."
    cur.execute(
        """
        UPDATE public.users
        SET account_status = 'SUSPENDED',
            status_reason = %s
        WHERE id = %s;
        """,
        (reason, user_id),
    )
    _create_notification(
        cur,
        user_id,
        None,
        f"Support account suspended: duplicate appeal attempted for player {player_code}.",
    )
    conn.commit()


def _suspend_support_account_for_third_suspended_appeal(
    conn: psycopg.Connection,
    cur: psycopg.Cursor,
    user_id: int,
    player_code: str,
) -> None:
    reason = (
        f"Attempted a third appeal for suspended player {player_code} "
        "after two previous rejected attempts."
    )
    cur.execute(
        """
        UPDATE public.users
        SET account_status = 'SUSPENDED',
            status_reason = %s
        WHERE id = %s;
        """,
        (reason, user_id),
    )
    _create_notification(
        cur,
        user_id,
        None,
        f"Support account suspended: 3rd appeal attempted for suspended player {player_code}.",
    )
    conn.commit()


def _sync_tickets_with_player_status(
    cur: psycopg.Cursor,
    actor_id: int,
    player_id: int,
    nickname: str,
    new_player_status: PlayerStatusType,
    status_reason: str,
) -> int:
    affected_count = 0

    if new_player_status == "SUSPENDED":
        cur.execute(
            """
            SELECT id, current_status
            FROM public.tickets
            WHERE player_id = %s
              AND current_status <> 'SUSPENDED';
            """,
            (player_id,),
        )
        tickets_to_suspend = cur.fetchall()
        for t in tickets_to_suspend:
            prev_status = t["current_status"]
            cur.execute(
                """
                UPDATE public.tickets
                SET current_status = 'SUSPENDED',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                """,
                (t["id"],),
            )
            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, 'STATUS_CHANGE', %s, 'SUSPENDED', %s);
                """,
                (
                    t["id"],
                    actor_id,
                    prev_status,
                    f"Ticket set to SUSPENDED because player {nickname} was suspended: {status_reason}",
                ),
            )
            affected_count += 1
    else:
        cur.execute(
            """
            UPDATE public.tickets
            SET suspended_appeal_attempts = 0
            WHERE player_id = %s;
            """,
            (player_id,),
        )

        cur.execute(
            """
            SELECT id
            FROM public.tickets
            WHERE player_id = %s
              AND current_status = 'SUSPENDED';
            """,
            (player_id,),
        )
        tickets_to_restore = cur.fetchall()
        for t in tickets_to_restore:
            cur.execute(
                """
                SELECT previous_status
                FROM public.ticket_history
                WHERE ticket_id = %s
                  AND new_status = 'SUSPENDED'
                  AND previous_status IS NOT NULL
                  AND previous_status <> 'SUSPENDED'
                ORDER BY id DESC
                LIMIT 1;
                """,
                (t["id"],),
            )
            prev_row = cur.fetchone()
            restored_status = prev_row["previous_status"] if prev_row else "REGISTERED"
            if restored_status == "SUSPENDED":
                restored_status = "REGISTERED"

            cur.execute(
                """
                UPDATE public.tickets
                SET current_status = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                """,
                (restored_status, t["id"]),
            )
            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, 'STATUS_CHANGE', 'SUSPENDED', %s, %s);
                """,
                (
                    t["id"],
                    actor_id,
                    restored_status,
                    f"Ticket restored from SUSPENDED to {restored_status} after player {nickname} changed status to {new_player_status}.",
                ),
            )
            affected_count += 1

    return affected_count


@router.post("")
def create_ticket(
    payload: TicketCreate,
    current_user: dict = Depends(get_current_user),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, is_active
                FROM public.categories
                WHERE id = %s;
                """,
                (payload.category_id,),
            )
            category = cur.fetchone()
            if not category or not category["is_active"]:
                raise HTTPException(status_code=400, detail="Invalid or inactive category")

            cur.execute(
                """
                SELECT id, player_code, nickname, player_status
                FROM public.players
                WHERE player_code = %s
                FOR UPDATE;
                """,
                (payload.player_code,),
            )
            player = cur.fetchone()
            if not player:
                raise HTTPException(status_code=404, detail="Player not found for the given player_code")

            is_appeal = _is_appeal_request(category["name"], payload.is_appeal)
            is_activation = _is_activation_request(category["name"], payload.is_activation)

            if player["player_status"] == "IN_REST" and not is_activation:
                raise HTTPException(
                    status_code=403,
                    detail="Players in IN_REST can only submit activation tickets.",
                )

            if player["player_status"] == "SUSPENDED":
                if is_appeal:
                    attempt_num = _record_suspended_appeal_attempt(
                        cur,
                        current_user["id"],
                        category["id"],
                        player["id"],
                        player["player_code"],
                        payload.title,
                        payload.description,
                        existing_ticket_id=None,
                    )
                    if attempt_num >= 3:
                        _suspend_support_account_for_third_suspended_appeal(
                            conn,
                            cur,
                            current_user["id"],
                            player["player_code"],
                        )
                        raise HTTPException(
                            status_code=403,
                            detail=(
                                "Third appeal attempt for a suspended player rejected. "
                                "Your support account has been suspended."
                            ),
                        )

                    conn.commit()
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            f"Suspended players cannot be appealed. Appeal attempt rejected "
                            f"({attempt_num}/3 before support account suspension)."
                        ),
                    )

                raise HTTPException(
                    status_code=403,
                    detail="Suspended players cannot submit tickets or appeals.",
                )

            if is_appeal and _player_already_appealed(cur, player["id"]):
                _suspend_support_account_for_duplicate_appeal(
                    conn,
                    cur,
                    current_user["id"],
                    player["player_code"],
                )
                raise HTTPException(
                    status_code=403,
                    detail="This player ban/block has already been appealed. Your support account has been suspended.",
                )

            temp_code = f"TMP-{uuid4().hex[:12]}"
            cur.execute(
                """
                INSERT INTO public.tickets (
                    code, title, description, priority, current_status,
                    requester_id, category_id, player_id, reopen_count, suspended_appeal_attempts
                )
                VALUES (%s, %s, %s, %s, 'REGISTERED', %s, %s, %s, 0, 0)
                RETURNING id;
                """,
                (
                    temp_code,
                    payload.title.strip(),
                    payload.description.strip(),
                    payload.priority,
                    current_user["id"],
                    category["id"],
                    player["id"],
                ),
            )
            inserted_id = cur.fetchone()["id"]
            final_code = _generate_unique_ticket_code(cur, inserted_id)

            cur.execute(
                """
                UPDATE public.tickets
                SET code = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING id, code, title, description, priority, current_status,
                          final_resolution, requester_id, assignee_id, category_id,
                          player_id, reopen_count, suspended_appeal_attempts,
                          created_at, updated_at;
                """,
                (final_code, inserted_id),
            )
            ticket = cur.fetchone()

            initial_event_type = "APPEAL" if is_appeal else "CREATION"
            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, %s, NULL, 'REGISTERED', %s);
                """,
                (
                    ticket["id"],
                    current_user["id"],
                    initial_event_type,
                    f"Ticket created for {player['nickname']} ({player['player_code']}) in {category['name']}",
                ),
            )

            _create_notification(
                cur,
                current_user["id"],
                ticket["id"],
                f"Ticket {ticket['code']} registered under {category['name']}.",
            )

        conn.commit()
        return ticket
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error creating ticket", exc)
    finally:
        conn.close()


@router.get("")
def list_tickets(
    status: TicketStatusType | None = None,
    priority: PriorityType | None = None,
    category_id: int | None = Query(default=None, gt=0),
    player_code: str | None = Query(default=None, min_length=1, max_length=10),
    assignee_id: int | None = Query(default=None, gt=0),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    where: list[str] = []
    params: list = []

    # CUSTOMER solo ve sus tickets; HELPER y ADMIN ven todos.
    is_customer = current_user["role"] == "CUSTOMER"
    if is_customer:
        where.append("t.requester_id = %s")
        params.append(current_user["id"])

    if status:
        where.append("t.current_status = %s")
        params.append(status)
    if priority:
        where.append("t.priority = %s")
        params.append(priority)
    if category_id:
        where.append("t.category_id = %s")
        params.append(category_id)
    if player_code:
        where.append("p.player_code = %s")
        params.append(player_code)
    if assignee_id and not is_customer:
        where.append("t.assignee_id = %s")
        params.append(assignee_id)

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    staff_cols = "" if is_customer else "t.requester_id, t.assignee_id,"

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT t.id, t.code, t.title, t.priority, t.current_status,
                       t.reopen_count, t.suspended_appeal_attempts,
                       {staff_cols}
                       t.category_id, c.name AS category_name,
                       t.player_id, p.player_code, p.nickname, p.player_status,
                       t.created_at, t.updated_at
                FROM public.tickets t
                JOIN public.categories c ON t.category_id = c.id
                LEFT JOIN public.players p ON t.player_id = p.id
                {where_sql}
                ORDER BY t.id DESC
                LIMIT %s OFFSET %s;
                """,
                (*params, limit, offset),
            )
            tickets = cur.fetchall()

            cur.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM public.tickets t
                LEFT JOIN public.players p ON t.player_id = p.id
                {where_sql};
                """,
                tuple(params),
            )
            total = cur.fetchone()["total"]
        return {"total": total, "limit": limit, "offset": offset, "tickets": tickets}
    finally:
        conn.close()


@router.get("/{ticket_id}")
def get_ticket_detail(
    ticket_id: int,
    current_user: dict = Depends(get_current_user),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.code, t.title, t.description, t.priority,
                       t.current_status, t.final_resolution, t.requester_id,
                       ru.full_name AS requester_name,
                       t.assignee_id, au.full_name AS assignee_name,
                       t.category_id, c.name AS category_name,
                       t.player_id, p.player_code, p.nickname, p.player_status,
                       t.reopen_count, t.suspended_appeal_attempts,
                       t.created_at, t.updated_at
                FROM public.tickets t
                JOIN public.categories c ON t.category_id = c.id
                JOIN public.users ru ON t.requester_id = ru.id
                LEFT JOIN public.users au ON t.assignee_id = au.id
                LEFT JOIN public.players p ON t.player_id = p.id
                WHERE t.id = %s;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            if current_user["role"] == "CUSTOMER" and ticket["requester_id"] != current_user["id"]:
                raise HTTPException(status_code=403, detail="Access denied to this ticket")

            cur.execute(
                """
                SELECT h.id, h.actor_id, u.full_name AS actor_name, r.name AS actor_role,
                       h.event_type, h.previous_status, h.new_status,
                       h.reason_or_note, h.changed_at
                FROM public.ticket_history h
                JOIN public.users u ON h.actor_id = u.id
                JOIN public.roles r ON u.role_id = r.id
                WHERE h.ticket_id = %s
                ORDER BY h.changed_at ASC, h.id ASC;
                """,
                (ticket_id,),
            )
            history = cur.fetchall()

        return {"ticket": ticket, "history": history}
    finally:
        conn.close()


@router.post("/{ticket_id}/assign")
def assign_ticket(
    ticket_id: int,
    payload: TicketAssign,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ("HELPER", "ADMIN"):
        raise HTTPException(status_code=403, detail="Only HELPER or ADMIN can assign tickets")

    target_assignee_id = payload.assignee_id or current_user["id"]
    if current_user["role"] == "HELPER" and target_assignee_id != current_user["id"]:
        raise HTTPException(status_code=403, detail="HELPER can only assign tickets to themselves")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, code, current_status, requester_id
                FROM public.tickets
                WHERE id = %s;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            # Antes se podia "asignar" un ticket SUSPENDED o CLOSED y quedaba en ASSIGNED,
            # saltandose la suspension del jugador y el limite de reaperturas.
            if ticket["current_status"] in NON_ASSIGNABLE_STATUSES:
                raise HTTPException(
                    status_code=400,
                    detail=f"Ticket in status '{ticket['current_status']}' cannot be assigned",
                )

            cur.execute(
                """
                SELECT u.id, u.account_status, r.name AS role
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE u.id = %s;
                """,
                (target_assignee_id,),
            )
            assignee = cur.fetchone()
            if not assignee or assignee["role"] not in ("HELPER", "ADMIN"):
                raise HTTPException(status_code=400, detail="Assignee must be a valid HELPER or ADMIN")
            if assignee["account_status"] != "ACTIVE":
                raise HTTPException(status_code=400, detail="Assignee account is not ACTIVE")

            prev_status = ticket["current_status"]
            cur.execute(
                """
                UPDATE public.tickets
                SET assignee_id = %s,
                    current_status = 'ASSIGNED',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING id, code, current_status, assignee_id, suspended_appeal_attempts, updated_at;
                """,
                (target_assignee_id, ticket_id),
            )
            updated = cur.fetchone()

            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, 'ASSIGNMENT', %s, 'ASSIGNED', %s);
                """,
                (ticket_id, current_user["id"], prev_status, payload.note.strip()),
            )

            _create_notification(
                cur,
                ticket["requester_id"],
                ticket_id,
                f"Ticket {ticket['code']} was assigned to support.",
            )
            # Tambien se avisa a quien recibe el ticket (si no es quien lo asigna).
            if target_assignee_id not in (current_user["id"], ticket["requester_id"]):
                _create_notification(
                    cur,
                    target_assignee_id,
                    ticket_id,
                    f"Ticket {ticket['code']} was assigned to you.",
                )

        conn.commit()
        return updated
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error assigning ticket", exc)
    finally:
        conn.close()


@router.post("/{ticket_id}/notes")
def add_ticket_note(
    ticket_id: int,
    payload: TicketNoteCreate,
    current_user: dict = Depends(get_current_user),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.title, t.category_id, t.current_status, t.requester_id,
                       t.player_id, p.player_code, p.player_status
                FROM public.tickets t
                LEFT JOIN public.players p ON t.player_id = p.id
                WHERE t.id = %s;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            if current_user["role"] == "CUSTOMER" and ticket["requester_id"] != current_user["id"]:
                raise HTTPException(status_code=403, detail="Access denied to this ticket")

            if payload.is_appeal and ticket["player_id"]:
                # Bloquea la fila del jugador para que dos apelaciones simultaneas
                # no pasen la comprobacion de "ya fue apelado" al mismo tiempo.
                cur.execute(
                    "SELECT id FROM public.players WHERE id = %s FOR UPDATE;",
                    (ticket["player_id"],),
                )

            if payload.is_appeal:
                if ticket["player_status"] == "SUSPENDED" and ticket["player_id"]:
                    attempt_num = _record_suspended_appeal_attempt(
                        cur,
                        current_user["id"],
                        ticket["category_id"],
                        ticket["player_id"],
                        ticket["player_code"] or str(ticket["player_id"]),
                        ticket["title"],
                        payload.note,
                        existing_ticket_id=ticket["id"],
                    )
                    if attempt_num >= 3:
                        _suspend_support_account_for_third_suspended_appeal(
                            conn,
                            cur,
                            current_user["id"],
                            ticket["player_code"] or str(ticket["player_id"]),
                        )
                        raise HTTPException(
                            status_code=403,
                            detail=(
                                "Third appeal attempt for a suspended player rejected. "
                                "Your support account has been suspended."
                            ),
                        )

                    conn.commit()
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            f"Suspended players cannot be appealed. Appeal attempt rejected "
                            f"({attempt_num}/3 before support account suspension)."
                        ),
                    )

                if ticket["player_id"] and _player_already_appealed(cur, ticket["player_id"]):
                    _suspend_support_account_for_duplicate_appeal(
                        conn,
                        cur,
                        current_user["id"],
                        ticket["player_code"] or str(ticket["player_id"]),
                    )
                    raise HTTPException(
                        status_code=403,
                        detail="This player ban/block has already been appealed. Your support account has been suspended.",
                    )

            event_type = "APPEAL" if payload.is_appeal else "OBSERVATION"
            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, ticket_id, actor_id, event_type, previous_status,
                          new_status, reason_or_note, changed_at;
                """,
                (
                    ticket_id,
                    current_user["id"],
                    event_type,
                    ticket["current_status"],
                    ticket["current_status"],
                    payload.note.strip(),
                ),
            )
            entry = cur.fetchone()

        conn.commit()
        return entry
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error adding note", exc)
    finally:
        conn.close()


@router.post("/{ticket_id}/reopen")
def reopen_ticket(
    ticket_id: int,
    payload: TicketReopen,
    current_user: dict = Depends(get_current_user),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.code, t.current_status, t.reopen_count, t.requester_id,
                       p.player_status
                FROM public.tickets t
                LEFT JOIN public.players p ON t.player_id = p.id
                WHERE t.id = %s;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            if current_user["role"] == "CUSTOMER" and ticket["requester_id"] != current_user["id"]:
                raise HTTPException(status_code=403, detail="You can only reopen your own tickets")

            if ticket["player_status"] == "SUSPENDED" or ticket["current_status"] == "SUSPENDED":
                raise HTTPException(
                    status_code=403,
                    detail="Tickets belonging to a suspended player cannot be reopened.",
                )

            if ticket["current_status"] not in ("RESOLVED", "CLOSED", "REJECTED"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Ticket in status '{ticket['current_status']}' cannot be reopened",
                )

            if ticket["reopen_count"] >= 3:
                raise HTTPException(
                    status_code=400,
                    detail="Maximum reopen limit (3) reached for this ticket",
                )

            next_reopen_count = ticket["reopen_count"] + 1
            prev_status = ticket["current_status"]

            cur.execute(
                """
                UPDATE public.tickets
                SET current_status = 'REOPENED',
                    reopen_count = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING id, code, current_status, reopen_count, suspended_appeal_attempts, updated_at;
                """,
                (next_reopen_count, ticket_id),
            )
            updated = cur.fetchone()

            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, 'REOPEN', %s, 'REOPENED', %s);
                """,
                (ticket_id, current_user["id"], prev_status, payload.reason.strip()),
            )

            _create_notification(
                cur,
                ticket["requester_id"],
                ticket_id,
                f"Ticket {ticket['code']} reopened ({next_reopen_count}/3).",
            )

        conn.commit()
        return updated
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error reopening ticket", exc)
    finally:
        conn.close()


@router.patch("/{ticket_id}/status")
def update_ticket_status(
    ticket_id: int,
    payload: TicketStatusUpdate,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ("HELPER", "ADMIN"):
        raise HTTPException(status_code=403, detail="Only HELPER or ADMIN can update ticket status")

    if payload.suspend_requester_account and current_user["role"] != "ADMIN":
        raise HTTPException(status_code=403, detail="Only ADMIN can suspend a user account")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, code, current_status, requester_id
                FROM public.tickets
                WHERE id = %s;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            prev_status = ticket["current_status"]

            # Validacion de transiciones: antes un HELPER podia pasar cualquier ticket a
            # cualquier estado (por ejemplo CLOSED -> IN_PROGRESS, esquivando el limite de 3
            # reaperturas, o sacar un ticket de SUSPENDED mientras el jugador seguia suspendido).
            allowed = ALLOWED_TRANSITIONS.get(prev_status, set())
            if payload.new_status not in allowed:
                if prev_status == "SUSPENDED":
                    detail = "Ticket is SUSPENDED because its player is suspended; change the player status instead."
                elif prev_status in ("CLOSED", "REJECTED", "RESOLVED") and not allowed:
                    detail = f"Ticket in status '{prev_status}' can only be reopened through /reopen"
                else:
                    detail = (
                        f"Cannot change status from '{prev_status}' to '{payload.new_status}'. "
                        f"Allowed: {', '.join(sorted(allowed)) or 'none'}"
                    )
                raise HTTPException(status_code=400, detail=detail)

            if payload.suspend_requester_account and ticket["requester_id"] == current_user["id"]:
                raise HTTPException(status_code=400, detail="You cannot suspend your own account")

            final_res = (
                payload.reason_or_note.strip()
                if payload.new_status in ("RESOLVED", "CLOSED", "REJECTED")
                else None
            )

            cur.execute(
                """
                UPDATE public.tickets
                SET current_status = %s,
                    assignee_id = COALESCE(assignee_id, %s),
                    final_resolution = COALESCE(%s, final_resolution),
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING id, code, current_status, assignee_id, final_resolution,
                          suspended_appeal_attempts, updated_at;
                """,
                (payload.new_status, current_user["id"], final_res, ticket_id),
            )
            updated = cur.fetchone()

            event_type = "CLOSE" if payload.new_status == "CLOSED" else "STATUS_CHANGE"
            cur.execute(
                """
                INSERT INTO public.ticket_history (
                    ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note
                )
                VALUES (%s, %s, %s, %s, %s, %s);
                """,
                (
                    ticket_id,
                    current_user["id"],
                    event_type,
                    prev_status,
                    payload.new_status,
                    payload.reason_or_note.strip(),
                ),
            )

            suspended_user = False
            if payload.suspend_requester_account:
                reason = (payload.suspension_reason or payload.reason_or_note).strip()
                cur.execute(
                    """
                    UPDATE public.users
                    SET account_status = 'SUSPENDED',
                        status_reason = %s
                    WHERE id = %s;
                    """,
                    (reason, ticket["requester_id"]),
                )
                suspended_user = True
                # Antes el usuario suspendido no recibia ningun aviso de su suspension.
                _create_notification(
                    cur,
                    ticket["requester_id"],
                    ticket_id,
                    f"Your support account has been suspended. Reason: {reason}",
                )

            _create_notification(
                cur,
                ticket["requester_id"],
                ticket_id,
                f"Ticket {ticket['code']} status changed to {payload.new_status}.",
            )

        conn.commit()
        return {**updated, "requester_suspended": suspended_user}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating ticket status", exc)
    finally:
        conn.close()


@router.patch("/players/{player_id}/status")
def update_player_status(
    player_id: int,
    payload: PlayerStatusUpdate,
    current_user: dict = Depends(get_current_user),
):
    if current_user["role"] not in ("HELPER", "ADMIN"):
        raise HTTPException(status_code=403, detail="Only HELPER or ADMIN can update player status")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, player_status
                FROM public.players
                WHERE id = %s
                FOR UPDATE;
                """,
                (player_id,),
            )
            current_player = cur.fetchone()
            if not current_player:
                raise HTTPException(status_code=404, detail="Player not found")
            previous_player_status = current_player["player_status"]

            cur.execute(
                """
                UPDATE public.players
                SET player_status = %s,
                    status_reason = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING id, player_code, nickname, game_username, player_status, status_reason, updated_at;
                """,
                (payload.player_status, payload.status_reason, player_id),
            )
            player = cur.fetchone()

            # Antes se sincronizaban los tickets en CUALQUIER cambio de estado (ACTIVE -> IN_REST,
            # por ejemplo), reiniciando el contador de apelaciones y "restaurando" tickets que
            # el jugador nunca habia dejado suspendidos. Ahora solo cuando se ENTRA o se SALE
            # de SUSPENDED.
            was_suspended = previous_player_status == "SUSPENDED"
            is_suspended = payload.player_status == "SUSPENDED"
            synced_tickets = 0
            if was_suspended != is_suspended:
                synced_tickets = _sync_tickets_with_player_status(
                    cur,
                    current_user["id"],
                    player["id"],
                    player["nickname"],
                    payload.player_status,
                    payload.status_reason,
                )

            notified_users: list[int] = []
            if is_suspended and not was_suspended:
                cur.execute(
                    """
                    SELECT DISTINCT t.requester_id, t.id AS ticket_id
                    FROM public.tickets t
                    WHERE t.player_id = %s;
                    """,
                    (player["id"],),
                )
                linked_accounts = cur.fetchall()
                notification_text = f"The game user {player['nickname']} was suspended."
                for acc in linked_accounts:
                    _create_notification(
                        cur,
                        acc["requester_id"],
                        acc["ticket_id"],
                        notification_text,
                    )
                    if acc["requester_id"] not in notified_users:
                        notified_users.append(acc["requester_id"])

        conn.commit()
        return {
            **player,
            "previous_player_status": previous_player_status,
            "synced_tickets": synced_tickets,
            "notified_support_user_ids": notified_users,
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating player status", exc)
    finally:
        conn.close()