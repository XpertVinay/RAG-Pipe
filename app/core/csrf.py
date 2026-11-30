"""Double-Submit Cookie CSRF Protection for RAG-Agent FastAPI.

Enforces CSRF token validation on state-changing requests (POST, PUT, PATCH, DELETE)
that rely on cookie-based authentication, while strictly exempting stateless Bearer token authorization.
"""

import secrets
from typing import Optional, Set
from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import get_settings

CSRF_COOKIE_NAME = "rag_csrf_token"
CSRF_COOKIE_FALLBACK = "csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"

SAFE_METHODS: Set[str] = {"GET", "HEAD", "OPTIONS", "TRACE"}
AUTH_COOKIE_NAMES: Set[str] = {"access_token", "token"}


def generate_csrf_token() -> str:
    """Generate a cryptographically secure 256-bit (32 bytes) hex CSRF token."""
    return secrets.token_hex(32)


def validate_csrf_token(cookie_token: Optional[str], header_token: Optional[str]) -> bool:
    """Validate that header and cookie CSRF tokens match using constant-time comparison."""
    if not cookie_token or not header_token:
        return False
    return secrets.compare_digest(cookie_token.strip(), header_token.strip())


def set_csrf_cookie(
    response: Response,
    token: str,
    secure: Optional[bool] = None,
) -> None:
    """Set the rag_csrf_token cookie on an HTTP response with secure defaults."""
    settings = get_settings()
    is_prod = getattr(settings, "APP_ENV", "").lower() == "production"
    is_secure = is_prod if secure is None else secure
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=token,
        max_age=86400 * 7,  # 7 days
        path="/",
        samesite="lax",
        httponly=False,  # Must be readable by client JavaScript for Double-Submit pattern
        secure=is_secure,
    )


csrf_router = APIRouter(tags=["csrf", "auth"])


@csrf_router.get("/api/v1/auth/csrf-token")
@csrf_router.get("/api/auth/csrf-token")
async def get_csrf_token(request: Request) -> JSONResponse:
    """Acquire or refresh a Double-Submit CSRF token and set the rag_csrf_token cookie.

    Returns the token and expected header name for client-side API requests.
    """
    token = generate_csrf_token()
    response = JSONResponse(
        content={
            "csrf_token": token,
            "header_name": CSRF_HEADER_NAME,
        }
    )
    set_csrf_cookie(response, token)
    return response


class CSRFProtectionMiddleware:
    """ASGI Middleware implementing Double-Submit Cookie CSRF protection.

    Rules:
    1. Safe methods (GET, HEAD, OPTIONS, TRACE) are always allowed.
    2. Strict Bearer exemption: Requests with `Authorization: Bearer <token>` are 100% exempt.
    3. State-changing requests (POST, PUT, PATCH, DELETE) carrying cookie authentication
       (`access_token` or `token`) must provide a valid `X-CSRF-Token` header matching
       the `rag_csrf_token` (or `csrf_token`) cookie.
    4. Unauthenticated state-changing requests without auth cookies proceed to route handling.
    5. Missing or mismatched CSRF tokens return HTTP 403 Forbidden.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if method in SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)

        # STRICT BEARER EXEMPTION: Any request with Authorization: Bearer <token> is 100% exempt
        auth_header = headers.get("authorization")
        if auth_header:
            parts = auth_header.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
                state = scope.setdefault("state", {})
                state["csrf_exempt"] = True
                state["csrf_reason"] = "bearer_exemption"
                await self.app(scope, receive, send)
                return

        # Check for cookie authentication without consuming the receive stream
        req = Request(scope)
        cookies = req.cookies

        has_auth_cookie = bool(cookies.get("access_token") or cookies.get("token"))
        if not has_auth_cookie:
            # Not cookie-authenticated (e.g. public login/register or open endpoints)
            await self.app(scope, receive, send)
            return

        # Cookie-authenticated state-changing request -> enforce CSRF validation
        header_token = headers.get("x-csrf-token")
        cookie_token = cookies.get(CSRF_COOKIE_NAME) or cookies.get(CSRF_COOKIE_FALLBACK)

        if not validate_csrf_token(cookie_token, header_token):
            response = JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": "CSRF token missing or invalid"},
            )
            await response(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        state["csrf_validated"] = True
        await self.app(scope, receive, send)
