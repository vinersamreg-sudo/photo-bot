"""One separately accepted, versioned consent for declared processing scopes."""

import hashlib
import json
import re

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_REVISION = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")
_SCOPE = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
OFFER_REVISION = "1.5"
_OFFER_TYPE = "ravuna-unified-offer"
OFFER_URL = "https://ravuna.ru/legal/offer.html"
_SCHEMA = """CREATE TABLE IF NOT EXISTS pd_consent_events (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, policy_sha256 TEXT NOT NULL,
    revision TEXT NOT NULL, occurred_at TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('accepted','revoked')))"""


def _valid_geography(recipient):
    # Manifests predating explicit geography used a country list.
    mode = recipient.get("geography", "countries")
    if mode == "global":
        return "countries" not in recipient
    countries = recipient.get("countries")
    return (mode == "countries" and isinstance(countries, list) and bool(countries)
            and all(isinstance(country, str) and re.fullmatch(r"[A-Z]{2}", country)
                    for country in countries))


def parse_consent_manifest(raw):
    """Validate only the document manifest format, not permission to transfer."""
    if len(raw) > 8192:
        return None
    try:
        policy = json.loads(raw)
        revision = policy["revision"]
        if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
            return None
        scopes = policy["scopes"]
        if not isinstance(scopes, dict) or not scopes:
            return None
        for key, recipient in scopes.items():
            if (not _SCOPE.fullmatch(key) or not isinstance(recipient, dict)
                    or not isinstance(recipient.get("name"), str) or not recipient["name"].strip()
                    or not _valid_geography(recipient)):
                return None
        if set(policy) != {"revision", "scopes", "document_sha256"} or not _DIGEST.fullmatch(policy["document_sha256"]):
            return None
        return policy
    except (ValueError, TypeError, KeyError):
        return None


def load_consent(settings):
    """Load the manifest selected by the existing runtime pin."""
    expected = settings.pd_consent_policy_sha256
    if not _DIGEST.fullmatch(expected):
        return None
    path = settings.data_dir / "pd-consent-policy.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(8193)
    except OSError:
        return None
    if hashlib.sha256(raw).hexdigest() != expected or not (policy := parse_consent_manifest(raw)):
        return None
    return {**policy, "sha256": expected,
            "url": f"https://ravuna.ru/legal/personal-data-{policy['revision']}.html"}


def document_choices(database, actor, policy, scope, prefix):
    from app.max_adapter import Button

    with database.read() as connection:
        offer = offer_accepted(connection, actor)
        consent = accepted(connection, actor, policy, scope)
    text = "Перед началом подтвердите два документа Ravuna."
    choices = (Button("Прочитать оферту", OFFER_URL), Button("Прочитать согласие", policy["url"]),
               Button("Политика ПДн", "https://ravuna.ru/legal/privacy.html"))
    if not offer:
        choices += (Button("☐ Принимаю условия публичной оферты", prefix + "offer:" + OFFER_REVISION),)
    else:
        text += "\n✓ Оферта принята"
    if not consent:
        choices += (Button("☐ Даю согласие на обработку ПДн", prefix + "consent:" + policy["sha256"]),)
    else:
        text += "\n✓ Согласие на обработку ПДн принято"
    return text, choices


def offer_accepted(connection, actor):
    return bool(connection.execute("""SELECT 1 FROM max_legal_acceptances
        WHERE platform_user_id=? AND document_type=? AND document_version=?""",
        (actor, _OFFER_TYPE, OFFER_REVISION)).fetchone())


def accept_offer(database, actor, revision, now):
    if actor and revision == OFFER_REVISION:
        with database.transaction() as connection:
            stamp = now.isoformat()
            connection.execute("""INSERT OR IGNORE INTO max_legal_documents
                (document_type,version,required,draft,active,created_at) VALUES (?,?,0,0,1,?)""",
                (_OFFER_TYPE, revision, stamp))
            connection.execute("""INSERT OR IGNORE INTO max_legal_acceptances
                (platform_user_id,document_type,document_version,accepted_at) VALUES (?,?,?,?)""",
                (actor, _OFFER_TYPE, revision, stamp))
        return True
    return False


def accept_document(database, actor, policy, action, now):
    kind, _, stamp = action.partition(":")
    if not policy:
        return False
    if kind == "offer":
        return accept_offer(database, actor, stamp, now)
    return kind == "consent" and record(database, actor, policy, stamp, now)


def photo_scope(settings):
    return ("gemini" if settings.image_provider == "nanobanana" else settings.image_provider) + "_photo"


def latest(connection, actor):
    if not actor or not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pd_consent_events'"
    ).fetchone():
        return None
    return connection.execute("""SELECT id, policy_sha256, revision, action FROM pd_consent_events
        WHERE actor=? ORDER BY id DESC LIMIT 1""", (actor,)).fetchone()


def photo_requires_consent(connection, settings, actor):
    return bool(settings.pd_photo_rollout or latest(connection, actor))


def video_consent(settings):
    policy = load_consent(settings)
    if policy and {"gemini_video", photo_scope(settings)} <= policy["scopes"].keys():
        return policy
    return None


def accepted(connection, actor, policy, scope):
    if not policy or scope not in policy["scopes"]:
        return None
    row = latest(connection, actor)
    return (row[0] if row and row[1] == policy["sha256"] and row[2] == policy["revision"]
            and row[3] == "accepted" else None)


def record(database, actor, policy, stamp, now):
    if not actor or not policy or stamp != policy["sha256"]:
        return False
    with database.transaction() as connection:
        connection.execute(_SCHEMA)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_pd_consent_actor ON pd_consent_events(actor,id)")
        row = latest(connection, actor)
        if not row or tuple(row[1:]) != (stamp, policy["revision"], "accepted"):
            connection.execute("INSERT INTO pd_consent_events(actor,policy_sha256,revision,occurred_at,action) "
                               "VALUES (?,?,?,?,'accepted')", (actor, stamp, policy["revision"], now.isoformat()))
    return True


def revoke(database, actor, now):
    with database.transaction() as connection:
        row = latest(connection, actor)
        if row and row[3] == "accepted":
            connection.execute("INSERT INTO pd_consent_events(actor,policy_sha256,revision,occurred_at,action) "
                               "VALUES (?,?,?,?,'revoked')", (actor, row[1], row[2], now.isoformat()))
