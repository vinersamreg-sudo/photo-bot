"""Small loopback HTTP listener for Robokassa ResultURL notifications."""

from __future__ import annotations

import logging
import secrets
import threading
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qsl, urlsplit

from app.payments import (
    PaymentError,
    PaymentExpired,
    PaymentService,
    PaymentStatus,
    PaymentUnavailable,
)
from app.video_orders import VIDEO_RETURN_PREFIX


LOGGER = logging.getLogger(__name__)
MAX_BODY_BYTES = 64 * 1024


class PaymentWebhookServer:
    """Runs behind the host HTTPS reverse proxy; never serves public TLS itself."""

    def __init__(
        self,
        service: PaymentService,
        host: str,
        port: int,
        path: str,
        *,
        accepting_callbacks: bool = True,
        verify_duplicate_callback: bool = False,
        on_paid: Callable[[str], object] | None = None,
    ) -> None:
        self.service = service
        self.video = getattr(service, "video", None)
        self.host = host
        self.port = port
        self.path = path
        self.accepting_callbacks = accepting_callbacks
        self.verify_duplicate_callback = verify_duplicate_callback
        self.on_paid = on_paid
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._server is not None:
            return
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "RavunaPaymentWebhook/1"

            def log_message(self, format: str, *args: object) -> None:
                LOGGER.info("Payment webhook request completed")

            def _empty(self, status: int, *, location: str | None = None) -> None:
                self.send_response(status)
                if location is not None:
                    self.send_header("Location", location)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _android_return(self):
                self._page(200, "Вернитесь в приложение Ravuna",
                           "Закройте браузер и проверьте статус в приложении. Если деньги списались, не платите повторно.")

            def _page(
                self,
                status: int,
                title: str,
                message: str,
                *,
                recovery_url: str | None = None,
                status_url: str | None = None,
                action_url: str | None = None,
                action_label: str = "Обновить состояние",
            ) -> None:
                action = (
                    f'<p><a href="{escape(action_url, quote=True)}">'
                    f"{escape(action_label)}</a></p>"
                    if action_url else ""
                )
                recovery = (
                    '<details><summary>Не нашли покупку в чате?</summary>'
                    f'<p><a href="{escape(recovery_url, quote=True)}">Вернуться к этой покупке</a></p>'
                    '<p>Если MAX предложит запустить бота, подтвердите переход к этой покупке.</p></details>'
                    if recovery_url else ""
                )
                check = (
                    f'<p><a href="{escape(status_url, quote=True)}">Проверить статус здесь</a></p>'
                    if status_url else ""
                )
                body = (
                    "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<style>body{font:18px/1.5 system-ui;max-width:30rem;margin:2rem auto;padding:0 1rem}'
                    'h1{font-size:1.5rem}a,summary{display:inline-block;padding:.6rem 0}</style>'
                    f"<title>{escape(title)}</title></head><body>"
                    f"<main><h1>{escape(title)}</h1><p>{escape(message)}</p>{action}{check}{recovery}</main>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'none'; "
                                 "style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)

            def _payment_form(self, token: str, *, video_order=None) -> None:
                if video_order is not None:
                    form = owner.video.form(video_order, owner.service._public_origin())
                else:
                    form = owner.service.payment_redirect_form(token)
                    order = owner.service.order_by_public_token(token)
                    owner.service.record_journey(order, "payment_link_opened")
                nonce = secrets.token_urlsafe(18)
                fields = "".join(
                    '<input type="hidden" name="{}" value="{}">'.format(
                        escape(name, quote=True), escape(value, quote=True)
                    )
                    for name, value in form.fields
                )
                body = (
                    '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>Переходим к оплате…</title></head><body>'
                    '<main><p>Переходим к безопасной оплате…</p>'
                    f'<form id="robokassa-payment" method="post" action="{escape(form.action_url, quote=True)}">'
                    f'{fields}<noscript><button type="submit">Перейти к оплате</button></noscript>'
                    '</form></main>'
                    f'<script nonce="{nonce}">document.getElementById("robokassa-payment").submit();</script>'
                    '</body></html>'
                ).encode("utf-8")
                action = urlsplit(form.action_url)
                action_origin = f"{action.scheme}://{action.netloc}"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}'; form-action {action_origin}; "
                    "base-uri 'none'; frame-ancestors 'none'",
                )
                self.end_headers()
                self.wfile.write(body)

            def _handle_browser(self, parsed) -> bool:
                path = parsed.path.rstrip("/")
                routes = (
                    ("/p/", "checkout"),
                    ("/payment/success/", "success"),
                    ("/payment/fail/", "fail"),
                )
                route = next(((prefix, kind) for prefix, kind in routes if path.startswith(prefix)), None)
                if route is None:
                    return False
                if self.command != "GET":
                    self._empty(405)
                    return True
                prefix, kind = route
                token = path[len(prefix):]
                if "/" in token:
                    self._page(404, "Ссылка недоступна", "Проверьте ссылку и попробуйте снова.")
                    return True
                video = owner.video
                video_order = video.checkout_job(token) if video and len(token) == 32 else None
                if video_order:
                    if owner.service.android_order(video_order["user_id"]):
                        if kind == "checkout":
                            try:
                                if video_order["token"] != token:
                                    raise ValueError("Superseded checkout")
                                self._payment_form(token, video_order=video_order)
                            except ValueError:
                                self._android_return()
                        else:
                            self._android_return()
                        return True
                    chat = owner.service.bot_link()
                    state = video_order["state"]
                    paid = bool(video_order["paid_at"])
                    if kind == "checkout":
                        try:
                            if video_order["token"] != token:
                                raise ValueError("Superseded video checkout")
                            self._payment_form(token, video_order=video_order)
                        except ValueError:
                            if paid:
                                title, message = ("Возврат подтверждён" if state == "refunded" else "Оплата подтверждена",
                                                  "Повторно платить не нужно. Сообщения о заказе придут в тот же чат.")
                            elif video_order["cancelled_at"]:
                                title, message = "Заказ отменён", "Если деньги списались, не платите повторно."
                            elif video_order["expires_at"] <= video.clock().isoformat() or video_order["token"] != token:
                                title, message = ("Ссылка устарела", "Откройте «Мои заказы видео» в Ravuna и обновите ссылку, "
                                                  "только если не платили. Если деньги списались, не платите повторно.")
                            else:
                                title, message = ("Оплата сейчас недоступна",
                                                  "Вернитесь в чат и откройте заказ. Если деньги списались, не платите повторно.")
                            self._page(410, title, message, action_url=chat, action_label="Открыть Ravuna в MAX")
                    else:
                        # Robokassa adds transaction fields to ReturnURL. Do not
                        # forward any of them (including the signature) to MAX.
                        # This redirect cannot mark an order paid: ResultURL
                        # still owns payment confirmation and chat notification.
                        target = owner.service.bot_link(VIDEO_RETURN_PREFIX + token)
                        if target:
                            self._empty(303, location=target)
                            return True
                        if state == "refunded":
                            title, message = "Возврат подтверждён", "Повторно платить не нужно."
                        elif paid:
                            title, message = ("Оплата подтверждена",
                                              "Повторно платить не нужно. Сообщения о заказе придут в этот чат.")
                        elif kind == "success":
                            title, message = ("Ждём подтверждения оплаты",
                                              "Не платите повторно. Когда оплата подтвердится, сообщим в MAX.")
                        else:
                            title, message = ("Оплата пока не подтверждена",
                                              "Вернитесь в чат Ravuna. Если деньги списались, не платите повторно.")
                        self._page(
                            200, title, message + " Если оплата открыта внутри MAX, закройте окно кнопкой ×: "
                            "под ним уже открыт чат Ravuna. Если вы в Safari, переключитесь обратно в MAX.",
                        )
                    return True
                try:
                    order = owner.service.order_by_public_token(token)
                    if owner.service.android_order(order.user_id):
                        if kind == "checkout":
                            try:
                                self._payment_form(token)
                            except (PaymentError, PaymentUnavailable):
                                self._android_return()
                        else:
                            self._android_return()
                        return True
                    if kind == "checkout":
                        self._payment_form(token)
                        return True
                except PaymentExpired:
                    if kind == "checkout":
                        self._page(
                            410,
                            "Ссылка на оплату устарела",
                            "Обновить её можно в Ravuna.",
                            action_url=owner.service.bot_link(f"payrefresh_{token}"),
                            action_label="Вернуться в Ravuna",
                        )
                        return True
                    self._page(
                        404,
                        "Ссылка недоступна",
                        "Срок действия ссылки истёк или она неверна.",
                    )
                    return True
                except (PaymentError, PaymentUnavailable):
                    self._page(404, "Ссылка недоступна", "Срок действия ссылки истёк или она неверна.")
                    return True
                owner.service.record_journey(order, f"{kind}_url_return")
                # The browser route is not a payment verdict. Never force a new
                # bot_started event: ResultURL already updates the existing chat.
                recovery = None
                if order.status in {
                    PaymentStatus.PAID, PaymentStatus.DELIVERY_PENDING, PaymentStatus.DELIVERED
                }:
                    title = "Оплата подтверждена"
                    message = "Пакет начислен. Повторно платить не нужно."
                    recovery = owner.service.bot_link(f"pay_{token}") if (
                        order.purpose != "account_topup" and order.status != PaymentStatus.DELIVERED
                    ) else None
                elif order.status in {
                    PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.REFUND_PENDING
                }:
                    title = "По этой покупке оформляется или проведён возврат"
                    message = "Уточните состояние возврата в поддержке Ravuna."
                    recovery = None
                elif owner.service.is_reusable_order(order) and kind == "success":
                    title = "Проверяем оплату…"
                    message = "Ждём подтверждения Robokassa. Не платите повторно. Обновите страницу или проверьте статус в чате."
                    recovery = owner.service.bot_link(f"pay_{token}")
                else:
                    title = "Оплата пока не подтверждена"
                    message = "Проверьте статус в чате. Если деньги списаны, не платите повторно."
                    recovery = owner.service.bot_link(f"payfail_{token}")
                self._page(
                    200, title,
                    message + " Закройте окно оплаты в MAX, чтобы вернуться в тот же чат Ravuna. "
                    "Если вы в браузере, переключитесь в MAX или откройте чат по ссылке.",
                    action_url=owner.service.bot_link(),
                    action_label="Открыть Ravuna в MAX",
                    recovery_url=recovery,
                    status_url=path if order.status == PaymentStatus.PENDING else None,
                )
                return True

            def _handle(self) -> None:
                parsed = urlsplit(self.path)
                if self._handle_browser(parsed):
                    return
                if parsed.path != owner.path:
                    self.send_error(404)
                    return
                if self.command != "POST":
                    self.send_response(405)
                    self.send_header("Allow", "POST")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                values = dict(parse_qsl(parsed.query, keep_blank_values=True))
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self.send_error(400)
                    return
                if length < 0 or length > MAX_BODY_BYTES:
                    self.send_error(413)
                    return
                try:
                    body = self.rfile.read(length).decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    self.send_error(400)
                    return
                if not owner.accepting_callbacks:
                    # Keep the public transport endpoint observable before the
                    # commercial gate opens, but never acknowledge or process a
                    # callback while the business webhook is disabled.
                    self.send_response(503)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Retry-After", "300")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                values.update(dict(parse_qsl(body, keep_blank_values=True)))
                try:
                    video_result = owner.video.accept(values) if owner.video else None
                    if video_result is not None:
                        status, reply = video_result
                        payload = reply.encode("ascii")
                        self.send_response(status)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(payload)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    result = owner.service.process_webhook(
                        values,
                        method=self.command,
                        path=parsed.path,
                        source=self.client_address[0] if self.client_address else None,
                    )
                except (PaymentError, PaymentUnavailable):
                    LOGGER.warning("Payment webhook rejected safely")
                    self.send_error(503)
                    return
                if (
                    owner.verify_duplicate_callback
                    and result.accepted
                    and not result.duplicate
                ):
                    try:
                        duplicate = owner.service.process_webhook(
                            values,
                            method=self.command,
                            path=parsed.path,
                            source=self.client_address[0] if self.client_address else None,
                        )
                    except (PaymentError, PaymentUnavailable):
                        LOGGER.error("Sandbox duplicate callback probe failed safely")
                        self.send_error(503)
                        return
                    if not (
                        duplicate.accepted
                        and duplicate.duplicate
                        and duplicate.http_status == 200
                        and duplicate.response_text == result.response_text
                    ):
                        LOGGER.error("Sandbox duplicate callback probe invariant failed")
                        self.send_error(503)
                        return
                    LOGGER.info("Sandbox duplicate callback probe passed")
                if result.accepted and not result.duplicate and result.order_id and owner.on_paid:
                    try:
                        owner.on_paid(result.order_id)
                    except Exception as exc:
                        # Payment acknowledgement and ledger grant remain authoritative.
                        # The user notification is retriable and grants nothing itself.
                        LOGGER.error(
                            "Paid package notification deferred (error_type=%s)",
                            type(exc).__name__,
                        )
                response = result.response_text.encode("utf-8")
                self.send_response(result.http_status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(response)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(response)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                self._handle()

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                self._handle()

        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="payment-webhook",
            daemon=True,
        )
        self._thread.start()
        LOGGER.info("Payment webhook listener started (host=%s,port=%s)", self.host, self.port)

    @property
    def bound_port(self) -> int:
        if self._server is None:
            raise RuntimeError("Payment webhook listener is not running")
        return int(self._server.server_address[1])

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        LOGGER.info("Payment webhook listener stopped")
