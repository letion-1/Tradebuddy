import os
import time
from datetime import datetime, timedelta, timezone

import pytest


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_first_scan_is_due_now_in_any_local_timezone(tmp_path, monkeypatch):
    """The first scan used a naive local time read as UTC, so east of UTC it waited hours."""
    monkeypatch.setenv("TZ", "Africa/Nairobi")   # UTC+3, where the bug showed up
    time.tzset()
    monkeypatch.setenv("TA_DEMO", "1")
    monkeypatch.setenv("TA_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("TA_LOG", str(tmp_path / "t.log"))
    try:
        from fastapi.testclient import TestClient
        from ta import api
        with TestClient(api.app) as c:
            st = c.get("/api/status").json()
            job = api.sched.get_job("scan")
            due = job.next_run_time if job and job.next_run_time else None
            # either already run, or due within a minute -- never hours away
            assert st["last_run"] or st["running"] or (
                due and due - datetime.now(timezone.utc) < timedelta(minutes=1))
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
