"""Datos semilla del sistema Game Support.

    python seed_data.py            -> inserta lo que falte (no borra nada, se puede repetir)
    python seed_data.py --reset    -> BORRA TODAS LAS TABLAS y vuelve a sembrar (pide confirmacion)
    python seed_data.py --reset --yes   -> igual, sin preguntar (para scripts)
"""
import sys

from app.db import get_connection
from app.dependencies import hash_password

TABLES = (
    "notifications, ticket_history, tickets, player_status_history, players, "
    "user_status_history, users, categories, roles, system_settings"
)

# (nombre, descripcion, is_appeal, is_activation)
# OJO: el TIPO de ticket lo definen las banderas is_appeal / is_activation, no el nombre.
CATEGORIES = [
    ("Account Appeal", "Apelacion de bloqueo o baneo de un jugador", True, False),
    ("Account Activation", "Activacion de una cuenta en descanso (IN_REST)", False, True),
    ("Bug Report", "Errores o fallos del juego", False, False),
    ("Hack Report", "Reporte de trampas o hacks", False, False),
    ("Payment Issue", "Problemas con compras o cobros", False, False),
    ("Suggestion", "Sugerencias para el juego", False, False),
    ("Player Report", "Reporte de conducta de otro jugador", False, False),
    ("General Support", "Otras consultas de soporte", False, False),
]


def reset() -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE;")
    print("Todas las tablas fueron vaciadas.")


def seed() -> None:
    owner_hash = hash_password("Owner1-123*")
    admin_hash = hash_password("Admin1-123*")
    helper_hash = hash_password("Helper1-123*")
    customer_hash = hash_password("Customer1-123*")
    player_hash = hash_password("Player1-123*")

    with get_connection() as conn:
        with conn.cursor() as cur:
            for role_name in ("CUSTOMER", "HELPER", "ADMIN", "OWNER"):
                cur.execute(
                    "INSERT INTO public.roles (name) VALUES (%s) ON CONFLICT (name) DO NOTHING;",
                    (role_name,),
                )

            for name, description, is_appeal, is_activation in CATEGORIES:
                cur.execute(
                    """
                    INSERT INTO public.categories (name, description, is_active, is_appeal, is_activation)
                    VALUES (%s, %s, TRUE, %s, %s)
                    ON CONFLICT (name) DO UPDATE
                    SET is_appeal = EXCLUDED.is_appeal, is_activation = EXCLUDED.is_activation;
                    """,
                    (name, description, is_appeal, is_activation),
                )

            cur.execute(
                """
                INSERT INTO public.system_settings (id, in_maintenance, maintenance_message)
                VALUES (1, FALSE, 'In Maintenance')
                ON CONFLICT (id) DO NOTHING;
                """
            )

            cur.execute("SELECT id, name FROM public.roles;")
            roles = {row["name"]: row["id"] for row in cur.fetchall()}

            users = [("Owner One", "owner1@support.com", owner_hash, "OWNER")]
            users.append(("Admin One", "admin1@support.com", admin_hash, "ADMIN"))
            users += [(f"Helper {i}", f"helper{i}@support.com", helper_hash, "HELPER") for i in range(1, 5)]
            users += [(f"Customer {i}", f"customer{i}@support.com", customer_hash, "CUSTOMER") for i in range(1, 26)]

            for full_name, email, pwd_hash, role_name in users:
                cur.execute(
                    """
                    INSERT INTO public.users (full_name, email, password_hash, role_id, account_status)
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    ON CONFLICT (email) DO NOTHING;
                    """,
                    (full_name, email, pwd_hash, roles[role_name]),
                )

            for i in range(1, 31):
                cur.execute(
                    """
                    INSERT INTO public.players
                        (player_code, nickname, game_username, password_hash, player_status)
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    ON CONFLICT (player_code) DO NOTHING;
                    """,
                    (f"PLY{i:03d}X9Z1", f"@player{i}", f"player{i}_game", player_hash),
                )

    print(
        "Seed completado: 4 roles, 8 categorias, ajustes del sistema, 31 usuarios de soporte "
        "(1 OWNER, 1 ADMIN, 4 HELPER, 25 CUSTOMER) y 30 jugadores."
    )


if __name__ == "__main__":
    if "--reset" in sys.argv:
        if "--yes" not in sys.argv:
            answer = input("Esto BORRA TODOS los datos de la base. Escribe BORRAR para continuar: ")
            if answer.strip() != "BORRAR":
                print("Cancelado.")
                sys.exit(1)
        reset()
    seed()
