from datetime import datetime, timedelta, timezone

import pytest

from miloco_cli.commands.time_compute import compute_anchor


@pytest.mark.parametrize(
    "tz,now,amount,unit,expected",
    [
        # Spring forward: 02:00 -> 03:00 in New York.
        ("America/New_York", "2026-03-08T01:30:00-05:00", 1, "hours", "2026-03-08T03:30:00-04:00"),
        ("America/New_York", "2026-03-08T01:30:00-05:00", 60, "minutes", "2026-03-08T03:30:00-04:00"),
        ("America/New_York", "2026-03-08T03:30:00-04:00", -1, "hours", "2026-03-08T01:30:00-05:00"),
        # Fall back: both instances of the repeated hour must remain distinct.
        ("America/New_York", "2026-11-01T01:30:00-04:00", 60, "minutes", "2026-11-01T01:30:00-05:00"),
        ("America/New_York", "2026-11-01T01:30:00-05:00", -60, "minutes", "2026-11-01T01:30:00-04:00"),
        ("America/New_York", "2026-11-01T00:30:00-04:00", 2, "hours", "2026-11-01T01:30:00-05:00"),
        # A 30-minute DST transition.
        ("Australia/Lord_Howe", "2026-10-04T01:45:00+10:30", 30, "minutes", "2026-10-04T02:45:00+11:00"),
        # Controls without a transition.
        ("Asia/Shanghai", "2026-03-08T01:30:00+08:00", 1.5, "hours", "2026-03-08T03:00:00+08:00"),
        ("America/New_York", "2026-03-08T01:30:00-05:00", 0, "minutes", "2026-03-08T01:30:00-05:00"),
        # Calendar units keep the local wall-clock time.
        ("America/New_York", "2026-03-07T09:00:00-05:00", 1, "days", "2026-03-08T09:00:00-04:00"),
        ("America/New_York", "2026-03-07T09:00:00-05:00", 1, "weeks", "2026-03-14T09:00:00-04:00"),
        ("America/New_York", "2026-02-08T09:00:00-05:00", 1, "months", "2026-03-08T09:00:00-04:00"),
    ],
)
def test_add_across_dst(monkeypatch, tz, now, amount, unit, expected):
    monkeypatch.setenv("MILOCO_TIMEZONE", tz)
    result = compute_anchor(now, {"kind": "add", "amount": amount, "unit": unit})
    assert result == {"ok": True, "iso": expected}
    if unit in ("hours", "minutes"):
        delta = timedelta(**{unit: amount})
        assert datetime.fromisoformat(result["iso"]).astimezone(timezone.utc) == (
            datetime.fromisoformat(now).astimezone(timezone.utc) + delta
        )
