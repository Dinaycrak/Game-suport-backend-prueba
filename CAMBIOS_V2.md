# Version 2: ajustes segun la especificacion maestra

## Que cambia respecto a la version anterior

**Base de datos**
- Rol **OWNER** (unico, garantizado por un trigger en la base).
- `account_status` de usuarios: solo `ACTIVE` y `SUSPENDED` (se elimina `BLOCKED`).
- Tablas nuevas: `user_status_history` y `player_status_history`.
- `categories`: columnas `is_appeal` e `is_activation` (reemplazan la deteccion por nombre).
- `tickets`: el codigo `TCK-XXXXX` lo genera un trigger y se valida su formato; el contador de intentos se limita a 0..3.
- Script `migration_v2.sql` para la base existente (probado sobre una base v1 con datos, y repetible).

**Backend**
- Jerarquia OWNER > ADMIN > HELPER > CUSTOMER en estados de cuenta, creacion de usuarios y suspension de solicitantes.
- Cambio de rol: solo OWNER. Nadie puede crear ni asignar el rol OWNER por la API.
- `POST /players/verify-credentials` (login secundario, devuelve solo `player_code` y `nickname`), con limite de 5 fallos cada 5 minutos.
- `GET /players/{player_code}`, `GET /auth/me`, historiales de estado de cuentas y jugadores.
- `POST /tickets/auto-assign` y cupo de 3 tickets activos por HELPER (solo CLOSED libera cupo).
- Asignacion manual solo por ADMIN/OWNER y solo a HELPER activos; un HELPER ya no se asigna tickets.
- `final_resolution` obligatoria para RESOLVED; CLOSED conserva la resolucion anterior (antes la sobrescribia).
- Reglas por estado del jugador: ACTIVE sin activaciones, IN_REST solo activaciones, SUSPENDED solo apelaciones.
- `GET /reports/summary` (por estado, prioridad, categoria, responsable y periodo, mas carga de cada HELPER).
- Todas las sanciones automaticas dejan rastro en `user_status_history`.
- Un intento de apelacion rechazado ya no se puede reabrir (era una forma de saltarse la regla de apelacion unica).

**Arreglos que tambien hacian falta**
- Con varias cuentas intentando apelar a un jugador suspendido, el contador pasaba de 3 y habria roto el `CHECK` (error 500). Ahora se topa en 3.
- Antes, un HELPER que cambiaba el estado de un ticket sin responsable quedaba como su asignado: era una autoasignacion encubierta.

## Quitado a proposito
- `POST /auth/player-login` y el `activation_code` (no estan en la especificacion). Lo reemplaza `/players/verify-credentials`.
- Los campos `is_appeal` / `is_activation` al crear un ticket (ahora mandan las banderas de la categoria).
- `SUSPENDED`, `ASSIGNED` y `REOPENED` como valores de `PATCH /tickets/{id}/status`: cada uno nace de su propio mecanismo.

## Puntos donde la especificacion es ambigua y elegi una interpretacion
Conviene confirmarlos con tu companero; cada uno se cambia en pocas lineas.

1. **BLOQUEADO:** la especificacion dice "permite un unico ticket de apelacion". Lo interprete como "ademas de los tickets normales"; si solo debe aceptar la apelacion, hay que agregar una validacion en `create_ticket`.
2. **Reabrir desde CLOSED:** la especificacion llama a CLOSED "cierre definitivo" y solo menciona reapertura desde RESOLVED y REJECTED, asi que CLOSED no se reabre. El codigo anterior si lo permitia.
3. **Quien reabre:** solo el solicitante ("reabierto por el cliente"). Antes tambien el staff.
4. **HELPER y estados:** solo cambia el estado de tickets asignados a el. La especificacion no lo dice, pero sin esto el HELPER podia trabajar tickets ajenos.
5. **Asignacion manual y cupo:** la asignacion manual no aplica el tope de 3 (el administrador decide); la autoasignacion si.
6. **OWNER como superconjunto de ADMIN:** puede hacer todo lo del ADMIN, incluida la autoasignacion y el modo mantenimiento.
7. **Reportes** solo para ADMIN y OWNER.
8. **Contador de intentos de apelacion:** es por jugador (compartido entre todas las cuentas de soporte), como en el codigo original.
9. **Auditoria de cambios de rol:** la especificacion menciona "cambios de rol" pero no define una tabla; hoy el cambio solo genera una notificacion. Si se necesita historial, se agrega `user_role_history`.
10. **Pila de seguridad:** la especificacion dice PyJWT/Passlib; el proyecto usa python-jose y bcrypt (equivalentes). No lo cambie.
11. **`ticket_history.new_status` y `reason_or_note`:** la especificacion los muestra como NULL; la base los mantiene NOT NULL (mas estricto) porque el backend siempre los envia.
12. **Limite de intentos de `verify-credentials`:** esta en memoria (vale para un solo proceso). Con varios workers habria que llevarlo a la base.

## Verificado
- 38 pruebas de integracion pasan sobre una base **nueva** (`schema.sql`) y sobre una base que replica la de Supabase
  (v1 con OWNER ya permitido y los datos de tu seed anterior) **despues de aplicar `migration_v2.sql`**.
- El seed se puede ejecutar varias veces sin duplicar nada, incluso con el OWNER ya creado.

## Como actualizar tu repositorio
1. Reemplaza el contenido por el de este paquete (conserva tu `.env`).
2. En Supabase: SQL Editor -> ejecuta `database/migration_v2.sql` y luego `database/rls.sql`.
3. `pip install -r requirements.txt` y `python seed_data.py` (crea el OWNER y marca las categorias existentes).
4. `uvicorn app.main:app --reload`.
