from app.db import get_connection
from app.dependencies import hash_password


def seed() -> None:
    customer_hash = hash_password("Customer1-123*")
    helper_hash = hash_password("Helper1-123*")
    admin_hash = hash_password("Admin1-123*")
    player_hash = hash_password("Player1-123*")

    with get_connection() as conn:
        with conn.cursor() as cur:
            # 0) Datos base que el sistema necesita para funcionar. Antes el seed asumia
            #    que ya existian (si faltaban roles fallaba con KeyError, y sin categorias
            #    no se podia crear ningun ticket).
            for role_name in ("CUSTOMER", "HELPER", "ADMIN"):
                cur.execute(
                    "INSERT INTO public.roles (name) VALUES (%s) ON CONFLICT (name) DO NOTHING;",
                    (role_name,),
                )

            # OJO: el backend detecta apelaciones y activaciones por el NOMBRE de la categoria
            # (si contiene "appeal" o "activation"), por eso esos nombres son importantes.
            categories = [
                ("Account Appeal", "Apelacion de bloqueo o baneo de un jugador"),
                ("Account Activation", "Activacion de una cuenta en descanso (IN_REST)"),
                ("Bug Report", "Errores o fallos del juego"),
                ("Payment Issue", "Problemas con compras o cobros"),
                ("Player Report", "Reporte de conducta de otro jugador"),
                ("General Support", "Otras consultas de soporte"),
            ]
            for cat_name, cat_description in categories:
                cur.execute(
                    """
                    INSERT INTO public.categories (name, description, is_active)
                    VALUES (%s, %s, TRUE)
                    ON CONFLICT (name) DO NOTHING;
                    """,
                    (cat_name, cat_description),
                )

            cur.execute(
                """
                INSERT INTO public.system_settings (id, in_maintenance, maintenance_message)
                VALUES (1, FALSE, 'In Maintenance')
                ON CONFLICT (id) DO NOTHING;
                """
            )

            # Fetch available roles
            cur.execute("SELECT id, name FROM public.roles;")
            roles_map = {row["name"]: row["id"] for row in cur.fetchall()}

            customer_role_id = roles_map["CUSTOMER"]
            helper_role_id = roles_map["HELPER"]
            admin_role_id = roles_map["ADMIN"]

            support_users: list[tuple[str, str, str, int]] = []

            # 1) 25 customers
            for i in range(1, 26):
                support_users.append(
                    (
                        f"customer{i}",
                        f"customer{i}@support.com",
                        customer_hash,
                        customer_role_id,
                    )
                )

            # 2) 4 helpers
            for i in range(1, 5):
                support_users.append(
                    (
                        f"helper{i}",
                        f"helper{i}@support.com",
                        helper_hash,
                        helper_role_id,
                    )
                )

            # 3) 1 admin
            support_users.append(
                (
                    "admin1",
                    "admin1@support.com",
                    admin_hash,
                    admin_role_id,
                )
            )

            # Total support users = 30
            for full_name, email, pwd_hash, role_id in support_users:
                cur.execute(
                    """
                    INSERT INTO public.users (full_name, email, password_hash, role_id, account_status)
                    VALUES (%s, %s, %s, %s, 'ACTIVE')
                    ON CONFLICT (email) DO NOTHING;
                    """,
                    (full_name, email, pwd_hash, role_id),
                )

            # 4) 30 game players
            players: list[tuple[str, str, str, str, str]] = []
            for i in range(1, 31):
                player_code = f"PLY{i:03d}X9Z1"
                nickname = f"@player{i}"
                game_username = f"player{i}_game"
                players.append(
                    (
                        player_code,
                        nickname,
                        game_username,
                        player_hash,
                        "ACTIVE",
                    )
                )

            for player_code, nickname, game_username, pwd_hash, status in players:
                cur.execute(
                    """
                    INSERT INTO public.players (player_code, nickname, game_username, password_hash, player_status)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (player_code) DO NOTHING;
                    """,
                    (player_code, nickname, game_username, pwd_hash, status),
                )

    print(
        "Seed completed: roles, 6 categories, system settings, "
        "30 support users (25 customers, 4 helpers, 1 admin) and 30 players."
    )


if __name__ == "__main__":
    seed()