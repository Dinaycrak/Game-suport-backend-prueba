"""Manejo central de errores inesperados."""
import logging

from fastapi import HTTPException

logger = logging.getLogger("game_support")


def server_error(context: str, exc: Exception) -> HTTPException:
    logger.exception("%s: %s", context, exc)
    return HTTPException(status_code=500, detail=f"{context}. Please try again later.")