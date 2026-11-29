from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from app.backup import BackupError
from app.ru_recovery import capacity_exit, scheduled_quota_run, _scheduled_day
from app.ru_monitor import alert_event


class Night(TestCase):
    start = datetime(2026,11,24,0,30,5,tzinfo=timezone.utc)
    def store(self, day):
        s = Mock()
        s.get_catalog.return_value=({"points":[{"size":10, "name":None,"sha256":h*64,
            "verified_at":"2026-11-23T23:30:23+00:00"} for h in "ab"],
            "scheduled_day":day, "retiring":None, "pending":None},1)
        s._uploads.return_value=[]
        return s
    def test_0430_bus_fallback_reads_timer_not_wall_clock(self):
        for midnight, expected in [(self.start-timedelta(seconds=5),"2026-11-24"),
                                   (self.start-timedelta(minutes=90),None)]:
            completed=SimpleNamespace(stdout=f"t {int(midnight.timestamp()*1_000_000)}")
            with patch.dict(os.environ,{},clear=True),patch("app.ru_recovery.subprocess.run",return_value=completed):
                self.assertEqual(_scheduled_day(self.start),expected)
    def test_0430_after_success_never_rotates_even_without_trigger_details(self):
        rotate=Mock(side_effect=AssertionError)
        with patch("app.ru_recovery._scheduled_day",side_effect=AssertionError):
            out=scheduled_quota_run(self.store("2026-11-24"),".",rotate,True,self.start)
        self.assertTrue(out["already_verified"])
        rotate.assert_not_called()
    def test_0430_requires_proof_to_retry_failed_primary(self):
        rotate=Mock(return_value={"scheduled_day":"2026-11-24"})
        with patch("app.ru_recovery._scheduled_day",return_value=None), self.assertRaises(BackupError):
            scheduled_quota_run(self.store("2026-11-23"),".",rotate,True,self.start)
        rotate.assert_not_called()
        with patch("app.ru_recovery._scheduled_day",return_value="2026-11-24"):
            scheduled_quota_run(self.store("2026-11-23"),".",rotate,True,self.start)
        rotate.assert_called_once_with("2026-11-24")
    def test_real_thresholds(self):
        for n,v in [(8999999999,0),(9000000000,90),(9162408150,90),(9500000000,95),(9900000000,99)]:
            self.assertEqual(capacity_exit(n),v)
    def test_escalations_and_unrelated_failures_not_muted(self):
        unit="ravuna-ru-storage-capacity.service"
        with TemporaryDirectory() as tmp:
            for code,kind in [("90","backup_quota_90"),("95","backup_quota_95"),("99","backup_quota_99"),
                              ("1","backup_storage_pressure_or_unavailable")]:
                with patch.dict(os.environ,dict(MONITOR_UNIT=unit,MONITOR_EXIT_CODE="exited",MONITOR_EXIT_STATUS=code)):
                    ev=alert_event(unit,tmp)
                    self.assertEqual(ev["kind"],kind)
                    self.assertEqual(alert_event(unit,tmp),ev)
            self.assertEqual(len(list(Path(tmp).glob("*.json"))),4)
