"""Native Android transport, serving loopback only behind the Ravuna HTTPS proxy."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

from app import pd_consent as pd
from app.ai_refusals import photo_refusal
from app.commerce import CONTINUATION_PACKAGES
from app.domain import DemoError, DemoLimitError, PaymentRequiredError, PolicyRejectedError
from app.payments import PaymentError
from app.video_orders import KINDS
from app.video_profiles import DEFAULT_PROFILE, PROFILE_CHOICES

PREFIX = "/api/android/v1/"
MAX_BODY = 15 * 1024 * 1024
SCHEMA = """CREATE TABLE IF NOT EXISTS android_accounts(
    login TEXT PRIMARY KEY, actor TEXT UNIQUE NOT NULL, salt BLOB NOT NULL,
    verifier BLOB NOT NULL, session_hash TEXT UNIQUE, valid_until TEXT)"""


class Problem(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


def require(condition, message="Проверьте данные запроса.", status=400):
    if not condition:
        raise Problem(status, message)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def key_for(user, data):
    key = data.get("key")
    require(isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key))
    return digest(f"android:{user}:{key}")


class AndroidAPI:
    def __init__(self, demo, payments, *, registration=False, invitation=None):
        self.demo, self.db, self.settings = demo, demo.database, demo.settings
        self.pay, self.video = payments, payments.video
        self.registration = registration
        self.invitation = invitation
        self.auth_lock = threading.Lock()
        self.auth_times = []
        self.locks = [threading.Lock() for _ in range(64)]
        with self.db.transaction() as con:
            con.execute(SCHEMA)
            con.execute("CREATE TABLE IF NOT EXISTS android_invites(stamp TEXT PRIMARY KEY)")

    def signin(self, data, create):
        name, password = data.get("login"), data.get("password")
        require(isinstance(name, str) and re.fullmatch("[a-z0-9._-]{4,40}", name)
                and isinstance(password, str) and 10 <= len(password) <= 128,
                "Логин: 4–40 символов a–z, 0–9, точка, дефис или _. Пароль: от 10 до 128 символов.")
        require(not create or self.registration, "Регистрация пока закрыта.", 403)
        if create and self.invitation:
            invite = data.get("invite")
            require(isinstance(invite, str) and hmac.compare_digest(digest(invite), self.invitation),
                    "Нужен код закрытого теста.", 403)
        with self.auth_lock:
            now = time.monotonic()
            self.auth_times = [t for t in self.auth_times if now-t < 60]
            require(len(self.auth_times) < 60, "Попробуйте войти через минуту.", 429)
            self.auth_times.append(now)
            with self.db.read() as con:
                row = con.execute("SELECT * FROM android_accounts WHERE login=?", (name,)).fetchone()
            salt = secrets.token_bytes(16) if not row else row["salt"]
            verifier = hashlib.scrypt(password.encode(), salt=salt, n=2**16, r=8, p=2, maxmem=128*1024**2)
            token = secrets.token_hex(32)
            until = (self.demo.clock()+timedelta(days=30)).isoformat()
            with self.db.transaction() as con:
                if create:
                    require(not row, "Логин уже занят. Войдите или выберите другой.", 409)
                    if self.invitation:
                        used = con.execute("INSERT OR IGNORE INTO android_invites VALUES(?)", (self.invitation,))
                        require(used.rowcount, "Приглашение уже использовано. Войдите в аккаунт.", 403)
                    con.execute("INSERT INTO android_accounts VALUES(?,?,?,?,?,?)",
                                (name, "android:"+secrets.token_hex(16), salt, verifier, digest(token), until))
                else:
                    require(row and hmac.compare_digest(verifier, row["verifier"]), "Неверный логин или пароль.", 403)
                    con.execute("UPDATE android_accounts SET session_hash=?,valid_until=? WHERE login=?",
                                (digest(token), until, name))
        return {"session": token}

    def identity(self, token):
        require(re.fullmatch("[a-f0-9]{64}", token), "Войдите в аккаунт.", 401)
        with self.db.read() as con:
            row = con.execute("SELECT actor FROM android_accounts WHERE session_hash=? AND valid_until>?",
                              (digest(token), self.demo.clock().isoformat())).fetchone()
        require(row, "Войдите в аккаунт заново.", 401)
        return row[0]

    def proof(self, actor, scope):
        policy = pd.load_consent(self.settings)
        with self.db.read() as con:
            stamp = pd.accepted(con, actor, policy, scope)
            require(pd.offer_accepted(con, actor) and stamp, "Нужно принять актуальные документы.", 403)
        return {"pd_acceptance_id": stamp, "offer_revision": pd.OFFER_REVISION}

    def profile(self, user, actor):
        policy = pd.load_consent(self.settings)
        with self.db.read() as con:
            offer = pd.offer_accepted(con, actor)
            consent = bool(pd.accepted(con, actor, policy, pd.photo_scope(self.settings)))
            photos = con.execute("""SELECT v.id, v.unlock_status, v.created_at FROM gallery_versions v
                JOIN gallery_items i ON i.id=v.gallery_item_id WHERE i.user_id=? AND i.deleted=0
                AND v.status='succeeded' ORDER BY v.created_at DESC LIMIT 50""", (user,)).fetchall()
            videos = con.execute(f"""SELECT j.id,j.state,j.kind,j.created_at,j.token,j.cancelled_at,
                j.expires_at,j.paid_at,j.profile,j.reason FROM video_jobs j WHERE j.user_id=? AND {self.video._scope}
                ORDER BY j.created_at DESC LIMIT 50""", (user,)).fetchall() if self.video else ()
        balance = self.demo.commerce.balance(user)
        originals = self.demo.commerce.entitlement_balance(user)
        return dict(offer=offer, consent=consent, revision=pd.OFFER_REVISION,
                    policy=policy["sha256"] if policy else "", consentUrl=policy["url"] if policy else "",
                    edits=balance.available, originals=originals.available,
                    packages=[dict(code=p.code, edits=p.generation_credits, originals=p.unlock_entitlements,
                                   price=p.price_minor//100) for p in CONTINUATION_PACKAGES.values()],
                    photos=[dict(r) for r in photos], videos=[self.video_info(r) for r in videos])

    def video_info(self, row):
        info = {k: row[k] for k in ("id", "state", "kind", "created_at", "profile")}
        if row["cancelled_at"]:
            info["state"] = "cancelled"
        elif not row["paid_at"] and row["state"] == "awaiting_payment":
            if row["expires_at"] <= self.demo.clock().isoformat():
                info["state"] = "expired"
            else:
                info["url"] = self.pay._public_origin()+"/p/"+row["token"]
        return info

    def dispatch(self, path, token, data, send):
        if path in ("register", "login"):
            return self.signin(data, path == "register")
        actor = self.identity(token)
        if path == "logout":
            with self.db.transaction() as con:
                con.execute("UPDATE android_accounts SET session_hash=NULL WHERE session_hash=?", (digest(token),))
            return {}
        if path == "revoke":
            pd.revoke(self.db, actor, self.demo.clock())
            return {}
        if path == "accept":
            policy = pd.load_consent(self.settings)
            require(policy and data.get("policy") == policy["sha256"] and data.get("revision") == pd.OFFER_REVISION,
                    "Документы изменились. Обновите экран.", 409)
            if data.get("offer") is True:
                pd.accept_offer(self.db, actor, data["revision"], self.demo.clock())
            if data.get("consent") is True:
                pd.record(self.db, actor, policy, data["policy"], self.demo.clock())
            return {}
        user = self.demo.ensure_user("android", actor)
        if path == "account":
            return self.profile(user, actor)
        if path == "received":
            jobs = self.video
            require(jobs and isinstance(data.get("id"),str), status=404)
            with self.db.transaction() as con:
                updated = con.execute(f"""UPDATE video_jobs SET state='delivered',delivered_at=COALESCE(delivered_at,?),
                    delivery_message_id='android' WHERE id=? AND user_id=? AND paid_at IS NOT NULL
                    AND state IN ('generated','delivered') AND id IN (SELECT j.id FROM video_jobs j WHERE {jobs._scope})""",
                    (self.demo.clock().isoformat(), data["id"], user))
                require(updated.rowcount, status=404)
            return {}
        if path in ("preview", "original", "mp4"):
            return self.media(user, path, data.get("id"), send)
        self.proof(actor, pd.photo_scope(self.settings))
        if path == "package":
            require(self.settings.payments_enabled and data.get("code") in CONTINUATION_PACKAGES)
            order = self.pay.create_order(user, None, key_for(user, data), account_purchase=True,
                                          product_code=data["code"])
            return {"url": self.pay.short_payment_url(order)}

        require(path in ("photo","video"), status=404)
        key = key_for(user, data)
        prompt = data.get("prompt")
        require(isinstance(prompt, str) and prompt.strip() and
                len(prompt) <= (400 if path == "video" else self.settings.max_prompt_length),
                "Проверьте длину описания.")
        lock = self.locks[int(user[:6],16) % len(self.locks)]
        require(lock.acquire(False), "Заказ уже обрабатывается. Проверьте раздел работ.", 409)
        try:
            if path == "photo":
                with self.db.read() as con:
                    previous = con.execute("""SELECT status, demo_result_path FROM generation_attempts
                        WHERE user_id=? AND idempotency_key=?""", (user, key)).fetchone()
                if previous:
                    require(previous["status"] == "succeeded", "Повтор не запущен. Проверьте статус работы.", 409)
                    return send(self.safe_file(user, previous["demo_result_path"]), "image")
            raw = data.get("photo")
            require(isinstance(raw, str))
            with tempfile.TemporaryDirectory(dir=self.settings.data_dir) as folder:
                source = Path(folder)/"photo.jpg"
                source.write_bytes(base64.b64decode(raw, validate=True))
                self.demo.storage.validate_source(source)
                with Image.open(source) as picture:
                    require(picture.format == "JPEG" and max(picture.size) <= 3072,
                            "Нужен снимок JPEG до 3072 пикселей.")
                if path == "video":
                    return self.checkout(user, actor, data, key, prompt, source)
                session = self.demo.start_session("android", actor, source)
                def deliver(preview, _attempt):
                    send(self.safe_file(user, preview), "image")
                    return True
                self.demo.generate(session.session_id, prompt, key, delivery_override=deliver,
                                   before_provider=lambda: self.proof(actor, pd.photo_scope(self.settings)))
        finally:
            lock.release()

    def checkout(self, user, actor, data, key, prompt, source):
        jobs = self.video
        kind, profile = data.get("kind"), data.get("profile", DEFAULT_PROFILE)
        require(kind in KINDS and profile in PROFILE_CHOICES.get(kind,(DEFAULT_PROFILE,)))
        require(jobs and jobs.sales_allowed(actor) and self.settings.video_provider_enabled
                and jobs.can_export(profile), "Видео временно недоступно. Оплата не открыта.", 503)
        proof = self.proof(actor, "gemini_video")
        key = digest("video:"+key)
        with self.db.read() as con:
            row = con.execute(f"SELECT j.* FROM video_jobs j WHERE j.id=? AND j.user_id=? AND {jobs._scope}",
                              (key[:32], user)).fetchone()
        if not row:
            source_id = jobs.save_source(source, source_key=key[:32])
            row = jobs.create(user, kind, prompt, source_id, agreed_at=self.demo.clock().isoformat(),
                              profile=profile, audio_mode="auto", transfer_consent=proof if jobs.production else None)
        return self.video_info(row)

    def safe_file(self, user, name):
        require(bool(name), status=404)
        file = Path(name)
        require(file.is_file() and not file.is_symlink() and file.resolve()==file.absolute()
                and file.resolve().is_relative_to((self.settings.users_dir/user).resolve()),
                "Файл больше не доступен.", 404)
        return file

    def media(self, user, path, item, send):
        require(isinstance(item,str) and re.fullmatch("[0-9a-f]{32}", item))
        if path == "mp4":
            jobs = self.video
            require(jobs, status=404)
            with self.db.read() as con:
                row = con.execute(f"""SELECT j.id FROM video_jobs j WHERE j.user_id=? AND j.id=?
                    AND j.state IN ('generated','delivered') AND j.paid_at IS NOT NULL AND {jobs._scope}""",
                                  (user,item)).fetchone()
            require(row, "Ролик пока недоступен.", 404)
            send(jobs._file(item, ".mp4"), "video")
            return
        with self.db.read() as con:
            row = con.execute("""SELECT v.preview_watermarked_path FROM gallery_versions v JOIN gallery_items i
                ON i.id=v.gallery_item_id WHERE i.user_id=? AND v.id=? AND i.deleted=0
                AND v.status='succeeded'""", (user,item)).fetchone()
        require(row, "Работа не найдена.", 404)
        if path == "preview":
            return send(self.safe_file(user,row[0]), "image")
        commerce = self.demo.commerce
        reservation = commerce.reserve_unlock_delivery(user,item)
        try:
            send(self.safe_file(user,reservation.original_path), "image")
        except Exception:
            if not reservation.already_unlocked:
                commerce.release_unlock_delivery(user,item,reservation.entitlement_id)
            raise
        if not reservation.already_unlocked:
            commerce.commit_unlock_delivery(user,item,reservation.entitlement_id)


def server(api, port=0):
    slots = threading.BoundedSemaphore(10)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, code, body):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.write_head(code, "application/json; charset=utf-8", len(raw))
            self.wfile.write(raw)

        def write_head(self, code, mime, size):
            self.started = True
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()

        def file(self, file, kind):
            require(file.is_file() and not file.is_symlink(), "Файл недоступен.", 404)
            mime = "video/mp4"
            if kind == "image":
                with Image.open(file) as im:
                    mime = Image.MIME[im.format]
            with file.open("rb") as stream:
                self.write_head(200,mime,os.fstat(stream.fileno()).st_size)
                while part := stream.read(65536):
                    self.wfile.write(part)
                self.wfile.flush()

        def do_POST(self):
            self.started = False
            if not slots.acquire(False):
                self.respond(503, {"error":"Сервис занят. Попробуйте позже."})
                return
            try:
                self.connection.settimeout(45)
                require(self.path.startswith(PREFIX) and "?" not in self.path, status=404)
                path = self.path[len(PREFIX):]
                length = int(self.headers.get("Content-Length", "0"))
                require(self.headers.get_content_type()=="application/json" and 0 < length <= MAX_BODY
                        and not self.headers.get("Transfer-Encoding"), status=413)
                auth = self.headers.get("Authorization", "")
                token = auth[7:] if auth.startswith("Bearer ") else ""
                if path not in ("login", "register"):
                    api.identity(token)
                else:
                    require(length <= 2048)
                data = json.loads(self.rfile.read(length))
                require(isinstance(data, dict))
                result = api.dispatch(path, token, data, self.file)
                if not self.started:
                    self.respond(200, result)
                return
            except Problem as exc:
                code, msg = exc.status, exc.message
            except PolicyRejectedError as exc:
                code, msg = 422, photo_refusal(exc.reason)
            except (DemoLimitError, PaymentRequiredError):
                code, msg = 409, "Нет доступных обработок или оригиналов. Проверьте баланс."
            except (ValueError,TypeError,Image.DecompressionBombError):
                code, msg = 400, "Не удалось принять данные. Проверьте фото и параметры заказа."
            except (DemoError,PaymentError,sqlite3.Error,OSError):
                code, msg = 503, "Не удалось завершить операцию. Проверьте свои работы перед повтором."
            except Exception:
                code, msg = 500, "Ошибка сервера. Проверьте статус в приложении."
            finally:
                slots.release()
            if not self.started:
                self.respond(code, {"error": msg})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    raise SystemExit("Use the closed Android entrypoint")
