"""Isolated test-only video checkout and durable queue; no photo ledger writes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps

from app.robokassa import RobokassaPaymentRequest
from app.video_export import VideoExportError, available as export_available, export_video, validate_final
from app.video_profiles import DEFAULT_PROFILE, PRICE_MINOR, PROFILE_CHOICES, PROFILES, generation_prompt, validate_audio
from app.video_provider import VideoProviderError


TERMS_VERSION = "video-test-v1"
MAX_INPUT_BYTES = 8 * 1024 * 1024
KINDS = {
    "archive": ("Оживление архивных фото", "Естественное моргание и мягкая улыбка без изменения лица."),
    "together": ("Оживление совместных фото", "Мягкая улыбка и естественное движение рядом."),
    "card": ("Персональные видеооткрытки", "Праздничная сцена с мягким светом и снегом."),
    "shoot": ("Живая фотосессия", "Плавное движение камеры и лёгкое движение одежды."),
    "wb": ("Видео для Wildberries", "Плавный обзор товара без изменения его формы, цвета и упаковки."),
    "ozon": ("Видеообложка для Ozon", "Плавный обзор товара без изменения его формы, цвета и упаковки."),
    "ad": ("Рекламные видео для бизнеса", "Короткий рекламный кадр без изменения внешнего вида предметов."),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS video_jobs (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL, instruction TEXT NOT NULL, input_sha256 TEXT NOT NULL,
    terms_version TEXT NOT NULL, agreed_at TEXT NOT NULL, created_at TEXT NOT NULL,
    invoice_id INTEGER UNIQUE NOT NULL, token TEXT UNIQUE NOT NULL,
    expires_at TEXT NOT NULL, price_minor INTEGER NOT NULL CHECK(price_minor=14900),
    currency TEXT NOT NULL CHECK(currency='RUB'), merchant_hash TEXT NOT NULL,
    receipt_name TEXT NOT NULL, paid_at TEXT, provider_payment_digest TEXT,
    state TEXT NOT NULL CHECK(state IN ('awaiting_payment','queued','running','generated',
        'sending','delivered','failed','review','delivery_review','refunded')),
    reason TEXT, delivery_message_id TEXT, delivered_at TEXT,
    start_day TEXT, reserved_micros INTEGER NOT NULL DEFAULT 0,
    cost_micros INTEGER, usage_json TEXT, elapsed_ms INTEGER,
    profile TEXT NOT NULL DEFAULT 'vertical-v1', audio_mode TEXT NOT NULL DEFAULT 'natural',
    voice_text TEXT NOT NULL DEFAULT ''
)
"""


def _now():
    return datetime.now(timezone.utc)


class VideoOrders:
    def __init__(self, database, settings, provider, invoice_allocator, clock=_now):
        if settings.app_env != "test" or settings.robokassa_mode != "sandbox":
            raise ValueError("Video payments may only be mounted in the isolated sandbox")
        self.db = database
        self.settings = settings
        self.provider = provider
        self.new_invoice = invoice_allocator
        self.clock = clock
        self.root = settings.data_dir / "video-pilot"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.resolve().parent != settings.data_dir.resolve():
            raise ValueError("Video media directory must be private")
        with self.db.transaction() as con:
            con.execute(SCHEMA)
            existing = {r[1] for r in con.execute("PRAGMA table_info(video_jobs)")}
            for name, default in (("profile", DEFAULT_PROFILE), ("audio_mode", "natural"), ("voice_text", "")):
                if name not in existing:
                    con.execute(f"ALTER TABLE video_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
            con.execute("CREATE INDEX IF NOT EXISTS idx_video_jobs_state ON video_jobs(state,created_at)")

    def row(self, *, token=None, invoice=None):
        with self.db.read() as con:
            if token is not None:
                return con.execute("SELECT * FROM video_jobs WHERE token=?", (token,)).fetchone()
            return con.execute("SELECT * FROM video_jobs WHERE invoice_id=?", (invoice,)).fetchone()

    def owned(self, user_id, token):
        row = self.row(token=token)
        return row if row and row["user_id"] == user_id else None

    def _file(self, key: str, suffix: str) -> Path:
        if re.fullmatch(r"[a-f0-9]{32}", key) is None:
            raise ValueError("Invalid video identifier")
        path = self.root / (key + suffix)
        if path.is_symlink():
            raise ValueError("Invalid video path")
        return path

    def new_source(self):
        return self._file(uuid4().hex, ".upload")

    def save_source(self, source: Path) -> str:
        if (source.is_symlink() or not source.is_file() or source.stat().st_size > MAX_INPUT_BYTES
                or not source.resolve().is_relative_to(self.settings.data_dir.resolve())):
            raise ValueError("Video source is unavailable")
        key = uuid4().hex
        with Image.open(source) as picture:
            if picture.width * picture.height > 16_000_000 or picture.format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("Unsupported video source format")
            clean = ImageOps.exif_transpose(picture).convert("RGB")
            clean.thumbnail((1440, 1440))
            with self._file(key, ".jpg").open("xb") as file:
                clean.save(file, format="JPEG", quality=90)
        return key

    def create(self, user_id, kind, prompt, source_key, *, agreed_at,
               profile=DEFAULT_PROFILE, audio_mode="natural", voice_text=""):
        if (not self.settings.video_enabled or not agreed_at or kind not in KINDS
                or not prompt.strip() or len(prompt) > 400
                or profile not in PROFILE_CHOICES.get(kind, (DEFAULT_PROFILE,))):
            raise ValueError("Invalid video checkout")
        validate_audio(PROFILES[profile], audio_mode, voice_text)
        image = self._file(source_key, ".jpg")
        now = self.clock()
        with self.db.transaction() as con:
            current = con.execute("SELECT * FROM video_jobs WHERE id=?", (source_key,)).fetchone()
            if current:
                if current["user_id"] != user_id:
                    raise ValueError("Unknown video source")
                return current
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            invoice = self.new_invoice(con, now)
            token = secrets.token_hex(16)
            con.execute("""INSERT INTO video_jobs(id,user_id,kind,instruction,input_sha256,terms_version,agreed_at,
                created_at,invoice_id,token,expires_at,price_minor,currency,merchant_hash,receipt_name,
                profile,audio_mode,voice_text,state)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'awaiting_payment')""",
                (source_key,user_id,kind,prompt,digest,TERMS_VERSION,agreed_at,now.isoformat(),
                 invoice,token,(now+timedelta(minutes=30)).isoformat(),PRICE_MINOR,"RUB",
                 hashlib.sha256(self.provider.merchant_login.encode()).hexdigest(),PROFILES[profile].receipt,
                 profile,audio_mode,voice_text))
            return con.execute("SELECT * FROM video_jobs WHERE id=?", (source_key,)).fetchone()

    def form(self, row, origin):
        if (row["state"] != "awaiting_payment" or row["expires_at"] <= self.clock().isoformat()
                or not (self.settings.video_enabled and self.settings.video_provider_enabled
                        and self.can_export(row["profile"]))
                or row["merchant_hash"] != hashlib.sha256(self.provider.merchant_login.encode()).hexdigest()):
            raise ValueError("Video checkout is no longer available")
        token = row["token"]
        return self.provider.payment_form(RobokassaPaymentRequest(
            row["invoice_id"], row["price_minor"], row["receipt_name"], token, datetime.fromisoformat(row["expires_at"]),
            row["receipt_name"], self.settings.payment_receipt_tax,
            f"{origin}/payment/success/{token}", f"{origin}/payment/fail/{token}",
        ))

    def can_export(self, profile):
        return (self.settings.video_daily_budget_cents * 10_000 >= PROFILES[profile].reserve_micros
                and export_available())

    def accept(self, values):
        """Only signed ResultURL may enqueue. Late valid callbacks still count."""
        try:
            invoice = int(values.get("InvId", ""))
        except ValueError:
            return None
        row = self.row(invoice=invoice)
        if row is None:
            return None
        notice = self.provider.parse_notification(values)
        if not (notice.signature_valid and notice.invoice_id == invoice and notice.amount_minor == row["price_minor"]
                and secrets.compare_digest(notice.public_token, row["token"])
                and row["merchant_hash"] == hashlib.sha256(self.provider.merchant_login.encode()).hexdigest()):
            return 400, "REJECTED"
        with self.db.transaction() as con:
            con.execute("""UPDATE video_jobs SET paid_at=?,provider_payment_digest=?,state='queued'
                           WHERE invoice_id=? AND paid_at IS NULL AND state='awaiting_payment'""",
                        (self.clock().isoformat(), notice.event_digest, invoice))
        return 200, f"OK{invoice}"

    def recover(self):
        with self.db.transaction() as con:
            con.execute("UPDATE video_jobs SET state='review',reason='interrupted' WHERE state='running'")
            con.execute("UPDATE video_jobs SET state='delivery_review',reason='interrupted' WHERE state='sending'")

    def claim(self):
        day = self.clock().date().isoformat()
        limit = self.settings.video_daily_budget_cents * 10_000
        if not (self.settings.video_enabled and self.settings.video_provider_enabled and limit):
            return None
        with self.db.transaction() as con:
            # Unknown or unmetered operations retain their reservation.
            spent = con.execute("""SELECT COALESCE(SUM(MAX(reserved_micros,COALESCE(cost_micros,0))),0)
                  FROM video_jobs WHERE start_day=?""", (day,)).fetchone()[0]
            unresolved = con.execute("SELECT 1 FROM video_jobs WHERE state IN ('running','review') LIMIT 1").fetchone()
            if unresolved:
                return None
            job = con.execute("""SELECT * FROM video_jobs WHERE state='queued' AND paid_at IS NOT NULL
                                 ORDER BY paid_at,id LIMIT 1""").fetchone()
            if job:
                reserve = PROFILES[job["profile"]].reserve_micros
                if spent + reserve > limit:
                    return None
                con.execute("UPDATE video_jobs SET state='running',start_day=?,reserved_micros=? WHERE id=?",
                            (day, reserve, job["id"]))
            return job

    def generate_one(self, adapter, *, exporter=None):
        if exporter is None and not export_available():
            return
        exporter = exporter or export_video
        job = self.claim()
        if job is None:
            return
        key = job["id"]
        profile = PROFILES[job["profile"]]
        try:
            image = self._file(key, ".jpg")
            if hashlib.sha256(image.read_bytes()).hexdigest() != job["input_sha256"]:
                raise VideoProviderError("source_changed", unknown=False)
            prompt = generation_prompt(job["instruction"], profile, job["audio_mode"], job["voice_text"])
            result = adapter.generate(image, prompt, profile)
            with self.db.transaction() as con:
                con.execute("""UPDATE video_jobs SET usage_json=?,cost_micros=?,elapsed_ms=?
                               WHERE id=? AND state='running'""",
                            (json.dumps(result.usage), result.cost_micros, result.elapsed_ms, key))
            raw = self._file(key, ".raw.mp4")
            with raw.open("xb") as file:
                file.write(result.mp4)
                file.flush()
                os.fsync(file.fileno())
            self._export(key, profile, job["audio_mode"], exporter)
        except VideoProviderError as exc:
            self._failure(key, "review" if exc.unknown else "failed", str(exc))
        except VideoExportError as exc:
            self._failure(key, "review", str(exc))
        except Exception:
            self._failure(key, "review", "local_or_provider_unknown")
        else:
            with self.db.transaction() as con:
                con.execute("UPDATE video_jobs SET state='generated' WHERE id=? AND state='running'", (key,))
            raw.unlink(missing_ok=True)

    def _export(self, key, profile, mode, exporter):
        temp = self._file(key, "." + uuid4().hex + ".export.mp4")
        final = self._file(key, ".mp4")
        if final.exists():
            raise VideoExportError("export_already_exists")
        try:
            exporter(self._file(key, ".raw.mp4"), temp, profile, mode)
            with temp.open("rb+") as output:
                os.fsync(output.fileno())
            temp.replace(final)
        finally:
            temp.unlink(missing_ok=True)

    def _failure(self, key, state, reason):
        with self.db.transaction() as con:
            con.execute("UPDATE video_jobs SET state=?,reason=? WHERE id=? AND state IN ('running','sending')",
                        (state, reason, key))

    def deliver_one(self, send):
        if not self.settings.video_enabled:
            return
        with self.db.transaction() as con:
            row = con.execute("""SELECT j.*,u.platform_user_id FROM video_jobs j JOIN users u ON u.id=j.user_id
                                 WHERE j.state='generated' AND j.paid_at IS NOT NULL ORDER BY j.paid_at,j.id
                                 LIMIT 1""").fetchone()
            if row:
                con.execute("UPDATE video_jobs SET state='sending' WHERE id=? AND state='generated'", (row["id"],))
        if row is None:
            return
        try:
            mid = send(row["platform_user_id"], self._file(row["id"], ".mp4"))
            if not mid:
                raise ValueError("No MAX acknowledgement")
        except Exception:
            self._failure(row["id"], "delivery_review", "max_ack_unknown")
        else:
            with self.db.transaction() as con:
                con.execute("""UPDATE video_jobs SET state='delivered',delivery_message_id=?,delivered_at=?
                               WHERE id=? AND state='sending'""", (mid, self.clock().isoformat(), row["id"]))

    def mark_manual_refund(self, invoice, evidence):
        """Reconcile a provider-confirmed manual refund; never requests money movement."""
        if len(evidence.strip()) < 8:
            raise ValueError("Confirmed refund evidence is required")
        proof = hashlib.sha256(evidence.encode()).hexdigest()
        with self.db.transaction() as con:
            return con.execute("""UPDATE video_jobs SET state='refunded',reason=?
                                   WHERE invoice_id=? AND paid_at IS NOT NULL
                                   AND state IN ('queued','failed','review','delivery_review')""",
                               ("manual_refund:" + proof, invoice)).rowcount == 1

    def recover_local_result(self, invoice, evidence):
        """Operator has established that the MP4 exists and has not reached MAX."""
        if len(evidence.strip()) < 8:
            raise ValueError("Reconciliation evidence is required")
        proof = hashlib.sha256(evidence.encode()).hexdigest()
        with self.db.transaction() as con:
            row = con.execute(
                """SELECT id,state,profile,audio_mode FROM video_jobs WHERE invoice_id=? AND paid_at IS NOT NULL
                   AND state IN ('review','delivery_review') AND delivery_message_id IS NULL""",
                (invoice,),
            ).fetchone()
            if not row:
                return False
        key = row["id"]
        profile = PROFILES[row["profile"]]
        path = self._file(key, ".mp4")
        try:
            if not path.exists():
                self._export(key, profile, row["audio_mode"], export_video)
            else:
                validate_final(path, profile, row["audio_mode"])
        except (VideoExportError, OSError):
            return False
        with self.db.transaction() as con:
            changed = con.execute("""UPDATE video_jobs SET state='generated',reason=? WHERE id=?
                                     AND state=? AND delivery_message_id IS NULL""",
                                  ("manual_recovery:" + proof, key, row["state"])).rowcount == 1
        if changed:
            self._file(key, ".raw.mp4").unlink(missing_ok=True)
        return changed

    def purge_eligible_media(self):
        # Paid unresolved orders keep their input and any result until reconciliation.
        now = self.clock()
        with self.db.transaction() as con:
            rows = con.execute("""SELECT id,created_at,delivered_at,state FROM video_jobs
                                 WHERE state IN ('delivered','refunded')""").fetchall()
            for row in rows:
                source_limit = now - timedelta(days=self.settings.demo_retention_days)
                if row["created_at"] < source_limit.isoformat():
                    self._file(row["id"], ".jpg").unlink(missing_ok=True)
                anchor = row["delivered_at"] or row["created_at"]
                result_limit = now - timedelta(days=self.settings.paid_retention_days)
                if anchor < result_limit.isoformat():
                    self._file(row["id"], ".mp4").unlink(missing_ok=True)
                    self._file(row["id"], ".raw.mp4").unlink(missing_ok=True)
            stale = (now - timedelta(days=self.settings.demo_retention_days)).timestamp()
            for file in self.root.iterdir():
                match = re.fullmatch(r"([a-f0-9]{32})\.(jpg|upload)", file.name)
                if match and not file.is_symlink() and file.is_file() and file.stat().st_mtime < stale:
                    if not con.execute("SELECT 1 FROM video_jobs WHERE id=?", (match[1],)).fetchone():
                        file.unlink(missing_ok=True)
