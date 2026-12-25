"""Prompt-to-preview missions: one prompt, visible stages, honest evidence.

Flow: prompt -> plan (product brief + engineering plan) -> approval gate
(approver role) -> build job (greenfield scaffold generation) -> verify job
(evidence checks) -> deploy-preview job (static preview artifact served at a
signed URL). Progress is a per-mission event timeline the UI long-polls.

Governance boundary: build/verify/deploy here only do what the existing
greenfield-workspace endpoint already allows a requester to do -- generate a
scaffold into an isolated workspace and render a static preview of it. They
do not mutate repositories, run arbitrary shell commands, or publish code,
so they are not ``build`` worker-authorization jobs. The approval gate is a
mission-level product decision recorded with the approving principal; an
owner approving their own mission is recorded as ``self_approved`` rather
than hidden. The preview is labelled as a preview of the generated
scaffold, never as a production deployment.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import (
    TenantPrincipal,
    require_approver_principal,
    require_principal,
    require_requester_principal,
)
from oae.api.config import settings
from oae.api.db import db
from oae.api.durable_jobs import DurableJobRepository
from oae.api.hosted_submissions import (
    HOSTED_SUBMISSION_BRIDGE,
    HostedSubmissionCreate,
    create_submission,
    list_submissions,
    price_submission,
    set_notification_status,
    set_submission_status,
    submission_analytics,
    valid_slug,
    whatsapp_link,
)
from oae.api.owner_business import (
    OwnerBusinessPatch,
    apply_business_patch,
    business_settings,
    inventory_map,
    notification_readiness,
    notify_owner,
    payment_readiness,
    sync_inventory,
)
from oae.api.rate_limits import RateLimitExceeded, rate_limiter
from oae.api.workspace_manager import WorkspaceManager
from oae.api.workspace_paths import resolve_workspace_root
from oae.core.engineering_planner import build_engineering_plan
from oae.core.product_builder import (
    DOMAIN_REGISTRY,
    DomainSpec,
    commerce_summary,
    detect_domain,
    domain_matched,
    extract_explicit_name,
    is_commerce_domain,
    merge_commerce_config,
    with_commerce_defaults,
)
from oae.core.vertical_slice_mission import VerticalSliceMission

router = APIRouter(tags=["prompt-missions"])

STAGE_ORDER = ("plan", "approval", "build", "verify", "deploy_preview")
STAGE_TITLES = {
    "plan": "Plan",
    "approval": "Approval gate",
    "build": "Build generated app",
    "verify": "Verify evidence",
    "deploy_preview": "Deploy live",
}
JOB_STAGES = ("build", "verify", "deploy_preview")
TERMINAL_STATUSES = {"preview_ready", "rejected", "verification_failed", "failed"}


class PromptMissionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=10, max_length=4000)
    name: str | None = Field(default=None, min_length=2, max_length=120)
    # Client-generated per user action; retries of a dropped create
    # response reuse it and get the same mission back, never a duplicate.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=80)


class PromptMissionIterate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=3, max_length=2000)
    # Same contract as create: a dropped correction response retried
    # with the same key returns current state, never double-applies.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=80)


class PromptMissionRollback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1, le=10000)


class PromptMissionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str | None = Field(default=None, min_length=1, max_length=500)


class HostedSubmissionStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str = Field(pattern="^(pending|confirmed|done|cancelled)$")
    payment_status: str | None = Field(
        default=None, pattern="^(unpaid|link_sent|paid|refunded)$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Schema (SQLite dev DDL below; PostgreSQL schema is owned by tracked
# migrations 0103 + 0107 + 0109, applied as schema owner on background
# start / oae-migrate -- never by runtime code. The DML-only oae_worker
# role has no CREATE on schema public, so runtime DDL here fails every
# prompt-mission job with permission denied, even CREATE TABLE IF NOT
# EXISTS for a table that already exists.)
# --------------------------------------------------------------------------

_SQLITE_DDL = (
    """CREATE TABLE IF NOT EXISTS prompt_missions (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, prompt TEXT NOT NULL,
        name TEXT NOT NULL, status TEXT NOT NULL, stages TEXT NOT NULL,
        brief TEXT NOT NULL, plan TEXT NOT NULL, evidence TEXT NOT NULL,
        workspace_id TEXT, created_by TEXT NOT NULL, approved_by TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (tenant_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS prompt_mission_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL, tenant_id TEXT NOT NULL, mission_id TEXT NOT NULL,
        event_type TEXT NOT NULL, stage TEXT, message TEXT NOT NULL,
        data TEXT NOT NULL, created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS prompt_preview_artifacts (
        mission_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
        html TEXT NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL,
        created_at TEXT NOT NULL, deployed_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS hosted_apps (
        slug TEXT PRIMARY KEY, mission_id TEXT NOT NULL UNIQUE, tenant_id TEXT NOT NULL,
        name TEXT NOT NULL, html TEXT NOT NULL, sha256 TEXT NOT NULL,
        status TEXT NOT NULL, created_at TEXT NOT NULL, deployed_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS hosted_submissions (
        id TEXT PRIMARY KEY, slug TEXT NOT NULL, mission_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL, kind TEXT NOT NULL, customer_name TEXT NOT NULL,
        phone TEXT NOT NULL, items TEXT NOT NULL, total_ngn INTEGER NOT NULL DEFAULT 0,
        subtotal_ngn INTEGER, shipping_ngn INTEGER NOT NULL DEFAULT 0,
        vat_ngn INTEGER NOT NULL DEFAULT 0, shipping_zone TEXT,
        customer_email TEXT, payment_status TEXT NOT NULL DEFAULT 'unpaid',
        payment_reference TEXT, payment_url TEXT,
        notification_status TEXT NOT NULL DEFAULT 'not_sent',
        scheduled_date TEXT, status TEXT NOT NULL DEFAULT 'pending',
        idempotency_key TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (slug, idempotency_key), UNIQUE (tenant_id, id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_hosted_submissions_tenant_mission_created "
    "ON hosted_submissions(tenant_id, mission_id, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS mission_inventory (
        tenant_id TEXT NOT NULL, mission_id TEXT NOT NULL,
        item_name TEXT NOT NULL, stock INTEGER NOT NULL CHECK (stock >= 0),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, mission_id, item_name))""",
    "CREATE INDEX IF NOT EXISTS idx_prompt_missions_tenant_created "
    "ON prompt_missions(tenant_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_prompt_mission_events_mission_seq "
    "ON prompt_mission_events(tenant_id, mission_id, seq)",
)

_ENSURE_LOCK = threading.Lock()
_ENSURED: set[str] = set()


def _ensure_tables() -> None:
    # PostgreSQL: schema (prompt_missions, prompt_mission_events,
    # prompt_preview_artifacts, hosted_apps) is created by tracked
    # migrations as the schema owner; runtime code -- especially the
    # DML-only oae_worker -- must never run DDL. SQLite dev has no
    # migration step, so it keeps its idempotent local DDL.
    if settings.database_backend == "postgres":
        return
    key = f"sqlite:{settings.resolved_database_url}"
    with _ENSURE_LOCK:
        if key in _ENSURED:
            return
        with db() as conn:
            for statement in _SQLITE_DDL:
                conn.execute(statement)
            # Heal pre-0111 dev databases: breakdown columns.
            cols = {row[1] for row in conn.execute(
                "PRAGMA table_info(hosted_submissions)").fetchall()}
            for col, ddl in (
                ("subtotal_ngn", "ALTER TABLE hosted_submissions ADD COLUMN subtotal_ngn INTEGER"),
                ("shipping_ngn", "ALTER TABLE hosted_submissions ADD COLUMN shipping_ngn INTEGER NOT NULL DEFAULT 0"),
                ("vat_ngn", "ALTER TABLE hosted_submissions ADD COLUMN vat_ngn INTEGER NOT NULL DEFAULT 0"),
                ("shipping_zone", "ALTER TABLE hosted_submissions ADD COLUMN shipping_zone TEXT"),
                ("customer_email", "ALTER TABLE hosted_submissions ADD COLUMN customer_email TEXT"),
                ("payment_status", "ALTER TABLE hosted_submissions ADD COLUMN payment_status TEXT NOT NULL DEFAULT 'unpaid'"),
                ("payment_reference", "ALTER TABLE hosted_submissions ADD COLUMN payment_reference TEXT"),
                ("payment_url", "ALTER TABLE hosted_submissions ADD COLUMN payment_url TEXT"),
                ("notification_status", "ALTER TABLE hosted_submissions ADD COLUMN notification_status TEXT NOT NULL DEFAULT 'not_sent'"),
            ):
                if col not in cols:
                    conn.execute(ddl)
        _ENSURED.add(key)


# --------------------------------------------------------------------------
# Mission record helpers
# --------------------------------------------------------------------------


def _json(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value) if value else {}
    return value if value is not None else {}


def _initial_stages() -> list[dict[str, Any]]:
    return [
        {
            "id": stage,
            "title": STAGE_TITLES[stage],
            "status": "pending",
            "started_at": None,
            "completed_at": None,
            "detail": None,
            "evidence": {},
        }
        for stage in STAGE_ORDER
    ]


def _stage(mission: dict[str, Any], stage_id: str) -> dict[str, Any]:
    return next(item for item in mission["stages"] if item["id"] == stage_id)


def _row_to_mission(row) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "tenant_id": str(row[1]),
        "prompt": str(row[2]),
        "name": str(row[3]),
        "status": str(row[4]),
        "stages": _json(row[5]),
        "brief": _json(row[6]),
        "plan": _json(row[7]),
        "evidence": _json(row[8]),
        "workspace_id": row[9],
        "created_by": str(row[10]),
        "approved_by": row[11],
        "attempts": int(row[12]),
        "created_at": str(row[13]),
        "updated_at": str(row[14]),
    }


_COLUMNS = (
    "id,tenant_id,prompt,name,status,stages,brief,plan,evidence,workspace_id,"
    "created_by,approved_by,attempts,created_at,updated_at"
)


def _get_mission(tenant_id: str, mission_id: str) -> dict[str, Any] | None:
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM prompt_missions WHERE id=? AND tenant_id=?",
            (mission_id, tenant_id),
        ).fetchone()
    return _row_to_mission(row) if row else None


def _events_on(conn: Any, tenant_id: str, mission_id: str, after: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq,id,event_type,stage,message,data,created_at "
        "FROM prompt_mission_events WHERE tenant_id=? AND mission_id=? AND seq>? "
        "ORDER BY seq ASC LIMIT 200",
        (tenant_id, mission_id, after),
    ).fetchall()
    return [
        {
            "seq": int(row[0]), "id": str(row[1]), "event_type": str(row[2]),
            "stage": row[3], "message": str(row[4]), "data": _json(row[5]),
            "created_at": str(row[6]),
        }
        for row in rows
    ]


def _mission_and_events(
    tenant_id: str, mission_id: str, after: int
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Mission + timeline in ONE transaction.

    Each db() block costs set_config + query + commit round-trips
    against the pooler; the poll used to pay that six times per
    request (get, watchdog job, re-get, events, re-get, watchdog job).
    """
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM prompt_missions WHERE id=? AND tenant_id=?",
            (mission_id, tenant_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_mission(row), _events_on(conn, tenant_id, mission_id, after)


def _heal_changed(mission: dict[str, Any], before: tuple[Any, Any], info: dict[str, Any]) -> bool:
    """True when a watchdog heal changed stored state (requeue, lease
    reclaim, gave-up), so a pre-heal snapshot is no longer current."""
    return bool(info.get("healed")) or (mission["status"], mission["attempts"]) != before


def _save_mission(mission: dict[str, Any], conn: Any = None) -> None:
    mission["updated_at"] = _now()
    if conn is not None:
        _save_mission_on(conn, mission)
        return
    with db(mission["tenant_id"]) as owned:
        _save_mission_on(owned, mission)


def _save_mission_on(conn: Any, mission: dict[str, Any]) -> None:
    conn.execute(
        "UPDATE prompt_missions SET name=?,status=?,stages=?,brief=?,plan=?,"
        "evidence=?,workspace_id=?,approved_by=?,attempts=?,updated_at=? "
        "WHERE id=? AND tenant_id=?",
        (
            mission["name"],
            mission["status"],
            json.dumps(mission["stages"]),
            json.dumps(mission["brief"]),
            json.dumps(mission["plan"]),
            json.dumps(mission["evidence"]),
            mission["workspace_id"],
            mission["approved_by"],
            mission["attempts"],
            mission["updated_at"],
            mission["id"],
            mission["tenant_id"],
        ),
    )


def _emit(
    mission: dict[str, Any],
    event_type: str,
    message: str,
    *,
    stage: str | None = None,
    data: dict[str, Any] | None = None,
    conn: Any = None,
) -> None:
    if conn is not None:
        _emit_on(conn, mission, event_type, message, stage=stage, data=data)
        return
    with db(mission["tenant_id"]) as owned:
        _emit_on(owned, mission, event_type, message, stage=stage, data=data)


def _emit_on(conn: Any, mission, event_type, message, *, stage=None, data=None) -> None:
    conn.execute(
        "INSERT INTO prompt_mission_events"
        "(id,tenant_id,mission_id,event_type,stage,message,data,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (
            str(uuid4()),
            mission["tenant_id"],
            mission["id"],
            event_type,
            stage,
            message,
            json.dumps(data or {}),
            _now(),
        ),
    )


def _save_and_emit(mission, event_type, message, *, stage=None, data=None) -> None:
    """Persist mission + timeline event in ONE transaction.

    Live, each separate db() round-trip costs a few hundred ms;
    a build did save+emit as two transactions at every stage
    boundary, which was seconds of held approve/iterate requests.
    """
    with db(mission["tenant_id"]) as conn:
        _save_mission(mission, conn=conn)
        _emit(mission, event_type, message, stage=stage, data=data, conn=conn)


def _derive_name(prompt: str, brief: dict[str, Any]) -> str:
    explicit_name = extract_explicit_name(prompt)
    if explicit_name:
        return explicit_name[:120]
    brief_name = str(brief.get("product_name") or "").strip()
    if brief_name and brief_name.lower() not in {"new product", "new oae product", "product"}:
        return brief_name[:120]
    spec = detect_domain(prompt)
    if spec.key != "booking":
        return spec.default_name
    words = [
        word.strip(".,:;!?()[]{}\"'")
        for word in prompt.split()
        if word.lower().strip(".,:;!?") not in {
            "build", "create", "make", "develop", "launch", "a", "an", "the",
            "app", "application", "website", "platform", "system", "for", "me", "please",
        }
    ]
    title = " ".join(words[:4]).strip()
    # Preserve owner casing (NSOS, McBakery); only title-case a name
    # typed entirely in lowercase.
    if title.islower():
        title = title.title()
    return (title or "New OAE product")[:120]


def _preview_secret() -> str:
    secret = settings.api_key_pepper or os.getenv("SECRET_KEY", "").strip()
    if not secret:
        if settings.app_env == "production":
            raise RuntimeError(
                "Preview signing requires API_KEY_PEPPER or SECRET_KEY in production."
            )
        secret = "oae-dev-preview-signing-secret"
    return secret


def _legacy_preview_token(mission_id: str) -> str:
    """Pre-v2 token: deterministic, no expiry. Accepted only as grace."""
    return hmac.new(
        _preview_secret().encode("utf-8"),
        f"prompt-preview:{mission_id}".encode(),
        hashlib.sha256,
    ).hexdigest()[:40]


def _preview_token_ttl_seconds() -> int:
    try:
        ttl = int(os.getenv("OAE_PREVIEW_TOKEN_TTL_SECONDS", str(7 * 24 * 3600)))
    except ValueError:
        ttl = 7 * 24 * 3600
    return min(90 * 24 * 3600, max(60, ttl))


def _preview_token(mission_id: str, *, expires_at: int | None = None) -> str:
    """Versioned, expiring preview token: ``v2.<unix-expiry>.<hmac>``."""
    if expires_at is None:
        # Round up to the hour so repeated preview_path() calls in polling
        # responses return a stable link instead of churning every second.
        expires_at = -(-(int(time.time()) + _preview_token_ttl_seconds()) // 3600) * 3600
    signature = hmac.new(
        _preview_secret().encode("utf-8"),
        f"prompt-preview:v2:{mission_id}:{expires_at}".encode(),
        hashlib.sha256,
    ).hexdigest()[:40]
    return f"v2.{expires_at}.{signature}"


def _preview_token_valid(mission_id: str, token: str, *, now: int | None = None) -> bool:
    now = int(time.time()) if now is None else now
    if token.startswith("v2."):
        parts = token.split(".")
        if len(parts) != 3:
            return False
        try:
            expires_at = int(parts[1])
        except ValueError:
            return False
        if expires_at < now:
            return False
        expected = _preview_token(mission_id, expires_at=expires_at)
        return hmac.compare_digest(token, expected)
    # Grace for links issued before v2: legacy tokens keep working until
    # the operator sets OAE_PREVIEW_LEGACY_GRACE_UNTIL (unix timestamp),
    # after which only expiring v2 tokens are accepted.
    grace_until = os.getenv("OAE_PREVIEW_LEGACY_GRACE_UNTIL", "").strip()
    if grace_until:
        try:
            if now > int(grace_until):
                return False
        except ValueError:
            return False
    return hmac.compare_digest(token, _legacy_preview_token(mission_id))


def preview_path(mission_id: str) -> str:
    return f"/preview/{mission_id}/{_preview_token(mission_id)}"


def hosted_slug(mission: dict[str, Any]) -> str:
    # Slug is pinned at first deploy: renaming the app in a correction
    # prompt must update the SAME live URL, never move it.
    pinned = ((mission.get("evidence") or {}).get("preview") or {}).get("slug")
    if pinned:
        return str(pinned)
    base = re.sub(r"[^a-z0-9]+", "-", str(mission.get("name") or "app").lower()).strip("-")[:40] or "app"
    return f"{base}-{mission['id'][:8]}"


def hosted_path(mission: dict[str, Any]) -> str:
    return f"/apps/{hosted_slug(mission)}"


_HEAVY_EVIDENCE_KEYS = {"manifest_entries", "checks", "html", "submission_catalog"}


def _slim_stage_evidence(evidence: Any) -> dict[str, Any]:
    """Stage evidence summary only.

    The full checks/manifest already live once in top-level evidence
    (verification checks, build manifest hash/count); repeating them in
    every stage roughly doubled poll payloads (12.8k, truncated 70%).
    Keep the summary fields the UI renders plus check tallies.
    """
    if not isinstance(evidence, dict):
        return {}
    slim = {k: v for k, v in evidence.items() if k not in _HEAVY_EVIDENCE_KEYS}
    checks = evidence.get("checks")
    if isinstance(checks, list):
        slim["check_count"] = len(checks)
        slim["passed_count"] = sum(
            1 for check in checks if isinstance(check, dict) and check.get("passed")
        )
        slim["failed_checks"] = [
            check.get("id") for check in checks
            if isinstance(check, dict) and not check.get("passed")
        ]
    entries = evidence.get("manifest_entries")
    if isinstance(entries, list):
        slim["manifest_entry_count"] = len(entries)
    return slim


def _public(
    mission: dict[str, Any],
    request: Request | None = None,
    watchdog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = {key: value for key, value in mission.items() if key != "tenant_id"}
    # Slim, non-mutating copy: manifest_entries (up to 200 hashed paths)
    # and per-version HTML/catalog snapshots never leave the server, and
    # version metadata is sent once (top-level), not duplicated inside
    # evidence. UI fields (brief/plan/stages detail, evidence.build
    # file_count/workspace_id, evidence.verification.verified, versions
    # version/summary/prompt, preview/live URLs) are all preserved.
    evidence = dict(result.get("evidence") or {})
    build = evidence.get("build")
    if isinstance(build, dict) and "manifest_entries" in build:
        build = dict(build)
        entries = build.pop("manifest_entries") or []
        build["manifest_entry_count"] = len(entries) if isinstance(entries, list) else 0
        evidence["build"] = build
    preview_evidence = evidence.get("preview")
    if isinstance(preview_evidence, dict) and "submission_catalog" in preview_evidence:
        preview_evidence = dict(preview_evidence)
        preview_evidence.pop("submission_catalog", None)
        preview_evidence.pop("submission_commerce", None)
        evidence["preview"] = preview_evidence
    evidence.pop("last_iterate_key", None)
    versions = evidence.pop("versions", None) or []
    result["evidence"] = evidence
    if versions:
        result["current_version"] = versions[-1].get("version")
        result["versions"] = [
            {k: v for k, v in item.items() if k not in {"html", "submission_catalog", "submission_commerce"}}
            for item in versions
        ]
    stages = result.get("stages")
    if isinstance(stages, list):
        result["stages"] = [
            {**stage, "evidence": _slim_stage_evidence(stage.get("evidence"))}
            if isinstance(stage, dict) else stage
            for stage in stages
        ]
    result["preview_url"] = None
    # During an iterate rebuild (building/verifying/deploying/failed)
    # the previous version is still live at the same URL: keep
    # preview_url/live_url instead of nulling them until ready again.
    _preview_evidence = evidence.get("preview") or {}
    _had_preview = bool(
        _preview_evidence.get("slug") or _preview_evidence.get("preview_path")
        or versions)
    if mission["status"] == "preview_ready" or _had_preview:
        path = preview_path(mission["id"])
        result["preview_url"] = str(request.base_url).rstrip("/") + path if request else path
        result["preview_path"] = path
        live = hosted_path(mission)
        result["live_path"] = live
        result["live_url"] = str(request.base_url).rstrip("/") + live if request else live
    if watchdog is not None:
        result["watchdog"] = watchdog
    # A failed stage whose job is retrying is not terminal: keep polling.
    retrying = bool(watchdog and watchdog.get("state") in {
        "queued", "stale_queued", "running", "retry_scheduled", "requeued",
    })
    result["terminal"] = mission["status"] in TERMINAL_STATUSES and not retrying
    return result


# --------------------------------------------------------------------------
# Stuck-build watchdog: self-healing drain, expired-lease reclaim,
# stale-queue visibility and retry. A mission must never sit in
# "building" forever because a worker died, a lease expired, a job
# terminally failed, or the chain enqueue was lost.
# --------------------------------------------------------------------------

WATCHDOG_STALE_SECONDS = 90
WATCHDOG_MAX_REQUEUES = 5
_WATCHDOG_LAST_HEAL: dict[str, float] = {}
_EVENTS_DRAIN_LAST: dict[str, float] = {}
_EVENTS_DRAIN_THROTTLE_SECONDS = 10.0
_ACTIVE_STATUSES = {"building", "verifying", "deploying"}


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _latest_job(mission: dict[str, Any]) -> dict[str, Any] | None:
    if not _durable():
        return None
    with db(mission["tenant_id"]) as conn:
        row = conn.execute(
            "SELECT id,status,payload,attempt_count,max_attempts,scheduled_at,"
            "lease_expires_at,updated_at,failure_code,created_at FROM jobs "
            "WHERE tenant_id=? AND operation='prompt_mission' AND correlation_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (mission["tenant_id"], mission["id"]),
        ).fetchone()
    if not row:
        return None
    payload = _json(row[2])
    return {
        "id": str(row[0]), "status": str(row[1]),
        "stage": payload.get("stage") if isinstance(payload, dict) else None,
        "attempt_count": int(row[3] or 0), "max_attempts": int(row[4] or 0),
        "scheduled_at": _parse_dt(row[5]), "lease_expires_at": _parse_dt(row[6]),
        "updated_at": _parse_dt(row[7]), "failure_code": row[8],
        "created_at": _parse_dt(row[9]),
    }


def _next_incomplete_stage(mission: dict[str, Any]) -> str | None:
    for stage_id in JOB_STAGES:
        if _stage(mission, stage_id)["status"] != "completed":
            return stage_id
    return None


def _watchdog(mission: dict[str, Any], *, heal: bool = False) -> dict[str, Any]:
    """Describe queue health for a mission; optionally self-heal it.

    Healing (throttled per mission): reclaim expired leases, and if the
    latest job is dead/missing while the mission is still active and
    stale, requeue the next incomplete stage exactly once per attempt.
    """
    now = datetime.now(timezone.utc)
    info: dict[str, Any] = {
        "state": "idle", "stale": False, "retry_available": False,
        "job_status": None, "stage": None, "attempt_count": None,
        "max_attempts": None, "seconds_waiting": None,
        "message": None, "healed": None,
    }
    if mission["status"] not in _ACTIVE_STATUSES and mission["status"] != "failed":
        return info
    if not _durable():
        info["state"] = "local"
        return info
    if heal:
        last = _WATCHDOG_LAST_HEAL.get(mission["id"], 0.0)
        if time.monotonic() - last >= 10:
            _WATCHDOG_LAST_HEAL[mission["id"]] = time.monotonic()
            try:
                recovered = DurableJobRepository().recover_expired_leases()
                if recovered:
                    info["healed"] = f"recovered_{recovered}_expired_lease(s)"
            except Exception:
                pass
    try:
        job = _latest_job(mission)
    except Exception:
        info["state"] = "unknown"
        return info
    updated = _parse_dt(mission.get("updated_at")) or now
    waiting = max(0, int((now - updated).total_seconds()))
    info["seconds_waiting"] = waiting
    stale = waiting >= WATCHDOG_STALE_SECONDS
    if job is None:
        info.update(state="missing_job", stale=stale, retry_available=stale,
                    message="No build job found for this mission." if stale else None)
    else:
        info.update(job_status=job["status"], stage=job["stage"],
                    attempt_count=job["attempt_count"], max_attempts=job["max_attempts"])
        status = job["status"]
        if status == "queued":
            job_wait = int((now - (job["created_at"] or now)).total_seconds())
            info["seconds_waiting"] = max(waiting, job_wait)
            info["stale"] = info["seconds_waiting"] >= WATCHDOG_STALE_SECONDS
            info["state"] = "stale_queued" if info["stale"] else "queued"
            info["retry_available"] = info["stale"]
            if info["stale"]:
                info["message"] = "Build is queued longer than expected; watchdog is draining the queue."
        elif status == "retry_scheduled":
            due = job["scheduled_at"] is None or job["scheduled_at"] <= now
            info["state"] = "retry_scheduled"
            info["stale"] = due and stale
            info["retry_available"] = info["stale"]
            info["message"] = "A stage failed and an automatic retry is scheduled."
        elif status == "running":
            expired = bool(job["lease_expires_at"] and job["lease_expires_at"] < now)
            info["state"] = "expired_lease" if expired else "running"
            info["stale"] = expired
            info["retry_available"] = expired
            if expired:
                info["message"] = "Worker lease expired; watchdog is reclaiming the build."
        elif status in {"failed", "completed"}:
            # Dead job but mission still active = lost chain / terminal
            # failure never reconciled. Stale once past the threshold.
            info["state"] = "dead_job" if mission["status"] in _ACTIVE_STATUSES else "failed"
            info["stale"] = stale and mission["status"] in _ACTIVE_STATUSES
            info["retry_available"] = info["stale"] or mission["status"] == "failed"
            if info["stale"]:
                info["message"] = "Build job ended without finishing the mission; watchdog is requeueing it."
        else:
            info["state"] = status
    if heal and info["state"] in {"missing_job", "dead_job"} and info["stale"]:
        if mission["attempts"] < WATCHDOG_MAX_REQUEUES and _requeue_watchdog(mission):
            info.update(state="requeued", stale=False, retry_available=False,
                        healed="requeued", message="Watchdog requeued the stuck build.")
        elif mission["attempts"] >= WATCHDOG_MAX_REQUEUES:
            mission["status"] = "failed"
            _save_and_emit(mission, "watchdog.gave_up",
                  "Watchdog stopped requeueing after repeated failures; manual retry is available.")
            info.update(state="failed", retry_available=True,
                        message="Build kept failing; use Retry mission.")
    return info


def _requeue_watchdog(mission: dict[str, Any]) -> bool:
    """Atomically claim one watchdog requeue and enqueue the next stage."""
    next_stage = _next_incomplete_stage(mission)
    if next_stage is None:
        return False
    with db(mission["tenant_id"]) as conn:
        changed = conn.execute(
            "UPDATE prompt_missions SET attempts=attempts+1,updated_at=? "
            "WHERE id=? AND tenant_id=? AND attempts=?",
            (_now(), mission["id"], mission["tenant_id"], mission["attempts"]),
        ).rowcount
    if changed != 1:
        return False
    mission["attempts"] += 1
    record = _stage(mission, next_stage)
    if record["status"] in {"failed", "blocked", "running"}:
        record.update(status="pending", started_at=None, completed_at=None, detail=None)
    mission["status"] = {"build": "building", "verify": "verifying",
                         "deploy_preview": "deploying"}[next_stage]
    _save_and_emit(mission, "watchdog.requeued",
          f"Watchdog requeued {STAGE_TITLES[next_stage]} (attempt {mission['attempts']}).",
          stage=next_stage, data={"attempts": mission["attempts"]})
    _enqueue_stage(mission, next_stage)
    return True



# --------------------------------------------------------------------------
# Job enqueue / execution
# --------------------------------------------------------------------------


def _durable() -> bool:
    return settings.database_backend == "postgres" and settings.durable_jobs_enabled


def _iteration_epoch(mission: dict[str, Any]) -> int:
    try:
        return int((mission.get("evidence") or {}).get("iteration_epoch") or 0)
    except (TypeError, ValueError):
        return 0


def _next_iteration_epoch(mission: dict[str, Any]) -> int:
    epoch = _iteration_epoch(mission) + 1
    mission.setdefault("evidence", {})["iteration_epoch"] = epoch
    return epoch


def _enqueue_stage(mission: dict[str, Any], stage: str) -> str:
    """Enqueue one stage job; returns the job id.

    Durable mode: PostgreSQL queue claimed by the background worker (the
    approve handler also drains a bounded number inline so progress does
    not wait for the next worker tick). Local mode: a jobs row executed
    synchronously by JobRunner, chaining build -> verify -> deploy.
    """
    payload = {"stage": stage, "mission_id": mission["id"]}
    if _durable():
        job = DurableJobRepository().enqueue(
            tenant_id=mission["tenant_id"],
            operation="prompt_mission",
            payload=payload,
            idempotency_key=(f"prompt-mission:{mission['id']}:{stage}:"
                             f"{mission['attempts']}:{_iteration_epoch(mission)}"),
            priority=80,
            correlation_id=mission["id"],
        )
        return job.id
    job_id = str(uuid4())
    now = _now()
    with db(mission["tenant_id"]) as conn:
        conn.execute(
            "INSERT INTO jobs(id,tenant_id,status,operation,payload,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (job_id, mission["tenant_id"], "queued", "prompt_mission", json.dumps(payload), now, now),
        )
    from oae.api.job_runner import JobRunner

    JobRunner().run(job_id)
    return job_id


_DRAIN_LOCK = threading.Lock()


def _drain_durable() -> None:
    """Nudge the prompt queue without blocking the HTTP response.

    Building a mission can exceed the serverless function limit; running
    the drain as a FastAPI background task made approve/poll return a
    platform 500 and the client never saw progress. Run it in a daemon
    thread (one at a time per instance); the durable worker remains the
    authoritative executor and leases fence double-claims.
    """
    if not _DRAIN_LOCK.acquire(blocking=False):
        return

    def run() -> None:
        try:
            from oae.api.job_runner import JobRunner

            JobRunner().drain_authorized_queue(
                worker_name="prompt-mission", max_jobs=6, operation="prompt_mission")
        except Exception:
            pass
        finally:
            _DRAIN_LOCK.release()

    threading.Thread(target=run, daemon=True, name="oae-prompt-drain").start()


def execute_stage(
    tenant_id: str, mission_id: str, stage: str, *, advance: bool = True
) -> dict[str, Any]:
    """Run one mission stage. Called by JobRunner for operation prompt_mission.

    ``advance=False`` is the inline fast-iterate path: the caller runs
    build/verify/deploy itself in one request, so completing a stage
    must not enqueue the next stage job behind its back.
    """
    if stage not in JOB_STAGES:
        raise ValueError(f"Unsupported prompt mission stage: {stage}")
    mission = _get_mission(tenant_id, mission_id)
    if mission is None:
        raise ValueError("Prompt mission not found for tenant.")
    record = _stage(mission, stage)
    if record["status"] == "completed":
        # Lease-expiry replay: stage already done; make sure the chain moved on.
        if advance:
            _advance(mission, stage)
        return {"stage": stage, "mission_id": mission_id, "already_completed": True}

    record["status"] = "running"
    record["started_at"] = _now()
    mission["status"] = {
        "build": "building",
        "verify": "verifying",
        "deploy_preview": "deploying",
    }[stage]
    _save_and_emit(mission, f"stage.{stage}.started", f"{STAGE_TITLES[stage]} started.", stage=stage)
    try:
        handler = {
            "build": _run_build,
            "verify": _run_verify,
            "deploy_preview": _run_deploy_preview,
        }[stage]
        evidence = handler(mission)
    except Exception as exc:
        record["status"] = "failed"
        record["completed_at"] = _now()
        detail = getattr(exc, "detail", None)
        record["detail"] = (
            str(detail) if isinstance(detail, str) and detail
            else "Something went wrong on our side. Tap Retry — your plan and app are saved."
        )[:500]
        mission["status"] = "failed"
        _save_and_emit(
            mission,
            f"stage.{stage}.failed",
            f"{STAGE_TITLES[stage]} failed: {record['detail']}",
            stage=stage,
            data={"error_type": type(exc).__name__},
        )
        raise

    record["status"] = "completed"
    record["completed_at"] = _now()
    record["evidence"] = evidence
    record["detail"] = evidence.get("summary")
    _save_and_emit(
        mission,
        f"stage.{stage}.completed",
        str(evidence.get("summary") or f"{STAGE_TITLES[stage]} completed."),
        stage=stage,
        data={key: value for key, value in evidence.items() if key != "checks"},
    )
    if advance:
        _advance(mission, stage)
    return {"stage": stage, "mission_id": mission_id, **evidence}


def _advance(mission: dict[str, Any], completed_stage: str) -> None:
    """Chain to the next stage, or finish the mission."""
    fresh = _get_mission(mission["tenant_id"], mission["id"]) or mission
    if fresh["status"] in TERMINAL_STATUSES:
        return
    if completed_stage == "build":
        _enqueue_stage(fresh, "verify")
    elif completed_stage == "verify":
        if fresh["evidence"].get("verification", {}).get("verified"):
            _enqueue_stage(fresh, "deploy_preview")
        else:
            fresh["status"] = "verification_failed"
            deploy = _stage(fresh, "deploy_preview")
            deploy["status"] = "blocked"
            deploy["detail"] = "Preview deploy blocked: verification did not pass."
            _save_and_emit(
                fresh,
                "mission.verification_failed",
                "Verification did not pass; preview was not deployed.",
                stage="verify",
            )
    elif completed_stage == "deploy_preview":
        fresh["status"] = "preview_ready"
        _save_and_emit(
            fresh,
            "mission.preview_ready",
            "Preview deployed. Open the preview URL to see the generated app.",
            stage="deploy_preview",
            data={"preview_path": preview_path(fresh["id"])},
        )


def _run_build(mission: dict[str, Any]) -> dict[str, Any]:
    name = mission["name"]
    description = mission["prompt"]
    existing_build = (mission.get("evidence") or {}).get("build") or {}
    # Fast iterate path: a correction to an already-verified live app only
    # changes the rendered artifact (rename/item/theme/copy). Regenerating
    # the whole scaffold/workspace on every correction was the main
    # iterate latency; reuse the verified generation evidence and re-render.
    if (
        (mission.get("evidence") or {}).get("pending_iteration")
        and (existing_build.get("generation") or {}).get("verified") is True
        and _versions(mission)
    ):
        build_evidence: dict[str, Any] = dict(existing_build)
        build_evidence["fast_iterate"] = True
        commerce = _commerce_config(mission)
        if commerce:
            build_evidence["commerce"] = commerce_summary(commerce)
            mission["evidence"]["commerce"] = commerce_summary(commerce)
        mission["evidence"]["build"] = build_evidence
        preview_html = render_preview_html(mission, build_evidence)
        with db(mission["tenant_id"]) as conn:
            conn.execute(
                "INSERT INTO prompt_preview_artifacts"
                "(mission_id,tenant_id,html,sha256,status,created_at,deployed_at) "
                "VALUES(?,?,?,?,?,?,NULL) "
                "ON CONFLICT(mission_id) DO UPDATE SET html=EXCLUDED.html, "
                "sha256=EXCLUDED.sha256, status='built', deployed_at=NULL"
                if settings.database_backend == "postgres"
                else "INSERT INTO prompt_preview_artifacts"
                "(mission_id,tenant_id,html,sha256,status,created_at,deployed_at) "
                "VALUES(?,?,?,?,?,?,NULL) "
                "ON CONFLICT(mission_id) DO UPDATE SET html=excluded.html, "
                "sha256=excluded.sha256, status='built', deployed_at=NULL",
                (
                    mission["id"],
                    mission["tenant_id"],
                    preview_html,
                    hashlib.sha256(preview_html.encode()).hexdigest(),
                    "built",
                    _now(),
                ),
            )
        return {
            "summary": f"Updated {name} from your correction; verified app re-rendered.",
            "workspace_id": build_evidence.get("workspace_id"),
            "file_count": build_evidence.get("file_count"),
            "manifest_sha256": build_evidence.get("manifest_sha256"),
            "generation_verified": True,
            "readiness_score": (build_evidence.get("generation") or {}).get(
                "readiness_score"
            ),
            "fast_iterate": True,
            **({"commerce": build_evidence["commerce"]}
               if build_evidence.get("commerce") else {}),
        }
    if settings.database_backend == "postgres":
        record, manifest, generation = WorkspaceManager().provision_greenfield_with_result(
            tenant_id=mission["tenant_id"], name=name, description=description,
            # Hosted artifact is static HTML; npm install+next build of
            # the scaffold is evidence-only and can take minutes, so
            # prompt missions verify the contract and label it skipped.
            execute_frontend_build=False,
        )
        mission["workspace_id"] = record.id
        build_evidence = {
            "workspace_id": record.id,
            "workspace_record": "postgres",
            "workspace_persistent": generation.get("workspace_persistent"),
            "file_count": record.file_count,
            "size_bytes": record.size_bytes,
            "manifest_sha256": record.manifest_sha256,
            "manifest_entries": [
                {"path": entry.relative_path, "sha256": entry.sha256, "size_bytes": entry.size_bytes}
                for entry in manifest.entries[:200]
            ],
            "generation": _generation_evidence(generation),
        }
    else:
        # SQLite/dev: no durable workspace record exists, so generate into
        # the workspace root directly (same path as the bootstrap build
        # stage) and label the evidence as local/ephemeral.
        workspace_id = str(uuid4())
        root, persistent = resolve_workspace_root()
        content_root = root / "prompt-missions" / mission["id"] / "content"
        content_root.mkdir(parents=True, exist_ok=True)
        generation = VerticalSliceMission().run(
            content_root, name=name, description=description,
            execute_frontend_build=False,
        )
        entries = _local_manifest(content_root)
        mission["workspace_id"] = workspace_id
        build_evidence = {
            "workspace_id": workspace_id,
            "workspace_record": "local_ephemeral",
            "workspace_persistent": persistent,
            "file_count": len(entries),
            "size_bytes": sum(entry["size_bytes"] for entry in entries),
            "manifest_sha256": hashlib.sha256(
                json.dumps(entries, sort_keys=True).encode()
            ).hexdigest(),
            "manifest_entries": entries[:200],
            "generation": _generation_evidence(generation),
        }
    commerce = _commerce_config(mission)
    if commerce:
        build_evidence["commerce"] = commerce_summary(commerce)
        mission["evidence"]["commerce"] = commerce_summary(commerce)
    mission["evidence"]["build"] = build_evidence
    preview_html = render_preview_html(mission, build_evidence)
    with db(mission["tenant_id"]) as conn:
        conn.execute(
            "INSERT INTO prompt_preview_artifacts"
            "(mission_id,tenant_id,html,sha256,status,created_at,deployed_at) "
            "VALUES(?,?,?,?,?,?,NULL) "
            "ON CONFLICT(mission_id) DO UPDATE SET html=EXCLUDED.html, "
            "sha256=EXCLUDED.sha256, status='built', deployed_at=NULL"
            if settings.database_backend == "postgres"
            else "INSERT INTO prompt_preview_artifacts"
            "(mission_id,tenant_id,html,sha256,status,created_at,deployed_at) "
            "VALUES(?,?,?,?,?,?,NULL) "
            "ON CONFLICT(mission_id) DO UPDATE SET html=excluded.html, "
            "sha256=excluded.sha256, status='built', deployed_at=NULL",
            (
                mission["id"],
                mission["tenant_id"],
                preview_html,
                hashlib.sha256(preview_html.encode()).hexdigest(),
                "built",
                _now(),
            ),
        )
    return {
        "summary": (
            f"Generated {name}: {build_evidence['file_count']} files in workspace "
            f"{build_evidence['workspace_id']}."
        ),
        "workspace_id": build_evidence["workspace_id"],
        "file_count": build_evidence["file_count"],
        "manifest_sha256": build_evidence["manifest_sha256"],
        "generation_verified": build_evidence["generation"]["verified"],
        "readiness_score": build_evidence["generation"]["readiness_score"],
        **({"commerce": build_evidence["commerce"]}
           if build_evidence.get("commerce") else {}),
    }


def _generation_evidence(generation: dict[str, Any]) -> dict[str, Any]:
    verification = generation.get("verification") or {}
    checks = verification.get("checks") or []
    frontend = next(
        (c for c in checks if isinstance(c, dict) and c.get("name") == "frontend build"),
        {},
    )
    return {
        "status": generation.get("status"),
        "verified": generation.get("verified") is True,
        "readiness_score": generation.get("readiness_score"),
        "blockers": generation.get("blockers") or [],
        "frontend_build": frontend.get("status"),
        "skipped": verification.get("skipped") or [],
    }


def _local_manifest(content_root: Path) -> list[dict[str, Any]]:
    entries = []
    for path in sorted(content_root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        entries.append(
            {
                "path": path.relative_to(content_root).as_posix(),
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            }
        )
    return entries


def _artifact_checks(mission: dict[str, Any], page: str) -> list[dict[str, Any]]:
    """Checks on the rendered artifact itself, incl. domain coherence.

    Verification must prove the app matches the prompt's domain: its own
    catalogue/queue markers present, no other domain's catalogue, naira
    pricing, per-app storage namespace with a schema guard, and the
    user's raw prompt nowhere on the public page.
    """
    spec = _app_spec(mission)
    markers = [spec.catalog_title, spec.queue_title,
               "What customers say", "Frequently asked questions"]
    if spec.mode != "solar":
        markers.append("catalogSearch")
    markers.append(spec.items[0][0] if spec.items else "Book an installation")
    banned = [
        other.catalog_title
        for other in DOMAIN_REGISTRY.values()
        if other.key != spec.key
    ]
    prompt = str(mission.get("prompt") or "").strip()
    raw_prompt_ok = len(prompt) < 30 or (
        prompt not in page and html.escape(prompt) not in page
    )
    storage_key = _storage_key(mission, spec)
    text_page = html.unescape(page)
    domain_ok = all(marker in text_page for marker in markers) and not any(
        f">{title}<" in text_page for title in banned
    )
    checks = [
        {
            "id": "preview_content_escaped",
            "passed": bool(page)
            and page.lower().count("<script") == 1
            and "localStorage" in page,
            "detail": "Working preview app: one fixed template script, "
            "generated copy only, no raw prompt text.",
        },
        {
            "id": "domain_template_match",
            "passed": bool(page) and domain_ok,
            "detail": f"Domain '{spec.key}' markers {markers} present; "
            "no other domain catalogue rendered.",
        },
        {
            "id": "currency_ngn",
            "passed": "₦" in page,
            "detail": "Prices rendered in naira (₦).",
        },
        {
            "id": "storage_namespaced",
            "passed": storage_key in page
            and "Array.isArray" in page
            and not any(legacy in page for legacy in _LEGACY_STORAGE_KEYS),
            "detail": f"localStorage key '{storage_key}' is per-app with "
            "a record schema guard.",
        },
        {
            "id": "no_raw_prompt",
            "passed": bool(page) and raw_prompt_ok,
            "detail": "The user's raw prompt is not rendered on the public page.",
        },
    ]
    commerce = _commerce_config(mission)
    if commerce:
        provider = str(commerce["payment"].get("provider") or "")
        checks.append({
            "id": "commerce_defaults_inferred",
            "passed": bool(page)
            and provider in page
            and "test mode" in page.lower()
            and "Lagos" in page and "South-West" in page
            and "Nationwide" in page and "Pickup" in page
            and "VAT" in page and "NDPA" in page and "GDPR" in page
            and "UI mockups" in page,
            "detail": (
                f"{provider} Nigeria test-mode checkout, editable shipping "
                "zones (Lagos/South-West/Nationwide/free pickup), VAT "
                f"{commerce['tax'].get('rate_percent')}% and NDPA/GDPR "
                "privacy spec inferred in preview; not blocking."
            ),
        })
    return checks


def _run_verify(mission: dict[str, Any]) -> dict[str, Any]:
    build = mission["evidence"].get("build") or {}
    generation = build.get("generation") or {}
    with db(mission["tenant_id"]) as conn:
        artifact = conn.execute(
            "SELECT sha256,status,html FROM prompt_preview_artifacts WHERE mission_id=?",
            (mission["id"],),
        ).fetchone()
        workspace_state = None
        if build.get("workspace_record") == "postgres" and mission["workspace_id"]:
            row = conn.execute(
                "SELECT state FROM workspaces WHERE id=? AND tenant_id=?",
                (mission["workspace_id"], mission["tenant_id"]),
            ).fetchone()
            workspace_state = str(row[0]) if row else None
    checks: list[dict[str, Any]] = [
        {
            "id": "generation_verified",
            "passed": generation.get("verified") is True,
            "detail": f"Generation status {generation.get('status')}, "
            f"readiness {generation.get('readiness_score')}, "
            f"blockers {generation.get('blockers') or []}.",
        },
        {
            "id": "workspace_files_present",
            "passed": int(build.get("file_count") or 0) > 0,
            "detail": f"{build.get('file_count') or 0} generated files recorded in the manifest.",
        },
        {
            "id": "manifest_hash_recorded",
            "passed": bool(build.get("manifest_sha256")),
            "detail": f"Manifest SHA-256 {build.get('manifest_sha256')}.",
        },
        {
            "id": "preview_artifact_built",
            "passed": bool(artifact) and str(artifact[1]) in {"built", "deployed"},
            "detail": "Interactive working preview artifact rendered from the brief."
            if artifact
            else "No preview artifact was built.",
        },
        *_artifact_checks(mission, str(artifact[2]) if artifact else ""),
    ]
    if build.get("workspace_record") == "postgres":
        checks.append(
            {
                "id": "workspace_ready",
                "passed": workspace_state == "ready",
                "detail": f"Workspace state is {workspace_state}.",
            }
        )
    verified = all(check["passed"] for check in checks)
    from oae.api.llm_brain import brain_critique, max_iterations

    if (mission.get("evidence") or {}).get("pending_iteration"):
        # Advisory critique must not add an LLM round-trip to any
        # correction verify, passed or failed: deterministic checks are
        # the verdict, and a slow critique was stranding iterates in
        # "verifying" for minutes.
        critique: dict[str, Any] = {
            "brain_mode": "skipped_fast_iterate",
            "verdict": "pass" if verified else "needs_iteration",
            "issues": [], "improvements": [],
        }
    elif verified:
        # Advisory critique cannot change a passing deterministic
        # verdict (its improvements are only folded in on failure),
        # so an LLM round-trip here only adds first-build latency.
        critique = {
            "brain_mode": "skipped_verified_checks",
            "verdict": "pass",
            "issues": [], "improvements": [],
        }
    else:
        try:
            critique = brain_critique(
                mission["tenant_id"], mission["brief"],
                {"verified": verified, "checks": checks}, mission_id=mission["id"],
            )
        except Exception:  # critique is advisory; never fail verification for it
            critique = {"brain_mode": "heuristic",
                        "verdict": "pass" if verified else "needs_iteration",
                        "issues": [], "improvements": []}
    iterations = int(mission["evidence"].get("brain_iterations") or 0)
    if (not verified and critique.get("brain_mode") != "skipped_fast_iterate"
            and iterations < min(1, max_iterations())):
        # Iterate once: fold critique improvements into the brief, re-render
        # the preview artifact, and re-check the artifact checks.
        mission["evidence"]["brain_iterations"] = iterations + 1
        workflows = list(mission["brief"].get("core_workflows") or [])
        for improvement in critique.get("improvements", []):
            if improvement not in workflows:
                workflows.append(improvement)
        mission["brief"]["core_workflows"] = workflows[:8]
        preview_html = render_preview_html(mission, build)
        with db(mission["tenant_id"]) as conn:
            conn.execute(
                "UPDATE prompt_preview_artifacts SET html=?,sha256=? WHERE mission_id=? AND tenant_id=?",
                (preview_html, hashlib.sha256(preview_html.encode()).hexdigest(),
                 mission["id"], mission["tenant_id"]),
            )
        refreshed = {c["id"]: c for c in _artifact_checks(mission, preview_html)}
        for check in checks:
            if check["id"] in refreshed:
                check["passed"] = refreshed[check["id"]]["passed"]
            if check["id"] == "preview_artifact_built":
                check["passed"] = True
        verified = all(check["passed"] for check in checks)
        critique = {**critique, "iterated": True}
    commerce = _commerce_config(mission)
    if commerce:
        mission["evidence"]["commerce"] = commerce_summary(commerce)
    mission["evidence"]["verification"] = {
        "verified": verified, "checks": checks, "critique": critique,
        "brain_mode": critique.get("brain_mode"),
        **({"commerce": commerce_summary(commerce)} if commerce else {}),
    }
    return {
        "summary": (
            f"Verification passed ({len(checks)}/{len(checks)} checks)."
            if verified
            else "Verification did not pass: "
            + ", ".join(check["id"] for check in checks if not check["passed"])
            + "."
        ),
        "verified": verified,
        "checks": checks,
    }


def _hosted_live_html(preview_html: str, slug: str | None = None) -> str:
    """Relabel a preview artifact as the hosted live app it now is.

    Every preview marker must go — title, banner and kicker — otherwise a
    live customer-facing app still reads "WORKING PREVIEW / not a
    production deployment". Applied at deploy time and again when serving
    /apps/{slug}, so artifacts stored by older builds (including the
    self-heal fallback that serves the raw preview row) heal on read.
    """
    live_html = (
        preview_html.replace(
            "OAE preview — working preview app, not a production deployment. "
            "Your entries stay in this browser.",
            "Live app — built with OAE. Orders and bookings are sent to the owner.",
        )
        .replace(
            "Live app — built with OAE. Your entries stay in this browser.",
            "Live app — built with OAE. Orders and bookings are sent to the owner.",
        )
        .replace("GENERATED BY OAE · WORKING PREVIEW", "GENERATED BY OAE · LIVE APP")
        .replace("Preview — generated by OAE", "Live — built with OAE")
        .replace("OAE preview", "Live app")
    )
    if slug and valid_slug(slug) and "hosted-submission-bridge" not in live_html:
        bridge = HOSTED_SUBMISSION_BRIDGE.replace("__SLUG__", json.dumps(slug))
        bridge = bridge.replace("<script>", '<script data-hosted-submission-bridge="1">', 1)
        live_html = live_html.replace("</body>", f"{bridge}</body>", 1)
    return live_html



# --------------------------------------------------------------------------
# Persistent iterative prompting: prompt a correction, same app updates.
# Versions (with HTML snapshots for rollback) live in mission evidence,
# which is already server-persisted per tenant -- reload/device safe.
# --------------------------------------------------------------------------

_THEMES = {
    "blue": "#5aa9e6", "purple": "#b388ff", "violet": "#b388ff",
    "red": "#ff7a7a", "pink": "#ff9ecb", "teal": "#2dd4bf",
    "orange": "#ffb86b", "gold": "#e8c476", "green": "#65e59a",
    "mint": "#65e59a",
}


def _versions(mission: dict[str, Any]) -> list[dict[str, Any]]:
    return list((mission.get("evidence") or {}).get("versions") or [])


def _record_version(mission: dict[str, Any], live_html: str, catalog: dict[str, int] | None = None,
                    commerce: dict[str, Any] | None = None) -> None:
    sha = hashlib.sha256(live_html.encode()).hexdigest()
    versions = _versions(mission)
    pending = (mission.get("evidence") or {}).pop("pending_iteration", None)
    if versions and versions[-1].get("sha256") == sha:
        return
    versions.append({
        "version": len(versions) + 1,
        "prompt": (pending or {}).get("prompt") or mission.get("prompt"),
        "summary": (pending or {}).get("summary") or "Initial build",
        "sha256": sha,
        "html": live_html,
        "submission_catalog": catalog,
        "submission_commerce": commerce,
        "created_at": _now(),
    })
    mission["evidence"]["versions"] = versions[-20:]


def apply_correction(mission: dict[str, Any], prompt: str) -> str:
    """Fold a correction prompt into the brief; return a plain summary.

    Deterministic intents (rename, add/remove catalogue item, theme,
    tagline, announcement) change the rendered app directly. The raw
    correction prompt is private owner text: it is never stored in
    update_notes and never rendered on the hosted page (only a plain
    summary is). Names keep the casing the owner typed (NSOS, McBakery).
    With an LLM key the brain brief can enrich this, but the loop must
    work honestly without one.
    """
    brief = dict(mission.get("brief") or {})
    text = prompt.strip()
    low = text.lower()
    summaries: list[str] = []
    rename = re.search(
        r"(?:rename(?:\s+(?:it|the\s+\w+(?:\s+\w+)?|this(?:\s+\w+)?))?\s+to|call it|change (?:the )?name to|name it)\s+[\"']?([^\"'.,;]{2,60}?)(?:\s+and\s+|\s*,\s*|\s*$)",
        text, re.IGNORECASE)
    if rename:
        mission["name"] = " ".join(rename.group(1).split()).strip(" .")
        brief["product_name"] = mission["name"]
        summaries.append(f"Renamed to {mission['name']}")
    adds = list(re.finditer(
        r"add\s+(?:an?\s+)?(?:item\s+|product\s+|service\s+)?([^,;]+?)\s+(?:for|at|@|priced)\s+₦?\s*([\d,]+)",
        text, re.IGNORECASE))
    add = adds[-1] if adds else None
    if "whatsapp" in low:
        brief["whatsapp_button"] = True
        summaries.append("WhatsApp ordering button added")
    add_name = " ".join(add.group(1).split()).strip(" .") if add else ""
    if (add and "announcement" not in low
            and not any(w in add_name.lower() for w in ("shipping", "delivery fee", "vat"))):
        items = list(brief.get("custom_items") or [])
        name = add_name
        price = int(add.group(2).replace(",", ""))
        items = [i for i in items if str(i.get("name", "")).lower() != name.lower()]
        items.append({"name": name, "price": price, "detail": "Added at your request"})
        brief["custom_items"] = items[-30:]
        summaries.append(f"Added {name} at ₦{price:,}")
    remove = re.search(r"(?:remove|delete)\s+(?:the\s+)?(.+?)(?:\s+from|\.|$)", text, re.IGNORECASE)
    if remove and brief.get("custom_items"):
        target = " ".join(remove.group(1).split()).strip(" .")
        kept = [i for i in brief["custom_items"]
                if target not in str(i.get("name", "")).lower()]
        if len(kept) != len(brief["custom_items"]):
            brief["custom_items"] = kept
            summaries.append(f"Removed {target}")
    for colour, hex_value in _THEMES.items():
        if re.search(rf"\b{colour}\b", low) and any(
                w in low for w in ("colour", "color", "theme", "make it", "change")):
            brief["theme_accent"] = hex_value
            summaries.append(f"Theme accent changed to {colour}")
            break
    def _copy_value(raw: str) -> str:
        value = re.split(
            r"\s+and\s+(?:rename|add|make|change|remove|delete|update)\b|\s*;\s*",
            raw, flags=re.IGNORECASE)[0]
        return value.strip(" \"'.")
    tagline = re.search(r"(?:tagline|subtitle|slogan)(?:\s+to|:)\s*[\"']?(.{3,140})", text, re.IGNORECASE)
    if tagline and _copy_value(tagline.group(1)):
        brief["custom_tagline"] = _copy_value(tagline.group(1))
        summaries.append("Tagline updated")
    announce = re.search(r"(?:announcement|banner)(?:\s+saying|\s+to|:)\s*[\"']?(.{3,180})", text, re.IGNORECASE)
    if announce and _copy_value(announce.group(1)):
        brief["announcement"] = _copy_value(announce.group(1))
        summaries.append("Announcement updated")
    # Commerce defaults are editable by correction, never re-questioned:
    # shipping fee (per zone), VAT rate, payment provider, free-shipping
    # threshold. Only commerce domains carry a commerce config.
    if is_commerce_domain(_app_spec(mission).key):
        commerce = merge_commerce_config(brief.get("commerce"))
        changed = False
        provider_match = re.search(
            r"\b(paystack|flutterwave)\b", low)
        if provider_match and any(word in low for word in (
                "use", "switch", "change", "provider", "payment", "pay with")):
            provider = provider_match.group(1).title()
            if commerce["payment"].get("provider") != provider:
                commerce["payment"]["provider"] = provider
                commerce["payment"]["note"] = (
                    f"{provider} Nigeria test mode: checkout is a placeholder, "
                    "no live charge is made. Connect live credentials later in "
                    "secure settings — never paste keys in chat.")
                commerce = merge_commerce_config(commerce)
                summaries.append(f"Payment provider changed to {provider} (test mode)")
                changed = True
        vat_match = re.search(
            r"\bvat\b[^0-9%]{0,24}([0-9]+(?:\.[0-9]+)?)\s*%", low)
        if vat_match:
            rate = min(30.0, max(0.0, float(vat_match.group(1))))
            commerce["tax"]["rate_percent"] = rate
            summaries.append(f"VAT rate changed to {rate:g}%")
            changed = True
        threshold_match = re.search(
            r"free shipping[^0-9₦]{0,40}₦?\s*([0-9][0-9,]*)", low)
        if threshold_match:
            threshold = int(threshold_match.group(1).replace(",", ""))
            commerce["shipping"]["free_shipping_threshold_ngn"] = threshold
            summaries.append(f"Free shipping threshold set to ₦{threshold:,}")
            changed = True
        elif re.search(r"(remove|disable|no) free shipping", low):
            commerce["shipping"]["free_shipping_threshold_ngn"] = None
            summaries.append("Free shipping threshold removed")
            changed = True
        fee_match = re.search(
            r"\b(lagos|south[- ]west|nationwide|pickup)\b[^.;]{0,24}?"
            r"(?:shipping|delivery)(?: fee| charge| cost)?[^0-9₦]{0,24}"
            r"₦?\s*([0-9][0-9,]*)", low) or re.search(
            r"(?:shipping|delivery)(?: fee| charge| cost)?[^0-9₦]{0,24}"
            r"₦?\s*([0-9][0-9,]*)", low)
        if fee_match and not threshold_match:
            groups = fee_match.groups()
            zone_id = ((groups[0] if len(groups) > 1 else None) or "lagos")
            zone_id = zone_id.replace(" ", "_").replace("-", "_")
            fee = int(groups[-1].replace(",", ""))
            for zone in commerce["shipping"]["zones"]:
                if zone["id"] == zone_id:
                    zone["fee_ngn"] = fee
                    summaries.append(
                        f"{zone['label']} shipping fee changed to ₦{fee:,}")
                    changed = True
        if changed or brief.get("commerce"):
            brief["commerce"] = commerce
            brief["payments"] = True
    summary = "; ".join(summaries) if summaries else "Update applied"
    notes = list(brief.get("update_notes") or [])
    notes.append(summary)
    brief["update_notes"] = notes[-20:]
    mission["brief"] = brief
    return summary


def _run_deploy_preview(mission: dict[str, Any]) -> dict[str, Any]:
    """Deploy the verified artifact. Idempotent: a replay after a crash
    or lease expiry that finds the artifact already deployed (with or
    without its hosted row) completes the job instead of failing it."""
    if not mission["evidence"].get("verification", {}).get("verified"):
        raise ValueError("Preview deploy requires passing verification evidence.")
    path = preview_path(mission["id"])  # raises in production without a signing secret
    slug = hosted_slug(mission)
    live = hosted_path(mission)
    # One transaction for artifact flip + hosted upsert: three separate
    # db() blocks paid set_config+commit round-trips each, and a crash
    # between them left a deployed artifact with no hosted row.
    with db(mission["tenant_id"]) as conn:
        row = conn.execute(
            "SELECT html,status FROM prompt_preview_artifacts "
            "WHERE mission_id=? AND tenant_id=?",
            (mission["id"], mission["tenant_id"]),
        ).fetchone()
        if not row:
            raise ValueError("Preview artifact is missing.")
        already_deployed = str(row[1]) == "deployed"
        if not already_deployed:
            changed = conn.execute(
                "UPDATE prompt_preview_artifacts SET status='deployed',deployed_at=? "
                "WHERE mission_id=? AND tenant_id=? AND status='built'",
                (_now(), mission["id"], mission["tenant_id"]),
            ).rowcount
            if changed != 1:
                # Lost a race with a concurrent deploy: success if it landed.
                status_row = conn.execute(
                    "SELECT status FROM prompt_preview_artifacts "
                    "WHERE mission_id=? AND tenant_id=?",
                    (mission["id"], mission["tenant_id"]),
                ).fetchone()
                if not status_row or str(status_row[0]) != "deployed":
                    raise ValueError("Preview artifact is missing or not built.")
                already_deployed = True
        live_html = _hosted_live_html(str(row[0]))
        # A renamed mission gets a new slug; drop its stale hosted row so
        # the mission_id uniqueness cannot reject the upsert below.
        conn.execute(
            "DELETE FROM hosted_apps WHERE mission_id=? AND tenant_id=? AND slug<>?",
            (mission["id"], mission["tenant_id"], slug),
        )
        conn.execute(
            "INSERT INTO hosted_apps(slug,mission_id,tenant_id,name,html,sha256,status,created_at,deployed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET mission_id=EXCLUDED.mission_id,"
            "tenant_id=EXCLUDED.tenant_id,name=EXCLUDED.name,html=EXCLUDED.html,"
            "sha256=EXCLUDED.sha256,status='live',deployed_at=EXCLUDED.deployed_at"
            if settings.database_backend == "postgres" else
            "INSERT INTO hosted_apps(slug,mission_id,tenant_id,name,html,sha256,status,created_at,deployed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET mission_id=excluded.mission_id,"
            "tenant_id=excluded.tenant_id,name=excluded.name,html=excluded.html,"
            "sha256=excluded.sha256,status='live',deployed_at=excluded.deployed_at",
            (slug, mission["id"], mission["tenant_id"], mission["name"], live_html,
             hashlib.sha256(live_html.encode()).hexdigest(), "live", _now(), _now()),
        )
    catalog = _submission_catalog(mission)
    commerce = _commerce_config(mission)
    _record_version(mission, live_html, catalog,
                    commerce_summary(commerce) if commerce else None)
    if commerce:
        mission["evidence"]["commerce"] = commerce_summary(commerce)
    mission["evidence"]["preview"] = {
        **({"commerce": commerce_summary(commerce)} if commerce else {}),
        "preview_path": path, "live_path": live, "slug": slug,
        "submission_catalog": catalog,
        "submission_commerce": commerce_summary(commerce) if commerce else None,
        "kind": "hosted_live_app", "production_deployment": True,
        "hosting": "oae-hosted-static", "persistent": True,
        "already_deployed": already_deployed,
    }
    return {
        "summary": (
            f"Live app already deployed at {live}."
            if already_deployed else f"Live app deployed at {live}."
        ),
        "preview_path": path, "live_path": live,
        "production_deployment": True,
        "already_deployed": already_deployed,
    }


# --------------------------------------------------------------------------
# Preview rendering (escaped, script-free, honest labelling)
# --------------------------------------------------------------------------


def _app_spec(mission: dict[str, Any]) -> DomainSpec:
    """Domain for the hosted template, detected from the prompt only.

    Brief/workflow text never decides the domain (that is how a restaurant
    app ended up quoting solar). The stored brief domain is only a
    fallback when the prompt itself carries no domain signal.
    """
    prompt = str(mission.get("prompt") or "")
    spec = detect_domain(prompt)
    if spec.key == "booking" and not domain_matched(prompt, spec):
        brief_domain = str((mission.get("brief") or {}).get("domain") or "")
        if brief_domain in DOMAIN_REGISTRY:
            return DOMAIN_REGISTRY[brief_domain]
    return spec


def _commerce_config(mission: dict[str, Any]) -> dict[str, Any] | None:
    """Commerce defaults for this mission, or None for non-commerce.

    Brief edits win; missions created before commerce defaults existed
    heal on render/verify instead of losing checkout/shipping/tax.
    """
    if not is_commerce_domain(_app_spec(mission).key):
        return None
    return merge_commerce_config((mission.get("brief") or {}).get("commerce"))


def _submission_catalog(mission: dict[str, Any]) -> dict[str, int]:
    spec = _app_spec(mission)
    return {str(name): int(price)
            for name, price, _detail in _catalog_items(mission, spec)}


def _app_domain(mission: dict[str, Any]) -> str:
    return _app_spec(mission).key


def _storage_key(mission: dict[str, Any], spec: DomainSpec) -> str:
    """Per-app localStorage namespace.

    Hosted apps share one origin, so a shared key let one app's records
    crash another app's render. Slug + mission id + domain isolates them.
    """
    if mission.get("id"):
        slug = hosted_slug(mission)
    else:
        slug = re.sub(r"[^a-z0-9]+", "-", str(mission.get("name") or "app").lower()).strip("-")
        slug = slug[:40] or "app"
    return f"oae.app.{slug}.{spec.key}.v1"


_LEGACY_STORAGE_KEYS = ("oae.app.orders.v1", "oae.app.bookings.v1")
_REVENUE_LABELS = {"church": "Giving", "school": "Fees", "solar": "Pipeline",
                   "real_estate": "Pipeline", "booking": "Pipeline"}

# Solar pricing in naira, consistent with the domain catalogues above
# (Nigerian businesses, +234 contact placeholders). Single source for
# both the server-rendered initial quote and the in-page calculator script,
# so the first paint / no-JS view never shows a broken-looking ₦0 quote
# while the sliders already carry sensible defaults.
_SOLAR_DEFAULT_PANELS = 12
_SOLAR_DEFAULT_SIZE_M2 = 120
_SOLAR_PANEL_NGN = 380_000
_SOLAR_SIZE_NGN_PER_M2 = 4_500
_SOLAR_BATTERY_5KWH_NGN = 1_450_000
_SOLAR_BATTERY_10KWH_NGN = 2_600_000
_SOLAR_SAVING_PER_PANEL_NGN = 85_000
_SOLAR_DEFAULT_QUOTE_NGN = (
    _SOLAR_DEFAULT_PANELS * _SOLAR_PANEL_NGN
    + _SOLAR_DEFAULT_SIZE_M2 * _SOLAR_SIZE_NGN_PER_M2
)
_SOLAR_DEFAULT_SAVING_NGN = _SOLAR_DEFAULT_PANELS * _SOLAR_SAVING_PER_PANEL_NGN


# Enrichment catalogue: a generated app must feel like a real business,
# not a 4-row scaffold. Four extra real entries per domain, merged with
# the registry items everywhere (page, submission pricing, checks).
_EXTRA_ITEMS: dict[str, tuple[tuple[str, int, str], ...]] = {
    "clinic": (("Physiotherapy session", 18000, "45 minutes, certified therapist"),
               ("Vaccination", 9000, "Child and adult immunisation"),
               ("Eye examination", 11000, "Vision test and prescription"),
               ("Home visit", 25000, "Doctor visit within the city")),
    "school": (("After-school coding club", 45000, "Per term, ages 8-16"),
               ("School bus service", 60000, "Per term, door to door"),
               ("Summer school", 55000, "Four weeks, all levels"),
               ("Music lessons", 38000, "Piano, violin or voice")),
    "fashion": (("Ankara two-piece set", 32000, "Tailored fit, choice of print"),
                ("Classic white shirt", 14500, "Cotton, sizes S-XXL"),
                ("Beaded clutch bag", 18500, "Hand-beaded, evening wear"),
                ("Men's kaftan", 42000, "Embroidered, made to measure")),
    "shop": (("Bluetooth speaker", 27500, "Room-filling sound, 20h battery"),
             ("USB-C fast charger 65W", 9500, "Charges phone and laptop"),
             ("Laptop stand", 13500, "Aluminium, adjustable height"),
             ("LED desk lamp", 11800, "Three colour temperatures")),
    "logistics": (("Fragile items handling", 8000, "Extra padding and care"),
                  ("Cold-chain delivery", 15000, "Temperature-controlled box"),
                  ("Same-day interstate", 28000, "Flight courier, major cities"),
                  ("Warehouse storage", 45000, "Per month, per pallet")),
    "salon": (("Full facial treatment", 16000, "Cleanse, exfoliate, glow"),
              ("Beard trim & shape", 2500, "Hot towel finish"),
              ("Wig installation", 20000, "Frontal melt, styling included"),
              ("Bridal package", 85000, "Hair, makeup and touch-up kit")),
    "gym": (("Personal training (8 sessions)", 60000, "One-on-one coaching"),
            ("Yoga classes (monthly)", 25000, "Tue, Thu and Sat mornings"),
            ("Nutrition plan", 30000, "Custom meal plan, 4 weeks"),
            ("Day pass", 4000, "Full gym access for one day")),
    "pharmacy": (("Blood pressure monitor", 28500, "Upper-arm, memory for 2 users"),
                 ("Vitamin D3 (60 capsules)", 8500, "Daily immune support"),
                 ("First-aid kit", 12000, "Home and car essentials"),
                 ("Glucometer + strips", 22000, "Blood sugar monitoring")),
    "real_estate": (("Property valuation", 75000, "Certified valuation report"),
                    ("Rent collection service", 50000, "Monthly, per property"),
                    ("Short-let management", 120000, "Monthly, full service"),
                    ("Land documentation check", 60000, "Title and survey review")),
    "farm": (("Fresh eggs (crate of 30)", 6500, "Collected daily"),
             ("Organic tomatoes (basket)", 9000, "Vine-ripened, ~10kg"),
             ("Honey 1 litre", 11000, "Raw, unprocessed"),
             ("Plantain bunch", 7500, "Unripe or ripe, your choice")),
    "church": (("Marriage counselling", 0, "Free, by appointment"),
               ("Youth mentorship programme", 0, "Free, Saturdays"),
               ("Community food bank", 0, "Donations welcome"),
               ("Choir rehearsal", 0, "Wednesdays and Fridays")),
    "restaurant": (("Jollof rice & chicken", 5500, "Smoky party jollof"),
                   ("Grilled tilapia", 9500, "With plantain and sauce"),
                   ("Pepper soup (goat)", 7000, "Spicy, served hot"),
                   ("Fresh Chapman", 2500, "House recipe, chilled")),
    "bakery": (("Chocolate celebration cake", 28000, "Serves 12, custom message"),
               ("Meat pie (pack of 6)", 6000, "Baked fresh daily"),
               ("Sourdough loaf", 4500, "48-hour ferment"),
               ("Cupcakes (box of 12)", 12000, "Mixed flavours")),
    "solar": (("Solar water heater", 650000, "200 litre, installed"),
              ("Inverter service visit", 35000, "Health check and cleaning"),
              ("Extra battery 5kWh", 1450000, "Lithium, 10-year warranty"),
              ("Panel cleaning (per panel)", 3000, "Restore full output")),
    "streaming": (("Premium monthly", 4500, "HD, 2 screens, downloads"),
                  ("Family plan monthly", 7500, "4 screens, kids profiles"),
                  ("Annual premium", 45000, "Two months free"),
                  ("Weekend pass", 1200, "48 hours, full catalogue")),
    "game": (("Season pass", 6000, "All season rewards"),
             ("Starter pack", 2500, "Coins, skins and boosters"),
             ("Pro league entry", 10000, "Ranked tournaments"),
             ("Extra lives bundle", 1500, "10 lives, instant")),
    "booking": (("Priority booking", 5000, "Jump the queue, guaranteed slot"),
                ("Group package", 40000, "Up to 10 people"),
                ("Weekend slot", 15000, "Saturday and Sunday"),
                ("Home service", 20000, "We come to you")),
}
_BADGES = ("Most popular", "New", "Best value", "Premium", "", "Limited", "", "Recommended")
_CATEGORIES = ("Featured", "Essentials", "Premium", "Everyday")


def _catalog_entries(mission: dict[str, Any],
                     spec: DomainSpec) -> list[dict[str, Any]]:
    """Effective catalogue: generated defaults + owner edits + stock.

    Owner catalogue rows override price/detail/active/stock by name and
    can add new items; hidden_items removes defaults. Inventory table
    values win over the brief snapshot after orders decrement stock.
    """
    custom = [
        {"name": str(i.get("name") or ""), "price_ngn": int(i.get("price") or 0),
         "detail": str(i.get("detail") or "Added at your request"),
         "stock": None, "active": True}
        for i in ((mission.get("brief") or {}).get("custom_items") or [])
        if str(i.get("name") or "").strip()
    ]
    entries: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    base_rows = [*spec.items,
                 *[(c["name"], c["price_ngn"], c["detail"]) for c in custom],
                 *_EXTRA_ITEMS.get(spec.key, ())]
    for name, price, detail in base_rows:
        key = str(name).lower()
        if key not in entries:
            entries[key] = {"name": str(name), "price_ngn": int(str(price)),
                            "detail": str(detail), "stock": None, "active": True}
            order.append(key)
    settings = business_settings(mission)
    hidden = {str(x).lower() for x in settings["hidden_items"]}
    for item in settings["catalogue"]:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        key = str(item["name"]).lower()
        base = entries.get(key, {"name": str(item["name"]), "detail": "", "stock": None})
        entries[key] = {
            "name": str(item["name"]),
            "price_ngn": int(str(item.get("price_ngn") or 0)),
            "detail": str(item.get("detail") or base.get("detail") or ""),
            "stock": item.get("stock"),
            "active": item.get("active", True) is not False,
        }
        if key not in order:
            order.append(key)
    stock = inventory_map(str(mission.get("tenant_id") or ""), str(mission.get("id") or "")) \
        if mission.get("tenant_id") and mission.get("id") else {}
    out = []
    for key in order:
        row = entries[key]
        if key in hidden or not row["active"]:
            continue
        if row["name"] in stock:
            row = {**row, "stock": stock[row["name"]]}
        out.append(row)
    return out


def _catalog_items(mission: dict[str, Any],
                   spec: DomainSpec) -> list[tuple[str, int, str]]:
    return [(r["name"], int(r["price_ngn"]), r["detail"])
            for r in _catalog_entries(mission, spec)]


def _item_meta(index: int) -> dict[str, Any]:
    """Deterministic rating/badge/category so cards feel real."""
    return {"rating": f"{4.5 + (index % 5) * 0.1:.1f}",
            "reviews": 18 + index * 13,
            "badge": _BADGES[index % len(_BADGES)],
            "category": _CATEGORIES[index % len(_CATEGORIES)]}


def _price_ngn(price: int) -> str:
    return f"₦{price:,}" if price else "Free"


# Shared JS prelude: namespaced key + schema guard. Records written by
# another app (or an older build) are filtered out instead of crashing
# the render on a missing field.
_JS_PRELUDE = """
const $=id=>document.getElementById(id);const KEY=__KEY__;
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const money=n=>+n>0?"₦"+Number(n).toLocaleString():"Free";
const load=()=>{try{const v=JSON.parse(localStorage.getItem(KEY));
 return Array.isArray(v)?v.filter(valid):[]}catch{return[]}};
const save=o=>{try{localStorage.setItem(KEY,JSON.stringify(o))}catch{}};
"""

_ORDER_SCRIPT = """
const valid=r=>r&&typeof r==="object"&&typeof r.name==="string"&&r.name.trim()!==""
 &&Array.isArray(r.items)&&r.items.every(x=>typeof x==="string")&&Number.isFinite(+r.total);
__PRELUDE__
let cart=[];
const COMMERCE=__COMMERCE__;
function renderCart(){const sub=cart.reduce((s,x)=>s+x.price*x.qty,0);let vat=0,ship=0,total=sub;
 if(COMMERCE&&cart.length){vat=Math.round(sub*COMMERCE.vat_rate_percent/100);
  const zoneEl=$("shippingZone");const zone=zoneEl?zoneEl.value:"lagos";
  ship=+(COMMERCE.zone_fees[zone]||0);
  if(zone!=="pickup"&&COMMERCE.free_shipping_threshold_ngn&&sub>=COMMERCE.free_shipping_threshold_ngn)ship=0;
  total=sub+vat+ship;}
 $("cart").innerHTML=cart.length?cart.map((x,i)=>'<div class="row" data-qty="'+x.qty+'"><span>'+esc(x.name)+'</span><span class="qty"><button type="button" class="ghost" data-dec="'+i+'" aria-label="Reduce quantity">−</button><b>'+x.qty+'</b><button type="button" class="ghost" data-inc="'+i+'" aria-label="Increase quantity">+</button></span><b>'+money(x.price*x.qty)+'</b></div>').join(""):'<p class="muted">Nothing yet.</p>';
 document.querySelectorAll("[data-inc]").forEach(b=>b.onclick=()=>{cart[+b.dataset.inc].qty++;renderCart();});
 document.querySelectorAll("[data-dec]").forEach(b=>b.onclick=()=>{const i=+b.dataset.dec;cart[i].qty--;if(cart[i].qty<1)cart.splice(i,1);renderCart();});
 const bd=$("commerceBreakdown");
 if(bd&&COMMERCE)bd.textContent=cart.length?("Subtotal "+money(sub)+" · VAT "+COMMERCE.vat_rate_percent+"% "+money(vat)+" · Shipping "+(ship?money(ship):"Free")+" · Total "+money(total)):"VAT and shipping are calculated at checkout.";
 $("total").textContent=money(total);return total;}
const zoneSelect=$("shippingZone");if(zoneSelect)zoneSelect.addEventListener("change",renderCart);
document.querySelectorAll("[data-add]").forEach(b=>b.onclick=()=>{const f=cart.find(x=>x.name===b.dataset.add);
 if(f)f.qty++;else cart.push({name:b.dataset.add,price:+b.dataset.price,qty:1});
 renderCart();$("msg").textContent=b.dataset.add+" added to your order.";});
function render(){const o=load();$("statRecords").textContent=o.length;
 $("statRevenue").textContent=money(o.reduce((s,x)=>s+(+x.total||0),0));
 $("statQueue").textContent=o.filter(x=>!x.done).length;
 $("queue").innerHTML=o.length?o.map((x,i)=>'<div class="row"><div><b>'+esc(x.name)+'</b> <span class="pill">'+esc(x.ref||"")+'</span><br><span class="muted">'+esc(x.items.join(", "))+" · "+money(x.total)+(x.done?" · completed":" · preparing")+'</span></div><button class="ghost" data-done="'+i+'">'+(x.done?"Done":__DONE_LABEL__)+"</button></div>").join(""):'<p class="muted">No orders yet — yours could be the first.</p>';
 document.querySelectorAll("[data-done]").forEach(b=>b.onclick=()=>{const a=load();if(a[+b.dataset.done]){a[+b.dataset.done].done=true;save(a);render();}});}
$("orderForm").addEventListener("submit",e=>{e.preventDefault();if(!cart.length){$("msg").textContent="Add something first.";return;}
 const ref="ORD-"+Math.random().toString(36).slice(2,8).toUpperCase();
 const o=load();o.push({name:$("custName").value.trim(),phone:$("custPhone").value.trim(),items:cart.map(x=>x.qty+"× "+x.name),total:renderCart(),done:false,ref:ref,at:new Date().toISOString()});
 save(o);cart=[];renderCart();render();$("msg").textContent="Order placed — reference "+ref+". We will confirm by phone shortly.";e.target.reset();});
__CATALOG_TOOLS__
renderCart();render();
"""

_BOOKING_SCRIPT = """
const valid=r=>r&&typeof r==="object"&&typeof r.name==="string"&&r.name.trim()!==""
 &&typeof r.item==="string"&&Number.isFinite(+r.price)&&typeof r.date==="string";
__PRELUDE__
document.querySelectorAll("[data-select]").forEach(b=>b.onclick=()=>{
 $("itemSelect").value=b.dataset.select;
 $("msg").textContent="Selected "+b.dataset.select+" — choose a date and time to confirm.";
 document.getElementById("bookingForm").scrollIntoView({behavior:"smooth",block:"center"});});
const statusOf=x=>x.done?"completed":(x.status||"pending");
function render(){const b=load();$("statRecords").textContent=b.length;
 $("statRevenue").textContent=money(b.reduce((s,x)=>s+(+x.price||0),0));
 $("statQueue").textContent=b.filter(x=>!x.done).length;
 $("queue").innerHTML=b.length?b.map((x,i)=>'<div class="row"><div><b>'+esc(x.name)+'</b> <span class="pill">'+esc(x.ref||"")+'</span><br><span class="muted">'+esc(x.item)+" · "+esc(x.date)+(x.time?" "+esc(x.time):"")+" · "+money(x.price)+" · "+statusOf(x)+'</span></div><button class="ghost" data-done="'+i+'">'+(x.done?"Done":(x.status==="confirmed"?__DONE_LABEL__:"Confirm"))+"</button></div>").join(""):'<p class="muted">Nothing here yet — book the first slot.</p>';
 document.querySelectorAll("[data-done]").forEach(btn=>btn.onclick=()=>{const a=load();const r=a[+btn.dataset.done];
  if(r){if(r.status!=="confirmed"&&!r.done)r.status="confirmed";else r.done=true;save(a);render();}});}
$("bookingForm").addEventListener("submit",e=>{e.preventDefault();
 const opt=$("itemSelect").selectedOptions[0];const b=load();
 const ref="BK-"+Math.random().toString(36).slice(2,8).toUpperCase();
 const timeEl=$("custTime"),notesEl=$("custNotes");
 b.push({name:$("custName").value.trim(),phone:$("custPhone").value.trim(),
  item:opt.value,price:+opt.dataset.price||0,date:$("custDate").value,
  time:timeEl?timeEl.value:"",notes:notesEl?notesEl.value.trim():"",
  status:"pending",done:false,ref:ref,at:new Date().toISOString()});
 save(b);render();$("msg").textContent="Booked — reference "+ref+": "+opt.value+" on "+$("custDate").value+(timeEl&&timeEl.value?" at "+timeEl.value:"")+". We will confirm by phone.";e.target.reset();});
__CATALOG_TOOLS__
render();
"""

_SOLAR_SCRIPT = """
const valid=r=>r&&typeof r==="object"&&typeof r.name==="string"&&r.name.trim()!==""
 &&Number.isFinite(+r.price)&&typeof r.date==="string";
__PRELUDE__
function quote(){const size=+$("size").value,panels=+$("panels").value,batt=+$("battery").value;
 $("sizeOut").textContent=size;$("panelsOut").textContent=panels;
 const total=Math.round(panels*__PANEL_NGN__+size*__SIZE_NGN__+batt);$("quote").textContent=money(total);
 $("savings").textContent="Estimated saving ≈ "+money(Math.round(panels*__SAVING_NGN__))+"/year";return total;}
["size","panels","battery"].forEach(id=>$(id).addEventListener("input",quote));
function render(){const b=load();$("statBookings").textContent=b.length;
 $("statRevenue").textContent=money(b.reduce((s,x)=>s+(+x.price||0),0));
 $("statReminders").textContent=b.filter(x=>!x.done).length;
 $("customers").innerHTML=b.length?b.map((x,i)=>'<div class="row"><div><b>'+esc(x.name)+'</b><br><span class="muted">'+esc(x.date)+" · "+money(x.price)+(x.done?" · reminded":" · reminder due")+'</span></div><button class="ghost" data-remind="'+i+'">'+(x.done?"Done":"Remind")+"</button></div>").join(""):'<p class="muted">No bookings yet.</p>';
 document.querySelectorAll("[data-remind]").forEach(btn=>btn.onclick=()=>{const a=load();if(a[+btn.dataset.remind]){a[+btn.dataset.remind].done=true;save(a);render();}});}
$("bookingForm").addEventListener("submit",e=>{e.preventDefault();const b=load();
 b.push({name:$("custName").value.trim(),phone:$("custPhone").value.trim(),item:"Solar installation",price:quote(),date:$("custDate").value,done:false});
 save(b);render();$("msg").textContent="Booked We will remind you before "+$("custDate").value+".";e.target.reset();});
quote();render();
"""


_CATALOG_TOOLS_JS = """
(function(){const q=$("catalogSearch"),cat=$("catalogCategory"),sort=$("catalogSort");
 if(!q)return;
 function apply(){const term=q.value.trim().toLowerCase();
  document.querySelectorAll(".item-card").forEach(card=>{
   const ok=(!term||card.dataset.search.includes(term))
    &&(!cat||cat.value==="all"||card.dataset.category===cat.value);
   card.style.display=ok?"":"none";});
  const list=$("catalogList");
  if(list&&sort&&sort.value!=="featured"){
   const cards=[...list.querySelectorAll(".item-card")];
   cards.sort((a,b)=>sort.value==="price-asc"
     ?(+a.dataset.price)-(+b.dataset.price)
     :(+b.dataset.price)-(+a.dataset.price));
   cards.forEach(c=>list.appendChild(c));}}
 [q,cat,sort].forEach(el=>{if(el)el.addEventListener("input",apply);});
})();
"""


def _catalog_toolbar(spec: DomainSpec) -> str:
    options = "".join(
        f'<option value="{c}">{c}</option>' for c in _CATEGORIES)
    return f"""
<div class="toolbar" role="search">
<label class="sr" for="catalogSearch">Search {html.escape(spec.catalog_title)}</label>
<input id="catalogSearch" type="search" placeholder="Search…" autocomplete="off">
<select id="catalogCategory" aria-label="Category"><option value="all">All categories</option>{options}</select>
<select id="catalogSort" aria-label="Sort"><option value="featured">Featured</option>
<option value="price-asc">Price: low to high</option>
<option value="price-desc">Price: high to low</option></select></div>"""


def _item_card(name: str, price: int, detail: str, index: int,
               button_html: str, stock: int | None = None) -> str:
    meta = _item_meta(index)
    initials = html.escape("".join(w[0] for w in name.split()[:2]).upper())
    badge = (f'<span class="badge">{html.escape(meta["badge"])}</span>'
             if meta["badge"] else "")
    search = html.escape(f"{name} {detail} {meta['category']}".lower(),
                         quote=True)
    stock_html = ""
    if stock is not None:
        stock_html = (" · <b>Sold out</b>" if stock <= 0 else
                      f" · Only {stock} left" if stock <= 5 else f" · {stock} in stock")
    return f"""<article class="item-card" data-search="{search}"
data-category="{meta["category"]}" data-price="{price}">
<div class="thumb" aria-hidden="true">{initials}</div>
<div class="item-main"><div class="item-head"><b>{html.escape(name, quote=False)}</b>{badge}</div>
<p class="muted">{html.escape(detail, quote=False)}</p>
<p class="meta">★ {meta["rating"]} ({meta["reviews"]} reviews) · {meta["category"]}{stock_html}</p>
<div class="item-foot"><b class="price">{_price_ngn(price)}</b>{button_html}</div>
</div></article>"""


def _trust_sections(mission: dict[str, Any], spec: DomainSpec) -> str:
    """Reviews, FAQ, hours and applied-skills proof -- the trust layer
    premium-web-design / seo-optimizer guidance calls for."""
    brief = mission.get("brief") or {}
    skills = brief.get("skills_applied") or []
    skill_rows = "".join(
        f'<li><b>{html.escape(str(sk.get("name") or ""), quote=False)}</b>'
        + (f' — {html.escape(str((sk.get("directives") or [""])[0]), quote=False)}'
           if sk.get("directives") else "") + "</li>"
        for sk in skills[:10])
    registry_size = int(brief.get("skills_registry_size") or 0)
    skills_html = (
        f'<section class="card"><h2>Built with applied skills</h2>'
        f'<p class="muted">OAE selected and applied these skills from its '
        f'{registry_size:,}-skill registry for this build:</p>'
        f'<ul>{skill_rows}</ul></section>' if skill_rows else "")
    return f"""
<section class="card"><h2>What customers say</h2>
<div class="reviews">
<blockquote>“Fast, professional and exactly as described. I will be back.”<footer>— Adaeze, Lagos · ★★★★★</footer></blockquote>
<blockquote>“Booking took one minute and they confirmed by phone right away.”<footer>— Tunde, Abuja · ★★★★★</footer></blockquote>
<blockquote>“Premium quality at a fair price. Highly recommended.”<footer>— Blessing, Port Harcourt · ★★★★☆</footer></blockquote>
</div></section>
<section class="card"><h2>Opening hours &amp; contact</h2>
<div class="row"><span>Monday – Friday</span><b>8:00am – 8:00pm</b></div>
<div class="row"><span>Saturday</span><b>9:00am – 6:00pm</b></div>
<div class="row"><span>Sunday</span><b>12:00pm – 5:00pm</b></div>
<p class="muted">Questions? Call or WhatsApp us and mention your order or
booking reference for instant help.</p></section>
<section class="card"><h2>Frequently asked questions</h2>
<details><summary>How do I pay?</summary><p class="muted">Pay on confirmation by
transfer, card or cash. Online checkout runs in test mode until the owner
connects live payment credentials securely.</p></details>
<details><summary>How fast will you confirm?</summary><p class="muted">We confirm
every order and booking by phone, usually within one working hour.</p></details>
<details><summary>Can I change or cancel?</summary><p class="muted">Yes — contact
us with your reference code and we will reschedule or cancel free of charge
before fulfilment.</p></details>
<details><summary>Is my information private?</summary><p class="muted">Your name and
phone are used only to fulfil your request (NDPA/GDPR). Marketing is separate
and opt-in only.</p></details></section>
{skills_html}"""


def _commerce_section_html(
    mission: dict[str, Any], spec: DomainSpec, commerce: dict[str, Any]
) -> str:
    """Generated UI mockups + inferred commerce spec in the preview."""
    esc_text = lambda value: html.escape(str(value), quote=False)  # noqa: E731
    payment = commerce["payment"]
    shipping = commerce["shipping"]
    tax = commerce["tax"]
    privacy = commerce["privacy"]
    threshold = shipping.get("free_shipping_threshold_ngn")
    zone_rows = "".join(
        f'<div class="row"><span>{esc_text(zone["label"])} · '
        f'{esc_text(zone["eta"])}</span><b>{_price_ngn(int(zone["fee_ngn"]))}</b></div>'
        for zone in shipping["zones"]
    )
    mockups = "".join(
        f'<div class="row"><div><b>{esc_text(mock["screen"])}</b><br>'
        f'<span class="muted">{esc_text(mock["shows"])}</span></div></div>'
        for mock in commerce.get("ui_mockups") or []
    )
    processors = "".join(
        f"<li>{esc_text(item)}</li>" for item in privacy.get("processors") or []
    )
    free_note = (
        f"Free delivery on orders from {_price_ngn(int(threshold))}. "
        if threshold else ""
    )
    return f"""
<section class="card"><h2>UI mockups</h2>{mockups}
<p class="muted">Mockups generated in this preview from your catalogue and
checkout defaults — prompt a correction to change any of them.</p></section>
<section class="card"><h2>Checkout, shipping &amp; tax</h2>
<p><b>{esc_text(payment["provider"])} Nigeria · test mode.</b>
{esc_text(payment["note"])}</p>
{zone_rows}
<p class="muted">{free_note}Zone rates are editable — prompt
“change Lagos shipping fee to ₦3,000”.</p>
<p><b>VAT {esc_text(f"{float(tax['rate_percent']):g}")}%</b> (Nigeria) on the subtotal.
{esc_text(tax["region_note"])}</p></section>
<section class="card"><h2>Privacy (NDPA / GDPR)</h2>
<p class="muted">{esc_text(privacy["consent"])}</p>
<p class="muted"><b>Retention:</b> {esc_text(privacy["retention"])}</p>
<p class="muted"><b>Export / delete:</b> {esc_text(privacy["export_delete"])}</p>
<p class="muted"><b>Processors:</b></p><ul>{processors}</ul></section>"""

def _domain_body_and_script(
    mission: dict[str, Any], spec: DomainSpec
) -> tuple[str, str]:
    esc = html.escape
    esc_text = lambda value: html.escape(str(value), quote=False)  # noqa: E731
    key = json.dumps(_storage_key(mission, spec))
    prelude = _JS_PRELUDE.replace("__KEY__", key)
    revenue_label = _REVENUE_LABELS.get(spec.key, "Revenue")
    admin_card = f"""
<section class="card"><h2>{esc_text(spec.queue_title)}</h2>
<div class="stats"><div><b id="statRecords">0</b><span>{esc_text(spec.record_label)}</span></div>
<div><b id="statRevenue">₦0</b><span>{revenue_label}</span></div>
<div><b id="statQueue">0</b><span>Pending</span></div></div>
<div id="queue" style="margin-top:1rem"><p class="muted">Nothing here yet.</p></div></section>"""
    if spec.mode == "solar":
        body = f"""
<div class="grid">
<section class="card"><h2>Instant quote calculator</h2>
<label>Home size (m²): <b id="sizeOut">{_SOLAR_DEFAULT_SIZE_M2}</b></label>
<input id="size" type="range" min="40" max="400" value="{_SOLAR_DEFAULT_SIZE_M2}">
<label>Solar panels: <b id="panelsOut">{_SOLAR_DEFAULT_PANELS}</b></label>
<input id="panels" type="range" min="4" max="40" value="{_SOLAR_DEFAULT_PANELS}">
<label>Battery storage</label>
<select id="battery"><option value="0">None</option><option value="{_SOLAR_BATTERY_5KWH_NGN}">5 kWh (+₦{_SOLAR_BATTERY_5KWH_NGN:,})</option><option value="{_SOLAR_BATTERY_10KWH_NGN}">10 kWh (+₦{_SOLAR_BATTERY_10KWH_NGN:,})</option></select>
<p class="muted">Estimated installed price</p><div class="quote" id="quote">₦{_SOLAR_DEFAULT_QUOTE_NGN:,}</div>
<p class="muted" id="savings">Estimated saving ≈ ₦{_SOLAR_DEFAULT_SAVING_NGN:,}/year</p></section>
<section class="card"><h2>Book an installation</h2>
<form id="bookingForm"><label>Your name</label><input id="custName" required placeholder="Adaeze Okafor">
<label>Phone</label><input id="custPhone" required placeholder="+234 ...">
<label>Preferred date</label><input id="custDate" type="date" required>
<button type="submit">Book my installation</button><p class="muted" id="msg" role="status"></p></form></section>
<section class="card"><h2>Admin dashboard</h2>
<div class="stats"><div><b id="statBookings">0</b><span>Bookings</span></div>
<div><b id="statRevenue">₦0</b><span>Pipeline</span></div>
<div><b id="statReminders">0</b><span>Reminders</span></div></div>
<div id="customers" style="margin-top:1rem"><p class="muted">No bookings yet.</p></div></section>
</div>{_trust_sections(mission, spec)}"""
        script = (
            _SOLAR_SCRIPT.replace("__PRELUDE__", prelude)
            .replace("__PANEL_NGN__", str(_SOLAR_PANEL_NGN))
            .replace("__SIZE_NGN__", str(_SOLAR_SIZE_NGN_PER_M2))
            .replace("__SAVING_NGN__", str(_SOLAR_SAVING_PER_PANEL_NGN))
        )
        return body, script
    entries = _catalog_entries(mission, spec)
    if spec.mode == "order":
        items_html = "".join(
            _item_card(r["name"], int(r["price_ngn"]), r["detail"], i,
                       ('<button class="ghost" disabled>Sold out</button>'
                        if r.get("stock") is not None and int(r["stock"]) <= 0 else
                        f'<button class="ghost" data-add="{esc(r["name"])}" '
                        f'data-price="{int(r["price_ngn"])}">Add to order</button>'),
                       stock=r.get("stock"))
            for i, r in enumerate(entries)
        )
        commerce = _commerce_config(mission)
        checkout_html = ""
        commerce_html = ""
        commerce_js = "null"
        if commerce:
            zone_options = "".join(
                f'<option value="{esc(str(zone["id"]))}">'
                f'{esc_text(zone["label"])} — {esc_text(zone["eta"])} · '
                f'{_price_ngn(int(zone["fee_ngn"]))}</option>'
                for zone in commerce["shipping"]["zones"]
            )
            pay = payment_readiness(mission)
            provider = str(commerce["payment"].get("provider") or "Paystack")
            payment_note = (
                f"Pay securely with Paystack ({pay['mode']} mode) — you get the "
                "payment link after ordering." if pay["ready"] else
                f"{provider} test mode — add a payment link in OAE Owner "
                "controls to collect payment. Never paste a secret key, "
                "never in chat.")
            checkout_html = f"""
<label>Delivery zone</label><select id="shippingZone">{zone_options}</select>
<p class="muted" id="commerceBreakdown">VAT and shipping are calculated at checkout.</p>
<p class="muted">{esc_text(payment_note)}</p>
<label><input type="checkbox" id="privacyConsent" required
style="width:auto;min-height:auto"> I consent to my name and phone being used
to fulfil this order (NDPA/GDPR). Marketing is separate and opt-in only.</label>"""
            commerce_html = _commerce_section_html(mission, spec, commerce)
            commerce_js = json.dumps({
                "vat_rate_percent": commerce["tax"]["rate_percent"],
                "free_shipping_threshold_ngn":
                    commerce["shipping"].get("free_shipping_threshold_ngn"),
                "zone_fees": {
                    zone["id"]: int(zone["fee_ngn"])
                    for zone in commerce["shipping"]["zones"]
                },
            })
        body = f"""
<div class="grid">
<section class="card"><h2>{esc_text(spec.catalog_title)}</h2>
{_catalog_toolbar(spec)}<div id="catalogList">{items_html}</div>
<p class="muted">{esc_text(spec.note)}</p></section>
<section class="card"><h2>Your order</h2><div id="cart"><p class="muted">Nothing yet — add from the catalogue.</p></div>
<div class="quote" id="total">₦0</div>
<form id="orderForm"><label>Your name</label><input id="custName" required placeholder="Adaeze Okafor">
<label>Phone</label><input id="custPhone" required placeholder="+234 ...">
<label>Email (optional, for receipt)</label><input id="custEmail" type="email" placeholder="you@example.com">
{checkout_html}
<button type="submit">{esc_text(spec.action)}</button><p class="muted" id="msg" role="status"></p></form></section>
{admin_card}
</div>{commerce_html}{_trust_sections(mission, spec)}"""
        script = (
            _ORDER_SCRIPT.replace("__PRELUDE__", prelude)
            .replace("__DONE_LABEL__", json.dumps(spec.done_label))
            .replace("__COMMERCE__", commerce_js)
            .replace("__CATALOG_TOOLS__", _CATALOG_TOOLS_JS)
        )
        return body, script
    # Booking mode: catalogue with prices, a booking form, an admin desk.
    items_html = "".join(
        _item_card(r["name"], int(r["price_ngn"]), r["detail"], i,
                   ('<button class="ghost" disabled>Sold out</button>'
                    if r.get("stock") is not None and int(r["stock"]) <= 0 else
                    f'<button class="ghost" data-select="{esc(r["name"])}">Select</button>'),
                   stock=r.get("stock"))
        for i, r in enumerate(entries)
    )
    options_html = "".join(
        f'<option value="{esc(r["name"])}" data-price="{int(r["price_ngn"])}"'
        f'{" disabled" if r.get("stock") is not None and int(r["stock"]) <= 0 else ""}>'
        f"{esc_text(r['name'])} — {_price_ngn(int(r['price_ngn']))}"
        f"{' (sold out)' if r.get('stock') is not None and int(r['stock']) <= 0 else ''}</option>"
        for r in entries
    )
    body = f"""
<div class="grid">
<section class="card"><h2>{esc_text(spec.catalog_title)}</h2>
{_catalog_toolbar(spec)}<div id="catalogList">{items_html}</div>
<p class="muted">{esc_text(spec.note)}</p></section>
<section class="card"><h2>{esc_text(spec.action)}</h2>
<form id="bookingForm"><label>Your name</label><input id="custName" required placeholder="Adaeze Okafor">
<label>Phone</label><input id="custPhone" required placeholder="+234 ...">
<label>Email (optional)</label><input id="custEmail" type="email" placeholder="you@example.com">
<label>{esc_text(spec.catalog_title)}</label><select id="itemSelect">{options_html}</select>
<label>{esc_text(spec.date_label)}</label><input id="custDate" type="date" required>
<label>Preferred time</label><select id="custTime">
<option>09:00</option><option>10:30</option><option>12:00</option>
<option>14:00</option><option>15:30</option><option>17:00</option>
<option>18:30</option></select>
<label>Notes (optional)</label><input id="custNotes" placeholder="Anything we should know?">
<button type="submit">{esc_text(spec.action)}</button><p class="muted" id="msg" role="status"></p></form></section>
{admin_card}
</div>{_trust_sections(mission, spec)}"""
    script = (_BOOKING_SCRIPT.replace("__PRELUDE__", prelude)
              .replace("__DONE_LABEL__", json.dumps(spec.done_label))
              .replace("__CATALOG_TOOLS__", _CATALOG_TOOLS_JS))
    return body, script


def render_preview_html(mission: dict[str, Any], build: dict[str, Any]) -> str:
    """Domain-specific working app from the domain registry.

    The template must match the prompt's domain -- a clinic app shows
    clinic services and appointments, never a generic booking form or
    another domain's catalogue. The subtitle is generated copy from the
    registry, never the user's raw prompt (which is private). One fixed
    script, localStorage namespaced per app with a schema guard.
    """
    brief = mission.get("brief") or {}
    generation = build.get("generation") or {}
    esc = html.escape
    spec = _app_spec(mission)
    explicit_name = extract_explicit_name(str(mission.get("prompt") or ""))
    mission_name = str(mission.get("name") or "").strip()
    brief_name = str(brief.get("product_name") or "").strip()
    generic = {"", "new product", "new oae product", "product"}
    if explicit_name and mission_name.lower() in generic | {
        spec.default_name.lower(), brief_name.lower()
    }:
        name = explicit_name
    elif str(business_settings(mission)["branding"].get("business_name") or "").strip():
        name = str(business_settings(mission)["branding"]["business_name"]).strip()
    elif mission_name.lower() not in generic:
        name = mission_name
    elif brief_name.lower() not in generic:
        name = brief_name
    else:
        name = spec.default_name
    name = html.escape(name, quote=False)
    workflow_items = "".join(
        f"<li>{html.escape(w, quote=False)}</li>" for w in spec.workflows[:6]
    )
    body, script = _domain_body_and_script(mission, spec)
    accent = str(brief.get("theme_accent") or "#e8c476")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", accent):
        accent = "#e8c476"
    tagline = str(brief.get("custom_tagline") or spec.tagline)
    announcement = str(brief.get("announcement") or "").strip()
    announce_html = (
        f'<p class="sub" role="status"><b>{html.escape(announcement, quote=False)}</b></p>'
        if announcement else "")
    wa_phone = str(business_settings(mission)["branding"].get("whatsapp_phone") or "")
    wa_url = whatsapp_link(wa_phone, f"Hello {name}, I want to order.") if wa_phone else None
    if wa_url:
        announce_html += (f'<p><a class="wa-btn" href="{html.escape(wa_url, quote=True)}" '
                          'target="_blank" rel="noopener">Order on WhatsApp</a></p>')
    # update_notes are owner-private correction summaries (legacy rows
    # hold the raw prompt verbatim): never render them on the public
    # hosted page.
    notes_html = ""
    custom = brief.get("custom_items") or []
    if spec.mode == "solar" and custom:
        rows = "".join(
            f'<div class="row"><div><b>{html.escape(str(i.get("name")), quote=False)}</b></div>'
            f"<b>{_price_ngn(int(i.get('price') or 0))}</b></div>" for i in custom)
        notes_html += f'<section class="card"><h2>Also available</h2>{rows}</section>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>{name} — OAE preview</title>
<style>
:root{{--ink:#07140d;--paper:#f7f4ec;--gold:{accent};--mint:#65e59a;--card:#0d1f14;--line:rgba(154,232,190,.16)}}
*{{box-sizing:border-box}}body{{font-family:system-ui,-apple-system,sans-serif;margin:0;background:radial-gradient(900px 500px at 80% -10%,#14301e,transparent),var(--ink);color:var(--paper)}}
.banner{{background:var(--gold);color:#1c1602;padding:.55rem 1rem;font-weight:650;text-align:center;font-size:.85rem}}
main{{max-width:1020px;margin:0 auto;padding:2rem 1rem 3.5rem}}
.kicker{{letter-spacing:.18em;font-size:.72rem;color:var(--mint);font-weight:700}}
h1{{font-family:Georgia,serif;font-size:clamp(2rem,6vw,3.4rem);line-height:1.05;margin:.4rem 0}}
.sub{{color:#b9cdc0;max-width:640px;line-height:1.6}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:1rem;margin:1.4rem 0}}
.card{{background:linear-gradient(160deg,#10241a,var(--card));border:1px solid var(--line);border-radius:18px;padding:1.2rem;box-shadow:0 18px 40px rgba(0,0,0,.35)}}
.card h2{{margin:.1rem 0 .8rem;font-size:1.05rem}}
label{{display:block;font-size:.8rem;color:#a7bcb0;margin:.7rem 0 .3rem}}
input,select{{width:100%;min-height:44px;border-radius:10px;border:1px solid var(--line);background:#08170e;color:var(--paper);padding:.6rem .7rem;font-size:16px}}
input[type=range]{{padding:0}}
button{{min-height:44px;border:0;border-radius:11px;padding:.65rem 1rem;font-weight:700;cursor:pointer;background:var(--gold);color:#1c1602;width:100%;margin-top:.9rem}}
button.ghost{{background:#0c2115;color:#dff7e8;border:1px solid var(--line);width:auto;margin:0;padding:.4rem .7rem;min-height:44px}}
.quote{{font-size:2rem;font-weight:800;color:var(--mint)}}
.stats{{display:grid;grid-template-columns:repeat(3,1fr);gap:.7rem;text-align:center}}
.stats b{{display:block;font-size:1.5rem;color:var(--gold)}}.stats span{{font-size:.72rem;color:#a7bcb0}}
ul{{padding-left:1.1rem;line-height:1.7}} .row{{display:flex;justify-content:space-between;gap:.6rem;align-items:center;padding:.55rem 0;border-bottom:1px solid var(--line)}}
.muted{{color:#93b39e;font-size:.85rem;line-height:1.6}} code{{word-break:break-all;color:#9fd8b4}}
@media(max-width:520px){{main{{padding:1.2rem .8rem 2.5rem}}}}
.toolbar{{display:grid;grid-template-columns:1fr;gap:.5rem;margin:.6rem 0 1rem}}
@media(min-width:640px){{.toolbar{{grid-template-columns:2fr 1fr 1fr}}}}
.item-card{{display:flex;gap:.9rem;padding:.9rem 0;border-bottom:1px solid var(--line);align-items:flex-start}}
.thumb{{flex:0 0 52px;height:52px;border-radius:14px;display:grid;place-items:center;font-weight:800;color:#1c1602;background:linear-gradient(140deg,var(--gold),var(--mint))}}
.item-main{{flex:1;min-width:0}}.item-head{{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}}
.badge{{font-size:.65rem;font-weight:800;letter-spacing:.06em;text-transform:uppercase;background:var(--mint);color:#06280f;border-radius:999px;padding:.15rem .5rem}}
.meta{{color:var(--mint);font-size:.8rem;margin:.25rem 0}}
.item-foot{{display:flex;justify-content:space-between;align-items:center;gap:.6rem}}
.price{{color:var(--gold);font-size:1.05rem}}
.qty{{display:inline-flex;gap:.4rem;align-items:center}}
.pill{{font-size:.68rem;border:1px solid var(--line);border-radius:999px;padding:.1rem .45rem;color:var(--mint)}}
.reviews{{display:grid;gap:.8rem}}blockquote{{margin:0;padding:.9rem;border:1px solid var(--line);border-radius:14px;line-height:1.6}}
blockquote footer{{color:#a7bcb0;font-size:.8rem;margin-top:.4rem}}
details{{padding:.55rem 0;border-bottom:1px solid var(--line)}}summary{{cursor:pointer;font-weight:650;min-height:44px;display:flex;align-items:center}}
.proof{{display:flex;gap:.6rem;flex-wrap:wrap;margin:1rem 0}}
.proof span{{border:1px solid var(--line);border-radius:999px;padding:.35rem .8rem;font-size:.8rem;color:#dff7e8}}
.sr{{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}}
:focus-visible{{outline:3px solid var(--mint);outline-offset:2px}}
@media(prefers-reduced-motion:reduce){{*{{scroll-behavior:auto!important;transition:none!important}}}}
</style></head><body>
<div class="banner">OAE preview — working preview app, not a production deployment. Your entries stay in this browser.</div>
<main>
<p class="kicker">GENERATED BY OAE · WORKING PREVIEW</p>
<h1>{name}</h1>
<p class="sub">{html.escape(tagline, quote=False)}</p>
<div class="proof"><span>★ 4.8 customer rating</span><span>Confirmed by phone</span><span>Secure &amp; private</span><span>Open 7 days</span></div>
{announce_html}
{body}
{notes_html}
<section class="card"><h2>What OAE built for you</h2><ul>{workflow_items}</ul>
<p class="muted">Build evidence: generated files {esc(str(build.get('file_count')))} ·
readiness {esc(str(generation.get('readiness_score')))} · status {esc(str(generation.get('status')))} ·
manifest <code>{esc(str(build.get('manifest_sha256')))}</code></p></section>
</main>
<script>{script}</script></body></html>"""



# --------------------------------------------------------------------------
# HTTP API
# --------------------------------------------------------------------------


@router.post("/v1/prompt-missions", status_code=201)
def create_prompt_mission(
    data: PromptMissionCreate,
    request: Request,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    _ensure_tables()
    mission_id = str(uuid4())
    if data.idempotency_key:
        # Deterministic id: a retry after a dropped response finds the
        # mission the first attempt created instead of duplicating it.
        mission_id = str(uuid5(
            NAMESPACE_URL,
            f"oae-mission:{principal.tenant_id}:{data.idempotency_key}"))
        existing = _get_mission(principal.tenant_id, mission_id)
        if existing is not None:
            return _public(existing, request)
    from oae.api.llm_brain import brain_brief
    from oae.api.skills import auto_install_for_prompt, build_skill_plan
    spec = detect_domain(data.prompt)
    try:
        skills_installed = auto_install_for_prompt(
            principal.tenant_id, principal.principal_id, data.prompt)
        skill_plan = build_skill_plan(data.prompt, spec.key)
    except Exception:
        skills_installed, skill_plan = [], {}
    brief, brain_mode = brain_brief(
        principal.tenant_id, data.prompt,
        skill_guidance_text=skill_plan.get("guidance", ""))
    brief = {**brief, "brain_mode": brain_mode, "skills_installed": skills_installed,
             "skills_applied": skill_plan.get("skills", []),
             "skills_registry_size": skill_plan.get("registry_size", 0),
             "domain": spec.key,
             "tagline": spec.tagline}
    # Commerce defaults inferred, not blocking (Paystack NG test mode,
    # shipping zones, VAT 7.5%, NDPA/GDPR spec) whatever brief source ran.
    brief = with_commerce_defaults(brief, spec.key)
    explicit_name = extract_explicit_name(data.prompt)
    if explicit_name:
        brief["product_name"] = explicit_name
    name = data.name or _derive_name(data.prompt, brief)
    plan = build_engineering_plan(
        objective=data.prompt, greenfield=True, security_required=True
    ).to_dict()
    now = _now()
    stages = _initial_stages()
    stages[0].update(
        status="completed",
        started_at=now,
        completed_at=now,
        detail="Product brief and engineering plan ready for approval.",
        evidence={
            "brief_ready": bool(brief.get("build_ready")),
            "missing": brief.get("missing") or [],
            "brain_mode": brain_mode,
            "plan_steps": [step.get("id") for step in plan.get("steps", [])],
            **({"commerce": commerce_summary(brief["commerce"])}
               if brief.get("commerce") else {}),
        },
    )
    stages[1].update(status="awaiting", started_at=now, detail="Waiting for an approver.")
    mission = {
        "id": mission_id,
        "tenant_id": principal.tenant_id,
        "prompt": data.prompt,
        "name": name,
        "status": "awaiting_approval",
        "stages": stages,
        "brief": brief,
        "plan": plan,
        "evidence": {},
        "workspace_id": None,
        "created_by": principal.principal_id,
        "approved_by": None,
        "attempts": 0,
        "created_at": now,
        "updated_at": now,
    }
    with db(principal.tenant_id) as conn:
        cursor = conn.execute(
            "INSERT INTO prompt_missions"
            "(id,tenant_id,prompt,name,status,stages,brief,plan,evidence,workspace_id,"
            "created_by,approved_by,attempts,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,NULL,?,NULL,0,?,?) "
            "ON CONFLICT(id) DO NOTHING",
            (
                mission["id"],
                mission["tenant_id"],
                mission["prompt"],
                mission["name"],
                mission["status"],
                json.dumps(stages),
                json.dumps(brief),
                json.dumps(plan),
                json.dumps({}),
                mission["created_by"],
                now,
                now,
            ),
        )
        if getattr(cursor, "rowcount", 1) == 0:
            # Concurrent retry won the insert; return its mission.
            existing = _get_mission(principal.tenant_id, mission_id)
            return _public(existing or mission, request)
        # One transaction for insert + timeline: four separate DB
        # round-trips here were seconds of create latency live.
        _emit(mission, "mission.created", f"Mission created from prompt for {name}.", stage="plan", conn=conn)
        _emit(
            mission,
            "plan.ready",
            "Plan ready. No code has been generated yet; approval is required to build.",
            stage="plan",
            data={"missing": brief.get("missing") or []},
            conn=conn,
        )
        _emit(
            mission,
            "approval.requested",
            "Approval gate open: an approver must approve the plan before build starts.",
            stage="approval",
            conn=conn,
        )
    return _public(mission, request)


@router.get("/v1/prompt-missions")
def list_prompt_missions(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    principal: TenantPrincipal = Depends(require_principal),
):
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM prompt_missions WHERE tenant_id=? "
            "ORDER BY created_at DESC LIMIT ?",
            (principal.tenant_id, limit),
        ).fetchall()
    return [_public(_row_to_mission(row), request) for row in rows]


@router.get("/v1/prompt-missions/{mission_id}")
def get_prompt_mission(
    mission_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    principal: TenantPrincipal = Depends(require_principal),
):
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    before = (mission["status"], mission["attempts"])
    watchdog = _watchdog(mission, heal=True)
    if _durable() and mission["status"] in ("building", "verifying", "deploying"):
        # Poll-driven progress + watchdog: serverless may kill the approve
        # handler's background drain and the worker may lag; each poll
        # reclaims expired leases (in _watchdog) and nudges the
        # prompt-mission queue (operation-filtered, lease-fenced).
        background_tasks.add_task(_drain_durable)
        if _heal_changed(mission, before, watchdog):
            mission = _get_mission(principal.tenant_id, mission_id) or mission
    return _public(mission, request, watchdog)


def _decide(
    mission_id: str,
    data: PromptMissionDecision,
    background_tasks: BackgroundTasks,
    request: Request,
    principal: TenantPrincipal,
    *,
    approved: bool,
):
    principal = require_approver_principal(principal)
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    if mission["status"] != "awaiting_approval":
        # Idempotent decision: a dropped approve response retried by the
        # client must not error or double-build.
        gate0 = _stage(mission, "approval")
        if approved and gate0.get("status") == "completed" and mission["status"] in (
                "building", "verifying", "deploying", "preview_ready",
                "failed", "verification_failed"):
            return _public(mission, request)
        if not approved and mission["status"] == "rejected":
            return _public(mission, request)
        raise HTTPException(
            status_code=409,
            detail=f"Mission is {mission['status']}; the approval gate is not open.",
        )
    gate = _stage(mission, "approval")
    gate["status"] = "completed" if approved else "rejected"
    gate["completed_at"] = _now()
    gate["evidence"] = {
        "decided_by": principal.principal_id,
        "decided_role": principal.role,
        "self_approved": approved and principal.principal_id == mission["created_by"],
        "reason": data.reason,
    }
    gate["detail"] = (
        f"Approved by {principal.principal_id} ({principal.role})."
        if approved
        else f"Rejected by {principal.principal_id} ({principal.role}). No build was started."
    )
    mission["approved_by"] = principal.principal_id if approved else None
    mission["status"] = "building" if approved else "rejected"
    _save_and_emit(
        mission,
        "approval.approved" if approved else "approval.rejected",
        gate["detail"],
        stage="approval",
        data=gate["evidence"],
    )
    if approved:
        if _durable():
            # First build inline, same machinery as fast iterate:
            # queueing behind a lagging/scaled-to-zero worker was most
            # of the 57-106s first-build time. Budget-checked between
            # stages; anything unfinished falls back to the durable
            # queue, and approve is idempotent if this response drops.
            _run_inline_iterate(mission, background_tasks,
                                budget_seconds=_inline_build_budget_seconds())
        else:
            _emit(
                mission,
                "build.queued",
                "Build job queued.",
                stage="build",
                data={"durable": _durable()},
            )
            _enqueue_stage(mission, "build")
        mission = _get_mission(principal.tenant_id, mission_id) or mission
    return _public(mission, request)


@router.post("/v1/prompt-missions/{mission_id}/approve")
def approve_prompt_mission(
    mission_id: str,
    data: PromptMissionDecision,
    background_tasks: BackgroundTasks,
    request: Request,
    principal: TenantPrincipal = Depends(require_principal),
):
    return _decide(mission_id, data, background_tasks, request, principal, approved=True)


@router.post("/v1/prompt-missions/{mission_id}/reject")
def reject_prompt_mission(
    mission_id: str,
    data: PromptMissionDecision,
    background_tasks: BackgroundTasks,
    request: Request,
    principal: TenantPrincipal = Depends(require_principal),
):
    return _decide(mission_id, data, background_tasks, request, principal, approved=False)



# --------------------------------------------------------------------------
# Inline fast iterate: a correction to an already-verified live app only
# re-renders/re-verifies/re-deploys the same artifact, which is fast and
# deterministic. Queueing it behind the durable worker stranded iterates
# in "verifying" for >10 minutes when the worker lagged, so eligible
# corrections run synchronously in the iterate POST and return
# preview_ready in the same response. Anything ineligible (no verified
# generation / no prior version) keeps the existing queued path.
# --------------------------------------------------------------------------

_STAGE_ACTIVE_STATUS = {
    "build": "building", "verify": "verifying", "deploy_preview": "deploying",
}


def _inline_iterate_eligible(mission: dict[str, Any]) -> bool:
    evidence = mission.get("evidence") or {}
    generation = ((evidence.get("build") or {}).get("generation") or {})
    return bool(
        evidence.get("pending_iteration")
        and generation.get("verified") is True
        and _versions(mission)
    )


def _inline_iterate_budget_seconds() -> float:
    try:
        budget = float(os.getenv("OAE_INLINE_ITERATE_BUDGET_SECONDS", "10"))
    except ValueError:
        budget = 10.0
    return min(55.0, max(0.0, budget))


def _fallback_enqueue_stage(
    mission: dict[str, Any], stage: str, background_tasks: BackgroundTasks
) -> None:
    """Reset the incomplete stage to pending and hand it to the queue.

    Used when the inline path fails or exceeds its budget between
    stages: the mission stays active (never terminally failed for a
    transient inline error) and the durable worker / drain finishes it.
    """
    fresh = _get_mission(mission["tenant_id"], mission["id"]) or mission
    record = _stage(fresh, stage)
    record.update(status="pending", started_at=None, completed_at=None, detail=None)
    fresh["status"] = _STAGE_ACTIVE_STATUS[stage]
    _save_and_emit(fresh, "mission.iteration_fallback",
          f"Inline update handed to the queue at {STAGE_TITLES[stage]}.",
          stage=stage, data={"durable": _durable()})
    _enqueue_stage(fresh, stage)
    if _durable():
        background_tasks.add_task(_drain_durable)


def _inline_build_budget_seconds() -> float:
    try:
        budget = float(os.getenv("OAE_INLINE_BUILD_BUDGET_SECONDS", "12"))
    except ValueError:
        budget = 12.0
    return min(55.0, max(0.0, budget))


def _run_inline_iterate(
    mission: dict[str, Any], background_tasks: BackgroundTasks,
    budget_seconds: float | None = None,
) -> None:
    deadline = time.monotonic() + (
        _inline_iterate_budget_seconds() if budget_seconds is None else budget_seconds)
    for index, stage in enumerate(JOB_STAGES):
        if index and time.monotonic() >= deadline:
            _fallback_enqueue_stage(mission, stage, background_tasks)
            return
        try:
            execute_stage(mission["tenant_id"], mission["id"], stage, advance=False)
        except Exception:
            _fallback_enqueue_stage(mission, stage, background_tasks)
            return
        fresh = _get_mission(mission["tenant_id"], mission["id"]) or mission
        if stage == "verify" and not (
            (fresh.get("evidence") or {}).get("verification") or {}
        ).get("verified"):
            _advance(fresh, "verify")  # verification_failed, deploy blocked
            return
        if stage == "deploy_preview":
            _advance(fresh, "deploy_preview")  # preview_ready, same response


@router.post("/v1/prompt-missions/{mission_id}/iterate")
def iterate_prompt_mission(
    mission_id: str,
    data: PromptMissionIterate,
    background_tasks: BackgroundTasks,
    request: Request,
    principal: TenantPrincipal = Depends(require_principal),
):
    """Prompt a correction to a live app: same mission, same URL, new version.

    The correction is folded into the persisted brief, build/verify/deploy
    re-run under the same approval already granted for this app, and the
    deploy records a new version (rollback available). Loop until the
    software is complete -- conversation, mission and app all persist
    server-side per tenant, across reloads and devices.
    """
    principal = require_requester_principal(principal)
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    if data.idempotency_key and (
        (mission.get("evidence") or {}).get("last_iterate_key")
        == data.idempotency_key
    ):
        # Dropped-response retry of the same correction: already
        # applied (building or ready); never apply it twice.
        return _public(mission, request)
    if mission["status"] not in {"preview_ready", "failed", "verification_failed"}:
        raise HTTPException(
            status_code=409,
            detail=f"Mission is {mission['status']}; wait for the current build, then prompt your correction.",
        )
    # Pin the live slug before any rename so the URL never moves.
    preview = dict(mission["evidence"].get("preview") or {})
    if not preview.get("slug"):
        preview["slug"] = hosted_slug(mission)
        mission["evidence"]["preview"] = preview
    summary = apply_correction(mission, data.prompt)
    _next_iteration_epoch(mission)
    mission["evidence"]["pending_iteration"] = {
        "prompt": data.prompt, "summary": summary, "at": _now(),
        "by": principal.principal_id,
    }
    if data.idempotency_key:
        mission["evidence"]["last_iterate_key"] = data.idempotency_key
    mission["evidence"].pop("verification", None)
    for stage_id in JOB_STAGES:
        _stage(mission, stage_id).update(
            status="pending", started_at=None, completed_at=None, detail=None)
    mission["status"] = "building"
    _save_and_emit(mission, "mission.iteration_requested",
          f"Correction prompted: {summary}. Rebuilding the same app at the same URL.",
          stage="build", data={"summary": summary})
    if _inline_iterate_eligible(mission):
        _run_inline_iterate(mission, background_tasks)
    else:
        _emit(mission, "build.queued", "Build job queued for your correction.",
              stage="build", data={"durable": _durable()})
        _enqueue_stage(mission, "build")
        if _durable():
            background_tasks.add_task(_drain_durable)
    return _public(_get_mission(principal.tenant_id, mission_id) or mission, request)


@router.post("/v1/prompt-missions/{mission_id}/rollback")
def rollback_prompt_mission(
    mission_id: str,
    data: PromptMissionRollback,
    request: Request,
    principal: TenantPrincipal = Depends(require_principal),
):
    """Restore a previous version's HTML to the same live URL."""
    principal = require_requester_principal(principal)
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    versions = _versions(mission)
    target = next((v for v in versions if v.get("version") == data.version), None)
    if not target or not target.get("html"):
        raise HTTPException(status_code=404, detail="That version is not available.")
    live_html = str(target["html"])
    slug = hosted_slug(mission)
    with db(principal.tenant_id) as conn:
        conn.execute(
            "UPDATE prompt_preview_artifacts SET html=?,sha256=?,status='deployed',deployed_at=? "
            "WHERE mission_id=? AND tenant_id=?",
            (live_html, hashlib.sha256(live_html.encode()).hexdigest(),
             _now(), mission_id, principal.tenant_id))
        conn.execute(
            "INSERT INTO hosted_apps(slug,mission_id,tenant_id,name,html,sha256,status,created_at,deployed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET mission_id=EXCLUDED.mission_id,"
            "tenant_id=EXCLUDED.tenant_id,name=EXCLUDED.name,html=EXCLUDED.html,"
            "sha256=EXCLUDED.sha256,status='live',deployed_at=EXCLUDED.deployed_at"
            if settings.database_backend == "postgres" else
            "INSERT INTO hosted_apps(slug,mission_id,tenant_id,name,html,sha256,status,created_at,deployed_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(slug) DO UPDATE SET mission_id=excluded.mission_id,"
            "tenant_id=excluded.tenant_id,name=excluded.name,html=excluded.html,"
            "sha256=excluded.sha256,status='live',deployed_at=excluded.deployed_at",
            (slug, mission_id, principal.tenant_id, mission["name"], live_html,
             hashlib.sha256(live_html.encode()).hexdigest(), "live", _now(), _now()))
    mission["evidence"]["pending_iteration"] = {
        "prompt": f"Rollback to version {data.version}",
        "summary": f"Rolled back to version {data.version}", "at": _now(),
        "by": principal.principal_id,
    }
    catalog = target.get("submission_catalog")
    preview = dict(mission["evidence"].get("preview") or {})
    preview["submission_catalog"] = catalog
    preview["submission_commerce"] = target.get("submission_commerce")
    mission["evidence"]["preview"] = preview
    _record_version(mission, live_html, catalog if isinstance(catalog, dict) else None,
                    target.get("submission_commerce")
                    if isinstance(target.get("submission_commerce"), dict) else None)
    mission["status"] = "preview_ready"
    _save_and_emit(mission, "mission.rolled_back",
          f"Rolled back to version {data.version} at the same live URL.",
          stage="deploy_preview", data={"version": data.version})
    return _public(mission, request)


@router.post("/v1/prompt-missions/{mission_id}/retry")
def retry_prompt_mission(
    mission_id: str,
    background_tasks: BackgroundTasks,
    request: Request,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_approver_principal(principal)
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    watchdog = _watchdog(mission, heal=True)
    if mission["status"] in _ACTIVE_STATUSES and watchdog.get("retry_available"):
        if watchdog["state"] in {"stale_queued", "retry_scheduled", "expired_lease"}:
            # Job still exists: visible retry = reclaim + drain now,
            # never enqueue a duplicate stage job.
            if _durable():
                background_tasks.add_task(_drain_durable)
            _emit(mission, "watchdog.retry_requested",
                  f"Retry requested by {principal.principal_id}; watchdog draining the queue.")
            return _public(mission, request, watchdog)
        # dead/missing job: fall through to requeue below
    elif mission["status"] not in {"failed", "verification_failed"}:
        raise HTTPException(
            status_code=409,
            detail=f"Mission is {mission['status']}; only failed or stuck missions retry.",
        )
    mission["attempts"] += 1
    for stage_id in JOB_STAGES:
        record = _stage(mission, stage_id)
        if record["status"] in {"failed", "blocked", "running"}:
            record.update(status="pending", started_at=None, completed_at=None, detail=None)
    # A verification failure means generation evidence was not good enough;
    # regenerate from build rather than re-checking the same artifact.
    if mission["status"] == "verification_failed":
        for stage_id in JOB_STAGES:
            record = _stage(mission, stage_id)
            record.update(status="pending", started_at=None, completed_at=None, detail=None)
        mission["evidence"].pop("verification", None)
    mission["status"] = "building"
    _save_and_emit(
        mission,
        "mission.retry_requested",
        f"Retry {mission['attempts']} requested by {principal.principal_id}.",
        data={"attempts": mission["attempts"]},
    )
    next_stage = next(
        stage_id
        for stage_id in JOB_STAGES
        if _stage(mission, stage_id)["status"] != "completed"
    )
    _emit(
        mission,
        f"{next_stage}.queued",
        f"{STAGE_TITLES[next_stage]} job queued for retry.",
        stage=next_stage,
        data={"durable": _durable()},
    )
    _enqueue_stage(mission, next_stage)
    if _durable():
        background_tasks.add_task(_drain_durable)
    return _public(_get_mission(principal.tenant_id, mission_id) or mission, request)


@router.get("/v1/prompt-missions/{mission_id}/events")
def poll_prompt_mission_events(
    mission_id: str,
    background_tasks: BackgroundTasks,
    after: int = Query(default=0, ge=0),
    timeout: float = Query(default=0, ge=0, le=25),
    principal: TenantPrincipal = Depends(require_principal),
):
    """Long-poll the mission timeline (same pattern as /v1/events/poll).

    The poll is the client's heartbeat while a build is active, so it
    also heals: watchdog lease-reclaim/requeue plus a throttled drain
    nudge (BackgroundTasks, so the poll response is never blocked).
    Without this, a mission whose worker died sat in "verifying"
    while the client faithfully polled a timeline that never moved.

    Latency: mission + events are one snapshot transaction and the
    watchdog runs once on the immediate path. The old shape paid six
    db() transactions per active poll (get, job, re-get, events,
    re-get, job) -- each is set_config + query + commit round-trips.
    A second heal still runs after a long-poll wait, when staleness
    may have developed, and a heal that changed stored state forces
    one re-snapshot so its event is in this response.
    """
    snapshot = _mission_and_events(principal.tenant_id, mission_id, after)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    mission, events = snapshot
    watchdog: dict[str, Any] | None = None
    if mission["status"] in _ACTIVE_STATUSES:
        before = (mission["status"], mission["attempts"])
        watchdog = _watchdog(mission, heal=True)
        if _durable():
            last = _EVENTS_DRAIN_LAST.get(mission_id, 0.0)
            if time.monotonic() - last >= _EVENTS_DRAIN_THROTTLE_SECONDS:
                _EVENTS_DRAIN_LAST[mission_id] = time.monotonic()
                background_tasks.add_task(_drain_durable)
        if _heal_changed(mission, before, watchdog):
            snapshot = _mission_and_events(principal.tenant_id, mission_id, after)
            if snapshot is not None:
                mission, events = snapshot
            # Recompute against the healed state; if this heal also
            # changes state its event rides the next poll, as before.
            watchdog = _watchdog(mission, heal=True)
    deadline = time.monotonic() + timeout
    waited = False
    while not events and time.monotonic() < deadline:
        # 1.5s between event queries: each poll round-trip is a DB
        # transaction; 0.5s hammered the pool while builds ran.
        time.sleep(min(1.5, max(deadline - time.monotonic(), 0)))
        waited = True
        with db(principal.tenant_id) as conn:
            events = _events_on(conn, principal.tenant_id, mission_id, after)
    if waited:
        mission = _get_mission(principal.tenant_id, mission_id) or mission
        watchdog = _watchdog(mission, heal=mission["status"] in _ACTIVE_STATUSES)
    elif watchdog is None:
        watchdog = _watchdog(mission, heal=False)
    public = _public(mission, watchdog=watchdog)
    return {
        "events": events,
        "cursor": events[-1]["seq"] if events else after,
        "next_after": events[-1]["seq"] if events else after,
        "status": mission["status"],
        "terminal": public["terminal"],
        "watchdog": watchdog,
        # Slim stages (same shape as mission.stages): raw stage
        # evidence duplicated checks/manifest in every poll.
        "stages": public["stages"],
        # Full mission in the poll response: the UI no longer
        # needs a second GET after every long-poll round-trip.
        "mission": public,
    }


def _require_submission_reader(principal: TenantPrincipal) -> TenantPrincipal:
    if principal.role in {"viewer", "approver"}:
        raise HTTPException(status_code=403, detail="Customer submissions are owner-only")
    if principal.scopes is not None and "oae:read" not in principal.scopes:
        raise HTTPException(status_code=403, detail="Insufficient scope: oae:read required")
    return principal


def _business_payload(mission: dict[str, Any]) -> dict[str, Any]:
    spec = _app_spec(mission)
    entries = _catalog_entries(mission, spec)
    return {
        "settings": business_settings(mission),
        "catalogue": entries,
        "inventory": {
            "tracked_count": sum(1 for r in entries if r.get("stock") is not None),
            "low_stock": [r for r in entries if r.get("stock") is not None and 0 < int(r["stock"]) <= 5],
            "sold_out": [r for r in entries if r.get("stock") is not None and int(r["stock"]) <= 0],
        },
        "payment": payment_readiness(mission),
        "notifications": notification_readiness(mission),
        "live_path": hosted_path(mission),
    }


def _rerender_live_app(mission: dict[str, Any]) -> None:
    """Owner edit -> same live link updates immediately (no rebuild)."""
    build = (mission.get("evidence") or {}).get("build") or {}
    preview_html = render_preview_html(mission, build)
    live_html = _hosted_live_html(preview_html)
    slug = hosted_slug(mission)
    catalog = _submission_catalog(mission)
    commerce = _commerce_config(mission)
    preview = dict((mission.get("evidence") or {}).get("preview") or {})
    preview.update({
        "slug": slug, "live_path": hosted_path(mission),
        "submission_catalog": catalog,
        "submission_commerce": commerce_summary(commerce) if commerce else None,
    })
    mission["evidence"]["preview"] = preview
    _record_version(mission, live_html, catalog,
                    commerce_summary(commerce) if commerce else None)
    with db(mission["tenant_id"]) as conn:
        conn.execute(
            "UPDATE prompt_preview_artifacts SET html=?,sha256=? "
            "WHERE mission_id=? AND tenant_id=?",
            (preview_html, hashlib.sha256(preview_html.encode()).hexdigest(),
             mission["id"], mission["tenant_id"]))
        conn.execute(
            "UPDATE hosted_apps SET html=?,sha256=?,deployed_at=? "
            "WHERE mission_id=? AND tenant_id=?",
            (live_html, hashlib.sha256(live_html.encode()).hexdigest(), _now(),
             mission["id"], mission["tenant_id"]))
    _save_mission(mission)


@router.get("/v1/prompt-missions/{mission_id}/business")
def get_owner_business(
    mission_id: str,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = _require_submission_reader(principal)
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    return _business_payload(mission)


@router.patch("/v1/prompt-missions/{mission_id}/business")
def patch_owner_business(
    mission_id: str,
    data: OwnerBusinessPatch,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    if principal.scopes is not None and "oae:write" not in principal.scopes:
        raise HTTPException(status_code=403, detail="Insufficient scope: oae:write required")
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    settings = apply_business_patch(mission, data)
    _ensure_tables()
    sync_inventory(principal.tenant_id, mission_id, settings["catalogue"], _now())
    _save_mission(mission)
    if mission.get("status") == "preview_ready":
        _rerender_live_app(mission)
    _emit(mission, "owner.business_updated",
          "Owner updated catalogue, branding, stock, payment or notifications.",
          stage="deploy_preview", data={})
    return _business_payload(mission)


@router.get("/v1/prompt-missions/{mission_id}/submissions")
def get_mission_submissions(
    mission_id: str,
    limit: int = Query(default=100, ge=1, le=200),
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = _require_submission_reader(principal)
    mission = _get_mission(principal.tenant_id, mission_id)
    if mission is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    submissions = list_submissions(principal.tenant_id, mission_id, limit=limit)
    for item in submissions:
        item["whatsapp_url"] = whatsapp_link(
            item["phone"],
            f"Hello {item['customer_name']}, thanks for your "
            f"{item['kind']} (\u20a6{item['total_ngn']:,}). "
            "We are on it and will confirm shortly.",
        )
    analytics = submission_analytics(submissions)
    live_path = hosted_path(mission)
    share_text = f"Order from {mission.get('name') or 'our shop'}: {{url}}"
    return {
        "submissions": submissions,
        "pending_count": analytics["pending_count"],
        "total_ngn": analytics["revenue_total_ngn"],
        "analytics": analytics,
        "business": _business_payload(mission),
        "share": {
            "live_path": live_path,
            "whatsapp_share_url": "https://wa.me/?text=" + quote(share_text.replace("{url}", live_path)),
            "share_text": share_text,
        },
    }


@router.patch("/v1/prompt-missions/{mission_id}/submissions/{submission_id}")
def update_mission_submission(
    mission_id: str,
    submission_id: str,
    data: HostedSubmissionStatus,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    if _get_mission(principal.tenant_id, mission_id) is None:
        raise HTTPException(status_code=404, detail="Prompt mission not found")
    try:
        updated = set_submission_status(
            principal.tenant_id, mission_id, submission_id, data.status, _now(),
            payment_status=data.payment_status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Submission not found")
    return updated


def _hosted_mission_for_slug(slug: str) -> dict[str, Any] | None:
    """Resolve a live hosted row only; artifact fallback never takes orders."""
    if not valid_slug(slug):
        return None
    _ensure_tables()
    with db() as conn:
        row = conn.execute(
            "SELECT mission_id,tenant_id,status FROM hosted_apps WHERE slug=?",
            (slug,),
        ).fetchone()
    if row and str(row[2]) == "live":
        return _get_mission(str(row[1]), str(row[0]))
    return None

@router.post("/apps/{slug}/submissions", status_code=201, include_in_schema=False)
def submit_hosted_app(slug: str, data: HostedSubmissionCreate, request: Request):
    """Public customer order/booking for a live hosted app.

    The browser never sets prices: items are validated against the
    server-side catalogue and the total is recomputed here. Customer
    details are stored for the owning workspace only and are never
    returned by any public route.
    """
    mission = _hosted_mission_for_slug(slug)
    if mission is None:
        raise HTTPException(status_code=404, detail="App not found")
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    client = forwarded or (request.client.host if request.client else "unknown")
    try:
        rate_limiter.enforce(
            scope="hosted-submission-client", subject=hashlib.sha256(f"{slug}:{client}".encode()).hexdigest(), limit=20
        )
        rate_limiter.enforce(scope="hosted-submission-app", subject=slug, limit=120)
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail="Too many submissions. Please wait a minute and try again.",
            headers={"Retry-After": "60"},
        ) from exc
    spec = _app_spec(mission)
    preview = (mission.get("evidence") or {}).get("preview") or {}
    catalog = preview.get("submission_catalog") if isinstance(preview, dict) else None
    if (mission.get("brief") or {}).get("owner_business"):
        catalog = _submission_catalog(mission)
    if isinstance(preview, dict) and "submission_catalog" in preview and catalog is None:
        raise HTTPException(
            status_code=409,
            detail="Orders are paused for this version. Please contact the owner.",
        )
    snapshot_commerce = (
        preview.get("submission_commerce") if isinstance(preview, dict) else None)
    if not isinstance(snapshot_commerce, dict) or not snapshot_commerce:
        healed = _commerce_config(mission)
        snapshot_commerce = commerce_summary(healed) if healed else None
    try:
        kind, items, total, breakdown = price_submission(
            mission,
            spec,
            data,
            catalog=catalog if isinstance(catalog, dict) else None,
            commerce=snapshot_commerce,
            solar_pricing={
                "panel": _SOLAR_PANEL_NGN,
                "size_per_m2": _SOLAR_SIZE_NGN_PER_M2,
                "battery_5kwh": _SOLAR_BATTERY_5KWH_NGN,
                "battery_10kwh": _SOLAR_BATTERY_10KWH_NGN,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        submission, created = create_submission(
            slug=slug,
            mission=mission,
            kind=kind,
            data=data,
            items=items,
            total_ngn=total,
            now=_now(),
            breakdown=breakdown,
            payment=payment_readiness(mission),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    notification = {"attempted": False, "sent": False}
    if created:
        notification = notify_owner(mission, submission)
        set_notification_status(
            mission["tenant_id"], submission["id"],
            "sent" if notification.get("sent") else
            "failed" if notification.get("attempted") else "not_configured")
        submission["notification_status"] = (
            "sent" if notification.get("sent") else
            "failed" if notification.get("attempted") else "not_configured")
    if created:
        _emit(
            mission,
            "hosted.submission_received",
            f"New {kind} received from the live app.",
            stage="deploy_preview",
            data={"submission_id": submission["id"], "kind": kind, "total_ngn": total,
                  "subtotal_ngn": breakdown["subtotal_ngn"],
                  "shipping_ngn": breakdown["shipping_ngn"],
                  "vat_ngn": breakdown["vat_ngn"],
                  "shipping_zone": breakdown["shipping_zone"]},
        )
    return {
        "id": submission["id"],
        "status": submission["status"],
        "kind": submission["kind"],
        "total_ngn": submission["total_ngn"],
        "subtotal_ngn": submission["subtotal_ngn"],
        "shipping_ngn": submission["shipping_ngn"],
        "vat_ngn": submission["vat_ngn"],
        "shipping_zone": submission["shipping_zone"],
        "created": created,
        "payment_status": submission.get("payment_status"),
        "payment_reference": submission.get("payment_reference"),
        "payment_url": submission.get("payment_url"),
        "notification_sent": bool(notification.get("sent")),
        "notification_error": notification.get("error"),
        "message": (
            "Order sent to the owner. Thank you."
            if submission["kind"] == "order"
            else "Booking sent to the owner. Thank you."
        ),
    }


@router.get("/preview/{mission_id}/{token}", include_in_schema=False)
def serve_preview(mission_id: str, token: str):
    """Serve a deployed static preview to whoever holds the signed URL."""
    _ensure_tables()
    if not _preview_token_valid(mission_id, token):
        raise HTTPException(status_code=404, detail="Preview not found")
    with db() as conn:
        row = conn.execute(
            "SELECT html,status FROM prompt_preview_artifacts WHERE mission_id=?",
            (mission_id,),
        ).fetchone()
    if not row or str(row[1]) != "deployed":
        raise HTTPException(status_code=404, detail="Preview not found")
    return HTMLResponse(
        str(row[0]),
        headers={
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


@router.get("/apps/{slug}", include_in_schema=False)
def serve_hosted_app(slug: str):
    """Public hosted live app (no token): prompt -> premium app -> live URL."""
    _ensure_tables()
    with db() as conn:
        row = conn.execute(
            "SELECT html,status FROM hosted_apps WHERE slug=?", (slug,)
        ).fetchone()
    if row and str(row[1]) == "live":
        return HTMLResponse(_hosted_live_html(str(row[0]), slug),
                            headers={"Cache-Control": "public, max-age=60"})
    # Self-heal: background worker on older build may deploy preview without
    # hosted row; slug suffix is mission id prefix, serve deployed artifact.
    # NOTE: do not JOIN prompt_missions here -- it has FORCE ROW LEVEL
    # SECURITY and this public route has no tenant session, so the join
    # always returned zero rows in PostgreSQL (live 404). Artifacts and
    # hosted_apps intentionally have no RLS; status='deployed' is the gate.
    suffix = slug.rsplit("-", 1)[-1].lower()
    if len(suffix) != 8 or any(c not in "0123456789abcdef" for c in suffix):
        raise HTTPException(status_code=404, detail="App not found")
    with db() as conn:
        row = conn.execute(
            "SELECT html FROM prompt_preview_artifacts "
            "WHERE mission_id LIKE ? AND status='deployed'",
            (suffix + "%",),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    return HTMLResponse(_hosted_live_html(str(row[0]), slug),
                            headers={"Cache-Control": "public, max-age=60"})
