"""One-owner acceptance: real Ravuna ledger and queue, no provider credentials."""
import hashlib
import logging
import os
import re
import secrets
import subprocess
import threading
from pathlib import Path

from app.android_api import AndroidAPI, require, server
from app.config import Settings
from app.database import Database
from app.demo_service import DemoService
from app.image_provider import FakeImageProvider
from app.payments import build_payment_service
from app.storage import PrivateStorage
from app.video_provider import VideoResult
from app.watermark import WatermarkService


class LocalClip:
    def generate(self, source, prompt, profile, *, operation_id):
        # Local test response; no external AI or customer prompt in subprocess arguments.
        output = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-loop", "1",
            "-i", str(source), "-t", str(profile.seconds), "-an", "-vf",
            "scale=480:640:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
            "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
            "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"],
            capture_output=True, timeout=60, check=True)
        return VideoResult(output.stdout, {"test":True}, 0, 0)


class ClosedAndroid(AndroidAPI):
    def __init__(self, base, invitation, manifest_sha):
        require(re.fullmatch("[0-9a-f]{64}", invitation))
        require(base.name == "android-closed" and not base.is_symlink())
        self.callback_key = secrets.token_hex(32)
        s = Settings("", "test", "test", base, image_provider="openai", gemini_api_key="not-used",
                     pd_consent_policy_sha256=manifest_sha, payment_provider="robokassa",
                     payments_enabled=True, robokassa_mode="sandbox", robokassa_merchant_login="android-test",
                     robokassa_password1=secrets.token_hex(32), robokassa_password2=self.callback_key,
                     video_enabled=True, video_provider_enabled=True, video_daily_budget_cents=None)
        db = Database(s.database_path)
        demo = DemoService(s, db, PrivateStorage(s.users_dir, 10*1024**2),
                           WatermarkService(s.demo_watermark_text, s.demo_max_dimension, s.demo_output_format,
                                            s.demo_jpeg_quality), FakeImageProvider())
        super().__init__(demo, build_payment_service(s, db), registration=True, invitation=invitation)
        require(not self.video.production and self.pay.provider.mode == "sandbox")
        with db.transaction() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS android_pair(
                actor TEXT PRIMARY KEY, challenge TEXT UNIQUE, issued TEXT, max_hash TEXT UNIQUE)""")

    def dispatch(self, path, token, data, send):
        if path in ("test-payment", "pair"):
            actor = self.identity(token)
            if path == "pair":
                return self.pair(actor, data)
            user = self.demo.ensure_user("android", actor)
            return self.test_payment(user, data)
        result = super().dispatch(path, token, data, send)
        if path == "account":
            actor = self.identity(token)
            with self.db.read() as con:
                result["linked"] = bool(con.execute("SELECT 1 FROM android_pair WHERE actor=? AND max_hash IS NOT NULL",
                                                    (actor,)).fetchone())
            result["closed"] = True
        if path == "package":
            result["checkout"] = result.pop("url").split("/")[-1]
        return result

    def video_info(self, row):
        info = super().video_info(row)
        if "url" in info:
            del info["url"]
            info["checkout"] = row["token"]
        return info

    def test_payment(self, user, data):
        require(self.settings.app_env == "test" and self.pay.provider.mode == "sandbox" and not self.video.production)
        token = data.get("checkout")
        require(isinstance(token, str) and re.fullmatch("[0-9a-f]{32}", token))
        video = self.video.owned(user, token)
        if video:
            require(video["token"] == token)
            if video["paid_at"]:
                return {"ok":True}
            self.proof(self.identity_from_user(user), "gemini_video")
            self.video.form(video, self.pay._public_origin())
            invoice, price = video["invoice_id"], video["price_minor"]
        else:
            order = self.pay.order_by_public_token(token)
            require(order.user_id == user, status=404)
            if order.status.value in ("paid","delivered","delivery_pending"):
                return {"ok":True}
            self.pay.payment_redirect_form(token)
            invoice, price = order.provider_invoice_id, order.amount_minor
        amount = f"{price//100}.{price%100:02d}"
        signature = hashlib.sha256(f"{amount}:{invoice}:{self.callback_key}:Shp_order={token}".encode()).hexdigest()
        fields = dict(InvId=str(invoice),OutSum=amount,Shp_order=token,SignatureValue=signature)
        if video:
            require(self.video.accept(fields)[0] == 200)
        else:
            require(self.pay.process_webhook(fields, method="POST", path="/payments/robokassa/result").accepted)
        return {"ok":True}

    def identity_from_user(self, user):
        with self.db.read() as con:
            return con.execute("SELECT platform_user_id FROM users WHERE id=? AND platform='android'",
                               (user,)).fetchone()[0]

    def pair(self, actor, data):
        import hmac
        password = data.get("password")
        require(isinstance(password, str) and 10 <= len(password) <= 128)
        with self.db.read() as con:
            row = con.execute("SELECT salt,verifier FROM android_accounts WHERE actor=?", (actor,)).fetchone()
        with self.auth_lock:
            check = hashlib.scrypt(password.encode(), salt=row["salt"], n=2**16, r=8, p=2, maxmem=128*1024**2)
        require(hmac.compare_digest(check, row["verifier"]), "Неверный пароль.", 403)
        proof = "RAVUNA-LINK-" + secrets.token_hex(12)
        with self.db.transaction() as con:
            changed = con.execute("""INSERT INTO android_pair(actor,challenge,issued) VALUES(?,?,?)
                ON CONFLICT(actor) DO UPDATE SET challenge=excluded.challenge,issued=excluded.issued
                WHERE max_hash IS NULL""", (actor,hashlib.sha256(proof.encode()).hexdigest(),
                                          self.demo.clock().isoformat()))
            require(changed.rowcount, "Связь уже подтверждена.",409)
        return {"proof":proof}

    def work(self, stop):
        self.video.recover(channel="android")
        while not stop.wait(2):
            try:
                self.video.generate_one(LocalClip(), channel="android")
            except Exception as exc:
                logging.error("Test queue error: %s", type(exc).__name__)


if __name__ == "__main__":
    api = ClosedAndroid(Path("data/android-closed").absolute(), os.environ["INVITATION_SHA256"],
                        os.environ["POLICY_SHA256"])
    with server(api, 8794) as http:
        stop = threading.Event()
        threading.Thread(target=api.work,args=(stop,),daemon=True).start()
        try:
            http.serve_forever()
        finally:
            stop.set()
