"""Staged MAX consent, expiry and order support. This module never sends money."""
from datetime import datetime, time, timedelta, timezone
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from app.domain import InvalidInputError

SAMARA = timezone(timedelta(hours=4))
DOCS = {"offer", "personal_data", "external_ai"}
REFUNDABLE = {"paid", "delivered", "delivery_pending", "partially_refunded"}
ACTIVE = {"new", "review", "held", "sent_to_provider"}
REASONS = {"unused": "Неиспользованные права", "quality": "Качество",
           "missing": "Не получена услуга", "other": "Другое"}


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def clock():
    return datetime.now(timezone.utc)


def civil_expiry(at, days):
    # Day 1 is the local calendar day after payment/credit. Store an exclusive
    # boundary. Any holiday extension is an explicit operator approval, not
    # silently inferred from weekdays (Russian working calendars can vary).
    day = at.astimezone(SAMARA).date() + timedelta(days=days + 1)
    return iso(datetime.combine(day, time.min, tzinfo=SAMARA))


def issue_terms(c, kind, right, category, at):
    c.execute("INSERT INTO s39_right_terms VALUES(?,?,?,?)", (
        kind, right, category, civil_expiry(at, {"welcome": 30, "referral": 90, "purchase": 365}[category])))


def money(minor):
    return f"{minor // 100},{minor % 100:02d} ₽"


def cumulative_value(price, total_units, returned_units):
    """Equal unit weighting, RUB minor units, half-up once on cumulative value."""
    if price <= 0 or not 0 <= returned_units <= total_units or total_units <= 0:
        raise InvalidInputError("Invalid refund quantities")
    return (2 * price * returned_units + total_units) // (2 * total_units)


def increment(price, units, prior_units, units_now, already_paid):
    if not 0 <= already_paid <= price or units_now < 0:
        raise InvalidInputError("Invalid refund history")
    return max(0, cumulative_value(price, units, prior_units + units_now) - already_paid)


def active_doc(c, kind):
    return c.execute("""SELECT d.* FROM s39_active_document a JOIN s39_document d ON d.id=a.document_id
                        WHERE a.kind=? AND d.kind=a.kind""", (kind,)).fetchone()


def current(c, subject, kind):
    latest = c.execute("""SELECT e.action,e.document_id,a.document_id active
        FROM s39_legal_event e JOIN s39_active_document a ON a.kind=e.kind
        WHERE e.subject=? AND e.kind=? ORDER BY e.seq DESC LIMIT 1""", (subject, kind)).fetchone()
    return bool(latest and latest["action"] == "accept" and latest["document_id"] == latest["active"])


def queue(c, key, audience, recipient, ref, body, now):
    c.execute("""INSERT OR IGNORE INTO s39_outbox(key,audience,recipient,ref,body,created_at)
                 VALUES(?,?,?,?,?,?)""", (key, audience, recipient, ref, body, now))


ORDERS = """
 SELECT o.*,l.id lot_id,l.available_credits,l.reserved_credits,l.consumed_credits,l.refunded_credits,
   (SELECT COUNT(*) FROM unlock_entitlements e WHERE e.source_payment_order_id=o.id
       AND e.user_id=o.user_id AND e.status='available') AS orig_available,
   (SELECT COUNT(*) FROM unlock_entitlements e WHERE e.source_payment_order_id=o.id
       AND e.user_id=o.user_id AND e.status='reserved') AS orig_reserved,
   (SELECT COUNT(*) FROM unlock_entitlements e WHERE e.source_payment_order_id=o.id
       AND e.user_id=o.user_id AND e.status='consumed') AS orig_consumed,
   (SELECT COUNT(*) FROM unlock_entitlements e WHERE e.source_payment_order_id=o.id
       AND e.user_id=o.user_id AND e.status='refunded') AS orig_refunded,
   (SELECT COUNT(*) FROM unlock_entitlements e WHERE e.source_payment_order_id=o.id
       AND e.user_id=o.user_id) AS originals_total,
   (SELECT valid_until FROM s39_right_terms t WHERE t.kind='edit' AND t.right_id=l.id) AS until_at,
   EXISTS(SELECT 1 FROM s39_case x WHERE x.order_id=o.id AND x.status IN ('held','sent_to_provider')) AS held,
   (SELECT COALESCE(SUM(x.approved_minor),0) FROM s39_case x WHERE x.order_id=o.id AND
      x.status='refunded' AND x.decision_mode='units') AS unit_refunded_minor,
   (SELECT COALESCE(SUM(x.approved_minor),0) FROM s39_case x WHERE x.order_id=o.id AND
      x.status='refunded') AS tracked_refund_minor,
   u.platform_user_id AS subject
 FROM payment_orders o JOIN users u ON u.id=o.user_id AND u.platform='max'
 LEFT JOIN continuation_pack_grants g ON g.payment_order_id=o.id AND g.user_id=o.user_id
 LEFT JOIN generation_credit_lots l ON l.id=g.credit_lot_id AND l.user_id=o.user_id
 """


def eligible_quote(o):
    if not o["lot_id"] or not o["paid_at"]:
        return None
    total = int(o["generation_credit_quantity"]) + int(o["unlock_entitlement_quantity"])
    unused = int(o["available_credits"]) + int(o["orig_available"])
    # Legacy adjustments don't prove cash/refund provenance; do not make a monetary estimate.
    if o["refunded_amount_minor"] != o["tracked_refund_minor"]:
        return None
    prior = int(o["refunded_credits"]) + int(o["orig_refunded"])
    return min(o["amount_minor"] - o["refunded_amount_minor"],
               increment(o["amount_minor"], total, prior, unused, o["unit_refunded_minor"]))


class Sprint39:
    def __init__(self, database, now=clock):
        self.db, self.now = database, now

    def register(self, kind, version, digest, url):
        parsed = urlsplit(url)
        if (kind not in DOCS or not re.fullmatch(r"[a-zA-Z0-9._-]{1,48}", version)
            or not re.fullmatch(r"[a-f0-9]{64}", digest) or parsed.scheme != "https"
            or parsed.netloc != "ravuna.ru" or not parsed.path.startswith("/legal/archive/")
            or digest not in parsed.path.split("/") or parsed.query or parsed.fragment):
            raise InvalidInputError("Version requires a content-addressed Ravuna URL")
        with self.db.transaction() as c:
            row = c.execute("SELECT * FROM s39_document WHERE kind=? AND version=?", (kind, version)).fetchone()
            if row:
                if row["sha256"] != digest or row["url"] != url:
                    raise InvalidInputError("Document versions are immutable")
                doc = row["id"]
            else:
                doc = uuid4().hex[:16]
                c.execute("INSERT INTO s39_document VALUES(?,?,?,?,?,?)", (doc, kind, version, digest, url, iso(self.now())))
            c.execute("""INSERT INTO s39_active_document VALUES(?,?) ON CONFLICT(kind)
                         DO UPDATE SET document_id=excluded.document_id""", (kind, doc))
        return doc

    def documents(self, subject):
        with self.db.read() as c:
            return [(d, current(c, subject, k)) for k in ("offer", "personal_data", "external_ai")
                    if (d := active_doc(c, k)) is not None]

    def decide(self, subject, doc_id, action, event):
        with self.db.transaction() as c:
            doc = c.execute("SELECT * FROM s39_document WHERE id=?", (doc_id,)).fetchone()
            if (not doc or not active_doc(c, doc["kind"]) or active_doc(c, doc["kind"])["id"] != doc_id
                or action not in {"accept", "decline", "revoke"}
                or (doc["kind"] == "offer" and action == "revoke")):
                raise InvalidInputError("Document action is stale")
            c.execute("""INSERT OR IGNORE INTO s39_legal_event(subject,kind,document_id,action,event_key,at)
                         VALUES(?,?,?,?,?,?)""", (subject, doc["kind"], doc_id, action, event, iso(self.now())))
            if action != "accept":
                c.execute("DELETE FROM s39_photo_ticket WHERE subject=?", (subject,))
                if action == "revoke":
                    queue(c, "legal:" + event, "admin", None, doc["kind"],
                          f"Отзыв согласия «{doc['kind']}». Откройте закрытый журнал обращений.", iso(self.now()))

    def offer_current(self, subject):
        with self.db.read() as c:
            return current(c, subject, "offer")

    @staticmethod
    def _active_photo(c, subject):
        return current(c, subject, "personal_data") and current(c, subject, "external_ai")

    def own_ticket(self, subject, event):
        with self.db.transaction() as c:
            if not self._active_photo(c, subject):
                raise InvalidInputError("Separate consents are required")
            c.execute("""INSERT INTO s39_photo_ticket VALUES(?,?,?) ON CONFLICT(subject)
                         DO UPDATE SET event_key=excluded.event_key,valid_until=excluded.valid_until""",
                      (subject, event, iso(self.now() + timedelta(minutes=10))))

    def consume_ticket(self, subject):
        with self.db.transaction() as c:
            if not self._active_photo(c, subject):
                return None
            row = c.execute("SELECT event_key FROM s39_photo_ticket WHERE subject=? AND valid_until>?",
                            (subject, iso(self.now()))).fetchone()
            c.execute("DELETE FROM s39_photo_ticket WHERE subject=?", (subject,))
            return row[0] if row else None

    def bind_work(self, subject, work, ticket):
        with self.db.transaction() as c:
            if not self._active_photo(c, subject) or not c.execute("""SELECT 1 FROM gallery_items g JOIN users u
                 ON u.id=g.user_id WHERE g.id=? AND u.platform='max' AND u.platform_user_id=?""", (work, subject)).fetchone():
                raise InvalidInputError("Photo authorization is unavailable")
            c.execute("""INSERT OR REPLACE INTO s39_photo_basis VALUES(?,?,'own_photo',?,?)""",
                      (work, subject, ticket, iso(self.now())))

    def may_process(self, subject, work, *, connection=None):
        if connection is not None:
            return self._may_process(connection, subject, work)
        with self.db.read() as c:
            return self._may_process(c, subject, work)

    def _may_process(self, c, subject, work):
        return self._active_photo(c, subject) and bool(c.execute("""SELECT 1 FROM s39_photo_basis b
                JOIN gallery_items g ON g.id=b.work_id JOIN users u ON u.id=g.user_id
                WHERE g.id=? AND g.deleted=0 AND g.purged_at IS NULL AND b.subject=? AND u.platform='max'
                AND u.platform_user_id=? AND b.confirmed_at >= COALESCE((SELECT MAX(at) FROM s39_legal_event
                WHERE subject=? AND kind IN ('personal_data','external_ai') AND action IN ('revoke','decline')),'')""",
                (work, subject, subject, subject)).fetchone())

    def orders(self, subject, page=0):
        with self.db.read() as c:
            return c.execute(ORDERS + """ WHERE subject=? AND o.paid_at IS NOT NULL
                           ORDER BY o.paid_at DESC,o.id DESC LIMIT 6 OFFSET ?""", (subject, page * 5)).fetchall()

    @staticmethod
    def _order(c, subject, token):
        return c.execute(ORDERS + " WHERE subject=? AND o.public_token=? AND o.paid_at IS NOT NULL",
                         (subject, token)).fetchone()

    def order(self, subject, token):
        with self.db.read() as c:
            return self._order(c, subject, token)

    def draft(self, subject, token, kind, reason):
        if kind not in {"refund", "problem"} or reason not in REASONS:
            raise InvalidInputError("Unknown request")
        with self.db.transaction() as c:
            if not self._order(c, subject, token):
                raise InvalidInputError("Order is unavailable")
            c.execute("""INSERT INTO s39_purchase_draft VALUES(?,?,?,?,?) ON CONFLICT(subject)
                         DO UPDATE SET token=excluded.token,kind=excluded.kind,reason=excluded.reason,
                         valid_until=excluded.valid_until""",
                      (subject, token, kind, reason, iso(self.now() + timedelta(minutes=15))))

    def has_draft(self, subject):
        with self.db.read() as c:
            return bool(c.execute("SELECT 1 FROM s39_purchase_draft WHERE subject=?", (subject,)).fetchone())

    def discard_draft(self, subject):
        with self.db.transaction() as c:
            c.execute("DELETE FROM s39_purchase_draft WHERE subject=?", (subject,))

    def file_case(self, subject, event, comment=""):
        now = iso(self.now())
        comment = comment.strip()
        if len(comment) > 400:
            raise InvalidInputError("Limit the comment to 400 characters")
        with self.db.transaction() as c:
            old = c.execute("SELECT id FROM s39_case WHERE event_key=? AND subject=?", (event, subject)).fetchone()
            if old:
                return old[0]
            draft = c.execute("SELECT * FROM s39_purchase_draft WHERE subject=? AND valid_until>?", (subject, now)).fetchone()
            if not draft:
                raise InvalidInputError("Purchase request expired")
            order = self._order(c, subject, draft["token"])
            if not order:
                raise InvalidInputError("Order is unavailable")
            c.execute("DELETE FROM s39_purchase_draft WHERE subject=?", (subject,))
            old = c.execute("""SELECT id FROM s39_case WHERE order_id=? AND kind=?
                               AND status IN ('new','review','held','sent_to_provider')""",
                            (order["id"], draft["kind"])).fetchone()
            if old:
                return old[0]
            ref, quote = uuid4().hex, eligible_quote(order)
            c.execute("""INSERT INTO s39_case(id,order_id,subject,kind,reason,comment,event_key,
                         quoted_minor,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'new',?,?)""",
                      (ref, order["id"], subject, draft["kind"], draft["reason"], comment, event, quote, now, now))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,'filed',?)", (ref, now))
            formatted = money(quote) if quote is not None else "ручная оценка"
            queue(c, "filed:" + ref, "admin", None, ref,
                  f"Заявление Ravuna · заказ №{order['provider_invoice_id']}\n"
                  f"Оплачено: {money(order['amount_minor'])}. Предварительно: {formatted}.\n"
                  f"Причина: {REASONS[draft['reason']]}. Комментарий доступен только в закрытом разборе.", now)
            return ref

    def history(self, subject, token):
        with self.db.read() as c:
            return c.execute("""SELECT x.id,x.kind,x.status,x.created_at,x.approved_minor FROM s39_case x
                JOIN payment_orders o ON o.id=x.order_id WHERE o.public_token=? AND x.subject=?
                ORDER BY x.created_at DESC,x.id DESC LIMIT 20""", (token, subject)).fetchall()

    def review(self, case, accept, *, reason=None):
        explanations = {"already_delivered": "по сверке услуга оказана", "ineligible": "по сверке нет подтверждённого основания",
                        "resolved_separately": "вопрос урегулирован отдельно"}
        if not accept and reason not in explanations:
            raise InvalidInputError("An operator decision requires a reason")
        now = iso(self.now())
        with self.db.transaction() as c:
            row = c.execute("SELECT * FROM s39_case WHERE id=?", (case,)).fetchone()
            if not row or row["status"] not in ("new", "review"):
                return False
            state = "review" if accept else "declined"
            c.execute("UPDATE s39_case SET status=?,updated_at=? WHERE id=?", (state, now, case))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,?,?)",
                      (case, state if accept else f"{state}:{reason}", now))
            queue(c, "decision:" + state + ":" + case, "customer", row["subject"], case,
                  "Заявление принято к рассмотрению." if accept else
                  f"Заявление закрыто без выплаты: {explanations[reason]}. Можно обратиться в поддержку.", now)
            return True

    def approve(self, case, edits, originals, *, quality_minor=None):
        """Manual decision, atomically protect the specific package before external action."""
        now = iso(self.now())
        with self.db.transaction() as c:
            row = c.execute("SELECT * FROM s39_case WHERE id=?", (case,)).fetchone()
            if not row or row["kind"] != "refund" or row["status"] != "review":
                raise InvalidInputError("An open refund review is required")
            o = c.execute(ORDERS + " WHERE o.id=?", (row["order_id"],)).fetchone()
            if (not o or o["provider"] != "robokassa" or o["status"] not in REFUNDABLE or not o["lot_id"]
                or o["held"] or o["reserved_credits"] or o["orig_reserved"]
                or o["originals_total"] != o["unlock_entitlement_quantity"]
                or not 0 <= edits <= o["available_credits"] or not 0 <= originals <= o["orig_available"]):
                raise InvalidInputError("Package is unavailable, reserved or has inconsistent ledgers")
            if c.execute("SELECT 1 FROM refund_intents WHERE order_id=? AND status NOT IN ('failed','cancelled','canceled')",
                         (o["id"],)).fetchone():
                raise InvalidInputError("Existing legacy refund requires reconciliation")
            if c.execute("SELECT 1 FROM s39_case WHERE order_id=? AND status='refunded' AND npd_at IS NULL",
                         (o["id"],)).fetchone():
                raise InvalidInputError("The previous refund still needs fiscal reconciliation")
            prev = c.execute("""SELECT COALESCE(SUM(edits),0) e,COALESCE(SUM(originals),0) o,
                   COALESCE(SUM(approved_minor),0) paid FROM s39_case WHERE order_id=? AND status='refunded'""",
                             (o["id"],)).fetchone()
            if (prev["e"] != o["refunded_credits"] or prev["o"] != o["orig_refunded"]
                or prev["paid"] != o["refunded_amount_minor"]):
                raise InvalidInputError("Refund provenance requires review")
            remaining_cash = o["amount_minor"] - prev["paid"]
            if quality_minor is not None and (row["reason"] not in ("quality", "missing") or
                  not 0 < quality_minor <= remaining_cash or edits or originals):
                raise InvalidInputError("Quality adjustments require a quality claim and no removal of unused units")
            amount = quality_minor if quality_minor is not None else min(remaining_cash, increment(
                o["amount_minor"], o["generation_credit_quantity"] + o["unlock_entitlement_quantity"],
                prev["e"] + prev["o"], edits + originals, o["unit_refunded_minor"]))
            if amount <= 0:
                raise InvalidInputError("No unused units selected; quality claims need individual review")
            if amount == remaining_cash and (edits != o["available_credits"] or originals != o["orig_available"]):
                raise InvalidInputError("A full cash refund with remaining rights requires a separate legal decision")
            c.execute("""UPDATE s39_case SET edits=?,originals=?,approved_minor=?,decision_mode=?,status='held',updated_at=?
                         WHERE id=?""", (edits, originals, amount, "quality" if quality_minor is not None else "units", now, case))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,'held',?)", (case, now))
            return amount

    def bind_provider(self, case, invoice, provider_id):
        """Operator explicitly matches this invoice and refund ID in the provider cabinet."""
        try:
            provider_id = str(UUID(provider_id))
        except ValueError as exc:
            raise InvalidInputError("Refund ID is invalid") from exc
        now = iso(self.now())
        with self.db.transaction() as c:
            row = c.execute("""SELECT x.*,o.provider_invoice_id FROM s39_case x JOIN payment_orders o
                 ON o.id=x.order_id WHERE x.id=?""", (case,)).fetchone()
            if not row or row["provider_invoice_id"] != invoice:
                raise InvalidInputError("Invoice does not match the held case")
            if row["status"] == "sent_to_provider" and row["provider_id"] == provider_id:
                return
            if row["status"] != "held" or c.execute("""SELECT 1 FROM refund_intents
                WHERE lower(provider_request_id)=? UNION ALL
                SELECT 1 FROM s39_case WHERE provider_id=?""", (provider_id, provider_id)).fetchone():
                raise InvalidInputError("Cannot bind this provider request")
            c.execute("UPDATE s39_case SET provider_id=?,status='sent_to_provider',updated_at=? WHERE id=?",
                      (provider_id, now, case))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,'provider_linked',?)", (case, now))

    def cancel_unsent_hold(self, case):
        """Only after an operator has verified no submission in the provider cabinet."""
        now = iso(self.now())
        with self.db.transaction() as c:
            row = c.execute("SELECT status,provider_id,subject FROM s39_case WHERE id=?", (case,)).fetchone()
            if not row or row["status"] != "held" or row["provider_id"] is not None:
                raise InvalidInputError("A linked or ambiguous refund must be reconciled with the provider")
            c.execute("""UPDATE s39_case SET status='declined',updated_at=? WHERE id=?""", (now, case))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,'confirmed_not_submitted',?)", (case, now))
            queue(c, "decision:not-submitted:" + case, "customer", row["subject"], case,
                  "Возврат не проводился. Удержание снято; права по этому пакету не списаны.", now)

    def reconcile(self, case, fetch_status):
        with self.db.read() as c:
            row = c.execute("SELECT * FROM s39_case WHERE id=?", (case,)).fetchone()
        if not row or row["status"] not in ("sent_to_provider", "refunded", "provider_failed"):
            raise InvalidInputError("Provider request is not linked")
        if row["status"] != "sent_to_provider":
            return row["status"]
        (request_id, label, amount) = fetch_status(row["provider_id"])
        if request_id != row["provider_id"] or label not in {"finished", "canceled", "processing"}:
            raise InvalidInputError("Provider response requires manual reconciliation")
        if label == "processing":
            return "sent_to_provider"
        if amount != row["approved_minor"]:
            raise InvalidInputError("Provider amount does not match the manual decision")
        now = iso(self.now())
        with self.db.transaction() as c:
            fresh = c.execute("SELECT * FROM s39_case WHERE id=?", (case,)).fetchone()
            if fresh["status"] != "sent_to_provider":
                return fresh["status"]
            if fresh["provider_id"] != request_id:
                raise InvalidInputError("Refund link changed")
            state = "provider_failed" if label == "canceled" else "refunded"
            if state == "refunded":
                self._apply_confirmed(c, fresh, amount, now)
            c.execute("UPDATE s39_case SET status=?,updated_at=? WHERE id=?", (state, now, case))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,?,?)", (case, state, now))
            queue(c, "decision:" + state + ":" + case, "customer", fresh["subject"], case,
                  f"Платёжный сервис подтвердил возврат {money(amount)}. Документ НПД будет проверен отдельно."
                  if state == "refunded" else "Платёжный сервис отменил возврат. Права не списаны.", now)
            if state == "refunded":
                queue(c, "npd:" + case, "admin", None, case,
                      "Возврат подтверждён. Сверьте чек НПД в действующем фискальном контуре.", now)
            return state

    @staticmethod
    def _apply_confirmed(c, row, amount, now):
        order = c.execute(ORDERS + " WHERE o.id=?", (row["order_id"],)).fetchone()
        e, orig = row["edits"], row["originals"]
        if (not order or not order["lot_id"] or not order["held"] or order["reserved_credits"] or order["orig_reserved"]
            or e > order["available_credits"] or orig > order["orig_available"]
            or order["refunded_amount_minor"] + amount > order["amount_minor"]):
            raise InvalidInputError("Protected package was modified; reconcile manually")
        user = order["user_id"]
        if e:
            c.execute("""UPDATE generation_credit_lots SET available_credits=available_credits-?,
                        refunded_credits=refunded_credits+?,status=CASE WHEN available_credits=?
                        THEN 'exhausted' ELSE 'active' END,updated_at=? WHERE id=?""",
                      (e, e, e, now, order["lot_id"]))
            changed = c.execute("""UPDATE user_credit_accounts SET available_generation_credits=available_generation_credits-?,
                      total_generation_credits_refunded=total_generation_credits_refunded+?,version=version+1,updated_at=?
                      WHERE user_id=? AND available_generation_credits>=?""", (e, e, now, user, e)).rowcount
            if changed != 1:
                raise InvalidInputError("Protected package account no longer balances")
            c.execute("""INSERT INTO credit_ledger(user_id,delta,event_type,reference_type,reference_id,
                idempotency_key,balance_after,reserved_after,created_at)
                SELECT user_id,?,'continuation_pack_refunded','payment_order',?,?,
                available_generation_credits,reserved_generation_credits,? FROM user_credit_accounts WHERE user_id=?""",
                      (-e, order["id"], "s39-refund:" + row["id"], now, user))
        if orig:
            changed = c.execute("""UPDATE unlock_entitlements SET status='refunded',updated_at=? WHERE id IN
                 (SELECT id FROM unlock_entitlements WHERE source_payment_order_id=? AND user_id=?
                  AND status='available' ORDER BY created_at,id LIMIT ?)""", (now, order["id"], user, orig)).rowcount
            if changed != orig:
                raise InvalidInputError("Protected originals no longer balance")
        paid = order["refunded_amount_minor"] + amount
        c.execute("UPDATE payment_orders SET refunded_amount_minor=?,status=?,updated_at=? WHERE id=?",
                  (paid, "refunded" if paid == order["amount_minor"] else "partially_refunded", now, order["id"]))
        if paid == order["amount_minor"]:
            c.execute("UPDATE continuation_pack_grants SET status='refunded',updated_at=? WHERE payment_order_id=?",
                      (now, order["id"]))
            c.execute("UPDATE generation_credit_lots SET status='refunded',updated_at=? WHERE id=?", (now, order["lot_id"]))
        # Never fabricate a fiscal receipt; the separately verified reference is recorded by mark_npd().
        c.execute("""INSERT INTO payment_audit(order_id,event_type,from_status,to_status,reason,actor_type,created_at)
                     VALUES(?,'s39_refund_confirmed',?,?,?,'provider',?)""",
                  (order["id"], order["status"], "refunded" if paid == order["amount_minor"] else "partially_refunded",
                   row["id"], now))

    def mark_npd(self, case, reference, amount, *, retained, replacement=None):
        pattern = r"[a-zA-Z0-9._:-]{4,80}"
        if (not re.fullmatch(pattern, reference) or (replacement is not None and
            (not re.fullmatch(pattern, replacement) or replacement == reference))):
            raise InvalidInputError("The fiscal reference has an invalid format")
        now = iso(self.now())
        with self.db.transaction() as c:
            row = c.execute("""SELECT x.*,o.amount_minor-o.refunded_amount_minor retained
                FROM s39_case x JOIN payment_orders o ON o.id=x.order_id WHERE x.id=?""", (case,)).fetchone()
            if not row or row["status"] != "refunded" or amount != row["approved_minor"] or retained != row["retained"]:
                raise InvalidInputError("Fiscal correction must match the confirmed refund")
            if bool(retained) != bool(replacement):
                raise InvalidInputError("A corrected receipt reference is required for retained income only")
            if row["npd_ref"] == reference and row["npd_replacement_ref"] == replacement:
                return
            if row["npd_ref"] or c.execute("SELECT 1 FROM s39_case WHERE npd_ref=?", (reference,)).fetchone():
                raise InvalidInputError("Fiscal evidence already linked")
            c.execute("UPDATE s39_case SET npd_ref=?,npd_replacement_ref=?,npd_at=? WHERE id=?",
                      (reference, replacement, now, case))
            c.execute("INSERT INTO s39_case_event(case_id,action,at) VALUES(?,'npd_verified',?)", (case, now))
            queue(c, "npd:client:" + case, "customer", row["subject"], case,
                  "Фискальный документ по возврату проверен. Получить копию можно через поддержку.", now)
