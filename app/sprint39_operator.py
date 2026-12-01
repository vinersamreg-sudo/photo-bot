"""Staged operator tools. Only refund GetState is available; no payment submission."""
import argparse
from datetime import datetime, timedelta
import json

from app.config import load_settings
from app.database import Database
from app.domain import InvalidInputError
from app.max_adapter import Button
from app.max_transport import MaxApiClient
from app.payments import build_payment_service
from app.sprint39 import Sprint39, SAMARA, clock, iso, queue


def schedule_reminders(db, at):
    with db.transaction() as c:
        rows = c.execute("""SELECT o.id,o.provider_invoice_id,u.platform_user_id,t.valid_until
            FROM payment_orders o JOIN users u ON u.id=o.user_id AND u.platform='max'
            JOIN continuation_pack_grants g ON g.payment_order_id=o.id
            JOIN generation_credit_lots l ON l.id=g.credit_lot_id
            JOIN s39_right_terms t ON t.right_id=l.id AND t.kind='edit' AND t.category='purchase'
            WHERE o.status IN ('paid','delivered','delivery_pending','partially_refunded')
              AND t.valid_until>? AND (l.available_credits>0 OR EXISTS(SELECT 1 FROM unlock_entitlements e
                 WHERE e.source_payment_order_id=o.id AND e.status='available'))
              AND NOT EXISTS(SELECT 1 FROM s39_case x WHERE x.order_id=o.id AND x.status IN ('held','sent_to_provider'))""",
                         (iso(at),)).fetchall()
        for r in rows:
            end_day = datetime.fromisoformat(r["valid_until"]).astimezone(SAMARA).date() - timedelta(days=1)
            days = (end_day - at.astimezone(SAMARA).date()).days
            threshold = 7 if 0 <= days <= 7 else 30 if 7 < days <= 30 else None
            if threshold:
                root = f"deadline:{r['id']}:{r['valid_until']}:"
                if threshold == 7:
                    c.execute("UPDATE s39_outbox SET state='skipped' WHERE key=? AND state='queued'", (root + "30",))
                queue(c, root + str(threshold), "customer", r["platform_user_id"], r["id"],
                      f"Срок пакета №{r['provider_invoice_id']} — до {end_day:%d.%m.%Y} включительно (Самара). "
                      "Детали и обращение — в разделе «Мои покупки». Неиспользованный оплаченный остаток не сгорает.",
                      iso(at))


def dispatch(db, transport, chat, *, enable_purchases, enable_reminders, enable_legal, limit=30):
    """Claim before send. Ambiguous sends are not blindly repeated; operator reviews them."""
    for _ in range(limit):
        with db.transaction() as c:
            note = c.execute("""SELECT * FROM s39_outbox WHERE state='queued'
                 AND ((key LIKE 'deadline:%' AND ?) OR (key LIKE 'legal:%' AND ?)
                    OR (key NOT LIKE 'deadline:%' AND key NOT LIKE 'legal:%' AND ?))
                 ORDER BY created_at,key LIMIT 1""", (enable_reminders, enable_legal, enable_purchases)).fetchone()
            if note is None:
                return
            if note["key"].startswith("deadline:") and not c.execute("""SELECT 1 FROM payment_orders o
                 JOIN continuation_pack_grants g ON g.payment_order_id=o.id JOIN generation_credit_lots l ON l.id=g.credit_lot_id
                 JOIN s39_right_terms t ON t.kind='edit' AND t.right_id=l.id AND t.valid_until>?
                 WHERE o.id=? AND o.status IN ('paid','delivered','delivery_pending','partially_refunded')
                 AND (l.available_credits>0 OR EXISTS(SELECT 1 FROM unlock_entitlements e WHERE e.source_payment_order_id=o.id
                 AND e.status='available')) AND NOT EXISTS(SELECT 1 FROM s39_case x WHERE x.order_id=o.id
                 AND x.status IN ('held','sent_to_provider'))""", (iso(clock()), note["ref"])).fetchone():
                c.execute("UPDATE s39_outbox SET state='skipped' WHERE key=?", (note["key"],))
                continue
            c.execute("UPDATE s39_outbox SET state='claimed' WHERE key=? AND state='queued'", (note["key"],))
        try:
            if note["audience"] == "admin":
                buttons = ()
                if note["key"].startswith("filed:"):
                    buttons = (Button("Взять на рассмотрение", f"s39a:review:{note['ref']}", 0),)
                transport.send_admin_purchase_message(chat, note["body"], buttons)
            else:
                transport.send_message(note["recipient"], note["body"], (Button("Мои покупки", "s39p:list"),))
        except Exception:
            state = "needs_review"
        else:
            state = "sent"
        with db.transaction() as c:
            c.execute("UPDATE s39_outbox SET state=? WHERE key=? AND state='claimed'", (state, note["key"]))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    reg = commands.add_parser("register-document")
    for name in ("kind", "version", "sha256", "url"):
        reg.add_argument(name)
    for name in ("approve", "decline", "cancel-unsent", "bind-provider", "reconcile", "mark-npd", "case-show"):
        cmd = commands.add_parser(name)
        cmd.add_argument("case")
        if name == "approve":
            cmd.add_argument("--edits", type=int, required=True)
            cmd.add_argument("--originals", type=int, required=True)
            cmd.add_argument("--quality-minor", type=int)
        if name == "bind-provider":
            cmd.add_argument("--invoice", type=int, required=True)
            cmd.add_argument("--request-id", required=True)
            cmd.add_argument("--matched-in-cabinet", action="store_true", required=True)
        if name == "mark-npd":
            cmd.add_argument("--reference", required=True)
            cmd.add_argument("--amount-minor", type=int, required=True)
            cmd.add_argument("--retained-minor", type=int, required=True)
            cmd.add_argument("--replacement")
        if name == "decline":
            cmd.add_argument("--reason", choices=("already_delivered", "ineligible", "resolved_separately"), required=True)
        if name == "cancel-unsent":
            cmd.add_argument("--no-submission-verified", action="store_true", required=True)
        if name == "case-show":
            cmd.add_argument("--include-comment", action="store_true")
    commands.add_parser("send-due")
    a = p.parse_args(argv)
    settings = load_settings()
    if a.command == "send-due" and (not (settings.purchase_support_enabled or settings.legal_v2_enabled)
         or settings.max_poll_observe_only or not settings.purchase_admin_chat_id or not settings.max_owner_user_ids):
        return 2
    if a.command not in ("register-document", "send-due") and not settings.purchase_support_enabled:
        return 2
    db = Database(settings.database_path)
    svc = Sprint39(db)
    if a.command == "register-document":
        svc.register(a.kind, a.version, a.sha256, a.url)
    elif a.command == "case-show":
        import sys
        if a.include_comment and not sys.stdout.isatty():
            return 2
        # Comment is opt-in in a restricted interactive terminal; never in timer output.
        with db.read() as c:
            case = c.execute("""SELECT o.provider_invoice_id,x.kind,x.reason,x.status,x.quoted_minor,
                   x.approved_minor,x.npd_at,CASE WHEN ? THEN x.comment ELSE NULL END comment FROM s39_case x
                   JOIN payment_orders o ON o.id=x.order_id WHERE x.id=?""", (a.include_comment, a.case)).fetchone()
        if not case:
            raise InvalidInputError("Unknown request")
        print(json.dumps(dict(case), ensure_ascii=False))
    elif a.command == "approve":
        print(json.dumps({"approved_minor": svc.approve(a.case, a.edits, a.originals, quality_minor=a.quality_minor),
                          "payment_sent": False}))
    elif a.command == "decline":
        if not svc.review(a.case, False, reason=a.reason):
            return 2
    elif a.command == "bind-provider":
        svc.bind_provider(a.case, a.invoice, a.request_id)
    elif a.command == "cancel-unsent":
        svc.cancel_unsent_hold(a.case)
    elif a.command == "reconcile":
        payment = build_payment_service(settings, db)
        provider = payment.provider
        if (settings.robokassa_mode != "production" or not settings.robokassa_production_approved
            or not provider or not hasattr(provider, "verified_refund_status")
            or settings.robokassa_refund_status_url != "https://services.robokassa.ru/RefundService/Refund/GetState"):
            return 2
        try:
            print(svc.reconcile(a.case, provider.verified_refund_status))
        finally:
            if hasattr(provider, "close"):
                provider.close()
    elif a.command == "mark-npd":
        svc.mark_npd(a.case, a.reference, a.amount_minor, retained=a.retained_minor, replacement=a.replacement)
    elif a.command == "send-due":
        reminders = settings.purchase_support_enabled and settings.grant_terms_enabled
        if reminders:
            schedule_reminders(db, clock())
        transport = MaxApiClient(settings.max_bot_token, settings.max_api_base_url, ca_bundle=settings.max_ca_bundle_path)
        try:
            dispatch(db, transport, settings.purchase_admin_chat_id, enable_purchases=settings.purchase_support_enabled,
                     enable_reminders=reminders, enable_legal=settings.legal_v2_enabled)
        finally:
            transport.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
