# Backend Game Support

API REST (FastAPI + PostgreSQL) de un sistema de soporte para un videojuego.
El personal de soporte (CUSTOMER, HELPER, ADMIN) gestiona **tickets** sobre **jugadores**.

## Puesta en marcha

```bash
python -m venv .venv && source .venv/bin/activate      # en Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                    # y completa DATABASE_URL y JWT_SECRET
psql "$DATABASE_URL" -f database/schema.sql             # crea las tablas (base nueva)
psql "$DATABASE_URL" -f database/indexes.sql            # indices recomendados
python seed_data.py                                     # roles, categorias, ajustes y datos de prueba
uvicorn app.main:app --reload
```

Documentacion interactiva: http://localhost:8000/docs

## Usuarios de prueba (seed_data.py)

| Rol | Correo | Contrasena |
|---|---|---|
| ADMIN | admin1@support.com | Admin1-123* |
| HELPER | helper1@support.com ... helper4@support.com | Helper1-123* |
| CUSTOMER | customer1@support.com ... customer25@support.com | Customer1-123* |
| Jugador | usuario `player1_game` ... `player30_game` | Player1-123* |

Codigos de jugador: `PLY001X9Z1` ... `PLY030X9Z1`.

## Estructura

- `app/main.py`: crea la app, CORS y registra los routers.
- `app/db.py`: conexion a PostgreSQL.
- `app/dependencies.py`: JWT, bcrypt, `get_current_user` y `require_roles`.
- `app/errors.py`: errores 500 sin filtrar detalles internos.
- `app/auth.py`: login de soporte y de jugador.
- `app/users.py`: usuarios de soporte (listar, crear, rol, estado).
- `app/players.py`: jugadores (listar, detalle, crear).
- `app/categories.py`: categorias de ticket.
- `app/tickets.py`: tickets, historial, apelaciones y estado de jugadores.
- `app/notifications.py`: notificaciones del usuario.
- `app/system.py`: modo mantenimiento.
- `database/`: `schema.sql` (tablas) e `indexes.sql`.
- `tests/`: pruebas de integracion.

## Endpoints

| Metodo y ruta | Quien |
|---|---|
| `POST /auth/login`, `POST /auth/player-login` | publico |
| `GET /users/me` | cualquier usuario |
| `GET /users`, `POST /users` | ADMIN y HELPER lista; solo ADMIN crea |
| `PATCH /users/{id}/role` | ADMIN |
| `PATCH /users/{id}/status` | ADMIN, o HELPER solo para activar CUSTOMER |
| `GET /players`, `GET /players/{id}` | ADMIN, HELPER |
| `POST /players` | ADMIN |
| `GET /categories` | cualquier usuario (CUSTOMER solo activas) |
| `POST /categories`, `PATCH /categories/{id}` | ADMIN |
| `POST /tickets`, `GET /tickets`, `GET /tickets/{id}` | cualquier usuario (CUSTOMER solo ve los suyos) |
| `POST /tickets/{id}/notes`, `POST /tickets/{id}/reopen` | dueno del ticket, HELPER, ADMIN |
| `POST /tickets/{id}/assign`, `PATCH /tickets/{id}/status` | HELPER, ADMIN |
| `PATCH /tickets/players/{id}/status` | HELPER, ADMIN |
| `GET /notifications/`, `PATCH /notifications/read-all`, `PATCH /notifications/{id}/read` | dueno |
| `GET /system/maintenance` | publico |
| `PATCH /system/maintenance` | ADMIN |

`GET /tickets` acepta filtros: `status`, `priority`, `category_id`, `player_code`, `assignee_id`, `limit`, `offset`.

## Reglas de negocio

- **Estados del ticket:** REGISTERED, ASSIGNED, IN_PROGRESS, RESOLVED, CLOSED, REJECTED, REOPENED, SUSPENDED.
- **Transiciones manuales permitidas** (`PATCH /tickets/{id}/status`):
  - REGISTERED -> ASSIGNED, IN_PROGRESS, REJECTED
  - ASSIGNED -> IN_PROGRESS, RESOLVED, REJECTED, CLOSED
  - REOPENED -> ASSIGNED, IN_PROGRESS, RESOLVED, REJECTED, CLOSED
  - IN_PROGRESS -> RESOLVED, REJECTED, CLOSED
  - RESOLVED -> CLOSED
  - CLOSED y REJECTED solo salen por `/reopen` (maximo 3 reaperturas).
  - SUSPENDED lo maneja el sistema segun el estado del jugador.
- **Jugador IN_REST:** solo puede tener tickets de activacion.
- **Jugador SUSPENDED:** sus tickets pasan a SUSPENDED y vuelven a su estado anterior al salir de la suspension.
- **Apelaciones:** se detectan por `is_appeal` o porque el nombre de la categoria contiene "appeal".
  - Apelar dos veces a un mismo jugador suspende la cuenta de soporte de quien lo intenta.
  - Apelar a un jugador SUSPENDED se rechaza; al tercer intento se suspende la cuenta de soporte.
- **Mantenimiento:** con `in_maintenance = true` solo los ADMIN pueden operar.

## Pruebas

```bash
createdb gamesupport_test
psql gamesupport_test -f database/schema.sql
export TEST_DATABASE_URL=postgresql://usuario:clave@localhost:5432/gamesupport_test
export DB_SSLMODE=disable
pytest -v
```

Las pruebas **borran todos los datos** de la base indicada en `TEST_DATABASE_URL`. No uses tu base real.
