"""Bounded full recovery points, with an append-only publication journal.

Exactly one designated writer may operate this bucket. The remote catalog is
an interruption journal as well as the publication record. Existing published
points are never discovered by prefix or inferred from an object listing.
"""
from datetime import datetime
import re

from app.backup import BackupError
from app.recovery_retention import NAME, artifact


QUOTA = 10_000_000_000
OBJECT_CAP = 5_000_000_000  # maximum size of one of the two full recovery points
RESERVE = 1_048_576
PUBLICATION_QUOTA = 20_000_000_000
PUBLICATION_CAP = (PUBLICATION_QUOTA - RESERVE) // 3
READBACK = "ravuna-recovery-20000101T000000000000Z.tar.gz.enc"
SHA = re.compile(r"[a-f0-9]{64}\Z")


def _check_point(point):
    if (not isinstance(point, dict) or set(point) != {"sha256", "size", "name", "verified_at"}
            or not SHA.fullmatch(point["sha256"] or "")
            or type(point["size"]) is not int or not 0 < point["size"] <= PUBLICATION_CAP
            or (point["name"] is not None and not NAME.fullmatch(point["name"]))
            or datetime.fromisoformat(point["verified_at"]).utcoffset() is None):
        raise BackupError("Invalid quota recovery point")


def quota_catalog(catalog):
    if (not isinstance(catalog, dict) or set(catalog) - {"pending_day"} != {"points", "retiring", "pending", "scheduled_day"}
            or not isinstance(points := catalog["points"], list) or not 1 <= len(points) <= 2
            or ("pending_day" in catalog and (len(points) != 2 or not catalog["pending"]))
            or (catalog["retiring"] is not None and catalog["pending"] is not None)):
        raise BackupError("Invalid or unseeded quota recovery catalog")
    if catalog["scheduled_day"] is not None:
        datetime.strptime(catalog["scheduled_day"], "%Y-%m-%d")
    if catalog.get("pending_day") is not None:
        datetime.strptime(catalog["pending_day"], "%Y-%m-%d")
    seen = set()
    for point in [*points, *filter(None, (catalog["retiring"], catalog["pending"]))]:
        _check_point(point)
        if point["sha256"] in seen:
            raise BackupError("Duplicate quota recovery identity")
        seen.add(point["sha256"])
    if catalog["pending"] is not None and catalog["pending"]["name"] is None:
        raise BackupError("Only canonical candidates may be pending")
    return points


def object_key(point):
    _check_point(point)
    prefix = "ravuna-migration-proof/" if point["name"] is None else "ravuna/quota/"
    return prefix + point["sha256"] + ".enc"


def _readback(store, point, path):
    path.parent.mkdir(exist_ok=True)
    store.download(point, path)
    read = artifact(path)
    if (read["sha256"], read["size_bytes"]) != (point["sha256"], point["size"]):
        raise BackupError("Quota recovery point failed full readback")
    path.unlink()


class RecoveryCapacityHold(BackupError):
    """No safe three-point publication/retirement path has been enabled."""


def rotate(store, work, create_archive, verify_local, verify_remote, now, scheduled_day=None,
           *, allow_reduced_redundancy=False):
    """Commit a candidate only after local restore and independent readback.

    With one confirmed point left, any failure preserves it. A pending object
    that exists but does not verify is never published or deleted automatically.
    """
    catalog, etag = store.get_catalog(work)
    points = quota_catalog(catalog)
    if "pending_day" in catalog or (len(points) == 2 and (catalog["retiring"] or catalog["pending"])):
        raise BackupError("Publish-first transaction cannot use the legacy rotation")
    if not etag:
        raise BackupError("Quota recovery requires explicitly seeded catalog and CAS")
    if any(not store.find(p) for p in points):
        raise BackupError("Published quota recovery point is missing")
    store.prepare_uploads(catalog)
    if not allow_reduced_redundancy and (len(points) == 2 or
            (catalog["retiring"] is not None and store.find(catalog["retiring"]) is not None)):
        # The bounded format has no publish-before-retire transition. Do not
        # lower two surviving verified points to one to make room for a PUT.
        # Permit non-destructive repair when a journaled retirement is already
        # physically absent; the delete branch below stays unreachable.
        raise RecoveryCapacityHold("Preserved verified points; safe replacement capacity is required")

    def commit(**fields):
        nonlocal catalog, etag, points
        new = {**catalog, **fields}
        quota_catalog(new)
        etag = store.put_catalog(new, etag, work)
        if not etag:
            raise BackupError("Quota catalog write could not be confirmed")
        catalog, points = new, new["points"]

    def finish_pending(day):
        pending = catalog["pending"]
        dest = work / "readback" / pending["name"]
        dest.parent.mkdir(exist_ok=True)
        store.download(pending, dest)
        verify_remote(dest, pending["sha256"])
        if artifact(dest)["sha256"] != pending["sha256"]:
            raise BackupError("Pending ciphertext hash mismatch")
        fresh = {**pending, "verified_at": now().isoformat()}
        commit(points=[fresh, *points[:1]], pending=None,
               scheduled_day=day or catalog["scheduled_day"])
        return {"verified_points": len(points), "scheduled_day": day}

    # A prior process may have uploaded but died before the independent restore.
    prior = catalog["pending"]
    if prior and store.find(prior):
        return finish_pending(None)  # Retry is not a new scheduled snapshot.
    archive = create_archive()
    initial = artifact(archive)
    candidate = {"sha256": initial["sha256"], "size": initial["size_bytes"],
                 "name": archive.name, "verified_at": now().isoformat()}
    _check_point(candidate)
    if candidate["size"] > OBJECT_CAP:
        raise BackupError("Candidate exceeds legacy archive limit")
    if any(p["sha256"] == candidate["sha256"] for p in points):
        raise BackupError("Candidate is already published")
    verify_local(archive, candidate["sha256"])
    if prior:
        commit(pending=None)  # No object exists; discard only the journal entry.

    # Two full points are the steady state. Retirement is journalled before
    # deletion; a retry can safely finish an interrupted retirement.
    oldest = catalog["retiring"] or (points[-1] if len(points) == 2 else None)
    if any(not store.find(p) for p in points):
        raise BackupError("Published quota recovery point is missing")
    stored_bytes = store.usage()
    oldest_present = oldest is not None and store.find(oldest) is not None
    if not allow_reduced_redundancy and oldest_present:
        raise RecoveryCapacityHold("Preserved retiring object; no DELETE is permitted")
    removed_bytes = oldest["size"] if oldest_present else 0
    if stored_bytes - removed_bytes + candidate["size"] + RESERVE > QUOTA:
        raise BackupError("Two full recovery points cannot fit within the quota")
    if oldest:
        _readback(store, points[0], work / "anchor" / READBACK)
        if catalog["retiring"] is None:
            commit(points=points[:1], retiring=oldest)
        if allow_reduced_redundancy:
            store.discard_if_match(oldest)
        commit(retiring=None)
    if store.usage() + candidate["size"] + RESERVE > QUOTA:
        raise BackupError("Quota changed during recovery; retained point preserved")
    commit(pending=candidate)
    store.upload(candidate, archive)
    return finish_pending(scheduled_day)


def publish_then_retire(store, work, create_archive, verify_local, verify_remote, now,
                        scheduled_day=None, *, checkpoints=None):
    """Never retire first, even after a crash, upload failure or quota error.

    The existing process lock and immutable content keys are mandatory. The
    Reader must observe the CAS publication of BOTH survivors before DELETE.
    """
    catalog, seq = store.get_catalog(work)
    points = quota_catalog(catalog)
    if not seq or len(points) != 2:
        raise BackupError("Publish-first requires two confirmed starting points")

    def survivors():
        if any(not store.find(p) for p in points):
            raise BackupError("A published recovery point is missing")

    def commit(**fields):
        nonlocal catalog, seq, points
        new = {**catalog, **fields}
        if new["pending"] is None:
            new.pop("pending_day", None)
        quota_catalog(new)
        written = store.put_catalog(new, seq, work)
        if not written or store.get_catalog(work) != (new, written):
            raise BackupError("Reader did not confirm journal publication")
        catalog, seq, points = new, written, new["points"]

    def retire():
        target = catalog["retiring"]
        if target:
            survivors()
            if store.find(target) is not None:
                store.discard_if_match(target)
            if store.find(target) is not None:
                raise BackupError("Retired archive remains; keep journal for next slot")
            commit(retiring=None)

    survivors()
    store.prepare_uploads(catalog)
    if checkpoints:
        checkpoints.cleanup(catalog["pending"])
    if catalog["retiring"]:
        retire()
        if not scheduled_day or catalog["scheduled_day"] == scheduled_day:
            return {"verified_points": 2, "scheduled_day": scheduled_day}

    pending = catalog["pending"]
    if pending and "pending_day" not in catalog:
        raise BackupError("Unrecognized pending publication")
    if pending is None or store.find(pending) is None:
        archive = checkpoints.source(pending) if checkpoints and pending else None
        if archive is None:
            archive = create_archive()
            info = artifact(archive)
            pending = {"name": archive.name, "sha256": info["sha256"], "size": info["size_bytes"],
                       "verified_at": now().isoformat()}
            _check_point(pending)
            if any(p["sha256"] == pending["sha256"] for p in points) or store.find(pending):
                raise BackupError("Candidate is not a new archive")
            if store.usage() + pending["size"] + RESERVE > PUBLICATION_QUOTA:
                raise RecoveryCapacityHold("Not enough space for a third archive; both copies preserved")
            verify_local(archive, pending["sha256"])
            if checkpoints:
                archive = checkpoints.preserve(pending, archive)
            commit(pending=pending, pending_day=scheduled_day)
        store.upload(pending, archive)

    dest = work / "readback" / pending["name"]
    dest.parent.mkdir(exist_ok=True)
    store.download(pending, dest)
    if dest.stat().st_size != pending["size"]:
        raise BackupError("Independent readback size mismatch")
    # Production callback checks the full ciphertext digest BEFORE decrypting,
    # restores SQLite + media, validates the manifest, FKs and financial ledger.
    verify_remote(dest, pending["sha256"])
    if artifact(dest)["sha256"] != pending["sha256"]:
        raise BackupError("Independent readback digest mismatch")
    day = catalog["pending_day"]
    survivors()
    fresh = {**pending, "verified_at": now().isoformat()}
    commit(points=[fresh, points[0]], retiring=points[1], pending=None,
           scheduled_day=day or catalog["scheduled_day"])
    retire()
    if checkpoints:
        checkpoints.cleanup()
    return {"verified_points": 2, "scheduled_day": day if day == scheduled_day else None}
