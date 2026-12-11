"""MAX sandbox pilot: source/brief, one checkout and in-chat MP4 delivery."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from app.max_adapter import Button
from app.max_ui_shell import parse_versioned_action
from app.max_transport import MaxTransportError
from app.pd_consent import (
    OFFER_REVISION, OFFER_URL, accept_document, accepted, document_choices, load_consent, offer_accepted,
)
from app.video_orders import KINDS, MAX_INPUT_BYTES, TERMS_VERSION, VideoCheckoutUnavailable
from app.video_privacy import REAL_TERMS_VERSION, load_policy, pilot_owner
from app.video_profiles import AUDIO_LABELS, DEFAULT_PROFILE, PRICE_MINOR, PROFILE_CHOICES, PROFILES, price_label
from app.video_provider import GeminiOmni, RemoteGeminiOmni

LOG = logging.getLogger(__name__)
BACK = Button("← В главное меню", "nav:back:main")
RETIRED_SCREENS = {"video_subject", "video_agree", "video_profile", "video_audio", "video_voice"}
DEMO_NAME = {"archive": "archive", "together": "couple", "card": "new-year",
             "shoot": "photoshoot", "wb": "wildberries", "ozon": "ozon", "ad": "coffee"}
VIDEO_BRIEF = (
    "🎬 Опишите желаемое видео\n\n"
    "Расскажите, что должно происходить в видео.\n"
    "При желании укажите музыку, звуки или текст, который нужно произнести.\n\n"
    "Например:\nдевочка танцует, вокруг падает снег, играет новогодняя музыка."
)


class VideoFlow:
    def __init__(self, app):
        self.app = app
        self.jobs = app.payments.video

    def allowed(self, actor):
        s = self.app.settings
        if self.jobs and self.jobs.production:
            return bool(s.video_enabled and actor == pilot_owner(s) and self.jobs.live_access())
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
        if event.recipient_chat_type not in {None, "dialog"}:
            return is_video_action  # Suppress old or forged video callbacks.
        current = self.app.ui.current(actor)
        if not self.allowed(actor):
            if (event.event_type == "message_created" and event.image_url and current
                    and current.chat_id == event.chat_id and current.screen.startswith("video_")):
                self.app.transport.send_message(actor, "Видеозаказ сейчас недоступен. Фото не обработано.", ())
                return True
            return is_video_action
        if current and current.screen.startswith("video_") and current.chat_id != event.chat_id:
            return is_video_action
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
            if current.screen in RETIRED_SCREENS:
                self._restart(actor)
                return True
            if event.image_url and current.screen.startswith("video_") and current.screen != "video_source":
                self.app.transport.send_message(actor, "Сначала пройдите шаги видеозаказа, затем загрузите фото.", ())
                return True
            if current.screen == "video_source" and event.image_url:
                if not self._source_step_allowed(actor, current.context):
                    raise ValueError("Video consent missing or outdated")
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
            if current.screen == "video_brief" and text:
                self._checkout(actor, dialog, current.context, text)
                return True
            if current.screen in {"video_source", "video_brief"}:
                hint = ("Прикрепите одно фото или выберите работу кнопкой."
                        if current.screen == "video_source" else "Напишите, что должно происходить в видео.")
                self.app.transport.send_message(actor, hint, ())
                return True
            if current.screen.startswith("video_"):
                return True  # Never treat text from a retired video screen as a photo edit.
        except (ValueError, OSError):
            self.send(actor, "Не удалось подготовить видео. Проверьте фото или выберите другое.", (), "error")
            return True
        return False

    def _action(self, actor, action, dialog, current):
        current_step = current.screen if current else ""
        context = current.context if current else {}
        if action == "video:menu":
            self.send(actor, f"🎬 Создать видео · {price_label()}\nMP4 · 6 секунд, для Ozon — 8 секунд",
                      (*[Button(title, "video:kind:" + code) for code, (title, _) in KINDS.items()],
                       Button("Мои заказы видео", "video:orders")),
                      "menu")
        elif action == "video:orders" and current_step == "video_menu":
            orders = self.jobs.recent(dialog.user_id)
            self.send(actor, "Последние заказы видео" if orders else "У вас пока нет заказов на видео.",
                      tuple(Button((KINDS.get(row["kind"], ("Видео для маркетплейса",))[0])
                                   + " · " + row["created_at"][:10],
                                   "video:status:" + row["token"]) for row in orders),
                      "orders")
        elif current_step in RETIRED_SCREENS:
            self._restart(actor)
        elif action.startswith("video:kind:") and current_step == "video_menu":
            kind = action.rsplit(":", 1)[-1]
            if kind not in KINDS:
                return True
            self._profile(actor, dialog, kind, PROFILE_CHOICES.get(kind, (DEFAULT_PROFILE,))[0])
        elif action.startswith("video:doc:") and current_step == "video_pd":
            policy = load_consent(self.app.settings)
            if (self._matching_policy(context) and policy and "gemini_video" in policy["scopes"]
                    and accept_document(self.app.database, actor, policy,
                                        action.removeprefix("video:doc:"), self.jobs.clock())):
                self._unified_source(actor, dialog, context, policy)
            else:
                self.send(actor, "Редакция согласия изменилась. Откройте видеозаказ заново.", (), "error")
        elif action.startswith("video:work:") and current_step == "video_source":
            if context.get("terms") != REAL_TERMS_VERSION or not self._source_step_allowed(actor, context):
                raise ValueError("Video consent missing or outdated")
            with self.app.database.read() as con:
                row = con.execute("""SELECT v.original_path FROM gallery_versions v JOIN gallery_items i
                    ON i.id=v.gallery_item_id WHERE v.id=? AND i.user_id=? AND i.deleted=0
                    AND v.unlock_status='unlocked'""",
                    (action.rsplit(":", 1)[-1], dialog.user_id)).fetchone()
            if not row or not row[0]:
                raise ValueError("Gallery work unavailable")
            self._brief(actor, context, self.jobs.save_source(Path(row[0])))
        elif action.startswith("video:renew:") and current_step == "video_order":
            token = action.rsplit(":", 1)[-1]
            row = self.jobs.owned(dialog.user_id, token)
            if row:
                try:
                    row = self.jobs.renew(dialog.user_id, token)
                except VideoCheckoutUnavailable:
                    self._present_order(actor, row, renew_failed=True)
                else:
                    self._present_order(actor, row)
        elif action.startswith("video:status:") and current_step in {"video_order", "video_orders"}:
            token = action.rsplit(":", 1)[-1]
            row = self.jobs.owned(dialog.user_id, token)
            if row:
                self._present_order(actor, row)
        elif action.startswith("video:revoke:") and current_step == "video_order":
            token = action.rsplit(":", 1)[-1]
            if self.jobs.revoke_transfer(dialog.user_id, token):
                self.send(actor, "Обработка по этому заказу остановлена, если отправка ещё не началась. "
                          "Общее согласие можно отозвать отдельно в меню «О сервисе». "
                          "Если заказ оплачен, не платите повторно.",
                          (Button("Статус заказа", "video:status:" + token),), "order")
        return True

    def _restart(self, actor):
        self.send(actor, "Сценарий видеозаказа обновился. Выберите направление заново.",
                  (Button("К сценариям", "video:menu"),), "error")

    def _matching_policy(self, context):
        policy = load_policy(self.app.settings)
        if not policy or context.get("consent", {}).get("policy_sha256") != policy["sha256"]:
            return None
        return policy

    def _pd_acceptance(self, actor, policy):
        with self.app.database.read() as connection:
            return (accepted(connection, actor, policy, "gemini_video")
                    if offer_accepted(connection, actor) else None)

    def _unified_source(self, actor, dialog, context, policy):
        if not policy or "gemini_video" not in policy["scopes"]:
            self.send(actor, "Условия видеозаказа сейчас недоступны.", (), "error")
            return
        acceptance_id = self._pd_acceptance(actor, policy)
        if not acceptance_id:
            text, buttons = document_choices(self.app.database, actor, policy, "gemini_video", "video:doc:")
            self.send(actor, text, buttons, "pd", context)
            return
        with self.app.database.read() as connection:
            agreed_at = connection.execute(
                "SELECT occurred_at FROM pd_consent_events WHERE id=?", (acceptance_id,)
            ).fetchone()[0]
        self._source_step(actor, dialog, {**context, "terms": REAL_TERMS_VERSION, "agreed": agreed_at,
            "consent": {**context["consent"], "pd_acceptance_id": acceptance_id}})

    def _source_step_allowed(self, actor, context):
        if context.get("terms") == TERMS_VERSION:
            return not self.jobs.production and context.get("agreed") and "consent" not in context
        proof = context.get("consent")
        if context.get("terms") != REAL_TERMS_VERSION or not self._matching_policy(context):
            return False
        acceptance_id = proof.get("pd_acceptance_id")
        return bool(acceptance_id and self._pd_acceptance(actor, load_consent(self.app.settings)) == acceptance_id)

    def _source_step(self, actor, dialog, context):
        if not dialog.user_id or context.get("kind") not in KINDS or not self._source_step_allowed(actor, context):
            self.send(actor, "Условия недоступны или изменились. Откройте видеозаказ заново.", (), "error")
            return
        opening = context.get("opening", "")
        if context["terms"] != REAL_TERMS_VERSION:
            self.send(actor, opening + "Прикрепите одно синтетическое изображение.", (), "source", context)
            return
        with self.app.database.read() as con:
            choices = con.execute("""SELECT v.id,i.title FROM gallery_versions v JOIN gallery_items i
                ON i.id=v.gallery_item_id WHERE i.user_id=? AND i.deleted=0
                AND v.unlock_status='unlocked' AND v.original_path IS NOT NULL
                ORDER BY v.created_at DESC LIMIT 5""", (dialog.user_id,)).fetchall()
        buttons = tuple(Button((row["title"] or "Работа")[:45], "video:work:" + row["id"]) for row in choices)
        upload = "Прикрепите одно фото. Загружайте только материалы, которые вправе использовать."
        if choices:
            upload += " Можно выбрать работу с открытым оригиналом."
        self.send(actor, opening + upload, buttons, "source", context)

    def _profile(self, actor, dialog, kind, profile):
        title, desc = KINDS[kind]
        media_root = self.app.settings.data_dir / "video-demo"
        demo_name = "ozon-square" if profile == "ozon-square-v1" else DEMO_NAME[kind]
        demo = media_root / (demo_name + "-demo.mp4")
        if (not media_root.is_symlink() and demo.is_file() and not demo.is_symlink()
                and demo.resolve().parent == media_root.resolve()):
            try:
                self.app.transport.send_video_file_once(
                    actor, demo, f"Синтетический пример. Одно видео — {price_label()}.")
            except MaxTransportError:
                LOG.info("Video demo temporarily unavailable")
        policy = load_policy(self.app.settings)
        unified = load_consent(self.app.settings)
        opening = f"{title} · {price_label()}\n{PROFILES[profile].description}\n\n{desc}\n\n"
        context = {"kind": kind, "profile": profile, "opening": opening}
        if policy and policy["offer_revision"] == OFFER_REVISION and unified and "gemini_video" in unified["scopes"]:
            self._unified_source(actor, dialog, {**context,
                "consent": {"policy_sha256": policy["sha256"], "revision": policy["revision"],
                            "offer_revision": policy["offer_revision"]}}, unified)
        elif not self.jobs.production:
            self._source_step(actor, dialog, {**context, "terms": TERMS_VERSION,
                                               "agreed": self.jobs.clock().isoformat()})
        else:
            self.send(actor, "Условия видеозаказа сейчас недоступны.", (), "error")

    def _brief(self, actor, context, source):
        if context.get("terms") == REAL_TERMS_VERSION:
            proof = self.jobs.review_real_source(source, context["consent"])
            if not proof:
                self.send(actor, "Это фото пока не допущено к обработке. Прикрепите другое фото: оплата не открыта.",
                          (), "source", context)
                return
            context = {**context, "consent": proof}
        self.send(actor, VIDEO_BRIEF, (), "brief", {**context, "source": source})

    def _checkout(self, actor, dialog, context, prompt):
        if not prompt.strip() or len(prompt) > 400:
            self.send(actor, "Сократите описание до 400 символов.\n\n" + VIDEO_BRIEF, (), "brief", context)
            return
        s = self.app.settings
        profile = context.get("profile", DEFAULT_PROFILE)
        if not (s.video_provider_enabled and self.jobs.can_export(profile)
                    and self._source_step_allowed(actor, context)):
            self.send(actor, "Видеогенерация выключена. Оплата недоступна.", (), "error")
            return
        try:
            row = self.jobs.create(dialog.user_id, context["kind"], prompt, context["source"],
                                   agreed_at=context.get("agreed"), profile=profile, audio_mode="auto",
                                   transfer_consent=context.get("consent"))
        except VideoCheckoutUnavailable:
            reason = ("В закрытом пилоте доступен один заказ в пределах подтверждённого бюджета. Оплата не открыта."
                      if self.jobs.production else "Сейчас нет свободного бюджета на новое видео. Оплата не открыта.")
            self.send(actor, reason, (), "brief", context)
            return
        self._present_order(actor, row)

    def _present_order(self, actor, row, *, renew_failed=False):
        token = row["token"]
        check = Button("Проверить оплату и видео", "video:status:" + token)
        controls = (check,)
        if row["terms_version"] == REAL_TERMS_VERSION and not row["transfer_revoked_at"]:
            controls += (Button("Остановить обработку этого заказа", "video:revoke:" + token),)
        if not row["paid_at"]:
            if row["price_minor"] != PRICE_MINOR:
                self.send(actor, f"Старый счёт больше не открывается. Если деньги списались, не платите повторно. "
                          f"Если оплаты не было, можно создать новый заказ за {price_label()}.",
                          (check, Button("Новый видеозаказ", "video:menu")), "order")
                return
            expired = row["expires_at"] <= self.jobs.clock().isoformat()
            transfer_allowed = self.jobs.transfer_allowed(row)
            active = (transfer_allowed and not expired and not row["source_purged_at"]
                      and self.app.settings.video_provider_enabled and self.jobs.can_export(row["profile"]))
            buttons = (Button(f"Оплатить {price_label(row['price_minor'])}",
                              self.app.payments._public_origin() + "/p/" + token), *controls)
            summary = f'{PROFILES[row["profile"]].description} · {AUDIO_LABELS[row["audio_mode"]]}'
            if active:
                if row["terms_version"] == REAL_TERMS_VERSION:
                    buttons += (Button("Публичная оферта", OFFER_URL),)
                self.send(actor, f"{summary}\nРазовая оплата, не подписка. "
                          "После подтверждения оплаты видео запустится автоматически.", buttons, "order")
            else:
                message = "Ссылка недоступна. Если деньги списались, не платите повторно."
                if row["source_purged_at"]:
                    message += " Для нового заказа загрузите фото заново."
                actions = controls
                if (not self.jobs.production and transfer_allowed and expired and not row["source_purged_at"]
                        and self.app.settings.video_provider_enabled):
                    actions += (Button("Обновить ссылку, если не платили", "video:renew:" + token),)
                if renew_failed:
                    message += " Сейчас обновить её не удалось."
                self.send(actor, message, actions, "order")
        else:
            status = {
                "queued": "Оплата подтверждена. Видео в очереди.",
                "running": "Видео создаётся.",
                "generated": "Видео готово и ожидает отправки.",
                "sending": "Видео отправляется в этот чат.",
                "delivered": "Видео уже отправлено в этот чат.",
                "refunded": "Возврат подтверждён.",
            }.get(row["state"], "Оплаченное право сохранено. Нужна проверка поддержки. Не платите повторно.")
            self.send(actor, status, controls, "order")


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
        self.thread = threading.Thread(target=self._run, name="ravuna-video", daemon=True)
        self.thread.start()

    def _run(self):
        s = self.app.settings
        adapter = None
        if s.video_provider_enabled and self.jobs.provider_configured():
            adapter = RemoteGeminiOmni(s) if self.jobs.production else GeminiOmni(s.gemini_api_key)
        owner = pilot_owner(s) if self.jobs.production else min(s.max_owner_user_ids, default=None)
        label = "закрытый пилот" if self.jobs.production else "песочница"
        next_retention = 0.0
        while not self.stop_event.is_set():
            try:
                if owner and (self.jobs.production or s.video_enabled):
                    self.jobs.alert_one(lambda invoice, code: self.app.transport.send_message(
                        owner, f"Ravuna Video · {label}. Счёт №{invoice}: {code}. Проверьте раздел видео в админке.", ()))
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
