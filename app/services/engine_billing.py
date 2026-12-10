"""Creem subscriptions and analysis allowance for GeFeiSites members."""
from datetime import datetime, timezone
import time
from urllib.parse import urlsplit

from fastapi import HTTPException

from ..config import settings
from .creem_service import creem_service
from . import waffo_service

FREE_ANALYSES = 3
WEBHOOK_PATHS = {"/api/v1/payment/webhook", "/api/payment/webhook"}
MEMBER_PATHS = {
    "/api/v1/payment/entitlement": "GET",
    "/api/v1/payment/subscribe": "POST",
    "/api/v1/payment/cancel-subscription": "POST",
}


def ready():
    return waffo_service.ready() if settings.waffo_billing_enabled else creem_ready()


def creem_ready():
    return bool(
        settings.engine_billing_enabled and settings.engine_session_origin
        and creem_service.api_key and creem_service.webhook_secret
        and creem_service.monthly_product_id and creem_service.yearly_product_id
        and creem_service.monthly_product_id != creem_service.yearly_product_id
        and (creem_service.mode == "prod") == (
            urlsplit(settings.engine_session_origin).hostname == "formrefine.ai"
        )
    )


def _member_prefix():
    host = urlsplit(settings.engine_session_origin or "").hostname
    return "gefei-staging:" if host == "staging.formrefine.ai" else f"gefei:{host}:"


def install_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS engine_subscriptions (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, plan TEXT NOT NULL,
        state TEXT NOT NULL, period_end REAL NOT NULL, event_at REAL NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS engine_free_analyses (
        task_id TEXT PRIMARY KEY, owner TEXT NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS engine_free_owner ON engine_free_analyses(owner)")
    db.execute("CREATE INDEX IF NOT EXISTS engine_subscription_owner ON engine_subscriptions(owner)")


def active_subscription(db, owner):
    return db.execute(
        """SELECT * FROM engine_subscriptions WHERE owner=? AND period_end>?
           AND state IN ('active', 'scheduled_cancel') ORDER BY period_end DESC LIMIT 1""",
        (owner, time.time()),
    ).fetchone()


def _remaining(db, owner):
    count = db.execute(
        """SELECT COUNT(*) FROM engine_free_analyses AS credits
           JOIN reports ON reports.id=credits.task_id
           WHERE credits.owner=? AND reports.state!='failed'""",
        (owner,),
    ).fetchone()[0]
    return max(0, FREE_ANALYSES - count)


def entitlement(db, owner):
    sub = active_subscription(db, owner)
    return {
        "credits_remaining": _remaining(db, owner),
        "is_unlimited": bool(sub),
        "subscription_plan": sub["plan"] if sub else None,
        "subscription_status": sub["state"] if sub else None,
        "current_period_end": datetime.fromtimestamp(sub["period_end"], timezone.utc).isoformat() if sub else None,
    }


def reserve_analysis(db, owner, task_id):
    if not ready():
        raise HTTPException(503, "Billing is temporarily unavailable.")
    if active_subscription(db, owner):
        return
    if not _remaining(db, owner):
        raise HTTPException(402, "No free analyses remaining. Subscribe to continue.")
    db.execute("INSERT INTO engine_free_analyses VALUES (?, ?)", (task_id, owner))


def _timestamp(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError):
            return 0
    if isinstance(value, (int, float)):
        return value / 1000 if value >= 10**12 else value
    return 0


def _product_id(value):
    return value.get("id") if isinstance(value, dict) else value


def apply_event(db, event):
    """Return whether the callback belongs to the engine billing flow."""
    kind = event.get("eventType")
    obj = event.get("object") or {}
    if not isinstance(obj, dict):
        return False

    checkout = kind == "checkout.completed"
    subscription = obj.get("subscription") if checkout else obj
    subscription = subscription if isinstance(subscription, dict) else {}
    sub_id = subscription.get("id")
    if not sub_id:
        return False
    previous = db.execute("SELECT * FROM engine_subscriptions WHERE id=?", (sub_id,)).fetchone()
    metadata = obj.get("metadata") or subscription.get("metadata") or {}
    owner = metadata.get("user_id") if isinstance(metadata, dict) else None
    is_member = isinstance(owner, str) and owner.startswith(_member_prefix())
    if not previous and not is_member:
        if not owner and kind == "subscription.paid" and _product_id(subscription.get("product")) in {
            creem_service.monthly_product_id, creem_service.yearly_product_id,
        }:
            raise HTTPException(503, "Waiting for the matching Creem checkout.")
        return False
    if previous and owner and owner != previous["owner"]:
        raise HTTPException(400, "Subscription owner mismatch.")
    if previous:
        owner = previous["owner"]

    if not creem_ready():
        raise HTTPException(503, "Billing is temporarily unavailable.")
    mode = obj.get("mode") or subscription.get("mode")
    # Some signed subscription events omit mode. The environment uses its own
    # signing secret and distinct product IDs.
    if mode is not None and mode != creem_service.mode:
        raise HTTPException(400, "Incorrect Creem mode.")

    event_at = _timestamp(event.get("created_at"))
    if event_at <= 0:
        raise HTTPException(400, "Creem event timestamp is required.")

    product_id = _product_id(subscription.get("product") or obj.get("product"))
    plans = {
        creem_service.monthly_product_id: "early_adopter_monthly",
        creem_service.yearly_product_id: "early_adopter_yearly",
    }
    plan = plans.get(product_id) if product_id else previous["plan"] if previous else None
    if not plan or (previous and previous["plan"] != plan):
        raise HTTPException(400, "Unknown Creem subscription product.")

    timestamps = subscription.get("current_period_end_date") or subscription.get("current_period_end")
    period_end = _timestamp(timestamps)
    paid_checkout = checkout and (obj.get("order") or {}).get("status") == "paid"
    if kind == "subscription.paid" and not period_end:
        raise HTTPException(400, "Paid subscription lacks a billing period.")
    if kind == "subscription.paid" or (paid_checkout and period_end):
        state = "active"
    elif checkout:
        if previous:
            return True
        # Persist the member link for later events that omit checkout metadata.
        state = "pending"
        period_end = 0
        event_at = 0
    elif kind == "subscription.scheduled_cancel":
        state = "scheduled_cancel"
    elif kind in {"subscription.canceled", "subscription.expired", "subscription.paused"}:
        state = "inactive"
    else:
        return True

    if previous:
        if previous["state"] == "scheduled_cancel" and state == "active" and previous["event_at"] >= event_at:
            if period_end > previous["period_end"]:
                db.execute("UPDATE engine_subscriptions SET period_end=? WHERE id=?", (period_end, sub_id))
            return True
        if previous["event_at"] > event_at or (
            previous["event_at"] == event_at and previous["state"] != "active" and state == "active"
        ):
            return True
        if state == "scheduled_cancel" and previous["state"] == "inactive":
            return True
        if not period_end or state == "scheduled_cancel":
            period_end = previous["period_end"]
    elif state == "scheduled_cancel":
        # A cancellation notice alone is insufficient proof of payment.
        period_end = 0

    db.execute(
        """INSERT INTO engine_subscriptions VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET state=excluded.state,
               period_end=excluded.period_end, event_at=excluded.event_at""",
        (sub_id, owner, plan, state, period_end, event_at),
    )
    return True
