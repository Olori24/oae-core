"""Model-backed conversational boundary for OAE.

This endpoint only reasons and returns text. Repository mutation remains in the
governed engineering pipeline and requires the existing authorization gates.
The assistant reply is persisted server-side into its conversation so chat
history survives reloads (previously it was rendered ephemerally by the
frontend while only a canned ack was stored).
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import TenantPrincipal, require_principal, require_requester_principal
from oae.api.config import settings
from oae.api.conversation_routes import (
    assert_conversation_exists,
    existing_reply_for_latest_user,
    persist_assistant_reply,
)
from oae.api.llm_brain import brain_chat, brain_status, brain_tool_plan
from oae.api.rate_limits import RateLimitExceeded, rate_limiter
from oae.api.skills import auto_install_for_prompt, skill_guidance


def _enforce_ai_rate(scope: str, tenant_id: str) -> None:
    """AI routes burn model budget; cap per tenant (strict 60/min ceiling)."""
    limit = settings.api_control_rate_limit_per_minute
    if limit > 0:
        limit = min(limit, 60)
    try:
        rate_limiter.enforce(scope=scope, subject=tenant_id, limit=limit)
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=429, detail=str(exc), headers={"Retry-After": "60"}
        ) from exc

router = APIRouter(prefix="/v1/ai", tags=["ai"])


class AIMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"] = "user"
    content: str = Field(min_length=1, max_length=12000)


class AIRespondRequest(BaseModel):
    """Conversation request with explicit response-language control."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    messages: list[AIMessage] = Field(min_length=1, max_length=24)
    system: str | None = Field(default=None, max_length=12000)
    model: str | None = Field(default=None, max_length=120)
    language: Literal["en", "it", "de", "fr", "es", "pt", "ar", "yo", "ha", "ig"] = "en"
    # Optional: when omitted, the conversation is inferred from the latest
    # user message (the current frontend does not send an id yet).
    conversation_id: str | None = Field(default=None, max_length=120)


@router.get("/status")
def ai_status(principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    status = brain_status(principal.tenant_id)
    return {"available": status["brain_mode"] == "llm", **status}


@router.post("/respond")
def ai_respond(
    data: AIRespondRequest,
    principal: TenantPrincipal = Depends(require_principal),
):
    require_requester_principal(principal)
    _enforce_ai_rate("ai-respond", principal.tenant_id)
    messages = [message.model_dump() for message in data.messages]
    last_user = next(
        (m["content"] for m in reversed(messages) if m.get("role") == "user"), None
    )
    if data.conversation_id:
        # Fail before spending model tokens on a reply we cannot store.
        assert_conversation_exists(principal.tenant_id, data.conversation_id)
    existing = existing_reply_for_latest_user(
        principal.tenant_id, data.conversation_id, last_user)
    if existing:
        return {
            "response": existing["content"],
            "model_backed": existing["brain_mode"] == "llm",
            "brain_mode": existing["brain_mode"],
            "persisted": True, "deduplicated": True,
            "conversation_id": existing["conversation_id"],
            "message_id": existing["message_id"],
        }
    skills_installed = []
    if last_user and any(w in last_user.lower() for w in
                         ("build", "create", "make", "skill", "install")):
        try:
            skills_installed = auto_install_for_prompt(
                principal.tenant_id, principal.principal_id, last_user)
        except Exception:
            skills_installed = []
    system = data.system
    try:
        guidance = skill_guidance(principal.tenant_id)
        if guidance:
            system = ((system or "You are OAE.") +
                      "\nInstalled skill guidance (follow it):\n" + guidance)
    except Exception:
        pass
    response, brain_mode = brain_chat(
        principal.tenant_id,
        messages,
        system=system,
        language=data.language,
    )
    persisted = None
    try:
        persisted = persist_assistant_reply(
            principal.tenant_id,
            response,
            brain_mode=brain_mode,
            conversation_id=data.conversation_id,
            last_user_content=last_user,
        )
    except HTTPException:
        raise
    except Exception:
        # Persistence must never lose the reply itself; report honestly.
        persisted = None
    return {
        "response": response,
        "model_backed": brain_mode == "llm",
        "brain_mode": brain_mode,
        "persisted": persisted is not None,
        "conversation_id": persisted["conversation_id"] if persisted else None,
        "message_id": persisted["message_id"] if persisted else None,
        "skills_installed": skills_installed,
    }


class AIToolPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=3, max_length=4000)
    tools: list[dict] = Field(default_factory=list, max_length=50)


@router.post("/tool-plan")
def ai_tool_plan(data: AIToolPlanRequest, principal: TenantPrincipal = Depends(require_principal)):
    """Propose connected-tool calls; proposals only, writes still need approval."""
    require_requester_principal(principal)
    _enforce_ai_rate("ai-tool-plan", principal.tenant_id)
    return brain_tool_plan(principal.tenant_id, data.prompt, data.tools)
