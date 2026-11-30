"""Comprehensive Automated Security Test Suite for CSRF Protection in RAG-Agent.

Verifies:
1. CSRF token generation endpoints (/api/v1/auth/csrf-token and /api/auth/csrf-token)
2. Safe methods (GET, HEAD, OPTIONS) permitted without CSRF token
3. Strict Bearer token exemption (Authorization: Bearer <token>) on state-changing requests
4. Strict Bearer exemption precedence even when auth cookies are simultaneously present
5. Cookie-authenticated state-changing requests rejected (403 Forbidden) when CSRF token is missing
6. Cookie-authenticated state-changing requests rejected (403 Forbidden) when CSRF token is mismatched
7. Cookie-authenticated state-changing requests succeed (200/201) when matching CSRF token is provided
8. Legacy fallback cookie (csrf_token) and case-insensitive header (x-csrf-token) compatibility
9. Unauthenticated public state-changing requests (login/register) not blocked by CSRF
10. Unit-level validation and cryptographic entropy verification
"""

import secrets
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import create_access_token
from app.core.csrf import (
    CSRF_COOKIE_FALLBACK,
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    generate_csrf_token,
    validate_csrf_token,
)
from app.models.user import User


@pytest.fixture
def auth_user() -> User:
    """Provide a deterministic User model instance for test token generation."""
    return User(
        id="test-auth-user-id",
        email="testuser@example.com",
        username="testuser",
        role="admin",
        is_active=True,
    )


@pytest.fixture
def valid_jwt_token(auth_user: User) -> str:
    """Generate a signed JWT access token for the test user."""
    return create_access_token(auth_user)


# ==============================================================================
# 1. CSRF Token Generation Endpoint Tests
# ==============================================================================


@pytest.mark.asyncio
async def test_csrf_token_endpoint_v1(client: AsyncClient):
    """Verify GET /api/v1/auth/csrf-token returns token payload and sets rag_csrf_token cookie."""
    res = await client.get("/api/v1/auth/csrf-token")
    assert res.status_code == 200
    data = res.json()

    assert "csrf_token" in data
    assert isinstance(data["csrf_token"], str)
    assert len(data["csrf_token"]) == 64  # 32 bytes hex
    assert data["header_name"] == CSRF_HEADER_NAME

    # Verify Set-Cookie header contains rag_csrf_token
    assert CSRF_COOKIE_NAME in res.cookies
    assert res.cookies[CSRF_COOKIE_NAME] == data["csrf_token"]


@pytest.mark.asyncio
async def test_csrf_token_endpoint_legacy(client: AsyncClient):
    """Verify GET /api/auth/csrf-token legacy route returns token payload and sets cookie."""
    res = await client.get("/api/auth/csrf-token")
    assert res.status_code == 200
    data = res.json()

    assert "csrf_token" in data
    assert len(data["csrf_token"]) == 64
    assert data["header_name"] == CSRF_HEADER_NAME
    assert CSRF_COOKIE_NAME in res.cookies


# ==============================================================================
# 2. Safe HTTP Methods Allowed Without CSRF
# ==============================================================================


@pytest.mark.asyncio
async def test_safe_methods_with_cookie_auth_allowed(client: AsyncClient, valid_jwt_token: str):
    """Verify safe HTTP methods (GET, OPTIONS) proceed without CSRF checks."""
    cookies = {"access_token": valid_jwt_token}

    # GET request with cookie auth on protected resource
    res_get = await client.get("/api/v1/rooms", cookies=cookies)
    assert res_get.status_code == 200

    # GET request with cookie auth on health endpoint
    res_health = await client.get("/api/health", cookies=cookies)
    assert res_health.status_code == 200

    # OPTIONS preflight request with cookie auth (CORS preflight)
    res_options = await client.options(
        "/api/v1/rooms",
        headers={"Origin": "http://localhost:80", "Access-Control-Request-Method": "POST"},
        cookies=cookies,
    )
    assert res_options.status_code == 200
    assert res_options.status_code != 403


# ==============================================================================
# 3. Strict Bearer Token Exemption Tests
# ==============================================================================


@pytest.mark.asyncio
async def test_bearer_auth_exempt_from_csrf(client: AsyncClient, valid_jwt_token: str):
    """Verify state-changing requests with Authorization: Bearer <token> succeed without CSRF token."""
    headers = {"Authorization": f"Bearer {valid_jwt_token}"}
    payload = {
        "name": "Strict Bearer Room",
        "description": "Created via stateless Bearer token authorization",
    }

    # POST request with Bearer header and NO CSRF cookie/header
    res = await client.post("/api/v1/rooms", headers=headers, json=payload)
    assert res.status_code in (200, 201)
    data = res.json()
    assert data["name"] == "Strict Bearer Room"


@pytest.mark.asyncio
async def test_bearer_auth_precedence_over_cookies(client: AsyncClient, valid_jwt_token: str):
    """Verify Bearer token exemption takes strict precedence even when auth cookies are present."""
    headers = {"Authorization": f"Bearer {valid_jwt_token}"}
    # Cookies present, but NO CSRF token header
    cookies = {
        "access_token": valid_jwt_token,
        CSRF_COOKIE_NAME: "irrelevant_csrf_cookie_val",
    }
    payload = {
        "name": "Bearer Precedence Room",
        "description": "Bearer header must bypass CSRF regardless of ambient cookies",
    }

    res = await client.post("/api/v1/rooms", headers=headers, cookies=cookies, json=payload)
    assert res.status_code in (200, 201)
    data = res.json()
    assert data["name"] == "Bearer Precedence Room"


# ==============================================================================
# 4. Cookie-Authenticated State-Changing Requests: Missing CSRF Blocked (403)
# ==============================================================================


@pytest.mark.asyncio
async def test_cookie_auth_post_missing_csrf_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify POST request authenticated via cookie without CSRF token returns 403 Forbidden."""
    cookies = {"access_token": valid_jwt_token}
    payload = {"name": "CSRF Attack Room", "description": "Should be blocked"}

    res = await client.post("/api/v1/rooms", cookies=cookies, json=payload)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


@pytest.mark.asyncio
async def test_cookie_auth_put_missing_csrf_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify PUT request authenticated via cookie without CSRF token returns 403 Forbidden."""
    cookies = {"access_token": valid_jwt_token}
    payload = {"name": "Updated Room"}

    res = await client.put("/api/v1/rooms/some-room-id", cookies=cookies, json=payload)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


@pytest.mark.asyncio
async def test_cookie_auth_delete_missing_csrf_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify DELETE request authenticated via cookie without CSRF token returns 403 Forbidden."""
    cookies = {"access_token": valid_jwt_token}

    res = await client.delete("/api/v1/rooms/some-room-id", cookies=cookies)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


@pytest.mark.asyncio
async def test_legacy_token_cookie_missing_csrf_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify requests authenticated via legacy 'token' cookie without CSRF are also blocked."""
    cookies = {"token": valid_jwt_token}
    payload = {"name": "Legacy Cookie Attack"}

    res = await client.post("/api/v1/rooms", cookies=cookies, json=payload)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


# ==============================================================================
# 5. Cookie-Authenticated State-Changing Requests: Mismatched CSRF Blocked (403)
# ==============================================================================


@pytest.mark.asyncio
async def test_cookie_auth_mismatched_csrf_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify POST request with mismatched header and cookie CSRF tokens returns 403 Forbidden."""
    cookies = {
        "access_token": valid_jwt_token,
        CSRF_COOKIE_NAME: "correct_csrf_token_abc12345678901234567890123456789012",
    }
    headers = {
        CSRF_HEADER_NAME: "tampered_csrf_token_xyz12345678901234567890123456789012",
    }
    payload = {"name": "Mismatched Token Room"}

    res = await client.post("/api/v1/rooms", cookies=cookies, headers=headers, json=payload)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


@pytest.mark.asyncio
async def test_cookie_auth_header_present_cookie_missing_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify POST request with CSRF header but missing CSRF cookie returns 403 Forbidden."""
    cookies = {"access_token": valid_jwt_token}
    headers = {CSRF_HEADER_NAME: "some_header_token"}
    payload = {"name": "Missing Cookie Token"}

    res = await client.post("/api/v1/rooms", cookies=cookies, headers=headers, json=payload)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


@pytest.mark.asyncio
async def test_cookie_auth_cookie_present_header_missing_returns_403(client: AsyncClient, valid_jwt_token: str):
    """Verify POST request with CSRF cookie but missing CSRF header returns 403 Forbidden."""
    cookies = {
        "access_token": valid_jwt_token,
        CSRF_COOKIE_NAME: "valid_csrf_token_in_cookie",
    }
    payload = {"name": "Missing Header Token"}

    res = await client.post("/api/v1/rooms", cookies=cookies, json=payload)
    assert res.status_code == 403
    assert res.json() == {"detail": "CSRF token missing or invalid"}


# ==============================================================================
# 6. Cookie-Authenticated State-Changing Requests: Valid CSRF Succeeds
# ==============================================================================


@pytest.mark.asyncio
async def test_cookie_auth_valid_csrf_succeeds(client: AsyncClient, valid_jwt_token: str):
    """Verify POST request authenticated via cookie with valid matching CSRF token succeeds."""
    # First, acquire a genuine CSRF token from the server
    csrf_res = await client.get("/api/v1/auth/csrf-token")
    assert csrf_res.status_code == 200
    csrf_data = csrf_res.json()
    csrf_token = csrf_data["csrf_token"]

    cookies = {
        "access_token": valid_jwt_token,
        CSRF_COOKIE_NAME: csrf_token,
    }
    headers = {
        CSRF_HEADER_NAME: csrf_token,
    }
    payload = {
        "name": "Legitimate Cookie CSRF Room",
        "description": "Authenticated via cookie + matching Double-Submit CSRF header",
    }

    res = await client.post("/api/v1/rooms", cookies=cookies, headers=headers, json=payload)
    assert res.status_code in (200, 201)
    data = res.json()
    assert data["name"] == "Legitimate Cookie CSRF Room"


@pytest.mark.asyncio
async def test_fallback_cookie_and_lowercase_header_succeeds(client: AsyncClient, valid_jwt_token: str):
    """Verify fallback cookie name 'csrf_token' and lowercase header 'x-csrf-token' succeed."""
    raw_token = generate_csrf_token()

    cookies = {
        "access_token": valid_jwt_token,
        CSRF_COOKIE_FALLBACK: raw_token,
    }
    headers = {
        "x-csrf-token": raw_token,
    }
    payload = {
        "name": "Fallback CSRF Room",
        "description": "Compatible with fallback csrf_token cookie and x-csrf-token header",
    }

    res = await client.post("/api/v1/rooms", cookies=cookies, headers=headers, json=payload)
    assert res.status_code in (200, 201)
    data = res.json()
    assert data["name"] == "Fallback CSRF Room"


# ==============================================================================
# 7. Public Unauthenticated State-Changing Requests
# ==============================================================================


@pytest.mark.asyncio
async def test_public_unauthenticated_post_not_blocked_by_csrf(client: AsyncClient):
    """Verify public endpoints like login without cookies are not blocked by CSRF (returns 401)."""
    login_payload = {
        "username": "nonexistent@example.com",
        "password": "wrongpassword123",
    }

    # Request without any auth cookies
    res = await client.post("/api/auth/login", json=login_payload)
    # Must NOT be 403 Forbidden; auth route returns 401 Unauthorized for bad credentials
    assert res.status_code == 401
    assert "detail" in res.json()
    assert res.status_code != 403


# ==============================================================================
# 8. Cryptographic & Unit Validation Tests
# ==============================================================================


def test_generate_csrf_token_entropy():
    """Verify generated CSRF tokens have 256 bits of cryptographic entropy and are unique."""
    tokens = {generate_csrf_token() for _ in range(100)}
    assert len(tokens) == 100
    for tok in tokens:
        assert len(tok) == 64
        int(tok, 16)  # Must be valid hex


def test_validate_csrf_token_logic():
    """Verify constant-time validation logic against various inputs."""
    token = generate_csrf_token()

    # Exact match
    assert validate_csrf_token(token, token) is True

    # Whitespace trimming
    assert validate_csrf_token(f"  {token}  ", token) is True
    assert validate_csrf_token(token, f"{token}\n") is True

    # Mismatches
    assert validate_csrf_token(token, generate_csrf_token()) is False
    assert validate_csrf_token(token, "") is False
    assert validate_csrf_token("", token) is False
    assert validate_csrf_token(None, token) is False
    assert validate_csrf_token(token, None) is False
    assert validate_csrf_token(None, None) is False
