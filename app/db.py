import os
from pathlib import Path
from urllib.parse import quote_plus, urlparse, urlunparse

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

BASE_DIR = Path(__file__).resolve().parent.parent

# El .env se lee UNA sola vez al importar el modulo. Antes se releia el
# archivo en cada conexion (o sea, en cada peticion).
load_dotenv(BASE_DIR / ".env", override=False)


def _normalize_db_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.username and parsed.password is not None:
        safe_password = quote_plus(parsed.password)
        netloc = f"{parsed.username}:{safe_password}@{parsed.hostname}"
        if parsed.port:
            netloc += f":{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))
    return raw_url


def get_connection() -> psycopg.Connection:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise RuntimeError("DATABASE_URL is not set in .env")
    normalized_url = _normalize_db_url(db_url)
    # DB_SSLMODE permite usar una base local sin SSL (por ejemplo "disable").
    # Por defecto sigue siendo "require", igual que antes.
    sslmode = os.getenv("DB_SSLMODE", "require")
    return psycopg.connect(normalized_url, sslmode=sslmode, row_factory=dict_row)
