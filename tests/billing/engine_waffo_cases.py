import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import settings
from app.main import app
from app.services import engine_identity, waffo_service
from app.services.trial_service import trial_store

ORIGIN = "https://formrefine.ai"
OWNER = "gefei:formrefine.ai:fixture-user"
PAYMENT = "/api/v1/payment"
STORE = "STO_fixture"


class WaffoCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public = cls.key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ).decode()
        cls.private = cls.key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(trial_store, "path", Path(tmp) / "reports.sqlite"))
        self.enterContext(patch.multiple(
            settings, engine_auth_origin=ORIGIN, engine_waffo_billing=True, engine_creem_billing=False,
            waffo_mode="prod", waffo_merchant_id="MER_fixture", waffo_store_id=STORE,
            waffo_private_key=SecretStr(self.private), waffo_monthly_product_id="PROD_month",
            waffo_yearly_product_id="PROD_year",
        ))
        self.enterContext(patch.dict(waffo_service.WAFFO_WEBHOOK_KEYS, {"prod": self.public}))
        identity = self.enterContext(patch.object(engine_identity, "verify_engine_member", new_callable=AsyncMock))
        identity.return_value = {"provider": "gefei", "id": OWNER}
        self.client = TestClient(app, base_url=ORIGIN)
        self.now = datetime.now(timezone.utc)
        self.price = "79.9"
        self.remote_mode = "prod"
        self.calls = []
        cls = httpx.AsyncClient
        self.enterContext(patch.object(httpx, "AsyncClient", side_effect=lambda **kw: cls(
            **kw, transport=httpx.MockTransport(self.provider),
        )))

    def provider(self, request):
        route = request.url.path
        body = json.loads(request.content)
        self.calls.append((route, body))
        digest = base64.b64encode(hashlib.sha256(request.content).digest()).decode()
        signed = f"POST\n{route}\n{request.headers['X-Timestamp']}\n{digest}".encode()
        self.key.public_key().verify(base64.b64decode(request.headers["X-Signature"]),
                                     signed, padding.PKCS1v15(), hashes.SHA256())
        if route == "/v1/graphql":
            self.assertEqual(STORE, body["variables"]["storeId"])
            data = {"store": {"id": STORE}, "subscriptionProducts": [
                {"id": "PROD_year", "billingPeriod": "yearly", "status": "active", "prices": [
                    {"currency": "USD", "priceInfo": {"amount": self.price, "taxCategory": "saas"}},
                ]},
            ]}
        elif route.endswith("/checkout/create-session"):
            self.assertTrue(request.headers["X-Idempotency-Key"])
            self.assertEqual({"amount": "79.90", "taxCategory": "saas"}, body["priceSnapshot"])
            self.assertFalse(body["withTrial"])
            data = {"checkoutUrl": "https://pancake.waffo.ai/store/demo/checkout/cs_fixture", "sessionId": "cs_fixture",
                    "expiresAt": (self.now + timedelta(minutes=15)).isoformat()}
        elif route.endswith("/auth/issue-session-token"):
            self.assertEqual(waffo_service.buyer_identity(OWNER), body["buyerIdentity"])
            self.assertLessEqual(len(body["buyerIdentity"]), 64)
            data = {"token": "fixture-token"}
        else:
            self.assertTrue(route.endswith("/subscription-order/cancel-order"))
            self.assertEqual("ORD_fixture", body["orderId"])
            data = {"status": "canceling"}
        return httpx.Response(200, json={"data": data}, headers={"X-Waffo-Environment": self.remote_mode})

    def subscribe(self, origin=ORIGIN):
        return self.client.post(PAYMENT + "/subscribe", headers={"Origin": origin}, json={"billing_period": "yearly"})

    def entitlement(self):
        response = self.client.get(PAYMENT + "/entitlement")
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def event(self, name, reference, *, mode="prod", store=STORE, owner=OWNER, offset=0, age=0):
        body = json.dumps({
            "eventId": name + str(offset), "eventType": "subscription." + name,
            "timestamp": (self.now + timedelta(seconds=offset)).isoformat(), "storeId": store, "mode": mode,
            "data": {
                "orderId": "ORD_fixture", "orderMerchantExternalId": reference,
                "merchantProvidedBuyerIdentity": waffo_service.buyer_identity(owner), "billingPeriod": "yearly",
                "currentPeriodEnd": (self.now + timedelta(days=365)).date().isoformat(),
            },
        }).encode()
        ts = str(int(time.time() * 1000 - age * 60_000))
        signature = self.key.sign(ts.encode() + b"." + body, padding.PKCS1v15(), hashes.SHA256())
        return self.client.post(waffo_service.WEBHOOK_PATH, content=body,
                                headers={"X-Waffo-Signature": f"t={ts},v1={base64.b64encode(signature).decode()}"})

    def test_checkout_activation_retry_and_cancellation(self):
        response = self.subscribe()
        self.assertEqual(200, response.status_code, response.text)
        url = urlsplit(response.json()["checkout_url"])
        self.assertEqual(("", "token=fixture-token"), (url.query, url.fragment))
        ref = self.calls[1][1]["orderMerchantExternalId"]
        self.assertEqual(200, self.subscribe().status_code)
        self.assertEqual(1, sum(route.endswith("/checkout/create-session") for route, _ in self.calls))
        self.assertFalse(self.entitlement()["is_unlimited"])
        self.assertEqual(401, self.event("activated", ref, age=46).status_code)
        self.assertEqual(403, self.event("activated", ref, mode="test").status_code)
        self.assertEqual(403, self.event("activated", ref, store="STO_other").status_code)
        self.assertEqual(400, self.event("activated", ref, owner="other").status_code)
        for _ in range(2):
            self.assertEqual(200, self.event("activated", ref).status_code)
        self.assertTrue(self.entitlement()["is_unlimited"])
        with trial_store.db() as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM waffo_events").fetchone()[0])
        self.assertEqual(409, self.subscribe().status_code)
        canceled = self.client.post(PAYMENT + "/cancel-subscription", headers={"Origin": ORIGIN})
        self.assertEqual(200, canceled.status_code, canceled.text)
        self.assertEqual("scheduled_cancel", self.entitlement()["subscription_status"])
        self.assertEqual(200, self.event("canceled", ref, offset=10).status_code)
        self.assertEqual(200, self.event("renewed", ref, offset=5).status_code)
        self.assertFalse(self.entitlement()["is_unlimited"])

    def test_wrong_origin_price_and_gateway_environment_fail_before_creating_session(self):
        self.assertEqual(403, self.subscribe("https://elsewhere.example").status_code)
        self.remote_mode = "test"
        self.assertEqual(502, self.subscribe().status_code)
        self.remote_mode = "prod"
        self.price = "49.00"
        self.assertEqual(503, self.subscribe().status_code)
        self.assertEqual(["/v1/graphql", "/v1/graphql"], [route for route, _ in self.calls])

    def test_webhook_can_be_verified_before_checkout_is_enabled(self):
        with patch.object(settings, "engine_waffo_billing", False):
            self.assertEqual(404, self.subscribe().status_code)
            self.assertEqual(401, self.client.post(waffo_service.WEBHOOK_PATH, content=b"{}").status_code)
            self.assertEqual(200, self.event("activated", "foreign-test-reference").status_code)
        with patch.object(settings, "waffo_mode", "test"):
            self.assertEqual(404, self.subscribe().status_code)
            self.assertEqual(404, self.client.post(waffo_service.WEBHOOK_PATH, content=b"{}").status_code)
