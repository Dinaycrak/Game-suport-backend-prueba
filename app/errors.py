"""Manejo central de errores inesperados.

Antes cada endpoint devolvia `detail=f"Error ...: {exc}"`, lo que filtraba al
cliente mensajes internos de PostgreSQL (nombres de tablas, constraints, etc.).
Ahora el detalle completo va solo al log del servidor.
"""
import logging

from fastapi import HTTPException

logger = logging.getLogger("game_support")


def server_error(context: str, exc: Exception) -> HTTPException:
    logger.exception("%s: %s", context, exc)
    return HTTPException(status_code=500, detail=f"{context}. Please try again later.")
