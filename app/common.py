"""Piezas compartidas por varios routers: jerarquia de roles, notificaciones,
cambios de estado de cuentas y registros de historial."""
import psycopg

# Jerarquia: un rol solo puede gestionar cuentas de rango MENOR al suyo.
ROLE_RANK = {"CUSTOMER": 1, "HELPER": 2, "ADMIN": 3, "OWNER": 4}

STAFF_ROLES = ("HELPER", "ADMIN", "OWNER")
ADMIN_ROLES = ("ADMIN", "OWNER")

# Cupo de tickets activos (todo lo que no esta CLOSED) por HELPER en la autoasignacion.
MAX_ACTIVE_TICKETS_PER_HELPER = 3


def create_notification(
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


def set_user_status(
    cur: psycopg.Cursor,
    user_id: int,
    new_status: str,
    reason: str | None,
    changed_by_user_id: int | None,
) -> str | None:
    """Cambia account_status y deja rastro en user_status_history.

    changed_by_user_id = None significa sancion automatica del sistema.
    Devuelve el estado anterior, o None si el usuario no existe.
    """
    cur.execute(
        "SELECT account_status FROM public.users WHERE id = %s FOR UPDATE;",
        (user_id,),
    )
    row = cur.fetchone()
    if not row:
        return None
    previous = row["account_status"]

    cur.execute(
        """
        UPDATE public.users
        SET account_status = %s,
            status_reason = %s
        WHERE id = %s;
        """,
        (new_status, None if new_status == "ACTIVE" else reason, user_id),
    )
    if previous != new_status:
        cur.execute(
            """
            INSERT INTO public.user_status_history
                (user_id, previous_status, new_status, changed_by_user_id, reason)
            VALUES (%s, %s, %s, %s, %s);
            """,
            (
                user_id,
                previous,
                new_status,
                changed_by_user_id,
                reason or ("Account reactivated." if new_status == "ACTIVE" else "Account suspended."),
            ),
        )
    return previous


def record_user_role_change(
    cur: psycopg.Cursor,
    user_id: int,
    previous_role_id: int,
    new_role_id: int,
    changed_by_user_id: int,
    reason: str | None,
) -> None:
    """Deja rastro auditable en user_role_history al cambiar el rol de un usuario."""
    cur.execute(
        """
        INSERT INTO public.user_role_history
            (user_id, previous_role_id, new_role_id, changed_by_user_id, reason)
        VALUES (%s, %s, %s, %s, %s);
        """,
        (user_id, previous_role_id, new_role_id, changed_by_user_id, reason),
    )