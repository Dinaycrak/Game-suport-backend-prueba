-- =====================================================================
-- MIGRACION v1 -> v2 (para la base que YA existe, p. ej. la de Supabase)
-- Se puede ejecutar varias veces sin romper nada (es idempotente).
-- Todo corre dentro de una transaccion: si algo falla, no se aplica nada.
-- Ejecutalo en Supabase: SQL Editor -> pegar -> Run.
-- =====================================================================
BEGIN;

-- 1) ROLES: agregar el rol OWNER ------------------------------------------------
DO $$
DECLARE c record;
BEGIN
  FOR c IN SELECT conname FROM pg_constraint
           WHERE conrelid = 'public.roles'::regclass AND contype = 'c' LOOP
    EXECUTE format('ALTER TABLE public.roles DROP CONSTRAINT %I', c.conname);
  END LOOP;
END $$;
ALTER TABLE public.roles
  ADD CONSTRAINT roles_name_check
  CHECK (name::text = ANY (ARRAY['CUSTOMER','HELPER','ADMIN','OWNER']::text[]));
INSERT INTO public.roles (name) VALUES ('OWNER') ON CONFLICT (name) DO NOTHING;

-- 2) USERS: BLOCKED deja de existir (la especificacion solo tiene ACTIVE y SUSPENDED) ---
UPDATE public.users
SET account_status = 'SUSPENDED',
    status_reason = COALESCE(status_reason, 'Migrated from BLOCKED status')
WHERE account_status = 'BLOCKED';

DO $$
DECLARE c record;
BEGIN
  FOR c IN SELECT conname FROM pg_constraint
           WHERE conrelid = 'public.users'::regclass AND contype = 'c' LOOP
    EXECUTE format('ALTER TABLE public.users DROP CONSTRAINT %I', c.conname);
  END LOOP;
END $$;
ALTER TABLE public.users
  ADD CONSTRAINT users_account_status_check
  CHECK (account_status::text = ANY (ARRAY['ACTIVE','SUSPENDED']::text[]));

-- 3) Solo puede existir un OWNER -------------------------------------------------------
CREATE OR REPLACE FUNCTION public.enforce_single_owner() RETURNS trigger AS $$
DECLARE
  owner_role_id integer;
BEGIN
  SELECT id INTO owner_role_id FROM public.roles WHERE name = 'OWNER';
  IF owner_role_id IS NOT NULL AND NEW.role_id = owner_role_id THEN
    -- Si el correo ya existe en OTRA fila, no es un OWNER nuevo: es un INSERT repetido que
    -- ON CONFLICT (email) DO NOTHING (o la restriccion UNIQUE) se encargan de descartar/rechazar.
    -- Sin esto, volver a correr el seed fallaba cuando el OWNER ya existia.
    IF EXISTS (SELECT 1 FROM public.users WHERE email = NEW.email AND id <> NEW.id) THEN
      RETURN NEW;
    END IF;
    -- el candado evita que dos inserciones simultaneas creen dos OWNER
    PERFORM pg_advisory_xact_lock(84217002);
    IF EXISTS (SELECT 1 FROM public.users WHERE role_id = owner_role_id AND id <> NEW.id) THEN
      RAISE EXCEPTION 'Only one OWNER user can exist' USING ERRCODE = '23505';
    END IF;
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_single_owner ON public.users;
CREATE TRIGGER trg_single_owner
  BEFORE INSERT OR UPDATE OF role_id ON public.users
  FOR EACH ROW EXECUTE FUNCTION public.enforce_single_owner();

-- 4) Tablas de historial nuevas -------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.user_status_history (
  id serial PRIMARY KEY,
  user_id integer NOT NULL REFERENCES public.users(id),
  previous_status character varying,
  new_status character varying NOT NULL
    CONSTRAINT user_status_history_new_status_check CHECK (new_status::text = ANY (ARRAY['ACTIVE','SUSPENDED']::text[])),
  changed_by_user_id integer REFERENCES public.users(id),
  reason text,
  changed_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS public.player_status_history (
  id serial PRIMARY KEY,
  player_id integer NOT NULL REFERENCES public.players(id),
  previous_status character varying,
  new_status character varying NOT NULL
    CONSTRAINT player_status_history_new_status_check CHECK (new_status::text = ANY (ARRAY['ACTIVE','IN_REST','BLOCKED','SUSPENDED']::text[])),
  changed_by_user_id integer REFERENCES public.users(id),
  reason text,
  changed_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- 5) CATEGORIES: banderas is_appeal / is_activation ------------------------------------
ALTER TABLE public.categories ADD COLUMN IF NOT EXISTS is_appeal boolean NOT NULL DEFAULT false;
ALTER TABLE public.categories ADD COLUMN IF NOT EXISTS is_activation boolean NOT NULL DEFAULT false;

-- Conserva el comportamiento anterior: lo que se detectaba por nombre pasa a ser bandera.
UPDATE public.categories SET is_appeal = true
WHERE name ILIKE '%appeal%' AND NOT is_activation;
UPDATE public.categories SET is_activation = true
WHERE name ILIKE '%activation%' AND NOT is_appeal;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'categories_appeal_activation_check') THEN
    ALTER TABLE public.categories
      ADD CONSTRAINT categories_appeal_activation_check CHECK (NOT (is_appeal AND is_activation));
  END IF;
END $$;

-- 6) TICKETS: formato del codigo, tope de intentos y generador automatico ---------------
UPDATE public.tickets SET suspended_appeal_attempts = 3 WHERE suspended_appeal_attempts > 3;
UPDATE public.tickets SET suspended_appeal_attempts = 0 WHERE suspended_appeal_attempts < 0;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'tickets_code_format_check') THEN
    ALTER TABLE public.tickets
      ADD CONSTRAINT tickets_code_format_check CHECK (code::text ~ '^TCK-[0-9]{5,}$');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'tickets_appeal_attempts_range_check') THEN
    ALTER TABLE public.tickets
      ADD CONSTRAINT tickets_appeal_attempts_range_check
      CHECK (suspended_appeal_attempts >= 0 AND suspended_appeal_attempts <= 3);
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.set_ticket_code() RETURNS trigger AS $$
BEGIN
  IF NEW.code IS NULL OR NEW.code = '' THEN
    NEW.code := 'TCK-' || lpad(NEW.id::text, GREATEST(5, length(NEW.id::text)), '0');
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_set_ticket_code ON public.tickets;
CREATE TRIGGER trg_set_ticket_code
  BEFORE INSERT ON public.tickets
  FOR EACH ROW EXECUTE FUNCTION public.set_ticket_code();

-- 7) Indices y seguridad (RLS) --------------------------------------------------------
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

ALTER TABLE public.user_status_history   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.player_status_history ENABLE ROW LEVEL SECURITY;

COMMIT;
