import datetime
import random
import time
from zoneinfo import ZoneInfo


def next_run_time(
    timezone: str, window_start: str, window_end: str, last_day=None
) -> datetime.datetime:
    tz = ZoneInfo(timezone)
    now = datetime.datetime.now(tz)
    start = datetime.time.fromisoformat(window_start)
    end = datetime.time.fromisoformat(window_end)
    if start >= end:
        raise ValueError("expected a nonempty window within one day")
    date = now.date()
    if last_day:
        date = max(
            date, datetime.date.fromisoformat(last_day) + datetime.timedelta(days=1)
        )
    if date == now.date() and now.time() >= end:
        date += datetime.timedelta(days=1)
    low = max(now.timestamp(), datetime.datetime.combine(date, start, tz).timestamp())
    high = datetime.datetime.combine(date, end, tz).timestamp()
    return datetime.datetime.fromtimestamp(low + random.random() * (high - low), tz)


def sleep_until(target: datetime.datetime) -> None:
    delta = target.timestamp() - time.time()
    if delta > 0:
        time.sleep(delta)
