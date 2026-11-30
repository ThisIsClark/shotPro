import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import engine_billing, engine_identity
from app.services.creem_service import creem_service
from app.services.trial_service import trial_store

ORIGIN = "https://formrefine.ai"
OWNER = "gefei:formrefine.ai:qa-member"
MONTHLY = "prod_qa_monthly"
YEARLY = "prod_qa_yearly"
BILLING = "/api/v1/payment"


class EngineCreemTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.temp = Path(temp)
        self.enterContext(patch.object(trial_store, "path", Path(temp) / "quota.sqlite"))
        self.enterContext(patch.multiple(
            settings, engine_auth_origin=ORIGIN, engine_creem_billing=True, upload_dir=self.temp / "uploads",
        ))
        self.enterContext(patch.multiple(
            creem_service, api_key="creem_fake_live_fixture", webhook_secret="test-only-signing-value",
            monthly_product_id=MONTHLY, yearly_product_id=YEARLY,
        ))
        self.verify = self.enterContext(patch.object(engine_identity, "verify_engine_member", new_callable=AsyncMock))
        self.verify.return_value = {"provider": "gefei", "id": OWNER}
        self.checkout = self.enterContext(patch.object(creem_service, "create_subscription_checkout", new_callable=AsyncMock))
        self.checkout.return_value = {"checkout_url": "https://checkout.example/qa", "checkout_id": "ch_qa"}
        self.validate = self.enterContext(patch.object(creem_service, "validate_subscription_product", new_callable=AsyncMock))
        self.validate.return_value = True
        self.cancel = self.enterContext(patch.object(creem_service, "cancel_subscription", new_callable=AsyncMock))
        self.cancel.return_value = True
        self.client = TestClient(app, base_url=ORIGIN)
        self.now = int(time.time() * 1000)

    def webhook(self, kind="subscription.paid", *, offset=0, owner=OWNER, signed=True,
                product=MONTHLY, mode="prod", path="/api/payment/webhook", checkout=False):
        subscription = {
            "id": "sub_qa", "mode": mode, "product": {"id": product},
            "current_period_end_date": self.now + 86_400_000,
        }
        obj = subscription
        if checkout:
            subscription = {key: value for key, value in subscription.items() if key != "current_period_end_date"}
            obj = {"mode": mode, "product": product, "subscription": subscription, "order": {"status": "paid"}}
        if owner:
            obj["metadata"] = {"user_id": owner}
        body = json.dumps({"eventType": kind, "created_at": self.now + offset, "object": obj})
        signature = hmac.new(creem_service.webhook_secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        return self.client.post(path, content=body, headers={"creem-signature": signature if signed else "invalid"})

    def entitlement(self):
        response = self.client.get(BILLING + "/entitlement")
        self.assertEqual(200, response.status_code, response.text)
        return response.json()

    def reserve(self, task):
        trial_store.reserve(task, None, OWNER, "fixture.mp4", "test-ip", meter_engine=True)

    def test_three_free_analyses_failed_reservation_released_and_delete_does_not_refund(self):
        trial_store.reserve("previous", None, OWNER, "fixture.mp4", "test-ip")
        self.assertEqual(3, self.entitlement()["credits_remaining"])
        for task in ("a", "b", "c"):
            self.reserve(task)
        with self.assertRaises(HTTPException) as exc:
            self.reserve("blocked")
        self.assertEqual(402, exc.exception.status_code)
        trial_store.finish("c", False)
        self.assertEqual(1, self.entitlement()["credits_remaining"])
        self.reserve("d")
        trial_store.finish("d", True)
        trial_store.delete("d")
        self.assertEqual(0, self.entitlement()["credits_remaining"])

    def test_checkout_uses_verified_member_correct_origin_and_waits_for_signed_payment(self):
        response = self.client.post(BILLING + "/subscribe", json={"billing_period": "yearly"}, headers={"Origin": ORIGIN})
        self.assertEqual(200, response.status_code, response.text)
        self.checkout.assert_awaited_once_with(
            user_id=OWNER, billing_period="yearly", user_email=None, origin=ORIGIN,
        )
        self.verify.reset_mock()
        self.assertEqual(401, self.webhook(signed=False, product=YEARLY).status_code)
        self.verify.assert_not_awaited()
        self.assertEqual(400, self.webhook(mode="test", product=YEARLY).status_code)
        self.assertFalse(self.entitlement()["is_unlimited"])
        self.assertEqual(200, self.webhook(product=YEARLY).status_code)
        self.assertEqual("early_adopter_yearly", self.entitlement()["subscription_plan"])
        self.assertEqual(409, self.client.post(BILLING + "/subscribe", json={"billing_period": "yearly"}).status_code)
        self.reserve("paid")
        self.assertEqual(3, self.entitlement()["credits_remaining"])
        self.verify.return_value = {"provider": "gefei", "id": OWNER + "-another"}
        self.assertFalse(self.entitlement()["is_unlimited"])

    def test_checkout_links_metadata_free_callbacks_and_stale_events_do_not_restore_access(self):
        self.assertEqual(503, self.webhook(owner=None).status_code)
        self.assertEqual(200, self.webhook("checkout.completed", checkout=True).status_code)
        self.assertFalse(self.entitlement()["is_unlimited"])
        self.assertEqual(200, self.webhook(owner=None, offset=1000).status_code)
        self.assertTrue(self.entitlement()["is_unlimited"])
        self.assertEqual(200, self.webhook("subscription.expired", owner=None, offset=3000).status_code)
        self.assertEqual(200, self.webhook(owner=None, offset=1000).status_code)
        self.assertFalse(self.entitlement()["is_unlimited"])

    def test_cancel_is_scoped_to_current_account_and_keeps_access_until_expiry(self):
        self.assertEqual(200, self.webhook().status_code)
        response = self.client.post(BILLING + "/cancel-subscription", headers={"Origin": ORIGIN})
        self.assertEqual(200, response.status_code, response.text)
        self.cancel.assert_awaited_once_with("sub_qa", mode="scheduled")
        self.assertEqual("scheduled_cancel", self.entitlement()["subscription_status"])
        self.assertTrue(self.entitlement()["is_unlimited"])
        self.verify.return_value = {"provider": "gefei", "id": OWNER + "-another"}
        self.assertEqual(404, self.client.post(BILLING + "/cancel-subscription").status_code)

    def test_disabled_feature_keeps_current_app_behaviour(self):
        with patch.object(settings, "engine_creem_billing", False):
            self.assertEqual(404, self.client.get(BILLING + "/entitlement").status_code)
            self.assertEqual(401, self.webhook(signed=False).status_code)
            with patch.object(engine_billing, "apply_event") as apply_event:
                self.assertEqual(503, self.webhook().status_code)
                apply_event.assert_not_called()
            self.assertIn('<meta name="formrefine-member-billing" content="disabled">', self.client.get("/app").text)
            self.reserve("legacy")

    def test_unverified_price_does_not_create_a_checkout(self):
        self.validate.return_value = False
        response = self.client.post(BILLING + "/subscribe", json={"billing_period": "monthly"}, headers={"Origin": ORIGIN})
        self.assertEqual(503, response.status_code)
        self.validate.assert_awaited_once_with("monthly")
        self.checkout.assert_not_awaited()

    def test_upload_cannot_bypass_exhausted_free_allowance(self):
        import cv2
        import numpy as np

        sample = self.temp / "short.mp4"
        writer = cv2.VideoWriter(str(sample), cv2.VideoWriter_fourcc(*"mp4v"), 10, (40, 40))
        self.assertTrue(writer.isOpened())
        writer.write(np.zeros((40, 40, 3), dtype=np.uint8))
        writer.release()
        for task in ("a", "b", "c"):
            self.reserve(task)
        response = self.client.post(
            "/api/v1/videos/upload?shooting_hand=right",
            files={"file": ("short.mp4", sample.read_bytes(), "video/mp4")},
            headers={"Origin": ORIGIN},
        )
        self.assertEqual(402, response.status_code, response.text)
        self.assertEqual([], list(settings.upload_dir.iterdir()))

    def test_payment_modes_are_bound_to_their_site(self):
        with patch.object(creem_service, "api_key", "creem_test_fixture"):
            self.assertFalse(engine_billing.ready())
            with patch.object(settings, "engine_auth_origin", "https://staging.formrefine.ai"):
                self.assertTrue(engine_billing.ready())
