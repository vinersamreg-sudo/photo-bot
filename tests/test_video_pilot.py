import hashlib
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote_plus
from unittest.mock import Mock, patch

import httpx
from PIL import Image

from app.config import Settings
from app.admin_journal import AdminJournal, render_video_summary
from app.database import Database
from app.max_transport import MaxApiClient, MaxTransportError
from app.payment_webhook import PaymentWebhookServer
from app.payments import build_payment_service
from app.pd_consent import OFFER_REVISION, accept_offer, accepted, load_consent, record, revoke
from app.video_export import VideoExportError
from app.video_orders import ALERTS, CHECKOUTS, KINDS, SCHEMA, VideoCheckoutUnavailable, normalized_source
from app.video_privacy import REAL_TERMS_VERSION
from app.video_profiles import DEFAULT_PROFILE, PROFILE_CHOICES, PROFILES, generation_prompt, validate_audio
from app.video_provider import GeminiOmni, VideoProviderError, VideoResult


MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"


class VideoPilotTests(unittest.TestCase):
    def setUp(self):
        exporter_available = patch("app.video_orders.export_available", return_value=True)
        exporter_available.start()
        self.addCleanup(exporter_available.stop)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name)
        self.settings = Settings("", "fake", "test", self.base, payments_enabled=True,
                                 payment_provider="robokassa", robokassa_merchant_login="fixture",
                                 robokassa_password1="fixture-one", robokassa_password2="fixture-two",
                                 gemini_api_key="not-used",
                                 video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=60)
        self.settings.data_dir.mkdir()
        self.db = Database(self.settings.database_path)
        with self.db.transaction() as con:
            con.execute("""INSERT INTO users(id,platform,platform_user_id,created_at)
                           VALUES('u','max','test-owner','now')""")
        self.pay = build_payment_service(self.settings, self.db)
        self.jobs = self.pay.video
        self.now = datetime(2026, 12, 7, 23, 45, tzinfo=timezone.utc)
        self.jobs.clock = lambda: self.now
        self.addCleanup(self.pay.provider.close)
        self.source = self.settings.data_dir / "synthetic.png"
        Image.new("RGB", (400, 400), "blue").save(self.source)

    def order(self, kind="archive", **options):
        key = self.jobs.save_source(self.source)
        return self.jobs.create("u", kind, "Gentle movement", key,
                                agreed_at=self.jobs.clock().isoformat(), **options)

    def signed(self, row, amount="199.00", token=None):
        invoice, token = row["invoice_id"], token or row["token"]
        sig = hashlib.sha256(f"{amount}:{invoice}:fixture-two:Shp_order={token}".encode()).hexdigest()
        return {"InvId": str(invoice), "OutSum": amount, "Shp_order": token, "SignatureValue": sig}

    def real_policy(self, reviewed=None, subject="self_adult", live=False):
        offer_revision = OFFER_REVISION if live else "fixture-offer-v1"
        policy = json.dumps({"revision": "fixture-v1", "recipient": "Fixture provider",
                             "countries": "Fixture region", "processing_notice": "Fixture processing",
                             "transfer_notice": "Fixture transfer", "withdrawal_contact": "Fixture contact",
                             "offer_revision": offer_revision, "offer_notice": "Fixture offer",
                             "subjects": [subject], "reviewed_sources": reviewed or {},
                             "live_pilot_approved": live, "approval_reference": "test fixture"}).encode()
        (self.settings.data_dir / "video-transfer-policy.json").write_bytes(policy)
        digest = hashlib.sha256(policy).hexdigest()
        self.jobs.settings = replace(self.settings, video_real_photo_policy_sha256=digest,
                                     max_owner_user_ids=("test-owner",))
        stamp = self.now.isoformat()
        proof = {"revision": "fixture-v1", "policy_sha256": digest, "subject": subject,
                "buyer_adult_at": stamp, "rights_at": stamp, "processing_at": stamp, "transfer_at": stamp,
                "offer_revision": offer_revision, "offer_at": stamp}
        if live:
            data = json.dumps({"revision": "fixture-pd", "document_sha256": "a" * 64, "scopes": {
                "gemini_video": {"name": "Fixture", "countries": ["DE"]},
                "gemini_photo": {"name": "Fixture", "countries": ["DE"]},
                "openai_photo": {"name": "Fixture", "countries": ["DE"]},
            }}).encode()
            (self.settings.data_dir / "pd-consent-policy.json").write_bytes(data)
            self.jobs.settings = replace(self.jobs.settings, pd_consent_policy_sha256=hashlib.sha256(data).hexdigest())
            unified = load_consent(self.jobs.settings)
            record(self.db, "test-owner", unified, unified["sha256"], self.now)
            accept_offer(self.db, "test-owner", offer_revision, self.now)
            with self.db.read() as con:
                proof["pd_acceptance_id"] = accepted(con, "test-owner", unified, "gemini_video")
        return proof

    def live_settings(self):
        return replace(self.jobs.settings, app_env="production", robokassa_mode="production",
                       robokassa_production_approved=True, video_production_pilot=True,
                       max_owner_user_ids=("test-owner", "other-owner"), video_production_owner_user_id="test-owner",
                       video_gateway_approved=True, ai_gateway_url="https://127.0.0.1",
                       ai_gateway_ca="fixture-ca", ai_gateway_cert="fixture-cert", ai_gateway_key="fixture-key",
                       max_single_screen_ui_enabled=True,
                       max_poll_observe_only=False, payment_webhook_enabled=True, payment_webhook_listener_enabled=True)

    def live_service(self, settings):
        service = build_payment_service(settings, self.db, clock=lambda: self.now)
        self.addCleanup(service.provider.close)
        return service

    def test_live_pilot_is_owner_only_one_order_and_one_generation(self):
        sandbox = self.order()
        proof = self.real_policy(live=True)
        live = self.live_settings()
        service = self.live_service(live)
        self.jobs = service.video
        self.assertTrue(self.jobs.production and self.jobs.live_access())
        self.assertIsNone(self.jobs.accept(self.signed(sandbox)))
        self.assertIsNone(self.jobs.checkout_job(sandbox["token"]))
        with self.assertRaises(ValueError):
            self.order()  # No sandbox shortcut in production.
        with self.db.transaction() as con:
            con.execute("INSERT INTO users(id,platform,platform_user_id,created_at) VALUES('u2','max','other-owner','now')")
        key = self.jobs.save_source(self.source)
        with self.assertRaises(ValueError):
            self.jobs.create("u2", "archive", "Fixture", key, agreed_at=self.now.isoformat(), transfer_consent=proof)
        def place(_):
            try:
                return self.order(transfer_consent=proof)
            except VideoCheckoutUnavailable:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            created = [row for row in pool.map(place, range(2)) if row is not None]
        self.assertEqual(len(created), 1)
        row = created[0]
        fields = dict(self.jobs.form(row, "https://ravuna.ru").fields)
        self.assertEqual(fields["OutSum"], "199.00")
        self.assertNotIn("IsTest", fields)
        self.assertEqual(json.loads(unquote_plus(fields["Receipt"]))["items"][0]["sum"], 199)
        self.assertIsNone(self.jobs.owned("u2", row["token"]))
        route = "/payments/robokassa/result"
        listener = PaymentWebhookServer(service, "127.0.0.1", 0, route, on_paid=Mock())
        listener.start()
        self.addCleanup(listener.stop)
        with httpx.Client(base_url=f"http://127.0.0.1:{listener.bound_port}", trust_env=False) as client:
            form = client.get("/p/" + row["token"])
            self.assertIn('name="OutSum" value="199.00"', form.text)
            self.assertNotIn('name="IsTest"', form.text)
            self.assertEqual(client.get("/payment/success/" + row["token"]).status_code, 200)
            self.assertIsNone(self.jobs.claim())
            self.assertEqual(client.post(route, data=self.signed(row, "149.00")).status_code, 400)
            for _ in range(2):
                self.assertEqual(client.post(route, data=self.signed(row)).text, f"OK{row['invoice_id']}")
        listener.on_paid.assert_not_called()
        no_sales = self.live_service(replace(live, video_enabled=False)).video
        with self.assertRaises(ValueError):
            no_sales.form(row, "https://ravuna.ru")
        provider = Mock()
        provider.generate.return_value = VideoResult(MP4, {}, 420000, 2500)
        exporter = lambda source, target, _profile, _audio: target.write_bytes(source.read_bytes())
        no_sales.generate_one(provider, exporter=exporter)
        no_sales.recover()
        no_sales.generate_one(provider, exporter=exporter)
        provider.generate.assert_called_once()
        transport = Mock(return_value="fixture-delivery")
        no_sales.deliver_one(transport)
        no_sales.deliver_one(transport)
        self.assertEqual(transport.call_args.args[0], "test-owner")
        transport.assert_called_once()
        self.now += timedelta(days=1)
        self.jobs = self.live_service(live).video
        self.assertIsNone(place(None))
        with self.assertRaises(VideoCheckoutUnavailable):
            self.jobs.renew("u", row["token"])
        stats = AdminJournal(self.settings.database_path, self.base).video_summary()
        self.assertEqual((stats["live"], stats["gross"], stats["payments"], stats["metered"]), (True, 19900, 1, 420000))
        with self.db.read() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM continuation_pack_grants").fetchone()[0], 0)

    def test_live_pilot_preserves_late_signed_payment_after_disabling_every_video_flag(self):
        proof = self.real_policy(live=True)
        live = self.live_settings()
        self.jobs = self.live_service(live).video
        row = self.order(transfer_consent=proof)
        stopped = self.live_service(replace(live, video_enabled=False, video_production_pilot=False,
                                            video_provider_enabled=False, video_real_photo_policy_sha256="")).video
        self.assertTrue(stopped.production)
        with self.assertRaises(ValueError):
            stopped.form(row, "https://ravuna.ru")
        for _ in range(2):
            self.assertEqual(stopped.accept(self.signed(row)), (200, f"OK{row['invoice_id']}"))
        state = stopped.row(invoice=row["invoice_id"])
        self.assertEqual(state["state"], "review")
        self.assertTrue(state["paid_at"])
        self.assertIsNone(stopped.claim())

    def test_live_pilot_no_provision_with_unconfirmed_transfer_rules(self):
        self.real_policy(live=False)
        service = build_payment_service(self.live_settings(), Database(self.base / "fresh.sqlite3"))
        self.addCleanup(service.provider.close)
        self.assertIsNone(service.video)

    def test_global_withdrawal_blocks_egress_and_reacceptance_does_not_restart_old_order(self):
        proof = self.real_policy(live=True)
        live = self.live_settings()
        self.jobs = self.live_service(live).video
        row = self.order(transfer_consent=proof)
        self.assertEqual(self.jobs.accept(self.signed(row)), (200, f"OK{row['invoice_id']}"))
        with self.db.read() as con:
            self.assertEqual(accepted(con, "test-owner", load_consent(live), "openai_photo"),
                             proof["pd_acceptance_id"])
        revoke(self.db, "test-owner", self.now)
        policy = load_consent(live)
        self.assertTrue(record(self.db, "test-owner", policy, policy["sha256"], self.now))
        provider = Mock()
        self.jobs.generate_one(provider)
        provider.generate.assert_not_called()
        self.assertEqual(self.jobs.row(invoice=row["invoice_id"])["state"], "review")

    def test_real_photo_checkout_requires_all_consents_and_reviewed_guardian_source(self):
        # No real image: exercise the real-photo path with a synthetic fixture.
        key = self.jobs.save_source(self.source)
        digest = hashlib.sha256(normalized_source(self.source)).hexdigest()
        self.assertEqual(digest, hashlib.sha256(self.jobs._file(key, ".jpg").read_bytes()).hexdigest())
        proof = self.real_policy(subject="guardian")
        def place(consent):
            return self.jobs.create("u", "archive", "Fixture", key, agreed_at=self.now.isoformat(),
                                    transfer_consent=consent)
        with self.assertRaises(ValueError):
            place(proof)
        proof = self.real_policy({digest: "guardian"}, subject="guardian")
        for field in ("buyer_adult_at", "rights_at", "processing_at", "transfer_at", "offer_at"):
            incomplete = dict(proof)
            incomplete.pop(field)
            with self.assertRaises(ValueError):
                place(incomplete)
        row = place(proof)
        self.assertEqual(row["terms_version"], REAL_TERMS_VERSION)
        self.assertEqual(json.loads(row["transfer_consent"]), proof)
        self.assertEqual(dict(self.jobs.form(row, "https://ravuna.ru").fields)["OutSum"], "199.00")
        self.assertFalse(self.jobs.revoke_transfer("other", row["token"]))
        self.assertTrue(self.jobs.revoke_transfer("u", row["token"]))
        with self.assertRaises(ValueError):
            self.jobs.form(row, "https://ravuna.ru")
        self.assertEqual(self.jobs.accept(self.signed(row)), (200, f"OK{row['invoice_id']}"))
        self.assertEqual(self.jobs.accept(self.signed(row)), (200, f"OK{row['invoice_id']}"))
        order = self.jobs.row(invoice=row["invoice_id"])
        self.assertTrue(order["paid_at"])
        self.assertEqual((order["state"], order["reason"]), ("review", "transfer_blocked"))
        provider = Mock()
        self.jobs.generate_one(provider, exporter=Mock())
        provider.generate.assert_not_called()

    def test_real_photo_rechecks_pinned_policy_before_gemini(self):
        proof = self.real_policy()
        row = self.order(transfer_consent=proof)
        self.assertEqual(self.jobs.accept(self.signed(row))[0], 200)
        self.assertEqual(self.jobs.row(invoice=row["invoice_id"])["state"], "queued")
        policy = self.settings.data_dir / "video-transfer-policy.json"
        policy.write_bytes(policy.read_bytes() + b"\n")
        provider = Mock()
        self.jobs.generate_one(provider, exporter=Mock())
        provider.generate.assert_not_called()
        self.assertEqual(self.jobs.row(invoice=row["invoice_id"])["state"], "review")

    def test_real_photo_runs_once_with_valid_consent_and_resulturl(self):
        proof = self.real_policy()
        row = self.order(transfer_consent=proof)
        provider = Mock()
        provider.generate.return_value = VideoResult(MP4, {}, 420000, 2500)
        exporter = lambda source, target, _profile, _audio: target.write_bytes(source.read_bytes())
        self.jobs.generate_one(provider, exporter=exporter)
        provider.generate.assert_not_called()
        for _ in range(2):
            self.assertEqual(self.jobs.accept(self.signed(row))[0], 200)
            self.jobs.generate_one(provider, exporter=exporter)
        provider.generate.assert_called_once()
        self.assertEqual(self.jobs.row(invoice=row["invoice_id"])["state"], "generated")

    def test_production_and_disabled_mount_nothing(self):
        for s in (replace(self.settings, app_env="production"),
                  replace(self.settings, robokassa_mode="production")):
            service = build_payment_service(s, self.db)
            self.addCleanup(service.provider.close)
            self.assertIsNone(service.video)
        # A previously enabled test instance still accepts outstanding payments
        # when the switch goes off, but cannot open fresh payment forms.
        disabled = build_payment_service(replace(self.settings, video_enabled=False), self.db)
        self.addCleanup(disabled.provider.close)
        order = self.order()
        with self.assertRaises(ValueError):
            disabled.video.form(order, "https://ravuna.ru")
        self.assertEqual(disabled.video.accept(self.signed(order))[0], 200)
        self.assertIsNone(disabled.video.claim())

    def test_browser_is_read_only_resulturl_is_idempotent_and_isolated(self):
        order = self.order()
        route = "/payments/robokassa/result"
        listener = PaymentWebhookServer(self.pay, "127.0.0.1", 0, route, on_paid=Mock())
        listener.start()
        self.addCleanup(listener.stop)
        url = f"http://127.0.0.1:{listener.bound_port}"
        token = order["token"]
        reply = httpx.get(f"{url}/p/{token}")
        self.assertIn('name="OutSum" value="199.00"', reply.text)
        self.assertIn("Receipt", reply.text)
        self.assertNotIn("package:", reply.text)
        self.assertEqual(httpx.get(f"{url}/payment/success/{token}").status_code, 200)
        self.assertIsNone(self.jobs.claim())
        self.assertEqual(httpx.post(url+route, data=self.signed(order, "149.00")).status_code, 400)
        self.assertEqual(httpx.post(url+route, data=self.signed(order, token="f"*32)).status_code, 400)
        for _ in range(2):
            self.assertEqual(httpx.post(url+route, data=self.signed(order)).text, f"OK{order['invoice_id']}")
        listener.on_paid.assert_not_called()
        self.assertEqual(self.jobs.row(token=token)["state"], "queued")
        self.assertIsNone(self.jobs.owned("other", token))
        with self.db.read() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM continuation_pack_grants").fetchone()[0], 0)

    def test_one_generation_delivery_and_budget(self):
        order = self.order()
        with self.assertRaises(VideoCheckoutUnavailable):
            self.order()
        self.jobs.accept(self.signed(order))
        adapter = Mock()
        adapter.generate.return_value = VideoResult(MP4, {"total_input_tokens": 10}, 420000, 2500)
        exporter = lambda source, target, _profile, _mode: target.write_bytes(source.read_bytes())
        self.jobs.generate_one(adapter, exporter=exporter)
        self.jobs.generate_one(adapter, exporter=exporter)
        adapter.generate.assert_called_once()
        sent = Mock(return_value="synthetic-mid")
        self.jobs.deliver_one(sent)
        self.jobs.recover()
        self.jobs.deliver_one(sent)
        sent.assert_called_once()
        with self.db.read() as con:
            states = {r[0] for r in con.execute("SELECT state FROM video_jobs")}
        self.assertEqual(states, {"delivered"})

    def test_timeout_and_interrupted_delivery_never_replay(self):
        row = self.order()
        self.jobs.accept(self.signed(row))
        adapter = Mock()
        adapter.generate.side_effect = VideoProviderError("provider_timeout", unknown=True)
        self.jobs.generate_one(adapter)
        self.jobs.recover()
        self.jobs.generate_one(adapter)
        adapter.generate.assert_called_once()
        failed = self.jobs.row(token=row["token"])
        self.assertTrue(failed["paid_at"])
        self.assertEqual(failed["state"], "review")
        self.assertTrue(self.jobs.mark_manual_refund(row["invoice_id"], "confirmed fixture refund"))
        self.assertEqual(self.jobs.row(token=row["token"])["state"], "refunded")

    def test_omni_uses_one_post_and_suppresses_error_details(self):
        image = self.source
        posts = []
        def responder(request):
            posts.append(request.method)
            return httpx.Response(503, json={"private": "do not log"})
        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            with self.assertRaises(VideoProviderError) as caught:
                GeminiOmni("dummy", client).generate(image, "synthetic")
        self.assertEqual(posts, ["POST"])
        self.assertTrue(caught.exception.unknown)
        self.assertEqual(str(caught.exception), "http_503")

    def test_ozon_persists_receipt_audio_and_reserves_eight_seconds(self):
        with self.assertRaises(VideoCheckoutUnavailable):
            self.order("ozon", profile="ozon-portrait-v1")
        self.jobs.settings = replace(self.settings, video_daily_budget_cents=160)
        order = self.order("ozon", profile="ozon-portrait-v1", audio_mode="voice",
                           voice_text="Начните утро с нашего кофе")
        self.assertIn("8 секунд, 3:4", order["receipt_name"])
        self.assertEqual(order["price_minor"], 19900)
        self.jobs.accept(self.signed(order))
        form = self.jobs.form(self.order("ozon", profile="ozon-square-v1"), "https://ravuna.ru")
        receipt = json.loads(unquote_plus(dict(form.fields)["Receipt"]))
        self.assertIn("8 секунд, 1:1", receipt["items"][0]["name"])
        self.assertEqual(receipt["items"][0]["sum"], 199)
        adapter = Mock()
        adapter.generate.return_value = VideoResult(MP4, {}, 560000, 5000)
        exporter = Mock(side_effect=VideoExportError("audio_missing_or_invalid"))
        self.jobs.generate_one(adapter, exporter=exporter)
        self.jobs.recover()
        self.jobs.generate_one(adapter, exporter=exporter)
        adapter.generate.assert_called_once()
        _, prompt, profile = adapter.generate.call_args.args
        self.assertIn("«Начните утро с нашего кофе»", prompt)
        self.assertIn("central 3:4", prompt)
        self.assertEqual(profile.seconds, 8)
        row = self.jobs.row(invoice=order["invoice_id"])
        self.assertEqual((row["state"], row["reason"]), ("review", "audio_missing_or_invalid"))
        self.assertEqual((row["reserved_micros"], row["cost_micros"]), (800000, 560000))
        self.assertTrue(row["paid_at"])
        self.assertEqual(self.jobs._file(row["id"], ".raw.mp4").read_bytes(), MP4)
        send = Mock()
        self.jobs.deliver_one(send)
        send.assert_not_called()
        with patch("app.video_orders.export_video",
                   side_effect=lambda src, dst, _profile, _mode: dst.write_bytes(src.read_bytes())):
            self.assertTrue(self.jobs.recover_local_result(order["invoice_id"], "checked local fixture"))
        self.assertEqual(self.jobs.row(invoice=order["invoice_id"])["state"], "generated")
        self.assertFalse(self.jobs._file(row["id"], ".raw.mp4").exists())

    def test_concurrent_holds_and_midnight(self):
        def place(_):
            try:
                return self.order()
            except VideoCheckoutUnavailable:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            orders = [row for row in pool.map(place, range(2)) if row is not None]
        self.assertEqual(len(orders), 1)
        self.now += timedelta(minutes=16)
        with self.assertRaises(VideoCheckoutUnavailable):
            self.order()  # A still-active hold survives a date change.
        self.now += timedelta(minutes=15)
        self.assertIsNotNone(self.order())  # Expiry releases the hold without deleting payment history.
        with self.assertRaises(VideoCheckoutUnavailable):
            self.jobs.renew("u", orders[0]["token"])

    def test_renew_late_duplicate_and_admin_totals(self):
        old = self.order()
        self.now += timedelta(minutes=31)
        with self.assertRaises(VideoCheckoutUnavailable):
            self.jobs.renew("other", old["token"])
        new = self.jobs.renew("u", old["token"])
        self.assertNotEqual(old["invoice_id"], new["invoice_id"])
        self.assertEqual(old["id"], new["id"])
        self.assertEqual(new["invoice_id"], self.jobs.renew("u", old["token"])["invoice_id"])
        with self.assertRaises(ValueError):
            self.jobs.form(old, "https://ravuna.ru")
        for link in (old, old, new, new):
            self.assertEqual(self.jobs.accept(self.signed(link)), (200, f"OK{link['invoice_id']}"))
        row = self.jobs.row(invoice=new["invoice_id"])
        self.assertEqual((row["paid_invoice_id"], row["state"]), (old["invoice_id"], "queued"))
        notify = Mock(return_value="owner-ack")
        self.jobs.alert_one(notify)
        self.jobs.alert_one(notify)
        notify.assert_called_once_with(new["invoice_id"], "duplicate_payment")
        self.assertTrue(self.jobs.mark_manual_refund(new["invoice_id"], "provider sandbox fixture"))
        self.assertEqual(self.jobs.row(invoice=old["invoice_id"])["state"], "queued")
        summary = AdminJournal(self.settings.database_path, self.base).video_summary()
        self.assertEqual((summary["payments"], summary["gross"], summary["refunds"]), (2, 39800, 19900))
        output = render_video_summary(summary).decode()
        self.assertIn("Тариф новых заказов: 199 ₽", output)
        self.assertIn("398,00 ₽", output)
        self.assertIn("199,00 ₽", output)
        self.assertNotIn(new["token"], output)

    def test_all_video_profiles_have_same_form_and_receipt_price(self):
        self.jobs.settings = replace(self.settings, video_daily_budget_cents=1000)
        for kind in KINDS:
            for profile in PROFILE_CHOICES.get(kind, (DEFAULT_PROFILE,)):
                with self.subTest(kind=kind, profile=profile):
                    order = self.order(kind, profile=profile)
                    fields = dict(self.jobs.form(order, "https://ravuna.ru").fields)
                    self.assertEqual(order["price_minor"], 19900)
                    self.assertEqual(fields["OutSum"], "199.00")
                    self.assertEqual(fields["IsTest"], "1")
                    self.assertEqual(json.loads(unquote_plus(fields["Receipt"]))["items"], [{
                        "name": PROFILES[profile].receipt, "quantity": 1, "sum": 199.00, "tax": "none",
                    }])

    def test_legacy_sandbox_db_preserves_invoice_amount_and_relationships(self):
        # Reconstruct the prior schema without touching a real sandbox DB.
        with self.db.transaction() as con:
            for table in ("video_alerts", "video_checkouts", "video_jobs"):
                con.execute(f"DROP TABLE {table}")
            con.execute(SCHEMA.replace("IN (14900,19900)", "=14900"))
            con.execute(CHECKOUTS)
            con.execute(ALERTS)
        settings = replace(self.settings, video_daily_budget_cents=240)
        self.jobs.settings = settings
        with patch("app.video_orders.PRICE_MINOR", 14900), patch("app.video_orders.TERMS_VERSION", "video-test-v1"):
            paid, pending = self.order(), self.order()
        self.jobs.accept(self.signed(paid, "149.00"))
        with self.db.transaction() as con:
            con.execute("INSERT INTO video_alerts(invoice_id,code,created_at) VALUES(?,?,?)",
                        (paid["invoice_id"], "fixture", self.now.isoformat()))
            con.execute("ALTER TABLE video_jobs DROP COLUMN transfer_consent")
            con.execute("ALTER TABLE video_jobs DROP COLUMN transfer_revoked_at")

        for _ in range(2):
            restarted = build_payment_service(settings, self.db, clock=lambda: self.now)
            self.addCleanup(restarted.provider.close)
            self.jobs = restarted.video
        self.assertEqual(self.jobs.row(invoice=paid["invoice_id"])["price_minor"], 14900)
        self.assertEqual(self.jobs.row(invoice=paid["invoice_id"])["terms_version"], "video-test-v1")
        with self.assertRaises(ValueError):
            self.jobs.form(pending, "https://ravuna.ru")
        self.now += timedelta(minutes=31)
        with self.assertRaises(VideoCheckoutUnavailable):
            self.jobs.renew("u", pending["token"])
        self.assertEqual(self.jobs.accept(self.signed(pending))[0], 400)
        self.assertEqual(self.jobs.accept(self.signed(pending, "149.00"))[0], 200)
        self.assertEqual(self.jobs.accept(self.signed(pending, "149.00"))[0], 200)
        new = self.order()
        self.assertEqual(self.jobs.accept(self.signed(new))[0], 200)
        summary = AdminJournal(self.settings.database_path, self.base).video_summary()
        self.assertEqual((summary["payments"], summary["gross"]), (3, 49700))
        self.assertEqual(summary["alerts"][0]["code"], "fixture")
        with self.db.read() as con:
            self.assertFalse(con.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_expired_cleanup_keeps_late_resulturl_and_paid_right(self):
        order = self.order()
        source = self.jobs._file(order["id"], ".jpg")
        self.now += timedelta(minutes=31)
        self.jobs.purge_eligible_media()
        self.assertTrue(source.exists())  # Short grace for deferred provider callbacks.
        self.now += timedelta(days=1)
        self.jobs.purge_eligible_media()
        self.assertFalse(source.exists())
        with self.assertRaises(VideoCheckoutUnavailable):
            self.jobs.renew("u", order["token"])
        self.assertEqual(self.jobs.accept(self.signed(order))[0], 200)
        row = self.jobs.row(invoice=order["invoice_id"])
        self.assertEqual((row["state"], row["instruction"]), ("review", ""))
        self.assertTrue(row["paid_at"])
        notify = Mock(side_effect=RuntimeError("ambiguous MAX"))
        with self.assertRaises(RuntimeError):
            self.jobs.alert_one(notify)
        self.jobs.alert_one(notify)
        notify.assert_called_once_with(order["invoice_id"], "paid_source_unavailable")
        summary = AdminJournal(self.settings.database_path, self.base).video_summary()
        self.assertIsNotNone(summary["alerts"][0]["attempted_at"])
        self.assertIsNone(summary["alerts"][0]["sent_at"])

    def test_profile_safety_and_audio_prompt(self):
        wb = PROFILES["wb-v1"]
        ozon = PROFILES["ozon-portrait-v1"]
        sentence = "Раз два три четыре пять шесть семь восемь девять десять одиннадцать"
        with self.assertRaises(ValueError):
            validate_audio(wb, "voice", sentence)
        validate_audio(ozon, "voice", sentence)
        for invalid in ("Happy New Year", "Купи 2", ""):
            with self.assertRaises(ValueError):
                validate_audio(wb, "voice", invalid)
        for mode, needle in (("music", "instrumental"), ("natural", "environmental"),
                             ("silent", "Do not add soundtrack")):
            self.assertIn(needle, generation_prompt("Visual", wb, mode))
        brief = "Снег падает, камера приближается."
        automatic = generation_prompt(brief, wb, "auto")
        self.assertTrue(automatic.startswith(brief))
        self.assertIn("If audio is not specified, choose a suitable soundtrack", automatic)
        with self.assertRaises(ValueError):
            self.order("wb", profile="ozon-portrait-v1")

    def test_omni_profile_request_and_metering_with_bundled_audio(self):
        from base64 import b64encode
        expected_usage = {"total_input_tokens": 1157, "total_output_tokens": 46336, "total_thought_tokens": 741}
        def responder(request):
            payload = json.loads(request.content)
            self.assertEqual(payload["response_format"], {
                "type": "video", "aspect_ratio": "9:16", "resolution": "720p", "duration": "8s"})
            self.assertFalse(payload["store"])
            return httpx.Response(200, json={"status": "completed", "steps": [
                {"type": "model_output", "content": [
                    {"type": "video", "mime_type": "video/mp4", "data": b64encode(MP4).decode()}]}],
                "usage": {**expected_usage, "output_tokens_by_modality": [{"modality": "video", "tokens": 46336}]},
            })
        with httpx.Client(transport=httpx.MockTransport(responder)) as client:
            result = GeminiOmni("dummy", client).generate(self.source, "synthetic", PROFILES["ozon-portrait-v1"])
        self.assertEqual(result.cost_micros, 564437)

    def test_delivery_retry_requires_definite_max_rejection(self):
        client = MaxApiClient("fixture", "https://example.test")
        self.addCleanup(client.close)
        client.upload_file = Mock(return_value="fixture")
        client._sleep = Mock()
        client.send_message = Mock(side_effect=[
            MaxTransportError("not ready", http_status=400, error_code="attachment.not.ready"),
            "fixture-mid",
        ])
        self.assertEqual(client.send_video_file_once("owner", self.source, "fixture"), "fixture-mid")
        self.assertEqual(client.send_message.call_count, 2)
        client.send_message = Mock(side_effect=MaxTransportError("timeout", kind="timeout"))
        with self.assertRaises(MaxTransportError):
            client.send_video_file_once("owner", self.source, "fixture")
        client.send_message.assert_called_once()
