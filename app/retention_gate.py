"""Screen an isolated restore against a separately retained destruction journal."""
import hashlib
import hmac
import json
from pathlib import PurePosixPath
import re

from app.database import ReadOnlyDatabase


class RetentionRestoreBlocked(RuntimeError):
    pass


def _reject():
    raise RetentionRestoreBlocked("Restore blocked by the independent retention journal")


def screen_restore(staged, journal, expected_sha, *, not_before=None):
    """Verify before exposing staged files. This function never deletes or changes data."""
    if not expected_sha or not re.fullmatch(r"[a-f0-9]{64}", expected_sha) or journal is None or journal.is_symlink():
        _reject()
    try:
        if journal.stat().st_size > 16 * 1024 * 1024:
            _reject()
        raw = journal.read_bytes()
        if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha):
            _reject()
        payload = json.loads(raw)
        if set(payload) != {"schema", "as_of", "events"} or payload["schema"] != "ravuna-retention-evidence-v1":
            _reject()
        from datetime import datetime
        upper = datetime.fromisoformat(payload["as_of"])
        if upper.tzinfo is None or not isinstance(payload["events"], list):
            _reject()
        if not_before is not None:
            checkpoint = datetime.fromisoformat(not_before)
            if checkpoint.tzinfo is None or upper < checkpoint:
                _reject()
        events = payload["events"]
        keys = set()
        with ReadOnlyDatabase(staged / "database" / "photo_bot.sqlite3").read() as c:
            for event in events:
                required = {"id", "work", "occurred_at", "reason", "system", "category",
                            "subject_ref", "evidence_ref", "paths"}
                if set(event) != required or not all(isinstance(event[k], str) and event[k] for k in required - {"paths"}):
                    _reject()
                if (event["id"] in keys or datetime.fromisoformat(event["occurred_at"]) > upper
                    or not isinstance(event["paths"], list) or not event["paths"]):
                    _reject()
                keys.add(event["id"])
                work = event["work"]
                if c.execute("""SELECT 1 FROM gallery_items WHERE id=? AND
                    (deleted=0 OR purged_at IS NULL OR NULLIF(original_source_path,'') IS NOT NULL
                    OR NULLIF(secondary_source_path,'') IS NOT NULL OR NULLIF(cover_preview_path,'') IS NOT NULL
                    OR NULLIF(preview_small_path,'') IS NOT NULL OR NULLIF(preview_large_path,'') IS NOT NULL)
                    UNION ALL SELECT 1 FROM gallery_versions WHERE gallery_item_id=? AND
                    (NULLIF(source_path,'') IS NOT NULL OR NULLIF(secondary_source_path,'') IS NOT NULL
                    OR NULLIF(original_path,'') IS NOT NULL OR NULLIF(preview_watermarked_path,'') IS NOT NULL)
                    UNION ALL SELECT 1 FROM demo_sessions WHERE gallery_item_id=? AND
                    (NULLIF(source_file_path,'') IS NOT NULL OR NULLIF(secondary_source_file_path,'') IS NOT NULL)
                    UNION ALL SELECT 1 FROM pending_edit_requests WHERE gallery_item_id=? AND
                    (NULLIF(primary_source_path,'') IS NOT NULL OR NULLIF(secondary_source_path,'') IS NOT NULL)
                    UNION ALL SELECT 1 FROM generation_attempts a JOIN gallery_versions v ON v.attempt_id=a.id
                    WHERE v.gallery_item_id=? AND (NULLIF(a.source_path,'') IS NOT NULL OR
                    NULLIF(a.secondary_source_path,'') IS NOT NULL OR NULLIF(a.original_result_path,'') IS NOT NULL
                    OR NULLIF(a.demo_result_path,'') IS NOT NULL)""", (work,) * 5).fetchone():
                    _reject()
                for value in event["paths"]:
                    if not isinstance(value, str) or "\\" in value or ":" in value:
                        _reject()
                    rel = PurePosixPath(value)
                    if rel.parts[:2] != ("private_storage", "users") or len(rel.parts) < 4 or ".." in rel.parts:
                        _reject()
                    current = staged
                    for part in rel.parts:
                        current = current / part
                        if current.is_symlink():
                            _reject()
                    if current.exists():
                        _reject()
    except RetentionRestoreBlocked:
        raise
    except Exception as exc:
        raise RetentionRestoreBlocked("Restore journal is not verifiable") from exc
    return {"status": "PASS", "events_checked": len(events)}
