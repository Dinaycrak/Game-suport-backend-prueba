-- =====================================================================
-- Game Support System - esquema de la base de datos v2 (PostgreSQL)
-- Para una base NUEVA y vacia. Si ya tienes la base de la version
-- anterior, usa database/migration_v2.sql en su lugar.
-- =====================================================================

-- ---------------------------------------------------------------- roles
CREATE TABLE IF NOT EXISTS public.roles (
  id serial PRIMARY KEY,
  name character varying NOT NULL UNIQUE
    CONSTRAINT roles_name_check CHECK (name::text = ANY (ARRAY['CUSTOMER','HELPER','ADMIN','OWNER']::text[]))
);

-- ---------------------------------------------------------------- users
CREATE TABLE IF NOT EXISTS public.users (
  id serial PRIMARY KEY,
  full_name character varying NOT NULL,
  email character varying NOT NULL UNIQUE,
  password_hash character varying NOT NULL,
  role_id integer NOT NULL REFERENCES public.roles(id),
  account_status character varying NOT NULL DEFAULT 'ACTIVE'
    CONSTRAINT users_account_status_check CHECK (account_status::text = ANY (ARRAY['ACTIVE','SUSPENDED']::text[])),
  status_reason text,
  created_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Solo puede existir UN usuario con rol OWNER (regla del sistema).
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

-- ---------------------------------------------------- user_status_history
CREATE TABLE IF NOT EXISTS public.user_status_history (
  id serial PRIMARY KEY,
  user_id integer NOT NULL REFERENCES public.users(id),
  previous_status character varying,
  new_status character varying NOT NULL
    CONSTRAINT user_status_history_new_status_check CHECK (new_status::text = ANY (ARRAY['ACTIVE','SUSPENDED']::text[])),
  changed_by_user_id integer REFERENCES public.users(id),   -- NULL = sancion automatica del sistema
  reason text,
  changed_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -------------------------------------------------------------- players
CREATE TABLE IF NOT EXISTS public.players (
  id serial PRIMARY KEY,
  player_code character varying NOT NULL UNIQUE
    CONSTRAINT players_player_code_check CHECK (player_code::text ~ '^[A-Za-z0-9*_$\-%?¿]{10}$'),
  nickname character varying NOT NULL UNIQUE
    CONSTRAINT players_nickname_check CHECK (nickname::text ~ '^@[A-Za-z0-9_]+$'),
  game_username character varying NOT NULL UNIQUE,
  password_hash character varying NOT NULL,
  player_status character varying NOT NULL DEFAULT 'ACTIVE'
    CONSTRAINT players_player_status_check CHECK (player_status::text = ANY (ARRAY['ACTIVE','IN_REST','BLOCKED','SUSPENDED']::text[])),
  status_reason text,
  created_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- -------------------------------------------------- player_status_history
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

-- ----------------------------------------------------------- categories
-- is_appeal / is_activation reemplazan la deteccion por nombre de categoria.
CREATE TABLE IF NOT EXISTS public.categories (
  id serial PRIMARY KEY,
  name character varying NOT NULL UNIQUE,
  description text,
  is_active boolean NOT NULL DEFAULT true,
  is_appeal boolean NOT NULL DEFAULT false,
  is_activation boolean NOT NULL DEFAULT false,
  CONSTRAINT categories_appeal_activation_check CHECK (NOT (is_appeal AND is_activation))
);

-- -------------------------------------------------------------- tickets
CREATE TABLE IF NOT EXISTS public.tickets (
  id serial PRIMARY KEY,
  code character varying NOT NULL
    CONSTRAINT tickets_code_key UNIQUE
    CONSTRAINT tickets_code_format_check CHECK (code::text ~ '^TCK-[0-9]{5,}$'),
  title character varying NOT NULL,
  description text NOT NULL,
  priority character varying NOT NULL DEFAULT 'MEDIUM'
    CHECK (priority::text = ANY (ARRAY['LOW','MEDIUM','HIGH','CRITICAL']::text[])),
  current_status character varying NOT NULL DEFAULT 'REGISTERED'
    CHECK (current_status::text = ANY (ARRAY['REGISTERED','ASSIGNED','IN_PROGRESS','RESOLVED','CLOSED','REJECTED','REOPENED','SUSPENDED']::text[])),
  final_resolution text,
  requester_id integer NOT NULL REFERENCES public.users(id),
  assignee_id integer REFERENCES public.users(id),
  category_id integer NOT NULL REFERENCES public.categories(id),
  player_id integer REFERENCES public.players(id),
  reopen_count smallint NOT NULL DEFAULT 0 CHECK (reopen_count >= 0 AND reopen_count <= 3),
  suspended_appeal_attempts smallint NOT NULL DEFAULT 0
    CONSTRAINT tickets_appeal_attempts_range_check CHECK (suspended_appeal_attempts >= 0 AND suspended_appeal_attempts <= 3),
  created_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Generador del codigo TCK-XXXXX: lo calcula la base a partir del id, asi es
-- unico y nunca depende de la aplicacion. El backend inserta SIN la columna code.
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

-- ------------------------------------------------------- ticket_history
CREATE TABLE IF NOT EXISTS public.ticket_history (
  id serial PRIMARY KEY,
  ticket_id integer NOT NULL REFERENCES public.tickets(id),
  actor_id integer NOT NULL REFERENCES public.users(id),
  event_type character varying NOT NULL DEFAULT 'STATUS_CHANGE'
    CHECK (event_type::text = ANY (ARRAY['CREATION','ASSIGNMENT','STATUS_CHANGE','OBSERVATION','APPEAL','REOPEN','CLOSE']::text[])),
  previous_status character varying,
  new_status character varying NOT NULL,
  reason_or_note text NOT NULL CHECK (length(TRIM(BOTH FROM reason_or_note)) > 0),
  changed_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- --------------------------------------------------------- notifications
CREATE TABLE IF NOT EXISTS public.notifications (
  id serial PRIMARY KEY,
  user_id integer NOT NULL REFERENCES public.users(id),
  ticket_id integer REFERENCES public.tickets(id),
  message character varying NOT NULL,
  is_read boolean NOT NULL DEFAULT false,
  created_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ------------------------------------------------------ system_settings
CREATE TABLE IF NOT EXISTS public.system_settings (
  id integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
  in_maintenance boolean NOT NULL DEFAULT false,
  maintenance_message character varying NOT NULL DEFAULT 'In Maintenance',
  updated_at timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP
);
