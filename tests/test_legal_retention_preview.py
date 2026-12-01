from datetime import datetime, timedelta, timezone
import unittest

from ops.ru.retention_legal_dry_run import disposition


class LegalRetentionPreviewTests(unittest.TestCase):
    def test_exact_boundaries_and_last_paid_service(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        free = start + timedelta(days=30)
        first_paid, last_paid = start + timedelta(days=1), start + timedelta(days=20)
        paid = last_paid + timedelta(days=180)
        tick = timedelta(microseconds=1)
        self.assertEqual(disposition(free - tick, start, [], start, (), None), "window_30_open")
        self.assertEqual(disposition(free, start, [], start, (), None), "eligible")
        self.assertEqual(disposition(paid - tick, start, [first_paid, last_paid], start, (), None), "window_180_open")
        self.assertEqual(disposition(paid, start, [first_paid, last_paid], start, (), None), "eligible")

    def test_protects_prior_deadline_trash_obligations_and_unknown_clocks(self):
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        start, future = now - timedelta(days=220), now + timedelta(days=1)
        for args, reason in (
            ((None, [], start, (), None), "start_unverified"),
            ((start, [], None, (), None), "prior_deadline_unverified"),
            ((start, [], start, (future,), None), "trash_protected"),
            ((start, [], future, (), None), "prior_deadline_later"),
            ((start, [], start, (), "payment_or_delivery_unverified"), "payment_or_delivery_unverified"),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(disposition(now, *args), reason)
