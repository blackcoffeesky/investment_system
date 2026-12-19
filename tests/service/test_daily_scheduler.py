"""The systemd trigger uses the same authenticated HTTP admission and lock as Web."""
import importlib
from datetime import datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from service.ops.watchdog import run_age


def test_watchdog_uses_elapsed_24h_and_clamped_calendar_months():
    tz = ZoneInfo("Asia/Shanghai")
    now = datetime(2027, 5, 31, 21, 0, tzinfo=tz)
    assert run_age(None, now=now) == (None, False, False)
    def flags(mark):
        return run_age({"started_at": mark}, now=now)[1:]
    assert flags("2027-05-30T21:00:00+08:00") == (False, False)
    assert flags("2027-05-30T20:59:59+08:00") == (True, False)
    assert flags("2027-02-28T21:00:00+08:00") == (True, False)
    assert flags("2027-02-28T20:59:59+08:00") == (True, True)


def test_scheduled_admission_never_runs_when_web_lock_or_ack_pending():
    app = importlib.import_module("service.app")
    mgr = Mock()
    mgr.status.return_value = {"fetch": {"state": "done"}}
    thread = Mock()
    with (patch.object(app, "_manager", return_value=mgr),
          patch.object(app.threading, "Thread", return_value=thread)):
        mgr.has_unacked.return_value = True
        assert not app._start_run("scheduled")
        thread.start.assert_not_called()
        assert app.RUN_LOCK.acquire(blocking=False)
        try:
            assert not app._start_run("scheduled")
        finally:
            app.RUN_LOCK.release()

        mgr.has_unacked.return_value = False
        assert app._start_run("scheduled")
        try:
            thread.start.assert_called_once_with()
            assert not app.RUN_LOCK.acquire(blocking=False)
        finally:
            app.RUN_LOCK.release()


def test_existing_web_endpoint_gates_loopback_and_preserves_manual_start():
    app = importlib.import_module("service.app")
    with (patch.object(app, "TOKEN", ""), patch.object(app, "_start_run", return_value=True) as start,
          TestClient(app.app) as remote, TestClient(app.app, client=("127.0.0.1", 42000)) as local):
        assert remote.post("/task/run", data={"mode": "scheduled"}, follow_redirects=False).status_code == 403
        start.assert_not_called()
        assert local.post("/task/run", data={"mode": "scheduled"}, follow_redirects=False).status_code == 303
        start.assert_called_once_with("scheduled")
        assert remote.post("/task/run", data={"mode": "run"}, follow_redirects=False).status_code == 303
        start.assert_called_with("run")
        assert remote.post("/task/run", data={"mode": "typo"}, follow_redirects=False).status_code == 400
