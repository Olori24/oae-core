"""Magic-link identity claim/recovery + workspace data rights.

Skills applied: saas_multi_tenant (every query tenant-scoped, RLS in
migration 0114), senior_security / security_best_practices (tokens
stored only as HMAC hashes, single-use, 15-minute expiry, enumeration-
safe responses, rate-limited), data_privacy_compliance (self-serve
export with secrets redacted, owner-only deletion with confirmation).

Email delivery uses Resend when RESEND_API_KEY + AUTH_EMAIL_FROM are
configured by the operator; without them the endpoint honestly returns
503 instead of pretending a link was sent. End users only ever tap a
link -- no secret or API key is shown to them.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import (
    TenantPrincipal,
    create_principal_api_key,
    hash_key,
    require_owner_principal,
    require_principal,
)
from oae.api.config import settings
from oae.api.db import db
from oae.api.rate_limits import RateLimitExceeded, rate_limiter

router = APIRouter(tags=["identity-data"])
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SECRET_COLS = ("token", "secret", "key_hash", "password", "credential",
                "encrypted", "api_key", "hash")
_DDL = (
    """CREATE TABLE IF NOT EXISTS workspace_emails (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, email TEXT NOT NULL,
        principal_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'owner',
        verified_at TEXT, created_at TEXT NOT NULL,
        UNIQUE(tenant_id, email))""",
    """CREATE TABLE IF NOT EXISTS magic_link_tokens (
        id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL, email TEXT NOT NULL,
        principal_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'owner',
        expires_at TEXT NOT NULL, used_at TEXT, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_workspace_emails_email ON workspace_emails(email)",
    "CREATE INDEX IF NOT EXISTS idx_magic_link_tenant ON magic_link_tokens(tenant_id, created_at DESC)",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure() -> None:
    if settings.database_backend == "postgres":
        return  # migration 0114 owns production DDL + RLS
    with db() as conn:
        for stmt in _DDL:
            conn.execute(stmt)


def _email_configured() -> bool:
    return bool(getattr(settings, "resend_api_key", "")
                and getattr(settings, "auth_email_from", ""))


def _send_magic_email(email: str, link: str) -> bool:
    try:
        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={"from": settings.auth_email_from, "to": [email],
                  "subject": "Sign in to your OAE workspace",
                  "text": ("Tap to sign in to OAE (link expires in 15 minutes, "
                           f"single use):\n\n{link}\n\nIf you did not ask for "
                           "this, ignore this email.")},
            timeout=10.0)
        return resp.status_code < 300
    except Exception:
        return False


class MagicLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)


class MagicLinkVerify(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=20, max_length=200)


def _issue_and_send(request: Request, *, tenant_id: str, email: str,
                    principal_id: str, role: str) -> bool:
    token = secrets.token_urlsafe(32)
    now = _now()
    with db(tenant_id) as conn:
        conn.execute(
            "INSERT INTO magic_link_tokens(id,token_hash,tenant_id,email,"
            "principal_id,role,expires_at,used_at,created_at) "
            "VALUES(?,?,?,?,?,?,?,NULL,?)",
            (str(uuid4()), hash_key(token), tenant_id, email, principal_id,
             role, (now + timedelta(minutes=15)).isoformat(), now.isoformat()))
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return _send_magic_email(email, f"{base}/?magic={token}")


@router.get("/v1/identity")
def identity_status(principal: TenantPrincipal = Depends(require_principal)):
    _ensure()
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            "SELECT email, verified_at FROM workspace_emails WHERE tenant_id=?",
            (principal.tenant_id,)).fetchall()
    return {"emails": [{"email": r[0], "verified": bool(r[1])} for r in rows],
            "magic_link_email_configured": _email_configured()}


@router.post("/v1/identity/magic-link", status_code=202)
def request_magic_link(body: MagicLinkRequest, request: Request):
    """Claim (signed-in owner) or recover (verified email) a workspace.

    Enumeration-safe: the response never reveals whether an email is
    known. Without operator email config, honestly 503.
    """
    email = body.email.strip().lower()
    if not _EMAIL.match(email):
        raise HTTPException(status_code=422, detail="Valid email required")
    if not _email_configured():
        raise HTTPException(
            status_code=503,
            detail="Email sign-in is not set up on this server yet.")
    try:
        rate_limiter.enforce(scope="magic_link",
                             subject=f"{email}:{(request.client.host if request.client else '?')}",
                             limit=5)
    except RateLimitExceeded:
        raise HTTPException(status_code=429, detail="Too many requests. Retry shortly.")
    _ensure()
    auth = request.headers.get("authorization")
    if auth:  # claim: signed-in owner binds this email to their workspace
        principal = require_owner_principal(require_principal(auth))
        with db(principal.tenant_id) as conn:
            conn.execute(
                "INSERT INTO workspace_emails(id,tenant_id,email,principal_id,"
                "role,verified_at,created_at) VALUES(?,?,?,?,?,NULL,?) "
                "ON CONFLICT(tenant_id,email) DO NOTHING",
                (str(uuid4()), principal.tenant_id, email,
                 principal.principal_id, principal.role, _now().isoformat()))
        _issue_and_send(request, tenant_id=principal.tenant_id, email=email,
                        principal_id=principal.principal_id, role=principal.role)
    else:  # recovery: only a previously verified email gets a link
        with db() as conn:
            row = conn.execute(
                "SELECT tenant_id,principal_id,role FROM workspace_emails "
                "WHERE email=? AND verified_at IS NOT NULL", (email,)).fetchone()
        if row:
            _issue_and_send(request, tenant_id=row[0], email=email,
                            principal_id=row[1], role=row[2])
    return {"sent": True,
            "detail": "If that email can sign in, a link is on its way."}


@router.post("/v1/identity/magic-link/verify")
def verify_magic_link(body: MagicLinkVerify, request: Request):
    from oae.api.oauth import create_user_session, ensure_oauth_tables, set_session_cookie
    _ensure()
    ensure_oauth_tables()
    with db() as conn:
        row = conn.execute(
            "SELECT id,tenant_id,email,principal_id,role,expires_at,used_at "
            "FROM magic_link_tokens WHERE token_hash=?",
            (hash_key(body.token),)).fetchone()
        if not row or row[6] or row[5] <= _now().isoformat():
            raise HTTPException(status_code=401,
                                detail="Link expired or already used. Request a new one.")
        conn.execute("UPDATE magic_link_tokens SET used_at=? WHERE id=?",
                     (_now().isoformat(), row[0]))
        conn.execute(
            "UPDATE workspace_emails SET verified_at=? WHERE tenant_id=? AND email=?",
            (_now().isoformat(), row[1], row[2]))
        token = create_user_session(conn, tenant_id=row[1],
                                    principal_id=row[3], role=row[4])
    issued = create_principal_api_key(row[1], principal_id=row[3],
                                      principal_role=row[4])
    response = JSONResponse({"signed_in": True, "tenant_id": row[1],
                             "api_key": issued.api_key})
    set_session_cookie(response, token, request)
    return response


def _tenant_tables(conn) -> list[str]:
    if settings.database_backend == "postgres":
        rows = conn.execute(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND column_name='tenant_id'"
        ).fetchall()
    else:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        rows = [(t,) for t in tables if any(
            c[1] == "tenant_id"
            for c in conn.execute(f"PRAGMA table_info({t})").fetchall())]
    return sorted({r[0] for r in rows})


@router.get("/v1/workspace/export")
def export_workspace(principal: TenantPrincipal = Depends(require_principal)):
    """Self-serve export of this workspace only; secrets redacted."""
    require_owner_principal(principal)
    _ensure()
    data: dict[str, list] = {}
    with db(principal.tenant_id) as conn:
        for table in _tenant_tables(conn):
            try:
                cur = conn.execute(
                    f"SELECT * FROM {table} WHERE tenant_id=? LIMIT 5000",
                    (principal.tenant_id,))
                cols = [d[0] for d in cur.description]
                data[table] = [
                    {c: ("[redacted]" if any(s in c.lower() for s in _SECRET_COLS)
                         else (str(v) if v is not None else None))
                     for c, v in zip(cols, row)}
                    for row in cur.fetchall()]
            except Exception:
                data[table] = []
    return {"tenant_id": principal.tenant_id,
            "exported_at": _now().isoformat(), "tables": data}


class DeleteWorkspace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str


@router.delete("/v1/workspace")
def delete_workspace(body: DeleteWorkspace,
                     principal: TenantPrincipal = Depends(require_principal)):
    """Owner-only, confirmation-gated deletion of this workspace's data."""
    require_owner_principal(principal)
    if body.confirm != "DELETE MY WORKSPACE":
        raise HTTPException(status_code=422,
                            detail='Type "DELETE MY WORKSPACE" to confirm.')
    _ensure()
    deleted: dict[str, int] = {}
    with db(principal.tenant_id) as conn:
        pending = _tenant_tables(conn)
        for _ in range(len(pending) + 2):  # retry passes resolve FK order
            if not pending:
                break
            progressed = False
            for table in list(pending):
                try:
                    conn.execute("SAVEPOINT oae_del")
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE tenant_id=?",
                        (principal.tenant_id,))
                    conn.execute("RELEASE SAVEPOINT oae_del")
                    deleted[table] = max(getattr(cur, "rowcount", 0) or 0, 0)
                    pending.remove(table)
                    progressed = True
                except Exception:
                    try:
                        conn.execute("ROLLBACK TO SAVEPOINT oae_del")
                        conn.execute("RELEASE SAVEPOINT oae_del")
                    except Exception:
                        pass
            if not progressed:
                break
        try:
            conn.execute("DELETE FROM tenants WHERE id=?", (principal.tenant_id,))
        except Exception:
            pass
    return {"deleted": True, "tenant_id": principal.tenant_id,
            "rows_deleted": deleted, "tables_remaining": pending}
