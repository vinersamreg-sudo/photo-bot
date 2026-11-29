from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from app.backup import BackupError
from app.ru_backup_status import Attempt, alert_context, recovery_alert_text
from app.ru_monitor import alert_event, send_max_once
from app.ru_recovery import QuotaS3, S3RequestError, quota_watchdog


class WatchdogRangeTests(TestCase):
    def setUp(self):
        self.store = QuotaS3('https://example.com', 'ravuna-private', 'ru-1')
        self.store.watchdog_range_retry = True
        self.point = {'name': 'ravuna-recovery-20261128T230015998215Z.tar.gz.enc',
                      'size': 6, 'sha256': 'a' * 64, 'verified_at': '2026-11-28T23:26:30+00:00'}

    def read(self, root, reason, *, twice=False, size_mismatch=False):
        counts = Counter()
        def fetch(*args, **_):
            lo, hi = map(int, args[args.index('--range')+1].split('=')[1].split('-'))
            part = args[-1]
            counts[lo] += 1
            if reason and lo == 2 and (counts[lo] == 1 or twice):
                part.write_bytes(b'S')
                raise S3RequestError(reason)
            self.assertFalse(part.exists())
            part.write_bytes(bytes(range(lo, hi+1)))
            return {'ContentRange': f'bytes {lo}-{hi}/6', 'ContentLength': 1 if size_mismatch else hi-lo+1}
        with patch('app.ru_recovery.QUOTA_READ_CHUNK', 2), patch.object(self.store, '_profile_api', side_effect=fetch):
            try:
                self.store._download_ranges(self.point, root/'out')
            finally:
                self.counts = counts

    def test_retry_only_the_failed_part(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.read(root, 'connection_reset')
            self.assertEqual(self.counts, {0: 1, 2: 2, 4: 1})
            self.assertEqual((root/'out').read_bytes(), bytes(range(6)))

    def test_persistent_transport_or_access_errors_remain_fail_closed(self):
        for reason, tries in [('connection_reset', 2), ('access_denied', 1), ('quota', 1)]:
            with self.subTest(reason=reason), TemporaryDirectory() as tmp:
                root = Path(tmp)
                with self.assertRaises(S3RequestError):
                    self.read(root, reason, twice=True)
                self.assertEqual(self.counts[2], tries)
                self.assertFalse((root/'out').exists())

    def test_corrupt_range_is_not_retried(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(BackupError, 'range response mismatch'):
                self.read(Path(tmp), None, size_mismatch=True)
            self.assertTrue(all(n == 1 for n in self.counts.values()))

    def test_watchdog_cli_attempts_are_bounded_without_changing_daily(self):
        with patch('app.ru_recovery.subprocess.run', return_value=Mock(returncode=0, stdout=b'')) as cli:
            self.store._run('get-object', '--range', 'bytes=0-1')
            self.assertEqual(cli.call_args.kwargs['env']['AWS_MAX_ATTEMPTS'], '1')
            self.store.watchdog_range_retry = False
            self.store._run('get-object', '--range', 'bytes=0-1')
            self.assertNotIn('env', cli.call_args.kwargs)

    def test_equal_size_corruption_fails_watchdog(self):
        import hashlib
        with TemporaryDirectory() as tmp:
            old = {**self.point, 'name': 'ravuna-recovery-20261127T230015998215Z.tar.gz.enc',
                   'verified_at': '2026-11-27T23:26:30+00:00'}
            new = {**self.point, 'sha256': hashlib.sha256(b'123456').hexdigest()}
            self.store.get_catalog = Mock(return_value=({'points': [new, old], 'pending': None,
                      'retiring': None, 'scheduled_day': '2026-11-29'}, 1))
            self.store.download = Mock(side_effect=lambda _, p: p.write_bytes(b'123457'))
            with self.assertRaisesRegex(BackupError, 'unreadable point'):
                quota_watchdog(self.store, Path(tmp), now=datetime(2026, 11, 29, 2, 5, tzinfo=timezone.utc))


class WatchdogAlertTests(TestCase):
    def test_real_event_categories_and_no_false_stale_alert(self):
        cases = [
            ('freshness', BackupError('Scheduled quota recovery is missing, stale or incomplete'), 'backup_stale_or_incomplete'),
            ('freshness', BackupError('Quota watchdog catalog is incomplete'), 'backup_watchdog_failed'),
            ('storage_preflight', S3RequestError('connection_reset'), 'backup_s3_unavailable'),
            ('s3_readback', S3RequestError('connection_reset'), 'backup_readback_failed'),
            ('archive_integrity', BackupError('Quota watchdog found an unreadable point'), 'backup_archive_integrity'),
            ('object_inventory', BackupError('Quota recovery object is missing'), 'backup_archive_missing'),
            ('object_inventory', BackupError('Quota recovery object size mismatch'), 'backup_archive_integrity'),
            ('storage_preflight', BackupError('RU recovery disk headroom is below 16 GiB'), 'backup_insufficient_capacity'),
        ]
        for stage, exc, expected in cases:
            with self.subTest(expected=expected), TemporaryDirectory() as tmp:
                now = datetime.now(timezone.utc)
                path = Path(tmp)/'attempt-watchdog.json'
                a = Attempt('watchdog', now, path); a.enter(stage); a.finish(exc)
                event = alert_event('ravuna-ru-recovery-watchdog.service', tmp, status_path=path)
                self.assertEqual(event['kind'], expected)
                client = Mock()
                self.assertTrue(send_max_once(client, Path(tmp)/'dispatch.sqlite3', event))
                self.assertEqual('Нет свежей' in client.send.call_args.args[0], expected == 'backup_stale_or_incomplete')

    def test_snapshot_restore_and_publication_are_distinct_and_bound(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime.fromisoformat('2026-11-29T02:06:30+00:00')
            d = Attempt('daily', now, root/'attempt-daily.json')
            w = Attempt('watchdog', now, root/'attempt-watchdog.json')
            digest = 'a'*64
            d.restore_completed({'backup_timestamp':'2026-11-28T23:00:15.998215+00:00'},
                                digest, datetime.fromisoformat('2026-11-28T23:25:36+00:00'))
            point = {'name':'ravuna-recovery-20261128T230015998215Z.tar.gz.enc',
                     'verified_at':'2026-11-28T23:26:30+00:00','sha256':digest}
            w.observe({'points':[point]})
            context = alert_context('watchdog', now, w.path)
            text = recovery_alert_text(context)
            for time in ('03:00:15','03:25:36','03:26:30', '30.11.2026 06:05:00'):
                self.assertIn(time, text)
            w.observe({'points':[{**point, 'sha256':'b'*64}]})
            self.assertNotIn('last_restore_completed_at', alert_context('watchdog', now, w.path))
            self.assertNotIn(digest, text)
