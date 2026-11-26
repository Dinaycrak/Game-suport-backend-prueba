from app.db import get_connection

P1 = "PLY001X9Z1"
P2 = "PLY002X9Z1"
P3 = "PLY003X9Z1"


def set_player(client, headers, player_id, status, reason="motivo de prueba"):
    res = client.patch(
        f"/tickets/players/{player_id}/status",
        json={"player_status": status, "status_reason": reason},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    return res.json()


def new_ticket(client, headers, cat, player_code=P1, **extra):
    body = {
        "title": "Titulo de prueba",
        "description": "Descripcion de prueba",
        "category_id": cat,
        "player_code": player_code,
        **extra,
    }
    return client.post("/tickets", json=body, headers=headers)


def ticket_status(client, headers, ticket_id):
    return client.get(f"/tickets/{ticket_id}", headers=headers).json()["ticket"]["current_status"]


def account_status(client, admin, email):
    users = client.get("/users?limit=500", headers=admin).json()["users"]
    return next(u["account_status"] for u in users if u["email"] == email)


# ---------------------------------------------------------------- validaciones
def test_whitespace_note_is_422_not_500(client, customer, category_ids):
    t = new_ticket(client, customer, category_ids["Bug Report"]).json()
    res = client.post(f"/tickets/{t['id']}/notes", json={"note": "     "}, headers=customer)
    assert res.status_code == 422


def test_whitespace_title_is_rejected(client, customer, category_ids):
    res = new_ticket(client, customer, category_ids["Bug Report"], title="    ")
    assert res.status_code == 422


# ---------------------------------------------------------------- ciclo de vida
def test_status_transitions(client, customer, helper, category_ids):
    t = new_ticket(client, customer, category_ids["Bug Report"]).json()
    tid = t["id"]
    assert t["code"] == f"TCK-{tid:05d}"

    # REGISTERED -> RESOLVED no esta permitido (primero hay que asignar)
    bad = client.patch(f"/tickets/{tid}/status", json={"new_status": "RESOLVED", "reason_or_note": "listo"}, headers=helper)
    assert bad.status_code == 400

    ok = client.post(f"/tickets/{tid}/assign", json={"note": "lo tomo yo"}, headers=helper)
    assert ok.status_code == 200 and ok.json()["current_status"] == "ASSIGNED"

    for new in ("IN_PROGRESS", "RESOLVED", "CLOSED"):
        res = client.patch(f"/tickets/{tid}/status", json={"new_status": new, "reason_or_note": "avance"}, headers=helper)
        assert res.status_code == 200, res.text

    # CLOSED -> IN_PROGRESS tampoco (solo se reabre por /reopen)
    bad = client.patch(f"/tickets/{tid}/status", json={"new_status": "IN_PROGRESS", "reason_or_note": "x yz"}, headers=helper)
    assert bad.status_code == 400

    # no se puede asignar un ticket cerrado
    assert client.post(f"/tickets/{tid}/assign", json={"note": "otra vez"}, headers=helper).status_code == 400


def test_reopen_limit_is_three(client, customer, helper, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    client.post(f"/tickets/{tid}/assign", json={"note": "tomo"}, headers=helper)
    for i in range(3):
        client.patch(f"/tickets/{tid}/status", json={"new_status": "CLOSED", "reason_or_note": "cerrado"}, headers=helper)
        res = client.post(f"/tickets/{tid}/reopen", json={"reason": "sigue fallando"}, headers=customer)
        assert res.status_code == 200 and res.json()["reopen_count"] == i + 1
        assert client.patch(
            f"/tickets/{tid}/status", json={"new_status": "ASSIGNED", "reason_or_note": "reasigno"}, headers=helper
        ).status_code == 200
    client.patch(f"/tickets/{tid}/status", json={"new_status": "CLOSED", "reason_or_note": "cerrado"}, headers=helper)
    assert client.post(f"/tickets/{tid}/reopen", json={"reason": "otra vez"}, headers=customer).status_code == 400


def test_customer_only_sees_own_tickets(client, customer, customer2, category_ids):
    new_ticket(client, customer, category_ids["Bug Report"])
    mine = client.get("/tickets", headers=customer).json()
    other = client.get("/tickets", headers=customer2).json()
    assert mine["total"] == 1 and other["total"] == 0


def test_list_filters(client, customer, helper, category_ids):
    new_ticket(client, customer, category_ids["Bug Report"], priority="HIGH")
    new_ticket(client, customer, category_ids["Payment Issue"], priority="LOW")
    assert client.get("/tickets?priority=HIGH", headers=helper).json()["total"] == 1
    assert client.get(f"/tickets?category_id={category_ids['Payment Issue']}", headers=helper).json()["total"] == 1
    assert client.get("/tickets?limit=1", headers=helper).json()["tickets"].__len__() == 1


# ---------------------------------------------------------------- estados de jugador
def test_in_rest_only_activation(client, customer, helper, category_ids):
    set_player(client, helper, 1, "IN_REST")
    assert new_ticket(client, customer, category_ids["Bug Report"]).status_code == 403
    assert new_ticket(client, customer, category_ids["Account Activation"]).status_code == 200


def test_changing_to_in_rest_does_not_touch_tickets(client, customer, helper, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    client.post(f"/tickets/{tid}/assign", json={"note": "tomo"}, headers=helper)
    res = set_player(client, helper, 1, "IN_REST")
    assert res["synced_tickets"] == 0
    assert ticket_status(client, helper, tid) == "ASSIGNED"


def test_suspend_and_restore_keeps_previous_status(client, customer, helper, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    client.post(f"/tickets/{tid}/assign", json={"note": "tomo"}, headers=helper)
    client.patch(f"/tickets/{tid}/status", json={"new_status": "IN_PROGRESS", "reason_or_note": "en ello"}, headers=helper)

    res = set_player(client, helper, 1, "SUSPENDED")
    assert res["synced_tickets"] == 1
    assert ticket_status(client, helper, tid) == "SUSPENDED"

    # un ticket suspendido no se puede mover ni asignar a mano
    assert client.patch(f"/tickets/{tid}/status", json={"new_status": "IN_PROGRESS", "reason_or_note": "xyz"}, headers=helper).status_code == 400
    assert client.post(f"/tickets/{tid}/assign", json={"note": "xyz"}, headers=helper).status_code == 400

    # un intento de apelacion sobre el ticket suspendido deja un evento extra en el historial.
    # Antes de la correccion eso hacia que el ticket se restaurara a REGISTERED.
    client.post(f"/tickets/{tid}/notes", json={"note": "apelo esto", "is_appeal": True}, headers=customer)

    set_player(client, helper, 1, "ACTIVE")
    assert ticket_status(client, helper, tid) == "IN_PROGRESS"


# ---------------------------------------------------------------- apelaciones
def test_duplicate_appeal_suspends_support_account(client, customer, customer2, admin, category_ids):
    set_player(client, admin, 1, "BLOCKED")
    first = new_ticket(client, customer, category_ids["Account Appeal"])
    assert first.status_code == 200
    second = new_ticket(client, customer2, category_ids["Account Appeal"])
    assert second.status_code == 403
    assert account_status(client, admin, "customer2@support.com") == "SUSPENDED"
    # y ya no puede usar su token
    assert client.get("/tickets", headers=customer2).status_code == 403


def test_three_attempts_on_suspended_player_suspend_account(client, customer, admin, category_ids):
    set_player(client, admin, 1, "SUSPENDED")
    cat = category_ids["Account Appeal"]
    assert new_ticket(client, customer, cat).status_code == 403
    assert new_ticket(client, customer, cat).status_code == 403
    assert account_status(client, admin, "customer1@support.com") == "ACTIVE"
    assert new_ticket(client, customer, cat).status_code == 403
    assert account_status(client, admin, "customer1@support.com") == "SUSPENDED"


def test_rejected_attempts_do_not_count_as_a_real_appeal(client, customer, customer2, admin, category_ids):
    """Bug original: los intentos rechazados quedaban como eventos APPEAL y, cuando el
    jugador volvia a estar activo/bloqueado, la PRIMERA apelacion real se tomaba como
    duplicada y suspendia la cuenta de soporte."""
    cat = category_ids["Account Appeal"]
    set_player(client, admin, 1, "SUSPENDED")
    assert new_ticket(client, customer, cat).status_code == 403  # intento 1/3 rechazado

    set_player(client, admin, 1, "BLOCKED")
    real = new_ticket(client, customer2, cat)
    assert real.status_code == 200, real.text
    assert account_status(client, admin, "customer2@support.com") == "ACTIVE"


def test_attempt_counter_resets_when_player_leaves_suspension(client, customer, admin, category_ids):
    cat = category_ids["Account Appeal"]
    set_player(client, admin, 1, "SUSPENDED")
    new_ticket(client, customer, cat)
    set_player(client, admin, 1, "ACTIVE")
    detail = client.get("/players/1", headers=admin).json()
    assert detail["suspended_appeal_attempts"] == 0


# ---------------------------------------------------------------- usuarios / admin
def test_admin_cannot_change_or_suspend_self(client, admin):
    me = client.get("/users/me", headers=admin).json()
    assert client.patch(f"/users/{me['id']}/role", json={"role_name": "CUSTOMER"}, headers=admin).status_code == 400
    assert client.patch(f"/users/{me['id']}/status", json={"account_status": "SUSPENDED"}, headers=admin).status_code == 400


def test_suspending_requester_from_ticket_notifies_them(client, customer, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    client.post(f"/tickets/{tid}/assign", json={"note": "tomo"}, headers=admin)
    res = client.patch(
        f"/tickets/{tid}/status",
        json={"new_status": "REJECTED", "reason_or_note": "spam", "suspend_requester_account": True},
        headers=admin,
    )
    assert res.status_code == 200 and res.json()["requester_suspended"] is True
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT message FROM notifications WHERE user_id = (SELECT id FROM users WHERE email='customer1@support.com')")
        messages = [r["message"] for r in cur.fetchall()]
    conn.close()
    assert any("support account has been suspended" in m for m in messages)


def test_admin_creates_user_and_duplicate_email_is_409(client, admin):
    body = {"full_name": "Nuevo Helper", "email": "nuevo@support.com", "password": "Clave-1234", "role_name": "HELPER"}
    assert client.post("/users", json=body, headers=admin).status_code == 201
    assert client.post("/users", json=body, headers=admin).status_code == 409
    login = client.post("/auth/login", json={"email": "nuevo@support.com", "password": "Clave-1234"})
    assert login.status_code == 200 and login.json()["role"] == "HELPER"


def test_helper_cannot_create_users(client, helper):
    body = {"full_name": "Nadie Nadie", "email": "x@support.com", "password": "Clave-1234"}
    assert client.post("/users", json=body, headers=helper).status_code == 403


def test_categories_crud(client, admin, customer):
    created = client.post("/categories", json={"name": "Nueva categoria"}, headers=admin)
    assert created.status_code == 201
    cid = created.json()["id"]
    assert client.post("/categories", json={"name": "Nueva categoria"}, headers=admin).status_code == 409
    assert client.patch(f"/categories/{cid}", json={"is_active": False}, headers=admin).status_code == 200
    names = [c["name"] for c in client.get("/categories", headers=customer).json()["categories"]]
    assert "Nueva categoria" not in names
    assert client.post("/categories", json={"name": "Otra categoria"}, headers=customer).status_code == 403


def test_players_endpoints(client, admin, helper, customer):
    assert client.get("/players", headers=customer).status_code == 403
    listing = client.get("/players?q=player1_", headers=helper).json()
    assert listing["total"] >= 1
    bad = client.post("/players", json={"player_code": "corto", "nickname": "sin_arroba", "game_username": "abc", "password": "Clave-1234"}, headers=admin)
    assert bad.status_code == 422
    ok = client.post("/players", json={"player_code": "ABC123XYZ9", "nickname": "@nuevo", "game_username": "nuevo_game", "password": "Clave-1234"}, headers=admin)
    assert ok.status_code == 201
    assert client.post("/players", json={"player_code": "ABC123XYZ9", "nickname": "@otro", "game_username": "otro_game", "password": "Clave-1234"}, headers=admin).status_code == 409


# ---------------------------------------------------------------- mantenimiento
def test_maintenance_mode(client, admin, helper, category_ids):
    res = client.patch("/system/maintenance", json={"in_maintenance": True, "maintenance_message": "Volvemos pronto"}, headers=admin)
    assert res.status_code == 200
    assert client.get("/system/maintenance").json()["in_maintenance"] is True

    assert client.get("/tickets", headers=helper).status_code == 503          # token valido, pero hay mantenimiento
    assert client.post("/auth/login", json={"email": "helper2@support.com", "password": "Helper1-123*"}).status_code == 503
    assert client.post("/auth/player-login", json={"game_username": "player1_game", "password": "Player1-123*"}).status_code == 503
    assert client.get("/tickets", headers=admin).status_code == 200            # el ADMIN sigue operando

    client.patch("/system/maintenance", json={"in_maintenance": False}, headers=admin)
    assert client.get("/tickets", headers=helper).status_code == 200


# ---------------------------------------------------------------- notificaciones y login de jugador
def test_assignee_gets_notified_when_admin_assigns(client, customer, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    helper_id = next(u["id"] for u in client.get("/users?role=HELPER", headers=admin).json()["users"] if u["email"] == "helper1@support.com")
    res = client.post(f"/tickets/{tid}/assign", json={"assignee_id": helper_id, "note": "para ti"}, headers=admin)
    assert res.status_code == 200
    helper_headers = {"Authorization": "Bearer " + client.post("/auth/login", json={"email": "helper1@support.com", "password": "Helper1-123*"}).json()["access_token"]}
    notes = client.get("/notifications/", headers=helper_headers).json()
    assert notes["unread_count"] == 1
    assert client.patch("/notifications/read-all", headers=helper_headers).json()["updated_count"] == 1
    assert client.get("/notifications/?only_unread=true", headers=helper_headers).json()["total"] == 0


def test_player_login_activation_code(client, helper):
    set_player(client, helper, 1, "IN_REST")
    res = client.post("/auth/player-login", json={"game_username": "player1_game", "password": "Player1-123*"})
    assert res.status_code == 200 and res.json()["activation_code"] == "X9Z1"


def test_errors_do_not_leak_internal_details(client, customer):
    res = client.post("/tickets", json={"title": "abc", "description": "descripcion", "category_id": 9999, "player_code": P1}, headers=customer)
    assert res.status_code == 400
    assert "psycopg" not in res.text and "constraint" not in res.text.lower()
