"""Aggregate-only preview: no mutation mode, no media reads, IDs or paths in output."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from app.config import load_settings
from app.database import ReadOnlyDatabase
from app.result_retention import PATHS, ResultRetention, _path, _safe_metadata, _time, successful_results


def disposition(now, start, paid, protection, trash, hold):
    if not start or start > now or (paid and min(paid) < start):
        return "start_unverified"
    if not protection:
        return "prior_deadline_unverified"
    if trash and (not trash[0] or trash[0] > now):
        return "trash_protected"
    if hold:
        return hold
    deadline = (max(paid) if paid else start) + timedelta(days=180 if paid else 30)
    if now < deadline:
        return "window_180_open" if paid else "window_30_open"
    if now < protection:
        return "prior_deadline_later"
    return "eligible"


def preview(c, settings, now):
    baseline, old_targets, *_ = ResultRetention(settings, clock=lambda: now)._plan(c)
    old_target_ids = {row["id"] for row in old_targets}
    items = {r["id"]: r for r in c.execute("""SELECT id,user_id,created_at,retention_until,deleted,purge_after
                                                FROM gallery_items WHERE purged_at IS NULL""")}
    rows = defaultdict(list)
    for r in successful_results(c):
        if r["gallery_item_id"] in items and any(r[k] for k in PATHS["gallery_versions"]):
            rows[r["gallery_item_id"]].append(r)
    feedback = {r[0] for r in c.execute("""SELECT COALESCE(f.gallery_item_id,v.gallery_item_id)
        FROM service_feedback f LEFT JOIN gallery_versions v ON v.id=f.version_id
        UNION SELECT v.gallery_item_id FROM version_feedback f JOIN gallery_versions v ON v.id=f.version_id
        WHERE f.sentiment='negative'""")}
    live_orders = {r[0] for r in c.execute("""SELECT COALESCE(p.gallery_item_id,v.gallery_item_id,va.gallery_item_id)
        FROM payment_orders o LEFT JOIN pending_edit_requests p ON p.id=o.pending_request_id
        LEFT JOIN payment_intents i ON i.id=o.intent_id
        LEFT JOIN gallery_versions v ON v.id=COALESCE(NULLIF(o.version_id,''),i.version_id)
        LEFT JOIN gallery_versions va ON va.attempt_id=o.attempt_id
        WHERE (o.status='pending' AND julianday(o.expires_at)>julianday(?))
        OR o.status IN ('delivery_pending','refund_pending')
        OR (o.status IN ('paid','partially_refunded') AND
           ((o.payment_purpose='processing_request' AND (p.status IS NULL OR p.status NOT IN ('completed','cancelled','expired','failed')))
           OR (o.payment_purpose='original_download' AND (v.id IS NULL OR v.delivery_count=0)))
           )""", (now.isoformat(),))}
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='s39_case'").fetchone():
        live_orders.update(r[0] for r in c.execute("""SELECT COALESCE(p.gallery_item_id,v.gallery_item_id)
          FROM payment_orders o JOIN s39_case x ON x.order_id=o.id
          LEFT JOIN pending_edit_requests p ON p.id=o.pending_request_id
          LEFT JOIN gallery_versions v ON v.id=o.version_id
          WHERE x.status IN ('new','review','held','sent_to_provider')"""))
    paid_rows, unknown = defaultdict(list), set()
    paid_statuses = {"paid", "delivered", "delivery_pending", "partially_refunded", "refund_pending", "refunded"}
    for r in c.execute("""SELECT v.gallery_item_id wid, a.completed_at completed, r.consumed_at consumed,
              o.paid_at paid_at, o.status status, NULL original, NULL count
        FROM gallery_versions v JOIN generation_attempts a ON a.id=v.attempt_id
        JOIN generation_credit_reservations r ON r.attempt_id=a.id AND r.status='consumed'
        JOIN generation_credit_lots l ON l.id=r.lot_id AND l.source_type='continuation_pack'
        LEFT JOIN payment_orders o ON o.id=l.source_payment_order_id
        WHERE a.status='succeeded' AND v.status='succeeded'
        UNION ALL
        SELECT v.gallery_item_id, NULL, NULL, o.paid_at, o.status, v.last_delivered_at, v.delivery_count
        FROM gallery_versions v JOIN unlock_entitlements e ON e.gallery_version_id=v.id AND e.status='consumed'
        LEFT JOIN payment_orders o ON o.id=e.source_payment_order_id
        UNION ALL
        SELECT v.gallery_item_id, NULL, NULL, o.paid_at, o.status, v.last_delivered_at, v.delivery_count
        FROM payment_orders o JOIN payment_intents i ON i.id=o.intent_id
        JOIN gallery_versions v ON v.id=i.version_id
        WHERE o.payment_purpose='original_download' AND o.status='delivered'"""):
        stamp = (_time(r["original"]) if r["count"] else
                 max((_time(r["completed"]), _time(r["consumed"]))) if
                 _time(r["completed"]) and _time(r["consumed"]) else None)
        payment = _time(r["paid_at"])
        if stamp and payment and payment <= stamp <= now and r["status"] in paid_statuses:
            paid_rows[r["wid"]].append(stamp)
        else:
            unknown.add(r["wid"])
    reasons, groups, targets = Counter(), Counter(), set()
    dependency_overlaps = 0
    for ident, item in items.items():
        versions = rows[ident]
        if not versions:
            reasons["no_successful_version_with_paths"] += 1
            continue
        paid = paid_rows[ident]
        groups["unverified_paid"] += int(ident in unknown)
        if ident not in unknown:
            groups["paid_180" if paid else "free_30"] += 1
        hold = ("payment_or_delivery_unverified" if ident in unknown or
                (not paid and any(r["unlock_status"] == "unlocked" for r in versions)) else
                "feedback_review" if ident in feedback else None)
        reason = disposition(now, _time(item["created_at"]), paid, _time(item["retention_until"]),
                             (_time(item["purge_after"]),) if item["deleted"] else (), hold)
        if reason == "eligible" and any(v["id"] not in old_target_ids for v in versions):
            reason = "existing_gallery_or_operation_protection"
        if reason == "eligible" and ident in live_orders:
            reason = "active_order_dependency"
            dependency_overlaps += 1
        reasons[reason] += 1
        if reason == "eligible":
            targets.add(ident)
    versions = {r["id"] for k in targets for r in rows[k]}
    attempts = {r["attempt_id"] for k in targets for r in rows[k] if r["attempt_id"]}
    refs, candidates, blocked = set(), defaultdict(set), set()
    active_requests = "('completed','cancelled','expired','failed')"
    selectors = {
        "gallery_versions": ("1", lambda r: r["id"] in versions),
        "generation_attempts": ("1", lambda r: r["id"] in attempts),
        "gallery_items": ("1", lambda r: r["id"] in targets),
        "demo_sessions": ("gallery_item_id IS NOT NULL", lambda r: r["chosen"] in targets),
        "pending_edit_requests": ("status IN " + active_requests, lambda r: r["chosen"] in targets),
    }
    for table, columns in PATHS.items():
        gate, belongs = selectors[table]
        w = "gallery_item_id" if table in ("demo_sessions", "pending_edit_requests") else "NULL"
        owner = ("(SELECT user_id FROM gallery_items WHERE id=gallery_item_id)"
                 if table == "gallery_versions" else "user_id")
        for r in c.execute(f"SELECT id,{owner} owner,CASE WHEN {gate} THEN {w} END chosen," +
                           ",".join(columns) + f" FROM {table}"):
            for col in columns:
                if r[col]:
                    path = _path(settings, r[col])
                    if not belongs(r):
                        refs.add(path)
                    elif ".." in Path(r[col]).parts:
                        blocked.add(path)
                    else:
                        candidates[path].add(r["owner"])
    root = Path(settings.users_dir).absolute()
    sizes, missing, unsafe = [], 0, len(blocked)
    shared = refs & candidates.keys()
    for path in candidates.keys() - refs - blocked:
        try:
            if not set(candidates[path]) == {path.relative_to(root).parts[0]}:
                raise ValueError("unverified ownership")
            identity = _safe_metadata(path, root)
            if identity is None:
                missing += 1
            else:
                sizes.append(identity[2])
        except (ValueError, OSError, IndexError):
            unsafe += 1
    acceptances = [dict(r) for r in c.execute("""SELECT document_type,document_version,COUNT(*) n
        FROM max_legal_acceptances WHERE document_version='2026-07-draft-1'
        GROUP BY document_type,document_version ORDER BY document_type""")]
    bundles = c.execute("""SELECT COUNT(*) FROM (SELECT platform_user_id FROM max_legal_acceptances
        WHERE document_version='2026-07-draft-1' AND document_type IN
        ('offer','personal_data','image_rights','external_ai') GROUP BY platform_user_id
        HAVING COUNT(DISTINCT document_type)=4)""").fetchone()[0]
    return dict(as_of_samara=now.astimezone(timezone(timedelta(hours=4))).isoformat(),
                gallery_works=len(items), cohorts=groups, work_disposition=reasons,
                candidate_works_30=sum(not paid_rows[k] for k in targets),
                candidate_works_180=sum(bool(paid_rows[k]) for k in targets),
                candidate_versions=len(versions), candidate_files=len(sizes), bytes=sum(sizes),
                shared_paths=len(shared), missing_paths=missing, unsafe_paths=unsafe,
                existing_candidate_versions=baseline["candidate_results"],
                existing_protection=baseline["protection_reasons"], existing_busy=baseline["busy_operations"],
                active_order_dependency_overlaps=dependency_overlaps,
                active_order_works_in_scope=len(live_orders & items.keys()),
                legacy_complete_bundles=bundles, legacy_acceptances=acceptances,
                scheduled_cleanup_enabled=settings.result_retention_enabled, removed_files=0)


if __name__ == "__main__":
    settings = load_settings()
    with ReadOnlyDatabase(settings.database_path).read() as conn:
        conn.execute("BEGIN")
        now = datetime.now(timezone.utc)
        print(json.dumps(preview(conn, settings, now), sort_keys=True))
