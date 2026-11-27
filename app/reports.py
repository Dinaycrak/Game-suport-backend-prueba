from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.common import ADMIN_ROLES, MAX_ACTIVE_TICKETS_PER_HELPER
from app.db import get_connection
from app.dependencies import require_roles

router = APIRouter(prefix="/reports", tags=["Reports"])


@router.get("/summary")
def reports_summary(
    date_from: date | None = Query(default=None, description="Desde (inclusive), por fecha de creacion del ticket"),
    date_to: date | None = Query(default=None, description="Hasta (inclusive)"),
    status: str | None = Query(default=None, max_length=20),
    priority: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] | None = None,
    category_id: int | None = Query(default=None, gt=0),
    assignee_id: int | None = Query(default=None, gt=0),
    period: Literal["day", "week", "month"] = "month",
    current_user: dict = Depends(require_roles(*ADMIN_ROLES)),
):
    """Metricas agregadas de tickets: por estado, prioridad, categoria, responsable
    y periodo. Todos los filtros son opcionales y se combinan."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="date_from must be before or equal to date_to")

    where, params = [], []
    if date_from:
        where.append("t.created_at >= %s")
        params.append(date_from)
    if date_to:
        # date_to es inclusivo: se compara contra el inicio del dia siguiente
        where.append("t.created_at < %s")
        params.append(date_to + timedelta(days=1))
    if status:
        where.append("t.current_status = %s")
        params.append(status.upper())
    if priority:
        where.append("t.priority = %s")
        params.append(priority)
    if category_id:
        where.append("t.category_id = %s")
        params.append(category_id)
    if assignee_id:
        where.append("t.assignee_id = %s")
        params.append(assignee_id)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    p = tuple(params)

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS total FROM public.tickets t {where_sql};", p)
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT t.current_status AS status, COUNT(*) AS total
                FROM public.tickets t {where_sql}
                GROUP BY t.current_status ORDER BY total DESC, status;
                """,
                p,
            )
            by_status = cur.fetchall()

            cur.execute(
                f"""
                SELECT t.priority, COUNT(*) AS total
                FROM public.tickets t {where_sql}
                GROUP BY t.priority
                ORDER BY CASE t.priority WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2
                                         WHEN 'MEDIUM' THEN 3 ELSE 4 END;
                """,
                p,
            )
            by_priority = cur.fetchall()

            cur.execute(
                f"""
                SELECT c.id AS category_id, c.name AS category, COUNT(*) AS total
                FROM public.tickets t
                JOIN public.categories c ON t.category_id = c.id
                {where_sql}
                GROUP BY c.id, c.name ORDER BY total DESC, c.name;
                """,
                p,
            )
            by_category = cur.fetchall()

            cur.execute(
                f"""
                SELECT t.assignee_id, COALESCE(u.full_name, 'Unassigned') AS assignee, COUNT(*) AS total
                FROM public.tickets t
                LEFT JOIN public.users u ON t.assignee_id = u.id
                {where_sql}
                GROUP BY t.assignee_id, u.full_name ORDER BY total DESC, assignee;
                """,
                p,
            )
            by_assignee = cur.fetchall()

            cur.execute(
                f"""
                SELECT to_char(date_trunc(%s, t.created_at), 'YYYY-MM-DD') AS period_start,
                       COUNT(*) AS total
                FROM public.tickets t {where_sql}
                GROUP BY 1 ORDER BY 1;
                """,
                (period, *p),
            )
            by_period = cur.fetchall()

            # Carga actual de cada HELPER (independiente de los filtros): activos = no CLOSED.
            cur.execute(
                """
                SELECT u.id AS helper_id, u.full_name AS helper, u.account_status,
                       (SELECT COUNT(*) FROM public.tickets t
                        WHERE t.assignee_id = u.id AND t.current_status <> 'CLOSED') AS active_tickets
                FROM public.users u
                JOIN public.roles r ON u.role_id = r.id
                WHERE r.name = 'HELPER'
                ORDER BY u.id;
                """
            )
            helper_workload = cur.fetchall()
            for row in helper_workload:
                row["capacity"] = MAX_ACTIVE_TICKETS_PER_HELPER

        return {
            "filters": {
                "date_from": date_from,
                "date_to": date_to,
                "status": status.upper() if status else None,
                "priority": priority,
                "category_id": category_id,
                "assignee_id": assignee_id,
                "period": period,
            },
            "total": total,
            "by_status": by_status,
            "by_priority": by_priority,
            "by_category": by_category,
            "by_assignee": by_assignee,
            "by_period": by_period,
            "helper_workload": helper_workload,
        }
    finally:
        conn.close()
