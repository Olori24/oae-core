"""Platform-owner /admin (CEO standard, confirmed 2026-12-25).

Separate /admin restricted server-side to a *verified* platform owner:
the signed-in principal must be a workspace owner (never an OAuth-scoped
token) whose workspace has a verified email (magic-link claim) on the
platform-owner allowlist. Allowlist comes from PLATFORM_OWNER_EMAILS
(comma-separated) and defaults to the CEO's known addresses; a tenant
owner role alone never grants platform access.

Shows users, signup, last login, ban/unban, delete, failed/outstanding
payments, revenue, active users, most used, errors, safe support
(summary + notes, no impersonation, no secrets), notifications,
refunds and audit. Every mutating action is audit-logged.

Truthful gated gaps: there is no verified Paystack webhook/charge
reconciliation yet, so "failed payments" has no provider failure events
to show (outstanding unpaid/link_sent are shown instead) and a refund
here records/marks the refund -- it does not execute a provider refund.
Notifications are stored platform notices; email/push delivery is not
proven (Resend key rejected 401 on 2026-12-25) and is labelled gated.

Skills applied: saas_multi_tenant_nsos (cross-tenant admin is a separate
server gate, tenant data never leaks to non-owners), senior_security_nsos
(verified-email allowlist, no OAuth tokens, audit every mutation, ban
enforced in auth), analytics_tracking_nsos (decision metrics),
mobile_design_nsos + premium_web_design_nsos + accessibility_auditor_nsos
(responsive cards, 44px targets, focus-visible, reduced motion),
data_privacy_compliance_nsos (support view excludes secrets/PII detail).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import TenantPrincipal, require_principal
from oae.api.config import settings
from oae.api.db import db

router = APIRouter(tags=["platform-admin"])

_DEFAULT_OWNER_EMAILS = "bakande11@gmail.com,hello@nsos.top"

_DDL = (
    """CREATE TABLE IF NOT EXISTS platform_tenant_status (
        tenant_id TEXT PRIMARY KEY, banned INTEGER NOT NULL DEFAULT 0,
        reason TEXT, updated_by TEXT, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS platform_admin_audit (
        id TEXT PRIMARY KEY, actor_tenant_id TEXT, actor_email TEXT,
        action TEXT NOT NULL, target_tenant_id TEXT, detail TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS platform_notifications (
        id TEXT PRIMARY KEY, tenant_id TEXT, title TEXT NOT NULL,
        body TEXT NOT NULL, created_by TEXT, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS platform_support_notes (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, note TEXT NOT NULL,
        created_by TEXT, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_platform_audit_created "
    "ON platform_admin_audit(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_platform_notifications_tenant "
    "ON platform_notifications(tenant_id, created_at DESC)",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure() -> None:
    if settings.database_backend == "postgres":
        return  # migration 0117 owns production DDL
    with db() as conn:
        for stmt in _DDL:
            conn.execute(stmt)


def owner_emails() -> set[str]:
    raw = getattr(settings, "platform_owner_emails", "") or _DEFAULT_OWNER_EMAILS
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def _table_exists(conn, name: str) -> bool:
    try:
        if settings.database_backend == "postgres":
            row = conn.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema=current_schema() AND table_name=?",
                (name,)).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                (name,)).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _count(conn, sql: str, params=()) -> int:
    try:
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _sum(conn, sql: str, params=()) -> int:
    return _count(conn, sql, params)


def _rows(conn, sql: str, params=()) -> list:
    try:
        return conn.execute(sql, params).fetchall()
    except Exception:
        return []


def require_platform_owner(
        principal: TenantPrincipal = Depends(require_principal)) -> dict:
    """Server gate: verified platform-owner email, owner role, no OAuth."""
    if principal.role != "owner" or principal.scopes is not None:
        raise HTTPException(status_code=403,
                            detail="Platform owner access required.")
    _ensure()
    allowed = owner_emails()
    with db() as conn:
        if not _table_exists(conn, "workspace_emails"):
            raise HTTPException(status_code=403,
                                detail="Platform owner access required.")
        rows = _rows(
            conn,
            "SELECT email FROM workspace_emails WHERE tenant_id=? "
            "AND verified_at IS NOT NULL", (principal.tenant_id,))
    verified = {str(r[0]).lower() for r in rows}
    matched = sorted(verified & allowed)
    if not matched:
        raise HTTPException(
            status_code=403,
            detail=("Platform owner access requires a verified owner email. "
                    "Claim your email in OAE (magic link), then retry."))
    return {"principal": principal, "email": matched[0]}


def _audit(conn, actor: dict, action: str, target: str | None, detail: dict):
    conn.execute(
        "INSERT INTO platform_admin_audit(id,actor_tenant_id,actor_email,"
        "action,target_tenant_id,detail,created_at) VALUES(?,?,?,?,?,?,?)",
        (str(uuid4()), actor["principal"].tenant_id, actor["email"], action,
         target, json.dumps(detail)[:2000], _now().isoformat()))


# --------------------------------------------------------------------------
# Overview / users
# --------------------------------------------------------------------------

@router.get("/v1/admin/overview")
def admin_overview(actor: dict = Depends(require_platform_owner)):
    _ensure()
    now = _now()
    d7 = (now - timedelta(days=7)).isoformat()
    d30 = (now - timedelta(days=30)).isoformat()
    with db() as conn:
        has_sub = _table_exists(conn, "hosted_submissions")
        has_sessions = _table_exists(conn, "user_sessions")
        has_missions = _table_exists(conn, "prompt_missions")
        overview = {
            "users_total": _count(conn, "SELECT COUNT(*) FROM tenants"),
            "signups_7d": _count(
                conn, "SELECT COUNT(*) FROM tenants WHERE created_at>=?", (d7,)),
            "signups_30d": _count(
                conn, "SELECT COUNT(*) FROM tenants WHERE created_at>=?", (d30,)),
            "verified_emails": _count(
                conn, "SELECT COUNT(*) FROM workspace_emails "
                      "WHERE verified_at IS NOT NULL")
            if _table_exists(conn, "workspace_emails") else 0,
            "banned": _count(
                conn, "SELECT COUNT(*) FROM platform_tenant_status WHERE banned=1")
            if _table_exists(conn, "platform_tenant_status") else 0,
            "active_7d": _count(
                conn, "SELECT COUNT(DISTINCT tenant_id) FROM user_sessions "
                      "WHERE last_seen_at>=?", (d7,)) if has_sessions else 0,
            "active_30d": _count(
                conn, "SELECT COUNT(DISTINCT tenant_id) FROM user_sessions "
                      "WHERE last_seen_at>=?", (d30,)) if has_sessions else 0,
            "missions_total": _count(conn, "SELECT COUNT(*) FROM prompt_missions")
            if has_missions else 0,
            "missions_failed": _count(
                conn, "SELECT COUNT(*) FROM prompt_missions WHERE status='failed'")
            if has_missions else 0,
            "jobs_failed": _count(
                conn, "SELECT COUNT(*) FROM jobs WHERE status='failed'"),
            "hosted_apps": _count(conn, "SELECT COUNT(*) FROM hosted_apps")
            if _table_exists(conn, "hosted_apps") else 0,
            # Revenue = money customers paid through hosted apps (marked
            # paid), not OAE platform revenue. Labelled as such in UI.
            "app_revenue_paid_ngn": _sum(
                conn, "SELECT COALESCE(SUM(total_ngn),0) FROM hosted_submissions "
                      "WHERE payment_status='paid'") if has_sub else 0,
            "app_revenue_refunded_ngn": _sum(
                conn, "SELECT COALESCE(SUM(total_ngn),0) FROM hosted_submissions "
                      "WHERE payment_status='refunded'") if has_sub else 0,
            "payments_outstanding": _count(
                conn, "SELECT COUNT(*) FROM hosted_submissions "
                      "WHERE payment_status IN ('unpaid','link_sent')")
            if has_sub else 0,
            "notification_failures": _count(
                conn, "SELECT COUNT(*) FROM hosted_submissions "
                      "WHERE notification_status LIKE 'failed%'")
            if has_sub else 0,
            "most_used_skills": [
                {"skill": r[0], "installs": int(r[1])}
                for r in _rows(
                    conn, "SELECT skill_slug, COUNT(*) c FROM tenant_skills "
                          "GROUP BY skill_slug ORDER BY c DESC LIMIT 10")]
            if _table_exists(conn, "tenant_skills") else [],
            "most_used_connectors": [
                {"provider": r[0], "connections": int(r[1])}
                for r in _rows(
                    conn, "SELECT provider, COUNT(*) c FROM tool_connections "
                          "GROUP BY provider ORDER BY c DESC LIMIT 10")]
            if _table_exists(conn, "tool_connections") else [],
            "recent_errors": [
                {"tenant_id": r[0], "event": r[1], "at": str(r[2])}
                for r in _rows(
                    conn, "SELECT tenant_id,event_type,created_at "
                          "FROM prompt_mission_events "
                          "WHERE event_type LIKE '%fail%' OR event_type LIKE '%error%' "
                          "ORDER BY created_at DESC LIMIT 20")]
            if _table_exists(conn, "prompt_mission_events") else [],
            "gated_gaps": [
                "Failed payments: no verified provider webhook/failure events "
                "stored yet; outstanding unpaid/link_sent shown instead.",
                "Refunds recorded here mark the order refunded; provider "
                "refund execution is not wired (no verified Paystack "
                "webhook reconciliation).",
                "Notifications are stored platform notices; email/push "
                "delivery not proven (Resend key rejected 401, 2026-12-25).",
                "Platform (OAE) revenue: no OAE billing collection yet; "
                "revenue shown is customer money through hosted apps.",
            ],
        }
    return overview


@router.get("/v1/admin/users")
def admin_users(q: str = "", limit: int = 50, offset: int = 0,
                actor: dict = Depends(require_platform_owner)):
    _ensure()
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    with db() as conn:
        has_emails = _table_exists(conn, "workspace_emails")
        has_sessions = _table_exists(conn, "user_sessions")
        has_status = _table_exists(conn, "platform_tenant_status")
        has_missions = _table_exists(conn, "prompt_missions")
        rows = _rows(
            conn,
            "SELECT id,name,created_at FROM tenants "
            "WHERE (?='' OR lower(name) LIKE '%' || lower(?) || '%' OR id=?) "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (q, q, q, limit, offset))
        users = []
        for tenant_id, name, created_at in rows:
            emails = [r[0] for r in _rows(
                conn, "SELECT email FROM workspace_emails WHERE tenant_id=? "
                      "AND verified_at IS NOT NULL", (tenant_id,))] \
                if has_emails else []
            last_login = None
            if has_sessions:
                r = _rows(conn, "SELECT MAX(last_seen_at) FROM user_sessions "
                                "WHERE tenant_id=?", (tenant_id,))
                last_login = str(r[0][0]) if r and r[0][0] else None
            banned = bool(_count(
                conn, "SELECT COUNT(*) FROM platform_tenant_status "
                      "WHERE tenant_id=? AND banned=1", (tenant_id,))) \
                if has_status else False
            users.append({
                "tenant_id": tenant_id, "name": name,
                "signup_at": str(created_at), "verified_emails": emails,
                "last_login_at": last_login, "banned": banned,
                "missions": _count(
                    conn, "SELECT COUNT(*) FROM prompt_missions WHERE tenant_id=?",
                    (tenant_id,)) if has_missions else 0,
            })
    return {"users": users, "limit": limit, "offset": offset}


@router.get("/v1/admin/users/{tenant_id}")
def admin_user_detail(tenant_id: str,
                      actor: dict = Depends(require_platform_owner)):
    """Safe support view: counts and providers only, never secrets."""
    _ensure()
    with db() as conn:
        row = _rows(conn, "SELECT id,name,created_at FROM tenants WHERE id=?",
                    (tenant_id,))
        if not row:
            raise HTTPException(status_code=404, detail="User not found.")
        detail = {
            "tenant_id": row[0][0], "name": row[0][1],
            "signup_at": str(row[0][2]),
            "verified_emails": [r[0] for r in _rows(
                conn, "SELECT email FROM workspace_emails WHERE tenant_id=? "
                      "AND verified_at IS NOT NULL", (tenant_id,))]
            if _table_exists(conn, "workspace_emails") else [],
            "api_keys_active": _count(
                conn, "SELECT COUNT(*) FROM api_keys WHERE tenant_id=? "
                      "AND revoked_at IS NULL", (tenant_id,)),
            "sessions_active": _count(
                conn, "SELECT COUNT(*) FROM user_sessions WHERE tenant_id=? "
                      "AND revoked_at IS NULL", (tenant_id,))
            if _table_exists(conn, "user_sessions") else 0,
            "missions_by_status": {r[0]: int(r[1]) for r in _rows(
                conn, "SELECT status,COUNT(*) FROM prompt_missions "
                      "WHERE tenant_id=? GROUP BY status", (tenant_id,))}
            if _table_exists(conn, "prompt_missions") else {},
            "orders": _count(
                conn, "SELECT COUNT(*) FROM hosted_submissions WHERE tenant_id=?",
                (tenant_id,))
            if _table_exists(conn, "hosted_submissions") else 0,
            "app_revenue_paid_ngn": _sum(
                conn, "SELECT COALESCE(SUM(total_ngn),0) FROM hosted_submissions "
                      "WHERE tenant_id=? AND payment_status='paid'", (tenant_id,))
            if _table_exists(conn, "hosted_submissions") else 0,
            "connector_providers": [r[0] for r in _rows(
                conn, "SELECT DISTINCT provider FROM tool_connections "
                      "WHERE tenant_id=?", (tenant_id,))]
            if _table_exists(conn, "tool_connections") else [],
            "support_notes": [
                {"note": r[0], "by": r[1], "at": str(r[2])}
                for r in _rows(
                    conn, "SELECT note,created_by,created_at "
                          "FROM platform_support_notes WHERE tenant_id=? "
                          "ORDER BY created_at DESC LIMIT 50", (tenant_id,))],
            "support_policy": "No impersonation; secrets/credentials never shown.",
        }
        _audit(conn, actor, "support_view", tenant_id, {})
    return detail


# --------------------------------------------------------------------------
# Mutations (all audit-logged)
# --------------------------------------------------------------------------

class BanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


class DeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: str


class NoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(min_length=1, max_length=2000)


class NotifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str | None = None
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=2000)


class RefundBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    submission_id: str = Field(min_length=1, max_length=100)
    reason: str = Field(default="", max_length=500)


@router.post("/v1/admin/users/{tenant_id}/ban")
def admin_ban(tenant_id: str, body: BanBody,
              actor: dict = Depends(require_platform_owner)):
    _ensure()
    if tenant_id == actor["principal"].tenant_id:
        raise HTTPException(status_code=422,
                            detail="You cannot ban your own workspace.")
    with db() as conn:
        if not _rows(conn, "SELECT id FROM tenants WHERE id=?", (tenant_id,)):
            raise HTTPException(status_code=404, detail="User not found.")
        conn.execute(
            "INSERT INTO platform_tenant_status(tenant_id,banned,reason,"
            "updated_by,updated_at) VALUES(?,1,?,?,?) "
            "ON CONFLICT(tenant_id) DO UPDATE SET banned=1,reason=excluded.reason,"
            "updated_by=excluded.updated_by,updated_at=excluded.updated_at",
            (tenant_id, body.reason, actor["email"], _now().isoformat()))
        _audit(conn, actor, "ban", tenant_id, {"reason": body.reason})
    return {"tenant_id": tenant_id, "banned": True}


@router.post("/v1/admin/users/{tenant_id}/unban")
def admin_unban(tenant_id: str, actor: dict = Depends(require_platform_owner)):
    _ensure()
    with db() as conn:
        conn.execute(
            "INSERT INTO platform_tenant_status(tenant_id,banned,reason,"
            "updated_by,updated_at) VALUES(?,0,NULL,?,?) "
            "ON CONFLICT(tenant_id) DO UPDATE SET banned=0,reason=NULL,"
            "updated_by=excluded.updated_by,updated_at=excluded.updated_at",
            (tenant_id, actor["email"], _now().isoformat()))
        _audit(conn, actor, "unban", tenant_id, {})
    return {"tenant_id": tenant_id, "banned": False}


@router.delete("/v1/admin/users/{tenant_id}")
def admin_delete_user(tenant_id: str, body: DeleteBody,
                      actor: dict = Depends(require_platform_owner)):
    _ensure()
    if body.confirm != "DELETE TENANT":
        raise HTTPException(status_code=422,
                            detail='Type "DELETE TENANT" to confirm.')
    if tenant_id == actor["principal"].tenant_id:
        raise HTTPException(status_code=422,
                            detail="You cannot delete your own workspace here.")
    from oae.api.identity_data import _tenant_tables
    deleted: dict[str, int] = {}
    with db() as conn:
        if not _rows(conn, "SELECT id FROM tenants WHERE id=?", (tenant_id,)):
            raise HTTPException(status_code=404, detail="User not found.")
        pending = [t for t in _tenant_tables(conn)
                   if not t.startswith("platform_")]
        for _ in range(len(pending) + 2):
            if not pending:
                break
            progressed = False
            for table in list(pending):
                try:
                    conn.execute("SAVEPOINT oae_admin_del")
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE tenant_id=?", (tenant_id,))
                    conn.execute("RELEASE SAVEPOINT oae_admin_del")
                    deleted[table] = max(getattr(cur, "rowcount", 0) or 0, 0)
                    pending.remove(table)
                    progressed = True
                except Exception:
                    try:
                        conn.execute("ROLLBACK TO SAVEPOINT oae_admin_del")
                        conn.execute("RELEASE SAVEPOINT oae_admin_del")
                    except Exception:
                        pass
            if not progressed:
                break
        try:
            conn.execute("DELETE FROM tenants WHERE id=?", (tenant_id,))
        except Exception:
            pass
        _audit(conn, actor, "delete_user", tenant_id,
               {"rows_deleted": deleted, "tables_remaining": pending})
    return {"deleted": True, "tenant_id": tenant_id,
            "rows_deleted": deleted, "tables_remaining": pending}


@router.post("/v1/admin/users/{tenant_id}/support-notes")
def admin_support_note(tenant_id: str, body: NoteBody,
                       actor: dict = Depends(require_platform_owner)):
    _ensure()
    with db() as conn:
        conn.execute(
            "INSERT INTO platform_support_notes(id,tenant_id,note,created_by,"
            "created_at) VALUES(?,?,?,?,?)",
            (str(uuid4()), tenant_id, body.note, actor["email"],
             _now().isoformat()))
        _audit(conn, actor, "support_note", tenant_id, {})
    return {"saved": True}


@router.post("/v1/admin/notifications")
def admin_notify(body: NotifyBody,
                 actor: dict = Depends(require_platform_owner)):
    _ensure()
    with db() as conn:
        conn.execute(
            "INSERT INTO platform_notifications(id,tenant_id,title,body,"
            "created_by,created_at) VALUES(?,?,?,?,?,?)",
            (str(uuid4()), body.tenant_id, body.title, body.body,
             actor["email"], _now().isoformat()))
        _audit(conn, actor, "notification", body.tenant_id,
               {"title": body.title})
    return {"saved": True,
            "delivery": "stored platform notice; email/push delivery gated"}


@router.get("/v1/admin/notifications")
def admin_notifications(actor: dict = Depends(require_platform_owner)):
    _ensure()
    with db() as conn:
        rows = _rows(
            conn, "SELECT tenant_id,title,body,created_by,created_at "
                  "FROM platform_notifications ORDER BY created_at DESC LIMIT 100")
    return {"notifications": [
        {"tenant_id": r[0], "title": r[1], "body": r[2], "by": r[3],
         "at": str(r[4])} for r in rows]}


@router.post("/v1/admin/refunds")
def admin_refund(body: RefundBody,
                 actor: dict = Depends(require_platform_owner)):
    _ensure()
    with db() as conn:
        if not _table_exists(conn, "hosted_submissions"):
            raise HTTPException(status_code=404, detail="No orders yet.")
        rows = _rows(
            conn, "SELECT tenant_id,payment_status,total_ngn "
                  "FROM hosted_submissions WHERE id=?", (body.submission_id,))
        if not rows:
            raise HTTPException(status_code=404, detail="Order not found.")
        tenant_id, payment_status, total = rows[0]
        if payment_status == "refunded":
            return {"submission_id": body.submission_id,
                    "payment_status": "refunded", "already": True}
        conn.execute(
            "UPDATE hosted_submissions SET payment_status='refunded',"
            "status='cancelled',updated_at=? WHERE id=?",
            (_now().isoformat(), body.submission_id))
        _audit(conn, actor, "refund_recorded", tenant_id,
               {"submission_id": body.submission_id, "total_ngn": total,
                "reason": body.reason})
    return {"submission_id": body.submission_id, "payment_status": "refunded",
            "provider_refund_executed": False,
            "note": "Recorded/marked refunded; provider refund not executed "
                    "(no verified Paystack webhook reconciliation yet)."}


@router.get("/v1/admin/audit")
def admin_audit(actor: dict = Depends(require_platform_owner)):
    _ensure()
    with db() as conn:
        rows = _rows(
            conn, "SELECT actor_email,action,target_tenant_id,detail,created_at "
                  "FROM platform_admin_audit ORDER BY created_at DESC LIMIT 200")
    return {"audit": [
        {"actor": r[0], "action": r[1], "target_tenant_id": r[2],
         "detail": r[3], "at": str(r[4])} for r in rows]}


# --------------------------------------------------------------------------
# /admin page (mobile + desktop; data loads only after server gate passes)
# --------------------------------------------------------------------------

_ADMIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OAE Platform Admin</title>
<style>
:root{--bg:#0d1f18;--card:#143327;--ink:#f4efe4;--muted:#b9c6bb;--gold:#c9a227;--bad:#e07a5f}
*{box-sizing:border-box}body{margin:0;font-family:Georgia,serif;background:var(--bg);color:var(--ink)}
main{max-width:1100px;margin:0 auto;padding:20px 16px 60px}
h1{font-size:28px;margin:8px 0 4px}.sub{color:var(--muted);margin:0 0 18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.card{background:var(--card);border:1px solid #ffffff22;border-radius:16px;padding:16px}
.card b{font-size:26px;display:block}.card span{color:var(--muted);font-size:13px}
h2{margin:28px 0 10px;font-size:20px}
button,input,textarea{font:inherit;min-height:44px;border-radius:12px;border:1px solid #ffffff33;
 background:#0a1812;color:var(--ink);padding:10px 14px}
button{background:var(--gold);color:#141414;border:0;cursor:pointer;font-weight:bold}
button.quiet{background:#ffffff1a;color:var(--ink)}button.danger{background:var(--bad);color:#141414}
button:focus-visible,input:focus-visible,textarea:focus-visible{outline:3px solid var(--gold);outline-offset:2px}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{text-align:left;padding:10px 8px;border-bottom:1px solid #ffffff1f;vertical-align:top}
.wrap{overflow-x:auto}.muted{color:var(--muted)}.gap{color:#f2cc8f}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
</style></head><body><main>
<h1>OAE Platform Admin</h1>
<p class="sub">Verified platform owner only. Server-gated; every action audited.</p>
<div id="status" role="status">Loading…</div>
<section id="overview" hidden>
<h2>Overview</h2><div class="grid" id="cards"></div>
<h2>Most used</h2><div class="card" id="mostused"></div>
<h2>Recent errors</h2><div class="card wrap" id="errors"></div>
<h2>Truthful gated gaps</h2><div class="card" id="gaps"></div>
<h2>Users</h2>
<div class="row"><input id="q" type="search" placeholder="Search name or tenant id" aria-label="Search users">
<button id="search">Search</button></div>
<div class="wrap"><table><thead><tr><th>User</th><th>Signup</th><th>Last login</th>
<th>Verified email</th><th>Missions</th><th>Status</th><th>Actions</th></tr></thead>
<tbody id="users"></tbody></table></div>
<h2>Notification (stored platform notice)</h2>
<div class="row"><input id="ntitle" placeholder="Title" aria-label="Notification title">
<input id="nbody" placeholder="Message" aria-label="Notification message">
<button id="notify">Save notice</button></div>
<p class="muted">Delivery by email/push is gated until sender is proven.</p>
<h2>Refund (record)</h2>
<div class="row"><input id="refund-id" placeholder="Order / submission id" aria-label="Submission id">
<button id="refund">Record refund</button></div>
<p class="muted">Marks order refunded; provider refund not executed yet.</p>
<h2>Audit</h2><div class="card wrap" id="audit"></div>
</section></main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path,opts={}){const r=await fetch(path,{credentials:'same-origin',
 headers:{'Content-Type':'application/json'},...opts});
 if(!r.ok){let d='';try{d=(await r.json()).detail||''}catch(e){}
  throw new Error(r.status+' '+d)}return r.json()}
function card(v,l){return '<div class="card"><b>'+esc(v)+'</b><span>'+esc(l)+'</span></div>'}
async function loadUsers(){const q=encodeURIComponent($('q').value||'');
 const d=await api('/v1/admin/users?q='+q);
 $('users').innerHTML=d.users.map(u=>'<tr><td><b>'+esc(u.name)+'</b><br><span class="muted">'
  +esc(u.tenant_id)+'</span></td><td>'+esc((u.signup_at||'').slice(0,10))+'</td><td>'
  +esc(u.last_login_at?u.last_login_at.slice(0,16).replace('T',' '):'—')+'</td><td>'
  +esc(u.verified_emails.join(', ')||'—')+'</td><td>'+u.missions+'</td><td>'
  +(u.banned?'<span class="gap">Banned</span>':'Active')+'</td><td><div class="row">'
  +(u.banned?'<button class="quiet" data-unban="'+esc(u.tenant_id)+'">Unban</button>'
            :'<button class="quiet" data-ban="'+esc(u.tenant_id)+'">Ban</button>')
  +'<button class="danger" data-del="'+esc(u.tenant_id)+'">Delete</button></div></td></tr>').join('')
  ||'<tr><td colspan="7">No users found.</td></tr>';
 document.querySelectorAll('[data-ban]').forEach(b=>b.onclick=async()=>{
  const reason=prompt('Ban reason');if(reason===null)return;
  await api('/v1/admin/users/'+b.dataset.ban+'/ban',{method:'POST',body:JSON.stringify({reason})});load()});
 document.querySelectorAll('[data-unban]').forEach(b=>b.onclick=async()=>{
  await api('/v1/admin/users/'+b.dataset.unban+'/unban',{method:'POST',body:'{}'});load()});
 document.querySelectorAll('[data-del]').forEach(b=>b.onclick=async()=>{
  const c=prompt('Type DELETE TENANT to permanently delete this user');if(!c)return;
  await api('/v1/admin/users/'+b.dataset.del,{method:'DELETE',body:JSON.stringify({confirm:c})});load()});}
async function load(){try{const o=await api('/v1/admin/overview');
 $('status').textContent='';$('overview').hidden=false;
 $('cards').innerHTML=[card(o.users_total,'Users'),card(o.signups_7d,'Signups 7d'),
  card(o.active_7d,'Active 7d'),card(o.active_30d,'Active 30d'),
  card(o.banned,'Banned'),card(o.missions_total,'Missions'),
  card(o.missions_failed+o.jobs_failed,'Failed missions/jobs'),
  card('₦'+Number(o.app_revenue_paid_ngn).toLocaleString(),'App revenue paid'),
  card('₦'+Number(o.app_revenue_refunded_ngn).toLocaleString(),'Refunded'),
  card(o.payments_outstanding,'Payments outstanding'),
  card(o.notification_failures,'Notification failures'),
  card(o.hosted_apps,'Hosted apps')].join('');
 $('mostused').innerHTML='<b>Skills:</b> '+esc(o.most_used_skills.map(s=>s.skill+' ('+s.installs+')').join(', ')||'—')
  +'<br><b>Connectors:</b> '+esc(o.most_used_connectors.map(s=>s.provider+' ('+s.connections+')').join(', ')||'—');
 $('errors').innerHTML=o.recent_errors.length?o.recent_errors.map(e=>
  esc(e.at)+' · '+esc(e.event)+' · '+esc(e.tenant_id)).join('<br>'):'No recent mission errors recorded.';
 $('gaps').innerHTML=o.gated_gaps.map(g=>'<p class="gap">'+esc(g)+'</p>').join('');
 await loadUsers();
 const a=await api('/v1/admin/audit');
 $('audit').innerHTML=a.audit.length?a.audit.map(x=>esc(x.at)+' · '+esc(x.actor)+' · '
  +esc(x.action)+' · '+esc(x.target_tenant_id||'')).join('<br>'):'No admin actions yet.';
}catch(e){$('status').innerHTML='<div class="card"><b>Platform owner sign-in required</b>'
 +'<p class="muted">'+esc(e.message)+'</p><p>Sign in to OAE, claim/verify your owner email '
 +'by magic link, then reload this page. Tenant owner role alone is not enough.</p>'
 +'<p><a href="/" style="color:var(--gold)">Go to OAE sign-in</a></p></div>'}}
$('search').onclick=loadUsers;
$('notify').onclick=async()=>{await api('/v1/admin/notifications',{method:'POST',
 body:JSON.stringify({title:$('ntitle').value,body:$('nbody').value})});alert('Notice saved (delivery gated).');load()};
$('refund').onclick=async()=>{const r=await api('/v1/admin/refunds',{method:'POST',
 body:JSON.stringify({submission_id:$('refund-id').value})});alert(r.note);load()};
load();
</script></body></html>"""


@router.get("/admin", include_in_schema=False)
def admin_page(request: Request):
    return HTMLResponse(_ADMIN_HTML, headers={"Cache-Control": "no-store"})
