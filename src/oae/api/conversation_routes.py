"""Conversation control surface for Mission 112.

The conversation layer is intentionally thin: it persists user intent and routes
authorized execution into the existing governed engineering job pipeline.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from oae.api.agent_runs import AgentRunRepository
from oae.api.auth import (
    TenantPrincipal,
    require_approver_principal,
    require_principal,
    require_requester_principal,
)
from oae.api.config import settings
from oae.api.db import db
from oae.api.durable_jobs import DurableJobRepository
from oae.api.job_runner import JobRunner
from oae.api.llm_brain import brain_chat, chat_intent
from oae.api.rate_limits import rate_limiter
from oae.api.worker_authorizations import WorkerAuthorizationError, WorkerAuthorizationRepository
from oae.api.workspace_manager import WorkspaceManager
from oae.core.engineering_planner import build_engineering_plan

router = APIRouter(prefix="/v1/conversations", tags=["conversations"])


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(default="New engineering session", min_length=1, max_length=160)
    repository_id: str | None = Field(default=None, max_length=120)
    workspace_id: str | None = Field(default=None, max_length=120)
    mode: Literal["ask", "plan", "execute"] = "ask"


class ConversationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    repository_id: str | None = Field(default=None, max_length=120)
    workspace_id: str | None = Field(default=None, max_length=120)
    mode: Literal["ask", "plan", "execute"] | None = None


class MessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    content: str = Field(min_length=1, max_length=12000)
    mode: Literal["ask", "plan", "execute"] | None = None


class ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    authorization_id: str = Field(min_length=1, max_length=120)

class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    repository_kind: Literal["python", "node", "typescript", "mixed", "unknown"] = "unknown"
    has_tests: bool = True
    has_linter: bool = True
    has_typecheck: bool = False
    test_runner: Literal["none", "vitest", "jest"] = "none"
    auto_context: bool = True


class GreenfieldWorkspaceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    product_name: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=4000)


class AuthorizationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    expires_in_seconds: int = Field(default=3600, ge=60, le=7 * 24 * 60 * 60)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_tables() -> None:
    if settings.database_backend == "postgres":
        return
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, title TEXT NOT NULL,
            repository_id TEXT, workspace_id TEXT, mode TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS conversation_messages (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            role TEXT NOT NULL, content TEXT NOT NULL, message_type TEXT NOT NULL DEFAULT 'text',
            metadata TEXT, created_at TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_tenant_updated ON conversations(tenant_id, updated_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conversation_messages_tenant_conversation ON conversation_messages(tenant_id, conversation_id, created_at)")


def _row(row) -> dict:
    return {
        "id": str(row[0]), "title": str(row[1]), "repository_id": row[2],
        "workspace_id": row[3], "mode": str(row[4]), "created_at": row[5], "updated_at": row[6],
    }


def _metadata(value) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    return json.loads(value)


def _message(row) -> dict:
    return {
        "id": str(row[0]), "role": str(row[1]), "content": str(row[2]),
        "message_type": str(row[3]), "metadata": row[4] if isinstance(row[4], dict) else (json.loads(row[4]) if row[4] else {}),
        "created_at": row[5],
    }


def _get(conversation_id: str, tenant_id: str) -> dict:
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            "SELECT id,title,repository_id,workspace_id,mode,created_at,updated_at "
            "FROM conversations WHERE id=? AND tenant_id=?",
            (conversation_id, tenant_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Conversation not found")
        messages = conn.execute(
            "SELECT id,role,content,message_type,metadata,created_at "
            "FROM conversation_messages WHERE conversation_id=? AND tenant_id=? ORDER BY created_at ASC",
            (conversation_id, tenant_id),
        ).fetchall()
    result = _row(row)
    result["messages"] = [_message(item) for item in messages]
    return result


def _parse_created_at(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def assert_conversation_exists(tenant_id: str, conversation_id: str) -> None:
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            "SELECT id FROM conversations WHERE id=? AND tenant_id=?",
            (conversation_id, tenant_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Conversation not found")


def persist_assistant_reply(
    tenant_id: str,
    content: str,
    *,
    brain_mode: str,
    conversation_id: str | None = None,
    last_user_content: str | None = None,
    reply_to_message_id: str | None = None,
    intent: str | None = None,
) -> dict | None:
    """Persist a /v1/ai/respond assistant reply into its conversation.

    With an explicit ``conversation_id`` the reply lands there (tenant
    checked; unknown id raises 404). Without one — the current frontend
    does not send it — the conversation is inferred as the tenant's most
    recent conversation whose latest user message matches
    ``last_user_content`` and is fresh (the frontend posts the user
    message, then immediately asks for the reply). Returns
    {conversation_id, message_id, deduplicated} or None when no
    conversation matches (standalone API use stays stateless).
    """
    _ensure_tables()
    now = datetime.now(timezone.utc)
    with db(tenant_id) as conn:
        if conversation_id:
            row = conn.execute(
                "SELECT id FROM conversations WHERE id=? AND tenant_id=?",
                (conversation_id, tenant_id),
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Conversation not found")
            target_id = conversation_id
        elif last_user_content:
            candidates = conn.execute(
                "SELECT m.conversation_id,m.created_at FROM conversation_messages m "
                "WHERE m.tenant_id=? AND m.role='user' AND m.content=? "
                "ORDER BY m.created_at DESC LIMIT 5",
                (tenant_id, last_user_content),
            ).fetchall()
            target_id = None
            for candidate_id, created_at in candidates:
                created = _parse_created_at(created_at)
                if created is None or now - created > timedelta(minutes=15):
                    continue
                latest_user = conn.execute(
                    "SELECT content FROM conversation_messages "
                    "WHERE tenant_id=? AND conversation_id=? AND role='user' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (tenant_id, candidate_id),
                ).fetchone()
                if latest_user and str(latest_user[0]) == last_user_content:
                    target_id = str(candidate_id)
                    break
            if target_id is None:
                return None
        else:
            return None
        # Deduplicate only an exact retry for the SAME user message.
        # A new turn that happens to earn the identical canned reply
        # (second greeting, second general question) is a distinct
        # persisted reply with its own message_id -- keying dedupe on
        # reply text + timestamp collapsed those into one message.
        latest_user = conn.execute(
            "SELECT id,created_at FROM conversation_messages "
            "WHERE tenant_id=? AND conversation_id=? AND role='user' "
            "ORDER BY created_at DESC LIMIT 1",
            (tenant_id, target_id),
        ).fetchone()
        reply_to = reply_to_message_id or (str(latest_user[0]) if latest_user else None)
        if reply_to:
            rows = conn.execute(
                "SELECT id,metadata FROM conversation_messages "
                "WHERE tenant_id=? AND conversation_id=? AND role='assistant' "
                "AND message_type='ai_reply' AND content=? "
                "ORDER BY created_at DESC LIMIT 10",
                (tenant_id, target_id, content),
            ).fetchall()
            for existing_id, existing_meta in rows:
                meta = _metadata(existing_meta)
                if meta.get("reply_to_message_id") == reply_to:
                    return {"conversation_id": target_id,
                            "message_id": str(existing_id),
                            "deduplicated": True}
                # Legacy rows (pre reply_to) dedupe only when they were
                # stored after this exact latest user message AND no
                # newer user turn exists -- i.e. a genuine retry.
                if not meta.get("reply_to_message_id") and latest_user \
                        and reply_to == str(latest_user[0]):
                    created = conn.execute(
                        "SELECT created_at FROM conversation_messages "
                        "WHERE id=? AND tenant_id=?",
                        (existing_id, tenant_id),
                    ).fetchone()
                    reply_at = _parse_created_at(created[0]) if created else None
                    user_at = _parse_created_at(latest_user[1])
                    if reply_at and user_at and reply_at >= user_at:
                        return {"conversation_id": target_id,
                                "message_id": str(existing_id),
                                "deduplicated": True}
        message_id = str(uuid4())
        # +1ms: ordering is by created_at alone, so the reply must sort
        # strictly after the user message it answers.
        reply_time = (datetime.now(timezone.utc) + timedelta(milliseconds=1)).isoformat()
        conn.execute(
            "INSERT INTO conversation_messages(id,tenant_id,conversation_id,role,content,message_type,metadata,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (message_id, tenant_id, target_id, "assistant", content, "ai_reply",
             json.dumps({"brain_mode": brain_mode, "source": "ai_respond",
                         "reply_to_message_id": reply_to, "intent": intent}),
             reply_time),
        )
        conn.execute(
            "UPDATE conversations SET updated_at=? WHERE id=? AND tenant_id=?",
            (_now(), target_id, tenant_id),
        )
    return {"conversation_id": target_id, "message_id": message_id, "deduplicated": False}



def existing_reply_for_latest_user(tenant_id: str, conversation_id: str | None,
                                   last_user_content: str | None) -> dict | None:
    """Already-persisted assistant reply to the latest user turn, if any.

    /v1/ai/respond must not generate a second (duplicate) reply when the
    conversation POST already answered this exact turn.
    """
    if not last_user_content:
        return None
    _ensure_tables()
    with db(tenant_id) as conn:
        if conversation_id:
            user = conn.execute(
                "SELECT id FROM conversation_messages WHERE tenant_id=? "
                "AND conversation_id=? AND role='user' AND content=? "
                "ORDER BY created_at DESC LIMIT 1",
                (tenant_id, conversation_id, last_user_content)).fetchone()
            conv_id: str | None = conversation_id
        else:
            user = conn.execute(
                "SELECT id,conversation_id FROM conversation_messages "
                "WHERE tenant_id=? AND role='user' AND content=? "
                "ORDER BY created_at DESC LIMIT 1",
                (tenant_id, last_user_content)).fetchone()
            conv_id = str(user[1]) if user else None
        if not user:
            return None
        rows = conn.execute(
            "SELECT id,content,metadata FROM conversation_messages "
            "WHERE tenant_id=? AND conversation_id=? AND role='assistant' "
            "ORDER BY created_at DESC LIMIT 10",
            (tenant_id, conv_id)).fetchall()
    for mid, content, meta in rows:
        if _metadata(meta).get("reply_to_message_id") == str(user[0]):
            return {"conversation_id": conv_id, "message_id": str(mid),
                    "content": str(content),
                    "brain_mode": _metadata(meta).get("brain_mode", "heuristic")}
    return None


def _objective(content: str, mode: str, conversation: dict) -> dict:
    text = content.strip()
    lower = text.lower()
    # Chat intent first: a greeting is not an engineering task and a
    # question mentioning "build"/"fix" is not a build/repair order.
    # Substring matching also misfired ("address" -> add, "prefix" ->
    # fix), so engineering verbs match on word boundaries.
    chat = chat_intent(text)
    intent: str
    if chat in ("greeting", "question", "negated", "continue", "status"):
        intent = chat
    elif re.search(r"\b(?:fix|bug|error|broken|repair)\b", lower):
        intent = "repair"
    elif re.search(r"\b(?:review|audit|security)\b", lower):
        intent = "review"
    elif re.search(r"\b(?:test|verify|check)\b", lower) and chat != "build":
        intent = "verify"
    elif chat == "build" or re.search(
            r"\b(?:build|add|create|implement)\b", lower):
        intent = "build"
    elif chat == "chat":
        intent = "chat"
    else:
        intent = "engineering_task"
    return {
        "intent": intent,
        "objective": text,
        "mode": mode,
        "repository_id": conversation.get("repository_id"),
        "workspace_id": conversation.get("workspace_id"),
    }


@router.post("", status_code=201)
def create_conversation(
    data: ConversationCreate,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    _ensure_tables()
    now = _now()
    conversation_id = str(uuid4())
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO conversations(id,tenant_id,title,repository_id,workspace_id,mode,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (conversation_id, principal.tenant_id, data.title, data.repository_id, data.workspace_id, data.mode, now, now),
        )
        conn.execute(
            "INSERT INTO conversation_messages(id,tenant_id,conversation_id,role,content,message_type,metadata,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (str(uuid4()), principal.tenant_id, conversation_id, "assistant",
             "I’m ready. Tell me what you want built, fixed, reviewed, or investigated.",
             "welcome", json.dumps({"type": "welcome"}), now),
        )
    return _get(conversation_id, principal.tenant_id)


@router.get("")
def list_conversations(principal: TenantPrincipal = Depends(require_principal)):
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            "SELECT id,title,repository_id,workspace_id,mode,created_at,updated_at "
            "FROM conversations WHERE tenant_id=? ORDER BY updated_at DESC LIMIT 100",
            (principal.tenant_id,),
        ).fetchall()
    return [_row(item) for item in rows]


@router.get("/{conversation_id}")
def get_conversation(conversation_id: str, principal: TenantPrincipal = Depends(require_principal)):
    return _get(conversation_id, principal.tenant_id)


@router.patch("/{conversation_id}")
def update_conversation(
    conversation_id: str,
    data: ConversationUpdate,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    current = _get(conversation_id, principal.tenant_id)
    now = _now()
    with db(principal.tenant_id) as conn:
        conn.execute(
            "UPDATE conversations SET repository_id=?,workspace_id=?,mode=?,updated_at=? "
            "WHERE id=? AND tenant_id=?",
            (
                data.repository_id if data.repository_id is not None else current["repository_id"],
                data.workspace_id if data.workspace_id is not None else current["workspace_id"],
                data.mode or current["mode"], now, conversation_id, principal.tenant_id,
            ),
        )
    return _get(conversation_id, principal.tenant_id)


def _prior_objective(conversation: dict) -> str:
    """Latest substantive user objective (for "get to work" / "go ahead")."""
    for m in reversed(conversation.get("messages") or []):
        if m.get("role") != "user":
            continue
        meta = (m.get("metadata") or {}).get("objective") or {}
        if meta.get("intent") in ("build", "repair", "review", "verify",
                                  "engineering_task"):
            return str(meta.get("objective") or m.get("content") or "")
    return ""


def _latest_mission_status(tenant_id: str) -> str:
    """Actual latest build state for status questions; never invented."""
    try:
        with db(tenant_id) as conn:
            row = conn.execute(
                "SELECT name,status FROM prompt_missions WHERE tenant_id=? "
                "ORDER BY created_at DESC LIMIT 1", (tenant_id,)).fetchone()
    except Exception:
        row = None
    if not row:
        return ("No build is running yet. Describe what you want in one "
                "sentence and I will start it.")
    name, status = str(row[0]), str(row[1]).replace("_", " ")
    nxt = {
        "awaiting approval": "Open Preview and approve to start building.",
        "preview ready": "Open Preview to see it live.",
        "failed": "Open Preview to see what failed and retry.",
        "verification failed": "Open Preview to see what failed and retry.",
    }.get(status, "Open Preview for the live stage timeline.")
    return f"“{name}” is {status}. {nxt}"


@router.post("/{conversation_id}/messages")
def add_message(
    conversation_id: str,
    data: MessageCreate,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    current = _get(conversation_id, principal.tenant_id)
    mode = data.mode or current["mode"]
    objective = _objective(data.content, mode, current)
    now = _now()
    user_message_id = str(uuid4())
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO conversation_messages(id,tenant_id,conversation_id,role,content,message_type,metadata,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (user_message_id, principal.tenant_id, conversation_id, "user", data.content, "text",
             json.dumps({"objective": objective}), now),
        )
        title = current["title"]
        if title == "New engineering session" and objective["intent"] not in ("greeting", "continue", "status"):
            title = data.content[:80]
        conn.execute(
            "UPDATE conversations SET mode=?,title=?,updated_at=? WHERE id=? AND tenant_id=?",
            (mode, title, now, conversation_id, principal.tenant_id),
        )
    # POSTing a message must answer it: persist a distinct assistant
    # reply for THIS user message in the same request, instead of
    # leaving history with a lone user turn until/unless the client
    # also calls /v1/ai/respond (API dogfood found no reply at all).
    # Build-shaped turns get a deterministic next-step ack (the mission
    # pipeline owns the plan/preview); chat turns go through the brain
    # (LLM when connected, honest context-aware heuristic otherwise).
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in current["messages"] if m["role"] in ("user", "assistant")
    ] + [{"role": "user", "content": data.content}]
    intent = objective["intent"]
    prior = _prior_objective(current)
    effective_objective = data.content
    if intent == "continue" and prior:
        effective_objective = prior
        reply = (f"On it — starting “{prior[:110]}” now with sensible "
                 "defaults — approve the plan in Preview and I will build "
                 "it; correct anything by prompting.")
        brain_mode = "heuristic"
    elif intent == "status":
        reply = _latest_mission_status(principal.tenant_id)
        brain_mode = "heuristic"
    elif intent == "build":
        from oae.core.product_builder import heuristic_product_brief

        brief = heuristic_product_brief(data.content)
        flows = "; ".join(brief["core_workflows"][:3]).lower()
        reply = (f"Starting now — {brief['product_name']} with {flows}. "
                 "I inferred the defaults; the plan is in Preview for your "
                 "approval, and you can correct anything by prompting.")
        brain_mode = "heuristic"
    elif intent in ("repair", "review", "verify", "engineering_task"):
        topic = " ".join(data.content.strip().split())[:110]
        reply = {
            "repair": (f"On it — “{topic}”. If this is about your live app, "
                       "I will apply the fix as a new version on the same "
                       "URL and verify it. If it is a different codebase, "
                       "tell me which repository."),
            "review": f"On it — reviewing “{topic}” and reporting findings with evidence.",
            "verify": f"On it — verifying “{topic}” and reporting what actually passed or failed.",
            "engineering_task": f"On it — “{topic}”. I will start with sensible defaults and show the plan in Preview.",
        }[intent]
        brain_mode = "heuristic"
    else:
        try:
            limit = settings.api_control_rate_limit_per_minute
            if limit > 0:
                rate_limiter.enforce(
                    scope="ai-respond", subject=principal.tenant_id,
                    limit=min(limit, 60))
            reply, brain_mode = brain_chat(principal.tenant_id, history[-24:])
        except Exception:
            from oae.api.llm_brain import _heuristic_reply

            reply = _heuristic_reply(data.content, "en", history=history)
            brain_mode = "heuristic"
    persisted = persist_assistant_reply(
        principal.tenant_id, reply, brain_mode=brain_mode,
        conversation_id=conversation_id,
        reply_to_message_id=user_message_id, intent=intent,
    )
    result = _get(conversation_id, principal.tenant_id)
    result["assistant_reply"] = {
        "message_id": persisted["message_id"] if persisted else None,
        "content": reply, "brain_mode": brain_mode, "intent": intent,
        "objective": effective_objective,
        "reply_to_message_id": user_message_id,
    }
    return result


@router.post("/{conversation_id}/plan")
def create_plan(conversation_id: str, data: PlanRequest, principal: TenantPrincipal = Depends(require_principal)):
    principal = require_requester_principal(principal)
    _get(conversation_id, principal.tenant_id)
    with db(principal.tenant_id) as conn:
        row = conn.execute(
            "SELECT content,metadata FROM conversation_messages WHERE conversation_id=? AND tenant_id=? AND role='user' ORDER BY created_at DESC LIMIT 1",
            (conversation_id, principal.tenant_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=422, detail="No engineering objective found.")
    metadata = _metadata(row[1])
    objective = metadata.get("objective", {}).get("objective") or row[0]
    current = _get(conversation_id, principal.tenant_id)
    repository_context: dict[str, object] = {"selected": False}
    repository_kind = data.repository_kind
    has_tests = data.has_tests
    has_linter = data.has_linter
    has_typecheck = data.has_typecheck
    test_runner = data.test_runner
    if data.auto_context and current.get("repository_id"):
        with db(principal.tenant_id) as conn:
            repo = conn.execute(
                "SELECT id,provider,external_id,default_branch,status FROM repositories "
                "WHERE id=? AND tenant_id=? AND deleted_at IS NULL",
                (current["repository_id"], principal.tenant_id),
            ).fetchone()
        if repo:
            repository_context = {
                "selected": True,
                "repository_id": str(repo[0]),
                "provider": str(repo[1]),
                "external_id": str(repo[2]),
                "default_branch": str(repo[3]),
                "status": str(repo[4]),
            }
    plan = build_engineering_plan(
        objective=str(objective),
        repository_kind=repository_kind,
        has_tests=has_tests,
        has_linter=has_linter,
        has_typecheck=has_typecheck,
        test_runner=test_runner,
        security_required=True,
        greenfield=not bool(current.get("repository_id")),
    ).to_dict()
    now = _now()
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO conversation_messages(id,tenant_id,conversation_id,role,content,message_type,metadata,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (str(uuid4()), principal.tenant_id, conversation_id, "assistant",
             "Engineering plan generated. No repository mutation has been performed.",
             "plan", json.dumps({"plan": plan}, separators=(",", ":")), now),
        )
        conn.execute("UPDATE conversations SET updated_at=? WHERE id=? AND tenant_id=?", (now, conversation_id, principal.tenant_id))
    return {"conversation_id": conversation_id, "plan": plan, "repository_context": repository_context, "status": "planned"}


@router.post("/{conversation_id}/greenfield-workspace", status_code=201)
def create_greenfield_workspace(
    conversation_id: str,
    data: GreenfieldWorkspaceCreate,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    current = _get(conversation_id, principal.tenant_id)
    if current.get("workspace_id"):
        return {"conversation_id": conversation_id, "workspace_id": current["workspace_id"], "status": "ready", "existing": True}
    workspace, _manifest = WorkspaceManager().provision_greenfield(
        principal.tenant_id,
        name=data.product_name,
        description=data.description,
    )
    with db(principal.tenant_id) as conn:
        conn.execute(
            "UPDATE conversations SET workspace_id=?,updated_at=? WHERE id=? AND tenant_id=?",
            (workspace.id, _now(), conversation_id, principal.tenant_id),
        )
    return {"conversation_id": conversation_id, "workspace_id": workspace.id, "status": "ready", "existing": False}


@router.post("/{conversation_id}/authorization", status_code=201)
def request_execution_authorization(conversation_id: str, data: AuthorizationCreate, principal: TenantPrincipal = Depends(require_principal)):
    principal = require_requester_principal(principal)
    current = _get(conversation_id, principal.tenant_id)
    if current["mode"] != "execute":
        raise HTTPException(status_code=409, detail="Conversation must be in EXECUTE mode.")
    if not current.get("workspace_id"):
        raise HTTPException(status_code=422, detail="Select a ready engineering workspace before execution.")
    with db(principal.tenant_id) as conn:
        row = conn.execute(
            "SELECT content FROM conversation_messages WHERE conversation_id=? AND tenant_id=? AND role='user' ORDER BY created_at DESC LIMIT 1",
            (conversation_id, principal.tenant_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=422, detail="No engineering objective found.")
    authorization = WorkerAuthorizationRepository().request(
        tenant_id=principal.tenant_id,
        operation="build",
        scope={
            "conversation_id": conversation_id,
            "workspace_id": str(current["workspace_id"]),
            "objective_sha256": hashlib.sha256(str(row[0]).encode("utf-8")).hexdigest(),
        },
        requester=principal.principal_id,
        expires_in_seconds=data.expires_in_seconds,
    )
    return {"authorization_id": authorization.id, "status": authorization.status, "operation": authorization.operation,
            "scope": authorization.scope, "expires_at": authorization.expires_at.isoformat()}


@router.get("/{conversation_id}/authorization")
def get_execution_authorization(conversation_id: str, principal: TenantPrincipal = Depends(require_principal)):
    _get(conversation_id, principal.tenant_id)
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            "SELECT id,scope FROM worker_authorizations WHERE tenant_id=? AND operation='build' ORDER BY requested_at DESC LIMIT 20",
            (principal.tenant_id,),
        ).fetchall()
    authorization_id = None
    for candidate in rows:
        scope = candidate[1]
        scope = json.loads(scope) if isinstance(scope, str) else scope
        if isinstance(scope, dict) and scope.get("conversation_id") == conversation_id:
            authorization_id = str(candidate[0])
            break
    if not authorization_id:
        return {"authorization": None}
    record = WorkerAuthorizationRepository().get(tenant_id=principal.tenant_id, authorization_id=authorization_id)
    if not record:
        return {"authorization": None}
    return {"authorization": {"id": record.id, "status": record.status, "operation": record.operation,
                              "scope": record.scope, "expires_at": record.expires_at.isoformat(),
                              "decided_at": record.decided_at.isoformat() if record.decided_at else None}}


def _decide_execution_authorization(
    conversation_id: str,
    authorization_id: str,
    principal: TenantPrincipal,
    *,
    decision: str,
):
    principal = require_approver_principal(principal)
    current = _get(conversation_id, principal.tenant_id)
    repository = WorkerAuthorizationRepository()
    try:
        record = repository.get(
            tenant_id=principal.tenant_id, authorization_id=authorization_id
        )
    except WorkerAuthorizationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not record or record.scope.get("conversation_id") != conversation_id:
        raise HTTPException(status_code=404, detail="Authorization not found for this conversation.")
    if record.scope.get("workspace_id") != str(current.get("workspace_id")):
        raise HTTPException(status_code=403, detail="Authorization scope does not match this workspace.")
    decide = repository.approve if decision == "approved" else repository.reject
    try:
        decide(
            tenant_id=principal.tenant_id, authorization_id=authorization_id,
            approver=principal.principal_id, approver_role=principal.role,
            decision_reason_redacted=(
                f"{decision.capitalize()} from OAE engineering control surface."
            ),
        )
    except WorkerAuthorizationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"authorization_id": authorization_id, "status": decision}


@router.post("/{conversation_id}/authorization/{authorization_id}/approve")
def approve_execution_authorization(
    conversation_id: str,
    authorization_id: str,
    principal: TenantPrincipal = Depends(require_principal),
):
    return _decide_execution_authorization(
        conversation_id, authorization_id, principal, decision="approved"
    )


@router.post("/{conversation_id}/authorization/{authorization_id}/reject")
def reject_execution_authorization(
    conversation_id: str,
    authorization_id: str,
    principal: TenantPrincipal = Depends(require_principal),
):
    return _decide_execution_authorization(
        conversation_id, authorization_id, principal, decision="rejected"
    )


@router.get("/{conversation_id}/runs/{run_id}")
def get_engineering_run(conversation_id: str, run_id: str, principal: TenantPrincipal = Depends(require_principal)):
    current = _get(conversation_id, principal.tenant_id)
    record = AgentRunRepository().get(tenant_id=principal.tenant_id, run_id=run_id)
    if record.workspace_id != current.get("workspace_id"):
        raise HTTPException(status_code=404, detail="Engineering run not found.")
    return {"id": record.id, "status": record.state.status, "workspace_id": record.workspace_id,
            "authorization_id": record.authorization_id, "completed_steps": list(record.state.completed_steps),
            "failed_step": record.state.failed_step, "repair_count": record.state.repair_count,
            "evidence": list(record.state.evidence), "plan": record.state.plan,
            "created_at": record.created_at, "updated_at": record.updated_at}


@router.post("/{conversation_id}/execute")
def execute_conversation(
    conversation_id: str,
    data: ExecuteRequest,
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    current = _get(conversation_id, principal.tenant_id)
    if current["mode"] != "execute":
        raise HTTPException(status_code=409, detail="Conversation must be in EXECUTE mode.")
    if not current.get("workspace_id"):
        raise HTTPException(status_code=422, detail="Select a ready engineering workspace before execution.")
    if settings.database_backend != "postgres" or not settings.durable_jobs_enabled:
        raise HTTPException(status_code=503, detail="Governed execution requires PostgreSQL durable jobs.")
    if not WorkerAuthorizationRepository().is_approved_for_execution(
        tenant_id=principal.tenant_id, authorization_id=data.authorization_id, operation="build"
    ):
        raise HTTPException(status_code=403, detail="An active governed worker authorization is required.")
    with db(principal.tenant_id) as conn:
        row = conn.execute(
            "SELECT content,metadata FROM conversation_messages "
            "WHERE conversation_id=? AND tenant_id=? AND role='user' ORDER BY created_at DESC LIMIT 1",
            (conversation_id, principal.tenant_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=422, detail="No engineering objective found.")
    metadata = json.loads(row[1] or "{}")
    objective = metadata.get("objective", {}).get("objective") or row[0]
    authorization = WorkerAuthorizationRepository().get(
        tenant_id=principal.tenant_id, authorization_id=data.authorization_id
    )
    if not authorization or authorization.operation != "build" or authorization.status != "approved":
        raise HTTPException(status_code=403, detail="An active approved build authorization is required.")
    if authorization.scope.get("conversation_id") != conversation_id:
        raise HTTPException(status_code=403, detail="Authorization scope does not match this conversation.")
    plan = build_engineering_plan(
        objective=str(objective), repository_kind="unknown", has_tests=True, has_linter=True,
        has_typecheck=False, test_runner="none", security_required=True,
        greenfield=not bool(current.get("repository_id")),
    ).to_dict()
    key = hashlib.sha256(objective.encode("utf-8")).hexdigest()[:24]
    run = AgentRunRepository().start(
        tenant_id=principal.tenant_id, workspace_id=str(current["workspace_id"]), plan=plan,
        idempotency_key=f"conversation-run:{conversation_id}:{key}", correlation_id=conversation_id,
        max_repairs=2, authorization_id=data.authorization_id,
    )

    if run.state.status == "running":
        DurableJobRepository().enqueue(
            tenant_id=principal.tenant_id, operation="build",
            payload={"stage": "agent_tick", "run_id": run.id},
            authorization_id=data.authorization_id,
            idempotency_key=f"conversation-agent-tick:{run.id}:0:0", priority=90,
        )
        # Do not leave the run waiting for a nonexistent always-on worker.
        # Serverless execution drains a bounded number of authorized steps now;
        # the durable queue remains the recovery mechanism.
        processed_jobs = JobRunner().drain_authorized_queue(
            worker_name=f"conversation-{conversation_id[:12]}",
            max_jobs=8,
        )
    else:
        processed_jobs = 0
    return {"run_id": run.id, "status": run.state.status, "objective": objective,
            "processed_jobs": processed_jobs,
            "authorization_id": data.authorization_id, "plan": plan}


@router.post("/{conversation_id}/attachments")
async def upload_attachment(
    conversation_id: str,
    file: UploadFile = File(...),
    principal: TenantPrincipal = Depends(require_principal),
):
    principal = require_requester_principal(principal)
    _get(conversation_id, principal.tenant_id)
    allowed = {
        "application/pdf", "text/plain", "text/markdown",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "image/png", "image/jpeg", "image/webp", "video/mp4",
        "audio/mpeg", "audio/wav", "audio/x-wav", "audio/mp4",
    }
    content_type = file.content_type or "application/octet-stream"
    if content_type not in allowed:
        raise HTTPException(status_code=415, detail="Unsupported attachment type.")
    data = await file.read(12 * 1024 * 1024 + 1)
    if len(data) > 12 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Attachment exceeds the 12 MB limit.")
    # Filename is attacker-controlled and later rendered in the UI/history;
    # keep only a bounded basename without control characters.
    raw_name = (file.filename or "attachment").replace("\\", "/").rsplit("/", 1)[-1]
    safe_name = "".join(char for char in raw_name if char.isprintable()).strip()[:255]
    metadata = {
        "filename": safe_name or "attachment",
        "content_type": content_type,
        "size_bytes": len(data),
        "ingestion_status": "accepted",
    }
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO conversation_messages(id,tenant_id,conversation_id,role,content,message_type,metadata,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (str(uuid4()), principal.tenant_id, conversation_id, "user",
             f"Attached {metadata['filename']}", "attachment", json.dumps(metadata), _now()),
        )
        conn.execute(
            "UPDATE conversations SET updated_at=? WHERE id=? AND tenant_id=?",
            (_now(), conversation_id, principal.tenant_id),
        )
    return _get(conversation_id, principal.tenant_id)
