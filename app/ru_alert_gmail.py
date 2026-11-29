"""Unattended owner mail via Gmail HTTPS and a durable at-most-once journal."""

import argparse
import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from app.ai_gateway import _NoRedirect
from app.ru_monitor import ALERTS, MAX_ALERT_TEXT, RECOVERY_COMMANDS, RECOVERY_KINDS

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
SAMARA = timezone(timedelta(hours=4))
SYNTHETIC = "synthetic_backup_failure"
EMAIL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,100}@gmail\.com\Z", re.I)
LABELS = {
    "backup_failed": "Резервное копирование не завершилось",
    "backup_stale_or_incomplete": "Свежая проверенная копия отсутствует",
    "backup_storage_pressure_or_unavailable": "Хранилище резервных копий переполнено или недоступно",
    "ravuna_polling_or_disk_critical": "Критическая ошибка MAX polling или диска",
    "ravuna_runtime_critical": "Критическая ошибка службы Ravuna",
    "ravuna_payment_relay_critical": "Критическая ошибка реле платёжных уведомлений",
    SYNTHETIC: "Контрольная ошибка резервирования (тест, не авария)",
}
LABELS.update({k: MAX_ALERT_TEXT[k] for k in RECOVERY_KINDS | {'backup_watchdog_failed'}})


class TransportRejected(Exception):
    """The transport rejected the message before acceptance."""


def events(root, now, *, test_only=False):
    allowed = {(unit, kind) for unit, kind in ALERTS.items()}
    allowed.update((unit, kind) for unit in RECOVERY_COMMANDS for kind in RECOVERY_KINDS)
    for unit, kind in sorted(allowed):
        if (kind == SYNTHETIC) != test_only:
            continue
        try:
            path = root / (kind + ".json")
            with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)), "rb") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    continue
                raw = f.read(4097)
            if len(raw) > 4096:
                continue
            v = json.loads(raw)
            if any(v.get(k) != val for k, val in {"service": "ravuna-ru", "status": "failed", "unit": unit, "kind": kind}.items()):
                continue
            when = datetime.fromisoformat(v["created_at"])
            if when.utcoffset() is None or not timedelta() <= now - when <= timedelta(hours=24):
                continue
            yield kind, when
        except (FileNotFoundError, AttributeError, ValueError, KeyError, TypeError, OverflowError):
            continue


def marker(kind, when):
    return f"RV-{kind}-{int(when.timestamp())}"


def make_mail(owner, kind, when):
    if not EMAIL.fullmatch(owner):
        raise ValueError("Invalid owner mailbox")
    identity = marker(kind, when)
    message = EmailMessage()
    message["From"] = owner
    message["To"] = owner
    message["Subject"] = f"[Ravuna] {LABELS[kind]} — {identity}"
    message["Message-ID"] = f"<{identity}@ravuna.ru>"
    message.set_content(f"{LABELS[kind]}.\nВремя Самары: {when.astimezone(SAMARA):%d.%m.%Y %H:%M:%S}.\n{identity}\n")
    return message


class Gmail:
    def __init__(self, credential):
        cfg = json.loads(credential.read_text(encoding="utf-8"))
        if set(cfg) != {"owner", "client_id", "client_secret", "refresh_token"}:
            raise ValueError("Unexpected Gmail OAuth credential schema")
        self.owner = cfg.pop("owner")
        if not EMAIL.fullmatch(self.owner) or not all(isinstance(v, str) and 0 < len(v) <= 2048 for v in cfg.values()):
            raise ValueError("Invalid Gmail OAuth credential")
        self.creds = cfg
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _json(self, request):
        with self.opener.open(request, timeout=12) as response:
            raw = response.read(65_537)
        if len(raw) > 65_536:
            raise ValueError("Unexpected Gmail response size")
        return json.loads(raw)

    def token(self):
        req = Request(TOKEN_URL, urlencode({**self.creds, "grant_type": "refresh_token"}).encode(),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        response = self._json(req)
        if response.get("scope") != SEND_SCOPE or response.get("token_type", "").lower() != "bearer":
            raise ValueError("Gmail OAuth token must be send-only")
        token = response["access_token"]
        if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,2048}", token):
            raise ValueError("Invalid access token format")
        return token

    def send(self, token, message):
        body = json.dumps({"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()}).encode()
        req = Request(SEND_URL, body, headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        try:
            val = self._json(req)
        except HTTPError as e:
            e.close()
            if e.code in (400, 401, 403, 404, 429):
                raise TransportRejected from None
            raise
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", val.get("id", "")):
            raise ValueError("Gmail submission outcome is unknown")


def deliver(root, journal, client, *, now, test_only=False):
    """Claim before send. Ambiguous outcomes never trigger a duplicate send."""
    counts = {"sent": 0, "skipped": 0, "rejected": 0, "uncertain": 0}
    with closing(sqlite3.connect(journal, timeout=5)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS delivery (id TEXT PRIMARY KEY, t INT NOT NULL, state TEXT NOT NULL)")
        with db:
            db.execute("DELETE FROM delivery WHERE t<?", (int(now.timestamp()) - 7 * 86400,))
        token = None
        for kind, when in events(root, now, test_only=test_only):
            identity = marker(kind, when)
            row = db.execute("SELECT state FROM delivery WHERE id=?", (identity,)).fetchone()
            if row:
                counts["uncertain" if row[0] == "claimed" else "skipped"] += 1
                continue
            if token is None:
                token = client.token()
            with db:
                if not db.execute("INSERT OR IGNORE INTO delivery VALUES (?,?,?)",
                                  (identity, int(when.timestamp()), "claimed")).rowcount:
                    counts["skipped"] += 1
                    continue
            try:
                client.send(token, make_mail(client.owner, kind, when))
            except TransportRejected:
                with db:
                    db.execute("DELETE FROM delivery WHERE id=?", (identity,))
                counts["rejected"] += 1  # Explicit rejection; safe to retry next tick.
            except (OSError, ValueError, KeyError, TypeError):
                counts["uncertain"] += 1
            else:
                with db:
                    db.execute("UPDATE delivery SET state='sent' WHERE id=?", (identity,))
                counts["sent"] += 1
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential", required=True, type=Path)
    parser.add_argument("--outbox", type=Path, default=Path("/var/lib/ravuna-ru-alerts"))
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--test-only", action="store_true")
    args = parser.parse_args()
    try:
        result = deliver(args.outbox, args.journal, Gmail(args.credential),
                         now=datetime.now(timezone.utc), test_only=args.test_only)
        print(json.dumps(result))
        return int(bool(result["rejected"] or result["uncertain"]))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as e:
        print("RAVUNA_GMAIL_ALERT_ERROR=" + type(e).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
