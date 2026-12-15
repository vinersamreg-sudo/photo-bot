"""Isolated video checkout and durable queue; no photo ledger writes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps

from app.ai_refusals import VIDEO_BLOCKS
from app.robokassa import RobokassaPaymentRequest
from app.video_export import VideoExportError, available as export_available, export_video, validate_final
from app.pd_consent import OFFER_REVISION, accepted, offer_accepted, video_consent
from app.video_profiles import DEFAULT_PROFILE, PRICE_MINOR, PROFILE_CHOICES, PROFILES, generation_prompt, validate_audio
from app.video_provider import VideoProviderError


TERMS_VERSION = "video-test-v2"
REAL_TERMS_VERSION = "video-real-v1"
VIDEO_RETURN_PREFIX = "videoorder_"
LEGACY_PRICE_MINOR = 14_900
MAX_INPUT_BYTES = 8 * 1024 * 1024
PAYMENT_WINDOW = timedelta(minutes=30)
UNPAID_MEDIA_GRACE = timedelta(hours=24)
FULFILLMENT_LIMIT = timedelta(hours=24)
KINDS = {
    "general": ("✨ Создать видео из фотографии", "Опишите, как оживить ваш снимок."),
    "archive": ("Оживление архивных фото", "Естественное моргание и мягкая улыбка без изменения лица."),
    "together": ("Оживление совместных фото", "Мягкая улыбка и естественное движение рядом."),
    "card": ("Персональные видеооткрытки", "Праздничная сцена с мягким светом и снегом."),
    "shoot": ("Живая фотосессия", "Плавное движение камеры и лёгкое движение одежды."),
    "wb": ("Видео для Wildberries", "Плавный обзор товара без изменения его формы, цвета и упаковки."),
    "ozon": ("Видеообложка для Ozon", "Плавный обзор товара без изменения его формы, цвета и упаковки."),
    "ad": ("Рекламные видео для бизнеса", "Короткий рекламный кадр без изменения внешнего вида предметов."),
}
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS video_jobs (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL, instruction TEXT NOT NULL, input_sha256 TEXT NOT NULL,
    terms_version TEXT NOT NULL, agreed_at TEXT NOT NULL, created_at TEXT NOT NULL,
    invoice_id INTEGER UNIQUE NOT NULL, token TEXT UNIQUE NOT NULL,
    expires_at TEXT NOT NULL, price_minor INTEGER NOT NULL CHECK(price_minor IN ({LEGACY_PRICE_MINOR},{PRICE_MINOR})),
    currency TEXT NOT NULL CHECK(currency='RUB'), merchant_hash TEXT NOT NULL,
    receipt_name TEXT NOT NULL, paid_at TEXT, provider_payment_digest TEXT,
    state TEXT NOT NULL CHECK(state IN ('awaiting_payment','queued','running','generated',
        'sending','delivered','failed','review','delivery_review','refunded')),
    reason TEXT, delivery_message_id TEXT, delivered_at TEXT,
    start_day TEXT, reserved_micros INTEGER NOT NULL DEFAULT 0,
    cost_micros INTEGER, usage_json TEXT, elapsed_ms INTEGER,
    queue_ms INTEGER, export_ms INTEGER, delivery_ms INTEGER,
    profile TEXT NOT NULL DEFAULT 'vertical-v1', audio_mode TEXT NOT NULL DEFAULT 'natural',
    voice_text TEXT NOT NULL DEFAULT '', paid_invoice_id INTEGER, source_purged_at TEXT,
    transfer_consent TEXT, transfer_revoked_at TEXT,
    environment TEXT NOT NULL DEFAULT 'sandbox' CHECK(environment IN ('sandbox','live')),
    cancelled_at TEXT
)
"""

CHECKOUTS = """
CREATE TABLE IF NOT EXISTS video_checkouts (
    invoice_id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES video_jobs(id),
    token TEXT UNIQUE NOT NULL, expires_at TEXT NOT NULL,
    paid_at TEXT, provider_payment_digest TEXT, refunded_at TEXT, refund_evidence_sha256 TEXT
)
"""
ALERTS = """
CREATE TABLE IF NOT EXISTS video_alerts (
    invoice_id INTEGER NOT NULL REFERENCES video_checkouts(invoice_id),
    code TEXT NOT NULL, created_at TEXT NOT NULL, attempted_at TEXT, sent_at TEXT,
    PRIMARY KEY(invoice_id,code)
)
"""


class VideoCheckoutUnavailable(ValueError):
    """No offer link may be issued without a valid local reservation."""


def _now():
    return datetime.now(timezone.utc)


def normalized_source(source: Path) -> bytes:
    """Bounded JPEG encoding without EXIF, before hashing and private storage."""
    if source.is_symlink() or not source.is_file() or source.stat().st_size > MAX_INPUT_BYTES:
        raise ValueError("Video source is unavailable")
    with Image.open(source) as picture:
        if picture.width * picture.height > 16_000_000 or picture.format not in {"JPEG", "PNG", "WEBP"}:
            raise ValueError("Unsupported video source format")
        clean = ImageOps.exif_transpose(picture).convert("RGB")
        clean.thumbnail((1440, 1440))
        with io.BytesIO() as data:
            clean.save(data, format="JPEG", quality=90)
            return data.getvalue()


def video_environment(settings, provider):
    if not provider or provider.mode != settings.robokassa_mode:
        return None
    if settings.app_env == "test" and provider.mode == "sandbox":
        return "sandbox"
    if (settings.app_env == "production" and provider.mode == "production"
            and settings.payment_provider == "robokassa" and settings.robokassa_production_approved):
        return "live"
    return None


class VideoOrders:
    def __init__(self, database, settings, provider, invoice_allocator, clock=_now):
        environment = video_environment(settings, provider)
        if not environment:
            raise ValueError("Unsupported video payment environment")
        self.production = environment == "live"
        self.environment = environment
        self._scope = "j.environment='live'" if self.production else "j.environment='sandbox'"
        self.db = database
        self.settings = settings
        self.provider = provider
        self.new_invoice = invoice_allocator
        self.clock = clock
        self.root = settings.data_dir / ("video-live-pilot" if self.production else "video-pilot")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.resolve().parent != settings.data_dir.resolve():
            raise ValueError("Video media directory must be private")
        # SQLite table rebuild needs FK checks disabled on this one startup
        # connection, outside the transaction. Recheck all video FKs before commit.
        with closing(self.db.connect()) as con, con:
            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("BEGIN IMMEDIATE")
            con.execute(SCHEMA)
            existing = {r[1] for r in con.execute("PRAGMA table_info(video_jobs)")}
            for name, default in (("profile", DEFAULT_PROFILE), ("audio_mode", "natural"), ("voice_text", "")):
                if name not in existing:
                    con.execute(f"ALTER TABLE video_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT '{default}'")
            for name, kind in (("paid_invoice_id", "INTEGER"), ("source_purged_at", "TEXT"),
                               ("transfer_consent", "TEXT"), ("transfer_revoked_at", "TEXT"),
                               ("environment", "TEXT NOT NULL DEFAULT 'sandbox' CHECK(environment IN ('sandbox','live'))"),
                               ("queue_ms", "INTEGER"), ("export_ms", "INTEGER"), ("delivery_ms", "INTEGER"),
                               ("cancelled_at", "TEXT")):
                if name not in existing:
                    con.execute(f"ALTER TABLE video_jobs ADD COLUMN {name} {kind}")
            if "live_pilot_slot" in existing:
                # Import the old partition label before dropping the one-order slot.
                con.execute("UPDATE video_jobs SET environment='live' WHERE live_pilot_slot=1")
                con.execute("DROP INDEX IF EXISTS idx_video_live_pilot_slot")
                con.execute("ALTER TABLE video_jobs DROP COLUMN live_pilot_slot")
            self._upgrade_price_constraint(con)
            con.execute(CHECKOUTS)
            con.execute(ALERTS)
            con.execute("""INSERT OR IGNORE INTO video_checkouts
                (invoice_id,job_id,token,expires_at,paid_at,provider_payment_digest,refunded_at)
                SELECT invoice_id,id,token,expires_at,paid_at,provider_payment_digest,
                       CASE WHEN state='refunded' THEN COALESCE(paid_at,created_at) END
                FROM video_jobs""")
            con.execute("UPDATE video_jobs SET paid_invoice_id=invoice_id WHERE paid_at IS NOT NULL AND paid_invoice_id IS NULL")
            for name, profile in PROFILES.items():
                con.execute("""UPDATE video_jobs SET reserved_micros=? WHERE profile=? AND reserved_micros=0
                               AND state IN ('awaiting_payment','queued')""", (profile.reserve_micros, name))
            con.execute("CREATE INDEX IF NOT EXISTS idx_video_jobs_state ON video_jobs(state,created_at)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_video_jobs_environment ON video_jobs(environment,state,created_at)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_video_checkouts_job ON video_checkouts(job_id)")
            for table in ("video_jobs", "video_checkouts", "video_alerts"):
                if con.execute(f"PRAGMA foreign_key_check({table})").fetchone():
                    raise ValueError("Invalid video order relationships")

    @staticmethod
    def _upgrade_price_constraint(con):
        ddl = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='video_jobs'").fetchone()[0]
        if not re.search(rf"CHECK\s*\(\s*price_minor\s*=\s*{LEGACY_PRICE_MINOR}\s*\)", ddl, re.I):
            return
        con.execute(SCHEMA.replace("IF NOT EXISTS video_jobs", "video_jobs_repriced", 1))
        columns = ",".join('"' + row[1].replace('"', '""') + '"'
                           for row in con.execute("PRAGMA table_info(video_jobs)"))
        con.execute(f"INSERT INTO video_jobs_repriced ({columns}) SELECT {columns} FROM video_jobs")
        con.execute("DROP TABLE video_jobs")
        con.execute("ALTER TABLE video_jobs_repriced RENAME TO video_jobs")

    def row(self, *, token=None, invoice=None):
        with self.db.read() as con:
            if token is not None:
                return con.execute(f"SELECT j.* FROM video_jobs j WHERE j.token=? AND {self._scope}", (token,)).fetchone()
            return con.execute(f"""SELECT j.* FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                   WHERE c.invoice_id=? AND {self._scope}""", (invoice,)).fetchone()

    def owned(self, user_id, token):
        with self.db.read() as con:
            return con.execute(f"""SELECT j.* FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                   WHERE c.token=? AND j.user_id=? AND {self._scope}""", (token, user_id)).fetchone()

    def checkout_job(self, token):
        with self.db.read() as con:
            return con.execute(f"""SELECT j.* FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                   WHERE c.token=? AND {self._scope}""", (token,)).fetchone()

    def recent(self, user_id):
        with self.db.read() as con:
            return con.execute(f"""SELECT j.token,j.kind,j.created_at FROM video_jobs j
                                   WHERE j.user_id=? AND {self._scope} ORDER BY j.created_at DESC LIMIT 5""",
                               (user_id,)).fetchall()

    def live_access(self, *, android=False):
        s = self.settings
        return bool(self.production and s.video_enabled and video_consent(s)
                    and (s.video_public_access or s.video_allowed_user_ids)
                    and s.payments_enabled and s.payment_webhook_enabled and s.payment_webhook_listener_enabled
                    and (s.video_public_access if android else
                         s.max_single_screen_ui_enabled and not s.max_poll_observe_only))

    def sales_allowed(self, actor):
        s = self.settings
        if self.production and str(actor).startswith("android:"):
            return self.live_access(android=True)
        return bool(actor and (self.live_access() and (s.video_public_access or actor in s.video_allowed_user_ids)
                              if self.production else s.video_enabled))

    @staticmethod
    def _buyer(connection, user_id):
        row = connection.execute("""SELECT platform_user_id FROM users WHERE id=?
                                 AND (platform='max' OR (platform='android' AND platform_user_id LIKE 'android:%'))""",
                                 (user_id,)).fetchone()
        return row[0] if row else None

    def provider_configured(self):
        from app.video_provider import video_gateway_configured

        return (video_gateway_configured(self.settings) if self.production
                else bool(self.settings.gemini_api_key))

    def _file(self, key: str, suffix: str) -> Path:
        if re.fullmatch(r"[a-f0-9]{32}", key) is None:
            raise ValueError("Invalid video identifier")
        path = self.root / (key + suffix)
        if path.is_symlink():
            raise ValueError("Invalid video path")
        return path

    def new_source(self):
        return self._file(uuid4().hex, ".upload")

    def save_source(self, source: Path, *, source_key: str | None = None) -> str:
        if not source.resolve().is_relative_to(self.settings.data_dir.resolve()):
            raise ValueError("Video source is unavailable")
        clean = normalized_source(source)
        key = source_key or uuid4().hex
        path = self._file(key, ".jpg")
        try:
            with path.open("xb") as file:
                file.write(clean)
        except FileExistsError:
            if source_key is None or not path.is_file() or path.read_bytes() != clean:
                raise ValueError("Video source changed on retry") from None
        return key

    def create(self, user_id, kind, prompt, source_key, *, agreed_at,
               profile=DEFAULT_PROFILE, audio_mode="natural", voice_text="", transfer_consent=None):
        if (not self.settings.video_enabled or not agreed_at or kind not in KINDS
                or (self.production and transfer_consent is None)
                or not prompt.strip() or len(prompt) > 400
                or profile not in PROFILE_CHOICES.get(kind, (DEFAULT_PROFILE,))):
            raise ValueError("Invalid video checkout")
        validate_audio(PROFILES[profile], audio_mode, voice_text)
        image = self._file(source_key, ".jpg")
        now = self.clock()
        with self.db.transaction() as con:
            if not self.sales_allowed(self._buyer(con, user_id)):
                raise ValueError("Video sales are not available for this buyer")
            current = con.execute(f"SELECT j.* FROM video_jobs j WHERE j.id=? AND {self._scope}", (source_key,)).fetchone()
            if current:
                if (current["user_id"] != user_id or
                        (current["terms_version"] == REAL_TERMS_VERSION) != (transfer_consent is not None)):
                    raise ValueError("Unknown video source")
                return current
            self._require_capacity(con, now, profile)
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            terms = TERMS_VERSION
            proof = None
            if transfer_consent is not None:
                if not self.production or not self._real_photo_allowed(con, user_id, transfer_consent):
                    raise ValueError("Real photo release not authorized")
                terms = REAL_TERMS_VERSION
                keys = ("offer_revision", "pd_acceptance_id")
                proof = json.dumps({key: transfer_consent[key] for key in keys}, separators=(",", ":"))
            invoice = self.new_invoice(con, now)
            token = secrets.token_hex(16)
            con.execute("""INSERT INTO video_jobs(id,user_id,kind,instruction,input_sha256,terms_version,agreed_at,
                created_at,invoice_id,token,expires_at,price_minor,currency,merchant_hash,receipt_name,
                profile,audio_mode,voice_text,reserved_micros,transfer_consent,environment,state)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'awaiting_payment')""",
                (source_key,user_id,kind,prompt,digest,terms,agreed_at,now.isoformat(),
                 invoice,token,(now+PAYMENT_WINDOW).isoformat(),PRICE_MINOR,"RUB",
                 hashlib.sha256(self.provider.merchant_login.encode()).hexdigest(),PROFILES[profile].receipt,
                 profile,audio_mode,voice_text,PROFILES[profile].reserve_micros,proof,self.environment))
            self._add_checkout(con, source_key, invoice, token, now)
            return con.execute("SELECT * FROM video_jobs WHERE id=?", (source_key,)).fetchone()

    def _add_checkout(self, con, key, invoice, token, now):
        con.execute("INSERT INTO video_checkouts(invoice_id,job_id,token,expires_at) VALUES(?,?,?,?)",
                    (invoice, key, token, (now + PAYMENT_WINDOW).isoformat()))

    def _committed(self, con, now):
        # An unknown charge is booked conservatively against the UTC day it
        # was submitted. It remains visible on the job, not a global lock.
        used = con.execute(f"""SELECT COALESCE(SUM(MAX(reserved_micros,COALESCE(cost_micros,0))),0)
            FROM video_jobs j WHERE {self._scope} AND (start_day=? OR
              (start_day IS NULL AND (state='queued' OR
                (state='awaiting_payment' AND cancelled_at IS NULL AND source_purged_at IS NULL AND expires_at>?))))""",
            (now.date().isoformat(), now.isoformat())).fetchone()[0]
        return used

    @property
    def _daily_budget_micros(self) -> int | None:
        cents = self.settings.video_daily_budget_cents
        return None if cents is None else cents * 10_000

    def _require_capacity(self, con, now, profile):
        limit = self._daily_budget_micros
        if (not self.settings.video_enabled or not self.settings.video_provider_enabled or not self.can_export(profile)
                or (limit is not None and self._committed(con, now) + PROFILES[profile].reserve_micros > limit)):
            raise VideoCheckoutUnavailable("Video budget unavailable")

    def renew(self, user_id, token):
        now = self.clock()
        with self.db.transaction() as con:
            row = con.execute(f"""SELECT j.* FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                   WHERE c.token=? AND j.user_id=? AND {self._scope}""", (token, user_id)).fetchone()
            if not row:
                raise VideoCheckoutUnavailable("Unknown checkout")
            if row["cancelled_at"] or not self.sales_allowed(self._buyer(con, user_id)):
                raise VideoCheckoutUnavailable("Order is no longer for sale")
            if row["state"] == "awaiting_payment" and row["price_minor"] != PRICE_MINOR:
                raise VideoCheckoutUnavailable("Order must be recreated at the current price")
            if not self.transfer_allowed(row, connection=con):
                raise VideoCheckoutUnavailable("Transfer is not authorized")
            if row["state"] != "awaiting_payment" or row["expires_at"] > now.isoformat():
                return row
            if (row["source_purged_at"] or not self._file(row["id"], ".jpg").is_file()
                    or row["merchant_hash"] != hashlib.sha256(self.provider.merchant_login.encode()).hexdigest()):
                raise VideoCheckoutUnavailable("Order must be recreated")
            self._require_capacity(con, now, row["profile"])
            invoice, token = self.new_invoice(con, now), secrets.token_hex(16)
            self._add_checkout(con, row["id"], invoice, token, now)
            con.execute("UPDATE video_jobs SET invoice_id=?,token=?,expires_at=? WHERE id=?",
                        (invoice, token, (now + PAYMENT_WINDOW).isoformat(), row["id"]))
            return con.execute("SELECT * FROM video_jobs WHERE id=?", (row["id"],)).fetchone()

    def cancel(self, user_id, token):
        now = self.clock().isoformat()
        with self.db.transaction() as con:
            return bool(con.execute(f"""UPDATE video_jobs SET cancelled_at=?,expires_at=?
                WHERE id IN (SELECT j.id FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                            WHERE c.token=? AND j.user_id=? AND {self._scope})
                  AND state='awaiting_payment' AND paid_at IS NULL AND cancelled_at IS NULL""",
                  (now, now, token, user_id)).rowcount)

    def form(self, row, origin):
        now = self.clock()
        limit = self._daily_budget_micros
        with self.db.read() as con:
            row = con.execute(f"SELECT j.* FROM video_jobs j WHERE j.token=? AND {self._scope}", (row["token"],)).fetchone()
            over_budget = limit is not None and self._committed(con, now) > limit
            valid = row and self.sales_allowed(self._buyer(con, row["user_id"])) and self.transfer_allowed(row, connection=con)
        if (not valid or row["price_minor"] != PRICE_MINOR or row["cancelled_at"]
                or row["state"] != "awaiting_payment" or row["source_purged_at"]
                or not row["reserved_micros"] or row["expires_at"] <= now.isoformat()
                or over_budget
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
        limit = self._daily_budget_micros
        return bool(self.provider_configured()
                    and (limit is None or limit >= PROFILES[profile].reserve_micros)
                    and export_available())

    def _real_photo_allowed(self, connection, user_id, proof):
        if (not isinstance(proof, dict) or type(proof.get("pd_acceptance_id")) is not int
                or proof.get("offer_revision") != OFFER_REVISION):
            return False
        actor = self._buyer(connection, user_id)
        return bool(actor and offer_accepted(connection, actor)
                    and accepted(connection, actor, video_consent(self.settings), "gemini_video")
                    == proof["pd_acceptance_id"])

    def transfer_allowed(self, row, *, connection=None):
        if row["terms_version"] != REAL_TERMS_VERSION:
            return (not self.production and row["terms_version"] in ("video-test-v1", TERMS_VERSION)
                    and row["transfer_consent"] is None)
        if not row["transfer_consent"] or row["transfer_revoked_at"]:
            return False
        try:
            proof = json.loads(row["transfer_consent"])
        except (ValueError, TypeError):
            return False
        if connection is not None:
            return self._real_photo_allowed(connection, row["user_id"], proof)
        with self.db.read() as con:
            return self._real_photo_allowed(con, row["user_id"], proof)

    def revoke_transfer(self, user_id, token):
        with self.db.transaction() as con:
            row = con.execute(f"""SELECT j.* FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                 WHERE c.token=? AND j.user_id=? AND j.terms_version=? AND {self._scope}""",
                              (token, user_id, REAL_TERMS_VERSION)).fetchone()
            if not row:
                return False
            now = self.clock().isoformat()
            con.execute("UPDATE video_jobs SET transfer_revoked_at=COALESCE(transfer_revoked_at,?) WHERE id=?",
                        (now, row["id"]))
            if row["state"] == "queued":
                con.execute("UPDATE video_jobs SET state='review',reason='transfer_revoked' WHERE id=?", (row["id"],))
                self._alert(con, row["paid_invoice_id"], "transfer_revoked", now)
            return True

    def accept(self, values):
        """Only signed ResultURL may enqueue. Late valid callbacks still count."""
        try:
            invoice = int(values.get("InvId", ""))
        except ValueError:
            return None
        with self.db.read() as con:
            attempt = con.execute(f"""SELECT c.token,j.price_minor,j.merchant_hash FROM video_checkouts c
                JOIN video_jobs j ON j.id=c.job_id WHERE c.invoice_id=? AND {self._scope}""", (invoice,)).fetchone()
        if not attempt:
            return None
        notice = self.provider.parse_notification(values)
        if not (notice.signature_valid and notice.invoice_id == invoice and notice.amount_minor == attempt["price_minor"]
                and secrets.compare_digest(notice.public_token, attempt["token"])
                and attempt["merchant_hash"] == hashlib.sha256(self.provider.merchant_login.encode()).hexdigest()):
            return 400, "REJECTED"
        with self.db.transaction() as con:
            now = self.clock().isoformat()
            if not con.execute("""UPDATE video_checkouts SET paid_at=?,provider_payment_digest=?
                                  WHERE invoice_id=? AND paid_at IS NULL""", (now, notice.event_digest, invoice)).rowcount:
                return 200, f"OK{invoice}"
            row = con.execute("""SELECT j.* FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                  WHERE c.invoice_id=?""", (invoice,)).fetchone()
            if row["paid_at"]:
                self._alert(con, invoice, "duplicate_payment", now)
            else:
                try:
                    source_missing = row["source_purged_at"] or not self._file(row["id"], ".jpg").is_file()
                except (OSError, ValueError):
                    source_missing = True
                code = ("cancelled_order_paid" if row["cancelled_at"] else
                        "paid_source_unavailable" if source_missing else
                        "transfer_blocked" if not self.transfer_allowed(row, connection=con) else None)
                con.execute("""UPDATE video_jobs SET paid_at=?,paid_invoice_id=?,provider_payment_digest=?,state=?,reason=?
                               WHERE id=? AND paid_at IS NULL""",
                            (now, invoice, notice.event_digest, "review" if code else "queued", code, row["id"]))
                self._alert(con, invoice, "buyer_paid", now)
                if code:
                    self._alert(con, invoice, code, now)
        return 200, f"OK{invoice}"

    def recover(self, *, channel="max"):
        with self.db.transaction() as con:
            interrupted = con.execute(f"""SELECT id,paid_invoice_id,state FROM video_jobs j
                                          WHERE {self._scope} AND state IN ('running','sending')
                                          AND user_id IN (SELECT id FROM users WHERE platform=?)""",
                                        (channel,)).fetchall()
            for row in interrupted:
                target = "review" if row["state"] == "running" else "delivery_review"
                con.execute("UPDATE video_jobs SET state=?,reason='interrupted' WHERE id=?", (target, row["id"]))
                self._alert(con, row["paid_invoice_id"], "interrupted_" + row["state"], self.clock().isoformat())

    def claim(self, *, channel="max"):
        day = self.clock().date().isoformat()
        limit = self._daily_budget_micros
        if not (self.settings.video_provider_enabled and limit != 0 and self.provider_configured()
                and (self.production or self.settings.video_enabled)):
            return None
        with self.db.transaction() as con:
            unresolved = con.execute(f"""SELECT 1 FROM video_jobs j WHERE {self._scope}
                                           AND state='running' LIMIT 1""").fetchone()
            if unresolved:
                return None
            job = con.execute(f"""SELECT j.* FROM video_jobs j WHERE {self._scope} AND state='queued'
                                  AND user_id IN (SELECT id FROM users WHERE platform=?)
                                  AND paid_at IS NOT NULL AND start_day IS NULL ORDER BY paid_at,id LIMIT 1""",
                              (channel,)).fetchone()
            if job:
                code = ("fulfillment_timeout" if self.clock() >= datetime.fromisoformat(job["paid_at"]) + FULFILLMENT_LIMIT
                        else "transfer_blocked" if not self.transfer_allowed(job, connection=con) else None)
                if code:
                    con.execute("UPDATE video_jobs SET state='review',reason=? WHERE id=?", (code, job["id"]))
                    self._alert(con, job["paid_invoice_id"], code, self.clock().isoformat())
                    return None
                reserve = PROFILES[job["profile"]].reserve_micros
                if limit is not None:
                    # Unknown or unmetered operations retain their reservation.
                    spent = con.execute(f"""SELECT COALESCE(SUM(MAX(reserved_micros,COALESCE(cost_micros,0))),0)
                          FROM video_jobs j WHERE {self._scope} AND start_day=?""", (day,)).fetchone()[0]
                    if spent + reserve > limit:
                        return None
                wait_ms = max(0, round((self.clock() - datetime.fromisoformat(job["paid_at"])).total_seconds() * 1000))
                con.execute("""UPDATE video_jobs SET state='running',start_day=?,reserved_micros=?,queue_ms=?
                               WHERE id=?""", (day, reserve, wait_ms, job["id"]))
            return job

    def generate_one(self, adapter, *, exporter=None, channel="max"):
        if exporter is None and not export_available():
            return
        exporter = exporter or export_video
        job = self.claim(channel=channel)
        if job is None:
            return
        key = job["id"]
        profile = PROFILES[job["profile"]]
        try:
            image = self._file(key, ".jpg")
            if hashlib.sha256(image.read_bytes()).hexdigest() != job["input_sha256"]:
                raise VideoProviderError("source_changed", unknown=False)
            prompt = generation_prompt(job["instruction"], profile, job["audio_mode"], job["voice_text"])
            if job["terms_version"] == REAL_TERMS_VERSION:
                # Check immediately before egress, not only when the order was paid.
                current = self.row(invoice=job["paid_invoice_id"])
                if (current is None or not self.transfer_allowed(current)
                        or not self.settings.video_provider_enabled):
                    self._failure(key, "review", "transfer_blocked")
                    return
            started = time.monotonic()
            try:
                result = adapter.generate(image, prompt, profile, operation_id=key)
            except Exception:
                with self.db.transaction() as con:
                    con.execute("UPDATE video_jobs SET elapsed_ms=? WHERE id=? AND state='running'",
                                (round((time.monotonic()-started)*1000), key))
                raise
            with self.db.transaction() as con:
                con.execute("""UPDATE video_jobs SET usage_json=?,cost_micros=?,elapsed_ms=?
                               WHERE id=? AND state='running'""",
                            (json.dumps(result.usage), result.cost_micros, result.elapsed_ms, key))
            raw = self._file(key, ".raw.mp4")
            with raw.open("xb") as file:
                file.write(result.mp4)
                file.flush()
                os.fsync(file.fileno())
            started = time.monotonic()
            try:
                self._export(key, profile, job["audio_mode"], exporter)
            finally:
                with self.db.transaction() as con:
                    con.execute("UPDATE video_jobs SET export_ms=? WHERE id=? AND state='running'",
                                (round((time.monotonic()-started)*1000), key))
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
            if con.execute("""UPDATE video_jobs SET state=?,reason=? WHERE id=?
                              AND state IN ('running','sending')""", (state, reason, key)).rowcount:
                # Only a definitive upstream input rejection releases this hold.
                # A timeout, ambiguous response or delivery failure may have incurred a charge.
                if state == "failed" and reason in VIDEO_BLOCKS and reason.startswith("content_blocked"):
                    con.execute("""UPDATE video_jobs SET reserved_micros=0,cost_micros=0
                                   WHERE id=? AND cost_micros IS NULL""", (key,))
                invoice = con.execute("SELECT paid_invoice_id FROM video_jobs WHERE id=?", (key,)).fetchone()[0]
                code = reason if re.fullmatch(r"[a-z0-9_]{1,60}", reason) else "video_failure"
                self._alert(con, invoice, code, self.clock().isoformat())

    @staticmethod
    def _alert(con, invoice, code, now):
        if invoice is not None:
            con.execute("INSERT OR IGNORE INTO video_alerts(invoice_id,code,created_at) VALUES(?,?,?)",
                        (invoice, code, now))
            if code not in {"buyer_paid", "buyer_review", "duplicate_payment"}:
                con.execute("INSERT OR IGNORE INTO video_alerts(invoice_id,code,created_at) VALUES(?,?,?)",
                            (invoice, "buyer_review", now))

    def alert_one(self, send, *, skip_buyer=None):
        self._send_alert(send, buyer=False, skip_buyer=skip_buyer)

    def notify_buyer_one(self, send):
        self._send_alert(send, buyer=True)

    def _send_alert(self, send, *, buyer, skip_buyer=None):
        """One outbound attempt. Unknown MAX acknowledgement stays visible in admin."""
        audience = "IN" if buyer else "NOT IN"
        with self.db.transaction() as con:
            alert = con.execute(f"""SELECT a.invoice_id,a.code,u.platform_user_id,j.reason FROM video_alerts a
                                 JOIN video_checkouts c ON c.invoice_id=a.invoice_id
                                 JOIN video_jobs j ON j.id=c.job_id JOIN users u ON u.id=j.user_id
                                 WHERE {self._scope} AND a.attempted_at IS NULL
                                 AND (u.platform='max' OR a.code NOT IN ('buyer_paid','buyer_review'))
                                 AND a.code {audience} ('buyer_paid','buyer_review')
                                 AND (? IS NULL OR u.platform_user_id<>?)
                                 AND (a.code <> 'buyer_paid' OR j.state <> 'refunded')
                                 AND (a.code <> 'buyer_review' OR j.state IN ('failed','review','delivery_review'))
                                 ORDER BY a.created_at,a.invoice_id,a.code LIMIT 1""",
                                (skip_buyer, skip_buyer)).fetchone()
            if not alert:
                return
            key = (alert["invoice_id"], alert["code"])
            con.execute("UPDATE video_alerts SET attempted_at=? WHERE invoice_id=? AND code=?",
                        (self.clock().isoformat(), *key))
        notice = (alert["reason"] if buyer and key[1] == "buyer_review" and alert["reason"] in VIDEO_BLOCKS
                  else key[1])
        if send(alert["platform_user_id"] if buyer else key[0], notice):
            with self.db.transaction() as con:
                con.execute("UPDATE video_alerts SET sent_at=? WHERE invoice_id=? AND code=?",
                            (self.clock().isoformat(), *key))

    def deliver_one(self, send):
        with self.db.transaction() as con:
            row = con.execute(f"""SELECT j.*,u.platform_user_id FROM video_jobs j JOIN users u ON u.id=j.user_id
                                 AND {self._scope}
                                 WHERE u.platform='max' AND j.state='generated' AND j.paid_at IS NOT NULL ORDER BY j.paid_at,j.id
                                 LIMIT 1""").fetchone()
            if row:
                con.execute("UPDATE video_jobs SET state='sending' WHERE id=? AND state='generated'", (row["id"],))
        if row is None:
            return
        started = time.monotonic()
        try:
            mid = send(row["platform_user_id"], self._file(row["id"], ".mp4"))
            if not mid:
                raise ValueError("No MAX acknowledgement")
        except Exception:
            with self.db.transaction() as con:
                con.execute("UPDATE video_jobs SET delivery_ms=? WHERE id=? AND state='sending'",
                            (round((time.monotonic()-started)*1000), row["id"]))
            self._failure(row["id"], "delivery_review", "max_ack_unknown")
        else:
            with self.db.transaction() as con:
                con.execute("""UPDATE video_jobs SET state='delivered',delivery_message_id=?,delivered_at=?,delivery_ms=?
                               WHERE id=? AND state='sending'""",
                            (mid, self.clock().isoformat(), round((time.monotonic()-started)*1000), row["id"]))

    def mark_manual_refund(self, invoice, evidence):
        """Reconcile a provider-confirmed manual refund; never requests money movement."""
        if len(evidence.strip()) < 8:
            raise ValueError("Confirmed refund evidence is required")
        proof = hashlib.sha256(evidence.encode()).hexdigest()
        with self.db.transaction() as con:
            row = con.execute(f"""SELECT j.id,j.paid_invoice_id,j.state,c.refunded_at,c.paid_at
                                FROM video_checkouts c JOIN video_jobs j ON j.id=c.job_id
                                WHERE c.invoice_id=? AND {self._scope}""", (invoice,)).fetchone()
            if not row or not row["paid_at"] or row["refunded_at"]:
                return False
            if invoice == row["paid_invoice_id"]:
                if row["state"] not in {"queued", "failed", "review", "delivery_review"}:
                    return False
                con.execute("UPDATE video_jobs SET state='refunded',reason=? WHERE id=?",
                            ("manual_refund:" + proof, row["id"]))
            con.execute("UPDATE video_checkouts SET refunded_at=?,refund_evidence_sha256=? WHERE invoice_id=?",
                        (self.clock().isoformat(), proof, invoice))
            return True

    def recover_local_result(self, invoice, evidence):
        """Operator has established that the MP4 exists and has not reached MAX."""
        if len(evidence.strip()) < 8:
            raise ValueError("Reconciliation evidence is required")
        proof = hashlib.sha256(evidence.encode()).hexdigest()
        with self.db.transaction() as con:
            row = con.execute(
                f"""SELECT id,state,profile,audio_mode FROM video_jobs j WHERE {self._scope}
                   AND paid_invoice_id=? AND paid_at IS NOT NULL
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
            overdue = con.execute(f"""SELECT id,paid_invoice_id FROM video_jobs j WHERE {self._scope}
                    AND state='queued' AND paid_at<=?""", ((now-FULFILLMENT_LIMIT).isoformat(),)).fetchall()
            for row in overdue:
                con.execute("UPDATE video_jobs SET state='review',reason='fulfillment_timeout' WHERE id=?",
                            (row["id"],))
                self._alert(con, row["paid_invoice_id"], "fulfillment_timeout", now.isoformat())
            expired = con.execute(f"""SELECT id FROM video_jobs j WHERE {self._scope}
                                     AND state='awaiting_payment' AND paid_at IS NULL
                                     AND source_purged_at IS NULL AND expires_at<=?""",
                                  ((now - UNPAID_MEDIA_GRACE).isoformat(),)).fetchall()
            for row in expired:
                self._file(row["id"], ".jpg").unlink(missing_ok=True)
                # Keep only reconciliation metadata; late signed money movements must not vanish.
                con.execute("""UPDATE video_jobs SET source_purged_at=?,instruction='',voice_text=''
                               WHERE id=?""", (now.isoformat(), row["id"]))
            rows = con.execute(f"""SELECT id,created_at,delivered_at,state FROM video_jobs j
                                 WHERE {self._scope} AND state IN ('delivered','refunded')""").fetchall()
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
                    if not con.execute(f"SELECT 1 FROM video_jobs j WHERE {self._scope} AND id=?", (match[1],)).fetchone():
                        file.unlink(missing_ok=True)
