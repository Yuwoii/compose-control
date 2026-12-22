import hmac

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY = 16 * 1024  # bytes


def token_matches(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())


class ApiGuard:
    """Checks the token and limits the body for everything except /healthz.

    This is a middleware because FastAPI reads the body before it runs dependencies. Rejections close the connection,
    so the unread body is not drained either.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan" or (scope["type"] == "http" and scope["path"] == "/healthz"):
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            return

        headers = Headers(scope=scope)
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token_matches(token, self.token):
            unauthorized = JSONResponse(
                {"detail": "invalid token"}, 401, {"WWW-Authenticate": "Bearer", "Connection": "close"}
            )
            await unauthorized(scope, receive, send)
            return

        # Raised inside receive(), so it must be an HTTPException: FastAPI turns other errors there into a 400.
        too_large = HTTPException(413, "request body too large", {"Connection": "close"})
        length = headers.get("content-length", "")
        if length.isdecimal() and int(length) > MAX_BODY:
            await JSONResponse({"detail": too_large.detail}, 413, too_large.headers)(scope, receive, send)
            return

        seen = 0

        async def limited_receive() -> Message:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > MAX_BODY:
                raise too_large
            return message

        await self.app(scope, limited_receive, send)
