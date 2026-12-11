"""Fail-closed, owner-pilot policy for sending real photos to Gemini."""

import hashlib
import json
import re
from datetime import datetime

from app.pd_consent import OFFER_REVISION, load_consent


REAL_TERMS_VERSION = "video-real-v1"
SUBJECTS = {
    "self_adult": "Моё фото, я совершеннолетний",
    "other_adults": "На фото есть другие взрослые",
    "guardian": "На фото ребёнок, я его законный представитель",
}
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_FIELDS = ("revision", "offer_revision", "offer_notice", "recipient", "countries", "processing_notice",
           "transfer_notice", "withdrawal_contact")


def pilot_owner(settings):
    if settings.app_env == "production":
        owner = settings.video_production_owner_user_id
        return owner if owner in settings.max_owner_user_ids else None
    owners = settings.max_owner_user_ids
    return owners[0] if len(owners) == 1 else None


def load_policy(settings):
    """The operator pins a reviewed private policy, not a customer's claim."""
    expected = settings.video_real_photo_policy_sha256
    if not _HEX.fullmatch(expected) or not pilot_owner(settings):
        return None
    path = settings.data_dir / "video-transfer-policy.json"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        with path.open("rb") as source:
            raw = source.read(8193)
        if len(raw) > 8192 or hashlib.sha256(raw).hexdigest() != expected:
            return None
        policy = json.loads(raw)
        fields = _FIELDS if not (settings.app_env == "production" or settings.pd_consent_policy_sha256) else (
            "revision", "offer_revision", "offer_notice", "recipient", "countries", "withdrawal_contact")
        if not isinstance(policy, dict) or any(
            not isinstance(policy.get(key), str) or not 1 <= len(policy[key].strip()) <= 1400
            for key in fields
        ):
            return None
        if sum(len(policy.get(key, "")) for key in ("recipient", "countries", "transfer_notice", "withdrawal_contact")
               if isinstance(policy.get(key, ""), str)) > 2500:
            return None
        if settings.app_env == "production" and (
            policy.get("live_pilot_approved") is not True
            or policy["offer_revision"] != OFFER_REVISION
            or not isinstance(policy.get("approval_reference"), str)
            or not policy["approval_reference"].strip()
        ):
            return None
        subjects = policy.get("subjects")
        reviewed = policy.get("reviewed_sources", {})
        if (not isinstance(subjects, list) or not subjects or
            any(not isinstance(subject, str) or subject not in SUBJECTS for subject in subjects) or
            not isinstance(reviewed, dict) or any(
                not _HEX.fullmatch(digest) or subject not in subjects
                for digest, subject in reviewed.items()
            )
        ):
            return None
        return {**policy, "sha256": expected}
    except (OSError, ValueError):
        return None


def permits(settings, proof, digest=None):
    if not isinstance(proof, dict):
        return False
    policy = load_policy(settings)
    if (not policy or proof.get("policy_sha256") != policy["sha256"]
            or proof.get("revision") != policy["revision"] or proof.get("offer_revision") != policy["offer_revision"]
            or proof.get("subject") not in policy["subjects"]):
        return False
    unified = settings.app_env == "production" or bool(settings.pd_consent_policy_sha256)
    if unified:
        consent = load_consent(settings)
        if (not consent or "gemini_video" not in consent["scopes"]
                or type(proof.get("pd_acceptance_id")) is not int or proof["pd_acceptance_id"] <= 0):
            return False
    if "source_basis" in proof:
        # A reviewed exact file is evidence; the absence of a subject answer is not.
        return (unified and proof["source_basis"] == "reviewed_source" and digest is not None
                and policy.get("reviewed_sources", {}).get(digest) == proof["subject"])
    fields = ("buyer_adult_at", "rights_at") if unified else (
        "buyer_adult_at", "rights_at", "processing_at", "transfer_at", "offer_at")
    try:
        times = [datetime.fromisoformat(proof[name]) for name in fields]
        if any(t.tzinfo is None for t in times) or times != sorted(times):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    subject = proof["subject"]
    return (digest is None or subject == "self_adult"
            or policy.get("reviewed_sources", {}).get(digest) == subject)
