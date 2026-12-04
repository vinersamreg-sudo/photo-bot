import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.backup import BackupError
from app.ru_backup_status import Attempt, read_status, recovery_alert_text
from app.ru_monitor import alert_event
from app.ru_recovery import CapacityS3, S3RequestError


class CapacityDeadlineTests(TestCase):
    def setUp(self):
        state = self.enterContext(TemporaryDirectory())
        self.receipt = Path(state) / 'attempt-capacity.json'
        self.log = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, {'RAVUNA_RU_S3_READER_PROFILE': 'test-reader'}))
        self.t = 0.0
        self.enterContext(patch('app.ru_recovery.time.monotonic', side_effect=lambda: self.t))
        self.s3 = CapacityS3('https://example.com', 'test-bucket', 'ru-1', started=0)
        self.s3.attempt = Attempt('capacity', datetime.now(timezone.utc), self.receipt)

    def test_slow_page_requests_share_deadline_and_persist_before_execution(self):
        hits = []

        def fake_cli(cmd, *, timeout, env, **kwargs):
            operation = cmd[cmd.index('s3api') + 1]
            hits.append((operation, timeout))
            self.assertEqual(read_status(self.receipt)['status'], 'running')
            self.assertIn(operation, self.log.getvalue().splitlines()[-1])
            self.assertIn('--no-paginate', cmd)
            self.assertEqual(env['AWS_MAX_ATTEMPTS'], '1')
            self.assertEqual(cmd[cmd.index('--cli-read-timeout') + 1], '15')
            if len(hits) == 4:
                self.assertEqual(read_status(self.receipt)['stage'], 'capacity_object_inventory')
                self.assertIn('--continuation-token', cmd)
                self.t += timeout
                raise subprocess.TimeoutExpired(cmd, timeout)
            self.t += 20
            response = {'Contents': [{'Size': 123}], 'IsTruncated': True,
                        'NextContinuationToken': 'opaque-marker'} if len(hits) == 3 else {}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(response).encode(), b'')

        with patch('app.ru_recovery.subprocess.run', side_effect=fake_cli):
            self.s3.ensure_bounded()
            self.assertEqual(self.s3._uploads(), [])
            with self.assertRaises(S3RequestError) as caught:
                self.s3.usage()
            self.assertEqual(caught.exception.reason, 'capacity_deadline')
            self.s3.attempt.finish(caught.exception)
            self.assertEqual(read_status(self.receipt)['reason'], 'capacity_deadline')
        self.assertEqual(hits, [('get-bucket-versioning', 22), ('list-multipart-uploads', 22),
                               ('list-objects-v2', 22), ('list-objects-v2', 12)])
        self.assertNotIn('opaque-marker', self.log.getvalue())

    def test_single_network_retry_total_and_safe_logs(self):
        reset = subprocess.CompletedProcess([], 255, b'', b'connection reset by peer SECRET')
        ok = subprocess.CompletedProcess([], 0, b'{}', b'')
        with patch('app.ru_recovery.subprocess.run', side_effect=[reset, ok, reset]) as cli:
            self.s3.ensure_bounded()
            with self.assertRaises(S3RequestError) as caught:
                self.s3._uploads()
            self.assertEqual(caught.exception.reason, 'connection_reset')
            self.s3.attempt.finish(caught.exception)
            self.assertEqual(cli.call_count, 3)
        self.assertIn('"attempt": 2', self.log.getvalue())
        self.assertNotIn('SECRET', self.log.getvalue())
        self.assertEqual(read_status(self.receipt)['reason'], 'transport')

    def test_request_timeout_is_retried_once_and_classified(self):
        with patch('app.ru_recovery.subprocess.run', side_effect=subprocess.TimeoutExpired([], 22)) as cli:
            with self.assertRaises(S3RequestError) as caught:
                self.s3._uploads()
            self.assertEqual(cli.call_count, 2)
            self.s3.attempt.finish(caught.exception)
        self.assertEqual(read_status(self.receipt)['reason'], 'capacity_request_timeout')

    def test_slow_child_process_is_actually_terminated(self):
        self.s3.cli = [sys.executable, '-c', 'import time; time.sleep(10)']
        self.s3.REQUEST_SECONDS = 0.12
        with self.assertRaises(S3RequestError) as caught:
            self.s3.ensure_bounded()
        self.assertEqual(caught.exception.reason, 'process_timeout')
        self.assertEqual(self.log.getvalue().count('"failure_class": "process_timeout"'), 2)

    def test_denial_and_write_requests_are_not_retried(self):
        response = subprocess.CompletedProcess([], 255, b'', b'AccessDenied')
        with patch('app.ru_recovery.subprocess.run', return_value=response) as cli:
            with self.assertRaises(BackupError):
                self.s3._profile_api('writer', 'delete-object')
            with self.assertRaises(S3RequestError):
                self.s3.ensure_bounded()
            self.assertEqual(cli.call_count, 1)


class CapacitySystemdAlertTests(TestCase):
    unit = 'ravuna-ru-storage-capacity.service'

    def test_forced_stop_uses_only_the_matching_invocation(self):
        for result, reason, same in [
            ('timeout', 'systemd_timeout', True),
            ('signal', 'systemd_signal', True),
            ('timeout', 'systemd_timeout', False),
        ]:
            with self.subTest(result=result, same=same), TemporaryDirectory() as state:
                path = Path(state) / 'attempt-capacity.json'
                with patch.dict(os.environ, {'INVOCATION_ID': 'a' * 32}):
                    a = Attempt('capacity', datetime.now(timezone.utc), path)
                    a.enter('capacity_multipart_inventory')
                event_env = {'MONITOR_UNIT': self.unit, 'MONITOR_SERVICE_RESULT': result,
                             'MONITOR_EXIT_CODE': 'killed', 'MONITOR_EXIT_STATUS': 'TERM',
                             'MONITOR_INVOCATION_ID': ('a' if same else 'b') * 32}
                with patch.dict(os.environ, event_env):
                    recovery = alert_event(self.unit, state, status_path=path)['recovery']
                self.assertTrue(recovery['current_failure'])
                self.assertEqual(recovery['reason'], reason)
                self.assertEqual(recovery['stage'], 'capacity_multipart_inventory' if same else 'unknown')
                self.assertEqual('ListMultipartUploads' in recovery_alert_text(recovery), same)
                self.assertNotIn('a' * 32, json.dumps(recovery))

    def test_another_units_environment_cannot_relabel_the_probe(self):
        with TemporaryDirectory() as state, patch.dict(os.environ, {
            'INVOCATION_ID': 'a' * 32, 'MONITOR_INVOCATION_ID': 'a' * 32,
            'MONITOR_UNIT': 'other.service', 'MONITOR_SERVICE_RESULT': 'timeout',
        }):
            path = Path(state) / 'attempt-capacity.json'
            a = Attempt('capacity', datetime.now(timezone.utc), path)
            a.enter('capacity_multipart_inventory')
            recovery = alert_event(self.unit, state, status_path=path)['recovery']
            self.assertFalse(recovery['current_failure'])
            self.assertEqual(recovery['stage'], 'unknown')
            self.assertEqual(recovery['reason'], 'unknown')
