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
    m.datetime.side_effect = datetime.datetime
    m.timedelta = datetime.timedelta


@pytest.mark.parametrize(
    "hour, minute, day",
    [(0, 30, 15), (7, 0, 16), (3, 0, 16)],
    ids=["before-window", "after-window", "mid-window"],
)
def test_next_run_time(hour, minute, day):
    now = _now_at(hour, minute)
    with patch("cache_warmer.scheduler.datetime") as m:
        _mock_datetime(m, now)
        with patch("cache_warmer.scheduler.random.randint", return_value=0):
            result = scheduler.next_run_time("Pacific/Auckland", "01:00", "06:00")
    assert result == datetime.datetime(2026, 1, day, 1, 0, tzinfo=now.tzinfo)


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
