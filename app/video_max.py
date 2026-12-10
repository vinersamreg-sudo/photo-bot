"""MAX sandbox pilot: source/brief, one checkout and in-chat MP4 delivery."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from app.max_adapter import Button
from app.max_ui_shell import parse_versioned_action
from app.max_transport import MaxTransportError
from app.video_orders import KINDS, MAX_INPUT_BYTES, TERMS_VERSION, VideoCheckoutUnavailable
from app.video_privacy import REAL_TERMS_VERSION, SUBJECTS, load_policy, permits, pilot_owner
from app.video_profiles import (AUDIO_LABELS, DEFAULT_PROFILE, PRICE_MINOR, PROFILE_CHOICES, PROFILES,
                                price_label, validate_audio, voice_limit)
from app.video_provider import GeminiOmni, RemoteGeminiOmni

LOG = logging.getLogger(__name__)
BACK = Button("← В главное меню", "nav:back:main")
DEMO_NAME = {"archive": "archive", "together": "couple", "card": "new-year",
             "shoot": "photoshoot", "wb": "wildberries", "ozon": "ozon", "ad": "coffee"}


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
            if event.image_url and current.screen.startswith("video_") and current.screen != "video_source":
                self.app.transport.send_message(actor, "Сначала пройдите шаги видеозаказа, затем загрузите фото.", ())
                return True
            if current.screen == "video_source" and event.image_url:
                if not self._source_step_allowed(current.context):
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
            if current.screen == "video_brief" and text and not event.image_url:
                self._sound(actor, current.context, text)
                return True
            if current.screen == "video_voice" and text and not event.image_url:
                context = current.context
                try:
                    validate_audio(PROFILES[context["profile"]], "voice", text)
                except ValueError:
                    self._voice(actor, context, retry=True)
                    return True
                self._checkout(actor, dialog, context, "voice", text)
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
        elif action.startswith("video:kind:") and current_step == "video_menu":
            kind = action.rsplit(":", 1)[-1]
            if kind not in KINDS:
                return True
            if kind == "ozon":
                self.send(actor, "Формат видеообложки Ozon · 8 секунд · до 20 МБ.\n"
                          "Выберите 1:1, только если кабинет продавца подтверждает его для вашей категории.",
                          tuple(Button(PROFILES[p].ratio, "video:profile:" + p)
                                for p in PROFILE_CHOICES[kind]), "profile", {"kind": kind})
            else:
                self._profile(actor, kind, PROFILE_CHOICES.get(kind, (DEFAULT_PROFILE,))[0])
        elif action.startswith("video:profile:") and current_step == "video_profile":
            profile = action.rsplit(":", 1)[-1]
            kind = context.get("kind")
            if profile in PROFILE_CHOICES.get(kind, ()):
                self._profile(actor, kind, profile)
        elif action == "video:agree" and current_step == "video_agree" and not self.jobs.production:
            self._source_step(actor, dialog, {**context, "terms": TERMS_VERSION,
                                               "agreed": self.jobs.clock().isoformat()})
        elif action == "video:real" and current_step == "video_agree":
            policy = load_policy(self.app.settings)
            if policy:
                self.send(actor, "Заказ оформляет совершеннолетний. Если вам 18+, укажите, кто на фото. "
                          "Возраст человека на фото может отличаться от вашего.",
                          tuple(Button(SUBJECTS[s], "video:subject:" + s) for s in SUBJECTS if s in policy["subjects"]),
                          "subject", {**context, "consent": {"policy_sha256": policy["sha256"],
                                                             "revision": policy["revision"],
                                                             "offer_revision": policy["offer_revision"]}})
        elif action.startswith("video:subject:") and current_step == "video_subject":
            policy = self._matching_policy(context)
            subject = action.rsplit(":", 1)[-1]
            if policy and subject in policy["subjects"]:
                rights = {"self_adult": "Подтвердите, что на фото только вы и вы вправе его использовать.",
                          "other_adults": "Подтвердите основание для всех людей на фото. Исходник проверяется до оплаты.",
                          "guardian": "Подтвердите, что вы законный представитель ребёнка и разрешаете использовать фото. "
                                      "До обработки проверяются полномочия и права в отношении всех людей на фото."}[subject]
                self.send(actor, rights,
                          (Button("Подтверждаю право", "video:rights"),), "rights",
                          self._record_consent({**context, "consent": {**context["consent"], "subject": subject}},
                                               "buyer_adult_at"))
        elif action == "video:rights" and current_step == "video_rights":
            policy = self._matching_policy(context)
            if policy:
                self.send(actor, policy["processing_notice"],
                          (Button("Согласен на обработку", "video:processing"),), "processing",
                          self._record_consent(context, "rights_at"))
        elif action == "video:processing" and current_step == "video_processing":
            policy = self._matching_policy(context)
            if policy:
                self.send(actor, f"Передача в Gemini для создания одного видео.\n"
                          f"Получатель: {policy['recipient']}\nСтраны: {policy['countries']}\n"
                          f"{policy['transfer_notice']}\nОтзыв: {policy['withdrawal_contact']}",
                          (Button("Разрешаю передачу", "video:transfer"),), "transfer",
                          self._record_consent(context, "processing_at"))
        elif action == "video:transfer" and current_step == "video_transfer":
            policy = self._matching_policy(context)
            if policy:
                self.send(actor, f"Условия заказа: одно видео за {price_label()}.\n{policy['offer_notice']}",
                          (Button("Принимаю условия заказа", "video:offer"),), "offer",
                          self._record_consent(context, "transfer_at"))
        elif action == "video:offer" and current_step == "video_offer":
            stamped = self._record_consent(context, "offer_at")
            self._source_step(actor, dialog, {**stamped, "terms": REAL_TERMS_VERSION,
                                               "agreed": stamped["consent"]["offer_at"]})
        elif action.startswith("video:work:") and current_step == "video_source":
            if context.get("terms") != REAL_TERMS_VERSION or not self._source_step_allowed(context):
                raise ValueError("Video consent missing or outdated")
            with self.app.database.read() as con:
                row = con.execute("""SELECT v.original_path FROM gallery_versions v JOIN gallery_items i
                    ON i.id=v.gallery_item_id WHERE v.id=? AND i.user_id=? AND i.deleted=0
                    AND v.unlock_status='unlocked'""",
                    (action.rsplit(":", 1)[-1], dialog.user_id)).fetchone()
            if not row or not row[0]:
                raise ValueError("Gallery work unavailable")
            self._brief(actor, context, self.jobs.save_source(Path(row[0])))
        elif action == "video:preset" and current_step == "video_brief":
            self._sound(actor, context, KINDS[context["kind"]][1])
        elif action == "video:sound" and current_step == "video_voice":
            self._sound(actor, context, context["prompt"])
        elif action.startswith("video:audio:") and current_step == "video_audio":
            mode = action.rsplit(":", 1)[-1]
            if mode == "voice":
                self._voice(actor, context)
            elif mode in AUDIO_LABELS:
                self._checkout(actor, dialog, context, mode)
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
                self.send(actor, "Согласие на передачу отозвано. Новая отправка в Gemini не начнётся. "
                          "Если запрос уже начался, отзыв не отменяет его задним числом. "
                          "Если заказ оплачен, не платите повторно.",
                          (Button("Статус заказа", "video:status:" + token),), "order")
        return True

    def _matching_policy(self, context):
        policy = load_policy(self.app.settings)
        if not policy or context.get("consent", {}).get("policy_sha256") != policy["sha256"]:
            return None
        return policy

    def _record_consent(self, context, event):
        return {**context, "consent": {**context.get("consent", {}), event: self.jobs.clock().isoformat()}}

    def _source_step_allowed(self, context):
        if context.get("terms") == TERMS_VERSION:
            return not self.jobs.production and context.get("agreed") and "consent" not in context
        return context.get("terms") == REAL_TERMS_VERSION and permits(self.app.settings, context.get("consent"))

    def _source_step(self, actor, dialog, context):
        if not dialog.user_id or context.get("kind") not in KINDS or not self._source_step_allowed(context):
            self.send(actor, "Условия недоступны или изменились. Откройте видеозаказ заново.", (), "error")
            return
        if context["terms"] != REAL_TERMS_VERSION:
            self.send(actor, "Прикрепите одно синтетическое изображение.", (), "source", context)
            return
        with self.app.database.read() as con:
            choices = con.execute("""SELECT v.id,i.title FROM gallery_versions v JOIN gallery_items i
                ON i.id=v.gallery_item_id WHERE i.user_id=? AND i.deleted=0
                AND v.unlock_status='unlocked' AND v.original_path IS NOT NULL
                ORDER BY v.created_at DESC LIMIT 5""", (dialog.user_id,)).fetchall()
        buttons = tuple(Button((row["title"] or "Работа")[:45], "video:work:" + row["id"]) for row in choices)
        self.send(actor, "Прикрепите одно фото или выберите работу с уже открытым оригиналом.", buttons, "source", context)

    def _profile(self, actor, kind, profile):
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
        if self.jobs.production:
            notice = "Оживите свою, семейную или детскую фотографию. Заказ оформляет взрослый."
            buttons = (Button("Выбрать, кто на фото", "video:real"),) if load_policy(self.app.settings) else ()
        else:
            buttons = (Button("Синтетическое фото", "video:agree"),)
            notice = ("Для синтетического фото подтвердите выбор только если вам 18+, у вас есть права на исходник "
                      "и вы разрешаете передать его Google для этого видео.")
            if load_policy(self.app.settings):
                buttons += (Button("Сценарий реального фото", "video:real"),)
        self.send(actor, f"{title} · {price_label()}\n{PROFILES[profile].description}\n\n{desc}\n\n{notice}",
                  buttons, "agree", {"kind": kind, "profile": profile})

    def _brief(self, actor, context, source):
        if context.get("terms") == REAL_TERMS_VERSION and not self.jobs.validate_real_source(source, context["consent"]):
            self.send(actor, "Этот исходник пока не допущен к передаче. Оплата не открыта.", (), "error")
            return
        self.send(actor, "Выберите готовый сценарий или напишите свой (до 400 символов).",
                  (Button("Использовать готовый сценарий", "video:preset"),), "brief",
                  {**context, "source": source})

    def _sound(self, actor, context, prompt):
        if not prompt.strip() or len(prompt) > 400:
            self._brief(actor, context, context["source"])
            return
        self.send(actor, "Какой звук добавить?",
                  tuple(Button(label, "video:audio:" + mode) for mode, label in AUDIO_LABELS.items()),
                  "audio", {**context, "prompt": prompt})

    def _voice(self, actor, context, retry=False):
        count = voice_limit(PROFILES[context["profile"]])
        prefix = "Текст слишком длинный или не на русском. " if retry else ""
        self.send(actor, f"{prefix}Пришлите короткий текст по-русски (до {count} слов, числа — словами).",
                  (Button("Выбрать другой звук", "video:sound"),), "voice", context)

    def _checkout(self, actor, dialog, context, mode, voice=""):
        s = self.app.settings
        profile = context.get("profile", DEFAULT_PROFILE)
        if not (s.video_provider_enabled and self.jobs.can_export(profile)
                and self._source_step_allowed(context)):
            self.send(actor, "Видеогенерация выключена. Оплата недоступна.", (), "error")
            return
        try:
            row = self.jobs.create(dialog.user_id, context["kind"], context["prompt"], context["source"],
                                   agreed_at=context.get("agreed"), profile=profile, audio_mode=mode, voice_text=voice,
                                   transfer_consent=context.get("consent"))
        except VideoCheckoutUnavailable:
            reason = ("В закрытом пилоте доступен один заказ в пределах подтверждённого бюджета. Оплата не открыта."
                      if self.jobs.production else "Сейчас нет свободного бюджета на новое видео. Оплата не открыта.")
            self.send(actor, reason,
                      tuple(Button(label, "video:audio:" + code) for code, label in AUDIO_LABELS.items()),
                      "audio", context)
            return
        self._present_order(actor, row)

    def _present_order(self, actor, row, *, renew_failed=False):
        token = row["token"]
        check = Button("Проверить оплату и видео", "video:status:" + token)
        controls = (check,)
        if row["terms_version"] == REAL_TERMS_VERSION and not row["transfer_revoked_at"]:
            controls += (Button("Отозвать согласие на передачу", "video:revoke:" + token),)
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
                self.send(actor, f"{summary}\nРазовая оплата, не подписка. "
                          "После подтверждения видео запустится автоматически.", buttons, "order")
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
