from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints

from app.common import (
    ADMIN_ROLES,
    MAX_ACTIVE_TICKETS_PER_HELPER,
    ROLE_RANK,
    STAFF_ROLES,
    create_notification,
    set_user_status,
)
from app.db import get_connection
from app.dependencies import get_current_user, require_roles
from app.errors import server_error

router = APIRouter(prefix="/tickets", tags=["Tickets"])

PriorityType = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
# SUSPENDED y REOPENED no se piden a mano: SUSPENDED lo maneja el sistema segun el estado
# del jugador y REOPENED nace de POST /tickets/{id}/reopen. ASSIGNED nace de /assign.
StaffStatusType = Literal["IN_PROGRESS", "RESOLVED", "REJECTED", "CLOSED"]
PlayerStatusType = Literal["ACTIVE", "IN_REST", "BLOCKED", "SUSPENDED"]
TicketStatusType = Literal[
    "REGISTERED", "ASSIGNED", "IN_PROGRESS", "RESOLVED",
    "CLOSED", "REJECTED", "REOPENED", "SUSPENDED",
]

# Transiciones permitidas en PATCH /tickets/{id}/status.
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "REGISTERED": {"REJECTED"},
    "ASSIGNED": {"IN_PROGRESS", "RESOLVED", "REJECTED", "CLOSED"},
    "IN_PROGRESS": {"RESOLVED", "REJECTED", "CLOSED"},
    "REOPENED": {"IN_PROGRESS", "RESOLVED", "REJECTED", "CLOSED"},
    "RESOLVED": {"CLOSED"},
    "REJECTED": {"CLOSED"},
    "CLOSED": set(),      # cierre definitivo: unico estado que libera el cupo del HELPER
    "SUSPENDED": set(),   # congelado por la sancion del jugador
}

# Estados en los que NO se puede asignar un ticket (terminados o congelados).
NON_ASSIGNABLE_STATUSES = ("RESOLVED", "REJECTED", "CLOSED", "SUSPENDED")

# Estados desde los que el solicitante puede pedir una reapertura.
REOPENABLE_STATUSES = ("RESOLVED", "REJECTED")
MAX_REOPENS = 3
MAX_SUSPENDED_APPEAL_ATTEMPTS = 3

# Prefijo de las notas que genera el sistema al rechazar un intento de apelacion sobre un
# jugador suspendido. Esos eventos NO cuentan como "apelacion real" en la regla del duplicado.
REJECTED_APPEAL_PREFIX = "Rejected appeal attempt"

# strip_whitespace: "   " ya no pasa min_length para luego quedar vacio y romper el CHECK de
# ticket_history.reason_or_note (que antes terminaba en error 500).
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=150)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=4000)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]


class TicketCreate(BaseModel):
    title: Title
    description: Description
    category_id: int = Field(..., gt=0)
    player_code: str = Field(..., min_length=10, max_length=10)
    priority: PriorityType = "MEDIUM"


class TicketAssign(BaseModel):
    assignee_id: int = Field(..., gt=0)
    note: Note


class TicketNoteCreate(BaseModel):
    note: Note
    is_appeal: bool = False


class TicketReopen(BaseModel):
    reason: Note


class TicketStatusUpdate(BaseModel):
    new_status: StaffStatusType
    reason_or_note: Note
    final_resolution: Note | None = None
    suspend_requester_account: bool = False
    suspension_reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)] | None = None


class PlayerStatusUpdate(BaseModel):
    player_status: PlayerStatusType
    status_reason: Note


TICKET_COLUMNS = """
    id, code, title, description, priority, current_status, final_resolution,
    requester_id, assignee_id, category_id, player_id, reopen_count,
    suspended_appeal_attempts, created_at, updated_at
"""


# ===========================================================================
# Helpers internos
# ===========================================================================
def _insert_ticket(
    cur: psycopg.Cursor,
    *,
    title: str,
    description: str,
    priority: str,
    status: str,
    final_resolution: str | None,
    requester_id: int,
    category_id: int,
    player_id: int,
    attempts: int = 0,
) -> dict:
    """Inserta un ticket SIN la columna code: el trigger de la base la genera como TCK-XXXXX."""
    cur.execute(
        f"""
        INSERT INTO public.tickets (
            title, description, priority, current_status, final_resolution,
            requester_id, category_id, player_id, reopen_count, suspended_appeal_attempts
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, %s)
        RETURNING {TICKET_COLUMNS};
        """,
        (title, description, priority, status, final_resolution,
         requester_id, category_id, player_id, attempts),
    )
    return cur.fetchone()


def _add_history(
    cur: psycopg.Cursor,
    ticket_id: int,
    actor_id: int,
    event_type: str,
    previous_status: str | None,
    new_status: str,
    note: str,
) -> None:
    cur.execute(
        """
        INSERT INTO public.ticket_history
            (ticket_id, actor_id, event_type, previous_status, new_status, reason_or_note)
        VALUES (%s, %s, %s, %s, %s, %s);
        """,
        (ticket_id, actor_id, event_type, previous_status, new_status, note),
    )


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


def _current_suspended_attempts(cur: psycopg.Cursor, player_id: int) -> int:
    cur.execute(
        "SELECT COALESCE(MAX(suspended_appeal_attempts), 0) AS n FROM public.tickets WHERE player_id = %s;",
        (player_id,),
    )
    return int(cur.fetchone()["n"])


def _record_rejected_appeal_attempt(
    cur: psycopg.Cursor,
    actor_id: int,
    category_id: int,
    player: dict,
    title: str,
    description: str,
    existing_ticket_id: int | None = None,
) -> int:
    """Registra un intento de apelacion RECHAZADO sobre un jugador SUSPENDED y devuelve
    el numero de intento (1, 2 o 3). El contador se mantiene igual en todos los tickets del jugador."""
    # El contador es por jugador (compartido por todas las cuentas de soporte) y la base solo
    # admite 0..3, asi que se topa en 3: con 3 la cuenta que intenta ya queda suspendida.
    attempt = min(_current_suspended_attempts(cur, player["id"]) + 1, MAX_SUSPENDED_APPEAL_ATTEMPTS)

    if existing_ticket_id is not None:
        ticket_id = existing_ticket_id
        _add_history(
            cur, ticket_id, actor_id, "APPEAL", "SUSPENDED", "SUSPENDED",
            f"{REJECTED_APPEAL_PREFIX} ({attempt}/3) for suspended player {player['player_code']}: {description.strip()}",
        )
    else:
        ticket = _insert_ticket(
            cur,
            title=title,
            description=description,
            priority="LOW",
            status="REJECTED",
            final_resolution=f"Rejected suspended player appeal attempt ({attempt}/3).",
            requester_id=actor_id,
            category_id=category_id,
            player_id=player["id"],
            attempts=attempt,
        )
        ticket_id = ticket["id"]
        _add_history(
            cur, ticket_id, actor_id, "APPEAL", None, "REJECTED",
            f"{REJECTED_APPEAL_PREFIX} ({attempt}/3) for suspended player {player['player_code']}.",
        )

    cur.execute(
        """
        UPDATE public.tickets
        SET suspended_appeal_attempts = %s
        WHERE player_id = %s;
        """,
        (attempt, player["id"]),
    )
    return attempt


def _suspend_support_account(
    conn: psycopg.Connection,
    cur: psycopg.Cursor,
    user_id: int,
    reason: str,
    notification: str,
) -> None:
    """Sancion automatica: suspende la cuenta de soporte, deja rastro en
    user_status_history (changed_by = NULL, o sea el sistema) y CONFIRMA la transaccion
    para que la sancion persista aunque la peticion termine con 403."""
    set_user_status(cur, user_id, "SUSPENDED", reason, None)
    create_notification(cur, user_id, None, notification)
    conn.commit()


def _handle_appeal_rules(
    conn: psycopg.Connection,
    cur: psycopg.Cursor,
    *,
    actor_id: int,
    player: dict,
    category_id: int,
    title: str,
    description: str,
    existing_ticket_id: int | None,
) -> None:
    """Reglas de apelacion segun el estado del jugador. Lanza HTTPException(403) cuando
    la apelacion no procede; si no lanza nada, la apelacion es valida."""
    status = player["player_status"]
    code = player["player_code"]

    if status == "SUSPENDED":
        attempt = _record_rejected_appeal_attempt(
            cur, actor_id, category_id, player, title, description, existing_ticket_id
        )
        if attempt >= MAX_SUSPENDED_APPEAL_ATTEMPTS:
            _suspend_support_account(
                conn, cur, actor_id,
                f"Attempted a third appeal for suspended player {code} after two previous rejected attempts.",
                f"Support account suspended: 3rd appeal attempted for suspended player {code}.",
            )
            raise HTTPException(
                status_code=403,
                detail="Third appeal attempt for a suspended player rejected. Your support account has been suspended.",
            )
        conn.commit()
        raise HTTPException(
            status_code=403,
            detail=(
                f"Suspended players cannot be appealed. Appeal attempt rejected "
                f"({attempt}/3 before support account suspension)."
            ),
        )

    if _player_already_appealed(cur, player["id"]):
        _suspend_support_account(
            conn, cur, actor_id,
            f"Attempted a second appeal for player {code} after it was already appealed.",
            f"Support account suspended: duplicate appeal attempted for player {code}.",
        )
        raise HTTPException(
            status_code=403,
            detail="This player ban/block has already been appealed. Your support account has been suspended.",
        )


def _sync_tickets_with_player_status(
    cur: psycopg.Cursor,
    actor_id: int,
    player_id: int,
    nickname: str,
    new_player_status: str,
    status_reason: str,
) -> int:
    """Se llama SOLO al entrar o salir de SUSPENDED.
    Entrar: todos los tickets del jugador pasan a SUSPENDED (se guarda el estado previo en el historial).
    Salir: vuelven a su estado previo y se reinicia el contador de intentos de apelacion."""
    affected = 0

    if new_player_status == "SUSPENDED":
        cur.execute(
            "SELECT id, current_status FROM public.tickets WHERE player_id = %s AND current_status <> 'SUSPENDED';",
            (player_id,),
        )
        for t in cur.fetchall():
            cur.execute(
                "UPDATE public.tickets SET current_status = 'SUSPENDED', updated_at = CURRENT_TIMESTAMP WHERE id = %s;",
                (t["id"],),
            )
            _add_history(
                cur, t["id"], actor_id, "STATUS_CHANGE", t["current_status"], "SUSPENDED",
                f"Ticket set to SUSPENDED because player {nickname} was suspended: {status_reason}",
            )
            affected += 1
        return affected

    cur.execute("UPDATE public.tickets SET suspended_appeal_attempts = 0 WHERE player_id = %s;", (player_id,))
    cur.execute(
        "SELECT id FROM public.tickets WHERE player_id = %s AND current_status = 'SUSPENDED';",
        (player_id,),
    )
    for t in cur.fetchall():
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
        restored = prev_row["previous_status"] if prev_row else "REGISTERED"
        cur.execute(
            "UPDATE public.tickets SET current_status = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s;",
            (restored, t["id"]),
        )
        _add_history(
            cur, t["id"], actor_id, "STATUS_CHANGE", "SUSPENDED", restored,
            f"Ticket restored from SUSPENDED to {restored} after player {nickname} changed status to {new_player_status}.",
        )
        affected += 1
    return affected


# ===========================================================================
# Crear ticket
# ===========================================================================
@router.post("", status_code=201)
def create_ticket(
    payload: TicketCreate,
    current_user: dict = Depends(get_current_user),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, is_active, is_appeal, is_activation FROM public.categories WHERE id = %s;",
                (payload.category_id,),
            )
            category = cur.fetchone()
            if not category or not category["is_active"]:
                raise HTTPException(status_code=400, detail="Invalid or inactive category")

            # FOR UPDATE: serializa las peticiones sobre el mismo jugador (evita dos apelaciones simultaneas).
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

            # El TIPO de peticion lo define la categoria (is_appeal / is_activation),
            # no lo que diga el cliente.
            is_appeal = category["is_appeal"]
            is_activation = category["is_activation"]
            status = player["player_status"]

            if status == "IN_REST" and not is_activation:
                raise HTTPException(
                    status_code=403,
                    detail="Players in IN_REST can only submit activation requests.",
                )
            if is_activation and status != "IN_REST":
                raise HTTPException(
                    status_code=403,
                    detail="Activation requests are only allowed for players in IN_REST status.",
                )
            if status == "SUSPENDED" and not is_appeal:
                raise HTTPException(
                    status_code=403,
                    detail="Suspended players can only submit appeal requests.",
                )

            if is_appeal:
                _handle_appeal_rules(
                    conn, cur,
                    actor_id=current_user["id"],
                    player=player,
                    category_id=category["id"],
                    title=payload.title,
                    description=payload.description,
                    existing_ticket_id=None,
                )

            ticket = _insert_ticket(
                cur,
                title=payload.title,
                description=payload.description,
                priority=payload.priority,
                status="REGISTERED",
                final_resolution=None,
                requester_id=current_user["id"],
                category_id=category["id"],
                player_id=player["id"],
            )
            _add_history(
                cur, ticket["id"], current_user["id"],
                "APPEAL" if is_appeal else "CREATION",
                None, "REGISTERED",
                f"Ticket created for {player['nickname']} ({player['player_code']}) in {category['name']}",
            )
            create_notification(
                cur, current_user["id"], ticket["id"],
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


# ===========================================================================
# Consultar tickets
# ===========================================================================
@router.get("")
def list_tickets(
    status: TicketStatusType | None = None,
    priority: PriorityType | None = None,
    category_id: int | None = Query(default=None, gt=0),
    player_code: str | None = Query(default=None, min_length=1, max_length=10),
    assignee_id: int | None = Query(default=None, gt=0),
    unassigned: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    where: list[str] = []
    params: list = []

    # CUSTOMER solo ve sus tickets; el staff ve la bandeja general.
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
    if not is_customer:
        if assignee_id:
            where.append("t.assignee_id = %s")
            params.append(assignee_id)
        if unassigned:
            where.append("t.assignee_id IS NULL")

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
                       c.is_appeal AS category_is_appeal, c.is_activation AS category_is_activation,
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


# ===========================================================================
# Asignacion manual (ADMIN / OWNER) y autoasignacion
# ===========================================================================
@router.post("/auto-assign")
def auto_assign_tickets(
    current_user: dict = Depends(require_roles(*ADMIN_ROLES)),
):
    """Reparte los tickets sin responsable (REGISTERED o REOPENED sin asignado) por orden de
    llegada, siempre al HELPER con MENOR carga, hasta MAX_ACTIVE_TICKETS_PER_HELPER (3) tickets
    activos por HELPER. Los tickets que no caben quedan pendientes."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # Candado: dos autoasignaciones simultaneas no deben repartir el mismo cupo.
            cur.execute("SELECT pg_advisory_xact_lock(84217001);")

            cur.execute(
                """
                SELECT id, code, requester_id, current_status
                FROM public.tickets
                WHERE current_status IN ('REGISTERED', 'REOPENED')
                  AND assignee_id IS NULL
                ORDER BY created_at ASC, id ASC
                FOR UPDATE;
                """
            )
            pending = cur.fetchall()

            cur.execute(
                """
                SELECT u.id, u.full_name,
                       (SELECT COUNT(*) FROM public.tickets t
                        WHERE t.assignee_id = u.id AND t.current_status <> 'CLOSED') AS load
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE r.name = 'HELPER' AND u.account_status = 'ACTIVE'
                ORDER BY u.id;
                """
            )
            helpers = [dict(h) for h in cur.fetchall()]

            assigned = []
            for ticket in pending:
                candidates = [h for h in helpers if h["load"] < MAX_ACTIVE_TICKETS_PER_HELPER]
                if not candidates:
                    break
                chosen = min(candidates, key=lambda h: (h["load"], h["id"]))

                cur.execute(
                    """
                    UPDATE public.tickets
                    SET assignee_id = %s, current_status = 'ASSIGNED', updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s;
                    """,
                    (chosen["id"], ticket["id"]),
                )
                chosen["load"] += 1
                _add_history(
                    cur, ticket["id"], current_user["id"], "ASSIGNMENT",
                    ticket["current_status"], "ASSIGNED",
                    f"Auto-assigned to {chosen['full_name']} (active tickets: {chosen['load']}/{MAX_ACTIVE_TICKETS_PER_HELPER}).",
                )
                create_notification(
                    cur, ticket["requester_id"], ticket["id"],
                    f"Ticket {ticket['code']} was assigned to support.",
                )
                create_notification(
                    cur, chosen["id"], ticket["id"],
                    f"Ticket {ticket['code']} was assigned to you.",
                )
                assigned.append(
                    {
                        "ticket_id": ticket["id"],
                        "code": ticket["code"],
                        "assignee_id": chosen["id"],
                        "assignee_name": chosen["full_name"],
                    }
                )

        conn.commit()
        return {
            "assigned_count": len(assigned),
            "pending_unassigned": len(pending) - len(assigned),
            "assigned": assigned,
            "helper_workload": [
                {"helper_id": h["id"], "helper": h["full_name"], "active_tickets": h["load"],
                 "capacity": MAX_ACTIVE_TICKETS_PER_HELPER}
                for h in helpers
            ],
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error auto-assigning tickets", exc)
    finally:
        conn.close()


@router.post("/{ticket_id}/assign")
def assign_ticket(
    ticket_id: int,
    payload: TicketAssign,
    current_user: dict = Depends(require_roles(*ADMIN_ROLES)),
):
    """Asignacion manual a un HELPER activo. La hace el ADMIN/OWNER (un HELPER no se asigna tickets).
    La asignacion manual NO aplica el tope de 3: el administrador puede sobrecargar a proposito."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, code, requester_id, assignee_id, current_status
                FROM public.tickets
                WHERE id = %s
                FOR UPDATE;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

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
                (payload.assignee_id,),
            )
            assignee = cur.fetchone()
            if not assignee:
                raise HTTPException(status_code=404, detail="Assignee user not found")
            if assignee["role"] != "HELPER":
                raise HTTPException(status_code=400, detail="Tickets can only be assigned to HELPER accounts")
            if assignee["account_status"] != "ACTIVE":
                raise HTTPException(status_code=400, detail="Assignee account is not ACTIVE")

            previous = ticket["current_status"]
            cur.execute(
                f"""
                UPDATE public.tickets
                SET assignee_id = %s, current_status = 'ASSIGNED', updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING {TICKET_COLUMNS};
                """,
                (assignee["id"], ticket_id),
            )
            updated = cur.fetchone()
            _add_history(cur, ticket_id, current_user["id"], "ASSIGNMENT", previous, "ASSIGNED", payload.note)

            create_notification(cur, ticket["requester_id"], ticket_id, f"Ticket {ticket['code']} was assigned to support.")
            if assignee["id"] != ticket["requester_id"]:
                create_notification(cur, assignee["id"], ticket_id, f"Ticket {ticket['code']} was assigned to you.")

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


# ===========================================================================
# Notas / observaciones
# ===========================================================================
@router.post("/{ticket_id}/notes", status_code=201)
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
                SELECT id, code, title, description, requester_id, assignee_id, current_status,
                       category_id, player_id
                FROM public.tickets
                WHERE id = %s
                FOR UPDATE;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            if current_user["role"] == "CUSTOMER" and ticket["requester_id"] != current_user["id"]:
                raise HTTPException(status_code=403, detail="You can only add notes to your own tickets")

            event_type = "OBSERVATION"
            if payload.is_appeal:
                if not ticket["player_id"]:
                    raise HTTPException(status_code=400, detail="This ticket has no player to appeal")
                # Bloquea la fila del jugador y lee su estado ACTUAL.
                cur.execute(
                    "SELECT id, player_code, player_status FROM public.players WHERE id = %s FOR UPDATE;",
                    (ticket["player_id"],),
                )
                player = cur.fetchone()
                if player["player_status"] == "IN_REST":
                    raise HTTPException(
                        status_code=403,
                        detail="Players in IN_REST can only submit activation requests.",
                    )
                _handle_appeal_rules(
                    conn, cur,
                    actor_id=current_user["id"],
                    player=player,
                    category_id=ticket["category_id"],
                    title=ticket["title"],
                    description=payload.note,
                    existing_ticket_id=ticket_id,
                )
                event_type = "APPEAL"

            current = ticket["current_status"]
            _add_history(cur, ticket_id, current_user["id"], event_type, current, current, payload.note)
            cur.execute("UPDATE public.tickets SET updated_at = CURRENT_TIMESTAMP WHERE id = %s;", (ticket_id,))

            # Avisa a la otra parte: si escribe el solicitante, al responsable; si no, al solicitante.
            if current_user["id"] == ticket["requester_id"]:
                if ticket["assignee_id"]:
                    create_notification(cur, ticket["assignee_id"], ticket_id,
                                        f"New note on ticket {ticket['code']}.")
            else:
                create_notification(cur, ticket["requester_id"], ticket_id,
                                    f"New note on ticket {ticket['code']}.")

        conn.commit()
        return {"ticket_id": ticket_id, "event_type": event_type, "current_status": current, "note": payload.note}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error adding note", exc)
    finally:
        conn.close()


# ===========================================================================
# Reapertura (solo el solicitante)
# ===========================================================================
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
                SELECT t.id, t.code, t.requester_id, t.assignee_id, t.current_status,
                       t.reopen_count, p.player_status
                FROM public.tickets t
                LEFT JOIN public.players p ON t.player_id = p.id
                WHERE t.id = %s
                FOR UPDATE OF t;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            if ticket["requester_id"] != current_user["id"]:
                raise HTTPException(status_code=403, detail="Only the ticket requester can request a reopen")

            if ticket["current_status"] == "SUSPENDED" or ticket["player_status"] == "SUSPENDED":
                raise HTTPException(status_code=403, detail="Tickets of a suspended player cannot be reopened")

            if ticket["current_status"] not in REOPENABLE_STATUSES:
                raise HTTPException(
                    status_code=400,
                    detail="Only RESOLVED or REJECTED tickets can be reopened (CLOSED is definitive)",
                )

            # Un intento de apelacion rechazado sobre un jugador suspendido no puede "revivirse":
            # seria una forma de saltarse la regla de apelacion unica.
            cur.execute(
                """
                SELECT 1 FROM public.ticket_history
                WHERE ticket_id = %s AND event_type = 'APPEAL' AND reason_or_note LIKE %s
                LIMIT 1;
                """,
                (ticket_id, REJECTED_APPEAL_PREFIX + "%"),
            )
            if cur.fetchone():
                raise HTTPException(status_code=400, detail="Rejected appeal attempts cannot be reopened")

            if ticket["reopen_count"] >= MAX_REOPENS:
                raise HTTPException(status_code=400, detail=f"Reopen limit reached ({MAX_REOPENS})")

            previous = ticket["current_status"]
            cur.execute(
                f"""
                UPDATE public.tickets
                SET current_status = 'REOPENED',
                    reopen_count = reopen_count + 1,
                    final_resolution = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING {TICKET_COLUMNS};
                """,
                (ticket_id,),
            )
            updated = cur.fetchone()
            _add_history(
                cur, ticket_id, current_user["id"], "REOPEN", previous, "REOPENED",
                f"{payload.reason} (reopen {updated['reopen_count']}/{MAX_REOPENS})",
            )
            if ticket["assignee_id"]:
                create_notification(cur, ticket["assignee_id"], ticket_id, f"Ticket {ticket['code']} was reopened.")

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


# ===========================================================================
# Cambio de estado del ticket (HELPER asignado / ADMIN / OWNER)
# ===========================================================================
@router.patch("/{ticket_id}/status")
def update_ticket_status(
    ticket_id: int,
    payload: TicketStatusUpdate,
    current_user: dict = Depends(require_roles(*STAFF_ROLES)),
):
    actor_role = current_user["role"]
    if payload.suspend_requester_account and actor_role not in ADMIN_ROLES:
        raise HTTPException(status_code=403, detail="Only ADMIN or OWNER can suspend a user account")

    if payload.new_status == "RESOLVED" and not payload.final_resolution:
        raise HTTPException(status_code=400, detail="final_resolution is required to mark a ticket as RESOLVED")

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.id, t.code, t.requester_id, t.assignee_id, t.current_status,
                       t.final_resolution, ru.role_id, r.name AS requester_role
                FROM public.tickets t
                JOIN public.users ru ON t.requester_id = ru.id
                JOIN public.roles r ON ru.role_id = r.id
                WHERE t.id = %s
                FOR UPDATE OF t;
                """,
                (ticket_id,),
            )
            ticket = cur.fetchone()
            if not ticket:
                raise HTTPException(status_code=404, detail="Ticket not found")

            # Un HELPER no se asigna tickets (lo hace el ADMIN), asi que solo trabaja los suyos.
            if actor_role == "HELPER" and ticket["assignee_id"] != current_user["id"]:
                raise HTTPException(
                    status_code=403,
                    detail="HELPER can only change the status of tickets assigned to them",
                )

            prev_status = ticket["current_status"]
            allowed = ALLOWED_TRANSITIONS.get(prev_status, set())
            if payload.new_status not in allowed:
                if prev_status == "SUSPENDED":
                    detail = "Ticket is SUSPENDED because its player is suspended; change the player status instead."
                elif prev_status == "CLOSED":
                    detail = "Ticket is CLOSED and cannot be modified"
                else:
                    detail = (
                        f"Cannot change status from '{prev_status}' to '{payload.new_status}'. "
                        f"Allowed: {', '.join(sorted(allowed)) or 'none'}"
                    )
                raise HTTPException(status_code=400, detail=detail)

            # Resolucion final: se fija al RESOLVER o RECHAZAR; al CERRAR se conserva la que ya tenia.
            if payload.new_status == "RESOLVED":
                final_resolution = payload.final_resolution
            elif payload.new_status == "REJECTED":
                final_resolution = payload.final_resolution or payload.reason_or_note
            elif payload.new_status == "CLOSED":
                final_resolution = ticket["final_resolution"] or payload.final_resolution or payload.reason_or_note
            else:
                final_resolution = ticket["final_resolution"]

            requester_suspended = False
            if payload.suspend_requester_account:
                if ticket["requester_id"] == current_user["id"]:
                    raise HTTPException(status_code=400, detail="You cannot suspend your own account")
                if ROLE_RANK[ticket["requester_role"]] >= ROLE_RANK[actor_role]:
                    raise HTTPException(
                        status_code=403,
                        detail=f"{actor_role} cannot suspend {ticket['requester_role']} accounts",
                    )

            cur.execute(
                f"""
                UPDATE public.tickets
                SET current_status = %s, final_resolution = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING {TICKET_COLUMNS};
                """,
                (payload.new_status, final_resolution, ticket_id),
            )
            updated = cur.fetchone()

            _add_history(
                cur, ticket_id, current_user["id"],
                "CLOSE" if payload.new_status == "CLOSED" else "STATUS_CHANGE",
                prev_status, payload.new_status, payload.reason_or_note,
            )
            create_notification(
                cur, ticket["requester_id"], ticket_id,
                f"Ticket {ticket['code']} changed from {prev_status} to {payload.new_status}.",
            )

            if payload.suspend_requester_account:
                reason = payload.suspension_reason or f"Suspended by {actor_role} while handling ticket {ticket['code']}."
                previous_user_status = set_user_status(
                    cur, ticket["requester_id"], "SUSPENDED", reason, current_user["id"]
                )
                if previous_user_status != "SUSPENDED":
                    create_notification(
                        cur, ticket["requester_id"], ticket_id,
                        f"Your support account has been suspended. Reason: {reason}",
                    )
                requester_suspended = True

        conn.commit()
        return {**updated, "requester_suspended": requester_suspended}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating ticket status", exc)
    finally:
        conn.close()


# ===========================================================================
# Cambio de estado del jugador (HELPER / ADMIN / OWNER)
# ===========================================================================
@router.patch("/players/{player_id}/status")
def update_player_status(
    player_id: int,
    payload: PlayerStatusUpdate,
    current_user: dict = Depends(require_roles(*STAFF_ROLES)),
):
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, player_status FROM public.players WHERE id = %s FOR UPDATE;",
                (player_id,),
            )
            current_player = cur.fetchone()
            if not current_player:
                raise HTTPException(status_code=404, detail="Player not found")

            previous_status = current_player["player_status"]
            if previous_status == payload.player_status:
                raise HTTPException(status_code=400, detail=f"Player already has status {payload.player_status}")

            cur.execute(
                """
                UPDATE public.players
                SET player_status = %s, status_reason = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
                RETURNING id, player_code, nickname, game_username, player_status, status_reason, updated_at;
                """,
                (payload.player_status, payload.status_reason, player_id),
            )
            player = cur.fetchone()

            cur.execute(
                """
                INSERT INTO public.player_status_history
                    (player_id, previous_status, new_status, changed_by_user_id, reason)
                VALUES (%s, %s, %s, %s, %s);
                """,
                (player_id, previous_status, payload.player_status, current_user["id"], payload.status_reason),
            )

            # Los tickets solo se sincronizan al ENTRAR o SALIR de SUSPENDED.
            was_suspended = previous_status == "SUSPENDED"
            is_suspended = payload.player_status == "SUSPENDED"
            synced = 0
            if was_suspended != is_suspended:
                synced = _sync_tickets_with_player_status(
                    cur, current_user["id"], player["id"], player["nickname"],
                    payload.player_status, payload.status_reason,
                )

            notified: list[int] = []
            if is_suspended and not was_suspended:
                cur.execute(
                    """
                    SELECT DISTINCT requester_id
                    FROM public.tickets
                    WHERE player_id = %s AND current_status = 'SUSPENDED';
                    """,
                    (player_id,),
                )
                for row in cur.fetchall():
                    create_notification(
                        cur, row["requester_id"], None,
                        f"Player {player['nickname']} was suspended. Your related tickets were set to SUSPENDED.",
                    )
                    notified.append(row["requester_id"])

        conn.commit()
        return {
            **player,
            "previous_player_status": previous_status,
            "synced_tickets": synced,
            "notified_users": len(notified),
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise server_error("Error updating player status", exc)
    finally:
        conn.close()
