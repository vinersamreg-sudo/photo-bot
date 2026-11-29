from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from types import SimpleNamespace
import os
from concurrent.futures import ThreadPoolExecutor

from app.backup import BackupError
from app.ru_backup_status import (Attempt, alert_context, next_attempt,
                                  recovery_alert_text, safe_reason)
from app.ru_monitor import alert_event, send_max_once
from app.ru_recovery import scheduled_quota_run, _scheduled_day


class BackupStatusTests(TestCase):
    now = datetime(2026, 11, 26, 23, 0, 7, tzinfo=timezone.utc)

    def test_next_primary_and_catchup_across_midnight(self):
        for hour, minute, expected in [(22, 59, '2026-11-27T03:00:00+04:00'),
                                       (23, 0, '2026-11-27T04:30:00+04:00')]:
            self.assertEqual(next_attempt(self.now.replace(hour=hour, minute=minute)), expected)
        self.assertEqual(next_attempt(self.now.replace(hour=1)), '2026-11-27T03:00:00+04:00')

    def test_systemd255_cached_first_trigger_uses_fresh_actual_timer_property(self):
        stale = int(datetime(2026, 11, 24, 23, tzinfo=timezone.utc).timestamp() * 1_000_000)
        fresh = int(self.now.timestamp() * 1_000_000) - 1_000_000
        env = {'TRIGGER_UNIT': 'ravuna-ru-recovery.timer',
               'TRIGGER_TIMER_REALTIME_USEC': str(stale)}
        with patch.dict(os.environ, env, clear=True):
            for actual, expected in ((fresh, '2026-11-27'), (stale, None), (fresh+10_000_000, None)):
                with self.subTest(actual=actual), patch('app.ru_recovery.subprocess.run',
                        return_value=SimpleNamespace(stdout=f't {actual}')):
                    self.assertEqual(_scheduled_day(self.now), expected)
        with patch.dict(os.environ, {**env, 'TRIGGER_UNIT': 'other.timer'}, clear=True), \
                patch('app.ru_recovery.subprocess.run') as bus:
            self.assertIsNone(_scheduled_day(self.now))
            bus.assert_not_called()

    def test_failed_timer_preserves_last_restore_evidence_without_secret(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'status.json'
            attempt = Attempt('daily', self.now, path)
            attempt.observe({'points': [{'name': 'ravuna-recovery-20261124T230013859037Z.tar.gz.enc',
                                         'verified_at': '2026-11-24T23:24:15+00:00'},
                                        {'name': None, 'verified_at': '2026-11-24T00:59:21+00:00'}]})
            store = Mock()
            store.get_catalog.return_value = ({'points': [
                {'size': 10, 'name': None, 'sha256': h * 64,
                 'verified_at': '2026-11-24T23:24:15+00:00'} for h in 'ab'],
                'scheduled_day': '2026-11-25', 'pending': None, 'retiring': None}, 44)
            rotate = Mock()
            with patch('app.ru_recovery._scheduled_day', return_value=None):
                try:
                    scheduled_quota_run(store, tmp, rotate, True, self.now, attempt)
                    self.fail('Expected timer guard failure')
                except BackupError as exc:
                    attempt.finish(exc)
            rotate.assert_not_called()
            context = alert_context('daily', self.now, path)
            self.assertEqual(context['stage'], 'timer_guard')
            self.assertEqual(context['reason'], 'timer_evidence')
            self.assertEqual(context['verified_points'], 2)
            text = recovery_alert_text(context)
            for expected in ('25.11.2026 03:00:13', '27.11.2026 04:30:00', 'копий по журналу: 2'):
                self.assertIn(expected, text)
            attempt.finish(BackupError('SECRET_TOKEN customer@example.com'))
            self.assertNotIn('SECRET_TOKEN', path.read_text())
            self.assertNotIn('customer@example.com', path.read_text())

    def test_new_day_rotates_after_success_with_cached_first_activation(self):
        store = Mock()
        store.get_catalog.return_value = ({'points': [
            {'size': 10, 'name': None, 'sha256': h * 64,
             'verified_at': '2026-11-24T23:24:15+00:00'} for h in 'ab'],
            'scheduled_day': '2026-11-25', 'pending': None, 'retiring': None}, 44)
        rotate = Mock(return_value={'scheduled_day': '2026-11-27', 'verified_points': 2})
        env = {'TRIGGER_UNIT': 'ravuna-ru-recovery.timer',
               'TRIGGER_TIMER_REALTIME_USEC': str(int(datetime(2026, 11, 24, 23,
                    tzinfo=timezone.utc).timestamp() * 1_000_000))}
        fresh = int(self.now.timestamp() * 1_000_000) - 1_000_000
        with patch.dict(os.environ, env, clear=True), patch('app.ru_recovery.subprocess.run',
                return_value=SimpleNamespace(stdout=f't {fresh}')):
            result = scheduled_quota_run(store, '.', rotate, True, self.now)
        self.assertEqual(result['verified_points'], 2)
        rotate.assert_called_once_with('2026-11-27')

    def test_malformed_receipt_and_injected_values_are_not_rendered(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'status.json'
            for payload in ('invalid json', json.dumps({'version': 1, 'command': 'daily',
                            'stage': 'SECRET', 'reason': 'SECRET', 'verified_points': 'SECRET',
                            'last_verified_at': 'SECRET'}), json.dumps({'version': 1,
                            'command': 'daily', 'stage': {'SECRET': 1}, 'reason': ['SECRET']})):
                path.write_text(payload)
                path.chmod(0o600)
                text = recovery_alert_text(alert_context('daily', self.now, path))
                self.assertNotIn('SECRET', text)
                self.assertIn('27.11.2026 04:30:00', text)
            self.assertEqual(safe_reason(PermissionError('secret path'), 'archive_create'), 'permissions')
            self.assertNotIn('SECRET', recovery_alert_text('SECRET'))
            self.assertNotIn('SECRET', recovery_alert_text({'stage': ['SECRET'], 'reason': {'SECRET': 1}}))

    def test_watchdog_does_not_overwrite_daily_failure_context(self):
        with TemporaryDirectory() as tmp, patch('app.ru_backup_status.STATUS', Path(tmp) / 'status.json'):
            daily = Attempt('daily', self.now)
            daily.enter('timer_guard')
            daily.finish(BackupError('Scheduled rotation lacks fresh timer evidence'))
            watchdog = Attempt('watchdog', self.now)
            watchdog.enter('freshness')
            watchdog.finish(BackupError('Scheduled quota recovery is missing, stale or incomplete'))
            self.assertEqual(alert_context('daily', self.now)['reason'], 'timer_evidence')
            self.assertEqual(alert_context('watchdog', self.now)['reason'], 'stale')

    def test_parallel_parts_persist_only_one_phase_transition(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'status.json'
            attempt = Attempt('daily', self.now, path)
            with patch.object(attempt, 'save', wraps=attempt.save) as save:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    list(pool.map(attempt.enter, ['upload'] * 200))
                self.assertEqual(save.call_count, 1)
            self.assertEqual(json.loads(path.read_text())['stage'], 'upload')

    def test_enriched_critical_event_is_sent_once_and_unrelated_alert_unchanged(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'status.json'
            attempt = Attempt('daily', self.now, path)
            attempt.enter('archive_create')
            attempt.finish(PermissionError('SECRET'))
            event = alert_event('ravuna-ru-recovery.service', tmp, status_path=path)
            client = Mock()
            journal = Path(tmp) / 'dispatch.sqlite3'
            self.assertTrue(send_max_once(client, journal, event))
            self.assertTrue(send_max_once(client, journal, event))
            client.send.assert_called_once()
            text = client.send.call_args.args[0]
            self.assertIn('Этап: создание', text)
            self.assertIn('Следующая автоматическая попытка:', text)
            self.assertNotIn('SECRET', text)
            other = alert_event('photo-bot.service', tmp, status_path=path)
            self.assertNotIn('recovery', other)
