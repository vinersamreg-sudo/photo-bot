"""Private checkpoints for one quota-20gb candidate, under the recovery lock."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

from app.backup import BackupError
from app.ru_quota_rotation import object_key

TRANSIENT = frozenset({
    "connect_timeout", "read_timeout", "request_timeout", "process_timeout",
    "connection_reset", "connection_closed", "rate_limited", "upstream_5xx",
})


def _private(path, *, directory=False):
    s = path.lstat()
    if (path.resolve() != path
            or not (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode))
            or (os.name == "posix" and (s.st_mode & 0o077 or s.st_uid != os.geteuid()))):
        raise BackupError("Unsafe recovery checkpoint")
    return s


def _sync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _json(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".checkpoint-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(value, fp, separators=(",", ":"))
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _read(path):
    try:
        if _private(path).st_size > 8192:
            raise BackupError("Oversized recovery checkpoint")
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return None


def _hash(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def _parallel(count, workers, fn):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn, i) for i in range(count)]
        try:
            for f in as_completed(futures):
                f.result()
        finally:
            for f in futures:
                f.cancel()


class ResumableTransfer:
    # Leave 50 minutes of the 3-hour systemd deadline for restore and finalization.
    BUDGET = 130 * 60

    def __init__(self, scratch, started, *, upload_chunk, read_chunk):
        self.root = scratch / "resumable-s3"
        self.root.mkdir(mode=0o700, exist_ok=True)
        _private(self.root, directory=True)
        self.deadline = started + self.BUDGET
        self.upload_chunk, self.read_chunk = upload_chunk, read_chunk

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BackupError("Recovery transfer budget exhausted")
        return remaining

    def _folder(self, point):
        digest = point["sha256"]
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise BackupError("Invalid archive digest")
        folder = self.root / digest
        folder.mkdir(mode=0o700, exist_ok=True)
        _private(folder, directory=True)
        return folder

    def source(self, point):
        path = self._folder(point) / "candidate.enc"
        try:
            s = _private(path)
        except FileNotFoundError:
            return None
        self.remaining()
        if s.st_size != point["size"] or _hash(path) != point["sha256"]:
            raise BackupError("Durable encrypted candidate does not match the journal")
        return path

    def preserve(self, point, archive):
        folder = self._folder(point)
        dest = folder / "candidate.enc"
        if dest.exists() or dest.is_symlink() or archive.is_symlink() or archive.stat().st_size != point["size"]:
            raise BackupError("Unexpected local archive for durable staging")
        with archive.open("rb+") as fp:
            os.fsync(fp.fileno())
        os.chmod(archive, 0o600)
        os.replace(archive, dest)
        _sync_dir(folder)
        return dest

    def cleanup(self, pending=None):
        # Called only by the locked rotator after independently reading the
        # catalog. Never remove other scratch trees, mounted paths or S3 objects.
        keep = pending["sha256"] if pending else None
        for p in self.root.iterdir():
            if p.name == keep or not re.fullmatch(r"[a-f0-9]{64}", p.name):
                continue
            _private(p, directory=True)
            if p.stat().st_dev != self.root.stat().st_dev or p.is_mount():
                raise BackupError("Unexpected checkpoint mount")
            shutil.rmtree(p)
        _sync_dir(self.root)

    def owns_upload(self, point, uploads):
        # A crash can land after CreateMultipartUpload, but before storing its
        # ID. Adopt only the sole S3 session for the exact pending object; any
        # remote part without a matching durable receipt will be sent again.
        if len(uploads) != 1 or not point or uploads[0].get("Key") != object_key(point):
            raise BackupError("Unexpected multipart session; no cleanup or adoption")
        if not isinstance(uploads[0].get("UploadId"), str) or not uploads[0]["UploadId"]:
            raise BackupError("Missing multipart session identity")
        return self.source(point) is not None

    def _request_part(self, action, field, number, send, *, confirmed_bytes, partial=None):
        for i in (1, 2):
            self.remaining()
            start = time.monotonic()
            try:
                result = send()
            except Exception as exc:
                reason = getattr(exc, "reason", None)
                done = partial() if partial is not None else None
                print(json.dumps({"s3_operation": action, field: number, "attempt": i,
                                  "failure_class": reason or type(exc).__name__,
                                  "http_status": getattr(exc, "http_status", None),
                                  "s3_error_code": getattr(exc, "s3_code", None),
                                  "bytes": done, "elapsed_seconds": round(time.monotonic()-start, 3)}), flush=True)
                if i == 2 or reason not in TRANSIENT:
                    raise
            else:
                print(json.dumps({"s3_operation": action, field: number, "attempt": i,
                                  "bytes": confirmed_bytes() if callable(confirmed_bytes) else confirmed_bytes,
                                  "elapsed_seconds": round(time.monotonic()-start, 3)}), flush=True)
                return result

    def upload(self, store, point, path):
        if store.find(point):
            return
        folder = self._folder(point)
        common = ("--bucket", store.bucket, "--key", object_key(point))
        sessions = store._uploads()
        receipt = folder / "upload.json"
        known = _read(receipt)
        if sessions:
            if not self.owns_upload(point, sessions):
                raise BackupError("Multipart has no validated local candidate")
            uid = sessions[0]["UploadId"]
            if known is not None and known != {"id": uid, "chunk": self.upload_chunk}:
                raise BackupError("Multipart session differs from its checkpoint")
        else:
            uid = store._profile_api("writer", "create-multipart-upload", *common,
                                     "--content-type", "application/octet-stream").get("UploadId")
        if not isinstance(uid, str) or not uid:
            raise BackupError("Missing multipart identity")
        _json(receipt, {"id": uid, "chunk": self.upload_chunk})
        args = (*common, "--upload-id", uid)
        parts = store._profile_api("writer", "list-parts", *args, "--no-paginate")
        count = (point["size"] + self.upload_chunk - 1) // self.upload_chunk
        if parts.get("IsTruncated") or not 1 <= count <= 1000:
            raise BackupError("Unbounded multipart inventory")
        remote = {}
        for row in parts.get("Parts", ()):
            n = row["PartNumber"]
            if type(n) is not int or n in remote or not 1 <= n <= count:
                raise BackupError("Unexpected part number in multipart inventory")
            remote[n] = (row["Size"], row["ETag"])

        def part(i):
            index = i + 1
            self.remaining()
            length = min(self.upload_chunk, point["size"] - i*self.upload_chunk)
            record = folder / f"part-{index}.json"
            previous = _read(record)
            if (isinstance(previous, dict) and previous.get("id") == uid
                    and previous.get("size") == length
                    and isinstance(previous.get("etag"), str) and previous["etag"]
                    and remote.get(index) == (length, previous["etag"])):
                return
            with path.open("rb") as fp:
                fp.seek(i*self.upload_chunk)
                payload = fp.read(length)
            if len(payload) != length:
                raise BackupError("Short encrypted candidate part")
            md5 = base64.b64encode(hashlib.md5(payload, usedforsecurity=False).digest()).decode("ascii")
            body = folder / f"upload-{index}.tmp"
            try:
                body.unlink(missing_ok=True)  # This is only this checkpoint's transient upload buffer.
                with body.open("xb") as fp:
                    fp.write(payload)
                def send():
                    result = store._profile_api("writer", "upload-part", *args, "--part-number",
                                                str(index), "--body", body, "--content-md5", md5, timeout=240)
                    if not isinstance(result.get("ETag"), str) or not result["ETag"]:
                        raise BackupError("Missing part receipt")
                    return result
                result = self._request_part("upload-part", "part", index, send, confirmed_bytes=length)
                _json(record, {"id": uid, "size": length, "etag": result["ETag"]})
            finally:
                body.unlink(missing_ok=True)

        _parallel(count, 3, part)
        manifest = folder / "complete.json"
        _json(manifest, {"Parts": [{"PartNumber": n, "ETag": _read(folder / f"part-{n}.json")["etag"]}
                                  for n in range(1, count+1)]})
        try:
            store._profile_api("writer", "complete-multipart-upload", *args,
                               "--multipart-upload", "file://" + str(manifest), "--if-none-match", "*")
        except Exception as exc:
            if getattr(exc, "reason", None) is None or store.find(point) is None:
                raise
        if not store.find(point):
            raise BackupError("Reader cannot see completed multipart archive")

    def download(self, store, point, dest):
        folder = self._folder(point)
        args = ("--bucket", store.bucket, "--key", object_key(point))
        def identity():
            result = store._profile_api("reader", "head-object", *args, timeout=min(60, self.remaining()))
            tag = result.get("ETag")
            if result.get("ContentLength") != point["size"] or not isinstance(tag, str) or not tag:
                raise BackupError("Readback identity or size mismatch")
            return {"size": point["size"], "etag": tag, "chunk": self.read_chunk,
                    "modified": result.get("LastModified")}
        expected = identity()
        receipt = folder / "read.json"
        old = _read(receipt)
        if old is not None and old != expected:
            raise BackupError("S3 object changed between readback attempts")
        if old is None:
            _json(receipt, expected)
        size = point["size"]
        count = (size + self.read_chunk - 1) // self.read_chunk

        def fetch(i):
            self.remaining()
            low, high = i*self.read_chunk, min(size, (i+1)*self.read_chunk)-1
            length = high-low+1
            target, meta = folder / f"range-{i}.bin", folder / f"range-{i}.json"
            prior = _read(meta)
            if prior and target.exists() and _private(target).st_size == length and prior == {"sha256": _hash(target)}:
                return
            temp = folder / f"range-{i}.tmp"
            range_id = f"{low}-{high}"
            def partial():
                return temp.stat().st_size if temp.is_file() else None
            def read():
                temp.unlink(missing_ok=True)
                return store._profile_api("reader", "get-object", *args, "--if-match", expected["etag"],
                                          "--range", f"bytes={range_id}", temp, timeout=180)
            try:
                result = self._request_part("get-object", "range", range_id, read,
                                            confirmed_bytes=partial, partial=partial)
                if (result.get("ContentRange") != f"bytes {range_id}/{size}"
                        or result.get("ContentLength") != length or temp.stat().st_size != length):
                    raise BackupError("Range response does not match the archive")
                with temp.open("rb+") as fp:
                    os.fsync(fp.fileno())
                os.chmod(temp, 0o600)
                os.replace(temp, target)
                _json(meta, {"sha256": _hash(target)})
            finally:
                temp.unlink(missing_ok=True)

        _parallel(count, 4, fetch)
        if identity() != expected:
            raise BackupError("S3 object changed during readback")
        with dest.open("xb") as out:
            for i in range(count):
                with (folder/f"range-{i}.bin").open("rb") as part:
                    shutil.copyfileobj(part, out, length=1024**2)
        if dest.stat().st_size != size or _hash(dest) != point["sha256"]:
            # Do not keep using a set of individually valid ranges that fails
            # the full ciphertext digest. The completed S3 object stays untouched.
            for i in range(count):
                (folder/f"range-{i}.json").unlink(missing_ok=True)
            raise BackupError("Resumed readback digest mismatch")
