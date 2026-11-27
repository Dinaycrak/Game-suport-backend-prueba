import psycopg
import pytest

from app.db import get_connection

P1, P2, P3 = "PLY001X9Z1", "PLY002X9Z1", "PLY003X9Z1"


# ------------------------------------------------------------------ utilidades
def set_player(client, headers, player_id, status, reason="motivo de prueba"):
    res = client.patch(
        f"/tickets/players/{player_id}/status",
        json={"player_status": status, "status_reason": reason},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    return res.json()


def new_ticket(client, headers, cat, player_code=P1, **extra):
    body = {"title": "Titulo de prueba", "description": "Descripcion de prueba",
            "category_id": cat, "player_code": player_code, **extra}
    return client.post("/tickets", json=body, headers=headers)


def tstatus(client, headers, tid):
    return client.get(f"/tickets/{tid}", headers=headers).json()["ticket"]["current_status"]


def user_id(client, headers, email):
    users = client.get("/users?limit=500", headers=headers).json()["users"]
    return next(u["id"] for u in users if u["email"] == email)


def account_status(client, headers, email):
    users = client.get("/users?limit=500", headers=headers).json()["users"]
    return next(u["account_status"] for u in users if u["email"] == email)


def login_as(client, email, password):
    res = client.post("/auth/login", json={"email": email, "password": password})
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def assign(client, admin, tid, helper_email="helper1@support.com"):
    hid = user_id(client, admin, helper_email)
    res = client.post(f"/tickets/{tid}/assign", json={"assignee_id": hid, "note": "te lo asigno"}, headers=admin)
    assert res.status_code == 200, res.text
    return hid


def set_status(client, headers, tid, new, note="avance del caso", **extra):
    return client.patch(f"/tickets/{tid}/status", json={"new_status": new, "reason_or_note": note, **extra}, headers=headers)


# ================================================================== AUTH / ROLES
def test_login_me_and_suspended_login_message(client, owner, admin):
    me = client.get("/auth/me", headers=owner).json()
    assert me["role"] == "OWNER" and me["account_status"] == "ACTIVE"

    cid = user_id(client, admin, "customer5@support.com")
    assert client.patch(f"/users/{cid}/status", json={"account_status": "SUSPENDED", "status_reason": "abuso"}, headers=admin).status_code == 200
    res = client.post("/auth/login", json={"email": "customer5@support.com", "password": "Customer1-123*"})
    assert res.status_code == 403 and res.json()["detail"] == "Account is suspended. Login denied."


def test_only_one_owner_exists(client, owner, admin):
    # por API: nadie puede crear ni asignar el rol OWNER
    body = {"full_name": "Otro Owner", "email": "o2@support.com", "password": "Clave-1234", "role_name": "OWNER"}
    assert client.post("/users", json=body, headers=owner).status_code == 422
    cid = user_id(client, owner, "customer1@support.com")
    assert client.patch(f"/users/{cid}/role", json={"role_name": "OWNER"}, headers=owner).status_code == 422

    # y la base lo impide aunque alguien se salte la API
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM roles WHERE name='OWNER'")
        owner_role = cur.fetchone()["id"]
        with pytest.raises(psycopg.errors.UniqueViolation):
            cur.execute("INSERT INTO users(full_name,email,password_hash,role_id) VALUES ('X','x@x.com','h',%s)", (owner_role,))
    conn.rollback()
    conn.close()


def test_only_owner_changes_roles(client, owner, admin):
    cid = user_id(client, owner, "customer1@support.com")
    assert client.patch(f"/users/{cid}/role", json={"role_name": "HELPER"}, headers=admin).status_code == 403
    ok = client.patch(f"/users/{cid}/role", json={"role_name": "HELPER"}, headers=owner)
    assert ok.status_code == 200 and ok.json()["previous_role"] == "CUSTOMER"
    me_id = client.get("/auth/me", headers=owner).json()["id"]
    assert client.patch(f"/users/{me_id}/role", json={"role_name": "ADMIN"}, headers=owner).status_code == 400
    admin_id = user_id(client, owner, "admin1@support.com")
    assert client.patch(f"/users/{admin_id}/role", json={"role_name": "HELPER"}, headers=owner).status_code == 200


def test_status_hierarchy(client, owner, admin, helper, customer):
    helper_id = user_id(client, owner, "helper2@support.com")
    admin_id = user_id(client, owner, "admin1@support.com")
    cust_id = user_id(client, owner, "customer7@support.com")
    owner_id = client.get("/auth/me", headers=owner).json()["id"]
    sus = {"account_status": "SUSPENDED", "status_reason": "motivo valido"}

    assert client.patch(f"/users/{helper_id}/status", json=sus, headers=admin).status_code == 200      # ADMIN -> HELPER
    assert client.patch(f"/users/{owner_id}/status", json=sus, headers=admin).status_code == 403       # ADMIN -> OWNER
    assert client.patch(f"/users/{admin_id}/status", json=sus, headers=admin).status_code == 400       # a si mismo
    assert client.patch(f"/users/{cust_id}/status", json=sus, headers=helper).status_code == 403       # HELPER no suspende
    assert client.patch(f"/users/{admin_id}/status", json=sus, headers=owner).status_code == 200       # OWNER -> ADMIN
    # HELPER solo reactiva CUSTOMER
    client.patch(f"/users/{cust_id}/status", json=sus, headers=owner)
    assert client.patch(f"/users/{cust_id}/status", json={"account_status": "ACTIVE"}, headers=helper).status_code == 200
    assert client.patch(f"/users/{helper_id}/status", json={"account_status": "ACTIVE"}, headers=helper).status_code == 403


def test_user_status_history_is_recorded(client, owner, admin):
    cid = user_id(client, owner, "customer9@support.com")
    client.patch(f"/users/{cid}/status", json={"account_status": "SUSPENDED", "status_reason": "spam repetido"}, headers=admin)
    client.patch(f"/users/{cid}/status", json={"account_status": "ACTIVE"}, headers=admin)
    hist = client.get(f"/users/{cid}/status-history", headers=admin).json()["history"]
    assert [h["new_status"] for h in hist] == ["ACTIVE", "SUSPENDED"]
    assert hist[1]["reason"] == "spam repetido" and hist[1]["changed_by_name"] == "Admin One"


def test_create_user_respects_rank(client, owner, admin):
    body = {"full_name": "Nuevo Admin", "email": "na@support.com", "password": "Clave-1234", "role_name": "ADMIN"}
    assert client.post("/users", json=body, headers=admin).status_code == 403
    assert client.post("/users", json=body, headers=owner).status_code == 201
    assert client.post("/users", json=body, headers=owner).status_code == 409


# ================================================================== JUGADORES
def test_verify_credentials(client, customer):
    ok = client.post("/players/verify-credentials", json={"game_username": "player1_game", "password": "Player1-123*"}, headers=customer)
    assert ok.status_code == 200
    assert ok.json() == {"player_code": P1, "nickname": "@player1"}      # SOLO esos dos datos
    bad = client.post("/players/verify-credentials", json={"game_username": "player1_game", "password": "mala"}, headers=customer)
    assert bad.status_code == 401
    assert client.post("/players/verify-credentials", json={"game_username": "player1_game", "password": "Player1-123*"}).status_code in (401, 403)


def test_verify_credentials_throttle(client, customer):
    for _ in range(5):
        assert client.post("/players/verify-credentials", json={"game_username": "player1_game", "password": "x"}, headers=customer).status_code == 401
    assert client.post("/players/verify-credentials", json={"game_username": "player1_game", "password": "Player1-123*"}, headers=customer).status_code == 429


def test_player_profile_visibility(client, customer, helper):
    basic = client.get(f"/players/{P1}", headers=customer).json()
    assert set(basic) == {"player_code", "nickname", "player_status", "status_reason"}
    full = client.get(f"/players/{P1}", headers=helper).json()
    assert "game_username" in full and "tickets_by_status" in full
    assert client.get("/players/NOEXISTE12", headers=customer).status_code == 404
    assert client.get("/players", headers=customer).status_code == 403


def test_player_status_history(client, helper, admin):
    set_player(client, helper, 1, "BLOCKED", "trampas comprobadas")
    set_player(client, helper, 1, "ACTIVE", "sancion cumplida")
    hist = client.get(f"/players/{P1}/status-history", headers=admin).json()["history"]
    assert [(h["previous_status"], h["new_status"]) for h in hist] == [("BLOCKED", "ACTIVE"), ("ACTIVE", "BLOCKED")]
    same = client.patch("/tickets/players/1/status", json={"player_status": "ACTIVE", "status_reason": "igual que antes"}, headers=helper)
    assert same.status_code == 400


# ================================================================== CODIGOS Y VALIDACIONES
def test_ticket_code_generated_by_database(client, customer, category_ids):
    t1 = new_ticket(client, customer, category_ids["Bug Report"]).json()
    t2 = new_ticket(client, customer, category_ids["Bug Report"]).json()
    assert t1["code"] == f"TCK-{t1['id']:05d}" and t2["code"] == f"TCK-{t2['id']:05d}" and t1["code"] != t2["code"]


def test_whitespace_note_is_422_not_500(client, customer, category_ids):
    t = new_ticket(client, customer, category_ids["Bug Report"]).json()
    assert client.post(f"/tickets/{t['id']}/notes", json={"note": "     "}, headers=customer).status_code == 422
    assert new_ticket(client, customer, category_ids["Bug Report"], title="    ").status_code == 422


def test_errors_do_not_leak_internal_details(client, customer):
    res = client.post("/tickets", json={"title": "abc", "description": "descripcion", "category_id": 9999, "player_code": P1}, headers=customer)
    assert res.status_code == 400 and "psycopg" not in res.text


# ================================================================== CICLO DE VIDA
def test_lifecycle_and_final_resolution(client, customer, admin, helper, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assert set_status(client, admin, tid, "RESOLVED", final_resolution="x" * 5).status_code == 400   # sin asignar
    assign(client, admin, tid)
    assert set_status(client, helper, tid, "IN_PROGRESS").status_code == 200
    assert set_status(client, helper, tid, "RESOLVED").status_code == 400                              # falta final_resolution
    ok = set_status(client, helper, tid, "RESOLVED", final_resolution="Se corrigio el error")
    assert ok.status_code == 200 and ok.json()["final_resolution"] == "Se corrigio el error"
    closed = set_status(client, helper, tid, "CLOSED", note="cierro el caso")
    assert closed.json()["final_resolution"] == "Se corrigio el error"        # CLOSED conserva la resolucion
    assert set_status(client, helper, tid, "IN_PROGRESS").status_code == 400  # CLOSED es definitivo
    events = [h["event_type"] for h in client.get(f"/tickets/{tid}", headers=admin).json()["history"]]
    assert events == ["CREATION", "ASSIGNMENT", "STATUS_CHANGE", "STATUS_CHANGE", "CLOSE"]


def test_helper_cannot_self_assign_or_touch_foreign_tickets(client, customer, helper, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    hid = user_id(client, admin, "helper1@support.com")
    assert client.post(f"/tickets/{tid}/assign", json={"assignee_id": hid, "note": "me lo quedo"}, headers=helper).status_code == 403
    assert set_status(client, helper, tid, "REJECTED").status_code == 403           # no es suyo
    assign(client, admin, tid, "helper2@support.com")
    assert set_status(client, helper, tid, "IN_PROGRESS").status_code == 403       # es de helper2
    assert set_status(client, admin, tid, "IN_PROGRESS").status_code == 200          # ADMIN si puede


def test_assign_only_to_active_helpers(client, customer, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    cust_id = user_id(client, admin, "customer2@support.com")
    admin_id = user_id(client, admin, "admin1@support.com")
    for target in (cust_id, admin_id):
        assert client.post(f"/tickets/{tid}/assign", json={"assignee_id": target, "note": "asigno"}, headers=admin).status_code == 400
    hid = user_id(client, admin, "helper3@support.com")
    client.patch(f"/users/{hid}/status", json={"account_status": "SUSPENDED", "status_reason": "motivo valido"}, headers=admin)
    assert client.post(f"/tickets/{tid}/assign", json={"assignee_id": hid, "note": "asigno"}, headers=admin).status_code == 400


def test_reopen_rules(client, customer, customer2, helper, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assign(client, admin, tid)
    set_status(client, helper, tid, "RESOLVED", final_resolution="resuelto por ahora")
    assert client.post(f"/tickets/{tid}/reopen", json={"reason": "no es mio"}, headers=customer2).status_code == 403
    assert client.post(f"/tickets/{tid}/reopen", json={"reason": "no es mio"}, headers=helper).status_code == 403   # solo el solicitante
    for i in range(3):
        res = client.post(f"/tickets/{tid}/reopen", json={"reason": "sigue fallando"}, headers=customer)
        assert res.status_code == 200 and res.json()["reopen_count"] == i + 1 and res.json()["final_resolution"] is None
        set_status(client, helper, tid, "RESOLVED", final_resolution="resuelto otra vez")
    assert client.post(f"/tickets/{tid}/reopen", json={"reason": "cuarta vez"}, headers=customer).status_code == 400
    # CLOSED es definitivo: ya no se puede reabrir
    t2 = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assign(client, admin, t2)
    set_status(client, helper, t2, "CLOSED", note="cierro directo")
    assert client.post(f"/tickets/{t2}/reopen", json={"reason": "reabrir"}, headers=customer).status_code == 400


def test_customer_only_sees_own_and_list_filters(client, customer, customer2, helper, category_ids):
    new_ticket(client, customer, category_ids["Bug Report"], priority="HIGH")
    new_ticket(client, customer, category_ids["Payment Issue"], priority="LOW")
    assert client.get("/tickets", headers=customer).json()["total"] == 2
    assert client.get("/tickets", headers=customer2).json()["total"] == 0
    assert client.get("/tickets?priority=HIGH", headers=helper).json()["total"] == 1
    assert client.get("/tickets?unassigned=true", headers=helper).json()["total"] == 2
    tid = client.get("/tickets", headers=customer).json()["tickets"][0]["id"]
    assert client.get(f"/tickets/{tid}", headers=customer2).status_code == 403


# ================================================================== AUTOASIGNACION
def test_auto_assign_fifo_least_load_and_cap(client, customer, admin, helper, category_ids):
    for _ in range(14):
        assert new_ticket(client, customer, category_ids["Bug Report"]).status_code == 201
    assert client.post("/tickets/auto-assign", headers=helper).status_code == 403

    res = client.post("/tickets/auto-assign", headers=admin).json()
    assert res["assigned_count"] == 12 and res["pending_unassigned"] == 2      # 4 helpers x 3
    assert all(h["active_tickets"] == 3 for h in res["helper_workload"])
    # por orden de llegada: los 12 primeros ids
    assert [a["ticket_id"] for a in res["assigned"]] == list(range(1, 13))
    # reparto parejo: primero uno a cada helper, luego el segundo...
    assert len({a["assignee_id"] for a in res["assigned"][:4]}) == 4

    # al CERRAR un ticket se libera cupo y la siguiente autoasignacion toma uno pendiente
    first = res["assigned"][0]
    again = client.post("/tickets/auto-assign", headers=admin).json()
    assert again["assigned_count"] == 0                                         # nadie tiene cupo todavia
    closed = set_status(client, admin, first["ticket_id"], "CLOSED", note="cierro para liberar cupo")
    assert closed.status_code == 200
    freed = client.post("/tickets/auto-assign", headers=admin).json()
    assert freed["assigned_count"] == 1 and freed["assigned"][0]["assignee_id"] == first["assignee_id"]


def test_auto_assign_skips_suspended_helpers_and_picks_reopened(client, customer, admin, category_ids):
    for n in (1, 2, 3):
        hid = user_id(client, admin, f"helper{n}@support.com")
        client.patch(f"/users/{hid}/status", json={"account_status": "SUSPENDED", "status_reason": "motivo valido"}, headers=admin)
    for _ in range(5):
        new_ticket(client, customer, category_ids["Bug Report"])
    res = client.post("/tickets/auto-assign", headers=admin).json()
    assert res["assigned_count"] == 3 and {a["assignee_name"] for a in res["assigned"]} == {"Helper 4"}


# ================================================================== ESTADOS DE JUGADOR
def test_in_rest_only_activation_and_activation_only_for_in_rest(client, customer, helper, category_ids):
    assert new_ticket(client, customer, category_ids["Account Activation"]).status_code == 403   # ACTIVE no puede activar
    set_player(client, helper, 1, "IN_REST")
    assert new_ticket(client, customer, category_ids["Bug Report"]).status_code == 403
    assert new_ticket(client, customer, category_ids["Account Appeal"]).status_code == 403
    assert new_ticket(client, customer, category_ids["Account Activation"]).status_code == 201


def test_ticket_type_comes_from_category_flags_not_from_client(client, customer, admin, category_ids):
    set_player(client, admin, 1, "SUSPENDED")
    # un cliente no puede "disfrazar" un ticket normal: un jugador SUSPENDED solo admite categorias de apelacion
    res = new_ticket(client, customer, category_ids["Bug Report"], is_appeal=True)
    assert res.status_code == 403 and "only submit appeal" in res.json()["detail"]
    # una categoria nueva marcada como apelacion se comporta como apelacion aunque su nombre no lo diga
    created = client.post("/categories", json={"name": "Recurso especial", "is_appeal": True}, headers=admin).json()
    first = new_ticket(client, customer, created["id"])
    second = new_ticket(client, customer, created["id"])
    assert "(1/3" in first.json()["detail"] and "(2/3" in second.json()["detail"]


def test_blocked_player_allows_single_appeal(client, customer, customer2, admin, category_ids):
    set_player(client, admin, 1, "BLOCKED")
    assert new_ticket(client, customer, category_ids["Bug Report"]).status_code == 201     # ticket normal permitido
    assert new_ticket(client, customer, category_ids["Account Appeal"]).status_code == 201  # primera apelacion
    dup = new_ticket(client, customer2, category_ids["Account Appeal"])
    assert dup.status_code == 403
    assert account_status(client, admin, "customer2@support.com") == "SUSPENDED"
    assert client.get("/tickets", headers=customer2).status_code == 403                    # su token ya no sirve
    hist = client.get(f"/users/{user_id(client, admin, 'customer2@support.com')}/status-history", headers=admin).json()["history"]
    assert hist[0]["changed_by_user_id"] is None and "second appeal" in hist[0]["reason"]   # sancion automatica del sistema


def test_duplicate_appeal_on_active_player(client, customer, customer2, admin, category_ids):
    assert new_ticket(client, customer, category_ids["Account Appeal"]).status_code == 201
    assert new_ticket(client, customer2, category_ids["Account Appeal"]).status_code == 403
    assert account_status(client, admin, "customer2@support.com") == "SUSPENDED"


def test_suspended_player_three_attempts(client, customer, admin, category_ids):
    set_player(client, admin, 1, "SUSPENDED")
    cat = category_ids["Account Appeal"]
    r1, r2 = new_ticket(client, customer, cat), new_ticket(client, customer, cat)
    assert "(1/3" in r1.json()["detail"] and "(2/3" in r2.json()["detail"]
    assert account_status(client, admin, "customer1@support.com") == "ACTIVE"
    r3 = new_ticket(client, customer, cat)
    assert r3.status_code == 403 and "Third appeal" in r3.json()["detail"]
    assert account_status(client, admin, "customer1@support.com") == "SUSPENDED"


def test_attempts_counter_never_exceeds_three(client, customer, customer2, customer3, admin, category_ids):
    set_player(client, admin, 1, "SUSPENDED")
    cat = category_ids["Account Appeal"]
    for who in (customer, customer, customer, customer2, customer3):       # 5 intentos entre varias cuentas
        assert new_ticket(client, who, cat).status_code == 403             # nunca debe dar 500
    assert client.get(f"/players/{P1}", headers=admin).json()["suspended_appeal_attempts"] == 3


def test_rejected_attempts_do_not_count_as_real_appeal(client, customer, customer2, admin, category_ids):
    cat = category_ids["Account Appeal"]
    set_player(client, admin, 1, "SUSPENDED")
    new_ticket(client, customer, cat)                       # intento 1/3 rechazado
    set_player(client, admin, 1, "BLOCKED")
    real = new_ticket(client, customer2, cat)               # primera apelacion REAL
    assert real.status_code == 201, real.text
    assert account_status(client, admin, "customer2@support.com") == "ACTIVE"


def test_rejected_attempt_ticket_cannot_be_reopened(client, customer, admin, category_ids):
    set_player(client, admin, 1, "SUSPENDED")
    new_ticket(client, customer, category_ids["Account Appeal"])        # crea un ticket REJECTED
    set_player(client, admin, 1, "ACTIVE")
    rejected_id = client.get("/tickets", headers=customer).json()["tickets"][0]["id"]
    res = client.post(f"/tickets/{rejected_id}/reopen", json={"reason": "quiero reabrirlo"}, headers=customer)
    assert res.status_code == 400 and "cannot be reopened" in res.json()["detail"]


def test_suspend_and_restore_keeps_previous_status(client, customer, helper, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assign(client, admin, tid)
    set_status(client, helper, tid, "IN_PROGRESS")
    assert set_player(client, helper, 1, "SUSPENDED")["synced_tickets"] == 1
    assert tstatus(client, helper, tid) == "SUSPENDED"
    assert set_status(client, admin, tid, "IN_PROGRESS").status_code == 400            # congelado
    hid = user_id(client, admin, "helper2@support.com")
    assert client.post(f"/tickets/{tid}/assign", json={"assignee_id": hid, "note": "xyz"}, headers=admin).status_code == 400
    assert client.post(f"/tickets/{tid}/reopen", json={"reason": "xyz"}, headers=customer).status_code == 403
    client.post(f"/tickets/{tid}/notes", json={"note": "apelo esto", "is_appeal": True}, headers=customer)   # intento sobre el ticket
    set_player(client, helper, 1, "ACTIVE")
    assert tstatus(client, helper, tid) == "IN_PROGRESS"


def test_changing_to_in_rest_does_not_touch_tickets(client, customer, helper, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assign(client, admin, tid)
    assert set_player(client, helper, 1, "IN_REST")["synced_tickets"] == 0
    assert tstatus(client, helper, tid) == "ASSIGNED"


def test_suspending_requester_from_ticket(client, customer, admin, helper, owner, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assign(client, admin, tid)
    assert set_status(client, helper, tid, "REJECTED", suspend_requester_account=True).status_code == 403   # solo ADMIN/OWNER
    res = set_status(client, admin, tid, "REJECTED", note="spam comprobado", suspend_requester_account=True)
    assert res.status_code == 200 and res.json()["requester_suspended"] is True
    assert account_status(client, admin, "customer1@support.com") == "SUSPENDED"
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT message FROM notifications WHERE user_id=(SELECT id FROM users WHERE email='customer1@support.com')")
        assert any("support account has been suspended" in r["message"] for r in cur.fetchall())
    conn.close()
    # un ADMIN no puede suspender a otro ADMIN como solicitante de un ticket
    t2 = new_ticket(client, admin, category_ids["Bug Report"]).json()["id"]
    assert set_status(client, owner, t2, "REJECTED", suspend_requester_account=True).status_code == 200   # OWNER si puede con ADMIN
    assert account_status(client, owner, "admin1@support.com") == "SUSPENDED"


# ================================================================== CATEGORIAS / REPORTES / SISTEMA
def test_categories_crud_and_flags(client, admin, customer):
    created = client.post("/categories", json={"name": "Nueva categoria"}, headers=admin)
    assert created.status_code == 201 and created.json()["is_appeal"] is False
    cid = created.json()["id"]
    assert client.post("/categories", json={"name": "Nueva categoria"}, headers=admin).status_code == 409
    assert client.post("/categories", json={"name": "Doble tipo", "is_appeal": True, "is_activation": True}, headers=admin).status_code == 400
    assert client.patch(f"/categories/{cid}", json={"is_appeal": True, "is_activation": True}, headers=admin).status_code == 400
    assert client.patch(f"/categories/{cid}", json={"is_active": False}, headers=admin).status_code == 200
    names = [c["name"] for c in client.get("/categories", headers=customer).json()["categories"]]
    assert "Nueva categoria" not in names
    assert client.post("/categories", json={"name": "Otra categoria"}, headers=customer).status_code == 403


def test_reports_summary(client, customer, admin, helper, category_ids):
    for prio in ("HIGH", "HIGH", "LOW"):
        new_ticket(client, customer, category_ids["Bug Report"], priority=prio)
    new_ticket(client, customer, category_ids["Payment Issue"])
    assert client.get("/reports/summary", headers=helper).status_code == 403
    rep = client.get("/reports/summary", headers=admin).json()
    assert rep["total"] == 4
    assert {r["priority"]: r["total"] for r in rep["by_priority"]} == {"HIGH": 2, "MEDIUM": 1, "LOW": 1}
    assert {r["category"]: r["total"] for r in rep["by_category"]} == {"Bug Report": 3, "Payment Issue": 1}
    assert rep["by_status"][0]["status"] == "REGISTERED" and rep["by_assignee"][0]["assignee"] == "Unassigned"
    assert len(rep["by_period"]) == 1 and len(rep["helper_workload"]) == 4
    assert client.get("/reports/summary?priority=HIGH", headers=admin).json()["total"] == 2
    assert client.get("/reports/summary?date_from=2999-01-01", headers=admin).json()["total"] == 0
    assert client.get("/reports/summary?date_from=2026-02-01&date_to=2026-01-01", headers=admin).status_code == 400


def test_maintenance_mode(client, owner, admin, helper):
    assert client.patch("/system/maintenance", json={"in_maintenance": True, "maintenance_message": "Volvemos pronto"}, headers=helper).status_code == 403
    assert client.patch("/system/maintenance", json={"in_maintenance": True, "maintenance_message": "Volvemos pronto"}, headers=admin).status_code == 200
    assert client.get("/tickets", headers=helper).status_code == 503
    assert client.post("/auth/login", json={"email": "helper2@support.com", "password": "Helper1-123*"}).status_code == 503
    assert client.get("/tickets", headers=admin).status_code == 200
    assert client.get("/tickets", headers=owner).status_code == 200
    client.patch("/system/maintenance", json={"in_maintenance": False}, headers=owner)
    assert client.get("/tickets", headers=helper).status_code == 200


def test_notifications(client, customer, admin, category_ids):
    tid = new_ticket(client, customer, category_ids["Bug Report"]).json()["id"]
    assign(client, admin, tid)
    helper_headers = login_as(client, "helper1@support.com", "Helper1-123*")
    notes = client.get("/notifications/", headers=helper_headers).json()
    assert notes["unread_count"] == 1
    assert client.patch("/notifications/read-all", headers=helper_headers).json()["updated_count"] == 1
    assert client.get("/notifications/?only_unread=true", headers=helper_headers).json()["total"] == 0


def test_seed_reset_is_available():
    import seed_data
    assert callable(seed_data.reset) and callable(seed_data.seed)


def test_seed_can_run_twice_even_with_existing_owner(client):
    """Regresion: con el OWNER ya creado, volver a sembrar no debe fallar ni duplicar nada."""
    import seed_data
    conn = get_connection()
    q = "SELECT (SELECT COUNT(*) FROM users) AS u, (SELECT COUNT(*) FROM players) AS p, (SELECT COUNT(*) FROM categories) AS c"
    with conn.cursor() as cur:
        cur.execute(q)
        before = dict(cur.fetchone())
    seed_data.seed()
    seed_data.seed()
    with conn.cursor() as cur:
        cur.execute(q)
        after = dict(cur.fetchone())
    conn.close()
    assert before == after and before["u"] == 31


def test_owner_uniqueness_still_enforced_after_fix(client, owner):
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM roles WHERE name='OWNER'")
        owner_role = cur.fetchone()["id"]
        with pytest.raises(psycopg.errors.UniqueViolation):
            cur.execute("INSERT INTO users(full_name,email,password_hash,role_id) VALUES ('X','otro@x.com','h',%s)", (owner_role,))
    conn.rollback()
    with conn.cursor() as cur:   # tampoco se puede ascender a un segundo OWNER con un UPDATE
        cur.execute("SELECT id FROM users WHERE email='customer1@support.com'")
        cid = cur.fetchone()["id"]
        with pytest.raises(psycopg.errors.UniqueViolation):
            cur.execute("UPDATE users SET role_id=%s WHERE id=%s", (owner_role, cid))
    conn.rollback()
    conn.close()
