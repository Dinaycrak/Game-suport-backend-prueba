"""Pruebas de integracion: necesitan una base PostgreSQL VACIA SOLO PARA PRUEBAS.

    export TEST_DATABASE_URL=postgresql://usuario:clave@localhost:5432/gamesupport_test
    export DB_SSLMODE=disable          # si es local sin SSL
    psql "$TEST_DATABASE_URL" -f database/schema.sql
    pytest -v

IMPORTANTE: las pruebas BORRAN todas las tablas antes de cada test. Por eso solo usan
TEST_DATABASE_URL y nunca el DATABASE_URL normal del proyecto.
"""
import os

import pytest

TEST_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_URL:
    pytest.skip("Define TEST_DATABASE_URL para correr las pruebas de integracion", allow_module_level=True)

os.environ["DATABASE_URL"] = TEST_URL
os.environ.setdefault("JWT_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from app.db import get_connection  # noqa: E402
from app.main import app  # noqa: E402
import seed_data  # noqa: E402

TABLES = (
    "notifications, ticket_history, tickets, player_status_history, players, "
    "user_status_history, users, categories, roles, system_settings"
)


@pytest.fixture(autouse=True)
def fresh_database():
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE;")
    conn.commit()
    conn.close()
    seed_data.seed()
    # el contador anti fuerza bruta vive en memoria: se reinicia entre pruebas
    from app import players
    players._FAILED_ATTEMPTS.clear()
    yield


@pytest.fixture()
def client():
    return TestClient(app)


def _login(client, email, password):
    res = client.post("/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


@pytest.fixture()
def owner(client):
    return _login(client, "owner1@support.com", "Owner1-123*")


@pytest.fixture()
def admin(client):
    return _login(client, "admin1@support.com", "Admin1-123*")


@pytest.fixture()
def helper(client):
    return _login(client, "helper1@support.com", "Helper1-123*")


@pytest.fixture()
def customer(client):
    return _login(client, "customer1@support.com", "Customer1-123*")


@pytest.fixture()
def customer2(client):
    return _login(client, "customer2@support.com", "Customer1-123*")


@pytest.fixture()
def customer3(client):
    return _login(client, "customer3@support.com", "Customer1-123*")


@pytest.fixture()
def category_ids(client, admin):
    res = client.get("/categories?include_inactive=true", headers=admin)
    return {c["name"]: c["id"] for c in res.json()["categories"]}
