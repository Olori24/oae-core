"""Owner business controls for generated apps.

Skills applied: saas_multi_tenant (settings live on the tenant-scoped
mission brief; inventory rows are tenant+mission scoped), senior_security
(no secret keys accepted, Paystack link host allowlist, owner-only routes
in prompt_missions), email_systems (transactional Resend owner alert with
plain-text fallback content and honest configured/sent state),
micro_saas_launcher (catalogue, stock, payment link and notifications are
the minimum a paying owner needs to trade).
"""
from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from oae.api.config import settings
from oae.api.db import db

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ACCENT = re.compile(r"^#[0-9a-fA-F]{6}$")
_SECRET = re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9_-]{8,}\b")
_PAYSTACK_HOSTS = {"paystack.com", "checkout.paystack.com"}


class BrandingPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    business_name: str | None = Field(default=None, min_length=2, max_length=120)
    tagline: str | None = Field(default=None, max_length=180)
    accent: str | None = Field(default=None, max_length=7)
    announcement: str | None = Field(default=None, max_length=240)
    whatsapp_phone: str | None = Field(default=None, max_length=32)

    @field_validator("accent")
    @classmethod
    def _accent(cls, value: str | None) -> str | None:
        if value and not _ACCENT.fullmatch(value):
            raise ValueError("Accent must be a hex colour like #65e59a")
        return value


class CatalogueItemPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    price_ngn: int = Field(ge=0, le=100_000_000)
    detail: str = Field(default="", max_length=240)
    stock: int | None = Field(default=None, ge=0, le=100_000)
    active: bool = True


class NotificationsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    owner_email: str | None = Field(default=None, max_length=254)
    enabled: bool | None = None

    @field_validator("owner_email")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        value = (value or "").strip().lower() or None
        if value and not _EMAIL.match(value):
            raise ValueError("Enter a valid owner email")
        return value


class PaymentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    provider: str = Field(default="Paystack", pattern="^Paystack$")
    mode: str = Field(default="test", pattern="^(test|live)$")
    payment_link_url: str | None = Field(default=None, max_length=500)

    @field_validator("payment_link_url")
    @classmethod
    def _link(cls, value: str | None) -> str | None:
        value = (value or "").strip() or None
        if not value:
            return None
        if _SECRET.search(value):
            raise ValueError("Never paste a secret key; use a Paystack payment link")
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.hostname not in _PAYSTACK_HOSTS:
            raise ValueError("Payment link must be an https Paystack link")
        return value


class OwnerBusinessPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branding: BrandingPatch | None = None
    catalogue: list[CatalogueItemPatch] | None = Field(default=None, max_length=60)
    hidden_items: list[str] | None = Field(default=None, max_length=60)
    notifications: NotificationsPatch | None = None
    payment: PaymentPatch | None = None

    @field_validator("catalogue")
    @classmethod
    def _unique(cls, value):
        if value:
            names = [item.name.lower() for item in value]
            if len(names) != len(set(names)):
                raise ValueError("Catalogue item names must be unique")
        return value


def business_settings(mission: dict[str, Any]) -> dict[str, Any]:
    brief = mission.get("brief") or {}
    raw = brief.get("owner_business") if isinstance(brief, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    branding: dict[str, Any] = raw["branding"] if isinstance(raw.get("branding"), dict) else {}
    notifications: dict[str, Any] = (
        raw["notifications"] if isinstance(raw.get("notifications"), dict) else {})
    payment: dict[str, Any] = raw["payment"] if isinstance(raw.get("payment"), dict) else {}
    return {
        "branding": {
            "business_name": branding.get("business_name") or brief.get("product_name") or mission.get("name") or "",
            "tagline": branding.get("tagline") or brief.get("custom_tagline") or "",
            "accent": branding.get("accent") or brief.get("theme_accent") or "#e8c476",
            "announcement": branding.get("announcement") or brief.get("announcement") or "",
            "whatsapp_phone": branding.get("whatsapp_phone") or "",
        },
        "catalogue": raw.get("catalogue") if isinstance(raw.get("catalogue"), list) else [],
        "hidden_items": raw.get("hidden_items") if isinstance(raw.get("hidden_items"), list) else [],
        "notifications": {
            "owner_email": notifications.get("owner_email") or "",
            "enabled": notifications.get("enabled", True) is not False,
        },
        "payment": {
            "provider": "Paystack",
            "mode": payment.get("mode") if payment.get("mode") in {"test", "live"} else "test",
            "payment_link_url": payment.get("payment_link_url") or "",
        },
    }


def apply_business_patch(mission: dict[str, Any], patch: OwnerBusinessPatch) -> dict[str, Any]:
    current = business_settings(mission)
    data = patch.model_dump(exclude_none=True)
    for section in ("branding", "notifications", "payment"):
        if section in data:
            current[section] = {**current[section], **data[section]}
    if "catalogue" in data:
        current["catalogue"] = data["catalogue"]
    if "hidden_items" in data:
        current["hidden_items"] = [str(x).strip() for x in data["hidden_items"] if str(x).strip()]
    brief = dict(mission.get("brief") or {})
    brief["owner_business"] = current
    # Compatibility with existing render/correction paths.
    brief["product_name"] = current["branding"]["business_name"]
    brief["custom_tagline"] = current["branding"]["tagline"]
    brief["theme_accent"] = current["branding"]["accent"]
    brief["announcement"] = current["branding"]["announcement"]
    brief["whatsapp_button"] = bool(current["branding"]["whatsapp_phone"])
    mission["brief"] = brief
    return current


def inventory_map(tenant_id: str, mission_id: str) -> dict[str, int]:
    try:
        with db(tenant_id) as conn:
            rows = conn.execute(
                "SELECT item_name,stock FROM mission_inventory "
                "WHERE tenant_id=? AND mission_id=?",
                (tenant_id, mission_id)).fetchall()
    except Exception:
        return {}
    return {str(r[0]): int(r[1]) for r in rows}


def sync_inventory(tenant_id: str, mission_id: str, catalogue: list[dict[str, Any]], now: str) -> None:
    try:
        _sync_inventory(tenant_id, mission_id, catalogue, now)
    except Exception:
        return  # migration 0116 not applied yet; brief snapshot still saved


def _sync_inventory(tenant_id: str, mission_id: str, catalogue: list[dict[str, Any]], now: str) -> None:
    with db(tenant_id) as conn:
        for item in catalogue:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            if item.get("stock") is None:
                conn.execute(
                    "DELETE FROM mission_inventory WHERE tenant_id=? AND mission_id=? AND item_name=?",
                    (tenant_id, mission_id, name))
            else:
                conn.execute(
                    "INSERT INTO mission_inventory(tenant_id,mission_id,item_name,stock,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(tenant_id,mission_id,item_name) "
                    "DO UPDATE SET stock=excluded.stock,updated_at=excluded.updated_at"
                    if settings.database_backend != "postgres" else
                    "INSERT INTO mission_inventory(tenant_id,mission_id,item_name,stock,updated_at) "
                    "VALUES(?,?,?,?,?) ON CONFLICT(tenant_id,mission_id,item_name) "
                    "DO UPDATE SET stock=EXCLUDED.stock,updated_at=EXCLUDED.updated_at",
                    (tenant_id, mission_id, name, int(item["stock"]), now))


def payment_readiness(mission: dict[str, Any]) -> dict[str, Any]:
    payment = business_settings(mission)["payment"]
    link = payment["payment_link_url"]
    return {
        "provider": "Paystack",
        "mode": payment["mode"],
        "payment_link_url": link,
        "ready": bool(link),
        "status": "payment_link_ready" if link else "test_mode_no_link",
        "note": ("Customers get your Paystack payment link after ordering; "
                 "mark paid in OAE when Paystack confirms."
                 if link else
                 "Add a Paystack payment link (never a secret key) to collect payment."),
    }


def notification_readiness(mission: dict[str, Any]) -> dict[str, Any]:
    notifications = business_settings(mission)["notifications"]
    configured = bool(settings.resend_api_key and settings.auth_email_from)
    return {
        "owner_email": notifications["owner_email"],
        "enabled": notifications["enabled"],
        "email_configured": configured,
        "ready": bool(configured and notifications["enabled"] and notifications["owner_email"]),
    }


def notify_owner(mission: dict[str, Any], submission: dict[str, Any]) -> dict[str, Any]:
    readiness = notification_readiness(mission)
    if not readiness["ready"]:
        return {"attempted": False, "sent": False, **readiness}
    items = ", ".join(
        f"{i.get('quantity', 1)} x {i.get('name')}" for i in submission.get("items") or [])
    subject = f"New {submission['kind']} - NGN {submission['total_ngn']:,} - {mission.get('name') or 'your OAE app'}"
    text = (f"New {submission['kind']} received.\n\nCustomer: {submission['customer_name']}\n"
            f"Phone: {submission['phone']}\nItems: {items}\n"
            f"Total: NGN {submission['total_ngn']:,}\nStatus: {submission['status']}\n"
            f"Payment: {submission.get('payment_status') or 'unpaid'}\n\n"
            "Open OAE Preview > Owner dashboard to confirm, WhatsApp the customer, or mark paid.")
    payload = {"from": settings.auth_email_from, "to": [readiness["owner_email"]],
               "subject": subject, "text": text,
               "html": f"<p>{html.escape(text).replace(chr(10), '<br>')}</p>"}
    error = ""
    for attempt in (payload, {k: v for k, v in payload.items() if k != "html"}):
        try:
            resp = httpx.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                json=attempt, timeout=10.0)
            if resp.status_code < 300:
                return {"attempted": True, "sent": True, **readiness}
            error = f"resend_http_{resp.status_code}"
            try:
                detail = resp.json()
                name = str(detail.get("name") or detail.get("error") or "")[:80]
                if name:
                    error = f"{error}:{name}"
            except Exception:
                pass
        except Exception as exc:  # network/provider failure: honest failed state
            error = f"resend_{type(exc).__name__}"
    return {"attempted": True, "sent": False, "error": error, **readiness}
