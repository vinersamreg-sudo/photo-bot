"""Privacy-safe health and authenticated external alerting for the RU units."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import ssl
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from app.ai_gateway import _NoRedirect
from app.config import load_settings
from app.main import health_errors
from app.max_transport import MaxApiClient, MaxTransportError
from app.ru_backup_status import alert_context, recovery_alert_text

ALERTS = {
    "ravuna-ru-recovery.service": "backup_failed",
    "ravuna-ru-recovery-watchdog.service": "backup_watchdog_failed",
    "ravuna-ru-storage-capacity.service": "backup_storage_pressure_or_unavailable",
    "ravuna-polling-monitor.service": "ravuna_polling_or_disk_critical",
    "photo-bot.service": "ravuna_runtime_critical",
    "ravuna-resulturl-relay.service": "ravuna_payment_relay_critical",
    "ravuna-ru-alert-test.service": "synthetic_backup_failure",
}
MAX_ORIGIN = "https://platform-api2.max.ru"
MAX_TEST_TEXT = "Ravuna: тест мониторинга VDSina. Уведомления работают"
MAX_ALERT_TEXT = {
    "backup_quota_90": "Предупреждение: занято от 90% квоты S3 для резервных копий. Это проверка места, а не ошибка ночного копирования",
    "backup_quota_95": "Мало места для новых копий: занято от 95% квоты S3. Проверьте запас перед следующей ротацией",
    "backup_quota_99": "Критически мало места для новых копий: занято от 99% квоты S3",
    "backup_failed": "Ошибка резервного копирования",
    "backup_stale_or_incomplete": "Нет свежей проверенной резервной копии",
    "backup_watchdog_failed": "Проверка резервных копий не завершена",
    "backup_storage_pressure_or_unavailable": "Проверка ёмкости резервного хранилища не завершена",
    "backup_s3_unavailable": "REG.Облако недоступно для проверки резервных копий",
    "backup_readback_failed": "Ошибка повторной проверки чтения из REG.Облака",
    "backup_archive_integrity": "Нарушена целостность резервного архива",
    "backup_archive_missing": "В REG.Облаке не найден один из проверенных архивов",
    "backup_insufficient_capacity": "Недостаточно ёмкости для резервного копирования",
    "ravuna_polling_or_disk_critical": "Критическая ошибка подключения MAX или диска",
    "ravuna_runtime_critical": "Критическая ошибка службы бота",
    "ravuna_payment_relay_critical": "Критическая ошибка реле платёжных уведомлений",
    "synthetic_backup_failure": "Тестовая ошибка резервного копирования",
}
RECOVERY_COMMANDS = {
    'ravuna-ru-recovery.service': 'daily',
    'ravuna-ru-recovery-watchdog.service': 'watchdog',
    'ravuna-ru-storage-capacity.service': 'capacity',
}
RECOVERY_KIND_BY_REASON = {
    'stale': 'backup_stale_or_incomplete',
    'object_missing': 'backup_archive_missing',
    'integrity': 'backup_archive_integrity',
    'quota': 'backup_insufficient_capacity',
    'disk': 'backup_insufficient_capacity',
    'transport': 'backup_s3_unavailable',
    'access_denied': 'backup_s3_unavailable',
}
RECOVERY_KINDS = frozenset(RECOVERY_KIND_BY_REASON.values()) | {'backup_readback_failed'}


def check_health(settings, expected_url):
    if shutil.disk_usage(settings.data_dir).free < 16 * 1024**3 or health_errors(settings):
        return False
    if settings.max_transport_mode != "webhook" or not expected_url:
        return False
    client = MaxApiClient(settings.max_bot_token, settings.max_api_base_url,
                          timeout_seconds=10, ca_bundle=settings.max_ca_bundle_path)
    try:
        response = client._request("GET", "/subscriptions", stage="webhook_readiness")
        return any(isinstance(item, dict) and item.get("url") == expected_url
                   for item in response.get("subscriptions", []))
    finally:
        client.close()


def alert_event(unit, outbox, *, status_path=None):
    kind = ALERTS[unit]
    now = datetime.now(timezone.utc)
    command = RECOVERY_COMMANDS.get(unit)
    interruption = None
    if command == 'capacity' and os.environ.get('MONITOR_UNIT') == unit:
        interruption = {'timeout': 'systemd_timeout', 'signal': 'systemd_signal',
                        'core-dump': 'systemd_signal', 'oom-kill': 'systemd_oom_kill',
                        'watchdog': 'systemd_watchdog'}.get(os.environ.get('MONITOR_SERVICE_RESULT'))
    recovery = (alert_context(command, now, status_path, interruption=interruption,
                              invocation_id=os.environ.get('MONITOR_INVOCATION_ID'))
                if command else None)
    if recovery and not recovery['current_failure']:
        recovery.update(stage='unknown', reason='unknown')
    if recovery and recovery['current_failure']:
        if command == 'watchdog' and recovery['stage'] == 's3_readback' and recovery['reason'] == 'transport':
            kind = 'backup_readback_failed'
        elif command == 'daily' and recovery['reason'] == 'stale':
            pass
        else:
            kind = RECOVERY_KIND_BY_REASON.get(recovery['reason'], kind)
    if (unit == "ravuna-ru-storage-capacity.service" and os.environ.get("MONITOR_UNIT") == unit
            and os.environ.get("MONITOR_EXIT_CODE") == "exited"):
        level = os.environ.get("MONITOR_EXIT_STATUS")
        if level in {"90", "95", "99"}:
            kind = "backup_quota_" + level
    quiet_for = {"backup_quota_90": timedelta(days=7), "backup_quota_95": timedelta(days=1)}.get(
        kind, timedelta(hours=1))
    event = {"service": "ravuna-ru", "unit": unit, "status": "failed", "kind": kind,
             "created_at": now.isoformat()}
    if command:
        event['recovery'] = recovery
    root = Path(outbox)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Alert outbox is not a private local directory")
    dest = root / (kind + ".json")
    if kind != "synthetic_backup_failure" and dest.is_file() and not dest.is_symlink():
        try:
            previous = json.loads(dest.read_text(encoding="utf-8"))
            stamp = datetime.fromisoformat(previous["created_at"])
            if (all(previous[k] == event[k] for k in ("kind", "service", "unit", "status"))
                    and timedelta() <= now - stamp < quiet_for):
                return {**event, "created_at": stamp.isoformat()}
        except (OSError, ValueError, TypeError, KeyError):
            pass
    fd, filename = tempfile.mkstemp(dir=root, prefix=".pending-")
    name = Path(filename)
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(json.dumps(event, separators=(",", ":")).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(name, dest)
    finally:
        name.unlink(missing_ok=True)
    return event


def send_alert(credential, event):
    url = Path(credential).read_text(encoding="utf-8").strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.fragment:
        return False
    body = json.dumps(event).encode()
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(Request(url, data=body, headers={"Content-Type": "application/json"}), timeout=10) as response:
        return 200 <= response.status < 300


class MaxOwnerAlert:
    def __init__(self, credential):
        cfg = json.loads(Path(credential).read_bytes())
        if set(cfg) != {"bot", "owner_id", "chat_id", "token"}:
            raise ValueError("Unexpected MAX alert credential schema")
        if cfg["bot"] != "se13572368_bot" or any(type(cfg[k]) is not int or cfg[k] <= 0 for k in ("owner_id", "chat_id")):
            raise ValueError("Unverified MAX owner identity")
        if not isinstance(cfg["token"], str) or not re.fullmatch(r"[!-~]{10,1024}", cfg["token"]):
            raise ValueError("Invalid MAX alert credential")
        self.config = cfg
        ca = Path(__file__).resolve().parents[1] / "ops/certs/russian_trusted_root_ca_pem.crt"
        tls = ssl.create_default_context(cafile=str(ca))
        self.opener = build_opener(ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=tls))

    def request(self, path, message=None):
        data = json.dumps({"text": message, "notify": True}, ensure_ascii=False).encode() if message else None
        req = Request(MAX_ORIGIN + path, data,
                      headers={"Authorization": self.config["token"], "Content-Type": "application/json"})
        with self.opener.open(req, timeout=10) as response:
            raw = response.read(262145)
        if len(raw) > 262144:
            raise ValueError("Unexpected MAX response length")
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("success") is False:
            raise ValueError("MAX request rejected")
        return value

    def verify_chat(self):
        bot = self.request("/me")
        if str(bot.get("username", "")).lstrip("@").lower() != self.config["bot"]:
            raise ValueError("MAX bot did not match approved identity")
        chat_id = self.config["chat_id"]
        chat = self.request(f"/chats/{chat_id}")
        if chat.get("chat_id") != chat_id or chat.get("type") != "dialog" or chat.get("status") != "active":
            raise ValueError("MAX chat was not an active private dialog")
        recipient = chat.get("recipient") or {}
        if recipient.get("user_id") not in (None, self.config["owner_id"]):
            raise ValueError("MAX chat recipient did not match owner")

    def verify_message(self, response, expected):
        message = response.get("message", response)
        recipient = message.get("recipient", {})
        body = message.get("body", {})
        if (recipient.get("chat_id") != self.config["chat_id"] or recipient.get("chat_type") != "dialog"
                or recipient.get("user_id") not in (None, self.config["owner_id"])
                or body.get("text") != expected or not isinstance(body.get("mid"), str) or not body["mid"]):
            raise ValueError("MAX message receipt did not match private owner dialog")
        return body["mid"]

    def send(self, text, *, readback=False):
        response = self.request(f"/messages?chat_id={self.config['chat_id']}", text)
        message_id = self.verify_message(response, text)
        if readback:
            saved = self.request("/messages/" + quote(message_id, safe=""))
            if self.verify_message(saved, text) != message_id:
                raise ValueError("MAX message readback did not match")


def send_max_once(client, journal, event, *, test=False):
    kind = "max_cutover_test" if test else event["kind"]
    key = "2026-11-15-vdsina-owner-test-v1" if test else event["created_at"]
    with closing(sqlite3.connect(journal, timeout=5)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS dispatch (kind TEXT PRIMARY KEY, event TEXT NOT NULL, sent INTEGER NOT NULL)")
        # Verify bot and private destination before reserving the actual POST.
        existing = db.execute("SELECT event,sent FROM dispatch WHERE kind=?", (kind,)).fetchone()
        if existing and existing[0] == key:
            return bool(existing[1])
        client.verify_chat()
        with db:
            if not db.execute("""INSERT INTO dispatch VALUES (?,?,0) ON CONFLICT(kind) DO UPDATE
                                SET event=excluded.event, sent=0 WHERE dispatch.event < excluded.event""",
                              (kind, key)).rowcount:
                return False
        # An interrupted/ambiguous POST is deliberately never replayed.
        text = MAX_TEST_TEXT if test else "Ravuna: " + MAX_ALERT_TEXT[kind] + "."
        if not test and event.get('unit') in RECOVERY_COMMANDS:
            text += '\n' + recovery_alert_text(event.get('recovery', {}))
        client.send(text, readback=test)
        with db:
            db.execute("UPDATE dispatch SET sent=1 WHERE kind=? AND event=?", (kind, key))
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("health", "alert", "max-check", "max-test"))
    parser.add_argument("--expected-url")
    parser.add_argument("--credential", default=os.environ.get("RAVUNA_ALERT_CREDENTIAL"))
    parser.add_argument("--unit")
    parser.add_argument("--max-credential")
    parser.add_argument("--outbox", default="/var/lib/ravuna-ru-alerts")
    args = parser.parse_args()
    try:
        if args.command == "health":
            passed = check_health(load_settings(), args.expected_url)
        elif args.command in {"max-check", "max-test"}:
            client = MaxOwnerAlert(args.max_credential)
            if args.command == "max-check":
                client.verify_chat()
                passed = True
            else:
                passed = send_max_once(client, Path(args.outbox) / "max-dispatch.sqlite3", {}, test=True)
        else:
            event = alert_event(args.unit, args.outbox)
            if args.max_credential:
                passed = send_max_once(MaxOwnerAlert(args.max_credential),
                                       Path(args.outbox) / "max-dispatch.sqlite3", event)
            elif not args.credential or not Path(args.credential).is_file():
                print("RAVUNA_RU_ALERT=QUEUED_NO_TRANSPORT")
                return 2
            else:
                passed = send_alert(args.credential, event)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, MaxTransportError) as exc:
        print("RAVUNA_RU_" + args.command.upper() + "_ERROR=" + type(exc).__name__)
        passed = False
    print("RAVUNA_RU_" + args.command.upper() + "=" + ("PASS" if passed else "FAIL"))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
