import logging
from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse

logger = logging.getLogger("game_support")


def server_error(context_message: str, exc: Exception) -> HTTPException:
    logger.error(f"{context_message}: {exc}", exc_info=True)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Error creating ticket. Please try again later.",
    )


async def global_exception_handler(request: Request, exc: Exception):
    logger.error(
        f"Error procesando la peticion {request.url.path}: {exc}",
        exc_info=True,
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Error creating ticket. Please try again later."},
    )