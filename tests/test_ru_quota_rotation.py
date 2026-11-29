import copy
import base64
import json
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, call, patch

from app.backup import BackupError, BackupManager
from app.ru_quota_rotation import RecoveryCapacityHold, object_key, rotate
from app.ru_recovery import QuotaS3, S3RequestError, _restore, daily_quota_run, export_migration, quota_watchdog


class QuotaBucket:
    def __init__(self):
        self.data = {}
        self.events = []
        self.sequence = 1
        self.fail_upload = False
        points = []
        for content in (b"newest", b"oldest"):
            point = {"name": None, "sha256": hashlib.sha256(content).hexdigest(),
                     "size": len(content), "verified_at": "2026-11-14T00:00:00+00:00"}
            points.append(point)
            self.data[object_key(point)] = content
        self.catalog = {"points": points, "retiring": None, "pending": None, "scheduled_day": None}

    def get_catalog(self, _work):
        return copy.deepcopy(self.catalog), self.sequence

    def put_catalog(self, new, sequence, _work):
        if self.sequence != sequence:
            raise BackupError("stale catalog")
        self.catalog = copy.deepcopy(new)
        self.sequence += 1
        return self.sequence

    def find(self, point):
        payload = self.data.get(object_key(point))
        return None if payload is None else {"Size": len(payload)}

    def usage(self):
        return sum(map(len, self.data.values()))

    def prepare_uploads(self, catalog):
        pass

    def download(self, point, path):
        self.events.append("download")
        path.write_bytes(self.data[object_key(point)])

    def discard_if_match(self, point):
        self.events.append("retire")
        self.data.pop(object_key(point), None)

    def upload(self, point, path):
        self.events.append("upload")
        if self.fail_upload:
            raise BackupError("upload interrupted")
        self.data[object_key(point)] = path.read_bytes()


class QuotaRotationTests(TestCase):
    def test_second_timer_slot_only_reads_an_already_verified_day(self):
        self.attempt()
        run = Mock(side_effect=AssertionError("must not create an archive, PUT, or DELETE"))
        before = (self.store.sequence,list(self.store.events))
        with patch.object(self.store,"_uploads",return_value=[], create=True):
            receipt = daily_quota_run(self.store,self.work,run,"2026-11-15")
            self.assertTrue(receipt["already_verified"])
            del self.store.data[object_key(self.store.catalog["points"][0])]
            with self.assertRaises(BackupError):
                daily_quota_run(self.store,self.work,run,"2026-11-15")
        run.assert_not_called()
        self.assertEqual((self.store.sequence,self.store.events),before)

    def test_second_slot_after_failed_put_recovers_without_another_deletion(self):
        self.store.fail_upload=True
        with self.assertRaises(BackupError):
            daily_quota_run(self.store,self.work,self.attempt,"2026-11-15")
        self.store.fail_upload=False
        result=daily_quota_run(self.store,self.work,self.attempt,"2026-11-15")
        self.assertEqual(result["scheduled_day"],"2026-11-15")
        self.assertEqual(self.store.events.count("retire"),1)
        self.assertTrue(self.store.find(self.anchor))

    def test_old_uploaded_pending_does_not_replace_todays_scheduled_snapshot(self):
        with self.assertRaises(BackupError):
            self.attempt(remote=self.fail)
        def fresh():
            self.archive.write_bytes(b"today")
            return self.archive
        result=daily_quota_run(self.store,self.work,lambda:self.attempt(factory=fresh),"2026-11-15")
        self.assertEqual(result["scheduled_day"],"2026-11-15")
        self.assertEqual(self.store.catalog["points"][0]["sha256"],hashlib.sha256(b"today").hexdigest())
    def test_multipart_transfer_checks_each_part_and_preserves_single_destination(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        data = self.archive.read_bytes()
        point = {**self.anchor, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        pieces = {}
        def api(role, verb, *args, **kw):
            self.assertEqual(role, "writer")
            self.assertEqual(args[args.index("--key")+1], object_key(point))
            if verb == "create-multipart-upload":
                return {"UploadId":"u"}
            self.assertEqual(args[args.index("--upload-id")+1], "u")
            if verb == "upload-part":
                n = int(args[args.index("--part-number")+1])
                chunk = args[args.index("--body")+1].read_bytes()
                self.assertEqual(base64.b64encode(hashlib.md5(chunk).digest()).decode(), args[args.index("--content-md5")+1])
                pieces[n] = chunk
                return {"ETag":str(n)}
            self.assertEqual(verb, "complete-multipart-upload")
            self.assertEqual(args[-2:], ("--if-none-match","*"))
            manifest = json.loads(Path(args[args.index("--multipart-upload")+1][7:]).read_text())
            self.assertEqual(b"".join(pieces[x["PartNumber"]] for x in manifest["Parts"]), data)
            raise S3RequestError("connection_reset")  # committed, acknowledgement lost
        with (patch("app.ru_recovery.QUOTA_UPLOAD_PART", 3), patch.object(store,"_uploads",return_value=[]),
              patch.object(store,"find",side_effect=[None,{"Size":len(data)},{"Size":len(data)}]),
              patch.object(store,"_profile_api",side_effect=api)):
            store.upload(point,self.archive)

    def test_interrupted_multipart_reconciliation_cannot_touch_published_objects(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        candidate = {**self.anchor, "name":self.archive.name,"sha256":hashlib.sha256(b"test").hexdigest()}
        catalog = {**self.store.catalog,"pending":candidate}
        foreign = {"Key":object_key(self.anchor),"UploadId":"foreign"}
        own = {"Key":object_key(candidate),"UploadId":"owned"}
        with patch.object(store,"_uploads",return_value=[own,foreign]), patch.object(store,"_profile_api") as api:
            with self.assertRaises(BackupError):
                store.prepare_uploads(catalog)
            api.assert_not_called()
        with patch.object(store,"_uploads",side_effect=[[own],[]]), patch.object(store,"_profile_api") as api:
            store.prepare_uploads(catalog)
            api.assert_called_once_with("writer","abort-multipart-upload","--bucket",store.bucket,
                "--key",object_key(candidate),"--upload-id","owned")

    def test_partial_upload_is_never_completed_on_part_failure(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        point = {**self.anchor,"size":self.archive.stat().st_size}
        def api(role,verb,*args,**kwargs):
            if verb=="create-multipart-upload": return {"UploadId":"test"}
            self.assertEqual(verb,"upload-part")
            raise S3RequestError("connection_reset")
        with (patch("app.ru_recovery.QUOTA_UPLOAD_PART", 3), patch.object(store,"_uploads",return_value=[]),
              patch.object(store,"find",return_value=None),patch.object(store,"_profile_api",side_effect=api),
              self.assertRaises(S3RequestError)):
            store.upload(point,self.archive)
    def test_ranged_readback_reassembles_all_parts_in_order(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        data = b"synthetic multi-part encrypted object"
        point = {**self.anchor, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        calls = []
        def get(role, *args, **kwargs):
            self.assertEqual(role, "reader")
            low, high = map(int, args[args.index("--range") + 1].split("=")[1].split("-"))
            calls.append((low, high))
            Path(args[-1]).write_bytes(data[low:high+1])
            return {"ContentRange": f"bytes {low}-{high}/{len(data)}", "ContentLength": high-low+1}
        target = self.work / "assembled.enc"
        with patch("app.ru_recovery.QUOTA_READ_CHUNK", 7), patch.object(store, "_profile_api", side_effect=get):
            store._download_ranges(point, target)
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(sorted(calls), [(low, min(low+7,len(data))-1) for low in range(0,len(data),7)])
        self.assertFalse(list(self.work.glob("s3-ranges-*")))

    def test_ranged_failure_or_wrong_range_never_exposes_an_assembled_archive(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        for failure in ("network", "wrong_range", "wrong_size"):
            def get(role,*args,**kwargs):
                if failure == "network": raise S3RequestError("connection_reset")
                Path(args[-1]).write_bytes(b"x" * self.anchor["size"])
                return {"ContentRange": "invalid" if failure == "wrong_range" else f"bytes 0-{self.anchor['size']-1}/{self.anchor['size']}",
                        "ContentLength": 0 if failure == "wrong_size" else self.anchor["size"]}
            target = self.work / "never-publish.enc"
            with self.subTest(failure=failure), patch.object(store,"_profile_api",side_effect=get), self.assertRaises(BackupError):
                store._download_ranges(self.anchor, target)
            self.assertFalse(target.exists())
            self.assertFalse(list(self.work.glob("s3-ranges-*")))

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.store = QuotaBucket()
        self.archive = self.work / "ravuna-recovery-20261115T000000000000Z.tar.gz.enc"
        self.archive.write_bytes(b"candidate")
        self.anchor, self.oldest = self.store.catalog["points"]

    def attempt(self, local=None, remote=None, factory=None, *, allow_reduced_redundancy=True):
        def check(kind, path, digest):
            self.store.events.append(kind)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

        return rotate(self.store, self.work, factory or (lambda: self.archive),
                      local or (lambda *a: check("local", *a)),
                      remote or (lambda *a: check("remote", *a)),
                      lambda: datetime(2026, 11, 15, tzinfo=timezone.utc), "2026-11-15",
                      allow_reduced_redundancy=allow_reduced_redundancy)

    @staticmethod
    def fail(*_args):
        raise BackupError("failed restore")

    def test_success_uses_anchor_then_independent_read_and_keeps_two(self):
        self.assertEqual(self.attempt()["verified_points"], 2)
        self.assertEqual(self.store.events, ["local", "download", "retire", "upload", "download", "remote"])
        self.assertEqual(self.store.catalog["points"][1], self.anchor)
        self.assertEqual(len(self.store.data), 2)

    def test_bad_candidate_or_insufficient_capacity_never_deletes(self):
        with self.assertRaises(BackupError):
            self.attempt(local=self.fail)
        with patch("app.ru_quota_rotation.QUOTA", 1), self.assertRaises(BackupError):
            self.attempt()
        self.assertTrue(self.store.find(self.oldest))
        self.assertNotIn("retire", self.store.events)

    def test_bad_anchor_never_deletes(self):
        self.store.data[object_key(self.anchor)] = b"broken"
        with self.assertRaises(BackupError):
            self.attempt()
        self.assertTrue(self.store.find(self.oldest))

    def test_upload_failure_preserves_anchor_and_retries_without_second_delete(self):
        self.store.fail_upload = True
        with self.assertRaises(BackupError):
            self.attempt()
        self.assertTrue(self.store.find(self.anchor))
        self.assertEqual(self.store.catalog["points"], [self.anchor])
        self.store.fail_upload = False
        self.assertEqual(self.attempt()["verified_points"], 2)
        self.assertEqual(self.store.events.count("retire"), 1)

    def test_pending_remote_restore_retries_without_reupload_or_schedule_credit(self):
        with self.assertRaises(BackupError):
            self.attempt(remote=self.fail)
        self.assertEqual(self.store.catalog["points"], [self.anchor])
        self.assertEqual(self.attempt(factory=self.fail)["verified_points"], 2)
        self.assertEqual(self.store.events.count("upload"), 1)
        self.assertIsNone(self.store.catalog["scheduled_day"])

    def test_watchdog_accepts_scheduled_proof_not_manual_success(self):
        self.attempt()
        watchdog_time = datetime(2026, 11, 15, 2, 5, tzinfo=timezone.utc)
        quota_watchdog(self.store, self.work, now=watchdog_time)
        self.store.catalog["scheduled_day"] = None
        before = list(self.store.events)
        with self.assertRaisesRegex(BackupError, "Scheduled quota recovery is missing"):
            quota_watchdog(self.store, self.work, now=watchdog_time)
        self.assertEqual(self.store.events, before)

    def test_catalog_updates_use_conditional_create_not_overwrite(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        with patch.object(store, "_profile_api") as api:
            self.assertEqual(store.put_catalog(self.store.catalog, 7, self.work), 8)
        self.assertIn("ravuna/quota/journal/00000008.json", api.call_args.args)
        self.assertEqual(api.call_args.args[-2:], ("--if-none-match", "*"))

    def test_retry_failed_archive_put_reuses_exact_conditional_request(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        with (patch.object(store, "_profile_api", side_effect=[S3RequestError("upstream_5xx"), {}]) as api,
              patch.object(store, "find", return_value=None) as find,
              patch("app.ru_recovery.time.sleep") as pause):
            store.upload(self.anchor, self.archive)
        request = call("writer", "put-object", "--bucket", store.bucket,
                       "--key", object_key(self.anchor), "--body", self.archive, "--if-none-match", "*",
                       "--content-type", "application/octet-stream", timeout=1200)
        self.assertEqual(api.call_args_list, [request, request])
        find.assert_called_once_with(self.anchor)
        pause.assert_called_once()

    def test_ambiguous_put_uses_present_candidate_without_reupload(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        with (patch.object(store, "_profile_api", side_effect=S3RequestError("read_timeout")) as api,
              patch.object(store, "find", return_value={"Size": self.anchor["size"]}),
              patch("app.ru_recovery.time.sleep") as pause):
            store.upload(self.anchor, self.archive)
        api.assert_called_once()
        pause.assert_not_called()

    def test_permanent_put_error_does_not_retry(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        with (patch.object(store, "_profile_api", side_effect=S3RequestError("access_denied")) as api,
              patch.object(store, "find") as find, self.assertRaises(S3RequestError)):
            store.upload(self.anchor, self.archive)
        api.assert_called_once()
        find.assert_not_called()

    def test_retryable_unknown_put_stops_after_two_attempts(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        with (patch.object(store, "_profile_api", side_effect=S3RequestError("unclassified")) as api,
              patch.object(store, "find", return_value=None) as find,
              patch("app.ru_recovery.time.sleep"), self.assertRaises(S3RequestError)):
            store.upload(self.anchor, self.archive)
        self.assertEqual(api.call_count, 2)
        self.assertEqual(find.call_count, 2)

    def test_delete_read_timeout_accepts_only_confirmed_absence_and_never_reissues(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        present = {"ETag": '"old"', "Size": self.oldest["size"]}
        err = S3RequestError("read_timeout")
        for observed in (None, present, S3RequestError("read_timeout")):
            with (self.subTest(observed=observed),
                  patch.dict("os.environ", {"RAVUNA_RU_QUOTA_DELETE_MODE": "single-writer"}),
                  patch.object(store, "find", side_effect=[present, present, observed]) as reader,
                  patch.object(store, "_profile_api", side_effect=err) as api):
                if observed is None:
                    store.discard_if_match(self.oldest)
                else:
                    with self.assertRaises(S3RequestError):
                        store.discard_if_match(self.oldest)
                self.assertEqual(reader.call_args_list, [call(self.oldest)] * 3)
                api.assert_called_once_with("rotator", "delete-object", "--bucket", store.bucket,
                                            "--key", object_key(self.oldest))

    def test_delete_access_denied_is_never_reconciled_as_success(self):
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        present = {"ETag": '"old"', "Size": self.oldest["size"]}
        with (patch.dict("os.environ", {"RAVUNA_RU_QUOTA_DELETE_MODE": "single-writer"}),
              patch.object(store, "find", return_value=present) as reader,
              patch.object(store, "_profile_api", side_effect=S3RequestError("access_denied")) as api,
              self.assertRaises(S3RequestError)):
            store.discard_if_match(self.oldest)
        self.assertEqual(reader.call_count, 2)
        api.assert_called_once()

    def test_interrupted_retirement_with_missing_target_does_not_delete_again(self):
        del self.store.data[object_key(self.oldest)]
        self.store.catalog.update(points=[self.anchor], retiring=self.oldest)
        observed = []
        store = QuotaS3("https://storage.example.test", "test-recovery", "test")
        with (patch.object(store, "find", side_effect=lambda p: {} if self.store.find(p) else None),
              patch.object(store, "_profile_api") as api,
              patch.object(self.store, "discard_if_match",
                           side_effect=lambda p: (observed.append(p), store.discard_if_match(p)))):
            out = self.attempt()
        self.assertEqual(observed, [self.oldest])
        api.assert_not_called()
        self.assertEqual(out, {"verified_points": 2, "scheduled_day": "2026-11-15"})
        self.assertEqual(self.store.catalog["points"][1], self.anchor)
        self.assertIsNone(self.store.catalog["retiring"])

    def test_safe_mode_does_not_stage_or_retire_when_two_points_survive(self):
        before = copy.deepcopy(self.store.catalog)
        with self.assertRaises(RecoveryCapacityHold):
            self.attempt(factory=self.fail, allow_reduced_redundancy=False)
        self.assertEqual(self.store.catalog, before)
        self.assertEqual(self.store.events, [])
        self.assertEqual(len(self.store.data), 2)

    def test_safe_mode_preserves_physically_present_retiring_point(self):
        self.store.catalog.update(points=[self.anchor], retiring=self.oldest)
        before = copy.deepcopy(self.store.catalog)
        with self.assertRaises(RecoveryCapacityHold):
            self.attempt(factory=self.fail, allow_reduced_redundancy=False)
        self.assertEqual(self.store.catalog, before)
        self.assertEqual(self.store.events, [])
        self.assertEqual(len(self.store.data), 2)

    def test_safe_mode_repairs_missing_point_without_any_delete(self):
        del self.store.data[object_key(self.oldest)]
        self.store.catalog.update(points=[self.anchor], retiring=self.oldest)
        out = self.attempt(allow_reduced_redundancy=False)
        self.assertEqual(out, {"verified_points": 2, "scheduled_day": "2026-11-15"})
        self.assertEqual(self.store.catalog["points"][1], self.anchor)
        self.assertNotIn("retire", self.store.events)

    def test_safe_mode_failed_upload_does_not_risk_anchor(self):
        del self.store.data[object_key(self.oldest)]
        self.store.catalog.update(points=[self.anchor])
        for reason in ("connection_reset", "read_timeout", "process_timeout"):
            with (self.subTest(reason=reason),
                  patch.object(self.store, "upload", side_effect=S3RequestError(reason)),
                  self.assertRaises(S3RequestError)):
                self.attempt(allow_reduced_redundancy=False)
            self.assertEqual(self.store.catalog["points"], [self.anchor])
            self.assertTrue(self.store.find(self.anchor))
            self.assertIsNone(self.store.catalog["scheduled_day"])
        self.assertNotIn("retire", self.store.events)

    @skipUnless(shutil.which("openssl"), "OpenSSL CLI required")
    def test_rotation_creates_real_ciphertext_and_restores_synthetic_data_twice(self):
        from tests.test_payments import PaymentTests

        fixture = PaymentTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.service.provider.close)
        (fixture.base / ".deploy-sha").write_text("a" * 40, encoding="ascii")
        phrase = "synthetic quota integration exercise only"
        export = export_migration(fixture.base, self.work, phrase)
        archive = self.work / export["archive"]
        summaries = []

        def restore(path, digest):
            manager = BackupManager(fixture.settings.database_path, path.parent, 14)
            with TemporaryDirectory(dir=self.work) as directory:
                summaries.append(_restore(manager, path.name, phrase, Path(directory) / "restore", digest))

        self.assertEqual(self.attempt(local=restore, remote=restore, factory=lambda: archive)["verified_points"], 2)
        self.assertEqual(len(summaries), 2)
        self.assertEqual(summaries[0], summaries[1])
        self.assertEqual(summaries[0]["counts"]["gallery_versions"], 2)
