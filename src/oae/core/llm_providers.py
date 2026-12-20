"""LLM provider abstraction for the OAE brain.

Two adapters: OpenAI-compatible chat completions (OpenAI, Vercel AI
Gateway, and compatible endpoints) and Anthropic Messages. Transport is
injectable so tests use a fake provider; no key is ever logged or returned.
"""
from __future__ import annotations

import ipaddress
import json
import os
import socket
from dataclasses import dataclass
from typing import Any, Callable
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

MAX_RESPONSE_BYTES = 1024 * 1024
Transport = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


class LLMUnavailable(RuntimeError):
    """Raised when no model is configured or the provider fails.

    ``status_code`` carries the provider HTTP status when one was received
    (e.g. 401/403 for a rejected API key) so callers can tell a definitively
    bad credential from a transient network/provider failure.
    """

    def __init__(self, message: str, *, status_code: int | None = None,
                 provider_detail: str | None = None,
                 provider_code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        # Sanitised provider error text/code (never the key) so a 403 can
        # say *why* — model blocked vs bad key vs Cloudflare — instead of
        # a generic "rejected".
        self.provider_detail = provider_detail
        self.provider_code = provider_code


@dataclass(frozen=True)
class LLMConfig:
    provider: str  # "openai" | "anthropic"
    model: str
    api_key: str
    base_url: str
    source: str  # "byok" | "env" | "gateway"


@dataclass(frozen=True)
class LLMResult:
    content: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _validate_provider_url(url: str) -> None:
    """SSRF guard for provider calls (BYOK base_url is tenant-controlled).

    https only, except explicit loopback for local dev models; the host
    must not resolve to a private/loopback/link-local/reserved address.
    Redirects are refused separately in _http_transport, so a public URL
    cannot bounce the request (with the API-key header) to an internal
    target. DNS-rebinding TOCTOU remains a known residual, same as
    tool_connections.validate_public_url.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host or parsed.username or parsed.password:
        raise LLMUnavailable("The configured LLM provider URL is invalid.")
    if host in _LOOPBACK_HOSTS:
        if parsed.scheme not in ("http", "https"):
            raise LLMUnavailable("The configured LLM provider URL is invalid.")
        return
    if parsed.scheme != "https":
        raise LLMUnavailable("The configured LLM provider URL must use https.")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise LLMUnavailable("The configured LLM provider is unavailable.") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise LLMUnavailable("The configured LLM provider URL is not allowed.")


class _NoRedirectHandler(request.HTTPRedirectHandler):
    """Refuse redirects: provider APIs answer POSTs directly, and following
    a 3xx would re-send the API-key header to an unvalidated target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def _safe_provider_error(raw: bytes) -> tuple[str | None, str | None]:
    """Extract provider error message/code, sanitised for display.

    Drops anything key-shaped, collapses whitespace, caps length. A
    non-JSON body (e.g. a Cloudflare block page) yields a generic note
    naming that possibility, never raw HTML.
    """
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        text = raw.decode("utf-8", "replace").lower()
        if "cloudflare" in text or "attention required" in text:
            return ("The provider's edge network (Cloudflare) blocked the "
                    "server request before it reached the API.", "edge_blocked")
        return None, None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str):
        err = {"message": err}
    if not isinstance(err, dict):
        return None, None
    message = err.get("message")
    code = err.get("code") or err.get("type")
    detail = None
    if isinstance(message, str) and message.strip():
        import re as _re
        detail = _re.sub(r"\s+", " ", message).strip()
        detail = _re.sub(r"(sk|gsk|AIza)[-_A-Za-z0-9]{8,}", "[redacted]", detail)[:300]
    return detail, (str(code)[:80] if code else None)


def _http_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    _validate_provider_url(url)
    req = request.Request(
        url,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        # Explicit UA/Accept: the urllib default UA is a known Cloudflare
        # bot-block trigger on provider edges (Groq included) -> bare 403.
        headers={**headers, "Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": "OAE/1.0 (+https://oae.nsos.top)"},
        method="POST",
    )
    opener = request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        try:
            detail, code = _safe_provider_error(exc.read(MAX_RESPONSE_BYTES))
        except Exception:  # error body is best-effort only
            detail, code = None, None
        raise LLMUnavailable(
            "The configured LLM provider is unavailable.", status_code=exc.code,
            provider_detail=detail, provider_code=code,
        ) from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise LLMUnavailable("The configured LLM provider is unavailable.") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LLMUnavailable("The LLM provider response was too large.")
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise LLMUnavailable("The configured LLM provider is unavailable.") from exc
    if not isinstance(body, dict):
        raise LLMUnavailable("The LLM provider returned an invalid response.")
    return body


class OpenAICompatibleProvider:
    name = "openai"

    def __init__(self, config: LLMConfig, transport: Transport | None = None) -> None:
        self.config = config
        self.transport = transport or _http_transport

    def complete(self, messages: list[dict[str, str]], *, max_tokens: int, timeout: float) -> LLMResult:
        body = self.transport(
            self.config.base_url.rstrip("/") + "/chat/completions",
            {"Authorization": f"Bearer {self.config.api_key}"},
            {"model": self.config.model, "messages": messages, "max_tokens": max_tokens,
             # gpt-oss are reasoning models: without this, a small probe
             # budget is spent thinking and content comes back empty.
             **({"reasoning_effort": "low"}
                if "gpt-oss" in self.config.model else {})},
            timeout,
        )
        choices = body.get("choices")
        content = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMUnavailable("The LLM provider returned an empty response.")
        raw_usage = body.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        prompt_text = "".join(m.get("content", "") for m in messages)
        return LLMResult(
            content=content.strip(),
            provider=self.name,
            model=self.config.model,
            input_tokens=int(usage.get("prompt_tokens") or _estimate_tokens(prompt_text)),
            output_tokens=int(usage.get("completion_tokens") or _estimate_tokens(content)),
        )


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, config: LLMConfig, transport: Transport | None = None) -> None:
        self.config = config
        self.transport = transport or _http_transport

    def complete(self, messages: list[dict[str, str]], *, max_tokens: int, timeout: float) -> LLMResult:
        system = "\n".join(m["content"] for m in messages if m.get("role") == "system")
        chat = [m for m in messages if m.get("role") in {"user", "assistant"}]
        payload: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": max_tokens,
            "messages": chat or [{"role": "user", "content": "Hello"}],
        }
        if system:
            payload["system"] = system
        body = self.transport(
            self.config.base_url.rstrip("/") + "/v1/messages",
            {"x-api-key": self.config.api_key, "anthropic-version": "2023-06-01"},
            payload,
            timeout,
        )
        blocks = body.get("content")
        texts = [
            str(b.get("text"))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        ] if isinstance(blocks, list) else []
        content = "\n".join(texts).strip()
        if not content:
            raise LLMUnavailable("The LLM provider returned an empty response.")
        raw_usage = body.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        prompt_text = "".join(m.get("content", "") for m in messages)
        return LLMResult(
            content=content,
            provider=self.name,
            model=self.config.model,
            input_tokens=int(usage.get("input_tokens") or _estimate_tokens(prompt_text)),
            output_tokens=int(usage.get("output_tokens") or _estimate_tokens(content)),
        )


def make_provider(config: LLMConfig, transport: Transport | None = None):
    if config.provider == "anthropic":
        return AnthropicProvider(config, transport)
    return OpenAICompatibleProvider(config, transport)


_DEFAULTS = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "anthropic": ("https://api.anthropic.com", "claude-sonnet-4-5"),
}


def default_base_url(provider: str) -> str:
    return _DEFAULTS.get(provider, _DEFAULTS["openai"])[0]


def default_model(provider: str) -> str:
    return _DEFAULTS.get(provider, _DEFAULTS["openai"])[1]


def env_config() -> LLMConfig | None:
    """Operator-configured brain from env; legacy gateway key still works."""
    provider = os.getenv("OAE_LLM_PROVIDER", "").strip().lower()
    api_key = os.getenv("OAE_LLM_API_KEY", "").strip()
    if provider and api_key:
        if provider not in _DEFAULTS:
            return None
        return LLMConfig(
            provider=provider,
            model=os.getenv("OAE_LLM_MODEL", "").strip() or default_model(provider),
            api_key=api_key,
            base_url=os.getenv("OAE_LLM_BASE_URL", "").strip() or default_base_url(provider),
            source="env",
        )
    gateway_key = os.getenv("AI_GATEWAY_API_KEY") or os.getenv("VERCEL_OIDC_TOKEN")
    if gateway_key:
        return LLMConfig(
            provider="openai",
            model=os.getenv("OAE_AI_MODEL", "alibaba/qwen3-coder-next"),
            api_key=gateway_key,
            base_url="https://ai-gateway.vercel.sh/v1",
            source="gateway",
        )
    return None
