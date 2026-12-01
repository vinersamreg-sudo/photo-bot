DDL = """
CREATE TABLE IF NOT EXISTS s39_document (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, version TEXT NOT NULL, sha256 TEXT NOT NULL,
 url TEXT NOT NULL, registered_at TEXT NOT NULL, UNIQUE(kind,version)
);
CREATE TABLE IF NOT EXISTS s39_active_document (
 kind TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES s39_document(id)
);
CREATE TABLE IF NOT EXISTS s39_legal_event (
 seq INTEGER PRIMARY KEY, subject TEXT NOT NULL, kind TEXT NOT NULL, document_id TEXT NOT NULL
 REFERENCES s39_document(id), action TEXT NOT NULL CHECK(action IN ('accept','decline','revoke')),
 event_key TEXT NOT NULL UNIQUE, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS s39_legal_lookup ON s39_legal_event(subject,kind,seq DESC);
CREATE TABLE IF NOT EXISTS s39_photo_ticket (
 subject TEXT PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, valid_until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS s39_photo_basis (
 work_id TEXT PRIMARY KEY REFERENCES gallery_items(id), subject TEXT NOT NULL,
 basis TEXT NOT NULL CHECK(basis='own_photo'), event_key TEXT NOT NULL, confirmed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS s39_checkout_terms (
 order_id TEXT PRIMARY KEY REFERENCES payment_orders(id), document_id TEXT NOT NULL REFERENCES s39_document(id),
 days INTEGER NOT NULL CHECK(days IN (0,365))
);
CREATE TABLE IF NOT EXISTS s39_right_terms (
 kind TEXT NOT NULL CHECK(kind IN ('edit','original')), right_id TEXT NOT NULL,
 category TEXT NOT NULL CHECK(category IN ('welcome','referral','purchase')),
 valid_until TEXT NOT NULL, PRIMARY KEY(kind,right_id)
);
CREATE TABLE IF NOT EXISTS s39_purchase_draft (
 subject TEXT PRIMARY KEY, token TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL,
 valid_until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS s39_case (
 id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES payment_orders(id), subject TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('refund','problem')), reason TEXT NOT NULL, comment TEXT NOT NULL,
 event_key TEXT NOT NULL UNIQUE, quoted_minor INTEGER, status TEXT NOT NULL
 CHECK(status IN ('new','review','held','sent_to_provider','declined','provider_failed','refunded')),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, edits INTEGER, originals INTEGER,
 approved_minor INTEGER, decision_mode TEXT NOT NULL DEFAULT 'units' CHECK(decision_mode IN ('units','quality')),
 provider_id TEXT UNIQUE, npd_at TEXT, npd_ref TEXT, npd_replacement_ref TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS s39_active_case ON s39_case(order_id,kind)
 WHERE status IN ('new','review','held','sent_to_provider');
CREATE TABLE IF NOT EXISTS s39_case_event (
 seq INTEGER PRIMARY KEY, case_id TEXT NOT NULL REFERENCES s39_case(id),
 action TEXT NOT NULL, at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS s39_outbox (
 key TEXT PRIMARY KEY, audience TEXT NOT NULL, recipient TEXT, ref TEXT NOT NULL, body TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','claimed','sent','needs_review','skipped')),
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS s39_destroy_event (
 operation_id TEXT PRIMARY KEY, work_id TEXT NOT NULL, occurred_at TEXT NOT NULL, reason TEXT NOT NULL,
 ispdn TEXT NOT NULL, category TEXT NOT NULL, subject_ref TEXT NOT NULL, evidence_ref TEXT NOT NULL
);
"""
