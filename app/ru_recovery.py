"""RU recovery and offline migration, separate from the deployed backup workflow."""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from app.backup import BackupError, BackupManager
from app.database import CURRENT_SCHEMA_VERSION, ReadOnlyDatabase
from app.max_transport import SingleInstanceLock, MaxTransportError
from app.ru_backup_status import Attempt, CAPACITY_S3_STAGES, failure_diagnostics
from app.payment_admin import payment_reconciliation_summary
from app.recovery_retention import artifact
from app.ru_quota_rotation import (OBJECT_CAP, PUBLICATION_CAP, PUBLICATION_QUOTA, QUOTA, READBACK,
                                   object_key, publish_then_retire, quota_catalog, rotate)
from app.ru_resumable import ResumableTransfer

SAMARA = timezone(timedelta(hours=4))
SLOTS = ("a", "b", "c")
MIN_FREE = 16 * 1024**3
QUOTA_READ_CHUNK = 8 * 1024**2
QUOTA_UPLOAD_PART = 32 * 1024**2
CAP = 8 * 1024**3
DB_REL = "data/photo_bot.sqlite3"
S3_RETRYABLE_UPLOAD_FAILURES = frozenset({
    "connect_timeout", "read_timeout", "request_timeout", "process_timeout",
    "connection_closed", "connection_reset", "rate_limited", "upstream_5xx", "unclassified",
})
S3_AMBIGUOUS_DELETE_FAILURES = frozenset({
    "read_timeout", "request_timeout", "process_timeout", "connection_closed",
    "connection_reset", "upstream_5xx",
})
WATCHDOG_RANGE_TRANSIENT = frozenset({
    "connection_reset", "connection_closed", "read_timeout", "connect_timeout",
    "request_timeout", "process_timeout",
})


class S3RequestError(BackupError):
    def __init__(self, reason, *, http_status=None, s3_code=None):
        super().__init__("Independent S3 operation failed")
        self.reason = reason
        self.http_status, self.s3_code = http_status, s3_code


def _utcnow():
    return datetime.now(timezone.utc)


def _proof(root: Path, expected_hash: str):
    database = root / "database/photo_bot.sqlite3"
    reports = payment_reconciliation_summary(ReadOnlyDatabase(database))
    if reports["status"] == "CRITICAL":
        raise BackupError("Restored financial ledger does not reconcile")
    with ReadOnlyDatabase(database).read() as conn:
        counts = {name: int(conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0])
                  for name in ("users", "gallery_items", "gallery_versions", "payment_orders",
                               "continuation_pack_grants", "credit_ledger", "referral_bonus_grants",
                               "legal_consents", "max_legal_acceptances")}
        if conn.execute("""SELECT 1 FROM user_credit_accounts
                           WHERE available_generation_credits<0 OR reserved_generation_credits<0""").fetchone():
            raise BackupError("Restored credit balance is negative")
    return {"sha256": expected_hash, "counts": counts, "payments": reports["status"]}


def _restore(manager, filename, passphrase, dest, expected_hash):
    if artifact(manager.backup_dir / filename)["sha256"] != expected_hash:
        raise BackupError("Ciphertext hash mismatch")
    report = manager.restore_recovery_bundle(Path(filename), passphrase, restore_root=dest)
    if report.get("overall") != "PASS" or report.get("migration") != CURRENT_SCHEMA_VERSION:
        raise BackupError("Restore or expected schema verification failed")
    encoded = json.dumps(report["commerce_fingerprints"], sort_keys=True).encode()
    return {**_proof(dest, expected_hash), "commerce_sha256": hashlib.sha256(encoded).hexdigest(),
            "backup_timestamp": report["backup_timestamp"], "gallery_files": report["gallery_files"],
            "video_mp4_verified": report.get("video_mp4_verified", 0)}


def _state(root, scratch, *, existing=True):
    actual_root, actual_scratch = root.resolve(), scratch.resolve()
    if (actual_root == actual_scratch or actual_root in actual_scratch.parents
            or actual_scratch in actual_root.parents or root.is_symlink()
            or scratch.is_symlink() or not scratch.is_dir()):
        raise BackupError("Staging must be a private directory outside the application tree")
    db = root / DB_REL
    if ((existing and not db.is_file()) or db.is_symlink() or (root / "data").is_symlink()):
        raise BackupError("An existing regular Ravuna SQLite file is required")
    return db


def _assert_drained(db):
    with ReadOnlyDatabase(db).read() as conn:
        checks = (
            "SELECT 1 FROM generation_attempts WHERE status IN ('pending','processing')",
            "SELECT 1 FROM generation_credit_reservations WHERE status='reserved'",
            "SELECT 1 FROM max_dialogs WHERE state='processing'",
            "SELECT 1 FROM max_processed_events WHERE status='processing'",
        )
        if any(conn.execute(query).fetchone() for query in checks):
            raise BackupError("Writer state must be fenced and drained")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='max_webhook_inbox'").fetchone():
            if conn.execute("SELECT 1 FROM max_webhook_inbox WHERE payload IS NOT NULL").fetchone():
                raise BackupError("Drain the MAX inbox before the final snapshot")


def export_migration(root, scratch, passphrase):
    db = _state(root, scratch)
    with SingleInstanceLock(root / "data/max-polling.lock"):
        _assert_drained(db)
        with tempfile.TemporaryDirectory(dir=scratch) as work:
            manager = BackupManager(db, Path(work) / "archive", 14)
            metadata = manager.create_recovery_bundle(passphrase)
            name = metadata["recovery_bundle_name"]
            report = _restore(manager, name, passphrase, Path(work) / "proof", metadata["sha256"])
            destination = scratch / name
            if destination.exists():
                raise BackupError("Migration export already exists")
            (manager.backup_dir / name).rename(destination)
            return {**report, "archive": name}


class S3:
    """Dedicated private bucket; no signed URLs or credentials in arguments."""

    def __init__(self, endpoint: str, bucket: str, region: str):
        url = urlsplit(endpoint)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.query or url.fragment or url.path not in {"", "/"}
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket)):
            raise BackupError("Invalid independent S3 endpoint")
        self.bucket = bucket
        self.cli = ["aws", "--endpoint-url", endpoint, "--region", region, "--output", "json", "--no-cli-pager"]

    def _run(self, *args, timeout=3600, single_request=False):
        verb = next((x for x in args if x in {"put-object", "get-object", "head-object",
                                              "delete-object", "list-objects-v2", "get-bucket-versioning",
                                              "upload-part", "list-parts", "list-multipart-uploads",
                                              "create-multipart-upload", "complete-multipart-upload"}), "other")
        started = time.monotonic()
        try:
            options = {}
            if single_request or (getattr(self, "watchdog_range_retry", False)
                                  and verb == "get-object" and "--range" in args):
                # The caller owns the retry; never nest AWS CLI retries here.
                options["env"] = {**os.environ, "AWS_MAX_ATTEMPTS": "1"}
            result = subprocess.run([*self.cli, *args], capture_output=True, timeout=timeout, check=False, **options)
        except subprocess.TimeoutExpired:
            print(json.dumps({"s3_operation": verb, "failure_class": "process_timeout",
                              "elapsed_seconds": round(time.monotonic() - started, 2),
                              "timeout_seconds": timeout}), flush=True)
            raise S3RequestError("process_timeout") from None
        if result.returncode:
            detail = result.stderr.lower()
            status = re.search(rb"an error occurred \(([1-5][0-9]{2})\)", detail)
            http_status = int(status[1]) if status else None
            code_match = re.search(rb"an error occurred \(([a-z][a-z0-9]{0,40})\)", detail)
            codes = {"accessdenied", "invalidaccesskeyid", "invalidpart", "nosuchupload",
                     "preconditionfailed", "slowdown", "requesttimeout", "quotaexceeded",
                     "storagequotaexceeded", "insufficientstorage", "internalerror", "serviceunavailable"}
            code = code_match[1].decode("ascii") if code_match else None
            code = code if code in codes else None
            signatures = (
                (b"remote end closed connection without response", "remote_disconnected"),
                (b"eof occurred in violation of protocol", "tls_unexpected_eof"),
                (b"ssl validation failed", "tls_validation_failed"),
                (b"the write operation timed out", "socket_write_timeout"),
                (b"the read operation timed out", "socket_read_timeout"),
                (b"could not connect to the endpoint url", "endpoint_unreachable"),
                (b"temporary failure in name resolution", "dns_temporary_failure"),
                (b"failed to parse response", "response_parse_failure"),
                (b"connection aborted", "connection_aborted"),
            )
            hints = (
                (b"read timeout", "read_timeout"), (b"connect timeout", "connect_timeout"),
                (b"accessdenied", "access_denied"), (b"forbidden", "access_denied"),
                (b"entitytoolarge", "entity_too_large"), (b"request entity too large", "entity_too_large"),
                (b"preconditionfailed", "precondition_failed"), (b"slowdown", "rate_limited"),
                (b"invalidrequest", "invalid_request"), (b"requesttimeout", "request_timeout"),
                (b"requesttimetooskewed", "clock_skew"), (b"signaturedoesnotmatch", "signature"),
                (b"connection was closed", "connection_closed"),
                (b"reset by peer", "connection_reset"), (b"broken pipe", "connection_closed"),
                (b"internalerror", "upstream_5xx"), (b"serviceunavailable", "upstream_5xx"),
                (b"bad gateway", "upstream_5xx"), (b"gateway timeout", "upstream_5xx"),
                (b"no usable temporary directory", "local_temp"), (b"no space left", "local_space"),
                (b"permission denied", "local_permissions"), (b"invalidaccesskeyid", "access_denied"),
                (b"bad digest", "checksum"), (b"baddigest", "checksum"),
            )
            http_class = {401: "access_denied", 403: "access_denied", 408: "request_timeout",
                          412: "precondition_failed", 413: "entity_too_large", 429: "rate_limited",
                          507: "insufficient_capacity_or_balance"}
            fallback = http_class.get(http_status, "upstream_5xx" if http_status and http_status >= 500
                                      else "invalid_request" if http_status else "unclassified")
            reason = next((label for fragment, label in hints if fragment in detail), fallback)
            signature = next((label for fragment, label in signatures if fragment in detail), None)
            if code in {"quotaexceeded", "storagequotaexceeded"}:
                reason = "quota"
            elif code == "insufficientstorage":
                reason = "insufficient_capacity_or_balance"
            elif http_status is None and signature == "tls_validation_failed":
                reason = signature
            print(json.dumps({"s3_operation": verb, "failure_class": reason, "http_status": http_status,
                              "cli_exit": result.returncode, "transport_signature": signature,
                              **({"s3_error_code": code} if code else {}),
                              "elapsed_seconds": round(time.monotonic() - started, 2)}), flush=True)
            raise S3RequestError(reason, http_status=http_status, s3_code=code)
        return result.stdout

    def _api(self, *args):
        raw = self._run("s3api", *args)
        return json.loads(raw) if raw.strip() else {}

    def ensure_bounded(self):
        # Versioning (even suspended) may keep more than the three fixed slots.
        if self._api("get-bucket-versioning", "--bucket", self.bucket).get("Status"):
            raise BackupError("Dedicated recovery bucket versioning must never have been enabled")
        lifecycle = self._api("get-bucket-lifecycle-configuration", "--bucket", self.bucket)
        for rule in lifecycle.get("Rules", []):
            if rule.get("Status") != "Enabled":
                continue
            if any(key in rule for key in ("Expiration", "NoncurrentVersionExpiration", "Transitions")):
                raise BackupError("Automatic expiry/transition of completed objects is not allowed")
        if not any(
            rule.get("Status") == "Enabled"
            and 1 <= rule.get("AbortIncompleteMultipartUpload", {}).get("DaysAfterInitiation", 0) <= 2
            and (rule.get("Filter", {}) in ({}, {"Prefix": ""}, {"Prefix": "ravuna/"}, {"Prefix": "ravuna/slots/"})
                 and rule.get("Prefix", "") in {"", "ravuna/", "ravuna/slots/"})
            for rule in lifecycle.get("Rules", [])
        ):
            raise BackupError("A bounded incomplete upload lifecycle is required")

    def get_catalog(self, work):
        listing = self._api("list-objects-v2", "--bucket", self.bucket, "--prefix", "ravuna/catalog.json")
        items = [item for item in listing.get("Contents", []) if item["Key"] == "ravuna/catalog.json"]
        if not items:
            return {"points": [], "scheduled_day": None}, None
        if items[0]["Size"] > 8192:
            raise BackupError("Catalog exceeds bounds")
        path = work / "catalog.read.json"
        info = self._api("get-object", "--bucket", self.bucket, "--key", "ravuna/catalog.json", path)
        return json.loads(path.read_bytes()), info["ETag"]

    def put_catalog(self, catalog, etag, work):
        path = work / "catalog.write.json"
        path.write_text(json.dumps(catalog, separators=(",", ":")), encoding="utf-8")
        condition = ("--if-match", etag) if etag else ("--if-none-match", "*")
        self._api("put-object", "--bucket", self.bucket, "--key", "ravuna/catalog.json",
                  "--body", path, "--content-type", "application/json", *condition)

    def _uri(self, slot):
        if slot not in SLOTS:
            raise BackupError("Unknown recovery slot")
        return f"s3://{self.bucket}/ravuna/slots/{slot}.enc"

    def put(self, slot, path):
        self._run("s3", "cp", path, self._uri(slot), "--only-show-errors")

    def get(self, slot, path, expected_size):
        self._uri(slot)
        info = self._api("head-object", "--bucket", self.bucket, "--key", f"ravuna/slots/{slot}.enc")
        if info["ContentLength"] != expected_size:
            raise BackupError("External recovery size mismatch")
        self._run("s3", "cp", self._uri(slot), path, "--only-show-errors")

    def discard(self, slot):
        self._run("s3", "rm", self._uri(slot), "--only-show-errors")


class QuotaS3(S3):
    catalog_prefix = "ravuna/quota/journal/"

    @classmethod
    def _journal_key(cls, sequence):
        if type(sequence) is not int or not 1 <= sequence <= 99_999_999:
            raise BackupError("Invalid quota journal sequence")
        return f"{cls.catalog_prefix}{sequence:08d}.json"

    def __init__(self, endpoint, bucket, region):
        super().__init__(endpoint, bucket, region)
        self.cli[0] = os.environ.get("RAVUNA_RU_AWS_CLI", "aws")
        self.cli.extend(("--cli-connect-timeout", "15", "--cli-read-timeout", "120"))
        ca = os.environ.get("RAVUNA_RU_AWS_CA_BUNDLE")
        if ca:
            self.cli.extend(("--ca-bundle", ca))

    def _profile_api(self, role, *args, timeout=3600):
        attempt = getattr(self, 'attempt', None)
        stage = {'create-multipart-upload': 'upload', 'upload-part': 'upload',
                 'complete-multipart-upload': 'upload', 'delete-object': 'retire',
                 'put-object': 'publish'}.get(args[0])
        if attempt and stage:
            attempt.enter(stage)
        profile = os.environ.get(f"RAVUNA_RU_S3_{role.upper()}_PROFILE")
        if not profile:
            raise BackupError("Explicit recovery S3 profile missing")
        transfer = getattr(self, "transfer", None)
        if transfer and (args[0] in {"upload-part", "list-parts", "create-multipart-upload",
                                     "complete-multipart-upload"} or "--range" in args):
            timeout = min(timeout, transfer.remaining())
        raw = self._run("--profile", profile, "s3api", *args, timeout=timeout)
        return json.loads(raw) if raw.strip() else {}

    def ensure_bounded(self):
        # The journal/lock owns incomplete multipart cleanup. No completed-object
        # expiry policy or bucket versioning is needed for two-point rotation.
        if self._profile_api("reader", "get-bucket-versioning", "--bucket", self.bucket).get("Status"):
            raise BackupError("Quota recovery bucket must not use versioning")

    def _list(self, prefix=""):
        return self._profile_api("reader", "list-objects-v2", "--bucket", self.bucket,
                                 "--prefix", prefix).get("Contents", ())

    def _uploads(self):
        # Parts count toward the quota even though ListObjects does not show them.
        result = self._profile_api("reader", "list-multipart-uploads", "--bucket", self.bucket)
        if result.get("IsTruncated"):
            raise BackupError("Incomplete multipart inventory")
        return result.get("Uploads", [])

    def prepare_uploads(self, catalog):
        uploads = self._uploads()
        if not uploads:
            return
        pending = catalog["pending"]
        transfer = getattr(self, "transfer", None)
        if transfer and transfer.owns_upload(pending, uploads) and not self.find(pending):
            return
        if not pending or any(u.get("Key") != object_key(pending) or not u.get("UploadId") for u in uploads):
            raise BackupError("Unowned multipart upload; refusing rotation")
        # Invoked under the rotation lock after checking every published point.
        # Abort only unfinished sessions belonging to the durable pending key;
        # AbortMultipartUpload cannot remove a completed object.
        for u in uploads:
            self._profile_api("writer", "abort-multipart-upload", "--bucket", self.bucket,
                              "--key", u["Key"], "--upload-id", u["UploadId"])
        if self._uploads():
            raise BackupError("Interrupted upload still consumes storage")

    def find(self, point):
        key = object_key(point)
        items = [item for item in self._list(key) if item["Key"] == key]
        if items and items[0]["Size"] != point["size"]:
            raise BackupError("Quota recovery object size mismatch")
        return items[0] if items else None

    def usage(self):
        return sum(item["Size"] for item in self._list())

    def get_catalog(self, work):
        attempt = getattr(self, 'attempt', None)
        if attempt:
            attempt.enter('rotation_journal')
        items = sorted(self._list(self.catalog_prefix), key=lambda item: item["Key"])
        if (not items or any(item["Key"] != self._journal_key(seq) or not 0 < item["Size"] <= 8192
                             for seq, item in enumerate(items, start=1))):
            raise BackupError("Missing or invalid quota recovery catalog")
        path = work / "quota.catalog.read"
        self._profile_api("reader", "get-object", "--bucket", self.bucket,
                          "--key", items[-1]["Key"], path)
        if path.stat().st_size != items[-1]["Size"]:
            raise BackupError("Quota recovery journal download size mismatch")
        catalog = json.loads(path.read_bytes())
        quota_catalog(catalog)
        if attempt:
            attempt.observe(catalog)
        return catalog, len(items)

    def put_catalog(self, catalog, etag, work):
        path = work / "quota.catalog.write"
        path.write_text(json.dumps(catalog, separators=(",", ":")), encoding="utf-8")
        seq = (etag or 0) + 1
        # REG supports creation CAS but does not reliably support an If-Match
        # overwrite. Two contenders for the same sequence cannot both commit.
        self._profile_api("writer", "put-object", "--bucket", self.bucket,
                          "--key", self._journal_key(seq), "--body", path, "--if-none-match", "*")
        return seq

    def download(self, point, path):
        if getattr(self, 'attempt', None):
            self.attempt.enter('object_inventory' if getattr(self, "watchdog_range_retry", False)
                               else 's3_readback')
        if not self.find(point):
            raise BackupError("Quota recovery object is missing")
        if getattr(self, 'attempt', None):
            self.attempt.enter('s3_readback')
        transfer = getattr(self, "transfer", None)
        if transfer:
            return transfer.download(self, point, path)
        if point["size"] > 64 * 1024**2:
            # Bound each connection and disk use. A stalled single multi-GB GET
            # otherwise holds the restore hostage despite a healthy object.
            # Callers still verify the COMPLETE ciphertext hash and restore it.
            self._download_ranges(point, path)
            return
        info = self._profile_api("reader", "get-object", "--bucket", self.bucket,
                                 "--key", object_key(point), path)
        if info["ContentLength"] != point["size"] or path.stat().st_size != point["size"]:
            raise BackupError("Quota recovery readback size mismatch")

    def _download_ranges(self, point, path):
        size, chunk = point["size"], QUOTA_READ_CHUNK
        count = (size + chunk - 1) // chunk
        with tempfile.TemporaryDirectory(prefix="s3-ranges-", dir=path.parent) as tmp:
            parts = Path(tmp)
            def fetch(index):
                low, high = index * chunk, min(size, (index + 1) * chunk) - 1
                target = parts / str(index)
                def read():
                    return self._profile_api("reader", "get-object", "--bucket", self.bucket,
                        "--key", object_key(point), "--range", f"bytes={low}-{high}", target, timeout=180)
                try:
                    info = read()
                except S3RequestError as exc:
                    if not getattr(self, "watchdog_range_retry", False) or exc.reason not in WATCHDOG_RANGE_TRANSIENT:
                        raise
                    target.unlink(missing_ok=True)
                    print(json.dumps({"watchdog_range_retry": 1, "reason": exc.reason}), flush=True)
                    info = read()
                if (info.get("ContentRange") != f"bytes {low}-{high}/{size}"
                        or info.get("ContentLength") != high - low + 1
                        or target.stat().st_size != high - low + 1):
                    raise BackupError("Quota recovery range response mismatch")
                return index
            # At most four workers, separate temporary files, no full-file retry.
            with ThreadPoolExecutor(max_workers=4) as pool:
                for _ in pool.map(fetch, range(count)):
                    pass
            with path.open("wb") as output:
                for index in range(count):
                    with (parts / str(index)).open("rb") as part:
                        shutil.copyfileobj(part, output, length=1024**2)
            if path.stat().st_size != size:
                raise BackupError("Quota recovery assembled size mismatch")
        print(json.dumps({"s3_readback": "ranged", "bytes": size, "parts": count,
                          "workers": 4}), flush=True)

    def upload(self, point, path):
        if point["size"] > QUOTA_UPLOAD_PART:
            transfer = getattr(self, "transfer", None)
            if transfer:
                return transfer.upload(self, point, path)
            return self._upload_parts(point, path)
        # A failed response does not prove that S3 did not commit the upload.
        # Retry only the same conditional PUT, never a second retirement.
        key = object_key(point)
        for attempt in (1, 2):
            try:
                self._profile_api("writer", "put-object", "--bucket", self.bucket,
                                  "--key", key, "--body", path, "--if-none-match", "*",
                                  "--content-type", "application/octet-stream", timeout=1200)
                return
            except S3RequestError as exc:
                if exc.reason not in (S3_RETRYABLE_UPLOAD_FAILURES | {"precondition_failed"}):
                    raise
                if self.find(point):
                    print(json.dumps({"s3_upload": "present_after_error", "attempt": attempt}), flush=True)
                    return  # Caller must still do full independent readback and restore.
                if attempt == 2 or exc.reason == "precondition_failed":
                    raise
                print(json.dumps({"s3_upload": "retry", "attempt": attempt, "reason": exc.reason}), flush=True)
                time.sleep(5)

    def _upload_parts(self, point, path):
        key, size = object_key(point), point["size"]
        if path.stat().st_size != size or self._uploads():
            raise BackupError("Multipart candidate changed or outstanding parts found")
        if self.find(point):
            return  # Full independent restore is still mandatory.
        common = ("--bucket", self.bucket, "--key", key)
        uid = self._profile_api("writer", "create-multipart-upload", *common,
                                "--content-type", "application/octet-stream").get("UploadId")
        if not uid:
            raise BackupError("No multipart upload identity")
        count = (size + QUOTA_UPLOAD_PART - 1) // QUOTA_UPLOAD_PART
        print(json.dumps({"s3_upload": "multipart", "bytes": size, "parts": count}), flush=True)
        with tempfile.TemporaryDirectory(prefix="ru-upload-", dir=path.parent) as tmp:
            def send(index):
                length = min(QUOTA_UPLOAD_PART, size - index * QUOTA_UPLOAD_PART)
                with path.open("rb") as src:
                    src.seek(index * QUOTA_UPLOAD_PART)
                    data = src.read(length)
                if len(data) != length:
                    raise BackupError("Short encrypted upload part")
                part = Path(tmp) / str(index)
                part.write_bytes(data)
                md5 = base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode("ascii")
                del data
                try:
                    response = self._profile_api("writer", "upload-part", *common, "--upload-id", uid,
                        "--part-number", str(index+1), "--body", part, "--content-md5", md5, timeout=240)
                    tag = response.get("ETag")
                    if not isinstance(tag, str) or not tag:
                        raise BackupError("Missing upload part receipt")
                    return {"PartNumber": index+1, "ETag": tag}
                finally:
                    part.unlink(missing_ok=True)
            with ThreadPoolExecutor(max_workers=3) as pool:
                # Cancel queued work if any part fails; let in-flight calls finish.
                futures = [pool.submit(send, i) for i in range(count)]
                try:
                    parts = [f.result() for f in futures]
                except BaseException:
                    for f in futures:
                        f.cancel()
                    raise
            manifest = Path(tmp) / "parts.json"
            manifest.write_text(json.dumps({"Parts": parts}), encoding="ascii")
            try:
                self._profile_api("writer", "complete-multipart-upload", *common, "--upload-id", uid,
                                  "--multipart-upload", "file://"+str(manifest), "--if-none-match", "*")
            except S3RequestError:
                if self.find(point) is None:
                    raise
        if self.find(point) is None:
            raise BackupError("Reader cannot see the completed multipart archive")

    def discard_if_match(self, point):
        found = self.find(point)
        if found is not None:
            mode = os.environ.get("RAVUNA_RU_QUOTA_DELETE_MODE", "if-match")
            if mode == "if-match":
                condition = ("--if-match", found["ETag"])
            elif mode == "single-writer":
                # For providers ignoring If-Match on DELETE. This path requires
                # operational exclusivity: CAS journal, one authorized rotator,
                # and never rewriting/reusing content-addressed archive keys.
                if self.find(point) != found:
                    raise BackupError("Retiring quota object changed")
                condition = ()
            else:
                raise BackupError("Unknown recovery delete mode")
            try:
                self._profile_api("rotator", "delete-object", "--bucket", self.bucket,
                                  "--key", object_key(point), *condition)
            except S3RequestError as exc:
                # The journal already names this exact old key; the newer anchor
                # has passed full readback. A lost response is not a failed DELETE.
                # Only a successful independent Reader lookup proving absence
                # permits the caller to clear retiring. Never issue a second DELETE.
                if exc.reason not in S3_AMBIGUOUS_DELETE_FAILURES or self.find(point) is not None:
                    raise
                print(json.dumps({"s3_retirement": "confirmed_absent_after_error",
                                  "reason": exc.reason}), flush=True)
                return
            if self.find(point):
                raise BackupError("Quota recovery retirement was not confirmed")


class CapacityS3(QuotaS3):
    """Only the capacity probe uses this deadline and shared retry allowance."""

    BUDGET_SECONDS = 72
    REQUEST_SECONDS = 22
    TRANSIENT = WATCHDOG_RANGE_TRANSIENT | {"endpoint_unreachable", "rate_limited", "upstream_5xx"}

    def __init__(self, endpoint, bucket, region, started):
        super().__init__(endpoint, bucket, region)
        self.deadline = started + self.BUDGET_SECONDS
        self.retry_available = True
        self.cli[self.cli.index("--cli-connect-timeout")+1] = "5"
        self.cli[self.cli.index("--cli-read-timeout")+1] = "15"

    def _profile_api(self, role, *args, timeout=3600):
        if role != "reader" or args[0] not in CAPACITY_S3_STAGES:
            raise BackupError("Capacity probe permits only read-only S3 inventory")
        return super()._profile_api(role, *args, "--no-paginate", timeout=timeout)

    def _list(self, prefix=""):
        objects, tokens, cursor = [], set(), ()
        while True:
            page = self._profile_api("reader", "list-objects-v2", "--bucket", self.bucket,
                                     "--prefix", prefix, *cursor)
            objects.extend(page.get("Contents", ()))
            if not page.get("IsTruncated"):
                return objects
            token = page.get("NextContinuationToken")
            if not isinstance(token, str) or not token or token in tokens:
                raise BackupError("Incomplete S3 object inventory")
            tokens.add(token)
            cursor = ("--continuation-token", token)

    def _run(self, *args, timeout=3600):
        operation = args[3]  # --profile NAME s3api OPERATION
        self.attempt.enter(CAPACITY_S3_STAGES[operation])
        for number in (1, 2):
            if self.deadline - time.monotonic() <= 0:
                raise S3RequestError("capacity_deadline")
            print(json.dumps({"capacity_s3_request": operation, "attempt": number}), flush=True)
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise S3RequestError("capacity_deadline")
            try:
                result = super()._run(*args, timeout=min(timeout, self.REQUEST_SECONDS, remaining),
                                      single_request=True)
            except S3RequestError as exc:
                if self.deadline - time.monotonic() <= 0:
                    raise S3RequestError("capacity_deadline") from None
                if not self.retry_available or exc.reason not in self.TRANSIENT:
                    raise
                self.retry_available = False
            else:
                if self.deadline - time.monotonic() <= 0:
                    raise S3RequestError("capacity_deadline")
                return result


def _catalog(value):
    if not isinstance(value, dict) or set(value) != {"points", "scheduled_day"}:
        raise BackupError("Invalid recovery catalog")
    points = value["points"]
    if not isinstance(points, list) or len(points) > 2:
        raise BackupError("Invalid recovery catalog count")
    if value["scheduled_day"] is not None:
        datetime.strptime(value["scheduled_day"], "%Y-%m-%d")
    seen = set()
    for point in points:
        if (not isinstance(point, dict) or set(point) != {"slot", "sha256", "size", "verified_at"}
                or point["slot"] not in SLOTS or point["slot"] in seen
                or not re.fullmatch(r"[0-9a-f]{64}", point["sha256"])
                or type(point["size"]) is not int or not 0 < point["size"] <= CAP):
            raise BackupError("Invalid recovery point")
        if datetime.fromisoformat(point["verified_at"]).tzinfo is None:
            raise BackupError("Invalid recovery point timestamp")
        seen.add(point["slot"])
    return points


def promote(store, work, archive, verify, scheduled=False, now=_utcnow):
    current, etag = store.get_catalog(work)
    points = _catalog(current)
    candidate = next(slot for slot in SLOTS if slot not in {p["slot"] for p in points})
    initial = artifact(archive)
    if not 0 < initial["size_bytes"] <= CAP:
        raise BackupError("Recovery candidate exceeds the slot budget")
    # The new verified point must leave a still-readable previous point.
    if points:
        previous_root = work / "previous"
        previous_root.mkdir(exist_ok=True)
        previous = previous_root / READBACK
        store.get(points[0]["slot"], previous, points[0]["size"])
        identity = artifact(previous)
        if identity["sha256"] != points[0]["sha256"] or identity["size_bytes"] != points[0]["size"]:
            raise BackupError("Previous recovery failed full readback")
        previous.unlink()
    store.put(candidate, archive)
    archive.unlink()
    store.get(candidate, archive, initial["size_bytes"])
    received = artifact(archive)
    if any(received[key] != initial[key] for key in ("sha256", "size_bytes")):
        raise BackupError("New recovery failed full readback")
    verify(initial["sha256"])
    date = now()
    start_day = scheduled if isinstance(scheduled, str) else None
    new = {"slot": candidate, "size": initial["size_bytes"],
           "sha256": initial["sha256"], "verified_at": date.isoformat()}
    store.put_catalog({"points": [new, *points[:1]],
                       "scheduled_day": start_day or current["scheduled_day"]}, etag, work)
    # No deletion before catalog publication. On failure there are at most
    # three slots; next execution reuses the unreferenced slot.
    if len(points) == 2:
        store.discard(points[1]["slot"])
    return {"verified_points": min(len(points) + 1, 2), "scheduled_day": start_day}


def watchdog(store, work, now=None):
    now = now or _utcnow()
    catalog, _etag = store.get_catalog(work)
    points = _catalog(catalog)
    samara = now.astimezone(SAMARA)
    expected = samara.date() if samara.hour >= 6 else samara.date() - timedelta(days=1)
    if (len(points) != 2 or catalog["scheduled_day"] != expected.isoformat()
            or not timedelta() <= now - datetime.fromisoformat(points[0]["verified_at"]) <= timedelta(hours=27)):
        raise BackupError("Scheduled RU recovery is missing, stale or incomplete")
    for point in points:
        scratch = work / READBACK
        store.get(point["slot"], scratch, point["size"])
        if artifact(scratch)["sha256"] != point["sha256"]:
            raise BackupError("RU watchdog found an unreadable point")
        scratch.unlink()


def quota_watchdog(store, work, now=None):
    now = now or _utcnow()
    catalog, _ = store.get_catalog(work)
    points = quota_catalog(catalog)
    if getattr(store, 'attempt', None):
        store.attempt.enter('freshness')
    samara = now.astimezone(SAMARA)
    expected = samara.date() if samara.hour >= 6 else samara.date() - timedelta(days=1)
    if (catalog["scheduled_day"] != expected.isoformat()
            or not points
            or not timedelta() <= now - datetime.fromisoformat(points[0]["verified_at"]) <= timedelta(hours=27)):
        raise BackupError("Scheduled quota recovery is missing, stale or incomplete")
    if len(points) != 2 or catalog["retiring"] or catalog["pending"]:
        raise BackupError("Quota watchdog catalog is incomplete")
    for point in points:
        path = work / READBACK
        store.download(point, path)
        if getattr(store, 'attempt', None):
            store.attempt.enter('archive_integrity')
        if artifact(path)["sha256"] != point["sha256"]:
            raise BackupError("Quota watchdog found an unreadable point")
        path.unlink()


def daily_quota_run(store, work, run_rotation, scheduled):
    """Called under the existing exclusive lock. A healthy second timer slot
    is read-only. An interrupted older snapshot is not proof for today's slot."""
    if not scheduled:
        return run_rotation()
    catalog, _ = store.get_catalog(work)
    points = quota_catalog(catalog)
    if (catalog["scheduled_day"] == scheduled and len(points) == 2
            and not catalog["pending"] and not catalog["retiring"]
            and datetime.fromisoformat(points[0]["verified_at"]).astimezone(SAMARA).date().isoformat() == scheduled):
        if not all(store.find(p) for p in points) or store._uploads():
            raise BackupError("Scheduled proof disagrees with independent S3 inventory")
        return {"verified_points":2, "scheduled_day":scheduled, "already_verified":True}
    result = run_rotation()
    if result["scheduled_day"] is None:
        # The only such path in a timer-triggered rotation is successful
        # completion of an older, previously uploaded pending candidate.
        # Keep its proof, then apply the ordinary guarded new-snapshot policy.
        if not catalog["pending"]:
            raise BackupError("Missing recovery provenance")
        result = run_rotation()
    if result["scheduled_day"] != scheduled:
        raise BackupError("Daily recovery did not publish today's verified snapshot")
    return result


def _reduced_redundancy_allowed():
    """Explicit owner-approved opt-in; unrecognized values never permit deletion."""
    value = os.environ.get("RAVUNA_RU_ALLOW_REDUCED_REDUNDANCY", "false")
    if value not in {"true", "false"}:
        raise BackupError("Invalid reduced-redundancy approval flag")
    return value == "true"


def _scheduled_day(start):
    local = start.astimezone(SAMARA)
    if local.hour < 3:
        return None
    # systemd also issues these for a genuine Persistent=true catch-up.
    # Never credit a manual start merely because a timer fired earlier today.
    unit = os.environ.get("TRIGGER_UNIT")
    if unit and unit != "ravuna-ru-recovery.timer":
        print(json.dumps({'timer_evidence': 'unexpected_trigger_unit'}), flush=True)
        return None
    if unit == "ravuna-ru-recovery.timer":
        try:
            triggered = datetime.fromtimestamp(int(os.environ["TRIGGER_TIMER_REALTIME_USEC"]) / 1_000_000,
                                               timezone.utc)
            print(json.dumps({'timer_evidence': 'systemd_environment',
                              'trigger_age_seconds': (start-triggered).total_seconds()}), flush=True)
            age = start - triggered
            if timedelta() <= age <= timedelta(minutes=2):
                return local.date().isoformat()
            if age < timedelta():
                return None
            # systemd 255 retains the first activation's trigger environment
            # across subsequent timer activations. A stale environment stamp
            # is not proof that this invocation was manual: re-read the actual
            # timer property below, with the same two-minute freshness bound.
        except (KeyError, ValueError, OSError, OverflowError):
            pass
    # Older systemd environments may omit trigger details. Check the actual
    # timer stamp for BOTH calendar slots and Persistent catch-ups.
    try:
        data = subprocess.run([
            "busctl", "--system", "get-property", "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1/unit/ravuna_2dru_2drecovery_2etimer",
            "org.freedesktop.systemd1.Timer", "LastTriggerUSec",
        ], capture_output=True, text=True, timeout=3, check=True).stdout
        kind, value = data.split()
        triggered = datetime.fromtimestamp(int(value) / 1_000_000, timezone.utc)
        print(json.dumps({'timer_evidence': 'systemd_timer_property',
                          'trigger_age_seconds': (start-triggered).total_seconds()}), flush=True)
        if kind == "t" and timedelta() <= start - triggered <= timedelta(minutes=2):
            return local.date().isoformat()
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        print(json.dumps({'timer_evidence': 'unavailable', 'error_type': type(exc).__name__}), flush=True)
    return None


def scheduled_quota_run(store, work, run_rotation, timer_requested, start, attempt=None):
    if not timer_requested:
        return run_rotation(None)
    day = start.astimezone(SAMARA).date().isoformat()
    def guarded():
        if attempt:
            attempt.enter('timer_guard')
        if _scheduled_day(start) != day:
            raise BackupError("Scheduled rotation lacks fresh timer evidence")
        return run_rotation(day)
    # The daily identity always exists, even when trigger evidence is missing.
    # A duplicate can only check the catalogue; never degrade to a manual run.
    return daily_quota_run(store, work, guarded, day)


def capacity_exit(used, quota_bytes=QUOTA):
    if type(used) is not int or used < 0:
        raise BackupError("Invalid S3 usage")
    # Explicit service exits distinguish an accessible but filling store from
    # a failed probe, and allow independent notification at each escalation.
    for percent in (99, 95, 90):
        if used * 100 >= quota_bytes * percent:
            return percent
    return 0


def main(argv=None):
    # Capture service entry before any S3 request, lock or scratch I/O.
    start = _utcnow()
    monotonic_start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("export", "restore", "daily", "watchdog", "capacity", "seed-quota-catalog"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--passphrase-file", type=Path)
    parser.add_argument("--writers-fenced", action="store_true")
    parser.add_argument("--scheduled", action="store_true")
    parser.add_argument("--endpoint")
    parser.add_argument("--bucket")
    parser.add_argument("--region")
    parser.add_argument("--verified-bootstrap", type=Path)
    args = parser.parse_args(argv)
    attempt = Attempt(args.command, start) if args.command in {'daily', 'watchdog', 'capacity'} else None
    try:
        root, scratch = args.root.absolute(), args.scratch.absolute()
        metadata_only = {"watchdog", "capacity", "seed-quota-catalog"}
        db = _state(root, scratch, existing=args.command not in {"restore", *metadata_only})
        if not args.passphrase_file and args.command not in metadata_only:
            raise BackupError("Passphrase file is required")
        phrase = args.passphrase_file.read_text(encoding="utf-8").rstrip("\r\n") if args.passphrase_file else ""
        if args.command == "export":
            if not args.writers_fenced:
                raise BackupError("Offline migration export requires the explicit writer fence")
            result = export_migration(root, scratch, phrase)
        elif args.command == "restore":
            if (not args.archive or not args.destination or not args.sha256
                    or not re.fullmatch(r"[0-9a-f]{64}", args.sha256)
                    or args.destination.is_symlink() or args.destination.exists()
                    or args.archive.is_symlink()):
                raise BackupError("Restore requires an encrypted archive, hash and a new isolated directory")
            if args.destination.parent.resolve() != scratch.resolve():
                raise BackupError("Restore must be a new child of the private scratch directory")
            with tempfile.TemporaryDirectory(dir=scratch) as work:
                manager = BackupManager(db, Path(work), 14)
                shutil.copyfile(args.archive, manager.backup_dir / args.archive.name)
                # Validate fully before atomically exposing the restored tree.
                staged = Path(work) / "verify"
                result = _restore(manager, args.archive.name, phrase, staged, args.sha256)
                if args.destination.exists() or args.destination.is_symlink():
                    raise BackupError("Restore destination appeared during verification")
                staged.rename(args.destination)
        else:
            mode = os.environ.get("RAVUNA_RU_RECOVERY_MODE", "three-slot")
            if mode not in {"three-slot", "quota-10gb", "quota-20gb"}:
                raise BackupError("Unknown RU recovery mode")
            publish_first = mode == "quota-20gb"
            quota = publish_first or mode == "quota-10gb"
            budget = PUBLICATION_QUOTA if publish_first else QUOTA
            if (quota and args.command == "daily"
                    and os.environ.get("RAVUNA_RU_QUOTA_PROVIDER_VERIFIED") != "true"):
                raise BackupError("Quota rotation requires separately proven provider safeguards")
            if quota and args.command == "daily":
                scratch_types = subprocess.run(["findmnt", "-n", "-o", "FSTYPE", "--target", scratch],
                                               capture_output=True, text=True, timeout=5, check=True).stdout.split()
                if set(scratch_types) != {"fuse.gocryptfs"}:
                    raise BackupError("Quota restore scratch must be on the dedicated encrypted mount")
            s3_args = (args.endpoint or "", args.bucket or "", args.region or "")
            if args.command == "capacity":
                if not quota:
                    raise BackupError("Capacity probe requires quota mode")
                store = CapacityS3(*s3_args, started=monotonic_start)
            else:
                store = (QuotaS3 if quota else S3)(*s3_args)
            store.attempt = attempt
            if quota:
                store.watchdog_range_retry = args.command == "watchdog"
            if attempt:
                attempt.enter('lock')
            with SingleInstanceLock(scratch / "ru-recovery.lock"):
                checkpoints = None
                if publish_first and args.command == "daily":
                    checkpoints = ResumableTransfer(scratch, monotonic_start, upload_chunk=QUOTA_UPLOAD_PART,
                                                   read_chunk=QUOTA_READ_CHUNK)
                    store.transfer = checkpoints
                if attempt:
                    attempt.enter('storage_preflight')
                store.ensure_bounded()
                if shutil.disk_usage(scratch).free < MIN_FREE:
                    raise BackupError("RU recovery disk headroom is below 16 GiB")
                with tempfile.TemporaryDirectory(dir=scratch) as work:
                    work = Path(work)
                    if args.command == "capacity":
                        if store._uploads():
                            raise BackupError("Incomplete uploads prevent exact capacity assessment")
                        used = store.usage()
                        level = capacity_exit(used, budget)
                        attempt.finish()
                        print(json.dumps({"status": "WARNING" if level else "PASS",
                                          "used_bytes": used, "quota_bytes": budget,
                                          "free_bytes": budget-used, "warning_percent": level}), flush=True)
                        return level
                    elif args.command == "seed-quota-catalog":
                        if not quota or not args.verified_bootstrap:
                            raise BackupError("Quota bootstrap needs two previously verified points")
                        points = json.loads(args.verified_bootstrap.read_bytes())
                        catalog = {"points": points, "retiring": None, "pending": None, "scheduled_day": None}
                        quota_catalog(catalog)
                        if (len(points) != 2 or any(p["name"] is not None or not store.find(p) for p in points)
                                or datetime.fromisoformat(points[0]["verified_at"]) <= datetime.fromisoformat(points[1]["verified_at"])):
                            raise BackupError("Quota bootstrap points are missing or unordered")
                        store.put_catalog(catalog, None, work)
                        result = {"verified_points": 2, "scheduled_day": None}
                    elif args.command == "watchdog":
                        if attempt:
                            attempt.enter('freshness')
                        (quota_watchdog if quota else watchdog)(store, work)
                        result = {"verified_points": 2}
                    else:
                        manager = BackupManager(db, work / "archive", 14)
                        def create():
                            if attempt:
                                attempt.enter('archive_create')
                            cap = PUBLICATION_CAP if publish_first else (OBJECT_CAP if quota else CAP)
                            metadata = manager.create_recovery_bundle(phrase, daily_ciphertext_limit=cap)
                            return manager.backup_dir / metadata["recovery_bundle_name"]

                        if quota:
                            def validate(phase, path, digest):
                                if attempt:
                                    attempt.enter('local_restore' if phase == 'local' else 'remote_restore')
                                restore_manager = BackupManager(db, path.parent, 14)
                                with tempfile.TemporaryDirectory(dir=work) as stage:
                                    proof = _restore(restore_manager, path.name, phrase, Path(stage) / "restored", digest)
                                    verified_at = _utcnow()
                                if attempt and phase == 's3-reader':
                                    attempt.restore_completed(proof, digest, verified_at)
                                print(json.dumps({"restore": "PASS", "phase": phase, "sha256": "PASS",
                                                  "sqlite": "PASS", "foreign_keys": "PASS", "media": "PASS",
                                                  "backup_timestamp": proof["backup_timestamp"],
                                                  "gallery_files": proof["gallery_files"],
                                                  "video_mp4_verified": proof.get("video_mp4_verified", 0),
                                                  "payments": proof["payments"]}), flush=True)

                            reduced = not publish_first and _reduced_redundancy_allowed()
                            policy = "publish-verify-then-retire" if publish_first else (
                                "retire-oldest-first" if reduced else "preserve-two")
                            print(json.dumps({"rotation_policy": policy, "quota_bytes": budget}), flush=True)
                            def run(scheduled):
                                params = (store, work, create, lambda *a: validate("local", *a),
                                          lambda *a: validate("s3-reader", *a), _utcnow, scheduled)
                                if publish_first:
                                    return publish_then_retire(*params, checkpoints=checkpoints)
                                return rotate(*params, allow_reduced_redundancy=reduced)
                            result = scheduled_quota_run(store, work, run, args.scheduled, start, attempt)
                        else:
                            scheduled = _scheduled_day(start) if args.scheduled else None
                            if args.scheduled and not scheduled:
                                raise BackupError("Scheduled rotation lacks fresh timer evidence")
                            archive = create()
                            result = promote(store, work, archive,
                                             lambda h: _restore(manager, archive.name, phrase, work / "restore", h),
                                             scheduled=scheduled)
        if attempt:
            attempt.finish()
        print(json.dumps({"status": "PASS", **result}, sort_keys=True))
        return 0
    except (BackupError, OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError, MaxTransportError) as exc:
        if attempt:
            attempt.finish(exc)
        print(json.dumps({"status": "FAIL", "error_type": type(exc).__name__,
                          "stage": attempt.value['stage'] if attempt else 'unknown',
                          "reason": attempt.value['reason'] if attempt else 'unknown',
                          **failure_diagnostics(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
