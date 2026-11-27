-- =====================================================================
-- Seguridad en Supabase: activar Row Level Security (RLS) en TODAS las tablas
-- =====================================================================
-- Supabase expone las tablas del esquema "public" por su API REST. Con RLS
-- desactivado, cualquiera con la clave publica "anon" podria LEER esas tablas,
-- incluidas las columnas password_hash de users y players.
-- Este backend se conecta directo a PostgreSQL con el rol "postgres", que
-- ignora RLS: activar RLS sin politicas bloquea el acceso externo y NO afecta al backend.
-- Ejecutalo una vez en Supabase: SQL Editor -> pegar -> Run.

ALTER TABLE public.roles                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.users                 ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.user_status_history   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.players               ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.player_status_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.categories            ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tickets               ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.ticket_history        ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.notifications         ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.system_settings       ENABLE ROW LEVEL SECURITY;
