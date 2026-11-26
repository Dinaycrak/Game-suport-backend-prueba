from fastapi import APIRouter, Depends, HTTPException, Query, status
from app.db import get_connection
from app.dependencies import get_current_user
from app.errors import server_error

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get("/")
def list_user_notifications(
    only_unread: bool = False,
    limit: int = Query(default=200, ge=1, le=500),
    current_user: dict = Depends(get_current_user),
):
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, ticket_id, message, is_read, created_at
                FROM public.notifications
                WHERE user_id = %s
                  AND (NOT %s OR is_read = FALSE)
                ORDER BY created_at DESC, id DESC
                LIMIT %s;
                """,
                (current_user["id"], only_unread, limit),
            )
            rows = cur.fetchall()

            # Se cuenta aparte para que el numero de no leidas sea real aunque
            # la lista este recortada por "limit" o filtrada por "only_unread".
            cur.execute(
                "SELECT COUNT(*) AS c FROM public.notifications WHERE user_id = %s AND is_read = FALSE;",
                (current_user["id"],),
            )
            unread_count = cur.fetchone()["c"]

        notifications = [
            {
                "id": r["id"],
                "ticket_id": r["ticket_id"],
                "message": r["message"],
                "is_read": r["is_read"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
            for r in rows
        ]

        return {
            "total": len(notifications),
            "unread_count": unread_count,
            "notifications": notifications,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise server_error("Error fetching notifications", exc)
    finally:
        if conn is not None:
            conn.close()


@router.patch("/read-all")
def mark_all_notifications_as_read(current_user: dict = Depends(get_current_user)):
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.notifications
                SET is_read = TRUE
                WHERE user_id = %s AND is_read = FALSE
                RETURNING id;
                """,
                (current_user["id"],),
            )
            updated_rows = cur.fetchall()
        conn.commit()
        return {
            "message": "All pending notifications marked as read",
            "updated_count": len(updated_rows),
        }
    except HTTPException:
        if conn is not None:
            conn.rollback()
        raise
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        raise server_error("Error marking notifications as read", exc)
    finally:
        if conn is not None:
            conn.close()


@router.patch("/{notification_id}/read")
def mark_notification_as_read(
    notification_id: int,
    current_user: dict = Depends(get_current_user),
):
    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.notifications
                SET is_read = TRUE
                WHERE id = %s AND user_id = %s
                RETURNING id, is_read;
                """,
                (notification_id, current_user["id"]),
            )
            updated = cur.fetchone()
            if not updated:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Notification not found or access denied",
                )
        conn.commit()
        return {
            "message": "Notification marked as read",
            "id": updated["id"],
            "is_read": updated["is_read"],
        }
    except HTTPException:
        if conn is not None:
            conn.rollback()
        raise
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        raise server_error("Error updating notification", exc)
    finally:
        if conn is not None:
            conn.close()