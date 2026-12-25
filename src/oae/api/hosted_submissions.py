"""Server-side submissions for OAE-hosted generated apps.

Customers submit from the public hosted page; only the owning workspace
can read the resulting orders/bookings. Prices and totals are recomputed
from the server-side domain catalogue, never trusted from the browser.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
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
    customer_email: str | None = Field(default=None, max_length=254)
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

    @field_validator("customer_email")
    @classmethod
    def _email_shape(cls, value: str | None) -> str | None:
        value = (value or "").strip().lower() or None
        if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Enter a valid email")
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


def _breakdown(subtotal: int, shipping: int = 0, vat: int = 0,
               zone: str | None = None, vat_rate: float = 0.0) -> dict[str, Any]:
    return {
        "subtotal_ngn": int(subtotal),
        "shipping_ngn": int(shipping),
        "vat_ngn": int(vat),
        "vat_rate_percent": vat_rate,
        "shipping_zone": zone,
        "total_ngn": int(subtotal) + int(shipping) + int(vat),
    }


def price_submission(
    mission: dict[str, Any],
    spec: Any,
    data: HostedSubmissionCreate,
    *,
    solar_pricing: dict[str, int],
    catalog: dict[str, int] | None = None,
    commerce: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], int, dict[str, Any]]:
    """Validate against the domain catalogue; return kind, items, total, breakdown.

    Commerce orders: the stored total is subtotal + shipping zone fee
    + VAT on the subtotal, exactly as the hosted checkout breakdown
    shows the customer. Zone comes from details.shipping_zone and is
    validated against the mission commerce config (default Lagos,
    matching the hosted page select). Free-shipping threshold and
    pickup waive the fee. Bookings/solar quotes carry no shipping/VAT.
    """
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
            _breakdown(total),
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
        return "booking", items, total, _breakdown(total)
    if commerce:
        # Accept full config or the compact commerce_summary snapshot.
        shipping_cfg = commerce.get("shipping") or {}
        zone_rows = shipping_cfg.get("zones") or commerce.get("shipping_zones") or []
        zones = {str(z.get("id")): z for z in zone_rows
                 if isinstance(z, dict) and z.get("id")}
        zone_id = str(data.details.get("shipping_zone") or "lagos")
        if zones and zone_id not in zones:
            raise ValueError("Choose a valid delivery zone")
        fee = int((zones.get(zone_id) or {}).get("fee_ngn") or 0)
        threshold = shipping_cfg.get(
            "free_shipping_threshold_ngn",
            commerce.get("free_shipping_threshold_ngn"))
        if zone_id != "pickup" and threshold and total >= int(threshold):
            fee = 0
        rate = float((commerce.get("tax") or {}).get(
            "rate_percent", commerce.get("vat_rate_percent")) or 0)
        # Half-up to whole naira, matching the hosted page Math.round
        # (Python round() is banker's and would drift by ₦1).
        vat = int((Decimal(total) * Decimal(str(rate)) / 100).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP))
        breakdown = _breakdown(total, fee, vat, zone_id, rate)
        return "order", items, breakdown["total_ngn"], breakdown
    return "order", items, total, _breakdown(total)


_COLUMNS = (
    "id,slug,mission_id,kind,customer_name,phone,items,total_ngn,"
    "scheduled_date,status,created_at,updated_at,"
    "subtotal_ngn,shipping_ngn,vat_ngn,shipping_zone,"
    "customer_email,payment_status,payment_reference,payment_url,notification_status"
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
        # Breakdown columns (migration 0111); legacy rows default to
        # subtotal = total, no shipping/VAT recorded.
        "subtotal_ngn": int(row[12]) if len(row) > 12 and row[12] is not None else int(row[7] or 0),
        "shipping_ngn": int(row[13] or 0) if len(row) > 13 else 0,
        "vat_ngn": int(row[14] or 0) if len(row) > 14 else 0,
        "shipping_zone": row[15] if len(row) > 15 else None,
        "customer_email": row[16] if len(row) > 16 else None,
        "payment_status": str(row[17]) if len(row) > 17 and row[17] else "unpaid",
        "payment_reference": row[18] if len(row) > 18 else None,
        "payment_url": row[19] if len(row) > 19 else None,
        "notification_status": str(row[20]) if len(row) > 20 and row[20] else "not_sent",
    }


def _inventory_exists(conn: Any) -> bool:
    try:
        conn.execute(
            "SELECT 1 FROM mission_inventory LIMIT 1").fetchone()
        return True
    except Exception:
        return False


def create_submission(
    *,
    slug: str,
    mission: dict[str, Any],
    kind: str,
    data: HostedSubmissionCreate,
    items: list[dict[str, Any]],
    total_ngn: int,
    now: str,
    breakdown: dict[str, Any] | None = None,
    payment: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Insert once per slug/idempotency key; return (submission, created)."""
    submission_id = str(uuid4())
    payment = payment or {}
    payment_url = str(payment.get("payment_link_url") or "") or None
    payment_status = "link_sent" if payment_url else "unpaid"
    payment_reference = f"OAE-{submission_id[:8].upper()}"
    with db(mission["tenant_id"]) as conn:
        existing = conn.execute(
            f"SELECT {_COLUMNS} FROM hosted_submissions "
            "WHERE slug=? AND idempotency_key=? AND tenant_id=?",
            (slug, data.idempotency_key, mission["tenant_id"]),
        ).fetchone()
        if existing:
            return _row_to_submission(existing), False
        # Atomic inventory reserve: tracked items decrement only when
        # enough stock remains; untracked items are unlimited.
        for item in items if _inventory_exists(conn) else []:
            qty = int(item.get("quantity") or 1)
            changed = conn.execute(
                "UPDATE mission_inventory SET stock=stock-?,updated_at=? "
                "WHERE tenant_id=? AND mission_id=? AND item_name=? AND stock>=?",
                (qty, now, mission["tenant_id"], mission["id"], item["name"], qty),
            ).rowcount
            if changed != 1:
                tracked = conn.execute(
                    "SELECT stock FROM mission_inventory WHERE tenant_id=? "
                    "AND mission_id=? AND item_name=?",
                    (mission["tenant_id"], mission["id"], item["name"])).fetchone()
                if tracked is not None:
                    raise ValueError(f"Only {int(tracked[0])} left of {item['name']}")
        row = conn.execute(
            "INSERT INTO hosted_submissions"
            "(id,slug,mission_id,tenant_id,kind,customer_name,phone,items,"
            "total_ngn,scheduled_date,status,idempotency_key,created_at,updated_at,"
            "subtotal_ngn,shipping_ngn,vat_ngn,shipping_zone,customer_email,"
            "payment_status,payment_reference,payment_url,notification_status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?, 'pending',?,?,?,?,?,?,?,?,?,?,?,?) "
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
                int((breakdown or {}).get("subtotal_ngn", total_ngn)),
                int((breakdown or {}).get("shipping_ngn", 0)),
                int((breakdown or {}).get("vat_ngn", 0)),
                (breakdown or {}).get("shipping_zone"),
                data.customer_email,
                payment_status,
                payment_reference,
                payment_url,
                "pending",
            ),
        ).fetchone()
        if row:
            return _row_to_submission(row), True
    raise RuntimeError("Submission could not be saved")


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
    tenant_id: str, mission_id: str, submission_id: str, status: str, now: str,
    payment_status: str | None = None,
) -> dict[str, Any] | None:
    with db(tenant_id) as conn:
        before = conn.execute(
            f"SELECT {_COLUMNS} FROM hosted_submissions "
            "WHERE id=? AND tenant_id=? AND mission_id=?",
            (submission_id, tenant_id, mission_id)).fetchone()
        if not before:
            return None
        old = _row_to_submission(before)
        row = conn.execute(
            "UPDATE hosted_submissions SET status=?,"
            "payment_status=COALESCE(?,payment_status),updated_at=? "
            "WHERE id=? AND tenant_id=? AND mission_id=? "
            f"RETURNING {_COLUMNS}",
            (status, payment_status, now, submission_id, tenant_id, mission_id),
        ).fetchone()
        # Restore stock once on cancel; re-activating a cancelled order
        # reserves again and fails honestly if stock has gone.
        if _inventory_exists(conn) and old["status"] != "cancelled" and status == "cancelled":
            for item in old["items"]:
                conn.execute(
                    "UPDATE mission_inventory SET stock=stock+?,updated_at=? "
                    "WHERE tenant_id=? AND mission_id=? AND item_name=?",
                    (int(item.get("quantity") or 1), now, tenant_id, mission_id, item["name"]))
        elif _inventory_exists(conn) and old["status"] == "cancelled" and status != "cancelled":
            for item in old["items"]:
                qty = int(item.get("quantity") or 1)
                changed = conn.execute(
                    "UPDATE mission_inventory SET stock=stock-?,updated_at=? "
                    "WHERE tenant_id=? AND mission_id=? AND item_name=? AND stock>=?",
                    (qty, now, tenant_id, mission_id, item["name"], qty)).rowcount
                if changed != 1:
                    tracked = conn.execute(
                        "SELECT stock FROM mission_inventory WHERE tenant_id=? "
                        "AND mission_id=? AND item_name=?",
                        (tenant_id, mission_id, item["name"])).fetchone()
                    if tracked is not None:
                        raise ValueError(f"Only {int(tracked[0])} left of {item['name']}")
    return _row_to_submission(row) if row else None


def set_notification_status(tenant_id: str, submission_id: str, status: str) -> None:
    with db(tenant_id) as conn:
        conn.execute(
            "UPDATE hosted_submissions SET notification_status=? "
            "WHERE id=? AND tenant_id=?", (status, submission_id, tenant_id))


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
        document.querySelectorAll("#cart .row").forEach((row) => {
          const name = (row.querySelector("span")?.textContent || "").trim();
          const qty = Math.max(1, Number(row.dataset.qty || 1) || 1);
          if (name) counts[name] = (counts[name] || 0) + qty;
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
      const zoneEl = document.getElementById("shippingZone");
      if (zoneEl) details.shipping_zone = zoneEl.value;
      const timeEl = document.getElementById("custTime");
      if (timeEl && timeEl.value) details.preferred_time = timeEl.value;
      const notesEl = document.getElementById("custNotes");
      if (notesEl && notesEl.value.trim()) details.notes = notesEl.value.trim().slice(0, 500);
      if (button) { button.disabled = true; button.textContent = "Sending…"; }
      // One idempotency key per submit, reused on retry: a dropped or
      // truncated response retries safely and can never double-order.
      const payload = JSON.stringify({
        customer_name: text("custName"),
        phone: text("custPhone"),
        customer_email: text("custEmail") || null,
        items,
        scheduled_date: text("custDate") || null,
        details,
        idempotency_key: key(),
        website: ""
      });
      try {
        let response = null;
        let body = {};
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            response = await fetch(endpoint, {
              method: "POST",
              headers: {"Content-Type": "application/json"},
              body: payload
            });
            body = await response.json().catch(() => null);
            if (body !== null) break;
            // Truncated/non-JSON reply: retry with the same key.
            if (attempt === 2) body = {};
          } catch (netError) {
            if (attempt === 2) throw netError;
          }
          await new Promise((resolve) => setTimeout(resolve, 600 * (attempt + 1)));
        }
        if (!response.ok) throw new Error(body.detail || "Could not send. Please try again.");
        if (msg) {
          msg.textContent = (body.message || "Sent to the owner. Thank you.")
            + (body.total_ngn ? " Total ₦" + Number(body.total_ngn).toLocaleString() + "." : "")
            + (body.payment_reference ? " Reference " + body.payment_reference + "." : "");
          if (body.payment_url) {
            const pay = document.createElement("a");
            pay.href = body.payment_url; pay.target = "_blank"; pay.rel = "noopener";
            pay.textContent = " Pay securely with Paystack";
            pay.style.fontWeight = "800"; msg.appendChild(pay);
          }
        }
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


def whatsapp_link(phone: str, text: str = "") -> str | None:
    """wa.me link for a customer phone; Nigerian 0-prefixed -> 234."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("0") and len(digits) == 11:
        digits = "234" + digits[1:]
    if not 10 <= len(digits) <= 15:
        return None
    from urllib.parse import quote

    return f"https://wa.me/{digits}" + (f"?text={quote(text)}" if text else "")


def submission_analytics(
    submissions: list[dict[str, Any]], *, now: datetime | None = None
) -> dict[str, Any]:
    """Owner dashboard numbers from real submissions (cancelled excluded
    from revenue). Pure function: tenant scoping happens in the query."""
    moment = now or datetime.now(ZoneInfo("Africa/Lagos"))
    today = moment.date()
    week_start = today - timedelta(days=6)
    active = [s for s in submissions if s.get("status") != "cancelled"]

    def _day(s: dict[str, Any]) -> date | None:
        try:
            return datetime.fromisoformat(str(s.get("created_at"))).date()
        except ValueError:
            return None

    def _revenue(rows: list[dict[str, Any]]) -> int:
        return sum(int(s.get("total_ngn") or 0) for s in rows)

    today_rows = [s for s in active if _day(s) == today]
    week_rows = [s for s in active if (_day(s) or today) >= week_start]
    by_status: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    item_counts: dict[str, int] = {}
    for s in submissions:
        by_status[str(s.get("status"))] = by_status.get(str(s.get("status")), 0) + 1
        by_kind[str(s.get("kind"))] = by_kind.get(str(s.get("kind")), 0) + 1
    for s in active:
        for item in s.get("items") or []:
            name = str(item.get("name") or "")
            if name:
                item_counts[name] = item_counts.get(name, 0) + int(item.get("quantity") or 1)
    top_items = [
        {"name": name, "quantity": qty}
        for name, qty in sorted(item_counts.items(), key=lambda kv: -kv[1])[:5]
    ]
    return {
        "total_count": len(submissions),
        "pending_count": by_status.get("pending", 0),
        "confirmed_count": by_status.get("confirmed", 0),
        "done_count": by_status.get("done", 0),
        "cancelled_count": by_status.get("cancelled", 0),
        "orders_count": by_kind.get("order", 0),
        "bookings_count": by_kind.get("booking", 0),
        "revenue_total_ngn": _revenue(active),
        "revenue_today_ngn": _revenue(today_rows),
        "revenue_7d_ngn": _revenue(week_rows),
        "today_count": len(today_rows),
        "avg_value_ngn": (_revenue(active) // len(active)) if active else 0,
        "top_items": top_items,
    }
