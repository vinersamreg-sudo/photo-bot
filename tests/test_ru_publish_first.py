from datetime import datetime, timezone
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from app.backup import BackupError, BackupManager
from app.ru_quota_rotation import PUBLICATION_QUOTA, RecoveryCapacityHold, object_key, publish_then_retire
from app.ru_recovery import _restore, capacity_exit, daily_quota_run, export_migration
from tests.test_ru_quota_rotation import QuotaBucket


class PublishFirstTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.store = QuotaBucket()
        self.store._uploads = lambda: []
        self.start = list(self.store.catalog["points"])
        self.archive = self.work / "ravuna-recovery-20261124T010000000000Z.tar.gz.enc"
        self.archive.write_bytes(b"fresh")
        self.day = "2026-11-24"

    def check(self, phase, file, digest):
        self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), digest)
        self.store.events.append(phase)

    def run_one(self, day=None, *, factory=None, remote=None, local=None):
        return publish_then_retire(self.store, self.work, factory or (lambda: self.archive),
            local or (lambda *args: self.check("local", *args)),
            remote or (lambda *args: self.check("restored", *args)),
            lambda: datetime(2026, 11, 24, tzinfo=timezone.utc), day)

    def intact(self):
        self.assertTrue(all(self.store.find(p) for p in self.start))
        self.assertNotIn("retire", self.store.events)

    def test_publish_and_read_catalog_before_delete(self):
        remove = self.store.discard_if_match
        def observe(p):
            self.assertEqual(len(self.store.data), 3)
            self.assertEqual(self.store.catalog["retiring"], self.start[1])
            self.assertEqual(p, self.start[1])
            self.assertEqual(self.store.catalog["points"][1], self.start[0])
            self.assertEqual(self.store.events, ["local", "upload", "download", "restored"])
            remove(p)
        with patch.object(self.store, "discard_if_match", side_effect=observe):
            self.assertEqual(self.run_one(self.day)["scheduled_day"], self.day)
        self.assertEqual(len(self.store.data), 2)
        self.assertIsNone(self.store.catalog["retiring"])
        self.assertIsNone(self.store.catalog["pending"])
        self.assertTrue(daily_quota_run(self.store, self.work, self.fail, self.day)["already_verified"])

    def test_no_space_no_delete_and_no_upload(self):
        with patch.object(self.store, "usage", return_value=PUBLICATION_QUOTA), self.assertRaises(RecoveryCapacityHold):
            self.run_one(self.day)
        self.intact()
        self.assertIsNone(self.store.catalog["pending"])
        self.assertNotIn("upload", self.store.events)

    def test_failed_upload_and_then_restore_retry_use_same_two_originals(self):
        self.store.fail_upload = True
        with self.assertRaises(BackupError):
            self.run_one(self.day)
        self.intact()
        self.store.fail_upload = False
        with self.assertRaises(TimeoutError):
            self.run_one(self.day, remote=lambda *a: (_ for _ in ()).throw(TimeoutError()))
        self.intact()
        self.assertEqual(len(self.store.data), 3)
        self.assertEqual(self.run_one(self.day, factory=self.fail)["scheduled_day"], self.day)
        self.assertEqual(self.store.events.count("retire"), 1)

    def test_corrupt_readback_does_not_retire_either_original(self):
        def corrupt(_p, dest):
            dest.write_bytes(b"wrong")
        with patch.object(self.store, "download", side_effect=corrupt), self.assertRaises(BackupError):
            self.run_one(self.day, remote=lambda *a: None)
        self.intact()
        self.assertIsNotNone(self.store.catalog["pending"])

    def test_lost_publication_ack_and_lost_delete_ack_are_recoverable(self):
        write = self.store.put_catalog
        def noack(new, seq, work):
            sequence = write(new, seq, work)
            if new["retiring"]:
                raise TimeoutError()
            return sequence
        with patch.object(self.store, "put_catalog", side_effect=noack), self.assertRaises(TimeoutError):
            self.run_one(self.day)
        self.intact()
        self.assertEqual(len(self.store.data), 3)
        remove = self.store.discard_if_match
        def lost(p):
            remove(p)
            raise TimeoutError()
        with patch.object(self.store, "discard_if_match", side_effect=lost), self.assertRaises(TimeoutError):
            self.run_one(self.day, factory=self.fail)
        self.assertEqual(len(self.store.data), 2)
        self.assertEqual(self.run_one(self.day, factory=self.fail)["scheduled_day"], self.day)
        self.assertEqual(self.store.events.count("upload"), 1)
        self.assertEqual(self.store.events.count("retire"), 1)

    def test_disappearing_survivor_blocks_retirement(self):
        with patch.object(self.store, "discard_if_match", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.run_one(self.day)
        del self.store.data[object_key(self.start[0])]
        with self.assertRaises(BackupError):
            self.run_one(self.day)
        self.assertTrue(self.store.find(self.start[1]))
        self.assertNotIn("retire", self.store.events)

    def test_resumed_yesterday_is_not_today(self):
        with self.assertRaises(TimeoutError):
            self.run_one("2026-11-23", remote=lambda *a: (_ for _ in ()).throw(TimeoutError()))
        self.archive = self.work / "ravuna-recovery-20261124T020000000000Z.tar.gz.enc"
        self.archive.write_bytes(b"today")
        r = daily_quota_run(self.store, self.work, lambda: self.run_one(self.day), self.day)
        self.assertEqual(r["scheduled_day"], self.day)
        self.assertEqual(self.store.events.count("upload"), 2)
        self.assertEqual(len(self.store.data), 2)

    def test_capacity_threshold_uses_active_quota(self):
        self.assertEqual(capacity_exit(9_162_408_150, PUBLICATION_QUOTA), 0)
        self.assertEqual(capacity_exit(18_000_000_000, PUBLICATION_QUOTA), 90)

    @skipUnless(shutil.which("openssl"), "OpenSSL CLI required")
    def test_full_synthetic_ciphertext_restore_before_retiring(self):
        from tests.test_payments import PaymentTests
        fixture = PaymentTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.service.provider.close)
        (fixture.base / ".deploy-sha").write_text("a" * 40, encoding="ascii")
        phrase = "synthetic publication recovery validation only"
        export = export_migration(fixture.base, self.work, phrase)
        proofs = []
        def restore(path, digest):
            manager = BackupManager(fixture.settings.database_path, path.parent, 14)
            with TemporaryDirectory(dir=self.work) as tmp:
                proofs.append(_restore(manager, path.name, phrase, Path(tmp) / "restore", digest))
            self.intact()
        self.run_one(self.day, factory=lambda: self.work / export["archive"], local=restore, remote=restore)
        self.assertEqual(len(proofs), 2)
        self.assertEqual(proofs[0], proofs[1])
        self.assertEqual(proofs[1]["counts"]["gallery_versions"], 2)
        self.assertEqual(len(self.store.data), 2)
