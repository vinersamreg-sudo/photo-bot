import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote_plus
from unittest.mock import Mock, patch

import httpx
from PIL import Image

from app.config import Settings
from app.database import Database
from app.max_transport import MaxApiClient, MaxTransportError
from app.payment_webhook import PaymentWebhookServer
from app.payments import build_payment_service
from app.video_export import VideoExportError
from app.video_profiles import PROFILES, generation_prompt, validate_audio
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
                                 video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=60)
        self.settings.data_dir.mkdir()
        self.db = Database(self.settings.database_path)
        with self.db.transaction() as con:
            con.execute("""INSERT INTO users(id,platform,platform_user_id,created_at)
                           VALUES('u','max','test-owner','now')""")
        self.pay = build_payment_service(self.settings, self.db)
        self.jobs = self.pay.video
        self.addCleanup(self.pay.provider.close)
        self.source = self.settings.data_dir / "synthetic.png"
        Image.new("RGB", (400, 400), "blue").save(self.source)

    def order(self, kind="archive", **options):
        key = self.jobs.save_source(self.source)
        return self.jobs.create("u", kind, "Gentle movement", key,
                                agreed_at=self.jobs.clock().isoformat(), **options)

    def signed(self, row, amount="149.00", token=None):
        invoice, token = row["invoice_id"], token or row["token"]
        sig = hashlib.sha256(f"{amount}:{invoice}:fixture-two:Shp_order={token}".encode()).hexdigest()
        return {"InvId": str(invoice), "OutSum": amount, "Shp_order": token, "SignatureValue": sig}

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
        self.assertIn('name="OutSum" value="149.00"', reply.text)
        self.assertIn("Receipt", reply.text)
        self.assertNotIn("package:", reply.text)
        self.assertEqual(httpx.get(f"{url}/payment/success/{token}").status_code, 200)
        self.assertIsNone(self.jobs.claim())
        self.assertEqual(httpx.post(url+route, data=self.signed(order,"148.00")).status_code, 400)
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
        another = self.order()
        for row in (order, another):
            self.jobs.accept(self.signed(row))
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
        self.assertEqual(states, {"queued", "delivered"})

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
        order = self.order("ozon", profile="ozon-portrait-v1", audio_mode="voice",
                           voice_text="Начните утро с нашего кофе")
        self.assertIn("8 секунд, 3:4", order["receipt_name"])
        self.assertEqual(order["price_minor"], 14900)
        with self.assertRaises(ValueError):
            self.jobs.form(order, "https://ravuna.ru")
        self.jobs.accept(self.signed(order))
        self.assertIsNone(self.jobs.claim())
        self.jobs.settings = replace(self.settings, video_daily_budget_cents=80)
        form = self.jobs.form(self.order("ozon", profile="ozon-square-v1"), "https://ravuna.ru")
        receipt = json.loads(unquote_plus(dict(form.fields)["Receipt"]))
        self.assertIn("8 секунд, 1:1", receipt["items"][0]["name"])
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
