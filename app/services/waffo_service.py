"""Waffo Pancake hosted subscription checkout and signed entitlement updates."""
import base64
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException

from ..config import settings
from .creem_service import EARLY_ADOPTER_MONTHLY_PRICE, EARLY_ADOPTER_YEARLY_PRICE
from .trial_service import trial_store

WEBHOOK_PATH = "/api/v1/payment/waffo/webhook"
# Registered HTTP webhook verification keys from @waffo/pancake-ts 0.30.0.
WAFFO_WEBHOOK_KEYS = {
    'test': """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAxnmRY6yMMA3lVqmAU6ZG
b1sjL/+r/z6E+ZjkXaDAKiqOhk9rpazni0bNsGXwmftTPk9jy2wn+j6JHODD/WH/
SCnSfvKkLIjy4Hk7BuCgB174C0ydan7J+KgXLkOwgCAxxB68t2tezldwo74ZpXgn
F49opzMvQ9prEwIAWOE+kV9iK6gx/AckSMtHIHpUesoPDkldpmFHlB2qpf1vsFTZ
5kD6DmGl+2GIVK01aChy2lk8pLv0yUMu18v44sLkO5M44TkGPJD9qG09wrvVG2wp
OTVCn1n5pP8P+HRLcgzbUB3OlZVfdFurn6EZwtyL4ZD9kdkQ4EZE/9inKcp3c1h4
xwIDAQAB
-----END PUBLIC KEY-----""",
    'prod': """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAz+xApdTIb4ua+DgZKQ54
iBsD82ybyhGCLRETONW4Jgbb3A8DUM1LqBk6r/CmTOCHqLalTQHNigvP3R5zkDNX
iRJz6gA4MJ/+8K0+mnEE2RISQzN+Qu65TNd6svb+INm/kMaftY4uIXr6y6kchtTJ
dwnQhcKdAL2v7h7IFnkVelQsKxDdb2PqX8xX/qwd01iXvMcpCCaXovUwZsxH2QN5
ZKBTseJivbhUeyJCco4fdUyxOMHe2ybCVhyvim2uxAl1nkvL5L8RCWMCAV55LLo0
9OhmLahz/DYNu13YLVP6dvIT09ZFBYU6Owj1NxdinTynlJCFS9VYwBgmftosSE1U
dwIDAQAB
-----END PUBLIC KEY-----""",
}
CHECKOUT_TTL = 900
API_ORIGIN = "https://api.waffo.ai"
PRICES = {"monthly": f"{EARLY_ADOPTER_MONTHLY_PRICE:.2f}", "yearly": f"{EARLY_ADOPTER_YEARLY_PRICE:.2f}"}
EVENT_STATES = {
    "subscription.activated": "active",
    "subscription.renewed": "active",
    "subscription.recovered": "active",
    "subscription.uncanceled": "active",
    "subscription.canceling": "scheduled_cancel",
    "subscription.canceled": "inactive",
}


def ready():
    month, year = settings.waffo_monthly_product_id, settings.waffo_yearly_product_id
    return (
        settings.waffo_billing_enabled
        and re.fullmatch(r"MER_[A-Za-z0-9]+", settings.waffo_merchant_id) is not None
        and re.fullmatch(r"STO_[A-Za-z0-9]+", settings.waffo_store_id) is not None
        and bool(settings.waffo_private_key.get_secret_value())
        and month != year
        and all(re.fullmatch(r"PROD_[A-Za-z0-9]+", product) for product in (month, year))
    )


def buyer_identity(owner):
    # Waffo limits the buyer identity to 64 characters.
    return "fr-" + base64.urlsafe_b64encode(hashlib.sha256(owner.encode()).digest()).decode().rstrip("=")


async def api_request(path, payload, *, idempotency_key=None):
    raw_key = settings.waffo_private_key.get_secret_value().strip().replace("\\n", "\n")
    if not raw_key.startswith("-----BEGIN"):
        raw_key = "-----BEGIN PRIVATE KEY-----\n" + raw_key + "\n-----END PRIVATE KEY-----"
    body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    body_hash = base64.b64encode(hashlib.sha256(body).digest()).decode()
    canonical = f"POST\n{path}\n{timestamp}\n{body_hash}".encode()
    try:
        key = serialization.load_pem_private_key(raw_key.encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("Expected RSA private key")
        signature = key.sign(canonical, padding.PKCS1v15(), hashes.SHA256())
        headers = {
            "Content-Type": "application/json",
            "X-Merchant-Id": settings.waffo_merchant_id,
            "X-Timestamp": timestamp,
            "X-Signature": base64.b64encode(signature).decode(),
        }
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(API_ORIGIN + path, headers=headers, content=body)
        response.raise_for_status()
        if response.headers.get("X-Waffo-Environment") != settings.waffo_mode_for_site:
            raise ValueError("Unexpected Waffo environment")
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("errors") or not isinstance(envelope.get("data"), dict):
            raise ValueError("Invalid Waffo response")
        return envelope["data"]
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        raise HTTPException(502, "Could not verify the payment provider's response.") from exc


async def catalog():
    data = await api_request("/v1/graphql", {
        "query": """query ($storeId: String!) {
            store(id: $storeId) { id }
            subscriptionProducts(storeId: $storeId) {
                id billingPeriod status prices { currency priceInfo { amount taxCategory } }
            }
        }""",
        "variables": {"storeId": settings.waffo_store_id},
    })
    if ((data.get("store") or {}).get("id") != settings.waffo_store_id
            or not isinstance(data.get("subscriptionProducts"), list)):
        raise HTTPException(502, "Could not verify the Waffo store.")
    return data["subscriptionProducts"]


def matches_price(product, period):
    if product.get("billingPeriod") != period or product.get("status") != "active":
        return False
    for price in product.get("prices") or []:
        if price.get("currency") == "USD":
            info = price.get("priceInfo") or {}
            try:
                return info.get("taxCategory") == "saas" and Decimal(info["amount"]) == Decimal(PRICES[period])
            except (InvalidOperation, KeyError, TypeError):
                return False
    return False


def event_timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def install_tables(db):
    db.execute("""CREATE TABLE IF NOT EXISTS waffo_checkouts (
        reference TEXT PRIMARY KEY, store TEXT NOT NULL, mode TEXT NOT NULL,
        owner TEXT NOT NULL, period TEXT NOT NULL, product TEXT NOT NULL, expires REAL NOT NULL,
        order_id TEXT, checkout_url TEXT, session_id TEXT, UNIQUE (store, mode, order_id)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS waffo_checkout_owner
        ON waffo_checkouts(store, mode, owner, expires)""")
    db.execute("""CREATE TABLE IF NOT EXISTS waffo_events (
        store TEXT NOT NULL, mode TEXT NOT NULL, kind TEXT NOT NULL, event_id TEXT NOT NULL,
        PRIMARY KEY (store, mode, kind, event_id)
    )""")


async def create_checkout(owner, period):
    from .engine_billing import active_subscription

    mode, store = settings.waffo_mode_for_site, settings.waffo_store_id
    product_id = getattr(settings, f"waffo_{period}_product_id")
    products = await catalog()
    if not any(p.get("id") == product_id and matches_price(p, period) for p in products):
        raise HTTPException(503, "Could not verify this plan's price.")
    now = time.time()
    with trial_store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if active_subscription(db, owner):
            raise HTTPException(409, "You already have an active subscription.")
        attempt = db.execute(
            """SELECT * FROM waffo_checkouts WHERE store=? AND mode=? AND owner=?
               AND expires>? AND order_id IS NULL ORDER BY expires DESC LIMIT 1""",
            (store, mode, owner, now),
        ).fetchone()
        if attempt and (attempt["period"] != period or attempt["product"] != product_id):
            raise HTTPException(409, "Another checkout is still open. Finish it or wait for it to expire.")
        reference = attempt["reference"] if attempt else "formrefine-" + uuid4().hex
        if not attempt:
            db.execute("""INSERT INTO waffo_checkouts(reference, store, mode, owner, period, product, expires)
                          VALUES (?, ?, ?, ?, ?, ?, ?)""",
                       (reference, store, mode, owner, period, product_id, now + CHECKOUT_TTL + 30))

    if attempt and attempt["checkout_url"]:
        checkout_url, session_id = attempt["checkout_url"], attempt["session_id"]
    else:
        session = await api_request("/v1/actions/checkout/create-session", {
            "productId": product_id,
            "currency": "USD",
            "priceSnapshot": {"amount": PRICES[period], "taxCategory": "saas"},
            "successUrl": settings.engine_session_origin + "/app?payment=success",
            "expiresInSeconds": CHECKOUT_TTL,
            "withTrial": False,
            "allowPromotionCodes": False,
            "orderMerchantExternalId": reference,
        }, idempotency_key=settings.waffo_merchant_id + "-" + reference)
        try:
            checkout_url, session_id = session["checkoutUrl"], session["sessionId"]
            checkout = urlsplit(checkout_url)
            expires = event_timestamp(session["expiresAt"])
            if (checkout.scheme != "https" or checkout.netloc not in {"checkout.waffo.ai", "pancake.waffo.ai"}
                    or checkout.fragment or not re.fullmatch(r"cs_[A-Za-z0-9-]+", session_id)
                    or expires <= now):
                raise ValueError("Invalid hosted checkout")
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(502, "Waffo did not return a valid hosted checkout.") from exc
        with trial_store.db() as db:
            db.execute("""UPDATE waffo_checkouts SET checkout_url=?, session_id=?, expires=?
                          WHERE reference=?""", (checkout_url, session_id, expires, reference))

    token_data = await api_request("/v1/actions/auth/issue-session-token", {
        "productId": product_id, "buyerIdentity": buyer_identity(owner),
    })
    token = token_data.get("token")
    if not isinstance(token, str) or not token:
        raise HTTPException(502, "Waffo did not return a buyer session.")
    checkout = urlsplit(checkout_url)
    query = [(key, value) for key, value in parse_qsl(checkout.query) if key != "test"]
    if mode == "test":
        query.append(("test", "true"))
    return {
        "checkout_url": urlunsplit(checkout._replace(query=urlencode(query), fragment=urlencode({"token": token}))),
        "checkout_id": session_id,
    }


async def cancel_subscription(subscription_id):
    # Confirm the credential environment with a read before issuing a cancellation.
    await catalog()
    order_id = subscription_id.split(":", 2)[2]
    await api_request("/v1/actions/subscription-order/cancel-order", {"orderId": order_id},
                      idempotency_key=settings.waffo_merchant_id + "-cancel-" + uuid4().hex)


def verify_webhook(body, header, mode):
    try:
        fields = dict(piece.strip().split("=", 1) for piece in header.split(","))
        elapsed = time.time() * 1000 - int(fields["t"])
        if elapsed > 45 * 60 * 1000 or elapsed < -60 * 1000:
            return False
        signature = base64.b64decode(fields["v1"], validate=True)
        key = serialization.load_pem_public_key(WAFFO_WEBHOOK_KEYS[mode].encode())
        key.verify(signature, fields["t"].encode() + b"." + body, padding.PKCS1v15(), hashes.SHA256())
        return True
    except (KeyError, ValueError, InvalidSignature):
        return False


def apply_event(db, event):
    kind, data = event.get("eventType"), event.get("data")
    if not isinstance(kind, str) or kind not in EVENT_STATES or not isinstance(data, dict):
        return
    reference = data.get("orderMerchantExternalId")
    if not isinstance(reference, str):
        return
    store, mode = event["storeId"], event["mode"]
    attempt = db.execute("SELECT * FROM waffo_checkouts WHERE reference=? AND store=? AND mode=?",
                         (reference, store, mode)).fetchone()
    if not attempt:
        return
    order_id, event_id = data.get("orderId"), event.get("eventId")
    if (not isinstance(order_id, str) or not re.fullmatch(r"ORD_[A-Za-z0-9]+", order_id)
            or not isinstance(event_id, str) or not event_id
            or data.get("merchantProvidedBuyerIdentity") != buyer_identity(attempt["owner"])
            or data.get("billingPeriod") != attempt["period"]):
        raise HTTPException(400, "Waffo order does not match this checkout.")
    if attempt["order_id"] and attempt["order_id"] != order_id:
        raise HTTPException(409, "Checkout already belongs to a different order.")
    try:
        event_at = event_timestamp(event.get("timestamp"))
        period_end = event_timestamp(data.get("currentPeriodEnd")) if data.get("currentPeriodEnd") else 0
    except (ValueError, OverflowError) as exc:
        raise HTTPException(400, "Invalid Waffo subscription period.") from exc
    state = EVENT_STATES[kind]
    if state != "inactive" and not period_end:
        raise HTTPException(400, "Waffo subscription period is required.")
    cursor = db.execute("INSERT OR IGNORE INTO waffo_events VALUES (?, ?, ?, ?)", (store, mode, kind, event_id))
    if not cursor.rowcount:
        return
    db.execute("UPDATE waffo_checkouts SET order_id=? WHERE reference=?", (order_id, reference))
    db.execute("""INSERT INTO engine_subscriptions VALUES (?, ?, ?, ?, ?, ?)
                  ON CONFLICT(id) DO UPDATE SET state=excluded.state,
                      period_end=excluded.period_end, event_at=excluded.event_at
                  WHERE excluded.event_at > engine_subscriptions.event_at
                     OR (excluded.event_at = engine_subscriptions.event_at AND excluded.state = 'inactive')""",
               (f"waffo:{mode}:{order_id}", attempt["owner"], "early_adopter_" + attempt["period"],
                state, period_end, event_at))
