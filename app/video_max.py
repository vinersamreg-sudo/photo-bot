"""MAX sandbox pilot: source/brief, one checkout and in-chat MP4 delivery."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from app.max_adapter import Button
from app.max_ui_shell import parse_versioned_action
from app.max_transport import MaxTransportError
from app.video_orders import KINDS, MAX_INPUT_BYTES, TERMS_VERSION
from app.video_provider import GeminiOmni

LOG = logging.getLogger(__name__)
BACK = Button("← В главное меню", "nav:back:main")
DEMO_NAME = {"archive": "archive", "together": "couple", "card": "new-year",
             "shoot": "photoshoot", "product": "marketplace", "ad": "coffee"}


class VideoFlow:
    def __init__(self, app):
        self.app = app
        self.jobs = app.payments.video

    def allowed(self, actor):
        s = self.app.settings
        return bool(self.jobs and s.video_enabled and actor in s.max_owner_user_ids
                    and s.max_single_screen_ui_enabled and s.payments_enabled
                    and s.payment_webhook_enabled and s.payment_webhook_listener_enabled
                    and not s.max_poll_observe_only)

    def send(self, actor, text, buttons, step, context=None):
        self.app._send_message(actor, text, (*buttons, BACK), screen="video_" + step,
                               context=context or {})

    def handle(self, event, dialog):
        actor = event.user_id
        _, action = parse_versioned_action(event.callback_payload or "")
        is_video_action = event.event_type == "message_callback" and action.startswith("video:")
        if not self.allowed(actor):
            return is_video_action  # Suppress old or forged video callbacks.
        current = self.app.ui.current(actor)
        try:
            if (event.event_type == "bot_started" and not event.start_payload and current
                    and current.chat_id == event.chat_id and current.screen.startswith("video_")):
                return True
            if is_video_action:
                if event.callback_id:
                    self.app.transport.answer_callback(event.callback_id, "Готово")
                return self._action(actor, action, dialog, current)
            if event.event_type != "message_created" or not current:
                return False
            text = (event.text or "").strip()
            if text.casefold() in {"/start", "старт"}:
                return False
            if current.screen == "video_source" and event.image_url:
                if event.image_attachment_count > 1:
                    self.send(actor, "Пришлите одну фотографию.", (), "source", current.context)
                    return True
                photo = self.jobs.new_source()
                try:
                    self.app.transport.download_image(event.image_url, photo, MAX_INPUT_BYTES)
                    key = self.jobs.save_source(photo)
                finally:
                    if not photo.is_symlink():
                        photo.unlink(missing_ok=True)
                self._brief(actor, current.context, key)
                return True
            if current.screen == "video_brief" and text and not event.image_url:
                self._checkout(actor, dialog, current.context, text)
                return True
            if current.screen in {"video_source", "video_brief"}:
                hint = ("Прикрепите одно фото или выберите работу кнопкой."
                        if current.screen == "video_source" else "Напишите описание или выберите готовый сценарий.")
                self.app.transport.send_message(actor, hint, ())
                return True
        except (ValueError, OSError):
            self.send(actor, "Не удалось подготовить видео. Проверьте фото или выберите другое.", (), "error")
            return True
        return False

    def _action(self, actor, action, dialog, current):
        current_step = current.screen if current else ""
        context = current.context if current else {}
        if action == "video:menu":
            self.send(actor, "🎬 Создать видео · 149 ₽\n6 секунд · 720p · 9:16 · MP4",
                      (*[Button(title, "video:kind:" + code) for code, (title, _) in KINDS.items()],
                       Button("Мои заказы видео", "video:orders")),
                      "menu")
        elif action == "video:orders" and current_step == "video_menu":
            with self.app.database.read() as con:
                orders = con.execute(
                    """SELECT token,kind,created_at FROM video_jobs WHERE user_id=?
                       ORDER BY created_at DESC LIMIT 5""", (dialog.user_id,),
                ).fetchall()
            self.send(actor, "Последние заказы видео" if orders else "У вас пока нет заказов на видео.",
                      tuple(Button(KINDS[row["kind"]][0] + " · " + row["created_at"][:10],
                                   "video:status:" + row["token"]) for row in orders),
                      "orders")
        elif action.startswith("video:kind:") and current_step == "video_menu":
            kind = action.rsplit(":", 1)[-1]
            if kind not in KINDS:
                return True
            title, desc = KINDS[kind]
            media_root = self.app.settings.data_dir / "video-demo"
            demo = media_root / (DEMO_NAME[kind] + "-demo.mp4")
            if (not media_root.is_symlink() and demo.is_file() and not demo.is_symlink()
                    and demo.resolve().parent == media_root.resolve()):
                try:
                    self.app.transport.send_video_file_once(actor, demo, "Синтетический пример Ravuna")
                except MaxTransportError:
                    LOG.info("Video demo temporarily unavailable")
            self.send(actor, f"{title}\n\n{desc}\n\n"
                      "В тестовой среде используйте синтетическое фото без реальных людей. "
                      "Подтвердите, что вам 18+, у вас есть права на исходник и вы разрешаете "
                      "передачу этого синтетического исходника Google для создания видео.",
                      (Button("Подтверждаю · выбрать фото", "video:agree"),),
                      "agree", {"kind": kind})
        elif action == "video:agree" and current_step == "video_agree":
            if not dialog.user_id or context.get("kind") not in KINDS:
                return True
            with self.app.database.read() as con:
                choices = con.execute("""SELECT v.id,i.title FROM gallery_versions v JOIN gallery_items i
                    ON i.id=v.gallery_item_id WHERE i.user_id=? AND i.deleted=0
                    AND v.unlock_status='unlocked' AND v.original_path IS NOT NULL
                    ORDER BY v.created_at DESC LIMIT 5""",
                    (dialog.user_id,)).fetchall()
            buttons = tuple(Button((row["title"] or "Работа")[:45], "video:work:" + row["id"])
                            for row in choices)
            self.send(actor, "Прикрепите одно фото или выберите работу с уже открытым оригиналом.", buttons, "source",
                      {**context, "terms": TERMS_VERSION, "agreed": self.jobs.clock().isoformat()})
        elif action.startswith("video:work:") and current_step == "video_source":
            with self.app.database.read() as con:
                row = con.execute("""SELECT v.original_path FROM gallery_versions v JOIN gallery_items i
                    ON i.id=v.gallery_item_id WHERE v.id=? AND i.user_id=? AND i.deleted=0
                    AND v.unlock_status='unlocked'""",
                    (action.rsplit(":", 1)[-1], dialog.user_id)).fetchone()
            if not row or not row[0]:
                raise ValueError("Gallery work unavailable")
            self._brief(actor, context, self.jobs.save_source(Path(row[0])))
        elif action == "video:preset" and current_step == "video_brief":
            self._checkout(actor, dialog, context, KINDS[context["kind"]][1])
        elif action.startswith("video:status:") and current_step in {"video_order", "video_orders"}:
            token = action.rsplit(":", 1)[-1]
            row = self.jobs.owned(dialog.user_id, token)
            if row:
                self._present_order(actor, row)
        return True

    def _brief(self, actor, context, source):
        self.send(actor, "Выберите готовый сценарий или напишите свой (до 400 символов).",
                  (Button("Использовать готовый сценарий", "video:preset"),), "brief",
                  {**context, "source": source})

    def _checkout(self, actor, dialog, context, prompt):
        s = self.app.settings
        if not (s.video_provider_enabled and s.video_daily_budget_cents and s.gemini_api_key
                and context.get("terms") == TERMS_VERSION):
            self.send(actor, "Видеогенерация выключена. Оплата недоступна.", (), "error")
            return
        row = self.jobs.create(dialog.user_id, context["kind"], prompt, context["source"],
                               agreed_at=context.get("agreed"))
        self._present_order(actor, row)

    def _present_order(self, actor, row):
        token = row["token"]
        check = Button("Проверить оплату и видео", "video:status:" + token)
        if not row["paid_at"]:
            active = (row["expires_at"] > self.jobs.clock().isoformat()
                      and self.app.settings.video_provider_enabled)
            buttons = (Button("Оплатить 149 ₽", self.app.payments._public_origin() + "/p/" + token), check)
            self.send(actor, "Разовая оплата, не подписка. После подтверждения видео запустится автоматически."
                      if active else "Срок ссылки истёк. Если деньги списались, не платите повторно.",
                      buttons if active else (check,), "order")
        else:
            status = {
                "queued": "Оплата подтверждена. Видео в очереди.",
                "running": "Видео создаётся.",
                "generated": "Видео готово и ожидает отправки.",
                "sending": "Видео отправляется в этот чат.",
                "delivered": "Видео уже отправлено в этот чат.",
                "refunded": "Возврат подтверждён.",
            }.get(row["state"], "Оплаченное право сохранено. Нужна проверка поддержки. Не платите повторно.")
            self.send(actor, status, (check,), "order")


class VideoWorker:
    def __init__(self, application):
        self.app = application
        self.jobs = application.payments.video
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.jobs is None:
            return
        self.jobs.recover()
        self.thread = threading.Thread(target=self._run, name="ravuna-video-sandbox", daemon=True)
        self.thread.start()

    def _run(self):
        s = self.app.settings
        adapter = GeminiOmni(s.gemini_api_key) if s.video_provider_enabled and s.gemini_api_key else None
        next_retention = 0.0
        while not self.stop_event.is_set():
            try:
                if time.monotonic() >= next_retention:
                    next_retention = time.monotonic() + 3600
                    self.jobs.purge_eligible_media()
                if adapter:
                    self.jobs.generate_one(adapter)
                if not self.stop_event.is_set():
                    self.jobs.deliver_one(
                        lambda actor, path: self.app.transport.send_video_file_once(actor, path, "Ваше видео Ravuna")
                    )
            except Exception:
                LOG.warning("Video queue tick failed; no request retried in flight")
            self.stop_event.wait(2)

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=1)
