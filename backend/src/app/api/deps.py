"""Reusable FastAPI auth dependencies."""

from __future__ import annotations

import hmac
import logging
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from backend.src.app.core.config import Settings, get_settings
from backend.src.app.core.security import decode_access_token
from backend.src.app.db.session import get_db
from backend.src.app.services.auth import get_admin_by_username
from backend.src.entity.admin_user import AdminUser

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)
_service_header = APIKeyHeader(name="X-Service-Token", auto_error=False)
_agent_header = APIKeyHeader(name="X-Agent-Token", auto_error=False)

AGENT_USERNAME = "claude-agent"
AGENT_TOKEN_MIN_LENGTH = 32


def _unauthorized(detail: str = "Not authenticated") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _forbidden(detail: str = "Not authorized") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _agent_admin(agent_token: str | None, settings: Settings) -> AdminUser | None:
    """Admin dell'agente se `X-Agent-Token` combacia con ``AGENT_API_TOKEN`` (confronto a tempo costante,
    valore mai nei log). Utente transitorio, mai salvato: niente password, niente accesso alle credenziali."""
    expected = (settings.agent_api_token or "").strip()
    if len(expected) < AGENT_TOKEN_MIN_LENGTH or not _service_token_valid(agent_token, [expected]):
        return None
    return AdminUser(username=AGENT_USERNAME, is_active=True)


def get_current_admin(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Security(_bearer_scheme)
    ],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    agent_token: Annotated[str | None, Security(_agent_header)],
) -> AdminUser:
    if credentials is None or credentials.scheme.lower() != "bearer":
        agent = _agent_admin(agent_token, settings)
        if agent is not None:
            return agent
        raise _unauthorized()
    token = credentials.credentials
    try:
        payload = decode_access_token(token, settings)
    except jwt.ExpiredSignatureError as exc:
        raise _unauthorized("Access token expired") from exc
    except jwt.InvalidTokenError as exc:
        logger.info("Rejected invalid admin access token")
        raise _unauthorized("Invalid access token") from exc

    username = payload.get("sub")
    if not isinstance(username, str) or not username:
        raise _unauthorized("Invalid access token")

    admin = get_admin_by_username(db, username)
    if admin is None:
        raise _unauthorized("Invalid access token")
    if not admin.is_active:
        raise _forbidden("Admin account is disabled")
    return admin


def require_admin(
    admin: Annotated[AdminUser, Depends(get_current_admin)],
) -> AdminUser:
    """Dependency that requires a valid active admin session."""
    return admin


def require_human_admin(
    admin: Annotated[AdminUser, Depends(get_current_admin)],
) -> AdminUser:
    """Come `require_admin`, ma rifiuta l'agente: credenziali e chiavi dei provider restano solo all'utente."""
    if admin.username == AGENT_USERNAME:
        raise _forbidden("Not allowed for the agent")
    return admin


def _accepted_service_keys(settings: Settings) -> list[str]:
    """Current and optional previous service keys (for rotation)."""
    keys: list[str] = []
    for value in (settings.service_api_key, settings.service_api_key_previous):
        cleaned = (value or "").strip()
        if cleaned and cleaned not in keys:
            keys.append(cleaned)
    return keys


def _service_token_valid(provided: str | None, expected_keys: list[str]) -> bool:
    """Constant-time compare against one or more accepted keys. Never logs the value."""
    if not provided or not expected_keys:
        return False
    provided_bytes = provided.encode("utf-8")
    matched = False
    for expected in expected_keys:
        expected_bytes = expected.encode("utf-8")
        if len(provided_bytes) != len(expected_bytes):
            # Length mismatch: still run a dummy compare to reduce timing skew.
            hmac.compare_digest(provided_bytes, provided_bytes)
            continue
        if hmac.compare_digest(provided_bytes, expected_bytes):
            matched = True
    return matched


def require_service_token(
    service_token: Annotated[str | None, Security(_service_header)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Dedicated bot/service protection via ``X-Service-Token``.

    Independent from admin JWT and from Telegram end-user identity.
    Requires ``SERVICE_API_KEY`` (and optionally ``SERVICE_API_KEY_PREVIOUS``) via env.
    """
    expected_keys = _accepted_service_keys(settings)
    if not expected_keys:
        logger.info("Rejected service request: service API key is not configured")
        raise _unauthorized()
    if not _service_token_valid(service_token, expected_keys):
        logger.info("Rejected request with missing or invalid service token")
        raise _unauthorized()


def require_admin_or_service(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Security(_bearer_scheme)
    ],
    service_token: Annotated[str | None, Security(_service_header)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    agent_token: Annotated[str | None, Security(_agent_header)],
) -> AdminUser | None:
    """Allow admin JWT or service token on bot-shared read endpoints.

    When ``SERVICE_API_KEY`` is empty and ``ALLOW_UNAUTHENTICATED_SERVICE_READS``
    is true, anonymous access remains allowed (local / backward compatible).
    Not related to Telegram user identity — only bot→API service auth or admin JWT.
    """
    if credentials is not None and credentials.scheme.lower() == "bearer":
        return get_current_admin(credentials, db, settings, agent_token)
    agent = _agent_admin(agent_token, settings)
    if agent is not None:
        return agent

    expected_keys = _accepted_service_keys(settings)
    if expected_keys:
        if _service_token_valid(service_token, expected_keys):
            return None
        logger.info("Rejected request with missing or invalid service token")
        raise _unauthorized()

    if settings.allow_unauthenticated_service_reads:
        return None

    raise _unauthorized()
