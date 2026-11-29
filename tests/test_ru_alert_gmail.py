from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from app.ru_alert_gmail import LABELS, TransportRejected, deliver
from app.ru_monitor import alert_event


class RuGmailAlertsTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.journal = self.root / 'test.sqlite3'
        self.client = Mock(owner='fixture-owner@gmail.com')
        self.client.token.return_value = 'test-token'

    def run_delivery(self, **kwargs):
        return deliver(self.root, self.journal, self.client, now=datetime.now(timezone.utc), **kwargs)

    def test_duplicate_failure_reuses_marker_and_provider_is_called_once(self):
        unit = 'ravuna-ru-recovery.service'
        first = alert_event(unit, self.root)
        self.assertEqual(first, alert_event(unit, self.root))
        self.assertEqual(self.run_delivery()['sent'], 1)
        self.assertEqual(self.run_delivery()['skipped'], 1)
        self.client.send.assert_called_once()
        mail = self.client.send.call_args.args[1]
        self.assertIn(LABELS['backup_failed'], str(mail['Subject']))
        self.assertEqual(mail['To'], self.client.owner)

    def test_ambiguous_transport_is_not_replayed(self):
        alert_event('photo-bot.service', self.root)
        self.client.send.side_effect = TimeoutError
        self.assertEqual(self.run_delivery()['uncertain'], 1)
        self.assertEqual(self.run_delivery()['uncertain'], 1)
        self.client.send.assert_called_once()

    def test_explicit_rejection_is_retried_and_tests_cannot_leak_into_automatic_sends(self):
        alert_event('ravuna-ru-alert-test.service', self.root)
        self.assertEqual(self.run_delivery()['sent'], 0)
        self.client.send.side_effect = [TransportRejected, None]
        self.assertEqual(self.run_delivery(test_only=True)['rejected'], 1)
        self.assertEqual(self.run_delivery(test_only=True)['sent'], 1)
        self.assertEqual(self.client.send.call_count, 2)
