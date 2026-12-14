import shutil
import tempfile
import hashlib
import base64
import io
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

import httpx
from openai import APITimeoutError
from PIL import Image

from app.commerce import LARGE_PACKAGE, MEDIUM_PACKAGE, SMALL_PACKAGE
from app.config import Settings
from app.database import Database
from app.demo_service import DemoService
from app.domain import (
    DailyBudgetError,
    DeliveryError,
    ImageTooLargeError,
    InvalidInputError,
    PolicyRejectedError,
    ProviderInvalidRequestError,
    ProviderQuotaError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.edit_intent import EditPlan
from app.image_provider import FakeImageProvider
from app.max_adapter import Button, result_actions
from app.max_application import (
    CORRECTION_REQUEST_TEXT,
    MaxApplication,
    NAV_WORK,
    NAV_WORKS,
    OWNER_ONLY_TEXT,
    PENDING_EDIT_PAYMENT_TEXT,
    PAYMENT_LINK_TEXT,
    PAYMENT_OFFER_TEXT,
    PHOTO_ACCEPTED_TEXT,
    PREVIEW_WATERMARK_GUIDANCE_TEXT,
    PROCESSING_TEXT,
    TWO_PHOTOS_ACCEPTED_TEXT,
)
from app.max_conversation import MaxConversationStore
from app.max_transport import MaxIncomingEvent, MaxTransportError, parse_update
from app.max_ui_shell import parse_versioned_action
from app.storage import PrivateStorage
from app.watermark import WatermarkService
from app.payments import PaymentError, build_payment_service
from app.payment_webhook import PaymentWebhookServer
from app.provider_context import ProviderContextService
from app.provider_router import select_image_provider
from app.video_export import available as video_export_available, validate_final
from app.video_max import VIDEO_BRIEF, VIDEO_INTAKE, VideoWorker
from app.video_profiles import PROFILES
from app.video_provider import VideoResult


class Clock:
    def __init__(self) -> None:
        self.value = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


class FakeMaxTransport:
    def __init__(self, source: Path) -> None:
        self.source = source
        self.messages = []
        self.images = []
        self.files = []
        self.edits = []
        self.image_edits = []
        self.deletes = []
        self.callbacks = []
        self.image_delivery = True
        self.delivered_image_ids = set()
        self.file_delivery = True
        self.fail_next_message = False
        self.fail_next_edit = False
        self.on_send_message = None
        self.timeline = []
        self.sources_by_url = {}
        self.failed_download_urls = set()
        self.downloaded_urls = []

    def send_message(self, user_id, text, buttons=(), **kwargs):
        if self.fail_next_message:
            self.fail_next_message = False
            raise MaxTransportError("fake send failure")
        if self.on_send_message:
            self.on_send_message(text)
        message_id = f"sent-{len(self.messages) + 1}"
        self.messages.append((user_id, text, tuple(buttons), kwargs, message_id))
        self.timeline.append(("send_message", message_id))
        return message_id

    def edit_message(self, message_id, text, buttons=(), **_kwargs):
        if self.fail_next_edit:
            self.fail_next_edit = False
            raise MaxTransportError("fake edit failure")
        self.edits.append((message_id, text, tuple(buttons)))
        self.timeline.append(("edit_message", message_id))

    def edit_image(self, message_id, image, caption, buttons, **_kwargs):
        if self.fail_next_edit:
            self.fail_next_edit = False
            raise MaxTransportError("fake edit failure")
        self.image_edits.append(
            (message_id, Path(image), caption, tuple(buttons))
        )
        self.timeline.append(("edit_image", message_id))

    def delete_message(self, message_id):
        self.deletes.append(message_id)
        self.timeline.append(("delete_message", message_id))

    def answer_callback(self, callback_id, notification):
        self.callbacks.append((callback_id, notification))

    def download_image(self, url, destination, _max_bytes):
        self.downloaded_urls.append(url)
        if url in self.failed_download_urls:
            raise MaxTransportError("fake download failure")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.sources_by_url.get(url, self.source), destination)
        return destination

    def send_image(self, user_id, image, caption, buttons, **_kwargs):
        self.images.append((user_id, Path(image), caption, tuple(buttons)))
        if not self.image_delivery:
            return None
        message_id = f"image-{len(self.images)}"
        self.delivered_image_ids.add(message_id)
        self.timeline.append(("send_image", message_id))
        return message_id

    def send_file(self, user_id, file_path, caption, buttons):
        self.files.append((user_id, Path(file_path), caption, tuple(buttons)))
        if not self.file_delivery:
            return None
        message_id = f"file-{len(self.files)}"
        self.timeline.append(("send_file", message_id))
        return message_id


class MaxApplicationTests(TestCase):
    def test_public_video_menu_is_available_to_new_and_returning_nonowners(self):
        manifest = json.dumps({"revision": "fixture-pd", "document_sha256": "a" * 64, "scopes": {
            "gemini_video": {"name": "Fixture", "geography": "global"},
            "gemini_photo": {"name": "Fixture", "geography": "global"},
        }}).encode()
        (self.settings.data_dir / "pd-consent-policy.json").write_bytes(manifest)
        self.settings = replace(
            self.settings, max_owner_user_ids=("owner",), max_public_access_enabled=True,
            app_env="production", robokassa_mode="production", robokassa_production_approved=True,
            max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            video_enabled=True, video_public_access=True, video_daily_budget_cents=None,
            pd_consent_policy_sha256=hashlib.sha256(manifest).hexdigest(),
        )
        self.app, payment = self.paid_application()
        self.addCleanup(payment.provider.close)
        for event_type in ("bot_started", "message_created"):
            self.app.handle(self.event(event_type, text="/start" if event_type == "message_created" else None))
            self.assertEqual(self.app.ui.current("u1").screen, "main_menu")
            current = self.app.ui.current("u1")
            buttons = next((row[2] for row in reversed(self.transport.edits) if row[0] == current.message_id), None)
            if buttons is None:
                buttons = next(row[2] for row in self.transport.messages if row[4] == current.message_id)
            self.assertIn("video:menu", [parse_versioned_action(b.action)[1] for b in buttons])
            self.callback("video:menu")
            self.callback("video:kind:general")
            self.assertEqual(self.app.ui.current("u1").screen, "video_pd")
        self.assertEqual(self.provider.calls, 0)
        with self.database.read() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM video_jobs").fetchone()[0], 0)

    def test_one_consent_for_photo_and_video_preserves_order_rights_and_withdrawal(self):
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        consent = json.dumps({"revision": "fixture-pd", "document_sha256": "a" * 64, "scopes": {
            "gemini_video": {"name": "Fixture", "geography": "global"},
            "gemini_photo": {"name": "Fixture", "geography": "global"},
        }}).encode()
        (self.settings.data_dir / "pd-consent-policy.json").write_bytes(consent)
        stamp = hashlib.sha256(consent).hexdigest()
        self.settings = replace(
            self.settings, max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            app_env="production", robokassa_mode="production", robokassa_production_approved=True,
            max_owner_user_ids=("u1", "u2"), video_allowed_user_ids=("u1",),
            video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=60,
            video_gateway_approved=True, ai_gateway_url="https://127.0.0.1",
            ai_gateway_ca="fixture-ca", ai_gateway_cert="fixture-cert", ai_gateway_key="fixture-key",
            pd_consent_policy_sha256=stamp,
        )
        self.demo.settings = self.settings
        self.app, payment = self.paid_application()
        export_check = patch("app.video_orders.export_available", return_value=True)
        export_check.start()
        self.addCleanup(export_check.stop)
        self.app.handle(self.event("bot_started"))
        self.assertFalse(self.app.video_flow.allowed("u2"))
        self.assertEqual(self.app._photo_access("u2"), (False, True))
        self.callback("video:menu")
        self.callback("video:kind:archive")
        self.assertEqual(self.app.ui.current("u1").screen, "video_pd")
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.assertEqual(self.transport.downloaded_urls, [])
        self.callback("video:doc:consent:" + stamp)
        self.assertEqual(self.app.ui.current("u1").screen, "video_pd")
        self.assertFalse(self.app._photo_consent_current("u1"))
        self.callback("video:doc:offer:1.5")
        self.assertTrue(self.app._photo_consent_current("u1"))
        self.assertEqual(self.app.ui.current("u1").screen, "video_source")
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.assertEqual(self.app.ui.current("u1").screen, "video_brief")
        self.app.handle(self.event("message_created", text="Мягкий свет, человек улыбается. Без звука."))
        self.assertEqual(self.app.ui.current("u1").screen, "video_order")
        with self.database.read() as conn:
            order = conn.execute("SELECT * FROM video_jobs").fetchone()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pd_consent_events").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT document_type,document_version FROM max_legal_acceptances")
                             .fetchone()[:], ("ravuna-unified-offer", "1.5"))
        self.assertEqual((order["terms_version"], order["price_minor"]), ("video-real-v1", 19900))
        proof = json.loads(order["transfer_consent"])
        self.assertEqual(set(proof), {"offer_revision", "pd_acceptance_id"})
        self.assertTrue(payment.video.transfer_allowed(order))
        self.app.settings = self.demo.settings = replace(self.settings, pd_consent_policy_sha256="")
        self.assertFalse(self.app._photo_consent_current("u1"))
        with self.assertRaises(InvalidInputError):
            self.app.adapter._require_consent("u1")
        self.app.settings = self.demo.settings = self.settings
        self.callback("video:cancel:" + order["token"])
        self.callback("video:menu")
        self.callback("video:kind:card")
        self.assertEqual(self.app.ui.current("u1").screen, "video_source")
        Image.new("RGB", (320, 240), "#073025").save(self.source)
        caption = "Пусть падает снег и звучит пожелание."
        event = parse_update({
            "update_type": "message_created", "timestamp": 1,
            "message": {"sender": {"user_id": "u1"}, "recipient": {"chat_id": "c1", "chat_type": "dialog"},
                        "body": {"mid": "photo-with-caption", "text": caption, "attachments": [
                            {"type": "image", "payload": {"url": "https://iu.oneme.ru/source"}},
                        ]}},
        })
        with patch.object(self.app.video_flow, "_present_order", side_effect=MaxTransportError("temporary failure")):
            with self.assertRaises(MaxTransportError):
                self.app.handle(event)
        with self.database.read() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM video_jobs WHERE kind='card'").fetchone()[0], 1)
        self.app.handle(event)
        self.assertEqual(self.app.ui.current("u1").screen, "video_order")
        self.assertFalse(self.app.handle(event))
        with self.database.read() as conn:
            card = conn.execute("SELECT * FROM video_jobs WHERE kind='card'").fetchone()
        self.assertEqual(card["instruction"], caption)
        self.assertIn(("OutSum", "199.00"), payment.video.form(card, "https://ravuna.ru").fields)
        self.callback("video:cancel:" + card["token"])
        self.callback("video:menu")
        self.callback("video:kind:shoot")
        self.assertEqual(self.app.ui.current("u1").screen, "video_source")
        brief_first = "Плавное движение камеры, мягкий свет."
        self.app.handle(self.event("message_created", text=brief_first))
        self.assertEqual(self.app.ui.current("u1").context["brief"], brief_first)
        Image.new("RGB", (320, 240), "#127540").save(self.source)
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.assertEqual(self.app.ui.current("u1").screen, "video_order")
        with self.database.read() as conn:
            orders = conn.execute("SELECT * FROM video_jobs").fetchall()
            self.assertEqual(len(orders), 3)
            self.assertEqual(conn.execute("SELECT instruction FROM video_jobs WHERE kind='shoot'").fetchone()[0],
                             brief_first)
            self.assertTrue(all(o["paid_at"] is None for o in orders))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pd_consent_events").fetchone()[0], 1)
        self.callback("pd:revoke")
        self.assertTrue(all(not payment.video.transfer_allowed(row) for row in orders))
        self.assertFalse(self.app._photo_consent_current("u1"))

    def test_public_photo_rollout_requires_separate_current_consent_before_download(self):
        manifest_path = self.settings.data_dir / "pd-consent-policy.json"
        def revision(value):
            manifest = json.dumps({"revision": value, "document_sha256": "a" * 64, "scopes": {
                "gemini_photo": {"name": "Fixture", "countries": ["DE"]},
                "openai_photo": {"name": "Fixture 2", "countries": ["FR"]},
                "gemini_video": {"name": "Fixture", "countries": ["DE"]},
            }}).encode()
            manifest_path.write_bytes(manifest)
            settings = replace(self.settings, pd_photo_rollout=True,
                               pd_consent_policy_sha256=hashlib.sha256(manifest).hexdigest())
            self.app.settings = self.demo.settings = settings
            return settings.pd_consent_policy_sha256
        stamp = revision("v1")
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.assertEqual(self.transport.downloaded_urls, [])
        self.callback("legal:accept_all")
        self.assertFalse(self.app._photo_consent_current("u1"))
        self.callback("pd:doc:offer:1.5")
        self.assertFalse(self.app._photo_consent_current("u1"))
        self.callback("pd:doc:consent:" + stamp)
        self.assertTrue(self.app._photo_consent_current("u1"))
        self.app.settings = self.demo.settings = replace(self.app.settings, image_provider="openai")
        self.assertTrue(self.app._photo_consent_current("u1"))
        self.assertTrue(self.app.adapter._require_consent("u1") is None)
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.assertEqual(len(self.transport.downloaded_urls), 1)
        with self.database.read() as conn:
            self.assertEqual(conn.execute("SELECT document_type,document_version FROM max_legal_acceptances")
                             .fetchone()[:], ("ravuna-unified-offer", "1.5"))
        new_stamp = revision("v2")
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.callback("pd:doc:consent:" + stamp)
        self.assertFalse(self.app._photo_consent_current("u1"))
        self.callback("pd:doc:consent:" + new_stamp)
        self.assertTrue(self.app._photo_consent_current("u1"))

    def test_sandbox_video_menu_to_single_checkout_without_taking_photo_credits(self):
        self.settings = replace(
            self.settings, max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=80,
            gemini_api_key="fixture-video",
        )
        self.app, payment = self.paid_application()
        export_check = patch("app.video_orders.export_available", return_value=True)
        export_check.start()
        self.addCleanup(export_check.stop)
        demos = self.settings.data_dir / "video-demo"
        demos.mkdir()
        for name in ("archive", "wildberries", "ozon"):
            (demos / f"{name}-demo.mp4").touch()
        fake_demo_send = patch.object(self.transport, "send_video_file_once", create=True)
        sent = fake_demo_send.start()
        self.addCleanup(fake_demo_send.stop)

        def shown():
            last_action = self.transport.timeline[-1][0]
            screens = self.transport.edits if last_action == "edit_message" else self.transport.messages
            return screens[-1][1:3]

        self.app.handle(self.event("bot_started"))
        self.assertIn("🎬 Создать видео", [b.text for b in self.transport.messages[-1][2]])
        self.callback("video:menu")
        self.assertEqual(self.app.ui.current("u1").screen, "video_menu")
        self.assertIn("199 ₽", shown()[0])
        self.assertEqual(shown()[1][0].text, "✨ Создать видео из фотографии")
        self.callback("video:kind:general")
        self.assertIn(VIDEO_INTAKE, shown()[0])
        self.assertIn("Посмотреть пример", [b.text for b in shown()[1]])
        sent.assert_not_called()
        self.callback("video:example")
        sent.assert_called_once_with("u1", demos / "archive-demo.mp4", "Пример видео, созданного ИИ. Одно видео — 199 ₽.")
        sent.reset_mock()
        self.callback("video:menu")
        self.callback("video:kind:wb")
        sent.assert_not_called()
        self.callback("video:example")
        sent.assert_called_once_with("u1", demos / "wildberries-demo.mp4", "Пример видео, созданного ИИ. Одно видео — 199 ₽.")
        sent.reset_mock()
        self.callback("video:menu")
        self.callback("video:kind:ozon")
        self.assertEqual(self.app.ui.current("u1").screen, "video_source")
        self.assertIn("199 ₽", shown()[0])
        sent.assert_not_called()
        self.callback("video:example")
        sent.assert_called_once_with("u1", demos / "ozon-demo.mp4", "Пример видео, созданного ИИ. Одно видео — 199 ₽.")
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        self.assertEqual(self.app.ui.current("u1").screen, "video_brief")
        self.assertEqual(shown()[0], VIDEO_BRIEF)
        self.callback("video:audio:voice")  # Old callbacks cannot take a new order into a removed screen.
        self.assertEqual(self.app.ui.current("u1").screen, "video_brief")
        brief = "Покажите чашку кофе, добавьте тихую музыку и произнесите: «Попробуйте наш новый кофе»."
        previous = self.app.ui.current("u1").message_id
        sent_count = len(self.transport.messages)
        self.app.handle(self.event("message_created", text=brief))
        checkout = self.app.ui.current("u1")
        self.assertEqual(checkout.screen, "video_order")
        self.assertNotEqual(checkout.message_id, previous)
        self.assertEqual(len(self.transport.messages), sent_count + 1)
        self.assertNotIn("24 часов", self.transport.messages[-1][1])
        with self.database.read() as conn:
            order = conn.execute("SELECT * FROM video_jobs").fetchone()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 0)
        self.assertEqual(order["price_minor"], 19900)
        self.assertEqual(order["terms_version"], "video-test-v2")
        self.assertIn("Оплатить 199 ₽", [button.text for button in shown()[1]])
        self.assertEqual((order["profile"], order["audio_mode"], order["voice_text"]),
                         ("ozon-portrait-v1", "auto", ""))
        self.assertEqual(order["instruction"], brief)
        self.assertIsNone(order["paid_at"])
        self.assertEqual(self.demo.commerce.balance(order["user_id"]).available, 2)
        self.assertIsNotNone(payment.video)
        self.app.handle(self.event("bot_started"))
        self.assertEqual(self.app.ui.current("u1"), checkout)

    def test_video_intake_can_retry_invalid_photo_and_description_without_losing_draft(self):
        self.settings = replace(
            self.settings, max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=60,
            gemini_api_key="not-used",
        )
        self.app, _ = self.paid_application()
        self.app.handle(self.event("bot_started"))
        self.callback("video:menu")
        self.callback("video:kind:general")
        bad_url = "https://iu.oneme.ru/invalid"
        self.transport.failed_download_urls.add(bad_url)
        self.app.handle(self.event("message_created", image_url=bad_url, text="Плавное движение."))
        current = self.app.ui.current("u1")
        self.assertEqual(current.screen, "video_source")
        self.assertEqual(current.context["brief"], "Плавное движение.")
        self.assertIn("Не удалось открыть фото", self.transport.edits[-1][1])
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source", text="а" * 401))
        current = self.app.ui.current("u1")
        self.assertEqual(current.screen, "video_brief")
        self.assertIn("source", current.context)
        self.assertNotIn("brief", current.context)
        self.assertIn("400 символов", self.transport.edits[-1][1])
        with self.database.read() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM video_jobs").fetchone()[0], 0)
        with patch("app.video_orders.export_available", return_value=True):
            self.app.handle(self.event("message_created", text="Итоговое описание, без звука."))
        self.assertEqual(self.app.ui.current("u1").screen, "video_order")
        with self.database.read() as conn:
            order = conn.execute("SELECT kind, instruction, price_minor, paid_at FROM video_jobs").fetchone()
        self.assertEqual(tuple(order), ("general", "Итоговое описание, без звука.", 19900, None))

    def test_video_picker_keeps_the_brief_and_only_uses_owned_unlocked_work(self):
        manifest = json.dumps({"revision": "fixture-pd", "document_sha256": "a" * 64, "scopes": {
            "gemini_video": {"name": "Fixture", "geography": "global"},
            "gemini_photo": {"name": "Fixture", "geography": "global"},
        }}).encode()
        (self.settings.data_dir / "pd-consent-policy.json").write_bytes(manifest)
        stamp = hashlib.sha256(manifest).hexdigest()
        self.settings = replace(
            self.settings, max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            app_env="production", robokassa_mode="production", robokassa_production_approved=True,
            video_allowed_user_ids=("u1",), video_enabled=True, video_provider_enabled=True,
            video_daily_budget_cents=60, video_gateway_approved=True, ai_gateway_url="https://127.0.0.1",
            ai_gateway_ca="fixture-ca", ai_gateway_cert="fixture-cert", ai_gateway_key="fixture-key",
            pd_consent_policy_sha256=stamp,
        )
        self.demo.settings = self.settings
        self.app, payment = self.paid_application()
        self.addCleanup(payment.provider.close)
        self.app.handle(self.event("bot_started"))
        user = self.store.get("u1").user_id
        original = self.settings.data_dir / "synthetic-original.png"
        shutil.copyfile(self.source, original)
        item = self.demo.gallery.create_item(user, "Моя работа", original)
        with self.database.transaction() as con:
            con.execute("""INSERT INTO users(id,platform,platform_user_id,created_at)
                           VALUES('foreign-user','max','foreign-max',?)""", (self.clock().isoformat(),))
        foreign = self.demo.gallery.create_item("foreign-user", "Чужая работа", original)
        with self.database.transaction() as con:
            for index in range(1, 10):
                con.execute("""INSERT INTO gallery_versions(
                    id,gallery_item_id,version_number,source_path,prompt,effective_prompt,
                    provider,model,preview_watermarked_path,original_path,created_at,status,unlock_status)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,'succeeded',?)""",
                    (f"version-{index}", foreign.id if index == 9 else item.id, index, str(original), "test", "test",
                     "fake", "fake", str(original), str(original),
                     (self.clock() + timedelta(minutes=index)).isoformat(), "demo" if index == 8 else "unlocked"))
        self.callback("video:menu")
        self.callback("video:kind:general")
        self.callback("video:doc:consent:" + stamp)
        self.callback("video:doc:offer:1.5")
        brief = "Снег за окном. Камера слегка приближается."
        self.app.handle(self.event("message_created", text=brief))
        current = self.app.ui.current("u1")
        self.assertEqual(current.screen, "video_source")
        buttons = next((row[2] for row in reversed(self.transport.edits) if row[0] == current.message_id), None)
        if buttons is None:
            buttons = next(row[2] for row in self.transport.messages if row[4] == current.message_id)
        self.assertEqual(sum(b.text == "Выбрать из моих работ" for b in buttons), 1)
        self.assertFalse(any(b.text == "Моя работа" for b in buttons))
        self.callback("video:works:1")
        self.assertEqual(self.app.ui.current("u1").screen, "video_works")
        _, thumb, caption, buttons = self.transport.images[-1]
        self.assertTrue(thumb.is_file())
        self.assertIn("Страница 1 из 2", caption)
        self.assertEqual(sum(b.text.startswith("Фото ") for b in buttons), 6)
        actions = {parse_versioned_action(b.action)[1] for b in buttons}
        self.assertTrue({"video:work:version-8", "video:work:version-9"}.isdisjoint(actions))
        self.callback("video:works:2")
        self.assertIn("Страница 2 из 2", self.transport.images[-1][2])
        self.callback("video:work:version-8")
        self.assertEqual(self.app.ui.current("u1").screen, "video_source")
        self.callback("video:works:1")
        self.callback("video:work:version-9")
        self.assertEqual(self.app.ui.current("u1").screen, "video_source")
        self.assertEqual(self.app.ui.current("u1").context["brief"], brief)
        self.callback("video:works:1")
        with patch("app.video_orders.export_available", return_value=True):
            selection = self.callback("video:work:version-7")
            self.assertFalse(self.app.handle(selection))
        with self.database.read() as con:
            rows = con.execute("SELECT instruction, price_minor, state FROM video_jobs").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(brief, 19900, "awaiting_payment")])
        self.assertEqual(self.provider.calls, 0)

    def test_video_return_deeplink_only_reads_the_existing_order_for_its_owner(self):
        self.settings = replace(
            self.settings, max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            max_public_access_enabled=True, video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=60,
            gemini_api_key="not-used",
        )
        self.app, payment = self.paid_application()
        self.app.handle(self.event("bot_started"))
        self.callback("video:menu")
        self.callback("video:kind:general")
        with patch("app.video_orders.export_available", return_value=True):
            self.app.handle(self.event("message_created", text="Лёгкое движение камеры.",
                                       image_url="https://iu.oneme.ru/source"))
        with self.database.read() as conn:
            order = conn.execute("SELECT * FROM video_jobs").fetchone()
        invoice, token = order["invoice_id"], order["token"]
        payload = "videoorder_" + token
        screen = self.app.ui.current("u1")
        self.app.handle(replace(self.event("bot_started"), start_payload=payload))
        self.assertIn("не платите повторно", self.transport.messages[-1][1])
        self.assertFalse(self.transport.messages[-1][2])
        self.assertIsNone(payment.video.row(invoice=invoice)["paid_at"])
        signature = hashlib.sha256(f"199.00:{invoice}:two:Shp_order={token}".encode()).hexdigest()
        self.assertEqual(payment.video.accept({"InvId": str(invoice), "OutSum": "199.00",
                                               "Shp_order": token, "SignatureValue": signature})[0], 200)
        self.app.handle(replace(self.event("bot_started"), start_payload=payload))
        self.assertEqual(self.app.ui.current("u1"), screen)
        self.assertIn("Оплата подтверждена", self.transport.messages[-1][1])
        group_count = len(self.transport.messages) + len(self.transport.edits)
        self.app.handle(replace(self.event("bot_started"), start_payload=payload, recipient_chat_type="chat"))
        self.assertEqual(len(self.transport.messages) + len(self.transport.edits), group_count)
        self.app.handle(replace(self.event("bot_started"), start_payload=payload,
                                user_id="intruder", chat_id="intruder-chat"))
        self.assertIn("Не удалось открыть этот заказ", self.transport.messages[-1][1])
        self.assertEqual(payment.video.row(invoice=invoice)["state"], "queued")
        with self.database.read() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM video_checkouts").fetchone()[0], 1)

    @skipUnless(video_export_available(), "FFmpeg needed for the loopback video lifecycle")
    def test_video_loopback_sandbox_from_max_to_delivered_mp4(self):
        self.settings = replace(
            self.settings, max_single_screen_ui_enabled=True, max_poll_observe_only=False,
            video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=60,
            gemini_api_key="not-used",
        )
        self.app, payment = self.paid_application()
        self.app.handle(self.event("bot_started"))
        user = self.store.get("u1").user_id
        before = self.demo.commerce.balance(user)
        group = replace(self.event("message_callback", action="video:menu"), recipient_chat_type="chat")
        self.app.handle(group)
        self.assertNotEqual(self.app.ui.current("u1").screen, "video_menu")
        self.callback("video:menu")
        self.callback("video:kind:wb")
        self.app.handle(self.event("message_created", image_url="https://iu.oneme.ru/source"))
        brief = "Плавный поворот товара, без звука."
        self.app.handle(self.event("message_created", text=brief))
        with self.database.read() as conn:
            order = conn.execute("SELECT * FROM video_jobs").fetchone()
        initial = order
        self.clock.advance(31 * 60)
        self.callback("video:status:" + order["token"])
        self.callback("video:renew:" + order["token"])
        with self.database.read() as conn:
            order = conn.execute("SELECT * FROM video_jobs").fetchone()
        self.assertNotEqual(initial["invoice_id"], order["invoice_id"])

        route = "/payments/robokassa/result"
        listener = PaymentWebhookServer(payment, "127.0.0.1", 0, route, on_paid=Mock())
        listener.start()
        self.addCleanup(listener.stop)
        local = f"http://127.0.0.1:{listener.bound_port}"
        with httpx.Client(base_url=local, trust_env=False) as client:
            self.assertEqual(client.get("/p/" + initial["token"]).status_code, 410)
            form = client.get("/p/" + order["token"])
            self.assertIn('name="OutSum" value="199.00"', form.text)
            self.assertIn('name="IsTest" value="1"', form.text)
            self.assertIn('name="SuccessUrl2"', form.text)
            self.assertEqual(client.get("/payment/success/" + order["token"]).status_code, 303)
            self.assertIsNone(payment.video.claim())
            payment_screen = self.app.ui.current("u1")
            self.app.handle(self.event("bot_started"))
            self.assertEqual(self.app.ui.current("u1"), payment_screen)
            invoice, token = order["invoice_id"], order["token"]
            signature = hashlib.sha256(f"199.00:{invoice}:two:Shp_order={token}".encode()).hexdigest()
            message = {"InvId": str(invoice), "OutSum": "199.00", "Shp_order": token,
                       "SignatureValue": signature}
            for _ in range(2):
                reply = client.post(route, data=message)
                self.assertEqual(reply.text, f"OK{invoice}")
            self.assertEqual(payment.video.row(invoice=invoice)["state"], "queued")

        restarted = build_payment_service(self.app.settings, self.database, clock=self.clock)
        self.addCleanup(restarted.provider.close)
        restarted.video.recover()
        raw = self.settings.data_dir / "video-synthetic-fixture.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=180x320:r=25",
                        "-t", "6", "-c:v", "libx264", "-threads", "2", str(raw)],
                       capture_output=True, check=True, timeout=30)
        provider = Mock()
        provider.generate.return_value = VideoResult(raw.read_bytes(), {}, 417024, 10)
        worker = VideoWorker(SimpleNamespace(settings=self.app.settings, payments=restarted, transport=self.transport))
        with patch("app.video_max.GeminiOmni", return_value=provider), patch.object(
                self.transport, "send_video_file_once", create=True, return_value="local-max-file-message") as transport:
            for _ in range(2):
                restarted.video.recover()
                worker.stop_event = Mock()
                worker.stop_event.is_set.side_effect = [False, False, True]
                worker._run()
        provider.generate.assert_called_once()
        self.assertIn(brief, provider.generate.call_args.args[1])
        transport.assert_called_once()
        actor, delivered, caption = transport.call_args.args
        self.assertEqual(actor, "u1")
        self.assertEqual(caption, "Ваше видео Ravuna")
        self.assertEqual(sum(m[1].startswith("Оплата получена. Заказ принят") for m in self.transport.messages), 1)
        validate_final(delivered, PROFILES["wb-v1"], "auto")
        self.assertEqual(restarted.video.row(invoice=invoice)["state"], "delivered")
        self.assertEqual(self.demo.commerce.balance(user), before)
        listener.on_paid.assert_not_called()
        with self.database.read() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 0)

    def test_medium_package_selection_account_repeat_and_replay(self):
        paid_app,payments=self.paid_application()
        paid_app.handle(self.event('bot_started'))
        provider_calls=self.provider.calls
        paid_app.handle(self.event('message_callback',action='package:choose'))
        menu=self.transport.messages[-1]
        self.assertIn('22 обработки + 11 оригиналов — 490 ₽',menu[1])
        actions={b.text:b.action for b in menu[2]}
        self.assertEqual(actions['Купить за 490 ₽'],'package:buy:medium')
        self.assertNotIn('Проверить оплату',actions)
        with self.database.read() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM payment_orders').fetchone()[0],0)
        event=self.event('message_callback',action='package:buy:medium')
        paid_app.handle(event);paid_app.handle(event)
        paid_app.handle(self.event('message_callback',action='package:buy:medium'))
        with self.database.read() as c:
            orders=c.execute('SELECT * FROM payment_orders').fetchall()
        self.assertEqual(len(orders),1)
        order=orders[0]
        self.assertEqual((order['product_code'],order['amount_minor'],order['generation_credit_quantity'],order['unlock_entitlement_quantity']),
                         (MEDIUM_PACKAGE.code,49000,22,11))
        self.assertEqual(order['payment_purpose'],'account_topup')
        self.assertEqual(self.provider.calls,provider_calls)
        self.assertEqual(self.demo.commerce.balance(order['user_id']).available,2)

    def test_medium_offer_keeps_selected_work_and_fallback_product(self):
        self.generate_first();paid_app,payments=self.paid_application()
        version=self.store.get('u1').current_version_id
        paid_app.handle(self.event('message_callback',action='package:offer:medium'))
        offer=self.transport.messages[-1]
        self.assertEqual(offer[2][0].text,'Купить за 490 ₽')
        with self.database.read() as c:
            order=c.execute('SELECT * FROM payment_orders WHERE product_code=?',(MEDIUM_PACKAGE.code,)).fetchone()
        self.assertEqual(order['version_id'],version)
        self.assertEqual(order['amount_minor'],49000)
        from app.payments import PaymentUnavailable
        with patch.object(payments,'reusable_order_for_target',return_value=None), patch.object(
                payments,'create_order',side_effect=PaymentUnavailable('synthetic')):
            paid_app.handle(self.event('message_callback',action='package:offer:medium'))
        self.assertEqual(self.transport.messages[-1][2][0].action,'package:buy:medium')

    def test_medium_pending_edit_payment_resumes_once_with_exact_grants(self):
        self.onboard_to_prompt();dialog=self.store.get('u1')
        with self.database.transaction() as c:
            self.demo.commerce.adjust_generation_credits(c,user_id=dialog.user_id,delta=-2,
                reason='test_exhaustion',idempotency_key='medium-pending-exhaust')
        paid_app,payments=self.paid_application();calls=self.provider.calls
        paid_app.handle(self.event('message_created',text='Улучши фон'))
        pending_id=self.store.get('u1').pending_request_id
        self.assertTrue(pending_id)
        self.assertIn('Купить за 490 ₽',[b.text for b in self.transport.images[-1][3]])
        paid_app.handle(self.event('message_callback',action='package:buy:medium'))
        with self.database.read() as c:
            order=c.execute('SELECT * FROM payment_orders WHERE product_code=?',(MEDIUM_PACKAGE.code,)).fetchone()
        self.assertEqual(order['pending_request_id'],pending_id)
        self.assertEqual(order['payment_purpose'],'processing_request')
        values={'OutSum':'490.00','InvId':str(order['provider_invoice_id']),'Shp_order':order['public_token']}
        values['SignatureValue']=hashlib.sha256(f"490.00:{order['provider_invoice_id']}:two:Shp_order={order['public_token']}".encode()).hexdigest()
        for _ in range(2):
            self.assertTrue(payments.process_webhook(values,method='POST',path='/payments/robokassa/result').accepted)
        paid_app.notify_continuation_pack_paid(order['id'])
        paid_app.handle(self.event('message_callback',action='pending:process'))
        self.assertEqual(self.provider.calls,calls+1)
        self.assertEqual(self.demo.commerce.balance(order['user_id']).available,21)
        self.assertEqual(self.demo.commerce.entitlement_balance(order['user_id']).available,11)

    def test_payfail_recovery_reuses_checkout_without_grant_and_deduplicates_replay(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        account_id = self.store.get("u1").user_id
        order = payments.create_order(account_id, None, "failed-checkout", account_purchase=True)
        event = replace(self.event("bot_started"), start_payload=f"payfail_{order.public_token}")
        balance = self.demo.commerce.balance(account_id).available
        provider_count = self.provider.calls
        paid_app.handle(event)
        response = self.transport.messages[-1]
        self.assertEqual(response[1], "Оплата не завершена\n\nЕсли приложение банка не открылось или оплата прервалась, попробуйте ещё раз или выберите другой способ оплаты.")
        self.assertEqual([button.text for button in response[2]], ["💳 Попробовать оплатить ещё раз", "✅ Проверить оплату", "← Назад"])
        self.assertEqual(response[2][0].action, payments.short_payment_url(order))
        check = self.event("message_callback", action=response[2][1].action)
        paid_app.handle(check)
        paid_app.handle(check)
        paid_app.handle(event)
        self.assertEqual(self.demo.commerce.balance(account_id).available, balance)
        self.assertEqual(self.provider.calls, provider_count)
        with self.database.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM continuation_pack_grants").fetchone()[0], 0)
            self.assertEqual(dict(connection.execute("SELECT event_type,COUNT(*) FROM payment_audit WHERE actor_type='journey' GROUP BY event_type")),
                {"checkout_created": 1, "max_payfail_return": 1, "payment_status_checked": 1})

    def test_payfail_from_wrong_owner_cannot_read_order_or_record_journey(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        order = payments.create_order(self.store.get("u1").user_id, None, "wrong-owner-fail", account_purchase=True)
        event = replace(self.event("bot_started"), user_id="intruder", chat_id="intruder-chat", start_payload=f"payfail_{order.public_token}")
        paid_app._show_payment_return(event, self.store.get("u1"), event.start_payload)
        with self.database.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM payment_audit WHERE event_type='max_payfail_return'").fetchone()[0], 0)

    def test_late_payfail_after_resulturl_preserves_confirmed_purchase_and_exact_original(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        selected = self.store.get("u1").current_version_id
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        with self.database.read() as connection:
            row = connection.execute("SELECT * FROM payment_orders").fetchone()
            original = Path(connection.execute("SELECT original_path FROM gallery_versions WHERE id=?", (selected,)).fetchone()[0])
        signature = hashlib.sha256(f"49.00:{row['provider_invoice_id']}:two:Shp_order={row['public_token']}".encode()).hexdigest()
        self.assertTrue(payments.process_webhook({"OutSum": "49.00", "InvId": str(row["provider_invoice_id"]),
            "Shp_order": row["public_token"], "SignatureValue": signature}, method="POST", path="/result").accepted)
        paid_app.handle(replace(self.event("bot_started"), start_payload=f"payfail_{row['public_token']}"))
        self.assertEqual(self.transport.files[-1][1], original)
        self.assertNotIn("Оплата не завершена", self.transport.messages[-1][1])
        files = len(self.transport.files)
        paid_app.handle(replace(self.event("bot_started"), start_payload=f"payfail_{row['public_token']}"))
        self.assertEqual(len(self.transport.files), files)
        with self.database.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM continuation_pack_grants").fetchone()[0], 1)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        for name in ("data", "logs", "temp"):
            (self.base / name).mkdir()
        self.source = self.base / "synthetic.png"
        Image.new("RGB", (320, 240), "#dde7f2").save(self.source)
        self.settings = Settings(
            "", "fake-image-edit-v1", "test", self.base,
            demo_min_request_interval_seconds=1,
            max_owner_user_ids=("u1",),
            image_direct_prompt_enabled=False,
            max_single_screen_ui_enabled=False,
        )
        self.clock = Clock()
        self.database = Database(self.settings.database_path)
        self.storage = PrivateStorage(
            self.settings.users_dir,
            self.settings.max_source_file_size_mb * 1024 * 1024,
        )
        self.provider = FakeImageProvider()
        self.provider.prompts = []
        self.provider.source_batches = []
        original_edit_many = self.provider.edit_many

        def record_edit_many(source_paths, prompt):
            self.provider.source_batches.append(tuple(source_paths))
            self.provider.prompts.append(prompt)
            return original_edit_many(source_paths, prompt)

        self.provider.edit_many = record_edit_many
        self.demo = DemoService(
            self.settings,
            self.database,
            self.storage,
            WatermarkService("ОБРАЗЕЦ", 1024, "JPEG", 82),
            self.provider,
            clock=self.clock,
        )
        self.transport = FakeMaxTransport(self.source)
        self.store = MaxConversationStore(self.database, self.clock)
        self.app = MaxApplication(
            self.settings, self.database, self.demo, self.transport, self.store
        )
        self.sequence = 0

    def event(
        self, event_type, *, text=None, image_url=None, image_urls=(),
        image_attachment_count=0, action=None,
    ):
        self.sequence += 1
        key = (
            f"callback:cb-{self.sequence}"
            if event_type == "message_callback"
            else f"message:mid-{self.sequence}"
            if event_type == "message_created"
            else f"start:c1:u1:{self.sequence}"
        )
        message_id = f"mid-{self.sequence}" if event_type != "bot_started" else None
        callback_text = "Сообщение с кнопками"
        if event_type == "message_callback":
            active = self.store.active_keyboards("u1")
            if active:
                message_id, callback_text = active[-1]
        return MaxIncomingEvent(
            event_type, key, "u1", "c1", self.sequence,
            message_id=message_id,
            text=(
                text
                if text is not None
                else callback_text
                if event_type == "message_callback"
                else None
            ),
            image_url=image_url,
            image_urls=tuple(image_urls),
            image_attachment_count=image_attachment_count,
            callback_id=f"cb-{self.sequence}" if event_type == "message_callback" else None,
            callback_payload=action,
        )

    def callback(self, action):
        event = self.event("message_callback", action=action)
        self.app.handle(event)
        return event

    def test_payment_preparation_failure_records_only_safe_reason_code(self) -> None:
        self.app._record_payment_preparation_failure(
            PaymentError("Gallery version was not found")
        )
        with self.database.read() as connection:
            row = connection.execute(
                """SELECT event_type,error_type,session_id,attempt_id,gallery_item_id
                   FROM product_events ORDER BY id DESC LIMIT 1"""
            ).fetchone()
        self.assertEqual(row["event_type"], "payment_preparation_failed")
        self.assertEqual(row["error_type"], "payment_prepare_version_missing")
        self.assertIsNone(row["session_id"])
        self.assertIsNone(row["attempt_id"])
        self.assertIsNone(row["gallery_item_id"])

    def test_non_owner_gets_closed_testing_message_without_dialog_or_generation(self) -> None:
        event = MaxIncomingEvent(
            "message_created", "message:outsider", "outsider", "c2", 1,
            message_id="outsider-message", text="/start",
        )
        self.assertTrue(self.app.handle(event))
        self.assertEqual(self.transport.messages[-1][0:2], ("outsider", OWNER_ONLY_TEXT))
        self.assertIsNone(self.store.get("outsider"))
        self.assertEqual(self.provider.calls, 0)
        self.assertFalse(self.app.handle(event))

    def test_non_owner_callback_is_acknowledged_and_closed(self) -> None:
        event = MaxIncomingEvent(
            "message_callback", "callback:outsider", "outsider", "c2", 1,
            callback_id="callback-id", callback_payload="custom",
        )
        self.assertTrue(self.app.handle(event))
        self.assertEqual(self.transport.callbacks[-1][0], "callback-id")
        self.assertEqual(self.transport.messages[-1][0:2], ("outsider", OWNER_ONLY_TEXT))
        self.assertIsNone(self.store.get("outsider"))

    def test_public_access_allows_non_owner_start_without_generation(self) -> None:
        self.app.settings = replace(
            self.settings,
            max_public_access_enabled=True,
        )
        event = MaxIncomingEvent(
            "message_created", "message:public", "public-user", "c2", 1,
            message_id="public-message", text="/start",
        )

        self.assertTrue(self.app.handle(event))

        self.assertIsNotNone(self.store.get("public-user"))
        self.assertNotEqual(self.transport.messages[-1][1], OWNER_ONLY_TEXT)
        self.assertEqual(self.provider.calls, 0)

    def test_start_deactivates_keyboard_from_previous_state(self) -> None:
        self.app.handle(self.event("bot_started"))
        previous_message_id = self.transport.messages[-1][4]
        self.assertEqual(
            self.store.active_keyboards("u1"),
            [(previous_message_id, self.transport.messages[-1][1])],
        )

        self.app.handle(self.event("message_created", text="/start"))

        self.assertIn(
            (previous_message_id, self.transport.messages[0][1], ()),
            self.transport.edits,
        )
        active = self.store.active_keyboards("u1")
        self.assertEqual(len(active), 1)
        self.assertNotEqual(active[0][0], previous_message_id)

    def test_all_keyboards_survive_restart_and_are_deactivated_together(self) -> None:
        self.store.get_or_create("u1", "c1")
        first_id = self.app._send_message(
            "u1", "РљР°СЂС‚РѕС‡РєР° 1", (Button("РћС‚РєСЂС‹С‚СЊ", "work:1"),)
        )
        second_id = self.app._send_message(
            "u1", "РљР°СЂС‚РѕС‡РєР° 2", (Button("РћС‚РєСЂС‹С‚СЊ", "work:2"),)
        )
        restarted_store = MaxConversationStore(self.database, self.clock)
        restarted = MaxApplication(
            self.settings,
            self.database,
            self.demo,
            self.transport,
            restarted_store,
        )

        restarted.handle(self.event("message_created", text="/start"))

        edited_ids = {
            message_id
            for message_id, _text, buttons in self.transport.edits
            if not buttons
        }
        self.assertTrue({first_id, second_id}.issubset(edited_ids))
        active = restarted_store.active_keyboards("u1")
        self.assertEqual(len(active), 1)
        self.assertNotIn(active[0][0], {first_id, second_id})

    def test_callback_source_keyboard_is_deactivated_once(self) -> None:
        self.store.get_or_create("u1", "c1")
        source_id = self.app._send_message(
            "u1", "Р”РµР№СЃС‚РІРёРµ", (Button("Р’ РјРµРЅСЋ", "menu"),)
        )
        event = replace(
            self.event("message_callback", action="menu"),
            message_id=source_id,
            text="Р”РµР№СЃС‚РІРёРµ",
        )

        self.app.handle(event)

        source_edits = [
            edit for edit in self.transport.edits if edit[0] == source_id
        ]
        self.assertEqual(source_edits, [(source_id, "Р”РµР№СЃС‚РІРёРµ", ())])

    def onboard_to_prompt(self) -> None:
        self.app.handle(self.event("bot_started"))
        self.assertEqual(self.store.get("u1").state, "main_menu")
        menu = self.transport.messages[-1]
        self.assertIn("Что хотите сделать с фотографией?", menu[1])
        self.assertEqual(
            [button.text for button in menu[2]],
            [
                "💳 Купить обработки",
                "📁 Мои работы",
                "📄 Публичная оферта",
                "🔐 Обработка персональных данных",
                "💬 Поделиться мнением",
            ],
        )
        self.callback("upload:ready")
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        upload = self.transport.messages[-1]
        self.assertIn("Прикрепите фотографию через скрепку 📎", upload[1])
        self.assertIn("до 2 фотографий для одной обработки", upload[1])
        self.assertIn("вправе его использовать", upload[1])
        self.assertEqual(
            [(button.text, button.action) for button in upload[2]],
            [
                ("📄 Публичная оферта", "https://ravuna.ru/legal/offer.html"),
                (
                    "🔐 Обработка персональных данных",
                    "https://ravuna.ru/legal/personal-data.html",
                ),
                ("💬 Поделиться мнением", "feedback:open"),
                ("← Назад", "nav:back:main"),
            ],
        )
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/source")
        )
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertTrue(self.store.legal_is_current("u1"))

    def generate_first(self) -> None:
        self.app.handle(self.event("bot_started"))
        self.app.handle(
            self.event(
                "message_created",
                text="Сделай светлый фон",
                image_url="https://iu.oneme.ru/source",
            )
        )
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.get("u1").state, "result_ready")
        self.assertFalse(
            any(message[1] == PHOTO_ACCEPTED_TEXT for message in self.transport.messages)
        )
        self.assertFalse(any("Я понял задачу" in message[1] for message in self.transport.messages))
        self.assertFalse(any("Бесплатных вариантов доступно" in message[1] for message in self.transport.messages))

    def test_main_menu_reads_live_cumulative_balances_from_database(self) -> None:
        self.app.handle(self.event("bot_started"))
        account_id = self.store.get("u1").user_id
        self.assertIn(
            "Ваш баланс:\n⚡ Обработки: 2\n"
            "🖼 Оригиналы без водяного знака: 0",
            self.transport.messages[-1][1],
        )

        with self.database.transaction() as connection:
            self.demo.commerce.grant_continuation_pack(
                connection,
                user_id=account_id,
                payment_order_id="balance-small-order",
                payment_intent_id="balance-small-intent",
                generation_credit_quantity=SMALL_PACKAGE.generation_credits,
                unlock_entitlement_quantity=SMALL_PACKAGE.unlock_entitlements,
            )
            self.demo.commerce.grant_continuation_pack(
                connection,
                user_id=account_id,
                payment_order_id="balance-large-order",
                payment_intent_id="balance-large-intent",
                generation_credit_quantity=LARGE_PACKAGE.generation_credits,
                unlock_entitlement_quantity=LARGE_PACKAGE.unlock_entitlements,
            )

        self.app.handle(self.event("message_created", text="/start"))
        self.assertIn(
            "Ваш баланс:\n⚡ Обработки: 104\n"
            "🖼 Оригиналы без водяного знака: 51",
            self.transport.messages[-1][1],
        )

    def test_main_menu_refreshes_after_processing_failure_and_original_delivery(self) -> None:
        self.generate_first()
        dialog = self.store.get("u1")
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_unlock_entitlements(
                connection,
                user_id=dialog.user_id,
                delta=1,
                reason="test original balance",
                idempotency_key="test-main-balance-original",
            )
        self.assertEqual(
            self.demo.commerce.entitlement_balance(dialog.user_id).available, 1
        )

        self.callback("result:unlock")
        self.assertTrue(self.transport.files)
        self.app.handle(self.event("message_created", text="/start"))
        self.assertIn(
            "Ваш баланс:\n⚡ Обработки: 1\n"
            "🖼 Оригиналы без водяного знака: 0",
            self.transport.messages[-1][1],
        )

        self.provider.fail = RuntimeError("provider unavailable")
        self.clock.advance(2)
        self.app.handle(
            self.event(
                "message_created",
                text="Измени фон",
                image_url="https://iu.oneme.ru/failed-source",
            )
        )
        self.app.handle(self.event("message_created", text="/start"))
        self.assertIn(
            "Ваш баланс:\n⚡ Обработки: 1\n"
            "🖼 Оригиналы без водяного знака: 0",
            self.transport.messages[-1][1],
        )

    def paid_application(self):
        paid_settings = replace(
            self.settings,
            payments_enabled=True,
            payment_provider="robokassa",
            payment_webhook_listener_enabled=True,
            payment_webhook_enabled=True,
            payment_result_url="https://example.test/payments/robokassa/result",
            robokassa_merchant_login="ravuna-test",
            robokassa_password1="one",
            robokassa_password2="two",
        )
        payments = build_payment_service(
            paid_settings, self.database, clock=self.clock
        )
        return (
            MaxApplication(
                paid_settings,
                self.database,
                self.demo,
                self.transport,
                self.store,
                payment_service=payments,
            ),
            payments,
        )

    def enable_single_screen(self) -> None:
        self.settings = replace(
            self.settings,
            max_single_screen_ui_enabled=True,
        )
        self.app.settings = self.settings

    def visible_ui_message_ids(self) -> set[str]:
        deleted = set(self.transport.deletes)
        sent = {message[4] for message in self.transport.messages}
        images = self.transport.delivered_image_ids
        return (sent | images) - deleted

    def test_single_screen_callback_edits_current_message_without_provider_call(self) -> None:
        self.enable_single_screen()
        self.app.handle(self.event("bot_started"))
        active = self.app.ui.current("u1")
        message_count = len(self.transport.messages)
        provider_calls = self.provider.calls

        self.callback("studio:works")

        updated = self.app.ui.current("u1")
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(updated.message_id, active.message_id)
        self.assertGreater(updated.revision, active.revision)
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertIn("Здесь пока пусто", self.transport.edits[-1][1])

    def test_single_screen_repeat_start_sends_new_complete_active_menu(self) -> None:
        self.enable_single_screen()
        self.app.handle(self.event("bot_started"))
        active = self.app.ui.current("u1")
        message_count = len(self.transport.messages)

        self.app.handle(self.event("message_created", text="/start"))
        after_command = self.app.ui.current("u1")
        self.app.handle(self.event("message_created", text="Старт"))

        current = self.app.ui.current("u1")
        self.assertEqual(self.store.get("u1").state, "main_menu")
        self.assertNotEqual(after_command.message_id, active.message_id)
        self.assertNotEqual(current.message_id, after_command.message_id)
        self.assertEqual(len(self.transport.messages), message_count + 2)
        self.assertEqual(
            self.transport.deletes,
            [active.message_id, after_command.message_id],
        )
        self.assertEqual(current.message_id, self.transport.messages[-1][4])
        self.assertIn(
            "Что хотите сделать с фотографией?",
            self.transport.messages[-1][1],
        )
        self.assertIn(
            "📁 Мои работы",
            [button.text for button in self.transport.messages[-1][2]],
        )
        message_count = len(self.transport.messages)
        self.callback("studio:works")

        updated = self.app.ui.current("u1")
        self.assertEqual(updated.message_id, current.message_id)
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(self.transport.edits[-1][0], current.message_id)
        self.assertEqual(self.provider.calls, 0)

    def test_single_screen_finished_preview_is_new_native_image_message(self) -> None:
        self.enable_single_screen()
        self.generate_first()

        self.assertEqual(len(self.transport.messages), 2)
        self.assertEqual(len(self.transport.images), 1)
        self.assertEqual(len(self.transport.image_edits), 0)
        active = self.app.ui.current("u1")
        processing_message_id = self.transport.messages[-1][4]
        self.assertEqual(
            self.transport.messages[-1][1],
            "⏳ Обрабатываю вашу фотографию…\n\n"
            "Обычно результат готов за 20–30 секунд. "
            "Готовое фото придёт сюда автоматически.",
        )
        self.assertEqual(
            self.transport.deletes,
            [self.transport.messages[0][4], processing_message_id],
        )
        self.assertNotIn("mid-2", self.transport.deletes)
        self.assertEqual(active.message_id, "image-1")
        self.assertNotEqual(processing_message_id, active.message_id)
        self.assertEqual(self.transport.images[-1][2], result_actions(1).text)
        self.assertEqual(
            self.demo.commerce.balance(self.store.get("u1").user_id).available,
            1,
        )

    def test_single_screen_failed_fresh_preview_keeps_processing_and_credit(self) -> None:
        self.enable_single_screen()
        self.transport.image_delivery = False

        self.app.handle(self.event("bot_started"))
        self.app.handle(
            self.event(
                "message_created",
                text="Сделай светлый фон",
                image_url="https://iu.oneme.ru/source",
            )
        )

        processing_message_id = self.transport.messages[-1][4]
        active = self.app.ui.current("u1")
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT status FROM generation_attempts"
            ).fetchone()
        self.assertEqual(attempt[0], "delivery_failed")
        self.assertEqual(
            self.demo.commerce.balance(self.store.get("u1").user_id).available,
            2,
        )
        self.assertEqual(active.message_id, processing_message_id)
        self.assertNotIn(processing_message_id, self.transport.deletes)
        self.assertEqual(len(self.transport.image_edits), 0)
        self.assertEqual(
            self.transport.edits[-1][1],
            "Изображение создано, но не удалось отправить его в MAX. Попытка не списана.",
        )

    def test_single_screen_edit_fallback_sends_once_and_deletes_old_bot_message(self) -> None:
        self.enable_single_screen()
        self.app.handle(self.event("bot_started"))
        previous = self.app.ui.current("u1").message_id
        self.transport.fail_next_edit = True

        self.callback("studio:works")

        self.assertEqual(len(self.transport.messages), 2)
        self.assertEqual(self.transport.deletes, [previous])

    def test_single_screen_stale_callback_has_no_side_effects(self) -> None:
        self.enable_single_screen()
        self.app.handle(self.event("bot_started"))
        self.callback("studio:works")
        message_count = len(self.transport.messages)
        edit_count = len(self.transport.edits)
        provider_calls = self.provider.calls
        stale = replace(
            self.event("message_callback", action="custom"),
            message_id="obsolete-bot-message",
        )

        self.app.handle(stale)

        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(len(self.transport.edits), edit_count)
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.transport.callbacks[-1][1], "Экран уже изменился")

    def test_share_screen_uses_clipboard_payloads_and_keeps_result_in_place(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        active_message = self.app.ui.current("u1").message_id
        message_count = len(self.transport.messages)
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(self.store.get("u1").user_id).available
        with self.database.read() as connection:
            preview = Path(
                connection.execute(
                    "SELECT demo_result_path FROM generation_attempts"
                ).fetchone()[0]
            )

        self.callback("result:share")

        edit = self.transport.image_edits[-1]
        self.assertEqual(edit[1], preview)
        self.assertEqual(edit[0], active_message)
        self.assertEqual(len(self.transport.messages), message_count)
        clipboard = [button for button in edit[3] if button.kind == "clipboard"]
        self.assertEqual(
            [button.text for button in clipboard],
            ["📋 Скопировать приглашение", "📋 Скопировать только ссылку"],
        )
        self.assertIn("Я обработал фотографию", clipboard[0].action)
        self.assertIn("Попробуйте:\nhttps://max.ru/", clipboard[0].action)
        self.assertTrue(clipboard[1].action.startswith("https://max.ru/"))
        self.assertIn("?start=ref_", clipboard[1].action)
        self.assertNotIn("/original", "\n".join(button.action for button in clipboard))
        self.assertFalse(
            any("https://max.ru/:share" in button.action for button in edit[3])
        )
        self.assertFalse(any(button.text == "Открыть ссылку" for button in edit[3]))
        with self.database.read() as connection:
            code = connection.execute("SELECT referral_code FROM referral_codes").fetchone()[0]
            self.assertLessEqual(len(f"ref_{code}"), 128)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM attribution_events WHERE event_type='share_opened'"
                ).fetchone()[0],
                1,
            )
        self.callback("nav:back:work")
        returned_message = self.app.ui.current("u1").message_id
        self.assertNotEqual(returned_message, active_message)
        self.assertIn(active_message, self.transport.deletes)
        self.assertEqual(self.visible_ui_message_ids(), {returned_message})
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(
            self.demo.commerce.balance(self.store.get("u1").user_id).available,
            balance,
        )

    def test_referral_rewards_two_edits_after_invitee_first_delivered_preview(self) -> None:
        self.enable_single_screen()
        self.app.settings = replace(
            self.settings,
            max_public_access_enabled=True,
        )
        self.generate_first()
        inviter_dialog = self.store.get("u1")
        inviter_active_message = self.app.ui.current("u1").message_id
        code = self.app.referrals.get_or_create_code(inviter_dialog.user_id)
        balance_before = self.demo.commerce.balance(inviter_dialog.user_id).available
        entitlements_before = self.demo.commerce.entitlement_balance(
            inviter_dialog.user_id
        ).available

        self.app.handle(
            MaxIncomingEvent(
                "bot_started",
                "start:c2:u2:1",
                "u2",
                "c2",
                1,
                start_payload=f"ref_{code}",
            )
        )
        self.app.handle(
            MaxIncomingEvent(
                "message_created",
                "message:u2-photo",
                "u2",
                "c2",
                2,
                message_id="u2-photo",
                text="Улучшить фон",
                image_url="https://iu.oneme.ru/u2-source",
            )
        )

        self.assertEqual(
            self.demo.commerce.balance(inviter_dialog.user_id).available,
            balance_before + 2,
        )
        self.assertEqual(
            self.demo.commerce.entitlement_balance(inviter_dialog.user_id).available,
            entitlements_before,
        )
        self.assertEqual(self.app.ui.current("u1").message_id, inviter_active_message)
        self.assertTrue(
            any(
                message[0] == "u1" and "начислено 2 бонусные обработки" in message[1]
                for message in self.transport.messages
            )
        )
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM bonus_credit_transactions").fetchone()[0],
                1,
            )

    def test_single_screen_gallery_number_opens_correct_work_with_fresh_media(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        result_message = self.app.ui.current("u1").message_id
        deletes_before = list(self.transport.deletes)
        message_count = len(self.transport.messages)

        self.callback("studio:works")

        works_message = self.app.ui.current("u1").message_id
        sheet = self.transport.images[-1]
        self.assertNotEqual(works_message, result_message)
        self.assertEqual(self.transport.deletes, deletes_before + [result_message])
        number_button = next(
            button for button in sheet[3] if button.text == "Открыть 1"
        )
        _revision, action = parse_versioned_action(number_button.action)
        expected_item = action.rsplit(":", 1)[1]
        self.callback(action)

        dialog = self.store.get("u1")
        self.assertEqual(dialog.current_version_id, expected_item)
        self.assertEqual(dialog.pending_action, NAV_WORK)
        opened_message = self.app.ui.current("u1").message_id
        self.assertNotEqual(opened_message, works_message)
        self.assertEqual(len(self.transport.messages), message_count)

        self.callback("nav:back:works")
        returned_message = self.app.ui.current("u1").message_id
        self.assertNotEqual(returned_message, opened_message)
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(self.visible_ui_message_ids(), {returned_message})

    def test_single_screen_correction_creates_new_progress_after_user_text(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        result_message = self.app.ui.current("u1").message_id
        deletes_before = list(self.transport.deletes)
        messages_before_correction = len(self.transport.messages)
        self.callback("result:correct")
        old_active = self.app.ui.current("u1").message_id
        self.assertEqual(old_active, result_message)
        self.assertEqual(self.transport.deletes, deletes_before)
        self.assertEqual(len(self.transport.messages), messages_before_correction)
        self.assertEqual(self.visible_ui_message_ids(), {result_message})
        messages_before = len(self.transport.messages)
        image_edits_before = len(self.transport.image_edits)
        self.clock.advance(2)

        correction_event = self.event(
            "message_created", text="Сделай лицо естественнее"
        )
        self.app.handle(correction_event)

        active = self.app.ui.current("u1")
        processing_message_id = self.transport.messages[-1][4]
        self.assertEqual(len(self.transport.messages), messages_before + 1)
        self.assertEqual(self.transport.messages[-1][1], PROCESSING_TEXT)
        self.assertEqual(active.message_id, f"image-{len(self.transport.images)}")
        self.assertNotEqual(processing_message_id, active.message_id)
        self.assertNotEqual(active.message_id, old_active)
        self.assertIn(old_active, self.transport.deletes)
        self.assertIn(processing_message_id, self.transport.deletes)
        self.assertNotIn(correction_event.message_id, self.transport.deletes)
        self.assertEqual(len(self.transport.image_edits), image_edits_before)
        self.assertEqual(self.transport.images[-1][2], result_actions(0).text)
        self.assertEqual(self.visible_ui_message_ids(), {active.message_id})

    def seed_ready_works(self, count: int) -> None:
        dialog = self.store.get("u1")
        now = self.clock().isoformat()
        with self.database.read() as connection:
            gallery_id = connection.execute(
                "SELECT gallery_id FROM gallery_items WHERE user_id=? LIMIT 1",
                (dialog.user_id,),
            ).fetchone()[0]
        with self.database.transaction() as connection:
            for index in range(1, count):
                preview = self.base / f"gallery-page-preview-{index}.jpg"
                Image.new("RGB", (80, 60), (index * 9 % 255, 70, 140)).save(preview)
                work_id = f"gallery-page-work-{index:02d}"
                version_id = f"gallery-page-version-{index:02d}"
                connection.execute(
                    """INSERT INTO gallery_items(
                           id,gallery_id,user_id,title,created_at,updated_at,
                           original_source_path,storage_root_path,cover_preview_path,
                           generation_count,current_best_version_id,retention_until
                       ) VALUES(?,?,?,?,?,?,?,?,?,1,?,?)""",
                    (
                        work_id, gallery_id, dialog.user_id, f"Работа {index}",
                        now, f"{now}-{index:02d}", "private-source", "private-root",
                        str(preview), version_id, now,
                    ),
                )
                connection.execute(
                    """INSERT INTO gallery_versions(
                           id,gallery_item_id,version_number,source_path,prompt,
                           effective_prompt,provider,model,preview_watermarked_path,
                           original_path,created_at,status
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,'succeeded')""",
                    (
                        version_id, work_id, 1, "private-source", "prompt", "prompt",
                        "fake", "fake", str(preview), "private-original", now,
                    ),
                )

    def test_single_screen_gallery_page_switch_changes_sheet_and_mapping(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        self.seed_ready_works(20)

        self.callback("studio:works")
        first_send = self.transport.images[-1]
        first_sheet = first_send[1].read_bytes()
        first_ids = {
            parse_versioned_action(button.action)[1].rsplit(":", 1)[1]
            for button in first_send[3]
            if button.text.startswith("Открыть ")
        }
        self.callback("works:page:2")
        second_edit = self.transport.images[-1]
        second_ids = {
            parse_versioned_action(button.action)[1].rsplit(":", 1)[1]
            for button in second_edit[3]
            if button.text.startswith("Открыть ")
        }

        self.assertNotEqual(first_send[1], second_edit[1])
        self.assertEqual(first_sheet, second_edit[1].read_bytes())
        self.assertEqual(first_ids,second_ids)
        open_second = next(
            parse_versioned_action(button.action)[1]
            for button in second_edit[3]
            if button.text == "Открыть 1"
        )
        expected = open_second.rsplit(":", 1)[1]
        self.callback(open_second)
        self.assertEqual(self.store.get("u1").current_version_id, expected)
        self.callback("nav:back:works")
        self.assertNotIn("Страница", self.transport.images[-1][2])
        self.callback("works:page:4")
        last_buttons = [
            button.text
            for button in self.transport.images[-1][3]
            if button.text.startswith("Открыть ")
        ]
        self.assertEqual(last_buttons, ["Открыть 1", "Открыть 2", "Открыть 3"])

    def test_gallery_cycles_1_2_3_1_match_tiles_buttons_and_reject_old_callbacks(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        self.seed_ready_works(15)
        user_id = self.store.get("u1").user_id
        balance = self.demo.commerce.balance(user_id)
        originals = self.demo.commerce.entitlement_balance(user_id)
        calls = self.provider.calls
        self.callback("studio:works")
        for page_number in (2, 3, 1):
            before = self.app.ui.current("u1")
            old_event = self.event("message_callback", action=f"ui:{before.revision}:works:page:{page_number}")
            self.app.handle(old_event)
            active = self.app.ui.current("u1")
            sent = self.transport.images[-1]
            page = self.app.work_gallery.works(user_id, page_number)
            buttons = [b for b in sent[3] if b.text.startswith("Открыть ")]
            self.assertEqual(len(buttons), len(page.entries))
            self.assertEqual([parse_versioned_action(b.action)[1] for b in buttons],
                             [f"works:result:{entry.id}" for entry in page.entries])
            expected_sheet = self.app.work_gallery.contact_sheet(
                f"works:{user_id}:c1", page, active.revision)
            self.assertEqual(sent[1].read_bytes(), expected_sheet.read_bytes())
            self.assertNotIn("Страница", sent[2])
            self.assertFalse(any(b.text in {'◀','▶','1/1'} for b in sent[3]))
            self.assertNotEqual(active.message_id, before.message_id)
            self.assertIn(before.message_id, self.transport.deletes)
            self.assertLess(
                self.transport.timeline.index(("send_image", active.message_id)),
                self.transport.timeline.index(("delete_message", before.message_id)),
            )
            self.assertEqual(self.visible_ui_message_ids(), {active.message_id})
            count = len(self.transport.images)
            # Exact event replay and a distinct second tap from the old screen.
            self.assertFalse(self.app.handle(old_event))
            self.app.handle(replace(self.event("message_callback", action=old_event.callback_payload),
                                    message_id=before.message_id))
            self.assertEqual(len(self.transport.images), count)
            self.assertEqual(self.app.ui.current("u1"), active)
        self.assertEqual(self.transport.image_edits, [])
        self.assertEqual(self.provider.calls, calls)
        self.assertEqual(self.demo.commerce.balance(user_id), balance)
        self.assertEqual(self.demo.commerce.entitlement_balance(user_id), originals)
        with self.database.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM gallery_items").fetchone()[0], 15)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM gallery_versions").fetchone()[0], 15)

    def test_gallery_send_failure_keeps_old_page_retryable(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        self.seed_ready_works(15)
        self.callback("studio:works")
        before = self.app.ui.current("u1")
        deletes = list(self.transport.deletes)
        event = self.event("message_callback", action=f"ui:{before.revision}:works:page:2")
        self.transport.image_delivery = False
        with self.assertRaises(MaxTransportError):
            self.app.handle(event)
        self.assertEqual(self.app.ui.current("u1"), before)
        self.assertEqual(self.store.get("u1").gallery_cursor, 1)
        self.assertEqual(self.transport.deletes, deletes)
        self.transport.image_delivery = True
        self.app.handle(event)
        self.assertEqual(self.store.get("u1").gallery_cursor, 1)
        self.assertIn(before.message_id, self.transport.deletes)
        self.assertEqual(self.visible_ui_message_ids(), {self.app.ui.current("u1").message_id})

    def test_gallery_entry_and_work_open_failure_preserve_logical_navigation(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        before_ui = self.app.ui.current("u1")
        before = self.store.get("u1")
        self.transport.image_delivery = False
        entry = self.event("message_callback", action="studio:works")
        with self.assertRaises(MaxTransportError):
            self.app.handle(entry)
        self.assertEqual(self.app.ui.current("u1"), before_ui)
        self.assertEqual(self.store.get("u1"), before)
        self.transport.image_delivery = True
        self.app.handle(entry)
        before_ui = self.app.ui.current("u1")
        before = self.store.get("u1")
        self.transport.image_delivery = False
        opening = self.event("message_callback", action=f"works:open:{before.current_gallery_item_id}")
        with self.assertRaises(MaxTransportError):
            self.app.handle(opening)
        self.assertEqual(self.app.ui.current("u1"), before_ui)
        self.assertEqual(self.store.get("u1"), before)
        self.transport.image_delivery = True
        self.app.handle(opening)
        self.assertEqual(self.store.get("u1").pending_action, NAV_WORK)
        self.callback("nav:back:works")
        self.assertEqual(self.store.get("u1").pending_action, NAV_WORKS)

    def test_concurrent_gallery_taps_replace_only_once(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        self.seed_ready_works(15)
        self.callback("studio:works")
        before = self.app.ui.current("u1")
        count = len(self.transport.images)
        payload = f"ui:{before.revision}:works:page:2"
        events = [self.event("message_callback", action=payload) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as executor:
            list(executor.map(self.app.handle, events))
        self.assertEqual(len(self.transport.images), count + 1)
        self.assertEqual(self.visible_ui_message_ids(), {self.app.ui.current("u1").message_id})

    def test_three_result_cleanup_runs_only_after_real_preview_delivery(self) -> None:
        from tests.test_result_retention import fixture_unlink
        self.enable_single_screen()
        self.app.settings=replace(self.app.settings,result_retention_enabled=True)
        with patch('app.result_retention._unlink',side_effect=fixture_unlink):
            self.generate_first()
            first=self.store.get('u1').current_version_id
            user=self.store.get('u1').user_id
            with self.database.transaction() as c:
                self.demo.commerce.adjust_generation_credits(c,user_id=user,delta=5,
                    reason='fixture',idempotency_key='retention-fixture')
            balance=self.demo.commerce.balance(user).available
            for _ in range(3):
                self.callback('result:correct');self.clock.advance(2)
                self.app.handle(self.event('message_created',text='Синтетическое исправление'))
            with self.database.read() as c:
                self.assertEqual(c.execute('SELECT COUNT(*) FROM gallery_versions').fetchone()[0],3)
                self.assertIsNone(c.execute('SELECT 1 FROM gallery_versions WHERE id=?',(first,)).fetchone())
                self.assertEqual(c.execute("SELECT COUNT(*) FROM generation_attempts WHERE status='succeeded'").fetchone()[0],4)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM generation_credit_reservations WHERE status='consumed'").fetchone()[0],4)
            self.assertEqual(self.demo.commerce.balance(user).available,balance-3)
            self.assertEqual(self.demo.commerce.balance(user).reserved,0)
        self.callback('studio:works')
        self.assertEqual(len([b for b in self.transport.images[-1][3] if b.text.startswith('Открыть ')]),3)
        self.assertNotIn('Версия',self.transport.images[-1][2])

    def test_legacy_history_actions_never_expose_or_select_other_versions(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        before = self.store.get("u1")
        calls = self.provider.calls
        for action in ("work:history", "versions:page:3", "versions:open:foreign-version",
                       "work:previous", "work:next"):
            self.callback(action)
            current = self.store.get("u1")
            self.assertEqual(current.current_version_id, before.current_version_id)
            self.assertEqual(current.current_gallery_item_id, before.current_gallery_item_id)
            self.assertEqual(current.pending_action, NAV_WORK)
            self.assertNotIn("История версий", self.transport.images[-1][2])
            self.assertFalse(any("versions:" in b.action or "work:history" in b.action
                                 for b in self.transport.images[-1][3]))
        self.assertEqual(self.provider.calls, calls)
        self.app.handle(self.event("message_created", text="/start"))
        self.callback("versions:open:foreign-version")
        self.assertEqual(self.store.get("u1").pending_action, NAV_WORKS)
        self.assertIsNone(self.store.get("u1").current_version_id)

    def test_start_direct_upload_details_and_implicit_consent(self) -> None:
        self.app.handle(self.event("message_created", text="/start"))
        self.assertEqual(self.store.get("u1").state, "main_menu")
        start_message = self.transport.messages[-1]
        self.assertIn("Что хотите сделать с фотографией?", start_message[1])
        self.assertIn("Примеры:", start_message[1])
        self.assertIn("прикрепите фотографию через скрепку внизу чата", start_message[1])
        self.assertIn("до 2 фотографий для одной обработки", start_message[1])
        self.assertNotIn("Фото принято", start_message[1])
        self.assertEqual(
            [(button.text, button.action) for button in start_message[2]],
            [
                ("💳 Купить обработки", "package:choose"),
                ("📁 Мои работы", "studio:works"),
                (
                    "📄 Публичная оферта",
                    "https://ravuna.ru/legal/offer.html",
                ),
                (
                    "🔐 Обработка персональных данных",
                    "https://ravuna.ru/legal/personal-data.html",
                ),
                ("💬 Поделиться мнением", "feedback:open"),
            ],
        )
        self.assertFalse(
            any(button.action == "upload:ready" for button in start_message[2])
        )
        self.assertFalse(
            any(button.action == "legal:accept_all" for button in start_message[2])
        )
        self.assertEqual(self.provider.calls, 0)

        balance_before = self.demo.commerce.balance(
            self.store.get("u1").user_id
        ).available
        provider_calls = self.provider.calls
        self.callback("upload:ready")
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        self.assertIn(
            "Прикрепите фотографию через скрепку 📎",
            self.transport.messages[-1][1],
        )
        self.assertEqual(
            [(button.text, button.action) for button in self.transport.messages[-1][2]],
            [
                ("📄 Публичная оферта", "https://ravuna.ru/legal/offer.html"),
                (
                    "🔐 Обработка персональных данных",
                    "https://ravuna.ru/legal/personal-data.html",
                ),
                ("💬 Поделиться мнением", "feedback:open"),
                ("← Назад", "nav:back:main"),
            ],
        )
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(
            self.demo.commerce.balance(self.store.get("u1").user_id).available,
            balance_before,
        )

        invalid = self.base / "invalid.bin"
        invalid.write_text("not image", encoding="utf-8")
        self.transport.source = invalid
        accepted_after_persistence = []

        def verify_photo_is_persisted_before_acceptance(text):
            if text == PHOTO_ACCEPTED_TEXT:
                with self.database.read() as connection:
                    row = connection.execute(
                        "SELECT source_file_path FROM demo_sessions"
                    ).fetchone()
                accepted_after_persistence.append(
                    bool(row and Path(row["source_file_path"]).is_file())
                )

        self.transport.on_send_message = verify_photo_is_persisted_before_acceptance
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/invalid")
        )
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(accepted_after_persistence, [])
        with self.database.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM legal_consents").fetchone()[0], 0)

        self.transport.source = self.source
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/source")
        )
        self.assertEqual(accepted_after_persistence, [True])
        self.assertEqual(self.transport.messages[-1][1], PHOTO_ACCEPTED_TEXT)
        self.assertTrue(self.store.legal_is_current("u1"))

    def test_two_photo_flow_rejects_third_and_generates_once(self) -> None:
        self.onboard_to_prompt()
        first_buttons = self.transport.messages[-1][2]
        self.assertIn(
            ("➕ Добавить второе фото", "source:add-second"),
            [(button.text, button.action) for button in first_buttons],
        )
        self.callback("source:add-second")
        self.assertEqual(self.store.get("u1").pending_action, "second_source")
        second = self.base / "second-max.png"
        Image.new("RGB", (240, 320), "red").save(second)
        self.transport.source = second

        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/second")
        )

        dialog = self.store.get("u1")
        self.assertEqual(dialog.state, "waiting_for_prompt")
        self.assertEqual(dialog.pending_action, "two_sources")
        self.assertEqual(self.transport.messages[-1][1], TWO_PHOTOS_ACCEPTED_TEXT)
        provider_calls = self.provider.calls
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/third")
        )
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.transport.messages[-1][1], "Можно использовать максимум 2 фотографии")

        prompt = "Одень меня как на втором фото"
        self.app.handle(self.event("message_created", text=prompt))

        self.assertEqual(self.provider.calls, provider_calls + 1)
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT * FROM generation_attempts ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            version = connection.execute(
                "SELECT * FROM gallery_versions WHERE attempt_id=?", (attempt["id"],)
            ).fetchone()
        self.assertEqual(attempt["prompt"], prompt)
        self.assertIsNotNone(attempt["secondary_source_path"])
        self.assertEqual(version["secondary_source_path"], attempt["secondary_source_path"])

    def test_raw_max_update_with_two_images_reaches_edit_many_once(self) -> None:
        prompt = "На фото 1 добавь мужчину из фото 2"
        direct_settings = replace(
            self.settings,
            image_direct_prompt_enabled=True,
        )
        self.app.settings = direct_settings
        self.demo.settings = direct_settings
        first_url = "https://iu.oneme.ru/one-message-first"
        second_url = "https://iu.oneme.ru/one-message-second"
        second = self.base / "one-message-second.png"
        Image.new("RGB", (240, 320), "red").save(second)
        self.transport.sources_by_url = {
            first_url: self.source,
            second_url: second,
        }
        event = parse_update(
            {
                "update_type": "message_created",
                "timestamp": 10,
                "message": {
                    "sender": {"user_id": "u1"},
                    "recipient": {"chat_id": "c1"},
                    "body": {
                        "mid": "raw-two-images",
                        "text": prompt,
                        "attachments": [
                            {"type": "image", "payload": {"url": first_url}},
                            {"type": "image", "payload": {"url": second_url}},
                        ],
                    },
                },
            }
        )

        self.assertTrue(self.app.handle(event))

        self.assertEqual(self.transport.downloaded_urls, [first_url, second_url])
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.provider.prompts, [prompt])
        self.assertEqual(len(self.provider.source_batches), 1)
        self.assertEqual(len(self.provider.source_batches[0]), 2)
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT * FROM generation_attempts ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(attempt["prompt"], prompt)
        self.assertIsNotNone(attempt["secondary_source_path"])
        self.assertEqual(
            self.demo.commerce.balance(self.store.get("u1").user_id).available,
            1,
        )

    def test_two_images_without_caption_acknowledges_both_and_replay_is_idempotent(self) -> None:
        first_url = "https://iu.oneme.ru/no-caption-first"
        second_url = "https://iu.oneme.ru/no-caption-second"
        second = self.base / "no-caption-second.png"
        Image.new("RGB", (240, 320), "red").save(second)
        self.transport.sources_by_url = {
            first_url: self.source,
            second_url: second,
        }
        event = self.event(
            "message_created",
            image_url=first_url,
            image_urls=(first_url, second_url),
            image_attachment_count=2,
        )

        self.assertTrue(self.app.handle(event))
        message_count = len(self.transport.messages)
        self.assertFalse(self.app.handle(event))

        dialog = self.store.get("u1")
        self.assertEqual(dialog.state, "waiting_for_prompt")
        self.assertEqual(dialog.pending_action, "two_sources")
        self.assertEqual(self.transport.downloaded_urls, [first_url, second_url])
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(self.transport.messages[-1][1], TWO_PHOTOS_ACCEPTED_TEXT)
        self.assertEqual(
            [(button.text, button.action) for button in self.transport.messages[-1][2]],
            [("💬 Поделиться мнением", "feedback:open"), ("← Назад", "nav:back:main")],
        )
        self.assertEqual(self.provider.calls, 0)

    def test_raw_max_update_with_one_image_keeps_existing_flow(self) -> None:
        image_url = "https://iu.oneme.ru/one-message-only"
        event = parse_update(
            {
                "update_type": "message_created",
                "timestamp": 10,
                "message": {
                    "sender": {"user_id": "u1"},
                    "recipient": {"chat_id": "c1"},
                    "body": {
                        "mid": "raw-one-image",
                        "text": "Улучши фото",
                        "attachments": [
                            {"type": "image", "payload": {"url": image_url}},
                        ],
                    },
                },
            }
        )

        self.assertTrue(self.app.handle(event))

        self.assertEqual(self.transport.downloaded_urls, [image_url])
        self.assertEqual(self.provider.calls, 1)
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT prompt,secondary_source_path FROM generation_attempts"
            ).fetchone()
        self.assertEqual(attempt["prompt"], "Улучши фото")
        self.assertIsNone(attempt["secondary_source_path"])

    def _use_direct_openai(self, *, fail=False, context_enabled=False):
        settings = replace(
            self.settings, image_provider="openai", openai_image_model="gpt-image-2",
            image_direct_prompt_enabled=True, processing_mode_router_enabled=True,
            openai_conversation_memory_enabled=context_enabled,
            openai_responses_image_enabled=context_enabled,
            openai_conversation_retention_enabled=context_enabled,
        )
        calls = []
        output = io.BytesIO()
        Image.new("RGB", (96, 64), "green").save(output, format="PNG")

        def edit(**kwargs):
            files = kwargs["image"] if isinstance(kwargs["image"], list) else [kwargs["image"]]
            calls.append({
                "prompt": kwargs["prompt"], "files": [file.read() for file in files],
                "handles": files, "model": kwargs["model"],
            })
            if fail:
                raise APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/images/edits"))
            return SimpleNamespace(
                data=[SimpleNamespace(b64_json=base64.b64encode(output.getvalue()).decode("ascii"))],
                _request_id="synthetic-request", usage={"total_tokens": 18},
            )

        responses = Mock(side_effect=AssertionError("Two-source requests must use the Image API"))
        client = SimpleNamespace(images=SimpleNamespace(edit=edit), responses=SimpleNamespace(create=responses))
        self.demo.provider = select_image_provider(settings, openai_client=client).provider
        self.demo.settings = self.app.settings = settings
        self.demo.provider_context_service = ProviderContextService(settings, self.database, clock=self.clock)
        self.demo.processing_router = Mock()
        self.demo.processing_router.route.side_effect = AssertionError("Direct mode must bypass the router")
        return calls, responses, output.getvalue()

    def _raw_openai_update(self, prompt, count=2):
        second = self.base / "openai-second.png"
        Image.new("RGB", (240, 320), "red").save(second)
        urls = ["https://iu.oneme.ru/openai-first", "https://iu.oneme.ru/openai-second"][:count]
        sources = [self.source, second][:count]
        self.transport.sources_by_url = dict(zip(urls, sources))
        event = parse_update({
            "update_type": "message_created", "timestamp": 10,
            "message": {
                "sender": {"user_id": "u1"}, "recipient": {"chat_id": "c1"},
                "body": {"mid": "openai-raw", "text": prompt, "attachments": [
                    {"type": "image", "payload": {"url": url}} for url in urls
                ]},
            },
        })
        return event, [source.read_bytes() for source in sources]

    def test_openai_raw_two_photo_exact_prompt_wrapper_context_and_idempotency(self) -> None:
        calls, responses, _output = self._use_direct_openai(context_enabled=True)
        prompt = "  На фото 1 добавь мужчину из фото 2 ✨\nНе переводить 👨‍👩‍👧\r\n\t"
        event, source_bytes = self._raw_openai_update(prompt)
        with patch(
            "app.max_application.parse_edit_intent", side_effect=AssertionError("MAX intent expansion")
        ), patch(
            "app.demo_service.parse_edit_intent", side_effect=AssertionError("service intent expansion")
        ), patch(
            "app.demo_service.build_provider_prompt", side_effect=AssertionError("legacy prompt builder")
        ):
            self.assertTrue(self.app.handle(event))
        self.app.handle(event)  # Replayed MAX update must not spend/call twice.
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["files"], source_bytes)
        self.assertEqual(calls[0]["prompt"].encode("utf-8"), prompt.encode("utf-8"))
        self.assertEqual(calls[0]["model"], "gpt-image-2")
        self.assertTrue(all(handle.closed for handle in calls[0]["handles"]))
        responses.assert_not_called()
        self.demo.processing_router.route.assert_not_called()
        with self.database.read() as connection:
            attempts = connection.execute("SELECT * FROM generation_attempts").fetchall()
            reservations = connection.execute("SELECT status FROM generation_credit_reservations").fetchall()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["status"], "succeeded")
        self.assertEqual(attempts[0]["provider_prompt"], prompt)
        self.assertIsNotNone(attempts[0]["secondary_source_path"])
        self.assertEqual([row["status"] for row in reservations], ["consumed"])
        self.assertEqual(self.demo.commerce.balance(self.store.get("u1").user_id).available, 1)

    def test_openai_raw_one_photo_and_correction_keep_exact_text_and_selected_source(self) -> None:
        calls, _responses, output = self._use_direct_openai()
        prompt = "  Изменить размер для загрузки на сотовый телефон ✨\n\t"
        event, source_bytes = self._raw_openai_update(prompt, count=1)
        self.assertTrue(self.app.handle(event))
        self.callback("result:correct")
        self.clock.advance(2)
        correction = "  Муж меня обнимает 👨‍👩‍👧\nСделай чуть темнее\r\n"
        self.assertTrue(self.app.handle(self.event("message_created", text=correction)))
        self.assertEqual([call["prompt"] for call in calls], [prompt, correction])
        self.assertEqual([call["files"] for call in calls], [source_bytes, [output]])

    def test_openai_prompt_before_photo_keeps_whitespace(self) -> None:
        calls, _responses, _output = self._use_direct_openai()
        self.app.handle(self.event("bot_started"))
        self.callback("new:source")
        prompt = " \nПоменять фон ✨\r\n "
        self.app.handle(self.event("message_created", text=prompt))
        event, source_bytes = self._raw_openai_update(None, count=1)
        self.assertTrue(self.app.handle(event))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["prompt"], prompt)
        self.assertEqual(calls[0]["files"], source_bytes)

    def test_openai_separate_photo_messages_preserve_order_and_prompt(self) -> None:
        calls, _responses, _output = self._use_direct_openai()
        event, source_bytes = self._raw_openai_update(None)
        first, second = event.image_urls
        self.app.handle(self.event("message_created", image_url=first))
        self.callback("source:add-second")
        self.app.handle(self.event("message_created", image_url=second))
        prompt = "  На фото 1 добавь мужчину из фото 2 ✨\n "
        self.assertTrue(self.app.handle(self.event("message_created", text=prompt)))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["prompt"], prompt)
        self.assertEqual(calls[0]["files"], source_bytes)

    def test_openai_two_photo_api_failure_releases_reservation_without_debit(self) -> None:
        calls, _responses, _output = self._use_direct_openai(fail=True)
        event, source_bytes = self._raw_openai_update("На фото 1 добавь мужчину из фото 2")
        self.assertTrue(self.app.handle(event))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["files"], source_bytes)
        self.assertTrue(all(handle.closed for handle in calls[0]["handles"]))
        user_id = self.store.get("u1").user_id
        self.assertEqual(self.demo.commerce.balance(user_id).available, 2)
        with self.database.read() as connection:
            attempt = connection.execute("SELECT * FROM generation_attempts").fetchone()
            reservation = connection.execute("SELECT * FROM generation_credit_reservations").fetchone()
            ledger = connection.execute(
                "SELECT COUNT(*),SUM(delta) FROM credit_ledger WHERE reference_type='attempt' AND reference_id=?",
                (attempt["id"],),
            ).fetchone()
            versions = connection.execute("SELECT COUNT(*) FROM gallery_versions").fetchone()[0]
        self.assertEqual(attempt["status"], "failed_technical")
        self.assertEqual(attempt["error_type"], "ProviderTimeoutError")
        self.assertEqual(reservation["status"], "released")
        self.assertEqual(tuple(ledger), (2, 0))
        self.assertEqual(versions, 0)
        self.assertTrue(any(
            "Попытка не списана" in message[1]
            for message in self.transport.messages + self.transport.edits
        ))

    def test_raw_max_update_with_more_than_two_images_is_rejected(self) -> None:
        event = parse_update(
            {
                "update_type": "message_created",
                "timestamp": 11,
                "message": {
                    "sender": {"user_id": "u1"},
                    "recipient": {"chat_id": "c1"},
                    "body": {
                        "mid": "raw-three-images",
                        "text": "prompt",
                        "attachments": [
                            {"type": "image", "payload": {"url": f"https://iu.oneme.ru/{index}"}}
                            for index in range(3)
                        ],
                    },
                },
            }
        )

        self.assertTrue(self.app.handle(event))

        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.transport.downloaded_urls, [])
        self.assertEqual(
            self.transport.messages[-1][1],
            "Можно использовать максимум 2 фотографии",
        )

    def test_second_image_download_failure_never_generates_or_debits(self) -> None:
        prompt = "На фото 1 добавь мужчину из фото 2"
        first_url = "https://iu.oneme.ru/download-first"
        second_url = "https://iu.oneme.ru/download-second"
        with self.database.read() as connection:
            ledger_before = connection.execute(
                "SELECT COUNT(*) FROM credit_ledger"
            ).fetchone()[0]
        self.transport.failed_download_urls.add(second_url)
        event = self.event(
            "message_created",
            text=prompt,
            image_url=first_url,
            image_urls=(first_url, second_url),
            image_attachment_count=2,
        )

        self.assertTrue(self.app.handle(event))

        self.assertEqual(self.provider.calls, 0)
        dialog = self.store.get("u1")
        self.assertIsNone(dialog.user_id if dialog else None)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM generation_attempts").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM demo_sessions").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0],
                ledger_before,
            )
        self.assertIn("Попытка не списана", self.transport.messages[-1][1])

    def test_two_photo_pending_payment_resumes_exact_sources_and_prompt(self) -> None:
        self.onboard_to_prompt()
        self.callback("source:add-second")
        second = self.base / "second-pending.png"
        Image.new("RGB", (240, 320), "red").save(second)
        self.transport.source = second
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/second")
        )
        dialog = self.store.get("u1")
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_generation_credits(
                connection,
                user_id=dialog.user_id,
                delta=-2,
                reason="test_exhaustion",
                idempotency_key="test:two-source-exhaustion",
            )
        paid_app, payments = self.paid_application()
        prompt = "Муж меня обнимает"
        provider_calls = self.provider.calls

        paid_app.handle(self.event("message_created", text=prompt))

        self.assertEqual(self.provider.calls, provider_calls)
        pending_dialog = self.store.get("u1")
        with self.database.read() as connection:
            pending = connection.execute(
                "SELECT * FROM pending_edit_requests WHERE id=?",
                (pending_dialog.pending_request_id,),
            ).fetchone()
            order = connection.execute(
                "SELECT * FROM payment_orders WHERE pending_request_id=?",
                (pending["id"],),
            ).fetchone()
        self.assertEqual(pending["prompt"], prompt)
        self.assertTrue(Path(pending["primary_source_path"]).is_file())
        self.assertTrue(Path(pending["secondary_source_path"]).is_file())
        self.assertEqual(order["payment_purpose"], "processing_request")
        pay_button = self.transport.images[-1][3][0]
        self.assertRegex(pay_button.action, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")

        amount = "49.00"
        signature = hashlib.sha256(
            (
                f"{amount}:{order['provider_invoice_id']}:two:"
                f"Shp_order={order['public_token']}"
            ).encode()
        ).hexdigest()
        webhook = payments.process_webhook(
            {
                "OutSum": amount,
                "InvId": str(order["provider_invoice_id"]),
                "Shp_order": order["public_token"],
                "SignatureValue": signature,
            },
            method="POST",
            path="/payments/robokassa/result",
        )
        self.assertTrue(webhook.accepted)
        paid_app.notify_continuation_pack_paid(order["id"])
        paid_app.handle(self.event("message_callback", action="pending:process"))

        self.assertEqual(self.provider.calls, provider_calls + 1)
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT * FROM generation_attempts ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(attempt["prompt"], prompt)
        self.assertEqual(
            attempt["secondary_source_path"], pending["secondary_source_path"]
        )

    def test_start_works_button_opens_clear_empty_history(self) -> None:
        self.app.handle(self.event("message_created", text="/start"))
        provider_calls = self.provider.calls

        self.callback("studio:works")

        self.assertEqual(self.store.get("u1").state, "gallery")
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(
            self.transport.messages[-1][1],
            "Здесь пока пусто.\n\nСоздайте первую фотографию.",
        )
        self.assertEqual(
            [(button.text, button.action) for button in self.transport.messages[-1][2]],
            [("💬 Поделиться мнением", "feedback:open"), ("← Назад", "nav:back:main")],
        )

    def test_ready_scenario_is_optional_and_runs_without_prompt_confirmation(self) -> None:
        self.app.handle(self.event("bot_started"))
        self.callback("start:details")
        self.callback("catalog:ideas")
        self.callback("scenario:documents")
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/documents")
        )
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.get("u1").state, "result_ready")
        self.assertTrue(self.store.legal_is_current("u1"))
        self.assertFalse(any("Я понял задачу" in row[1] for row in self.transport.messages))

    def test_start_message_can_include_the_first_photo(self) -> None:
        self.app.handle(
            self.event(
                "message_created", text="/start",
                image_url="https://iu.oneme.ru/first-photo",
            )
        )
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertEqual(self.transport.messages[-1][1], PHOTO_ACCEPTED_TEXT)
        self.assertTrue(self.store.legal_is_current("u1"))

    def test_photo_without_caption_asks_one_short_question(self) -> None:
        self.app.handle(self.event("message_created", text="/start"))
        before = len(self.transport.messages)

        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/source")
        )

        new_messages = self.transport.messages[before:]
        self.assertEqual(
            [message[1] for message in new_messages],
            [PHOTO_ACCEPTED_TEXT],
        )
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertEqual(self.provider.calls, 0)

    def test_prompt_before_photo_is_saved_and_runs_when_photo_arrives(self) -> None:
        self.app.handle(self.event("message_created", text="/start"))
        self.callback("upload:ready")
        self.app.handle(
            self.event("message_created", text="Замени фон на однотонный")
        )
        waiting = self.store.get("u1")
        self.assertEqual(waiting.state, "waiting_for_source")
        self.assertEqual(waiting.pending_prompt, "Замени фон на однотонный")
        self.assertEqual(
            self.transport.messages[-1][1],
            "Теперь прикрепите фотографию через скрепку 📎.",
        )

        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/source")
        )
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.get("u1").state, "result_ready")
        self.assertFalse(
            any(message[1] == PHOTO_ACCEPTED_TEXT for message in self.transport.messages)
        )

    def test_start_clears_session_binding_and_returns_to_first_screen(self) -> None:
        self.onboard_to_prompt()
        before_restart = self.store.get("u1")
        self.assertIsNotNone(before_restart.session_id)

        message_count = len(self.transport.messages)
        self.app.handle(self.event("message_created", text="/start"))
        self.assertEqual(len(self.transport.messages), message_count + 1)
        restarted = self.store.get("u1")
        self.assertEqual(restarted.state, "main_menu")
        self.assertIsNone(restarted.session_id)
        self.assertIsNone(restarted.current_gallery_item_id)
        self.assertIsNone(restarted.current_version_id)
        self.assertEqual(self.provider.calls, 0)
        self.assertIn(
            "Что хотите сделать с фотографией?",
            self.transport.messages[-1][1],
        )
        self.assertFalse(any(message[1] == PROCESSING_TEXT for message in self.transport.messages))

    def test_custom_requires_upload_when_the_stored_source_is_missing(self) -> None:
        self.onboard_to_prompt()
        with self.database.read() as connection:
            source = Path(connection.execute(
                "SELECT source_file_path FROM demo_sessions"
            ).fetchone()[0])
        self.app.handle(self.event("message_created", text="/start"))
        source.unlink()
        self.app.handle(self.event("message_created", text="/start"))
        self.assertEqual(self.store.get("u1").state, "main_menu")
        self.callback("upload:ready")
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        self.assertIn("Прикрепите фотографию через скрепку 📎", self.transport.messages[-1][1])
        self.assertEqual(self.provider.calls, 0)

    def test_photoshoot_catalog_and_new_source_share_global_balance(self) -> None:
        self.generate_first()
        calls_before = self.provider.calls
        self.app.handle(self.event("message_created", text="/start"))
        self.callback("catalog:ideas")
        self.assertIn("выберите категорию", self.transport.messages[-1][1].lower())
        self.clock.advance(2)
        self.callback("scenario:cafe")
        self.assertEqual(self.store.get("u1").state, "demo_exhausted")
        self.assertEqual(self.provider.calls, calls_before + 1)

        other = self.base / "other.png"
        Image.new("RGB", (320, 240), "#aa7755").save(other)
        self.transport.source = other
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/other")
        )
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertEqual(self.transport.messages[-1][1], PHOTO_ACCEPTED_TEXT)
        self.assertEqual(self.demo.commerce.balance(self.store.get("u1").user_id).available, 0)
        self.assertEqual(self.provider.calls, calls_before + 1)

    def test_image_sent_directly_after_start_is_saved_without_upload_callback(self) -> None:
        self.app.handle(self.event("message_created", text="/start"))
        self.assertEqual(self.store.get("u1").state, "main_menu")
        self.assertNotIn(
            "upload:ready",
            [button.action for button in self.transport.messages[-1][2]],
        )

        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/preloaded")
        )
        preloaded = self.store.get("u1")
        self.assertEqual(preloaded.state, "waiting_for_prompt")
        self.assertIsNotNone(preloaded.session_id)
        self.assertEqual(self.transport.messages[-1][1], PHOTO_ACCEPTED_TEXT)
        with self.database.read() as connection:
            source = Path(connection.execute(
                "SELECT source_file_path FROM demo_sessions WHERE id=?",
                (preloaded.session_id,),
            ).fetchone()[0])
        self.assertTrue(source.is_file())

        self.assertTrue(self.store.legal_is_current("u1"))

    def test_expired_source_never_reaches_processing_and_same_reupload_recovers(self) -> None:
        self.onboard_to_prompt()
        self.clock.advance(self.settings.demo_session_ttl_minutes * 60 + 1)

        self.app.handle(self.event("message_created", text="Замени фон"))
        expired = self.store.get("u1")
        self.assertEqual(expired.state, "waiting_for_source")
        self.assertIsNone(expired.session_id)
        self.assertEqual(self.provider.calls, 0)
        self.assertFalse(any(message[1] == PROCESSING_TEXT for message in self.transport.messages))
        self.assertIn("Сессия завершилась", self.transport.messages[-1][1])
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT status FROM demo_sessions").fetchone()[0],
                "expired",
            )

        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/source-again")
        )
        refreshed = self.store.get("u1")
        self.assertEqual(refreshed.state, "waiting_for_prompt")
        self.assertIsNotNone(refreshed.session_id)
        self.app.handle(self.event("message_created", text="Замени фон"))
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.get("u1").state, "result_ready")

    def test_processing_preview_original_guard_duplicate_and_unlock_placeholder(self) -> None:
        self.generate_first()
        self.assertTrue(any(row[1] == PROCESSING_TEXT for row in self.transport.messages))
        self.assertTrue(self.transport.edits)
        delivered_path = self.transport.images[-1][1]
        self.assertTrue(delivered_path.is_file())
        self.assertEqual(
            self.transport.images[-1][2],
            "Готово ✨\n"
            "Хотите ещё 2 обработки бесплатно?\n"
            "Пригласите друга — бонус начислится после его первой обработки.",
        )
        self.assertEqual(
            [button.text for button in self.transport.images[-1][3]],
            [
                "⬇️ Получить оригинал",
                "✏️ Исправить",
                "📷 Другое фото",
                "🎁 Пригласить друга — получить +2 обработки",
                "⭐ Оценить",
                "📁 Мои работы",
                "💬 Поделиться мнением",
                "← Назад",
            ],
        )
        self.assertEqual(
            [button.row for button in self.transport.images[-1][3]],
            [0, 1, 1, 2, 3, 4, None, 5],
        )
        self.assertEqual(self.transport.edits[-1][1], "✨ Готово")
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT original_result_path,demo_result_path FROM generation_attempts"
            ).fetchone()
        self.assertEqual(delivered_path, Path(attempt["demo_result_path"]))
        self.assertNotEqual(delivered_path, Path(attempt["original_result_path"]))

        unlock_event = self.callback("result:unlock")
        self.assertIn(
            "⚡ 2 обработки + 1 оригинал — 49 ₽",
            self.transport.messages[-1][1],
        )
        self.assertNotIn(str(attempt["original_result_path"]), self.transport.messages[-1][1])
        callback_message_count = len(self.transport.messages)
        self.assertFalse(self.app.handle(unlock_event))
        self.assertEqual(len(self.transport.messages), callback_message_count)

    def test_result_other_photo_reuses_single_active_screen(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        result_message = self.app.ui.current("u1").message_id
        provider_calls = self.provider.calls
        message_count = len(self.transport.messages)
        edits_before = len(self.transport.edits)
        image_edits_before = len(self.transport.image_edits)
        deletes_before = list(self.transport.deletes)

        self.callback("new:source")

        active = self.app.ui.current("u1")
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(active.message_id, result_message)
        self.assertEqual(len(self.transport.edits), edits_before + 1)
        self.assertEqual(len(self.transport.image_edits), image_edits_before)
        self.assertEqual(self.transport.deletes, deletes_before)
        self.assertNotIn(result_message, self.transport.deletes)
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        self.assertIn("Загрузите другое фото", self.transport.edits[-1][1])
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.visible_ui_message_ids(), {active.message_id})

        self.callback("nav:back:main")
        self.assertEqual(self.app.ui.current("u1").message_id, active.message_id)
        self.assertEqual(self.transport.edits[-1][0], active.message_id)

    def test_result_original_then_other_photo_posts_new_active_message(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        dialog = self.store.get("u1")
        result_message = self.app.ui.current("u1").message_id
        message_count_before_unlock = len(self.transport.messages)
        edits_before_unlock = len(self.transport.edits)
        image_edits_before_unlock = len(self.transport.image_edits)
        deletes_before_unlock = list(self.transport.deletes)
        timeline_before_unlock = len(self.transport.timeline)
        with self.database.transaction() as connection:
            self.demo.commerce.grant_continuation_pack(
                connection,
                user_id=dialog.user_id,
                payment_order_id="test-result-history-order",
                payment_intent_id="test-result-history-intent",
            )
        self.callback("result:unlock")
        self.assertTrue(self.transport.files)
        self.assertEqual(
            self.demo.commerce.entitlement_balance(dialog.user_id).available, 0
        )
        with self.database.read() as connection:
            delivered_version = connection.execute(
                "SELECT unlock_status,delivery_count FROM gallery_versions WHERE id=?",
                (dialog.current_version_id,),
            ).fetchone()
        self.assertEqual(delivered_version["unlock_status"], "unlocked")
        self.assertEqual(delivered_version["delivery_count"], 1)
        original_message = f"file-{len(self.transport.files)}"
        confirmation_message = self.app.ui.current("u1").message_id
        self.assertNotEqual(confirmation_message, result_message)
        self.assertEqual(len(self.transport.messages), message_count_before_unlock + 1)
        self.assertEqual(len(self.transport.edits), edits_before_unlock)
        self.assertEqual(len(self.transport.image_edits), image_edits_before_unlock)
        self.assertEqual(self.transport.deletes, deletes_before_unlock + [result_message])
        self.assertEqual(self.visible_ui_message_ids(), {confirmation_message})
        self.assertEqual(
            self.transport.timeline[timeline_before_unlock:],
            [
                ("send_file", original_message),
                ("delete_message", result_message),
                ("send_message", confirmation_message),
            ],
        )

        provider_calls = self.provider.calls
        message_count = len(self.transport.messages)
        edits_before = len(self.transport.edits)
        image_edits_before = len(self.transport.image_edits)
        deletes_before = list(self.transport.deletes)

        self.callback("new:source")

        dialog = self.store.get("u1")
        active = self.app.ui.current("u1")
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(active.message_id, confirmation_message)
        self.assertEqual(len(self.transport.edits), edits_before + 1)
        self.assertEqual(len(self.transport.image_edits), image_edits_before)
        self.assertEqual(self.transport.deletes, deletes_before)
        self.assertNotIn(original_message, self.transport.deletes)
        self.assertEqual(self.transport.timeline[-1], ("edit_message", active.message_id))
        self.assertEqual(dialog.state, "waiting_for_source")
        self.assertEqual(dialog.pending_action, "initial")
        self.assertIsNone(dialog.session_id)
        self.assertIsNone(dialog.current_version_id)
        upload_message = self.transport.edits[-1]
        self.assertIn("Загрузите другое фото", upload_message[1])
        self.assertIn("Прикрепите фотографию через скрепку 📎", upload_message[1])
        self.assertIn("до 2 фотографий", upload_message[1])
        self.assertIn("вправе его использовать", upload_message[1])
        self.assertEqual(
            [
                (button.text, parse_versioned_action(button.action)[1])
                for button in upload_message[2]
            ],
            [
                ("📄 Публичная оферта", "https://ravuna.ru/legal/offer.html"),
                (
                    "🔐 Обработка персональных данных",
                    "https://ravuna.ru/legal/personal-data.html",
                ),
                ("💬 Поделиться мнением", "feedback:open"),
                ("← Назад", "nav:back:main"),
            ],
        )
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.visible_ui_message_ids(), {active.message_id})

        self.callback("nav:back:main")
        self.assertEqual(self.app.ui.current("u1").message_id, active.message_id)
        self.assertEqual(self.transport.edits[-1][0], active.message_id)
        self.assertNotIn(original_message, self.transport.deletes)

    def test_failed_original_delivery_releases_entitlement_and_retry_is_safe(self) -> None:
        self.generate_first()
        dialog = self.store.get("u1")
        with self.database.transaction() as connection:
            self.demo.commerce.grant_continuation_pack(
                connection,
                user_id=dialog.user_id,
                payment_order_id="test-original-delivery-failure-order",
                payment_intent_id="test-original-delivery-failure-intent",
            )
        provider_calls = self.provider.calls
        edit_balance = self.demo.commerce.balance(dialog.user_id)
        self.transport.file_delivery = False

        self.callback("result:unlock")
        self.assertEqual(
            self.demo.commerce.entitlement_balance(dialog.user_id).available, 1
        )
        self.assertIn("Право на скачивание сохранено", self.transport.messages[-1][1])
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.demo.commerce.balance(dialog.user_id), edit_balance)

        self.callback("result:unlock")
        self.assertEqual(len(self.transport.files), 2)
        self.assertEqual(
            self.demo.commerce.entitlement_balance(dialog.user_id).available, 1
        )
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.demo.commerce.balance(dialog.user_id), edit_balance)
        with self.database.read() as connection:
            statuses = connection.execute(
                "SELECT status,COUNT(*) AS count FROM unlock_entitlements "
                "WHERE user_id=? GROUP BY status",
                (dialog.user_id,),
            ).fetchall()
            version = connection.execute(
                "SELECT unlock_status,delivery_count FROM gallery_versions WHERE id=?",
                (dialog.current_version_id,),
            ).fetchone()
            failures = connection.execute(
                "SELECT COUNT(*) FROM product_events "
                "WHERE event_type='original_delivery_failed'",
            ).fetchone()[0]
        self.assertEqual({row["status"]: row["count"] for row in statuses}, {"available": 1})
        self.assertEqual(version["unlock_status"], "demo")
        self.assertEqual(version["delivery_count"], 0)
        self.assertEqual(failures, 2)

    def test_start_and_direct_reupload_after_result_keep_one_active_screen(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        result_message = self.app.ui.current("u1").message_id
        deletes_before = list(self.transport.deletes)
        image_edits_before = len(self.transport.image_edits)

        self.app.handle(self.event("message_created", text="/start"))

        start_message = self.app.ui.current("u1").message_id
        self.assertNotEqual(start_message, result_message)
        self.assertIn(result_message, self.transport.deletes)
        self.assertEqual(self.transport.deletes, deletes_before + [result_message])
        self.assertEqual(len(self.transport.image_edits), image_edits_before)

        second = self.base / "direct-reupload.png"
        Image.new("RGB", (240, 320), "#7697a8").save(second)
        self.transport.source = second
        self.app.handle(
            self.event("message_created", image_url="https://iu.oneme.ru/direct-reupload")
        )

        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertNotEqual(self.app.ui.current("u1").message_id, start_message)
        self.assertIn(start_message, self.transport.deletes)

    def test_new_source_user_photo_retires_instruction_before_processing_below_input(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        self.callback("new:source")
        instruction_message = self.app.ui.current("u1").message_id
        timeline_start = len(self.transport.timeline)
        provider_calls = self.provider.calls
        self.clock.advance(2)

        user_event = self.event(
            "message_created",
            text="Сделай фон светлее",
            image_url="https://iu.oneme.ru/new-source",
        )
        self.app.handle(user_event)

        active = self.app.ui.current("u1")
        operations = self.transport.timeline[timeline_start:]
        self.assertEqual(self.provider.calls, provider_calls + 1)
        self.assertEqual(operations[0], ("delete_message", instruction_message))
        self.assertEqual(operations[1][0], "send_message")
        self.assertEqual(operations[2][0], "send_image")
        self.assertEqual(operations[3], ("delete_message", operations[1][1]))
        self.assertNotIn(user_event.message_id, self.transport.deletes)
        self.assertEqual(self.visible_ui_message_ids(), {active.message_id})

    def test_ten_callback_navigation_actions_keep_one_active_ui_message(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        active_message = self.app.ui.current("u1").message_id
        message_count = len(self.transport.messages)
        image_count = len(self.transport.images)
        deletes_before = list(self.transport.deletes)
        provider_calls = self.provider.calls

        for _ in range(5):
            old = self.app.ui.current("u1").message_id
            self.callback("result:share")
            self.callback("nav:back:work")
            self.assertIn(old, self.transport.deletes)
            self.assertEqual(self.visible_ui_message_ids(), {self.app.ui.current("u1").message_id})

        self.assertNotEqual(self.app.ui.current("u1").message_id, active_message)
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(len(self.transport.images), image_count + 5)
        self.assertEqual(len(self.transport.deletes), len(deletes_before) + 5)
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.visible_ui_message_ids(), {self.app.ui.current("u1").message_id})

    def test_repeat_from_result_replaces_previous_result_message(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        result_message = self.app.ui.current("u1").message_id
        deletes_before = list(self.transport.deletes)
        image_edits_before = len(self.transport.image_edits)
        self.clock.advance(2)

        self.callback("result:repeat")

        self.assertEqual(self.provider.calls, 2)
        self.assertNotEqual(self.app.ui.current("u1").message_id, result_message)
        self.assertEqual(
            [message_id for message_id in self.transport.deletes if message_id == result_message],
            [result_message],
        )
        self.assertEqual(len(self.transport.image_edits), image_edits_before)
        self.assertGreater(len(self.transport.deletes), len(deletes_before))

    def test_zero_remaining_edits_replaces_edit_actions_with_purchase_offer(self) -> None:
        self.generate_first()

        self.clock.advance(2)
        self.callback("result:repeat")

        self.assertEqual(self.provider.calls, 2)
        self.assertEqual(self.demo.commerce.balance(self.store.get("u1").user_id).available, 0)
        buttons = self.transport.images[-1][3]
        button_texts = [button.text for button in buttons]
        self.assertNotIn("Исправить", button_texts)
        self.assertNotIn("📷 Другое фото", button_texts)
        self.assertIn("Купить за 49 ₽", button_texts)
        self.assertIn("⬇️ Получить оригинал", button_texts)

    def test_zero_balance_start_shows_direct_purchase_and_blocks_stale_upload(self) -> None:
        self.app, _payments = self.paid_application()
        self.generate_first()
        self.clock.advance(2)
        self.callback("result:repeat")
        provider_calls = self.provider.calls

        self.app.handle(self.event("message_created", text="/start"))

        menu = self.transport.messages[-1]
        self.assertIn("У вас закончились обработки.", menu[1])
        self.assertIn("⚡ 2 обработки + 1 оригинал — 49 ₽", menu[1])
        self.assertIn("💎 100 обработок + 50 оригиналов — 1990 ₽", menu[1])
        buy = menu[2][0]
        self.assertEqual(buy.text, "Купить за 49 ₽")
        self.assertRegex(buy.action, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")
        self.callback("upload:ready")
        self.assertEqual(self.store.get("u1").state, "main_menu")
        self.assertEqual(self.provider.calls, provider_calls)

    def test_expired_checkout_deeplink_refreshes_owner_account_order_once(self) -> None:
        self.generate_first()
        self.clock.advance(2)
        self.callback("result:repeat")
        paid_app, payments = self.paid_application()
        account_id = self.store.get("u1").user_id
        old = payments.create_order(
            account_id, None, "expired-max-account", account_purchase=True
        )
        self.clock.advance(31 * 60)
        self.sequence += 1
        refresh = MaxIncomingEvent(
            "bot_started",
            f"start:c1:u1:{self.sequence}",
            "u1",
            "c1",
            self.sequence,
            start_payload=f"payrefresh_{old.public_token}",
        )

        paid_app.handle(refresh)

        menu = self.transport.messages[-1]
        buy = menu[2][0]
        self.assertEqual(buy.text, "Купить за 49 ₽")
        self.assertRegex(buy.action, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")
        self.assertNotEqual(buy.action, payments.short_payment_url(old))
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                2,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM payment_orders WHERE id=?", (old.id,)
                ).fetchone()[0],
                "expired",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM continuation_pack_grants"
                ).fetchone()[0],
                0,
            )

    def test_repeat_payment_button_renews_expired_order_instead_of_reusing_url(self) -> None:
        self.generate_first()
        self.clock.advance(2)
        self.callback("result:repeat")
        paid_app, payments = self.paid_application()
        account_id = self.store.get("u1").user_id
        old = payments.create_order(
            account_id, None, "expired-failed-return", account_purchase=True
        )
        self.clock.advance(31 * 60)
        self.sequence += 1
        returned = MaxIncomingEvent(
            "bot_started",
            f"start:c1:u1:{self.sequence}",
            "u1",
            "c1",
            self.sequence,
            start_payload=f"payfail_{old.public_token}",
        )

        paid_app.handle(returned)

        repeat = self.transport.messages[-1][2][0]
        self.assertEqual(repeat.text, "Обновить ссылку на оплату")
        self.assertEqual(repeat.action, f"payment:renew:{old.public_token}")
        self.assertNotEqual(repeat.action, payments.short_payment_url(old))
        renew = self.event("message_callback", action=repeat.action)
        paid_app.handle(renew)
        self.assertRegex(
            self.transport.messages[-1][2][0].action,
            r"^https://ravuna\.ru/p/[0-9a-f]{32}$",
        )
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                2,
            )

    def test_expired_package_screen_reopen_creates_fresh_exact_version_order(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        dialog = self.store.get("u1")
        with self.database.read() as connection:
            old = connection.execute(
                "SELECT * FROM payment_orders ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        self.clock.advance(31 * 60)

        paid_app._show_continuation_pack_offer(
            self.event("message_callback", action="result:unlock"), dialog
        )

        with self.database.read() as connection:
            orders = connection.execute(
                "SELECT * FROM payment_orders ORDER BY created_at"
            ).fetchall()
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0]["status"], "expired")
        self.assertEqual(orders[1]["status"], "pending")
        self.assertEqual(orders[1]["version_id"], old["version_id"])
        self.assertEqual(orders[1]["payment_purpose"], "original_download")
        self.assertNotEqual(orders[1]["public_token"], old["public_token"])
        self.assertEqual(
            self.transport.messages[-1][2][0].action,
            payments.short_payment_url(payments.order_by_public_token(orders[1]["public_token"])),
        )

    def test_stale_correction_callback_with_zero_edits_opens_checkout_without_prompt(self) -> None:
        self.generate_first()
        self.clock.advance(2)
        self.callback("result:repeat")
        provider_calls = self.provider.calls
        correction_requests = sum(
            message[1] == CORRECTION_REQUEST_TEXT
            for message in self.transport.messages
        )

        self.callback("result:correct")

        dialog = self.store.get("u1")
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(dialog.state, "result_ready")
        self.assertEqual(dialog.pending_action, "checkout")
        self.assertNotEqual(dialog.state, "waiting_for_correction")
        self.assertEqual(
            sum(
                message[1] == CORRECTION_REQUEST_TEXT
                for message in self.transport.messages
            ),
            correction_requests,
        )
        self.assertEqual(self.transport.messages[-1][1], PAYMENT_OFFER_TEXT)

    def test_zero_balance_checkout_targets_new_pending_photo_not_old_work(self) -> None:
        self.enable_single_screen()
        self.app, payments = self.paid_application()
        self.generate_first()
        self.clock.advance(2)
        self.callback("result:repeat")
        old_dialog = self.store.get("u1")
        old_item_id = old_dialog.current_gallery_item_id
        user_id = old_dialog.user_id
        self.assertEqual(self.demo.commerce.balance(user_id).available, 0)

        self.app.handle(self.event("message_created", text="/start"))
        self.assertEqual(self.store.get("u1").state, "main_menu")
        self.callback("upload:ready")
        self.assertEqual(self.store.get("u1").state, "main_menu")
        new_source = self.base / "new-source.png"
        Image.new("RGB", (320, 240), "#b42318").save(new_source)
        self.transport.source = new_source
        provider_calls = self.provider.calls
        with self.database.read() as connection:
            attempts_before = connection.execute(
                "SELECT COUNT(*) FROM generation_attempts"
            ).fetchone()[0]
            error_events_before = connection.execute(
                "SELECT COUNT(*) FROM product_events WHERE event_type='error'"
            ).fetchone()[0]

        self.app.handle(
            self.event(
                "message_created",
                text="Поменять одежду. Улучшить фон.",
                image_url="https://iu.oneme.ru/new-source",
            )
        )

        dialog = self.store.get("u1")
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(dialog.state, "result_ready")
        self.assertEqual(dialog.pending_action, "checkout")
        self.assertIsNone(dialog.current_version_id)
        self.assertIsNotNone(dialog.pending_request_id)
        self.assertNotEqual(dialog.current_gallery_item_id, old_item_id)
        pending_cards = [
            (entry[1], entry[2], entry[3])
            for entry in [*self.transport.images, *self.transport.image_edits]
            if entry[2] == PENDING_EDIT_PAYMENT_TEXT
        ]
        self.assertEqual(len(pending_cards), 1)
        with Image.open(pending_cards[0][0]) as displayed:
            self.assertEqual(displayed.convert("RGB").getpixel((0, 0)), (180, 35, 24))
        self.assertIn("У вас закончились обработки.", PENDING_EDIT_PAYMENT_TEXT)
        with self.database.read() as connection:
            visible_work_ids = {
                connection.execute('SELECT gallery_item_id FROM gallery_versions WHERE id=?',
                                   (entry.id,)).fetchone()[0]
                for entry in self.app.work_gallery.works(user_id, 1).entries
            }
        self.assertIn(old_item_id, visible_work_ids)
        self.assertNotIn(dialog.current_gallery_item_id, visible_work_ids)
        with self.database.read() as connection:
            pending = connection.execute(
                "SELECT * FROM pending_edit_requests WHERE id=?",
                (dialog.pending_request_id,),
            ).fetchone()
            self.assertEqual(pending["gallery_item_id"], dialog.current_gallery_item_id)
            self.assertEqual(pending["prompt"], "Поменять одежду. Улучшить фон.")
            pending_orders = connection.execute(
                """SELECT amount_minor,public_token FROM payment_orders
                   WHERE pending_request_id=? ORDER BY amount_minor""",
                (dialog.pending_request_id,),
            ).fetchall()
            self.assertEqual([row["amount_minor"] for row in pending_orders], [4900, 49000, 199000])
            self.assertEqual(
                {button.action.rsplit("/", 1)[-1] for button in pending_cards[0][2]
                 if button.text.startswith("Купить за ")},
                {row["public_token"] for row in pending_orders},
            )

            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM generation_attempts").fetchone()[0],
                attempts_before,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM gallery_versions WHERE gallery_item_id=?",
                    (dialog.current_gallery_item_id,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM product_events WHERE event_type='error'"
                ).fetchone()[0],
                error_events_before,
            )
        self.assertEqual(self.demo.commerce.balance(user_id).available, 0)

        with self.database.read() as connection:
            intent = connection.execute(
                "SELECT * FROM payment_intents WHERE pending_request_id=?",
                (dialog.pending_request_id,),
            ).fetchone()
            order = connection.execute(
                "SELECT * FROM payment_orders WHERE pending_request_id=?",
                (dialog.pending_request_id,),
            ).fetchone()
            self.assertIsNotNone(intent)
            self.assertEqual(intent["pending_request_id"], dialog.pending_request_id)
            self.assertIsNone(intent["version_id"])
            self.assertIsNone(intent["attempt_id"])
            self.assertEqual(order["pending_request_id"], dialog.pending_request_id)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM payment_intents WHERE pending_request_id=?",
                    (dialog.pending_request_id,),
                ).fetchone()[0],
                3,
            )

        amount = "49.00"
        signature = hashlib.sha256(
            (
                f"{amount}:{order['provider_invoice_id']}:two:"
                f"Shp_order={order['public_token']}"
            ).encode()
        ).hexdigest()
        webhook = payments.process_webhook(
            {
                "OutSum": amount,
                "InvId": str(order["provider_invoice_id"]),
                "Shp_order": order["public_token"],
                "SignatureValue": signature,
            },
            method="POST",
            path="/payments/robokassa/result",
        )
        self.assertTrue(webhook.accepted)
        self.assertTrue(self.app.on_result_paid(order["id"]))
        paid_dialog = self.store.get("u1")
        self.assertEqual(paid_dialog.pending_action, "pending_paid")
        self.assertEqual(paid_dialog.current_gallery_item_id, dialog.current_gallery_item_id)
        self.assertEqual(self.provider.calls, provider_calls)

        self.clock.advance(2)
        process_event = self.event("message_callback", action="pending:process")
        process_event = replace(
            process_event,
            message_id=self.app.ui.current("u1").message_id,
        )
        self.assertTrue(self.app.handle(process_event))
        completed = self.store.get("u1")
        self.assertEqual(self.provider.calls, provider_calls + 1)
        self.assertEqual(self.demo.commerce.balance(user_id).available, 1)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM pending_edit_requests WHERE id=?",
                    (dialog.pending_request_id,),
                ).fetchone()[0],
                "completed",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT gallery_item_id FROM gallery_versions WHERE id=?",
                    (completed.current_version_id,),
                ).fetchone()[0],
                dialog.current_gallery_item_id,
            )

        screen = self.app.ui.current("u1")
        self.app.handle(replace(self.event("bot_started"), start_payload=f"pay_{order['public_token']}"))
        self.assertEqual(self.app.ui.current("u1"), screen)
        self.assertEqual(self.provider.calls, provider_calls + 1)

    def test_historical_pending_edit_does_not_block_new_photo_at_zero_balance(self):
        self.enable_single_screen()
        self.generate_first()
        old = self.store.get("u1")
        balance = self.demo.commerce.balance(old.user_id).available
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_generation_credits(
                connection, user_id=old.user_id,
                delta=-balance,
                reason="test_exhaustion", idempotency_key="historical-pending-exhaust",
            )
            now = self.clock().isoformat()
            connection.execute(
                """INSERT INTO pending_edit_requests(id,platform_user_id,user_id,
                   session_id,gallery_item_id,prompt,status,created_at,updated_at)
                   VALUES('old-pending','u1',?,?,?,'old prompt','completed',?,?)""",
                (old.user_id, old.session_id, old.current_gallery_item_id, now, now),
            )
            connection.execute(
                "UPDATE gallery_items SET original_source_path=? WHERE id=?",
                (str(self.base / "expired-source.png"), old.current_gallery_item_id),
            )
        self.app, _payments = self.paid_application()
        self.clock.advance(2)
        source = self.base / "another-photo.png"
        Image.new("RGB", (320, 240), "#0a7510").save(source)
        self.transport.source = source
        calls = self.provider.calls
        self.app.handle(self.event("message_created", text="Улучшить фон",
                                   image_url="https://iu.oneme.ru/another"))
        text = self.transport.messages[-1][1]
        self.assertIn("Фото сохранено", text)
        self.assertTrue(all(price in text for price in ("49 ₽", "490 ₽", "1990 ₽")))
        self.assertIsNone(self.store.get("u1").pending_request_id)
        self.assertEqual(self.provider.calls, calls)
        self.callback("package:buy:medium")
        with self.database.read() as connection:
            pending = connection.execute("SELECT * FROM pending_edit_requests").fetchone()
            order = connection.execute("SELECT * FROM payment_orders").fetchone()
            current = connection.execute(
                "SELECT gallery_item_id,source_file_path FROM demo_sessions WHERE id=?",
                (old.session_id,),
            ).fetchone()
        self.assertEqual((pending["id"], pending["status"], pending["prompt"]),
                         ("old-pending", "completed", "old prompt"))
        self.assertEqual(order["payment_purpose"], "account_topup")
        self.assertIsNone(order["pending_request_id"])
        self.assertNotEqual(current["gallery_item_id"], old.current_gallery_item_id)
        with Image.open(current["source_file_path"]) as image:
            self.assertEqual(image.convert("RGB").getpixel((0, 0)), (10, 117, 16))
        self.assertEqual(self.demo.commerce.balance(old.user_id).available, 0)

    def test_gallery_with_zero_edits_does_not_offer_correction_or_repeat(self) -> None:
        self.generate_first()
        self.clock.advance(2)
        self.callback("result:repeat")

        self.callback("studio:works")
        item_id = self.store.get("u1").current_gallery_item_id
        self.callback(f"works:open:{item_id}")

        button_texts = [button.text for button in self.transport.images[-1][3]]
        self.assertNotIn("✏️ Исправить", button_texts)
        self.assertNotIn("🎲 Другой вариант", button_texts)
        self.assertIn("Купить за 49 ₽", button_texts)
        self.assertIn(
            "⚡ 2 обработки + 1 оригинал — 49 ₽",
            self.transport.images[-1][2],
        )
        self.assertIn(
            "💎 100 обработок + 50 оригиналов — 1990 ₽",
            self.transport.images[-1][2],
        )

    def test_repeated_payment_click_sends_one_link_without_duplicate_message(self) -> None:
        self.generate_first()
        paid_app, _payments = self.paid_application()

        paid_app.handle(self.event("message_callback", action="result:unlock"))
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_receipts").fetchone()[0],
                1,
            )
        offer_message_id = self.transport.messages[-1][4]
        paid_app.handle(self.event("message_callback", action="package:buy"))
        message_count = len(self.transport.messages)
        stale = replace(
            self.event("message_callback", action="package:buy"),
            message_id=offer_message_id,
            text=PAYMENT_OFFER_TEXT,
        )
        paid_app.handle(stale)

        payment_cards = [
            message for message in self.transport.messages
            if message[1] == PAYMENT_OFFER_TEXT
            and message[2]
            and message[2][0].text == "Купить за 49 ₽"
            and message[2][0].action.startswith("https://ravuna.ru/p/")
        ]
        self.assertEqual(len(payment_cards), 1)
        self.assertFalse(
            any(message[1] == PAYMENT_LINK_TEXT for message in self.transport.messages)
        )
        self.assertEqual(len(self.transport.messages), message_count)
        self.assertEqual(self.transport.callbacks[-1][1], "Экран уже изменился")
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_receipts").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    """SELECT COUNT(*) FROM payment_attempts
                       WHERE purpose='max_checkout_card'"""
                ).fetchone()[0],
                0,
            )

    def _open_live_checkout(self, *, topup=False, amount=49):
        self.enable_single_screen()
        self.app, payments = self.paid_application()
        self.generate_first()
        if topup:
            self.app.handle(self.event("message_created", text="/start"))
            self.callback("package:choose")
        else:
            self.callback("result:unlock")
        with self.database.read() as c:
            order = c.execute("SELECT * FROM payment_orders WHERE payment_purpose=? AND amount_minor=?",
                              ("account_topup" if topup else "original_download", amount * 100)).fetchone()
        invoice, token = str(order["provider_invoice_id"]), order["public_token"]
        total = f"{amount}.00"
        values = dict(OutSum=total, InvId=invoice, Shp_order=token,
                      SignatureValue=hashlib.sha256(f"{total}:{invoice}:two:Shp_order={token}".encode()).hexdigest())
        return order, lambda: payments.process_webhook(values, method="POST", path="/payments/robokassa/result")

    def test_result_topup_shows_live_menu_without_browser(self):
        order, confirm = self._open_live_checkout(topup=True, amount=490)
        self.assertTrue(confirm().accepted)
        self.assertTrue(self.app.on_result_paid(order["id"]))
        self.assertEqual(self.store.get("u1").state, "main_menu")
        self.assertEqual(self.app.ui.current("u1").screen, "main_menu")
        self.assertFalse(self.transport.files)
        self.assertEqual(self.demo.commerce.balance(order["user_id"]).available, 23)
        self.assertEqual(self.demo.commerce.entitlement_balance(order["user_id"]).available, 11)

    def test_all_tariffs_are_links_on_first_menu_and_reuse_unpaid_orders(self):
        self._open_live_checkout(topup=True)
        payments = self.app.payments

        def verify_links(cards):
            # The single-screen transport may update the menu in place.
            buttons = next(entry for entry in reversed(cards) if "Автосписаний и подписки нет." in entry[1])[2]
            links = {int(b.text.split()[2]): b.action for b in buttons if b.text.startswith("Купить за ")}
            self.assertEqual(set(links), {49, 490, 1990})
            for rub, link in links.items():
                self.assertRegex(link, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")
                token = link.rsplit("/", 1)[-1]
                self.assertEqual(dict(payments.payment_redirect_form(token).fields)["OutSum"], f"{rub}.00")
                self.assertEqual(payments.order_by_public_token(token).purpose, "account_topup")
            return links

        first = verify_links(self.transport.messages + self.transport.edits)
        messages, edits = len(self.transport.messages), len(self.transport.edits)
        self.callback("package:choose")
        self.assertEqual(verify_links(self.transport.messages[messages:] + self.transport.edits[edits:]), first)
        with self.database.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0], 3)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM continuation_pack_grants").fetchone()[0], 0)

    def test_result_updates_exact_checkout_without_browser_and_plain_reopen_preserves_it(self):
        order, confirm = self._open_live_checkout()
        checkout = self.app.ui.current("u1")
        with self.database.read() as c:
            choices = c.execute(
                "SELECT amount_minor,public_token FROM payment_orders WHERE version_id=? ORDER BY amount_minor",
                (order["version_id"],),
            ).fetchall()
        self.assertEqual([row["amount_minor"] for row in choices], [4900, 49000, 199000])
        self.assertEqual(
            set(checkout.context["checkout_hashes"]),
            {hashlib.sha256(row["public_token"].encode()).hexdigest() for row in choices},
        )
        self.app.handle(self.event("bot_started"))
        self.assertEqual(self.app.ui.current("u1"), checkout)
        self.assertTrue(confirm().accepted)
        self.assertTrue(self.app.on_result_paid(order["id"]))
        self.assertTrue(confirm().duplicate)
        result = self.app.ui.current("u1")
        self.assertEqual(result.screen, "original_ready")
        self.app.handle(self.event("bot_started"))
        self.assertEqual(self.app.ui.current("u1"), result)
        self.assertEqual(len(self.transport.files), 1)
        self.assertEqual(self.demo.commerce.entitlement_balance(order["user_id"]).available, 0)

    def test_late_result_preserves_newer_dialog_and_allows_explicit_exact_recovery(self):
        order, confirm = self._open_live_checkout()
        self.app.handle(self.event("message_created", text="/start"))
        before = self.store.get("u1"), self.app.ui.current("u1")
        self.assertTrue(confirm().accepted)
        self.assertTrue(self.app.on_result_paid(order["id"]))
        self.assertEqual((self.store.get("u1"), self.app.ui.current("u1")), before)
        self.assertFalse(self.transport.files)
        payload = f"pay_{order['public_token']}"
        self.assertIn(payload, self.transport.messages[-1][2][0].action)
        self.app.handle(replace(self.event("bot_started"), start_payload=payload))
        delivered = self.app.ui.current("u1")
        self.app.handle(replace(self.event("bot_started"), start_payload=payload))
        self.assertEqual(self.app.ui.current("u1"), delivered)
        self.assertEqual(len(self.transport.files), 1)
        self.assertEqual(self.store.get("u1").current_version_id, order["version_id"])

    def test_busy_dialog_does_not_block_result_or_replace_screen(self):
        order, confirm = self._open_live_checkout()
        before = self.app.ui.current("u1")
        self.assertTrue(confirm().accepted)
        with ThreadPoolExecutor(max_workers=1) as pool, self.app._dialog_lock("u1"):
            self.assertTrue(pool.submit(self.app.on_result_paid, order["id"]).result(timeout=3))
        self.assertEqual(self.app.ui.current("u1"), before)
        self.assertFalse(self.transport.files)

    def test_payment_return_waits_for_resulturl_then_delivers_exact_original(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        selected_version = self.store.get("u1").current_version_id
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        with self.database.read() as connection:
            order = connection.execute("SELECT * FROM payment_orders").fetchone()
            original = Path(connection.execute(
                "SELECT original_path FROM gallery_versions WHERE id=?",
                (selected_version,),
            ).fetchone()[0])
        pending_return = replace(
            self.event("message_created", text="/start"),
            start_payload=f"pay_{order['public_token']}",
        )
        paid_app.handle(pending_return)
        self.assertEqual(self.transport.messages[-1][1], "Проверяем оплату…")
        self.assertEqual(
            self.demo.commerce.entitlement_balance(order["user_id"]).available, 0
        )

        amount = "49.00"
        signature = hashlib.sha256(
            (
                f"{amount}:{order['provider_invoice_id']}:two:"
                f"Shp_order={order['public_token']}"
            ).encode()
        ).hexdigest()
        self.assertTrue(payments.process_webhook(
            {
                "OutSum": amount,
                "InvId": str(order["provider_invoice_id"]),
                "Shp_order": order["public_token"],
                "SignatureValue": signature,
            },
            method="POST",
            path="/payments/robokassa/result",
        ).accepted)
        file_count = len(self.transport.files)
        confirmed_return = replace(
            self.event("message_created", text="/start"),
            start_payload=f"pay_{order['public_token']}",
        )
        paid_app.handle(confirmed_return)

        self.assertEqual(len(self.transport.files), file_count + 1)
        self.assertEqual(self.transport.files[-1][1], original)
        self.assertEqual(self.store.get("u1").current_version_id, selected_version)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT status FROM payment_orders WHERE id=?", (order["id"],)).fetchone()[0],
                "delivered",
            )

    def test_payment_status_is_read_only_and_shows_live_balance_after_resulturl(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        offer = self.transport.messages[-1]
        self.assertIn(
            "баланс обновится автоматически в течение нескольких секунд",
            offer[1],
        )
        status_button = next(
            button for button in offer[2] if button.text == "Проверить оплату"
        )
        token = status_button.action.rsplit(":", 1)[-1]

        paid_app.handle(
            self.event("message_callback", action=status_button.action)
        )
        pending = self.transport.messages[-1]
        self.assertIn("Оплата пока не подтверждена", pending[1])
        self.assertIn("СБП или другой картой", pending[1])
        with self.database.read() as connection:
            order = connection.execute(
                "SELECT * FROM payment_orders WHERE public_token=?", (token,)
            ).fetchone()
            self.assertEqual(order["status"], "pending")
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM continuation_pack_grants"
                ).fetchone()[0],
                0,
            )

        signature = hashlib.sha256(
            (
                f"49.00:{order['provider_invoice_id']}:two:"
                f"Shp_order={order['public_token']}"
            ).encode()
        ).hexdigest()
        self.assertTrue(
            payments.process_webhook(
                {
                    "OutSum": "49.00",
                    "InvId": str(order["provider_invoice_id"]),
                    "Shp_order": order["public_token"],
                    "SignatureValue": signature,
                },
                method="POST",
                path="/payments/robokassa/result",
            ).accepted
        )
        file_count = len(self.transport.files)
        paid_app.handle(
            self.event("message_callback", action=status_button.action)
        )
        confirmed = self.transport.messages[-1]
        self.assertIn("Оплата подтверждена ✅", confirmed[1])
        self.assertIn("⚡ Обработки: 3", confirmed[1])
        self.assertIn("🖼 Оригиналы без водяного знака: 1", confirmed[1])
        self.assertEqual(confirmed[2][0].action, f"payment:refresh:{token}")
        self.assertEqual(len(self.transport.files), file_count)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM continuation_pack_grants"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_events").fetchone()[0],
                1,
            )

    def test_expired_payment_status_offers_refresh_without_mutation(self) -> None:
        self.generate_first()
        paid_app, _payments = self.paid_application()
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        status_button = next(
            button
            for button in self.transport.messages[-1][2]
            if button.text == "Проверить оплату"
        )
        token = status_button.action.rsplit(":", 1)[-1]
        self.clock.advance(31 * 60)

        paid_app.handle(
            self.event("message_callback", action=status_button.action)
        )

        status = self.transport.messages[-1]
        self.assertIn("Ссылка на оплату устарела", status[1])
        self.assertEqual(status[2][0].text, "Обновить ссылку на оплату")
        self.assertEqual(status[2][0].action, f"payment:renew:{token}")
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM payment_orders WHERE public_token=?", (token,)
                ).fetchone()[0],
                "pending",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM payment_audit WHERE event_type='checkout_expired'"
                ).fetchone()[0],
                0,
            )

    def test_unlock_offer_reuses_selected_preview_without_creating_payment(self) -> None:
        self.generate_first()
        paid_app, _payments = self.paid_application()
        selected_version_id = self.store.get("u1").current_version_id
        with self.database.read() as connection:
            selected_preview = Path(connection.execute(
                """SELECT preview_watermarked_path FROM gallery_versions
                   WHERE id=?""",
                (selected_version_id,),
            ).fetchone()[0])
        image_count = len(self.transport.images)
        message_count = len(self.transport.messages)

        unlock_events = [
            self.event("message_callback", action="result:unlock"),
            self.event("message_callback", action="result:unlock"),
        ]
        paid_app.handle(unlock_events[0])
        paid_app.handle(unlock_events[1])

        self.assertEqual(len(self.transport.images), image_count + 1)
        self.assertEqual(self.transport.images[-1][1], selected_preview)
        self.assertEqual(self.transport.images[-1][2], "Выбранная фотография")
        self.assertEqual(self.transport.images[-1][3], ())
        offers = [
            message
            for message in self.transport.messages[message_count:]
            if message[1] == PAYMENT_OFFER_TEXT
        ]
        self.assertEqual(len(offers), 1)
        self.assertEqual(
            [(button.text, button.action) for button in offers[0][2]],
            [
                ("Купить за 49 ₽", offers[0][2][0].action),
                (
                    "Проверить оплату",
                    offers[0][2][1].action,
                ),
                (
                    "Купить за 490 ₽",
                    "package:offer:medium",
                ),
                (
                    "Купить за 1990 ₽",
                    "package:offer:large",
                ),
                ("💬 Поделиться мнением", "feedback:open"),
                ("← Назад", "nav:back:work"),
            ],
        )
        with self.database.read() as connection:
            self.assertRegex(offers[0][2][0].action, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )

    def test_back_from_payment_restores_exact_selected_work_without_side_effects(self) -> None:
        self.generate_first()
        paid_app, _payments = self.paid_application()
        selected_version_id = self.store.get("u1").current_version_id
        with self.database.read() as connection:
            selected_preview = Path(
                connection.execute(
                    "SELECT preview_watermarked_path FROM gallery_versions WHERE id=?",
                    (selected_version_id,),
                ).fetchone()[0]
            )
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(self.store.get("u1").user_id)

        paid_app.handle(self.event("message_callback", action="result:unlock"))
        back_events = [
            self.event("message_callback", action="nav:back:work"),
            self.event("message_callback", action="nav:back:work"),
        ]
        paid_app.handle(back_events[0])

        restored = self.store.get("u1")
        self.assertEqual(restored.state, "gallery")
        self.assertEqual(restored.pending_action, NAV_WORK)
        self.assertEqual(restored.current_version_id, selected_version_id)
        self.assertEqual(self.transport.images[-1][1], selected_preview)
        self.assertEqual(self.transport.images[-1][3][-1].text, "← Назад")
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(
            self.demo.commerce.balance(restored.user_id),
            balance,
        )
        image_count = len(self.transport.images)
        message_count = len(self.transport.messages)
        paid_app.handle(back_events[1])
        self.assertEqual(len(self.transport.images), image_count)
        self.assertEqual(len(self.transport.messages), message_count)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )

    def test_large_package_offer_uses_same_selected_version_and_exact_price(self) -> None:
        self.generate_first()
        paid_app, _payments = self.paid_application()
        selected_version_id = self.store.get("u1").current_version_id
        paid_app.handle(self.event("message_callback", action="result:unlock"))

        paid_app.handle(
            self.event("message_callback", action="package:offer:large")
        )

        offer = self.transport.messages[-1]
        self.assertIn("1990 ₽", offer[1])
        self.assertIn("100 обработок", offer[1])
        self.assertIn("50 оригиналов", offer[1])
        self.assertIn("Автосписаний и подписки нет", offer[1])
        self.assertEqual(offer[2][0].text, "Купить за 1990 ₽")
        self.assertRegex(offer[2][0].action, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")
        with self.database.read() as connection:
            order = connection.execute(
                """SELECT * FROM payment_orders
                   WHERE product_code='continuation_pack_100_plus_50'"""
            ).fetchone()
        self.assertIsNotNone(order)
        self.assertEqual(order["version_id"], selected_version_id)
        self.assertEqual(order["amount_minor"], 199_000)
        self.assertEqual(order["generation_credit_quantity"], 100)
        self.assertEqual(order["unlock_entitlement_quantity"], 50)

    def test_back_from_correction_clears_transient_state_without_generation_or_debit(self) -> None:
        self.generate_first()
        selected_version_id = self.store.get("u1").current_version_id
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(self.store.get("u1").user_id)

        self.callback("result:correct")
        self.assertEqual(self.store.get("u1").state, "waiting_for_correction")
        self.callback("nav:back:work")

        restored = self.store.get("u1")
        self.assertEqual(restored.state, "gallery")
        self.assertIsNone(restored.pending_prompt)
        self.assertEqual(restored.pending_action, NAV_WORK)
        self.assertEqual(restored.current_version_id, selected_version_id)
        self.assertEqual(self.transport.images[-1][3][-1].text, "← Назад")
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.demo.commerce.balance(restored.user_id), balance)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                0,
            )

    def test_preview_sample_removal_offers_original_without_generation_or_debit(self) -> None:
        self.generate_first()
        dialog = self.store.get("u1")
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_unlock_entitlements(
                connection,
                user_id=dialog.user_id,
                delta=1,
                reason="watermark guidance test",
                idempotency_key="watermark-guidance-entitlement",
            )
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(dialog.user_id).available

        self.callback("result:correct")
        self.app.handle(
            self.event("message_created", text="убери слово образец")
        )

        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.demo.commerce.balance(dialog.user_id).available, balance)
        self.assertEqual(self.transport.images[-1][2], PREVIEW_WATERMARK_GUIDANCE_TEXT)
        self.assertIn(
            ("⬇️ Получить оригинал без водяного знака", "result:unlock"),
            [(button.text, button.action) for button in self.transport.images[-1][3]],
        )

    def test_preview_watermark_removal_offers_original_without_generation(self) -> None:
        self.generate_first()
        dialog = self.store.get("u1")
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_unlock_entitlements(
                connection,
                user_id=dialog.user_id,
                delta=1,
                reason="watermark guidance test",
                idempotency_key="watermark-guidance-watermark-entitlement",
            )
        provider_calls = self.provider.calls

        self.callback("result:correct")
        self.app.handle(
            self.event("message_created", text="Пожалуйста, убери водяной знак")
        )

        self.assertEqual(self.provider.calls, provider_calls)
        self.assertIn("добавляет Ravuna", self.transport.images[-1][2])

    def test_unrelated_source_text_removal_remains_normal_correction(self) -> None:
        self.generate_first()
        self.settings = replace(self.settings, image_direct_prompt_enabled=True)
        self.app.settings = self.settings
        dialog = self.store.get("u1")
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(dialog.user_id).available

        self.clock.advance(2)
        self.callback("result:correct")
        self.app.handle(
            self.event("message_created", text="убери надпись с футболки")
        )

        self.assertEqual(self.provider.calls, provider_calls + 1)
        self.assertEqual(
            self.demo.commerce.balance(dialog.user_id).available,
            balance - 1,
        )

    def test_preview_watermark_request_without_entitlement_uses_payment_flow(self) -> None:
        self.generate_first()
        self.app, _payments = self.paid_application()
        dialog = self.store.get("u1")
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(dialog.user_id).available

        self.callback("result:correct")
        self.app.handle(
            self.event("message_created", text="хочу оригинал без водяного знака")
        )

        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(self.demo.commerce.balance(dialog.user_id).available, balance)
        self.assertIn(PREVIEW_WATERMARK_GUIDANCE_TEXT, self.transport.messages[-1][1])
        self.assertIn(PAYMENT_OFFER_TEXT, self.transport.messages[-1][1])
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                1,
            )

    def test_preview_watermark_request_replay_is_idempotent(self) -> None:
        self.generate_first()
        dialog = self.store.get("u1")
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_unlock_entitlements(
                connection,
                user_id=dialog.user_id,
                delta=1,
                reason="watermark replay test",
                idempotency_key="watermark-guidance-replay-entitlement",
            )
        self.callback("result:correct")
        event = self.event("message_created", text="дай оригинал")
        provider_calls = self.provider.calls
        balance = self.demo.commerce.balance(dialog.user_id).available

        self.assertTrue(self.app.handle(event))
        image_count = len(self.transport.images)
        self.assertFalse(self.app.handle(event))

        self.assertEqual(self.provider.calls, provider_calls)
        self.assertEqual(len(self.transport.images), image_count)
        self.assertEqual(self.demo.commerce.balance(dialog.user_id).available, balance)

    def test_back_from_waiting_for_photo_returns_main_without_provider_call(self) -> None:
        self.app.handle(self.event("bot_started"))
        self.callback("upload:ready")
        self.assertEqual(self.store.get("u1").state, "waiting_for_source")
        self.assertEqual(self.store.get("u1").pending_action, "initial")
        provider_calls = self.provider.calls

        self.callback("nav:back:main")

        restored = self.store.get("u1")
        self.assertEqual(restored.state, "main_menu")
        self.assertIsNone(restored.pending_prompt)
        self.assertIsNone(restored.pending_action)
        self.assertIsNone(restored.current_gallery_item_id)
        self.assertEqual(self.provider.calls, provider_calls)
        self.assertIn(
            "Что хотите сделать с фотографией?",
            self.transport.messages[-1][1],
        )
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                0,
            )

    def test_parallel_payment_clicks_send_one_card_atomically(self) -> None:
        self.generate_first()
        paid_app, _payments = self.paid_application()
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        events = [
            self.event("message_callback", action="package:buy"),
            self.event("message_callback", action="package:buy"),
        ]

        with ThreadPoolExecutor(max_workers=2) as executor:
            handled = list(executor.map(paid_app.handle, events))

        self.assertEqual(handled, [True, True])
        payment_cards = [
            message for message in self.transport.messages
            if message[1] == PAYMENT_OFFER_TEXT
            and message[2]
            and message[2][0].text == "Купить за 49 ₽"
            and message[2][0].action.startswith("https://ravuna.ru/p/")
        ]
        self.assertEqual(len(payment_cards), 1)
        self.assertEqual(
            sum(
                message[1] == "Ссылка на оплату уже создана."
                for message in self.transport.messages
            ),
            0,
        )
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_receipts").fetchone()[0],
                1,
            )

    def test_stale_paid_purchase_callback_does_not_repeat_delivery(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        paid_app.handle(self.event("message_callback", action="result:unlock"))
        paid_app.handle(self.event("message_callback", action="package:buy"))
        with self.database.read() as connection:
            order = connection.execute("SELECT * FROM payment_orders").fetchone()
            original = Path(connection.execute(
                "SELECT original_path FROM gallery_versions WHERE id=?",
                (order["version_id"],),
            ).fetchone()[0])
        amount = "49.00"
        signature = hashlib.sha256(
            (
                f"{amount}:{order['provider_invoice_id']}:two:"
                f"Shp_order={order['public_token']}"
            ).encode()
        ).hexdigest()
        webhook = payments.process_webhook({
            "OutSum": amount,
            "InvId": str(order["provider_invoice_id"]),
            "Shp_order": order["public_token"],
            "SignatureValue": signature,
        }, method="POST", path="/payments/robokassa/result")
        self.assertTrue(webhook.accepted)
        message_count = len(self.transport.messages)

        file_count = len(self.transport.files)
        paid_app.handle(self.event("message_callback", action="package:buy"))

        self.assertEqual(len(self.transport.files), file_count)
        self.assertEqual(len(self.transport.messages), message_count)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_orders").fetchone()[0],
                1,
            )

    def test_owner_sandbox_payment_grants_pack_then_delivers_exact_original(self) -> None:
        self.generate_first()
        paid_app, payments = self.paid_application()
        event = self.event("message_callback", action="result:unlock")
        paid_app.handle(event)
        self.assertEqual(self.transport.messages[-1][1], PAYMENT_OFFER_TEXT)
        pay_button = self.transport.messages[-1][2][0]
        self.assertEqual(pay_button.text, "Купить за 49 ₽")
        self.assertRegex(pay_button.action, r"^https://ravuna\.ru/p/[0-9a-f]{32}$")
        self.assertEqual(self.transport.messages[-1][2][-1].text, "← Назад")
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM payment_intents").fetchone()[0],
                1,
            )
        with self.database.read() as connection:
            order = connection.execute("SELECT * FROM payment_orders").fetchone()
            original = Path(connection.execute(
                "SELECT original_path FROM gallery_versions WHERE id=?",
                (order["version_id"],),
            ).fetchone()[0])
        self.assertEqual(order["payment_purpose"], "original_download")
        amount = "49.00"
        base = f"{amount}:{order['provider_invoice_id']}:two:Shp_order={order['public_token']}"
        signature = hashlib.sha256(base.encode()).hexdigest()
        webhook = payments.process_webhook({
            "OutSum": amount,
            "InvId": str(order["provider_invoice_id"]),
            "Shp_order": order["public_token"],
            "SignatureValue": signature,
        }, method="POST", path="/payments/robokassa/result")
        self.assertTrue(webhook.accepted)
        with self.database.transaction() as connection:
            intent_version_id = connection.execute(
                "SELECT version_id FROM payment_intents WHERE id=?",
                (order["intent_id"],),
            ).fetchone()[0]
            gallery_item_id = connection.execute(
                "SELECT gallery_item_id FROM gallery_versions WHERE id=?",
                (intent_version_id,),
            ).fetchone()[0]
            connection.execute(
                "UPDATE payment_orders SET version_id='decoy-version' WHERE id=?",
                (order["id"],),
            )
        self.store.update(
            "u1",
            current_gallery_item_id=None,
            current_version_id=None,
        )
        file_count = len(self.transport.files)
        self.assertTrue(paid_app.notify_continuation_pack_paid(order["id"]))
        self.assertEqual(len(self.transport.files), file_count + 1)
        self.assertEqual(self.transport.files[-1][1], original)
        paid_dialog = self.store.get("u1")
        self.assertEqual(paid_dialog.current_version_id, intent_version_id)
        self.assertEqual(paid_dialog.current_gallery_item_id, gallery_item_id)
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT status FROM payment_orders WHERE id=?", (order["id"],)).fetchone()[0],
                "delivered",
            )

    def test_true_intent_conflict_is_resolved_without_an_extra_question(self) -> None:
        direct_settings = replace(self.settings, image_direct_prompt_enabled=True)
        self.settings = direct_settings
        self.demo.settings = direct_settings
        self.app.settings = direct_settings
        self.onboard_to_prompt()
        user_text = "Поменяй фон, но фон не меняй"
        with patch(
            "app.max_application.parse_edit_intent",
            side_effect=AssertionError("legacy intent parser must be bypassed"),
        ), patch(
            "app.demo_service.build_provider_prompt",
            side_effect=AssertionError("technical prompt builder must be bypassed"),
        ):
            self.app.handle(
                self.event("message_created", text=user_text)
            )
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.store.get("u1").state, "result_ready")
        self.assertFalse(any("Оставить текущий фон" in row[1] for row in self.transport.messages))
        with self.database.read() as connection:
            attempt = connection.execute(
                "SELECT prompt,provider_prompt FROM generation_attempts"
            ).fetchone()
        self.assertEqual(attempt["prompt"], user_text)
        self.assertEqual(attempt["provider_prompt"], user_text)

    def test_text_after_result_continues_as_field_level_correction(self) -> None:
        self.onboard_to_prompt()
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_generation_credits(
                connection,
                user_id=self.store.get("u1").user_id,
                delta=1,
                reason="test third lineage version",
                idempotency_key="test-lineage-credit",
            )
        phrases = (
            "Замени фон на Альпы",
            "Добавь куртку",
            "Сделай закат",
        )
        for index, phrase in enumerate(phrases):
            if index:
                self.clock.advance(2)
            self.app.handle(self.event("message_created", text=phrase))
            self.assertEqual(
                self.store.get("u1").state,
                "demo_exhausted" if index == 2 else "result_ready",
            )
        self.assertEqual(self.provider.calls, 3)
        with self.database.read() as connection:
            rows = connection.execute(
                """SELECT id,parent_version_id,edit_plan_json
                   FROM gallery_versions ORDER BY version_number"""
            ).fetchall()
        plans = [EditPlan.from_json(row["edit_plan_json"]) for row in rows]
        self.assertEqual(plans[-1].scene.background.setting, "realistic alpine mountains")
        self.assertEqual(plans[-1].scene.outfit.style, "realistic jacket")
        self.assertEqual(plans[-1].scene.lighting.style, "realistic warm sunset light")
        self.assertEqual(rows[1]["parent_version_id"], rows[0]["id"])
        self.assertEqual(rows[2]["parent_version_id"], rows[1]["id"])
        self.assertFalse(any("Что исправить?" in row[1] for row in self.transport.messages))

    def test_result_feedback_is_optional_and_technical_only(self) -> None:
        self.generate_first()
        message_count = len(self.transport.messages)
        self.callback("result:feedback:positive")
        self.assertEqual(len(self.transport.messages), message_count)
        self.callback("result:feedback:negative")
        self.assertEqual(len(self.transport.messages), message_count)
        with self.database.read() as connection:
            row = connection.execute("SELECT * FROM version_feedback").fetchone()
        self.assertEqual(row["sentiment"], "positive")
        self.assertIsNone(row["reason_category"])
        self.assertEqual(self.transport.callbacks[-1][1], "Экран уже изменился")

    def test_result_rating_saves_five_stars_without_provider_call(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        provider_calls = self.provider.calls
        current = self.store.get("u1")

        self.callback("result:rate")

        rating_screen = self.transport.image_edits[-1]
        self.assertEqual(rating_screen[2], "Как вам результат?")
        self.assertEqual(
            [button.text for button in rating_screen[3]],
            ["1 ⭐", "2 ⭐", "3 ⭐", "4 ⭐", "5 ⭐", "← Назад"],
        )

        self.callback("result:rating:5")

        self.assertEqual(
            self.transport.image_edits[-1][2],
            "Спасибо! Рады, что вам понравилось 😊",
        )
        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM user_feedback WHERE feedback_type='rating'"
            ).fetchone()
        self.assertEqual(row["user_id"], current.user_id)
        self.assertEqual(row["version_id"], current.current_version_id)
        self.assertEqual(row["rating"], 5)
        self.assertIsNotNone(row["created_at"])
        self.assertEqual(self.provider.calls, provider_calls)

    def test_low_rating_comment_and_general_feedback_are_saved_safely(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        provider_calls = self.provider.calls
        current = self.store.get("u1")

        self.callback("result:rate")
        self.callback("result:rating:2")

        low_result = self.transport.image_edits[-1]
        self.assertIn("Спасибо за честную оценку", low_result[2])
        self.assertIn(
            "💬 Написать комментарий",
            [button.text for button in low_result[3]],
        )

        self.callback("result:feedback:comment")
        self.assertIn(
            "Команда Ravuna читает все сообщения.", self.transport.edits[-1][1]
        )
        self.app.handle(
            self.event(
                "message_created",
                text="Добавьте более понятную кнопку возврата.",
            )
        )

        with self.database.read() as connection:
            rows = connection.execute(
                "SELECT * FROM user_feedback"
            ).fetchall()
            comment = connection.execute("SELECT * FROM service_feedback").fetchone()
        feedback = {row["feedback_type"]: row for row in rows}
        self.assertEqual(set(feedback), {"rating"})
        self.assertEqual(feedback["rating"]["rating"], 2)
        self.assertEqual(
            comment["message"],
            "Добавьте более понятную кнопку возврата.",
        )
        self.assertEqual(comment["user_id"], current.user_id)
        self.assertEqual(
            comment["version_id"], current.current_version_id
        )
        self.assertIsNotNone(comment["created_at"])
        self.assertEqual(self.store.get("u1").pending_action, "navigation:feedback")
        self.assertEqual(
            self.transport.messages[-1][1],
            "Спасибо! Команда Ravuna получила ваше сообщение 🙌",
        )
        self.assertEqual(self.provider.calls, provider_calls)

    def test_result_general_feedback_entry_uses_same_safe_storage(self) -> None:
        self.enable_single_screen()
        self.generate_first()
        provider_calls = self.provider.calls

        self.callback("result:feedback")

        self.assertIn(
            "💬 Поделитесь мнением о Ravuna", self.transport.edits[-1][1]
        )
        self.assertEqual(
            [button.text for button in self.transport.edits[-1][2]],
            ["← Назад"],
        )
        self.app.handle(
            self.event("message_created", text="Хочу больше примеров обработки.")
        )

        with self.database.read() as connection:
            row = connection.execute(
                "SELECT * FROM service_feedback"
            ).fetchone()
        self.assertEqual(row["message"], "Хочу больше примеров обработки.")
        self.assertEqual(self.provider.calls, provider_calls)

    def test_gallery_navigation_clears_abandoned_correction_state(self) -> None:
        self.generate_first()
        item_id = self.store.get("u1").current_gallery_item_id

        self.callback("result:correct")
        correction = self.store.get("u1")
        self.assertEqual(correction.state, "waiting_for_correction")
        self.assertEqual(correction.pending_action, "correction")

        self.callback("studio:works")
        gallery = self.store.get("u1")
        self.assertEqual(gallery.state, "gallery")
        self.assertIsNone(gallery.pending_prompt)
        self.assertEqual(gallery.pending_action, NAV_WORKS)
        self.assertIsNone(gallery.status_message_id)

        self.callback(f"works:open:{item_id}")
        opened = self.store.get("u1")
        self.assertEqual(opened.state, "gallery")
        self.assertIsNone(opened.pending_prompt)
        self.assertEqual(opened.pending_action, NAV_WORK)

        self.callback("work:history")
        history = self.store.get("u1")
        self.assertEqual(history.state, "gallery")
        self.assertIsNone(history.pending_prompt)
        self.assertEqual(history.pending_action, NAV_WORK)

    def test_back_navigation_returns_history_to_work_and_work_to_list(self) -> None:
        self.generate_first()
        item_id = self.store.get("u1").current_gallery_item_id
        selected_version_id = self.store.get("u1").current_version_id
        provider_calls = self.provider.calls

        self.callback("studio:works")
        self.callback(f"works:open:{item_id}")
        self.callback("work:history")
        self.assertEqual(self.store.get("u1").pending_action, NAV_WORK)

        self.callback("nav:back:work")
        work = self.store.get("u1")
        self.assertEqual(work.pending_action, NAV_WORK)
        self.assertEqual(work.current_version_id, selected_version_id)
        self.assertEqual(self.transport.images[-1][3][-1].text, "← Назад")

        self.callback("nav:back:works")
        works = self.store.get("u1")
        self.assertEqual(works.pending_action, NAV_WORKS)
        self.assertTrue(
            any(
                image[2] == "📂 Мои работы\n\nДо 3 последних готовых результатов. Выберите фотографию."
                and image[3][-1].text == "← Назад"
                for image in self.transport.images
            )
        )
        self.assertEqual(self.provider.calls, provider_calls)

    def test_correction_repeat_gallery_navigation_favorite_and_physical_delete(self) -> None:
        self.generate_first()
        first = self.store.get("u1").current_version_id
        with self.database.read() as connection:
            selected_preview = Path(connection.execute(
                "SELECT preview_watermarked_path FROM gallery_versions WHERE id=?",
                (first,),
            ).fetchone()[0])
        image_count = len(self.transport.images)
        self.callback("result:correct")
        self.assertEqual(self.store.get("u1").state, "waiting_for_correction")
        self.assertEqual(len(self.transport.images), image_count + 1)
        self.assertEqual(self.transport.images[-1][1], selected_preview)
        self.assertEqual(self.transport.images[-1][2], "Выбранная фотография")
        self.assertEqual(self.transport.images[-1][3], ())
        self.assertEqual(self.transport.messages[-1][1], CORRECTION_REQUEST_TEXT)
        self.assertEqual(
            self.transport.edits[-1], ("image-1", result_actions(1).text, ())
        )
        self.clock.advance(2)
        self.app.handle(self.event("message_created", text="Сделай лицо естественнее"))
        second = self.store.get("u1").current_version_id
        self.clock.advance(2)
        with self.database.transaction() as connection:
            self.demo.commerce.adjust_generation_credits(
                connection,
                user_id=self.store.get("u1").user_id,
                delta=1,
                reason="test repeat lineage version",
                idempotency_key="test-repeat-credit",
            )
        self.callback("result:repeat")
        dialog = self.store.get("u1")
        third = dialog.current_version_id
        with self.database.read() as connection:
            versions = connection.execute(
                """SELECT id,parent_version_id,correction_prompt,effective_prompt
                   FROM gallery_versions ORDER BY version_number"""
            ).fetchall()
            session = connection.execute("SELECT successful_generations FROM demo_sessions").fetchone()
            root = Path(connection.execute(
                "SELECT storage_root_path FROM gallery_items WHERE id=?",
                (dialog.current_gallery_item_id,),
            ).fetchone()[0])
        self.assertEqual([row["id"] for row in versions], [first, second, third])
        self.assertEqual(versions[1]["parent_version_id"], first)
        self.assertEqual(versions[1]["correction_prompt"], "Сделай лицо естественнее")
        self.assertEqual(versions[2]["parent_version_id"], second)
        self.assertEqual(versions[2]["effective_prompt"], versions[1]["effective_prompt"])
        self.assertEqual(session["successful_generations"], 3)

        self.callback("result:favorite")
        self.callback("studio:works")
        self.assertTrue(
            any("📂 Мои работы" in image[2] for image in self.transport.images[-3:])
        )
        self.callback(f"works:open:{dialog.current_gallery_item_id}")
        self.callback("work:history")
        self.callback("work:previous")
        self.assertEqual(self.store.get("u1").current_version_id, third)
        self.callback("work:main")
        self.assertTrue(self.transport.images)

        self.callback("result:delete")
        self.assertIn("Переместить работу", self.transport.messages[-1][1])
        self.callback("delete:confirm")
        self.assertTrue(root.exists())
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT deleted FROM gallery_items").fetchone()[0], 1
            )
        self.assertEqual(self.store.get("u1").state, "deleted")
        self.callback("delete:restore")
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT deleted FROM gallery_items").fetchone()[0], 0
            )
        self.assertEqual(self.store.get("u1").state, "gallery")

    def test_policy_refusal_allows_a_changed_description_without_an_extra_debit(self):
        self.onboard_to_prompt()
        self.provider.fail = PolicyRejectedError("provider diagnostic", reason="characters")
        event = self.event("message_created", text="Первое описание")
        self.app.handle(event)
        self.app.handle(event)
        text = self.transport.edits[-1][1]
        self.assertIn("авторским правом", text)
        self.assertIn("Попытка не списана", text)
        self.assertNotIn("provider diagnostic", text)
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.provider.fail = None
        self.clock.advance(2)
        self.app.handle(self.event("message_created", text="Добавь снег"))
        with self.database.read() as connection:
            statuses = connection.execute("SELECT status FROM generation_attempts ORDER BY created_at").fetchall()
            used = connection.execute("SELECT successful_generations FROM demo_sessions").fetchone()[0]
        self.assertEqual(len(statuses), 2)
        self.assertEqual(statuses[0][0], "rejected_policy")
        self.assertEqual(used, 1)

    def test_send_failure_and_technical_failure_do_not_debit(self) -> None:
        self.onboard_to_prompt()
        self.transport.image_delivery = False
        self.app.handle(self.event("message_created", text="Измени фон"))
        with self.database.read() as connection:
            session = connection.execute(
                "SELECT successful_generations FROM demo_sessions"
            ).fetchone()
            attempt = connection.execute(
                "SELECT status FROM generation_attempts"
            ).fetchone()
        self.assertEqual(session[0], 0)
        self.assertEqual(attempt[0], "delivery_failed")
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertEqual(
            self.transport.edits[-1][1],
            "Изображение создано, но не удалось отправить его в MAX. Попытка не списана.",
        )

        self.provider.fail = RuntimeError("provider unavailable")
        self.transport.image_delivery = True
        self.clock.advance(2)
        technical = self.event("message_created", text="Измени фон")
        self.assertTrue(self.app.handle(technical))
        with self.database.read() as connection:
            self.assertEqual(
                connection.execute("SELECT successful_generations FROM demo_sessions").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM generation_attempts ORDER BY created_at DESC LIMIT 1"
                ).fetchone()[0],
                "failed_technical",
            )
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertEqual(
            self.transport.edits[-1][1],
            "Сервис временно недоступен. Попытка не списана.",
        )

    def test_transport_error_marks_event_retryable(self) -> None:
        self.app.handle(self.event("bot_started"))
        self.callback("legal:accept_all")
        self.transport.fail_next_message = True
        event = self.event("message_callback", action="custom")
        with self.assertRaises(MaxTransportError):
            self.app.handle(event)
        self.assertTrue(self.store.begin_event(event.event_key, event.event_type))

    def test_product_errors_have_distinct_safe_copy(self) -> None:
        cases = (
            (
                ProviderTimeoutError("technical"),
                "Обработка заняла слишком много времени. Попытка не списана — попробуйте ещё раз.",
            ),
            (
                ProviderUnavailableError("technical"),
                "Сервис временно недоступен. Попытка не списана.",
            ),
            (
                ProviderQuotaError("technical"),
                "Сервис временно недоступен. Попытка не списана.",
            ),
            (
                PolicyRejectedError("technical"),
                "ИИ отклонил запрос, но не уточнил причину. "
                "Попробуйте другое фото или измените описание.\n\nПопытка не списана.",
            ),
            (
                PolicyRejectedError("private reason", reason="characters"),
                "ИИ не может использовать в этой сцене персонажей, защищённых авторским правом. "
                "Попробуйте описать своего персонажа: его внешность, одежду и движения.\n\nПопытка не списана.",
            ),
            (
                ProviderInvalidRequestError("technical"),
                "Не удалось выполнить обработку. Попробуйте переформулировать запрос проще.",
            ),
            (
                DeliveryError("technical"),
                "Изображение создано, но не удалось отправить его в MAX. Попытка не списана.",
            ),
            (
                DailyBudgetError("technical"),
                "Сегодня бесплатная обработка временно недоступна. Попробуйте позже.",
            ),
            (
                ImageTooLargeError("technical"),
                "Файл слишком большой. Отправьте изображение до 15 МБ.",
            ),
        )
        event = self.event("message_created", text="request")
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                self.app._show_demo_error(event, error)
                self.assertEqual(self.transport.messages[-1][1], expected)

    def test_restart_recovery_finishes_stale_processing_status(self) -> None:
        self.store.get_or_create("u1", "c1")
        self.store.transition(
            "u1", "processing", force=True, status_message_id="status-old"
        )
        self.assertEqual(self.app.recover_interrupted_processing(), 1)
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertIsNone(self.store.get("u1").status_message_id)
        self.assertIn("Обработка прервалась", self.transport.edits[-1][1])

    def test_restart_recovery_does_not_block_service_when_max_is_unavailable(self) -> None:
        self.store.get_or_create("u1", "c1")
        self.store.transition(
            "u1", "processing", force=True, status_message_id="status-old"
        )
        self.transport.fail_next_edit = True
        self.transport.fail_next_message = True
        self.assertEqual(self.app.recover_interrupted_processing(), 1)
        self.assertEqual(self.store.get("u1").state, "waiting_for_prompt")
        self.assertIsNone(self.store.get("u1").status_message_id)

    def test_telemetry_contains_events_but_never_prompt_text(self) -> None:
        self.generate_first()
        with self.database.read() as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(product_events)")
            }
            events = {
                row[0] for row in connection.execute("SELECT event_type FROM product_events")
            }
        self.assertNotIn("prompt", columns)
        self.assertTrue(
            {"start", "photo_uploaded", "prompt_submitted", "processing_started", "result_delivered"}
            <= events
        )
