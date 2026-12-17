"""OAE LLM brain: provider config (env or per-tenant BYOK), governed loop.

Brain modes are always labelled honestly: ``llm`` when a model produced the
output, ``heuristic`` when the deterministic fallback did. BYOK keys are
stored with the same encrypt-then-MAC scheme as tool credentials and are
never returned or logged. Usage audit records tokens/model only.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import (
    TenantPrincipal,
    require_owner_principal,
    require_principal,
    require_requester_principal,
)
from oae.api.config import settings
from oae.api.db import db
from oae.api.tool_connections import decrypt_credential, encrypt_credential, validate_public_url
from oae.core.llm_providers import (
    LLMConfig,
    LLMResult,
    LLMUnavailable,
    Transport,
    default_base_url,
    default_model,
    env_config,
    make_provider,
)
from oae.core.product_builder import heuristic_product_brief

router = APIRouter(prefix="/v1/brain", tags=["brain"])

# Test seam: tests inject a fake provider transport here.
TRANSPORT_OVERRIDE: Transport | None = None

_SQLITE_DDL = (
    """CREATE TABLE IF NOT EXISTS llm_brain_configs (
        tenant_id TEXT PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
        base_url TEXT NOT NULL, api_key_encrypted TEXT NOT NULL,
        created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS llm_usage_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,
        tenant_id TEXT NOT NULL, mission_id TEXT, operation TEXT NOT NULL,
        provider TEXT NOT NULL, model TEXT NOT NULL, brain_mode TEXT NOT NULL,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_tenant ON llm_usage_events(tenant_id, seq DESC)",
    "CREATE INDEX IF NOT EXISTS idx_llm_usage_mission ON llm_usage_events(tenant_id, mission_id)",
)
_POSTGRES_DDL = tuple(
    stmt.replace("seq INTEGER PRIMARY KEY AUTOINCREMENT", "seq BIGSERIAL PRIMARY KEY")
    for stmt in _SQLITE_DDL
) + (
    "ALTER TABLE llm_brain_configs ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE llm_usage_events ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE llm_brain_configs FORCE ROW LEVEL SECURITY",
    "ALTER TABLE llm_usage_events FORCE ROW LEVEL SECURITY",
    "DROP POLICY IF EXISTS llm_brain_configs_tenant_isolation ON llm_brain_configs",
    """CREATE POLICY llm_brain_configs_tenant_isolation ON llm_brain_configs
        USING (tenant_id = current_setting('oae.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('oae.tenant_id', true))""",
    "DROP POLICY IF EXISTS llm_usage_events_tenant_isolation ON llm_usage_events",
    """CREATE POLICY llm_usage_events_tenant_isolation ON llm_usage_events
        USING (tenant_id = current_setting('oae.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('oae.tenant_id', true))""",
)

_ENSURE_LOCK = threading.Lock()
_ENSURED: set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_tables() -> None:
    backend = settings.database_backend
    key = f"{backend}:{settings.resolved_database_url}"
    with _ENSURE_LOCK:
        if key in _ENSURED:
            return
        with db() as conn:
            if backend == "postgres":
                exists = conn.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() "
                    "AND table_name = 'llm_brain_configs'"
                ).fetchone()
                if not exists:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('oae:llm-brain', 0))")
                    for statement in _POSTGRES_DDL:
                        conn.execute(statement)
            else:
                for statement in _SQLITE_DDL:
                    conn.execute(statement)
        _ENSURED.add(key)


def _cap(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def max_tokens_per_mission() -> int:
    return _cap("OAE_LLM_MAX_TOKENS_PER_MISSION", 8000)


def max_iterations() -> int:
    return _cap("OAE_LLM_MAX_ITERATIONS", 3)


def brain_timeout() -> float:
    try:
        return min(120.0, max(1.0, float(os.getenv("OAE_LLM_TIMEOUT_SECONDS", "45"))))
    except ValueError:
        return 45.0


def resolve_config(tenant_id: str) -> LLMConfig | None:
    """Per-tenant BYOK wins over operator env config."""
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            "SELECT provider,model,base_url,api_key_encrypted FROM llm_brain_configs WHERE tenant_id=?",
            (tenant_id,),
        ).fetchone()
    if row:
        return LLMConfig(
            provider=str(row[0]), model=str(row[1]), base_url=str(row[2]),
            api_key=decrypt_credential(tenant_id, str(row[3])), source="byok",
        )
    return env_config()


def brain_status(tenant_id: str) -> dict[str, Any]:
    config = resolve_config(tenant_id)
    if config is None:
        return {"brain_mode": "heuristic", "provider": None, "model": None, "source": None,
                "detail": "No model configured; deterministic heuristic inference is used and labelled."}
    return {"brain_mode": "llm", "provider": config.provider, "model": config.model,
            "source": config.source, "detail": "Model-backed brain configured."}


def _record_usage(tenant_id: str, operation: str, result: LLMResult | None,
                  status: str, mission_id: str | None, config: LLMConfig | None) -> None:
    _ensure_tables()
    with db(tenant_id) as conn:
        conn.execute(
            "INSERT INTO llm_usage_events(id,tenant_id,mission_id,operation,provider,model,"
            "brain_mode,input_tokens,output_tokens,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (str(uuid4()), tenant_id, mission_id, operation,
             result.provider if result else (config.provider if config else "none"),
             result.model if result else (config.model if config else "none"),
             "llm" if result or config else "heuristic",
             result.input_tokens if result else 0,
             result.output_tokens if result else 0,
             status, _now()),
        )


def mission_tokens_used(tenant_id: str, mission_id: str) -> int:
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(input_tokens+output_tokens),0) FROM llm_usage_events "
            "WHERE tenant_id=? AND mission_id=?",
            (tenant_id, mission_id),
        ).fetchone()
    return int(row[0] or 0) if row else 0


def brain_complete(tenant_id: str, operation: str, messages: list[dict[str, str]],
                   *, max_tokens: int = 1200, mission_id: str | None = None) -> LLMResult:
    """One governed model call with cost cap + usage audit. Raises LLMUnavailable."""
    config = resolve_config(tenant_id)
    if config is None:
        raise LLMUnavailable("No LLM brain is configured for this workspace.")
    if mission_id and mission_tokens_used(tenant_id, mission_id) + max_tokens > max_tokens_per_mission():
        _record_usage(tenant_id, operation, None, "cost_cap", mission_id, config)
        raise LLMUnavailable("LLM token budget for this mission is exhausted.")
    provider = make_provider(config, TRANSPORT_OVERRIDE)
    try:
        result = provider.complete(messages, max_tokens=max_tokens, timeout=brain_timeout())
    except LLMUnavailable:
        _record_usage(tenant_id, operation, None, "unavailable", mission_id, config)
        raise
    _record_usage(tenant_id, operation, result, "completed", mission_id, config)
    return result


_BRIEF_SCHEMA = (
    '{"product_name":str,"problem":str,"users":[str],"core_workflows":[str],'
    '"screens":[str],"entities":[str],"auth":str,"integrations":[str],'
    '"payments":bool,"notifications":bool,"deployment":str,"build_ready":bool,"missing":[str]}'
)
_BRIEF_LIST_KEYS = ("users", "core_workflows", "screens", "entities", "integrations", "missing")
_BRIEF_STR_KEYS = ("product_name", "problem", "auth", "deployment")


def _validate_brief(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    for key in _BRIEF_STR_KEYS:
        if not isinstance(data.get(key), str) or not str(data[key]).strip():
            return None
    for key in _BRIEF_LIST_KEYS:
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return None
    if not isinstance(data.get("payments"), bool) or not isinstance(data.get("notifications"), bool):
        return None
    if not isinstance(data.get("build_ready"), bool):
        return None
    return {key: data[key] for key in (*_BRIEF_STR_KEYS, *_BRIEF_LIST_KEYS, "payments", "notifications", "build_ready")}


def _parse_json_object(raw: str) -> Any:
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def brain_brief(tenant_id: str, prompt: str, *, mission_id: str | None = None) -> tuple[dict[str, Any], str]:
    """Simple prompt -> structured brief. Returns (brief, brain_mode)."""
    system = (
        "You are OAE's product brain. Infer a premium, complete product from a simple prompt: "
        "users, core workflows, screens, entities, auth, integrations. Return ONLY valid JSON "
        f"matching this schema: {_BRIEF_SCHEMA}. Never claim anything was built or deployed."
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    for attempt in range(2):  # one schema-repair iteration
        try:
            result = brain_complete(tenant_id, "brief", messages, max_tokens=1200, mission_id=mission_id)
        except LLMUnavailable:
            break
        brief = _validate_brief(_parse_json_object(result.content))
        if brief is not None:
            return brief, "llm"
        messages = messages + [
            {"role": "assistant", "content": result.content[:2000]},
            {"role": "user", "content": f"That was not valid JSON for the schema {_BRIEF_SCHEMA}. Return only corrected JSON."},
        ]
    return heuristic_product_brief(prompt), "heuristic"


def brain_critique(tenant_id: str, brief: dict[str, Any], evidence: dict[str, Any],
                   *, mission_id: str | None = None) -> dict[str, Any]:
    """Self-verification critique of brief vs evidence; heuristic fallback labelled."""
    checks = evidence.get("checks") or []
    failed = [c.get("id") for c in checks if isinstance(c, dict) and not c.get("passed")]
    heuristic = {
        "brain_mode": "heuristic",
        "verdict": "pass" if evidence.get("verified") else "needs_iteration",
        "issues": [f"Check failed: {item}" for item in failed],
        "improvements": [] if evidence.get("verified") else ["Regenerate preview from the brief and re-verify."],
    }
    system = (
        'You are OAE\'s verification critic. Return ONLY JSON: '
        '{"verdict":"pass"|"needs_iteration","issues":[str],"improvements":[str]}. '
        "Judge whether the evidence proves the brief's core workflows exist in the preview."
    )
    user = json.dumps({"brief": brief, "evidence": {k: v for k, v in evidence.items() if k != "checks"},
                       "checks": checks})[:6000]
    try:
        result = brain_complete(tenant_id, "critique",
                                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                                max_tokens=600, mission_id=mission_id)
    except LLMUnavailable:
        return heuristic
    data = _parse_json_object(result.content)
    if not isinstance(data, dict) or data.get("verdict") not in {"pass", "needs_iteration"}:
        return heuristic
    return {
        "brain_mode": "llm",
        "verdict": data["verdict"],
        "issues": [str(i)[:300] for i in data.get("issues", []) if isinstance(i, str)][:10],
        "improvements": [str(i)[:300] for i in data.get("improvements", []) if isinstance(i, str)][:10],
    }


def brain_chat(tenant_id: str, messages: list[dict[str, str]], *, system: str | None = None,
               language: str = "en") -> tuple[str, str]:
    """Chat respond via brain; honest heuristic reply when no model configured."""
    prompt_messages: list[dict[str, str]] = [{
        "role": "system",
        "content": system or (
            "You are OAE, a calm engineering partner. Be concise and premium. "
            "You may propose connected-tool calls, but write calls always require human approval; "
            "never claim a write executed. Respond in language: " + language
        ),
    }] + messages[-24:]
    try:
        result = brain_complete(tenant_id, "chat", prompt_messages, max_tokens=1200)
        return result.content, "llm"
    except LLMUnavailable:
        last = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        brief = heuristic_product_brief(last) if len(last.split()) >= 3 else None
        if brief and brief["core_workflows"]:
            reply = (
                f"Here is how I understand it: {brief['product_name']} for "
                f"{', '.join(brief['users'][:3])}. Core workflows: "
                f"{'; '.join(brief['core_workflows'][:4])}. "
                "Approve a plan and I will build and verify a preview. "
                "(Heuristic mode — connect a model key in Advanced for the full LLM brain.)"
            )
        else:
            reply = (
                "Tell me what you want to build in one simple sentence and I will infer the "
                "features, plan it, and ask for approval before building. "
                "(Heuristic mode — connect a model key in Advanced for the full LLM brain.)"
            )
        return reply, "heuristic"


def brain_tool_plan(tenant_id: str, prompt: str, tools: list[dict[str, Any]]) -> dict[str, Any]:
    """Propose connected-tool calls. Proposals only: writes still need approval."""
    catalogue = [
        {"connection_id": t.get("connection_id"), "tool": t.get("name"), "read_only": bool(t.get("read_only"))}
        for t in tools
    ][:50]
    system = (
        'Return ONLY JSON: {"proposals":[{"connection_id":str,"tool":str,"arguments":{},"reason":str}]}. '
        "Propose only tools from the catalogue. Write tools will be gated by human approval."
    )
    user = json.dumps({"request": prompt, "tools": catalogue})[:6000]
    try:
        result = brain_complete(tenant_id, "tool_plan",
                                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                                max_tokens=800)
    except LLMUnavailable:
        return {"brain_mode": "heuristic", "proposals": [],
                "detail": "No model configured; no tool calls proposed."}
    data = _parse_json_object(result.content)
    proposals = []
    valid = {(t["connection_id"], t["tool"]) for t in catalogue}
    if isinstance(data, dict):
        for item in data.get("proposals", [])[:10]:
            if isinstance(item, dict) and (item.get("connection_id"), item.get("tool")) in valid:
                proposals.append({
                    "connection_id": item["connection_id"], "tool": item["tool"],
                    "arguments": item.get("arguments") if isinstance(item.get("arguments"), dict) else {},
                    "reason": str(item.get("reason", ""))[:300],
                    "requires_approval": not next(
                        t["read_only"] for t in catalogue
                        if (t["connection_id"], t["tool"]) == (item["connection_id"], item["tool"])
                    ),
                })
    return {"brain_mode": "llm", "proposals": proposals}


# --------------------------------------------------------------------------
# HTTP API: status, BYOK config (owner only), usage
# --------------------------------------------------------------------------

class BrainConfigWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: Literal["openai", "anthropic"]
    model: str | None = Field(default=None, max_length=120)
    base_url: str | None = Field(default=None, max_length=500)
    api_key: str = Field(min_length=8, max_length=500)


@router.get("/status")
def get_brain_status(principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    return brain_status(principal.tenant_id)


@router.put("/config")
def put_brain_config(data: BrainConfigWrite, principal: TenantPrincipal = Depends(require_principal)):
    principal = require_owner_principal(principal)
    _ensure_tables()
    base_url = data.base_url or default_base_url(data.provider)
    validate_public_url(base_url)
    model = data.model or default_model(data.provider)
    encrypted = encrypt_credential(principal.tenant_id, data.api_key)
    now = _now()
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO llm_brain_configs(tenant_id,provider,model,base_url,api_key_encrypted,"
            "created_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(tenant_id) DO UPDATE SET provider=EXCLUDED.provider,model=EXCLUDED.model,"
            "base_url=EXCLUDED.base_url,api_key_encrypted=EXCLUDED.api_key_encrypted,"
            "created_by=EXCLUDED.created_by,updated_at=EXCLUDED.updated_at",
            (principal.tenant_id, data.provider, model, base_url, encrypted,
             principal.principal_id, now, now),
        )
    return {"brain_mode": "llm", "provider": data.provider, "model": model, "source": "byok",
            "has_api_key": True}


@router.delete("/config")
def delete_brain_config(principal: TenantPrincipal = Depends(require_principal)):
    principal = require_owner_principal(principal)
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        conn.execute("DELETE FROM llm_brain_configs WHERE tenant_id=?", (principal.tenant_id,))
    return brain_status(principal.tenant_id)


@router.get("/usage")
def get_brain_usage(principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            "SELECT operation,provider,model,brain_mode,input_tokens,output_tokens,status,mission_id,created_at "
            "FROM llm_usage_events WHERE tenant_id=? ORDER BY seq DESC LIMIT 50",
            (principal.tenant_id,),
        ).fetchall()
    return [{
        "operation": str(r[0]), "provider": str(r[1]), "model": str(r[2]), "brain_mode": str(r[3]),
        "input_tokens": int(r[4]), "output_tokens": int(r[5]), "status": str(r[6]),
        "mission_id": r[7], "created_at": str(r[8]),
    } for r in rows]
