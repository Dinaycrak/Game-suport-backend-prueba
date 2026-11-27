-- Indices recomendados (se pueden aplicar varias veces sin error).
-- PostgreSQL NO crea indices automaticos en las claves foraneas, y el backend
-- filtra constantemente por estas columnas.

CREATE INDEX IF NOT EXISTS idx_tickets_requester      ON public.tickets (requester_id);
CREATE INDEX IF NOT EXISTS idx_tickets_assignee       ON public.tickets (assignee_id, current_status);
CREATE INDEX IF NOT EXISTS idx_tickets_player         ON public.tickets (player_id);
CREATE INDEX IF NOT EXISTS idx_tickets_status         ON public.tickets (current_status, created_at);
CREATE INDEX IF NOT EXISTS idx_tickets_category       ON public.tickets (category_id);
CREATE INDEX IF NOT EXISTS idx_history_ticket         ON public.ticket_history (ticket_id, id);
CREATE INDEX IF NOT EXISTS idx_history_ticket_event   ON public.ticket_history (ticket_id, event_type);
CREATE INDEX IF NOT EXISTS idx_notifications_user     ON public.notifications (user_id, is_read, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_user_status_hist_user  ON public.user_status_history (user_id, id);
CREATE INDEX IF NOT EXISTS idx_player_status_hist_pl  ON public.player_status_history (player_id, id);
