"""Scheduled MAX-only publisher with direct HTTPS from VDSina."""

import json
import sqlite3
import ssl
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .config import ContentStudioSettings
from .service import ContentStudioService
from .transports import build_publishers


def require_current_slot(times, now, zone):
    if len(times) > 1 or any(
        datetime.fromisoformat(value).astimezone(zone).date() != now.astimezone(zone).date()
        for value in times
    ):
        raise RuntimeError("stale MAX slot; reconcile before sending")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv not in (["--check"], ["--apply"]):
        return 2
    root = Path.cwd()
    settings = ContentStudioSettings.from_environment(root)
    if not (settings.full_auto_enabled and settings.publishing_enabled and settings.max_publishing_enabled):
        raise RuntimeError("publisher disabled")
    if (
        settings.max_api_base_url.rstrip("/") != "https://platform-api2.max.ru"
        or settings.vk_publishing_enabled
        or settings.telegram_publishing_enabled
    ):
        raise RuntimeError("unexpected publisher configuration")

    now = datetime.now(timezone.utc)
    with closing(sqlite3.connect(settings.database_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        due = [row[0] for row in db.execute(
            """SELECT scheduled_time FROM demo_posts
               WHERE platform='max' AND publish_status='scheduled' AND scheduled_time IS NOT NULL
                   AND julianday(scheduled_time) <= julianday(?)
               ORDER BY scheduled_time LIMIT 2""", (now.isoformat(),)
        )]
    require_current_slot(due, now, ZoneInfo(settings.daily_publish_timezone))
    publishers = build_publishers(settings)
    client = publishers["max"].transport.client
    context = ssl.create_default_context(cafile=str(root / "ops/certs/russian_trusted_root_ca_pem.crt"))
    client.api_client.close()
    client.upload_client.close()
    with httpx.Client(
        base_url=settings.max_api_base_url.rstrip("/"),
        headers={"Authorization": settings.max_bot_token, "User-Agent": "ravuna-growth-engine/1"},
        verify=context, trust_env=False, timeout=httpx.Timeout(30, connect=6),
    ) as api, httpx.Client(trust_env=False, timeout=90) as upload:
        client.api_client = api
        client.upload_client = upload
        if client.audit_permissions(settings.max_channel_id).get("ready") is not True:
            raise RuntimeError("MAX permissions unavailable")
        if argv == ["--check"]:
            print(json.dumps({"max_permissions": "ok", "due": len(due)}))
            return 0
        if not Path("/opt/photo-bot/data").is_dir():
            raise RuntimeError("local production data mount is unavailable")
        result = ContentStudioService(settings, publishers=publishers).full_auto_run(now=now, apply=True)
        publication, health = result["publication"], result["queue_health"]
        print(json.dumps({"published": len(publication["published"]), "failed": len(publication["failed"]),
                          "coverage": health["status"], "analytics": result["analytics"]}))
        return int(bool(publication["failed"]) or health["status"] == "DEGRADED")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("MAX publisher failed: " + type(exc).__name__, file=sys.stderr)
        sys.exit(2)
