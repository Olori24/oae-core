import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from oae.api.config import settings
from oae.api.db import db

_PBKDF2_ITERATIONS = 310_000
_HASH_PREFIX = "pbkdf2_sha256"
_HMAC_PREFIX = "hmac_sha256"
# Fallback pepper for local/dev only; production sets API_KEY_PEPPER. API keys
# are 256-bit random tokens, so a fast keyed hash is sufficient and avoids
# paying password-grade PBKDF2 CPU on every authenticated request.
_DEV_PEPPER = "oae-dev-api-key-pepper"
_DUMMY_DIGEST = "0" * 64
_KEY_PREFIX_LENGTH = 12
_MAX_API_KEY_LENGTH = 256
_PRINCIPAL_ROLES = frozenset({"owner", "operator", "approver", "viewer"})
_REQUESTER_ROLES = frozenset({"owner", "operator"})
_APPROVER_ROLES = frozenset({"owner", "approver"})


@dataclass(frozen=True)
class TenantPrincipal:
    tenant_id: str
    key_id: str
    principal_id: str
    role: str
    # None = workspace API key (full role). A frozenset = OAuth access
    # token, additionally capped to these scopes (oae:read/write/approve).
    scopes: frozenset[str] | None = None
    auth_method: str = "api_key"


@dataclass(frozen=True)
class IssuedApiKey:
    id: str
    tenant_id: str
    principal_id: str
    principal_role: str
    api_key: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pepper() -> bytes:
    return (settings.api_key_pepper or _DEV_PEPPER).encode("utf-8")


def hash_key(raw: str) -> str:
    """Hash a high-entropy API key with HMAC-SHA256 keyed by the pepper."""
    digest = hmac.new(_pepper(), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{_HMAC_PREFIX}${digest}"


def _needs_rehash(stored: str) -> bool:
    return not stored.startswith(f"{_HMAC_PREFIX}$")


def _dummy_verify(raw: str) -> None:
    """Constant-shape work on prefix miss so timing does not reveal prefixes."""
    digest = hmac.new(_pepper(), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    hmac.compare_digest(digest, _DUMMY_DIGEST)


def _verify_hash(raw: str, stored: str) -> bool:
    if stored.startswith(f"{_HMAC_PREFIX}$"):
        digest = hmac.new(_pepper(), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(digest, stored.removeprefix(f"{_HMAC_PREFIX}$"))
    parts = stored.split("$", 3)
    if len(parts) == 4 and parts[0] == _HASH_PREFIX:
        try:
            iterations = int(parts[1])
            salt = base64.urlsafe_b64decode(parts[2] + "===")
            expected = base64.urlsafe_b64decode(parts[3] + "===")
        except (TypeError, ValueError):
            return False
        # Bound work from a stored hash so a corrupt/tampered row cannot turn
        # every unauthenticated request into unbounded PBKDF2 CPU burn.
        if not 1 <= iterations <= 2_000_000 or not 8 <= len(salt) <= 64 or len(expected) != 32:
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", raw.encode("utf-8"), salt, iterations
        )
        return hmac.compare_digest(actual, expected)

    # Backward compatibility for keys issued by the previous HMAC scheme.
    if not settings.api_key_pepper:
        return False
    legacy = hmac.new(
        settings.api_key_pepper.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(legacy, stored)


def issue_api_key(tenant_id: str) -> str:
    return "oae_" + secrets.token_urlsafe(32)


def create_api_key(
    tenant_id: str,
    *,
    principal_id: str | None = None,
    principal_role: str = "owner",
) -> str:
    return create_principal_api_key(
        tenant_id,
        principal_id=principal_id,
        principal_role=principal_role,
    ).api_key


def create_principal_api_key(
    tenant_id: str,
    *,
    principal_id: str | None = None,
    principal_role: str,
) -> IssuedApiKey:
    if principal_role not in _PRINCIPAL_ROLES:
        raise ValueError("Unsupported API key principal role")
    raw = issue_api_key(tenant_id)
    key_id = str(uuid4())
    resolved_principal_id = principal_id or key_id
    with db(tenant_id) as conn:
        conn.execute(
            """
            INSERT INTO api_keys(
                id,tenant_id,key_prefix,key_hash,principal_id,principal_role,created_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                key_id,
                tenant_id,
                raw[:_KEY_PREFIX_LENGTH],
                hash_key(raw),
                resolved_principal_id,
                principal_role,
                _now(),
            ),
        )
    return IssuedApiKey(
        id=key_id,
        tenant_id=tenant_id,
        principal_id=resolved_principal_id,
        principal_role=principal_role,
        api_key=raw,
    )


def revoke_principal_api_key(*, tenant_id: str, key_id: str) -> bool:
    with db(tenant_id) as conn:
        changed = conn.execute(
            "UPDATE api_keys SET revoked_at=? WHERE id=? AND tenant_id=? AND revoked_at IS NULL",
            (_now(), key_id, tenant_id),
        ).rowcount
    return changed == 1


# Declared as a security scheme so OpenAPI consumers (and API-key UIs) can
# discover how to authenticate; auto_error=False keeps our 401 contract.
_bearer_scheme = HTTPBearer(auto_error=False, description="OAE tenant API key")


def _lookup_api_key(conn, prefix: str):
    rows = conn.execute(
        """
        SELECT id,tenant_id,key_hash,COALESCE(principal_id,id),COALESCE(principal_role,'owner')
        FROM api_keys WHERE revoked_at IS NULL AND key_prefix=?
        """,
        (prefix,),
    ).fetchall()
    legacy_rows = False
    if not rows:
        # Existing keys created before prefix indexing remain valid.
        legacy_rows = True
        rows = conn.execute(
            """
            SELECT id,tenant_id,key_hash,COALESCE(principal_id,id),COALESCE(principal_role,'owner')
            FROM api_keys WHERE revoked_at IS NULL AND key_prefix IS NULL
            """
        ).fetchall()
    return rows, legacy_rows


def _check_not_banned(principal: TenantPrincipal) -> TenantPrincipal:
    """Platform-admin ban enforcement (migration 0117). Missing table
    (pre-migration) never breaks auth; a banned tenant gets 403 on
    every path: API key, browser session and OAuth token."""
    try:
        with db(statement_timeout_ms=10000) as conn:
            row = conn.execute(
                "SELECT banned FROM platform_tenant_status WHERE tenant_id=?",
                (principal.tenant_id,)).fetchone()
    except Exception:
        return principal
    if row and row[0]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="This workspace has been suspended. "
                                   "Contact support.")
    return principal


def require_principal(
    credentials: HTTPAuthorizationCredentials | str | None = Security(_bearer_scheme),
    _conn=Depends(lambda: None),
    request: Request = None,  # type: ignore[assignment]
) -> TenantPrincipal:
    if isinstance(credentials, HTTPAuthorizationCredentials):
        authorization = (
            f"{credentials.scheme} {credentials.credentials}"
            if credentials.scheme.lower() == "bearer"
            else None
        )
    else:
        authorization = credentials
    if not authorization or not authorization.startswith("Bearer "):
        # Signed-in browser session (magic-link / one-click consent).
        # Cookie is HttpOnly + SameSite=Lax, so cross-site POSTs do not
        # carry it; bearer keys remain the API/MCP path.
        if request is not None and request.cookies.get("oae_session"):
            from oae.api.oauth import ensure_oauth_tables, session_principal
            ensure_oauth_tables()
            with db(statement_timeout_ms=10000) as owned:
                principal = session_principal(request, owned)
            if principal is not None and principal.role in _PRINCIPAL_ROLES:
                return _check_not_banned(principal)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer API key required",
        )
    raw = authorization.removeprefix("Bearer ").strip()
    if not raw or len(raw) > _MAX_API_KEY_LENGTH:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    if raw.startswith("oae_at_"):
        # OAuth access token (Claude/ChatGPT connectors). Local import:
        # oauth.py imports require_principal for its consent screen.
        from oae.api.oauth import authenticate_oauth_token

        principal = authenticate_oauth_token(raw)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token"
            )
        return _check_not_banned(principal)

    prefix = raw[:_KEY_PREFIX_LENGTH]
    if not hasattr(_conn, 'execute'):  # Depends default on direct calls
        _conn = None
    if _conn is not None:
        rows, legacy_rows = _lookup_api_key(_conn, prefix)
    else:
        with db(statement_timeout_ms=10000) as owned:
            rows, legacy_rows = _lookup_api_key(owned, prefix)
    for row in rows:
        if _verify_hash(raw, str(row[2])):
            role = str(row[4])
            if role not in _PRINCIPAL_ROLES:
                continue
            if legacy_rows or _needs_rehash(str(row[2])):
                # Transparent migration: self-heal the prefix index and
                # rehash legacy PBKDF2/bare-HMAC keys to HMAC-SHA256 so
                # later requests avoid per-request PBKDF2 CPU.
                update = (
                    "UPDATE api_keys SET key_prefix=?, key_hash=? WHERE id=?"
                )
                params = (prefix, hash_key(raw), str(row[0]))
                if _conn is not None:
                    _conn.execute(update, params)
                else:
                    with db(statement_timeout_ms=10000) as owned:
                        owned.execute(update, params)
            return _check_not_banned(TenantPrincipal(
                key_id=str(row[0]),
                tenant_id=str(row[1]),
                principal_id=str(row[3]),
                role=role,
            ))
    _dummy_verify(raw)
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")


def require_tenant(
    credentials: HTTPAuthorizationCredentials | str | None = Security(_bearer_scheme),
    request: Request = None,  # type: ignore[assignment]
) -> str:
    return require_principal(credentials, request=request).tenant_id


def _require_scope(principal: TenantPrincipal, scope: str) -> None:
    if principal.scopes is not None and scope not in principal.scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Insufficient scope: {scope} required",
        )


def require_requester_principal(principal: TenantPrincipal) -> TenantPrincipal:
    if principal.role not in _REQUESTER_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Requester role required")
    _require_scope(principal, "oae:write")
    return principal


def require_approver_principal(principal: TenantPrincipal) -> TenantPrincipal:
    if principal.role not in _APPROVER_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Approver role required")
    _require_scope(principal, "oae:approve")
    return principal


def require_owner_principal(principal: TenantPrincipal) -> TenantPrincipal:
    # OAuth tokens never manage workspace keys, whatever their role/scope.
    if principal.role != "owner" or principal.scopes is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Owner role required")
    return principal
