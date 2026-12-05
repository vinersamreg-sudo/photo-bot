from collections import Counter
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import time
from unittest import TestCase
from unittest.mock import patch

from app.backup import BackupError
from app.ru_quota_rotation import object_key, publish_then_retire
from app.ru_recovery import QuotaS3, S3RequestError
from app.ru_resumable import ResumableTransfer
from tests.test_ru_quota_rotation import QuotaBucket


class Remote:
    bucket = "test"

    def __init__(self, point, payload):
        self.payload, self.point = payload, point
        self.calls, self.failures, self.parts = Counter(), Counter(), {}
        self.upload_id, self.published, self.tag = None, False, '"whole"'
        self.bad_data = False

    def find(self, _point):
        return self.published

    def _uploads(self):
        return ([{"Key": object_key(self.point), "UploadId": self.upload_id}]
                if self.upload_id is not None else [])

    def _profile_api(self, role, action, *args, **kw):
        def arg(n):
            return args[args.index(n)+1]
        index = (int(arg("--part-number")) if action == "upload-part"
                 else arg("--range") if action == "get-object" else None)
        key = (action, index)
        self.calls[key] += 1
        if self.failures[key]:
            self.failures[key] -= 1
            raise S3RequestError("connection_reset")
        if action == "head-object":
            return {"ContentLength": len(self.payload), "ETag": self.tag,
                    "LastModified": "2026-12-05T00:00:00Z"}
        if action == "get-object":
            assert role == "reader" and arg("--if-match") == self.tag
            low, high = map(int, index.split("=")[1].split("-"))
            data = self.payload[low:high+1]
            args[-1].write_bytes(data[::-1] if self.bad_data else data)
            return {"ContentLength": len(data), "ContentRange": f"bytes {low}-{high}/{len(self.payload)}"}
        if action == "create-multipart-upload":
            self.upload_id = "private-session"
            return {"UploadId": self.upload_id}
        assert role == "writer" and arg("--upload-id") == self.upload_id
        if action == "list-parts":
            return {"Parts": [{"PartNumber": n, "Size": size, "ETag": tag}
                              for n, (size, tag) in self.parts.items()]}
        if action == "upload-part":
            data = arg("--body").read_bytes()
            tag = hashlib.md5(data, usedforsecurity=False).hexdigest()
            self.parts[index] = (len(data), tag)
            return {"ETag": tag}
        assert action == "complete-multipart-upload"
        manifest = json.loads(Path(arg("--multipart-upload")[7:]).read_text())
        assert [(p["PartNumber"], p["ETag"]) for p in manifest["Parts"]] == sorted(
            (n, tag) for n, (_, tag) in self.parts.items())
        self.published, self.upload_id = True, None
        return {}


class TransferTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.payload = b"abcdefghij"
        self.point = {"size": len(self.payload), "sha256": hashlib.sha256(self.payload).hexdigest(),
                      "name": "ravuna-recovery-20261205T000000000000Z.tar.gz.enc",
                      "verified_at": "2026-12-05T00:00:00+00:00"}
        self.s3 = Remote(self.point, self.payload)
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        # Deterministic failure boundary; other runner tests exercise actual threads.
        self.enterContext(patch("app.ru_resumable._parallel", side_effect=lambda n, _, f: [f(i) for i in range(n)]))

    def reopen(self):
        return ResumableTransfer(self.root, time.monotonic(), upload_chunk=4, read_chunk=4)

    def source(self, transfer):
        file = self.root / "source.enc"
        file.write_bytes(self.payload)
        return transfer.preserve(self.point, file)

    def test_upload_multiple_resets_restart_and_only_resend_unconfirmed_parts(self):
        first = self.reopen()
        src = self.source(first)
        self.s3.failures["upload-part", 2] = 2
        with self.assertRaises(S3RequestError):
            first.upload(self.s3, self.point, src)
        second = self.reopen()
        self.assertTrue(second.owns_upload(self.point, self.s3._uploads()))
        second.upload(self.s3, self.point, second.source(self.point))
        self.assertEqual(self.s3.calls["create-multipart-upload", None], 1)
        self.assertEqual([self.s3.calls["upload-part", n] for n in (1, 2, 3)], [1, 3, 1])
        self.assertTrue(self.s3.published)
        self.assertNotIn("private-session", self.log.getvalue())

    def test_mismatched_server_part_is_replaced_and_local_corruption_fails_closed(self):
        transfer = self.reopen()
        src = self.source(transfer)
        self.s3.failures["upload-part", 2] = 2
        with self.assertRaises(S3RequestError):
            transfer.upload(self.s3, self.point, src)
        self.s3.parts[1] = (4, "foreign-etag")
        src.write_bytes(b"0123456789")
        with self.assertRaisesRegex(BackupError, "does not match"):
            self.reopen().source(self.point)
        src.write_bytes(self.payload)
        newer = self.reopen()
        newer.upload(self.s3, self.point, newer.source(self.point))
        self.assertEqual(self.s3.calls["upload-part", 1], 2)

    def test_download_interruption_budget_and_resume_keep_valid_ranges(self):
        dest = self.root / "result"
        self.s3.failures["get-object", "bytes=4-7"] = 2
        with self.assertRaises(S3RequestError):
            self.reopen().download(self.s3, self.point, dest)
        expired = self.reopen()
        expired.deadline = time.monotonic() - 1
        with self.assertRaisesRegex(BackupError, "budget"):
            expired.download(self.s3, self.point, dest)
        self.reopen().download(self.s3, self.point, dest)
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assertEqual(self.s3.calls["get-object", "bytes=0-3"], 1)
        self.assertEqual(self.s3.calls["get-object", "bytes=4-7"], 3)

    def test_object_identity_and_full_digest_are_mandatory(self):
        self.s3.bad_data = True
        with self.assertRaisesRegex(BackupError, "digest mismatch"):
            self.reopen().download(self.s3, self.point, self.root / "bad")
        self.s3.bad_data = False
        self.s3.tag = '"different"'
        with self.assertRaisesRegex(BackupError, "changed"):
            self.reopen().download(self.s3, self.point, self.root / "changed")
        self.s3.tag = '"whole"'
        self.reopen().download(self.s3, self.point, self.root / "good")
        self.assertEqual((self.root / "good").read_bytes(), self.payload)
        self.assertEqual(self.s3.calls["get-object", "bytes=0-3"], 2)

    def test_publish_first_keeps_both_old_points_until_full_restore(self):
        bucket = QuotaBucket()
        originals = list(bucket.catalog["points"])
        archive = self.root / self.point["name"]
        archive.write_bytes(self.payload)
        created = Counter()
        def create():
            created["archives"] += 1
            return archive
        def run(verify):
            return publish_then_retire(bucket, self.root, create, lambda *_: None, verify,
                                       lambda: datetime(2026, 12, 5, tzinfo=timezone.utc),
                                       "2026-12-05", checkpoints=self.reopen())
        bucket.fail_upload = True
        with self.assertRaises(BackupError):
            run(lambda *_: self.fail())
        self.assertTrue(all(bucket.find(p) for p in originals))
        bucket.fail_upload = False
        def verify(path, digest):
            self.assertTrue(all(bucket.find(p) for p in originals))
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        self.assertEqual(run(verify)["scheduled_day"], "2026-12-05")
        self.assertEqual(created["archives"], 1)
        self.assertTrue(bucket.find(originals[0]))
        self.assertFalse(bucket.find(originals[1]))
        self.assertFalse(list((self.root / "resumable-s3").iterdir()))

    def test_tls_failure_url_path_does_not_count_as_quota(self):
        aws = subprocess.CompletedProcess([], 255, b"", b"SSL validation failed https://example.com/ravuna/quota/data")
        with patch("app.ru_recovery.subprocess.run", return_value=aws):
            with self.assertRaises(S3RequestError) as caught:
                QuotaS3("https://example.com", "example-bucket", "ru")._run("upload-part")
        self.assertEqual(caught.exception.reason, "tls_validation_failed")
        self.assertNotIn("example.com", self.log.getvalue())

    def test_checkpoint_survives_two_real_python_processes(self):
        # Separate interpreters prove that no in-memory state is required.
        code = textwrap.dedent("""
            import hashlib, json, sys, time
            from pathlib import Path
            from unittest.mock import patch
            from app.ru_recovery import S3RequestError
            from app.ru_resumable import ResumableTransfer
            from tests.test_ru_resumable import Remote
            root, phase = Path(sys.argv[1]), sys.argv[2]
            data = b'abcdefghij'
            point = {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                     'name': 'ravuna-recovery-20261205T000000000000Z.tar.gz.enc',
                     'verified_at': '2026-12-05T00:00:00+00:00'}
            s3 = Remote(point, data)
            tx = ResumableTransfer(root, time.monotonic(), upload_chunk=4, read_chunk=4)
            with patch('app.ru_resumable._parallel', side_effect=lambda n, _, f: [f(i) for i in range(n)]):
                if phase == 'first':
                    s3.failures['get-object', 'bytes=4-7'] = 2
                    try:
                        tx.download(s3, point, root/'dest')
                    except S3RequestError:
                        assert s3.calls['get-object', 'bytes=0-3'] == 1
                    else:
                        raise AssertionError('first process did not stop on the failed range')
                else:
                    tx.download(s3, point, root/'dest')
                    assert not s3.calls['get-object', 'bytes=0-3']
                    assert (root/'dest').read_bytes() == data
        """)
        for phase in ("first", "second"):
            result = subprocess.run([sys.executable, "-B", "-c", code, str(self.root), phase],
                                    text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
