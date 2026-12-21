"""Server-side submissions for OAE-hosted generated apps.

Customers submit from the public hosted page; only the owning workspace
can read the resulting orders/bookings. Prices and totals are recomputed
from the server-side domain catalogue, never trusted from the browser.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from oae.api.db import db

_PHONE_RE = re.compile(r"^[+0-9][0-9 ()-]{6,24}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,80}$")


class HostedSubmissionItem(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)
    quantity: int = Field(default=1, ge=1, le=20)


class HostedSubmissionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    customer_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=7, max_length=32)
    items: list[HostedSubmissionItem] = Field(min_length=1, max_length=20)
    scheduled_date: str | None = Field(default=None, max_length=10)
    details: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = Field(min_length=8, max_length=80)
    # Honeypot: real forms leave this empty; bots that fill every field
    # are rejected without revealing which check failed.
    website: str = Field(default="", max_length=200)

    @field_validator("phone")
    @classmethod
    def _phone_shape(cls, value: str) -> str:
        if not _PHONE_RE.fullmatch(value):
            raise ValueError("Enter a valid phone number")
        return value

    @field_validator("scheduled_date")
    @classmethod
    def _date_shape(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("Enter a valid date") from exc
        today = datetime.now(ZoneInfo("Africa/Lagos")).date()
        if parsed < today - timedelta(days=1):
            raise ValueError("Choose today or a future date")
        if parsed > today + timedelta(days=730):
            raise ValueError("Choose a date within the next two years")
        return parsed.isoformat()


def valid_slug(slug: str) -> bool:
    return bool(_SLUG_RE.fullmatch(slug))


def catalogue_for(mission: dict[str, Any], spec: Any) -> dict[str, int]:
    catalogue = {str(name): int(price) for name, price, _detail in spec.items}
    for item in (mission.get("brief") or {}).get("custom_items") or []:
        name = str(item.get("name") or "").strip()
        if name:
            catalogue[name] = int(item.get("price") or 0)
    return catalogue


def price_submission(
    mission: dict[str, Any],
    spec: Any,
    data: HostedSubmissionCreate,
    *,
    solar_pricing: dict[str, int],
    catalog: dict[str, int] | None = None,
) -> tuple[str, list[dict[str, Any]], int]:
    """Validate against the domain catalogue; return kind, items, total."""
    if data.website:
        raise ValueError("Submission could not be accepted")
    if spec.mode == "solar":
        if data.scheduled_date is None:
            raise ValueError("Choose a preferred date")
        try:
            panels = int(data.details.get("panels", 12))
            size = int(data.details.get("size_m2", 120))
            battery = int(data.details.get("battery_ngn", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Quote details are invalid") from exc
        if not 4 <= panels <= 40 or not 40 <= size <= 400:
            raise ValueError("Quote details are outside the supported range")
        if battery not in {
            0,
            solar_pricing["battery_5kwh"],
            solar_pricing["battery_10kwh"],
        }:
            raise ValueError("Battery option is invalid")
        total = (
            panels * solar_pricing["panel"]
            + size * solar_pricing["size_per_m2"]
            + battery
        )
        return (
            "booking",
            [{"name": "Solar installation", "quantity": 1, "unit_price_ngn": total}],
            total,
        )

    catalogue = catalog if catalog is not None else catalogue_for(mission, spec)
    items: list[dict[str, Any]] = []
    total = 0
    for requested in data.items:
        if requested.name not in catalogue:
            raise ValueError(f"Item is not available: {requested.name}")
        unit_price = catalogue[requested.name]
        items.append(
            {
                "name": requested.name,
                "quantity": requested.quantity,
                "unit_price_ngn": unit_price,
            }
        )
        total += unit_price * requested.quantity
    if spec.mode == "booking":
        if len(items) != 1 or items[0]["quantity"] != 1:
            raise ValueError("Choose one service to book")
        if data.scheduled_date is None:
            raise ValueError("Choose a date")
        return "booking", items, total
    return "order", items, total


_COLUMNS = (
    "id,slug,mission_id,kind,customer_name,phone,items,total_ngn,"
    "scheduled_date,status,created_at,updated_at"
)


def _row_to_submission(row: Any) -> dict[str, Any]:
    items = row[6]
    if isinstance(items, str):
        items = json.loads(items or "[]")
    return {
        "id": str(row[0]),
        "slug": str(row[1]),
        "mission_id": str(row[2]),
        "kind": str(row[3]),
        "customer_name": str(row[4]),
        "phone": str(row[5]),
        "items": items,
        "total_ngn": int(row[7] or 0),
        "scheduled_date": row[8],
        "status": str(row[9]),
        "created_at": str(row[10]),
        "updated_at": str(row[11]),
    }


def create_submission(
    *,
    slug: str,
    mission: dict[str, Any],
    kind: str,
    data: HostedSubmissionCreate,
    items: list[dict[str, Any]],
    total_ngn: int,
    now: str,
) -> tuple[dict[str, Any], bool]:
    """Insert once per slug/idempotency key; return (submission, created)."""
    submission_id = str(uuid4())
    with db(mission["tenant_id"]) as conn:
        row = conn.execute(
            "INSERT INTO hosted_submissions"
            "(id,slug,mission_id,tenant_id,kind,customer_name,phone,items,"
            "total_ngn,scheduled_date,status,idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?, 'pending',?,?,?) "
            "ON CONFLICT(slug,idempotency_key) DO NOTHING "
            f"RETURNING {_COLUMNS}",
            (
                submission_id,
                slug,
                mission["id"],
                mission["tenant_id"],
                kind,
                data.customer_name,
                data.phone,
                json.dumps(items),
                total_ngn,
                data.scheduled_date,
                data.idempotency_key,
                now,
                now,
            ),
        ).fetchone()
        if row:
            return _row_to_submission(row), True
        existing = conn.execute(
            f"SELECT {_COLUMNS} FROM hosted_submissions "
            "WHERE slug=? AND idempotency_key=? AND tenant_id=?",
            (slug, data.idempotency_key, mission["tenant_id"]),
        ).fetchone()
    if not existing:  # pragma: no cover - conflict without a row is impossible
        raise RuntimeError("Submission could not be saved")
    return _row_to_submission(existing), False


def list_submissions(
    tenant_id: str, mission_id: str, *, limit: int = 100
) -> list[dict[str, Any]]:
    with db(tenant_id) as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM hosted_submissions "
            "WHERE tenant_id=? AND mission_id=? ORDER BY created_at DESC LIMIT ?",
            (tenant_id, mission_id, limit),
        ).fetchall()
    return [_row_to_submission(row) for row in rows]


def set_submission_status(
    tenant_id: str, mission_id: str, submission_id: str, status: str, now: str
) -> dict[str, Any] | None:
    with db(tenant_id) as conn:
        row = conn.execute(
            "UPDATE hosted_submissions SET status=?,updated_at=? "
            "WHERE id=? AND tenant_id=? AND mission_id=? "
            f"RETURNING {_COLUMNS}",
            (status, now, submission_id, tenant_id, mission_id),
        ).fetchone()
    return _row_to_submission(row) if row else None


# Serve-time bridge for hosted pages. It heals already-live artifacts
# (built before server submissions existed) without a rebuild: intercept
# the order/booking form, POST to this app's submission endpoint, and
# replace the public admin queue (customer names/phones/revenue) with an
# owner-only note. Preview pages never get the bridge, so preview entries
# stay in the browser and never create real submissions.
HOSTED_SUBMISSION_BRIDGE = """
<script>
(() => {
  const slug = __SLUG__;
  const endpoint = "/apps/" + encodeURIComponent(slug) + "/submissions";
  const banner = document.querySelector(".banner");
  if (banner) banner.textContent = "Live app — built with OAE. Orders and bookings are sent to the owner.";
  document.querySelectorAll("#statRecords,#statBookings").forEach((el) => {
    const card = el.closest("section");
    if (card) card.innerHTML = "<h2>Owner queue</h2><p class=\\"muted\\">New orders and bookings go straight to the owner in OAE. Customer details are never shown on this public page.</p>";
  });
  const key = () => (window.crypto && crypto.randomUUID)
    ? crypto.randomUUID()
    : "sub-" + Date.now() + "-" + Math.random().toString(16).slice(2);
  const text = (id) => (document.getElementById(id)?.value || "").trim();
  document.querySelectorAll("#orderForm,#bookingForm").forEach((form) => {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
      const msg = document.getElementById("msg");
      const button = form.querySelector("button[type=submit]");
      let items = [];
      const details = {};
      if (form.id === "orderForm") {
        const counts = {};
        document.querySelectorAll("#cart .row span").forEach((el) => {
          const name = el.textContent.trim();
          if (name) counts[name] = (counts[name] || 0) + 1;
        });
        items = Object.entries(counts).map(([name, quantity]) => ({name, quantity}));
        if (!items.length) { if (msg) msg.textContent = "Add something first."; return; }
      } else if (document.getElementById("itemSelect")) {
        items = [{name: document.getElementById("itemSelect").value, quantity: 1}];
      } else {
        items = [{name: "Solar installation", quantity: 1}];
        details.panels = Number(document.getElementById("panels")?.value || 12);
        details.size_m2 = Number(document.getElementById("size")?.value || 120);
        details.battery_ngn = Number(document.getElementById("battery")?.value || 0);
      }
      if (button) { button.disabled = true; button.textContent = "Sending…"; }
      try {
        const response = await fetch(endpoint, {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({
            customer_name: text("custName"),
            phone: text("custPhone"),
            items,
            scheduled_date: text("custDate") || null,
            details,
            idempotency_key: key(),
            website: ""
          })
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.detail || "Could not send. Please try again.");
        if (msg) msg.textContent = body.message || "Sent to the owner. Thank you.";
        form.reset();
        const cart = document.getElementById("cart");
        if (cart) cart.innerHTML = '<p class="muted">Nothing yet.</p>';
        const total = document.getElementById("total");
        if (total) total.textContent = "₦0";
      } catch (error) {
        if (msg) msg.textContent = error.message || "Could not send. Please try again.";
      } finally {
        if (button) { button.disabled = false; button.textContent = "Send to owner"; }
      }
    }, true);
  });
})();
</script>
"""
