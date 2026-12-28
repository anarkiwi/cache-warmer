import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from cache_warmer import scheduler


def _now_at(hour, minute, tz_name="Pacific/Auckland"):
    tz = ZoneInfo(tz_name)
    return datetime.datetime(2026, 1, 15, hour, minute, tzinfo=tz)


def _mock_datetime(m, fixed_now):
    m.datetime.now.return_value = fixed_now
    m.datetime.combine = datetime.datetime.combine
    m.datetime.fromtimestamp = datetime.datetime.fromtimestamp
    m.time = datetime.time
    m.date = datetime.date
    m.timedelta = datetime.timedelta


@pytest.mark.parametrize(
    "hour, minute, day",
    [(0, 30, 15), (7, 0, 16), (3, 0, 15)],
    ids=["before-window", "after-window", "mid-window"],
)
def test_next_run_time(hour, minute, day):
    now = _now_at(hour, minute)
    with patch("cache_warmer.scheduler.datetime") as m:
        _mock_datetime(m, now)
        with patch("cache_warmer.scheduler.random.random", return_value=0):
            result = scheduler.next_run_time("Pacific/Auckland", "01:00", "06:00")
    assert result == datetime.datetime(
        2026, 1, day, 3 if hour == 3 else 1, 0, tzinfo=now.tzinfo
    )


def test_sleep_until_in_past_does_not_sleep():
    tz = ZoneInfo("Pacific/Auckland")
    past = datetime.datetime(2020, 1, 1, 0, 0, tzinfo=tz)
    with patch("cache_warmer.scheduler.time.sleep") as mock_sleep:
        scheduler.sleep_until(past)
    mock_sleep.assert_not_called()


def test_sleep_until_future_sleeps():
    tz = ZoneInfo("Pacific/Auckland")
    future = datetime.datetime.now(tz) + datetime.timedelta(seconds=60)
    with patch("cache_warmer.scheduler.time.sleep") as mock_sleep:
        scheduler.sleep_until(future)
    mock_sleep.assert_called_once()
    assert mock_sleep.call_args.args[0] > 0


def test_restart_during_window():
    now = _now_at(2, 0)
    with patch("cache_warmer.scheduler.datetime") as clock:
        _mock_datetime(clock, now)
        due = scheduler.next_run_time(
            "Pacific/Auckland", "01:00", "06:00", "2026-01-15"
        )
        assert due.day == 16 and 1 <= due.hour < 6
        with pytest.raises(ValueError):
            scheduler.next_run_time("UTC", "07:00", "02:00")
