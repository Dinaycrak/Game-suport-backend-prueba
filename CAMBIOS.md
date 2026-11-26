# Cambios respecto al proyecto original

Se compararon el codigo y el esquema de la base de datos. Todas las consultas SQL usan columnas
que existen y todos los valores (`event_type`, estados, prioridades) cumplen los `CHECK`.
Lo que fallaba era la **logica de negocio**, y la API no cubria varias tablas.

## Errores corregidos (reproducidos contra el codigo original)

| # | Error | Archivo | Efecto original |
|---|---|---|---|
| 1 | Una nota o ticket con solo espacios pasaba la validacion (`min_length`) y luego quedaba vacio al hacer `strip()`, violando el `CHECK` de `ticket_history.reason_or_note` | tickets.py, users.py | Error 500 |
| 2 | Al restaurar tickets de un jugador, se leia el evento de "intento de apelacion" (`previous_status = SUSPENDED`) | tickets.py | El ticket volvia a REGISTERED en vez de su estado real |
| 3 | `_player_already_appealed` contaba los intentos RECHAZADOS sobre jugadores suspendidos como apelaciones reales | tickets.py | La primera apelacion real era "duplicada" y suspendia la cuenta de soporte |
| 4 | Cambiar el estado del jugador a IN_REST o BLOCKED ejecutaba la sincronizacion de tickets | tickets.py | Reiniciaba el contador de apelaciones y "restauraba" tickets que nunca estuvieron suspendidos |
| 5 | Sin validacion de transiciones de estado | tickets.py | CLOSED -> IN_PROGRESS esquivaba el limite de 3 reaperturas; un ticket SUSPENDED podia reactivarse con el jugador aun suspendido |
| 6 | `assign` aceptaba tickets terminados o suspendidos | tickets.py | Quedaban en ASSIGNED saltandose reglas |
| 7 | Errores 500 devolvian `str(exc)` al cliente | todos | Filtraba detalles internos de PostgreSQL |
| 8 | Condicion de carrera en apelaciones simultaneas | tickets.py | Dos apelaciones al mismo tiempo podian pasar la regla de duplicado |
| 9 | Un ADMIN podia cambiarse el rol o suspenderse a si mismo | users.py, tickets.py | Riesgo de quedarse sin administradores |
| 10 | Suspender al solicitante desde un ticket no le avisaba | tickets.py | Sin notificacion |
| 11 | La base permite `BLOCKED` en `users.account_status` pero el mensaje decia "suspended" | auth.py, dependencies.py | Mensaje incorrecto |
| 12 | Sin CORS | main.py | Un frontend web no podia llamar a la API |
| 13 | `.env` se releia en cada conexion; `int(sub)` sin proteger; verificacion bcrypt sin proteger | db.py, dependencies.py | Lentitud y posibles 500 |
| 14 | El seed asumia que roles existian y no creaba categorias ni `system_settings` | seed_data.py | KeyError y imposible crear tickets en base nueva |

## Funciones que faltaban (la base tiene las tablas, la API no)

- `categories`: `GET/POST/PATCH /categories` (antes solo aparecian en `/health/db`).
- `players`: `GET /players`, `GET /players/{id}`, `POST /players`.
- `users`: `GET /users/me`, `GET /users`, `POST /users` (antes solo se creaban con el seed).
- `system_settings`: `PATCH /system/maintenance` (antes solo editando la tabla a mano).
- Tickets: filtros y paginacion en `GET /tickets`; nombres de solicitante y asignado en el detalle.
- Notificacion al HELPER/ADMIN que recibe un ticket asignado.

## Archivos

- **Modificados:** `app/main.py`, `app/db.py`, `app/dependencies.py`, `app/auth.py`, `app/users.py`, `app/tickets.py`, `app/notifications.py`, `seed_data.py`
- **Nuevos:** `app/errors.py`, `app/categories.py`, `app/players.py`, `app/system.py`, `database/schema.sql`, `database/indexes.sql`, `requirements.txt`, `.env.example`, `README.md`, `tests/`

## Decisiones de diseno que conviene confirmar con el equipo

1. **SUSPENDED ya no se puede poner a mano** en un ticket. Solo lo maneja el sistema segun el estado del jugador. Si el equipo lo queria manual, hay que quitar `SUSPENDED` de `NON_ASSIGNABLE_STATUSES`/`ALLOWED_TRANSITIONS` y volver a agregarlo a `StaffStatusType`.
2. **Mapa de transiciones** (`ALLOWED_TRANSITIONS` en `tickets.py`): es una propuesta razonable, ajustala al flujo que pida el profesor.
3. **Apelaciones sobre jugadores no bloqueados:** hoy se puede apelar a un jugador ACTIVE. El mensaje habla de "ban/block"; si solo deben apelarse jugadores BLOCKED, hay que agregar esa validacion.
4. **`suspended_appeal_attempts` vive en cada ticket** y se lee con `MAX()`. Seria mas limpio como columna de `players` (requiere `ALTER TABLE`).
5. **Sin pool de conexiones:** se abre una conexion por peticion. Para produccion conviene `psycopg_pool`.
6. **`JWT_SECRET`:** si no esta definido se usa la clave de desarrollo (ahora con advertencia en el log). En produccion debe definirse siempre.
