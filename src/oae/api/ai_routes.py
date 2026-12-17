"""Model-backed conversational boundary for OAE.

This endpoint only reasons and returns text. Repository mutation remains in the
governed engineering pipeline and requires the existing authorization gates.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import TenantPrincipal, require_principal, require_requester_principal
from oae.api.llm_brain import brain_chat, brain_status, brain_tool_plan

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
    response, brain_mode = brain_chat(
        principal.tenant_id,
        [message.model_dump() for message in data.messages],
        system=data.system,
        language=data.language,
    )
    return {"response": response, "model_backed": brain_mode == "llm", "brain_mode": brain_mode}


class AIToolPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=3, max_length=4000)
    tools: list[dict] = Field(default_factory=list, max_length=50)


@router.post("/tool-plan")
def ai_tool_plan(data: AIToolPlanRequest, principal: TenantPrincipal = Depends(require_principal)):
    """Propose connected-tool calls; proposals only, writes still need approval."""
    require_requester_principal(principal)
    return brain_tool_plan(principal.tenant_id, data.prompt, data.tools)
