from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

import httpx

from app.commerce import CommerceService
from app.config import Settings
from app.database import Database
from app.domain import InvalidInputError
from app.max_transport import MaxIncomingEvent
from app.payments import PaymentError, build_payment_service
from app.retention_gate import RetentionRestoreBlocked, screen_restore
from app.robokassa import RobokassaError
from app.sprint39 import Sprint39, cumulative_value, increment, iso
from app.sprint39_max import purchases_action
from app.sprint39_operator import dispatch, schedule_reminders


class Sprint39Tests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(self.root / "database" / "photo_bot.sqlite3")
        self.time = datetime(2026, 12, 1, 19, 59, tzinfo=timezone.utc)  # 23:59 Samara
        self.s = Sprint39(self.db, lambda: self.time)
        self.settings = Settings("", "fixture-model", "test", self.root, payments_enabled=True, payment_provider="robokassa",
            robokassa_mode="sandbox", robokassa_merchant_login="fixture",
            robokassa_password1="fixture-one", robokassa_password2="fixture-two",
            robokassa_password3="fixture-three", payment_webhook_enabled=True)
        self.pay = build_payment_service(self.settings, self.db)
        self.pay.clock = self.s.now
        self.pay.commerce.clock = self.s.now
        self.account("owner", "first")
        self.account("other", "second")

    def account(self, uid, subject, new_terms=False):
        with self.db.transaction() as c:
            c.execute("INSERT INTO users(id,platform,platform_user_id,created_at) VALUES(?,'max',?,?)", (uid, subject, iso(self.time)))
            CommerceService(self.db, self.s.now, grant_terms_enabled=new_terms).ensure_initial_grant(c, uid, new_user=True)

    def doc(self, kind, version="2.0"):
        digest = hashlib.sha256(f"{kind}:{version}".encode()).hexdigest()
        return self.s.register(kind, version, digest, f"https://ravuna.ru/legal/archive/{digest}/{kind}.html")

    def checkout(self, key, uid="owner"):
        return self.pay.create_order(uid, None, key, account_purchase=True)

    def attempt(self, ident):
        now = iso(self.time)
        with self.db.transaction() as c:
            c.execute("""INSERT OR IGNORE INTO demo_sessions(id,user_id,source_file_path,source_sha256,status,
                started_at,expires_at,max_generations,created_at,updated_at)
                VALUES('fixture-session','owner','fixture.png','fixture','active',?,?,2,?,?)""",
                      (now, iso(self.time + timedelta(days=1)), now, now))
            c.execute("""INSERT INTO generation_attempts(id,idempotency_key,session_id,user_id,prompt,status,
                started_at,provider,model,source_path,created_at) VALUES(?,?,'fixture-session','owner','fixture',
                'processing',?,'fake','fake','fixture.png',?)""", (ident, ident, now, now))

    def pay_order(self, order):
        with self.db.transaction() as c:
            c.execute("UPDATE payment_orders SET status='paid',paid_at=? WHERE id=?", (iso(self.time), order.id))
            self.pay.commerce.grant_continuation_pack(c, user_id=order.user_id,
                payment_order_id=order.id, payment_intent_id=None)

    def case(self, order, key, kind="refund", reason="unused"):
        self.s.draft("first", order.public_token, kind, reason)
        return self.s.file_case("first", key, "Синтетическое обращение")

    def test_equal_rounded_total_has_no_drift_across_every_unit(self):
        for price, units, two_used in ((4900, 3, 1633), (49000, 33, 46030), (199000, 150, 196347)):
            self.assertEqual(cumulative_value(price, units, units - 2), two_used)
            for step in (1, 2, 7):
                paid = prior = 0
                while prior < units:
                    n = min(step, units - prior)
                    paid += increment(price, units, prior, n, paid)
                    prior += n
                    self.assertEqual(paid, cumulative_value(price, units, prior))

    def test_independent_decisions_stale_callback_and_legacy_unchanged(self):
        offer, pd, ai = (self.doc(k) for k in ("offer", "personal_data", "external_ai"))
        with self.db.transaction() as c:
            c.execute("INSERT INTO legal_consents VALUES('max','first',1,1,1,1,1,?)", (iso(self.time),))
        self.s.decide("first", offer, "accept", "separate-offer")
        with self.assertRaises(InvalidInputError):
            self.s.own_ticket("first", "no-pd")
        self.s.decide("first", pd, "accept", "only-pd")
        self.s.decide("first", ai, "accept", "only-ai")
        self.s.own_ticket("first", "photo-basis")
        self.assertIsNone(self.s.consume_ticket("second"))
        self.assertEqual(self.s.consume_ticket("first"), "photo-basis")
        self.assertIsNone(self.s.consume_ticket("first"))
        self.s.own_ticket("first", "photo-basis-2")
        self.s.decide("first", pd, "revoke", "withdraw")
        self.assertTrue(self.s.offer_current("first"))
        self.assertIsNone(self.s.consume_ticket("first"))
        self.doc("personal_data", "2.1")
        with self.assertRaises(InvalidInputError):
            self.s.decide("first", pd, "accept", "stale")
        with self.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM legal_consents WHERE offer_accepted=1").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM s39_legal_event").fetchone()[0], 4)

    def test_terms_frozen_on_checkout_and_old_grants_not_changed(self):
        old = self.checkout("before-activation")
        terms = replace(self.settings, legal_v2_enabled=True, grant_terms_enabled=True)
        self.pay.settings = terms
        with self.assertRaises(PaymentError):
            self.checkout("unaccepted", "other")
        self.s.decide("first", self.doc("offer"), "accept", "ok-offer")
        self.pay_order(old)  # old order confirmed after the new policy switch
        new = self.checkout("after-activation")
        self.pay_order(new)
        self.account("welcome", "new", new_terms=True)
        with self.db.transaction() as c:
            CommerceService(self.db, self.s.now, grant_terms_enabled=True).adjust_generation_credits(
                c, user_id="owner", delta=2, reason="referral_first_success", idempotency_key="fixture-referral")
        with self.db.read() as c:
            rows = {r[0]:r[1] for r in c.execute("SELECT category,valid_until FROM s39_right_terms")}
            self.assertEqual(rows["purchase"], "2027-12-01T20:00:00+00:00")
            self.assertEqual(rows["welcome"], "2026-12-31T20:00:00+00:00")
            self.assertEqual(rows["referral"], "2027-03-01T20:00:00+00:00")
            self.assertFalse(c.execute("SELECT 1 FROM s39_checkout_terms WHERE order_id=?", (old.id,)).fetchone())
        self.time += timedelta(days=366)
        self.assertEqual(self.pay.commerce.balance("owner").available, 4)
        self.assertEqual(self.pay.commerce.entitlement_balance("owner").available, 1)

    def test_owned_purchases_and_single_case_with_private_admin_outbox(self):
        order = self.checkout("purchase")
        self.pay_order(order)
        self.assertIsNone(self.s.order("second", order.public_token))
        view = purchases_action(self.s, "first", f"s39p:order:{order.public_token}", "ui")
        self.assertIn("Запросить возврат", [x.text for x in view.buttons])
        first = self.case(order, "first-submit")
        self.assertEqual(first, self.s.file_case("first", "first-submit"))
        self.assertEqual(first, self.case(order, "second-submit"))
        transport = Mock()
        for _ in range(2):
            dispatch(self.db, transport, "-99", enable_purchases=True, enable_reminders=False, enable_legal=False)
        transport.send_admin_purchase_message.assert_called_once()
        args = transport.send_admin_purchase_message.call_args.args
        self.assertEqual(args[0], "-99")
        self.assertNotIn("Синтетическое обращение", args[1])
        self.assertEqual(len(self.s.history("first", order.public_token)), 1)
        self.assertEqual(self.s.history("second", order.public_token), [])

    def test_refund_hold_wrong_provider_response_parallel_confirmation_and_npd(self):
        o = self.checkout("refund")
        self.pay_order(o)
        unrelated = self.checkout("other-package")
        self.pay_order(unrelated)
        case = self.case(o, "first")
        self.assertTrue(self.s.review(case, True))
        amount = self.s.approve(case, 1, 0)
        self.assertEqual(amount, 1633)
        self.assertEqual(self.pay.commerce.balance("owner").available, 4)
        self.assertEqual(self.pay.commerce.entitlement_balance("owner").available, 1)
        provider_id = str(uuid4())
        self.s.bind_provider(case, o.provider_invoice_id, provider_id)
        with self.assertRaises(InvalidInputError):
            self.s.reconcile(case, lambda _: (provider_id, "finished", amount + 1))
        self.assertEqual(self.s.order("first", o.public_token)["refunded_amount_minor"], 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(lambda _: self.s.reconcile(case, lambda _: (provider_id, "finished", amount)), range(2)))
        self.assertEqual(values, ["refunded", "refunded"])
        with self.assertRaises(InvalidInputError):
            self.s.mark_npd(case, "fixture-npd-1", amount, retained=3267)
        self.s.mark_npd(case, "fixture-npd-1", amount, retained=3267, replacement="fixture-npd-2")
        self.s.mark_npd(case, "fixture-npd-1", amount, retained=3267, replacement="fixture-npd-2")
        self.assertEqual(self.s.order("first", o.public_token)["available_credits"], 1)
        self.assertEqual(self.s.order("first", unrelated.public_token)["available_credits"], 2)
        remaining = self.case(o, "second")
        self.assertTrue(self.s.review(remaining, True))
        self.assertEqual(self.s.approve(remaining, 1, 1), 3267)
        second_provider = str(uuid4())
        with self.assertRaises(InvalidInputError):
            self.s.bind_provider(remaining, o.provider_invoice_id, provider_id)
        self.s.bind_provider(remaining, o.provider_invoice_id, second_provider)
        self.s.reconcile(remaining, lambda _: (second_provider, "finished", 3267))
        self.assertEqual(self.s.order("first", o.public_token)["refunded_amount_minor"], 4900)

    def test_reminder_outbox_uses_one_key_per_threshold_without_old_orders(self):
        self.pay.settings = replace(self.settings, legal_v2_enabled=True, grant_terms_enabled=True)
        self.s.decide("first", self.doc("offer"), "accept", "offer")
        order = self.checkout("reminder")
        self.pay_order(order)
        for days in (335, 335, 358, 358):
            schedule_reminders(self.db, self.time + timedelta(days=days))
        with self.db.read() as c:
            states = [r[0] for r in c.execute("SELECT state FROM s39_outbox WHERE key LIKE 'deadline:%' ORDER BY key")]
        self.assertEqual(states, ["skipped", "queued"])

    def test_fefo_prefers_dated_right_and_reservation_serializes_with_manual_hold(self):
        old = self.checkout("old-first")
        self.pay_order(old)
        self.time += timedelta(days=1)
        self.pay.settings = replace(self.settings, legal_v2_enabled=True, grant_terms_enabled=True)
        self.s.decide("first", self.doc("offer"), "accept", "offer")
        new = self.checkout("new-paid")
        self.pay_order(new)
        self.attempt("generation-current")
        with self.db.transaction() as c:
            self.pay.commerce.reserve_generation(c, user_id="owner", attempt_id="generation-current",
                                                idempotency_key="reserve")
            reserved = c.execute("""SELECT l.source_payment_order_id FROM generation_credit_reservations r
              JOIN generation_credit_lots l ON l.id=r.lot_id WHERE r.attempt_id='generation-current'""").fetchone()[0]
            self.assertEqual(reserved, new.id)
        case = self.case(new, "hold")
        self.s.review(case, True)
        with self.assertRaises(InvalidInputError):
            self.s.approve(case, 1, 0)
        with self.db.transaction() as c:
            reservation = c.execute("SELECT id FROM generation_credit_reservations WHERE attempt_id='generation-current'").fetchone()[0]
            self.pay.commerce.release_generation(c, reservation, reason="fixture")
        self.assertEqual(self.s.approve(case, 1, 0), 1633)
        self.attempt("generation-during-hold")
        with self.db.transaction() as c:
            self.pay.commerce.reserve_generation(c, user_id="owner", attempt_id="generation-during-hold",
                                                idempotency_key="reserve-during-hold")
            reserved = c.execute("""SELECT l.source_payment_order_id FROM generation_credit_reservations r
                JOIN generation_credit_lots l ON l.id=r.lot_id WHERE r.attempt_id='generation-during-hold'""").fetchone()
            self.assertNotEqual(reserved[0], new.id)

    def test_getstate_is_get_only_and_parses_exact_amount(self):
        provider_id = str(uuid4())
        provider = self.pay.provider
        payload = {"requestId": provider_id, "label": "finished", "amount": "16.330000"}
        def responder(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["id"], provider_id)
            return httpx.Response(200, json=payload)
        provider.close()
        provider.client = httpx.Client(transport=httpx.MockTransport(responder))
        self.addCleanup(provider.close)
        self.assertEqual(provider.verified_refund_status(provider_id), (provider_id, "finished", 1633))
        payload["amount"] = "16.331"
        with self.assertRaises(RobokassaError):
            provider.verified_refund_status(provider_id)

    def test_restore_guard_rejects_missing_hash_reintroduced_media_and_traversal(self):
        journal = self.root / "external-proof.json"
        path = self.root / "private_storage" / "users" / "fixture" / "file.jpg"
        path.parent.mkdir(parents=True)
        event = dict(id="fixture-operation", work="synthetic", occurred_at=iso(self.time), reason="retention",
                     system="fixture", category="media", subject_ref="fixture", evidence_ref="fixture",
                     paths=["private_storage/users/fixture/file.jpg"])
        def manifest():
            raw = json.dumps(dict(schema="ravuna-retention-evidence-v1", as_of=iso(self.time), events=[event])).encode()
            journal.write_bytes(raw)
            return hashlib.sha256(raw).hexdigest()
        digest = manifest()
        with self.assertRaises(RetentionRestoreBlocked):
            screen_restore(self.root, journal, "0" * 64)
        self.assertEqual(screen_restore(self.root, journal, digest)["events_checked"], 1)
        with self.assertRaises(RetentionRestoreBlocked):
            screen_restore(self.root, journal, digest, not_before=iso(self.time + timedelta(seconds=1)))
        path.write_bytes(b"synthetic-photo")
        with self.assertRaises(RetentionRestoreBlocked):
            screen_restore(self.root, journal, digest)
        event["paths"] = ["private_storage/users/fixture/../escape"]
        with self.assertRaises(RetentionRestoreBlocked):
            screen_restore(self.root, journal, manifest())

    def test_admin_review_requires_the_exact_chat_and_owner(self):
        from app.max_application import MaxApplication
        o = self.checkout("owner-only")
        self.pay_order(o)
        case = self.case(o, "owner-only-case")
        demo = Mock()
        demo.clock = self.s.now
        transport = Mock()
        app = MaxApplication(replace(self.settings, purchase_support_enabled=True, purchase_admin_chat_id="-99",
                                     max_owner_user_ids=("operator",)), self.db, demo, transport,
                             payment_service=self.pay)
        for i, subject, chat in ((1, "other", "-99"), (2, "operator", "-10"), (3, "operator", "-99")):
            app.handle(MaxIncomingEvent("message_callback", f"admin:{i}", subject, chat, i,
                                        callback_id=f"callback-{i}", callback_payload=f"s39a:review:{case}"))
            self.assertEqual(self.s.history("first", o.public_token)[0]["status"], "review" if i == 3 else "new")

    def test_quality_claim_may_be_approved_without_cancelling_unused_rights(self):
        o = self.checkout("quality")
        self.pay_order(o)
        case = self.case(o, "quality-claim", reason="quality")
        self.s.review(case, True)
        self.assertEqual(self.s.approve(case, 0, 0, quality_minor=500), 500)
        self.s.cancel_unsent_hold(case)
        self.assertEqual(self.s.order("first", o.public_token)["refunded_amount_minor"], 0)
        case = self.case(o, "quality-claim-2", reason="quality")
        self.s.review(case, True)
        self.s.approve(case, 0, 0, quality_minor=500)
        provider_id = str(uuid4())
        self.s.bind_provider(case, o.provider_invoice_id, provider_id)
        with self.assertRaises(InvalidInputError):
            self.s.cancel_unsent_hold(case)
        self.s.reconcile(case, lambda _: (provider_id, "finished", 500))
        order = self.s.order("first", o.public_token)
        self.assertEqual((order["refunded_amount_minor"], order["available_credits"], order["orig_available"]), (500, 2, 1))
