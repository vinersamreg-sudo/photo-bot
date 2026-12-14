"""MAX video orders: source/brief, checkout and in-chat delivery."""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image

from app.max_adapter import Button
from app.max_ui_shell import parse_versioned_action
from app.max_transport import MaxTransportError
from app.pd_consent import (
    OFFER_REVISION, OFFER_URL, accept_document, accepted, document_choices, offer_accepted, video_consent,
)
from app.ai_refusals import VIDEO_BLOCKS, explanation
from app.video_orders import (
    KINDS, MAX_INPUT_BYTES, REAL_TERMS_VERSION, TERMS_VERSION, VIDEO_RETURN_PREFIX, VideoCheckoutUnavailable,
)
from app.video_profiles import AUDIO_LABELS, DEFAULT_PROFILE, PRICE_MINOR, PROFILE_CHOICES, PROFILES, price_label
from app.video_provider import GeminiOmni, RemoteGeminiOmni
from app.work_gallery import GalleryPage, GalleryThumbnail

LOG = logging.getLogger(__name__)
BACK = Button("← В главное меню", "nav:back:main")
EXAMPLE = Button("Посмотреть пример", "video:example")
PAID_REVIEW = ("Оплата получена. Не удалось завершить заказ автоматически. "
               "Проверим заказ и сообщим в этом чате. Повторно платить не нужно.")
RETIRED_SCREENS = {"video_subject", "video_agree", "video_profile", "video_audio", "video_voice"}
DEMO_NAME = {"general": "archive", "archive": "archive", "together": "couple", "card": "new-year",
             "shoot": "photoshoot", "wb": "wildberries", "ozon": "ozon", "ad": "coffee"}
VIDEO_INTAKE = "Прикрепите фото и опишите видео — вместе или по отдельности."
WORKS_BUTTON = Button("Выбрать из моих работ", "video:works:1")
WORKS_PAGE_SIZE = 6
SAMARA = timezone(timedelta(hours=4))
VIDEO_WORKS_FROM = """FROM gallery_versions v JOIN gallery_items i ON i.id=v.gallery_item_id
    WHERE i.user_id=? AND i.deleted=0 AND v.status='succeeded'
    AND v.unlock_status='unlocked' AND v.original_path IS NOT NULL"""
BRIEF_TOO_LONG = "Сократите описание до 400 символов."
VIDEO_BRIEF = (
    "🎬 Опишите желаемое видео\n\n"
    "Расскажите, что должно происходить в видео.\n"
    "При желании укажите музыку, звуки или текст, который нужно произнести.\n\n"
    "Например:\nдевушка танцует, вокруг падает снег, играет новогодняя музыка."
)


def buyer_notice(code):
    if code == "buyer_paid":
        return "Оплата получена. Заказ принят — готовое видео пришлём сюда автоматически."
    if code in VIDEO_BLOCKS:
        return (f"Видео не создано. {explanation(VIDEO_BLOCKS[code])}\n\n"
                "Оплата получена. Проверим заказ для полного возврата. Повторно платить не нужно.")
    return PAID_REVIEW


def paid_status(row):
    if row["state"] == "failed" and row["reason"] in VIDEO_BLOCKS:
        return buyer_notice(row["reason"])
    return {
        "queued": "Оплата подтверждена. Заказ принят — видео пришлём сюда автоматически.",
        "running": "Видео создаётся.",
        "generated": "Видео готово и ожидает отправки.",
        "sending": "Видео отправляется в этот чат.",
        "delivered": "Видео уже отправлено в этот чат.",
        "refunded": "Возврат подтверждён.",
    }.get(row["state"], PAID_REVIEW)


class VideoFlow:
    def __init__(self, app):
        self.app = app
        self.jobs = app.payments.video

    def allowed(self, actor):
        s = self.app.settings
        if self.jobs and self.jobs.production:
            return self.jobs.sales_allowed(actor)
        return bool(self.jobs and s.video_enabled and actor in s.max_owner_user_ids
                    and s.max_single_screen_ui_enabled and s.payments_enabled
                    and s.payment_webhook_enabled and s.payment_webhook_listener_enabled
                    and not s.max_poll_observe_only)

    def send(self, actor, text, buttons, step, context=None, *, fresh=False):
        self.app._send_message(actor, text, (*buttons, BACK), screen="video_" + step,
                               context=context or {}, force_new_message=fresh, notify=fresh)

    def handle(self, event, dialog):
        actor = event.user_id
        _, action = parse_versioned_action(event.callback_payload or "")
        is_video_action = event.event_type == "message_callback" and action.startswith("video:")
        start = event.start_payload or ""
        is_order_return = event.event_type == "bot_started" and start.startswith(VIDEO_RETURN_PREFIX)
        if event.recipient_chat_type not in {None, "dialog"}:
            return is_video_action or is_order_return  # Do not expose order status outside private chats.
        if is_order_return:
            token = start.removeprefix(VIDEO_RETURN_PREFIX)
            row = (self.jobs.owned(dialog.user_id, token)
                   if self.jobs and re.fullmatch(r"[a-f0-9]{32}", token) else None)
            # A browser can return before ResultURL, or during another order.
            # Never offer to pay again or replace the active dialog on a return.
            if not row:
                status = "Не удалось открыть этот заказ. Проверьте раздел «Мои заказы видео» в чате Ravuna."
            elif not row["paid_at"]:
                status = "Оплата пока не подтверждена. Если деньги списались, не платите повторно. Сообщим в этом чате."
            else:
                status = paid_status(row)
            self.app.transport.send_message(actor, status, ())
            return True
        current = self.app.ui.current(actor)
        history_action = action == "video:orders" or action.startswith(("video:status:", "video:revoke:", "video:cancel:"))
        if not self.allowed(actor) and not (self.jobs and is_video_action and history_action):
            if (event.event_type == "message_created" and (event.image_url or (event.text or "").strip().lower() not in {"/start", "старт"}) and current
                    and current.chat_id == event.chat_id and current.screen.startswith("video_")):
                self.app.transport.send_message(actor, "Видеозаказ сейчас недоступен. Фото не обработано.", ())
                return True
            return is_video_action
        if current and current.screen.startswith("video_") and current.chat_id != event.chat_id:
            if not (event.chat_id is None and event.recipient_chat_type == "dialog"
                    and current.chat_id == dialog.chat_id):
                if event.event_type == "message_created":
                    self.app.transport.send_message(actor, "Продолжите заказ в личном диалоге, где вы выбрали видео.", ())
                    return True
                return is_video_action
        try:
            if (event.event_type == "bot_started" and not event.start_payload and current
                    and current.chat_id == event.chat_id and current.screen.startswith("video_")):
                return True
            if is_video_action:
                if event.callback_id:
                    self.app.transport.answer_callback(event.callback_id, "Готово")
                return self._action(actor, action, dialog, current, event_key=event.event_key)
            if event.event_type != "message_created" or not current:
                return False
            text = (event.text or "").strip()
            has_attachment = bool(event.image_url or event.image_attachment_count)
            if not has_attachment and text.casefold() in {"/start", "старт"}:
                return False
            if current.screen in RETIRED_SCREENS:
                self._restart(actor)
                return True
            if current.screen in {"video_source", "video_brief", "video_works"}:
                self._receive_inputs(actor, dialog, current.context, event, text)
                return True
            if current.screen.startswith("video_"):
                hint = {
                    "video_pd": "Примите оферту и согласие кнопками выше, затем отправьте фото и описание.",
                    "video_order": "Заказ уже оформлен. Если ссылки не видно, откройте «Мои заказы видео».",
                }.get(current.screen, "Чтобы создать видео, выберите направление в меню «Создать видео».")
                self.app.transport.send_message(actor, hint, ())
                return True
        except (ValueError, OSError):
            self.send(actor, "Не удалось подготовить видео. Выберите направление и попробуйте ещё раз.",
                      (Button("К сценариям", "video:menu"),), "error")
            return True
        return False

    def _action(self, actor, action, dialog, current, *, event_key):
        current_step = current.screen if current else ""
        context = current.context if current else {}
        if action == "video:menu":
            self.send(actor, f"🎬 Создать видео · {price_label()}\nMP4 · 6 секунд, для Ozon — 8 секунд",
                      (*[Button(title, "video:kind:" + code) for code, (title, _) in KINDS.items()],
                       Button("Мои заказы видео", "video:orders")),
                      "menu")
        elif action == "video:orders":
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
        elif action == "video:example" and current_step in {"video_pd", "video_source", "video_brief"}:
            self._example(actor, context)
        elif action.startswith("video:doc:") and current_step == "video_pd":
            policy = self._matching_policy(context)
            if (policy
                    and accept_document(self.app.database, actor, policy,
                                        action.removeprefix("video:doc:"), self.jobs.clock())):
                self._unified_source(actor, dialog, context, policy)
            else:
                self.send(actor, "Редакция согласия изменилась. Откройте видеозаказ заново.", (), "error")
        elif action == "video:works:back" and current_step == "video_works":
            self._source_step(actor, dialog, context)
        elif action.startswith("video:works:") and current_step in {"video_source", "video_works"}:
            page = action.rsplit(":", 1)[-1]
            if re.fullmatch(r"[1-9][0-9]{0,5}", page):
                self._works_step(actor, dialog, context, int(page))
        elif action.startswith("video:work:") and current_step in {"video_source", "video_works"}:
            if context.get("terms") != REAL_TERMS_VERSION or not self._source_step_allowed(actor, context):
                raise ValueError("Video consent missing or outdated")
            with self.app.database.read() as con:
                row = con.execute(f"SELECT v.original_path {VIDEO_WORKS_FROM} AND v.id=?",
                                  (dialog.user_id, action.rsplit(":", 1)[-1])).fetchone()
            source_key = hashlib.sha256(f"ravuna-video-work:{actor}:{event_key}".encode()).hexdigest()[:32]
            try:
                if not row:
                    raise ValueError("Gallery work unavailable")
                source = self.jobs.save_source(Path(row[0]), source_key=source_key)
            except (ValueError, OSError, Image.DecompressionBombError):
                self._source_step(actor, dialog, context, notice="Это фото недоступно. Выберите другое.")
                return True
            self._continue_intake(actor, dialog, {**context, "source": source})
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
        elif action.startswith("video:cancel:") and current_step == "video_order":
            token = action.rsplit(":", 1)[-1]
            self.jobs.cancel(dialog.user_id, token)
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
        policy = video_consent(self.app.settings)
        if not policy or context.get("policy_sha256") != policy["sha256"]:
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
            self.send(actor, text, (*buttons, EXAMPLE), "pd", context)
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
        policy = self._matching_policy(context)
        if context.get("terms") != REAL_TERMS_VERSION or not isinstance(proof, dict) or not policy:
            return False
        acceptance_id = proof.get("pd_acceptance_id")
        return bool(acceptance_id and self._pd_acceptance(actor, policy) == acceptance_id)

    def _source_step(self, actor, dialog, context, *, notice=""):
        if not dialog.user_id or context.get("kind") not in KINDS or not self._source_step_allowed(actor, context):
            self.send(actor, "Условия видеозаказа недоступны или изменились.",
                      (Button("К сценариям", "video:menu"),), "error")
            return
        opening = notice + "\n\n" if notice else context.get("opening", "")
        if context["terms"] != REAL_TERMS_VERSION:
            self.send(actor, opening + VIDEO_INTAKE + "\nВ тестовом режиме используйте синтетическое изображение.",
                      (EXAMPLE,), "source", context)
            return
        with self.app.database.read() as con:
            has_works = con.execute(f"SELECT 1 {VIDEO_WORKS_FROM} LIMIT 1", (dialog.user_id,)).fetchone()
        upload = ("Прикрепите фото." if context.get("brief") else VIDEO_INTAKE)
        self.send(actor, opening + upload + "\nИспользуйте фото, на которое у вас есть права и согласия.",
                  (EXAMPLE, *((WORKS_BUTTON,) if has_works else ())), "source", context)

    def _works_step(self, actor, dialog, context, page):
        if context.get("terms") != REAL_TERMS_VERSION or not self._source_step_allowed(actor, context):
            raise ValueError("Video consent missing or outdated")
        with self.app.database.read() as con:
            total = con.execute(f"SELECT COUNT(*) {VIDEO_WORKS_FROM}", (dialog.user_id,)).fetchone()[0]
            if total:
                pages = (total + WORKS_PAGE_SIZE - 1) // WORKS_PAGE_SIZE
                page = min(page, pages)
                rows = con.execute(f"""SELECT v.id,v.preview_watermarked_path,v.created_at {VIDEO_WORKS_FROM}
                    ORDER BY v.created_at DESC, v.id DESC LIMIT ? OFFSET ?""",
                    (dialog.user_id, WORKS_PAGE_SIZE, (page - 1) * WORKS_PAGE_SIZE)).fetchall()
        if not total or not rows:
            self._source_step(actor, dialog, context, notice="Нет работ с доступным оригиналом.")
            return
        title = "Выберите фото с открытым оригиналом."
        if pages > 1:
            title += f" Страница {page} из {pages}."
        buttons = []
        entries = []
        gallery = self.app.work_gallery
        for index, row in enumerate(rows, 1):
            timestamp = datetime.fromisoformat(row["created_at"]).astimezone(SAMARA).strftime("%d.%m %H:%M")
            label = f"Фото {index} · {timestamp}"
            buttons.append(Button(label, "video:work:" + row["id"], (index - 1) // 2))
            if gallery._preview_is_available(row["preview_watermarked_path"]):
                entries.append(GalleryThumbnail(row["id"], Path(row["preview_watermarked_path"]),
                                                label, row["created_at"], "succeeded", row["created_at"]))
        if page > 1:
            buttons.append(Button("← Предыдущие", f"video:works:{page - 1}"))
        if page < pages:
            buttons.append(Button("Следующие →", f"video:works:{page + 1}"))
        buttons.append(Button("← К загрузке фото", "video:works:back"))
        if len(entries) == len(rows):
            try:
                current = self.app.ui.current(actor)
                sheet = gallery.contact_sheet(f"video-works:{dialog.user_id}", GalleryPage(tuple(entries), page, pages, total),
                                              (current.revision if current else 0) + 1)
                if self.app._send_image(actor, sheet, title, (*buttons, BACK), screen="video_works",
                                        context=context, force_new_image_message=True):
                    return
            except (OSError, ValueError, MaxTransportError):
                LOG.info("Video photo picker thumbnails temporarily unavailable")
        self.send(actor, title, tuple(buttons), "works", context)

    def _example(self, actor, context):
        media_root = self.app.settings.data_dir / "video-demo"
        demo_name = ("ozon-square" if context.get("profile") == "ozon-square-v1"
                     else DEMO_NAME.get(context.get("kind"), ""))
        demo = media_root / (demo_name + "-demo.mp4")
        if (demo_name and not media_root.is_symlink() and demo.is_file() and not demo.is_symlink()
                and demo.resolve().parent == media_root.resolve()):
            try:
                if self.app.transport.send_video_file_once(
                    actor, demo, f"Пример видео, созданного ИИ. Одно видео — {price_label()}."):
                    return
            except MaxTransportError:
                LOG.info("Video demo temporarily unavailable")
        self.app.transport.send_message(actor, "Пример сейчас недоступен. Вы можете продолжить заказ.", ())

    def _profile(self, actor, dialog, kind, profile):
        title, desc = KINDS[kind]
        unified = video_consent(self.app.settings) if self.jobs.production else None
        opening = f"{title} · {price_label()}\n{PROFILES[profile].description}\n\n{desc}\n\n"
        context = {"kind": kind, "profile": profile, "opening": opening}
        if unified:
            self._unified_source(actor, dialog, {**context, "policy_sha256": unified["sha256"],
                "consent": {"offer_revision": OFFER_REVISION}}, unified)
        elif not self.jobs.production:
            self._source_step(actor, dialog, {**context, "terms": TERMS_VERSION,
                                               "agreed": self.jobs.clock().isoformat()})
        else:
            self.send(actor, "Условия видеозаказа сейчас недоступны.", (), "error")

    def _receive_inputs(self, actor, dialog, context, event, text):
        if not self._source_step_allowed(actor, context):
            self.send(actor, "Согласие изменилось или отозвано. Фото не отправлено на обработку.",
                      (Button("К сценариям", "video:menu"),), "error")
            return
        context = dict(context)
        notice = ""
        if text:
            if len(text) > 400:
                context.pop("brief", None)
                notice = BRIEF_TOO_LONG
            else:
                context["brief"] = text
        if event.image_url or event.image_attachment_count:
            # Never bill for a previous photo if the user's replacement was invalid.
            context.pop("source", None)
            if event.image_attachment_count > 1:
                self._continue_intake(actor, dialog, context, "Пришлите одну фотографию.")
                return
            if not event.image_url:
                self._continue_intake(actor, dialog, context, "Фото не удалось получить. Прикрепите его заново.")
                return
            photo = self.jobs.new_source()
            try:
                self.app.transport.download_image(event.image_url, photo, MAX_INPUT_BYTES)
                # The same MAX event must not reserve a second invoice on a delivery retry.
                source_key = hashlib.sha256(f"ravuna-video-source:{actor}:{event.event_key}".encode()).hexdigest()[:32]
                context["source"] = self.jobs.save_source(photo, source_key=source_key)
            except (MaxTransportError, OSError, ValueError, Image.DecompressionBombError):
                self._continue_intake(actor, dialog, context, "Не удалось открыть фото. Пришлите JPG, PNG или WebP до 8 МБ.")
                return
            finally:
                if not photo.is_symlink():
                    photo.unlink(missing_ok=True)
        self._continue_intake(actor, dialog, context, notice)

    def _continue_intake(self, actor, dialog, context, notice=""):
        if context.get("source"):
            if not notice and context.get("brief"):
                self._checkout(actor, dialog, context, context["brief"])
            else:
                self.send(actor, (notice + "\n\n" if notice else "") + VIDEO_BRIEF, (EXAMPLE,), "brief", context)
        else:
            if context.get("brief"):
                notice = (notice + " " if notice else "") + "Описание сохранено."
            self._source_step(actor, dialog, context, notice=notice)

    def _checkout(self, actor, dialog, context, prompt):
        s = self.app.settings
        profile = context.get("profile", DEFAULT_PROFILE)
        if not self._source_step_allowed(actor, context):
            self.send(actor, "Согласие изменилось или отозвано. Оплата не открыта.",
                      (Button("К сценариям", "video:menu"),), "error")
            return
        if not (s.video_provider_enabled and self.jobs.can_export(profile)):
            self.send(actor, "Видеогенерация сейчас недоступна. Оплата не открыта. Попробуйте позже.",
                      (), "brief", context)
            return
        try:
            row = self.jobs.create(dialog.user_id, context["kind"], prompt, context["source"],
                                   agreed_at=context.get("agreed"), profile=profile, audio_mode="auto",
                                   transfer_consent=context.get("consent"))
        except VideoCheckoutUnavailable:
            self.send(actor, "Сейчас нет свободного бюджета на новое видео. Оплата не открыта.", (), "brief", context)
            return
        except (ValueError, OSError):
            self._continue_intake(actor, dialog, {**context, "source": None},
                                  "Не удалось подготовить заказ. Прикрепите фото заново.")
            return
        self._present_order(actor, row, fresh=True)

    def _present_order(self, actor, row, *, renew_failed=False, fresh=False):
        token = row["token"]
        check = Button("Статус заказа", "video:status:" + token)
        controls = (check,)
        if row["terms_version"] == REAL_TERMS_VERSION and not row["transfer_revoked_at"]:
            controls += (Button("Остановить обработку этого заказа", "video:revoke:" + token),)
        if not row["paid_at"]:
            if row["cancelled_at"]:
                actions = (Button("Новый видеозаказ", "video:menu"),) if self.allowed(actor) else ()
                self.send(actor, "Заказ отменён. Если деньги списались, не платите повторно.", (check, *actions), "order")
                return
            controls += (Button("Отменить заказ", "video:cancel:" + token),)
            if row["price_minor"] != PRICE_MINOR:
                self.send(actor, f"Старый счёт больше не открывается. Если деньги списались, не платите повторно. "
                          f"Если оплаты не было, можно создать новый заказ за {price_label()}.",
                          (check, Button("Новый видеозаказ", "video:menu")), "order")
                return
            expired = row["expires_at"] <= self.jobs.clock().isoformat()
            transfer_allowed = self.jobs.transfer_allowed(row)
            active = (self.allowed(actor) and transfer_allowed and not expired and not row["source_purged_at"]
                      and self.app.settings.video_provider_enabled and self.jobs.can_export(row["profile"]))
            buttons = (Button(f"Оплатить {price_label(row['price_minor'])}",
                              self.app.payments._public_origin() + "/p/" + token), *controls)
            summary = f'{PROFILES[row["profile"]].description} · {AUDIO_LABELS[row["audio_mode"]]}'
            if active:
                if row["terms_version"] == REAL_TERMS_VERSION:
                    buttons += (Button("Публичная оферта", OFFER_URL),)
                self.send(actor, f"{summary}\nРазовая оплата, не подписка. Готовое видео придёт в этот чат. "
                          "Если MAX не откроется после оплаты, закройте окно оплаты или вернитесь в приложение.",
                          buttons, "order", fresh=fresh)
            else:
                message = "Ссылка недоступна. Если деньги списались, не платите повторно."
                if row["source_purged_at"]:
                    message += " Для нового заказа загрузите фото заново."
                actions = controls
                if (self.allowed(actor) and transfer_allowed and expired and not row["source_purged_at"]
                        and self.app.settings.video_provider_enabled):
                    actions += (Button("Обновить ссылку, если не платили", "video:renew:" + token),)
                if renew_failed:
                    message += " Сейчас обновить её не удалось."
                self.send(actor, message, actions, "order")
        else:
            self.send(actor, paid_status(row), controls, "order")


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
        owner = next(iter(s.max_owner_user_ids), None)
        label = "заказы" if self.jobs.production else "песочница"
        next_retention = 0.0
        while not self.stop_event.is_set():
            try:
                if owner and (self.jobs.production or s.video_enabled):
                    self.jobs.alert_one(lambda invoice, code: self.app.transport.send_message(
                        owner, f"Ravuna Video · {label}. Счёт №{invoice}: {code}. Проверьте раздел видео в админке.", ()),
                        skip_buyer=owner)
                self.jobs.notify_buyer_one(lambda actor, code: self.app.transport.send_message(
                    actor, buyer_notice(code), (), notify=True))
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
