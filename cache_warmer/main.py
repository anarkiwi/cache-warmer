import argparse
import datetime
import fcntl
import json
import logging
import os
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.core import GaugeMetricFamily

from cache_warmer import acng, config, proxpi, registry, scheduler, windows

logger = logging.getLogger(__name__)
FAILURES = {"failed", "rate_limited", "unverified"}


def read_json(path):
    if path and Path(path).is_file():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    return {}


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(path)


def run_day(cfg, path, now):
    state = read_json(path)
    day = now.date().isoformat()
    if state.get("day", "") >= day:
        logger.info("Already started %s", day)
        return
    state.update(day=day, started=now.timestamp(), next_run=0)
    save(path, state)
    results = state.setdefault("results", {})
    for backend, job in [
        ("apt", acng.run),
        ("proxpi", proxpi.run),
        ("registry", registry.run),
        ("windows", windows.run),
    ]:
        if backend == "registry" and not cfg.docker_registry:
            continue
        if backend == "windows" and not cfg.windows_update:
            continue
        started = time.time()
        logger.info("Starting %s", backend)
        try:
            kwargs = {}
            if backend == "windows" and cfg.windows_update.msrt_x64 is True:
                kwargs["marker"] = path.with_name("msrt-x64.sha256")
            if cfg.demand_file and backend != "apt":
                data = read_json(cfg.demand_file)
                if started - data.get("timestamp", 0) > 86400:
                    raise ValueError("Missing or stale demand report")
                kwargs["demand"] = data[backend]
                if backend == "proxpi":
                    kwargs["recent"] = data["recent"]
            counts = dict(job(cfg, **kwargs))
        except Exception:
            logger.exception("%s failed", backend)
            counts = {"failed": 1}
        previous = results.get(backend, {})
        finished = time.time()
        ok = not any(counts.get(k) for k in FAILURES)
        results[backend] = {
            "counts": counts,
            "finished": finished,
            "duration": finished - started,
            "ok": int(ok),
            "success": finished if ok else previous.get("success", 0),
        }
        save(path, state)
        logger.info("%s finished in %.1fs: %s", backend, finished - started, counts)


class Metrics:
    def __init__(self, path, demand):
        self.path = path
        self.demand = demand

    def collect(self):
        state = read_json(self.path)
        report = read_json(self.demand)
        for key in ("started", "next_run"):
            yield GaugeMetricFamily(
                "cache_warmer_" + key + "_timestamp_seconds",
                key,
                value=state.get(key, 0),
            )
        yield GaugeMetricFamily(
            "cache_warmer_demand_timestamp_seconds",
            "Client traffic snapshot",
            value=report.get("timestamp", 0),
        )
        for key in ("finished", "duration", "success", "ok"):
            suffix = {
                "finished": "last_run_timestamp_seconds",
                "duration": "duration_seconds",
                "success": "last_success_timestamp_seconds",
                "ok": "success",
            }[key]
            metric = GaugeMetricFamily(
                "cache_warmer_" + suffix, key, labels=["backend"]
            )
            for backend, result in state.get("results", {}).items():
                metric.add_metric([backend], result[key])
            yield metric
        counts = GaugeMetricFamily(
            "cache_warmer_items", "Latest run by outcome", labels=["backend", "outcome"]
        )
        size = GaugeMetricFamily(
            "cache_warmer_warmed_bytes", "Verified payload bytes", labels=["backend"]
        )
        for backend, result in state.get("results", {}).items():
            for key, value in result["counts"].items():
                if key == "remaining":
                    yield GaugeMetricFamily(
                        "cache_warmer_registry_remaining",
                        "Hub quota remaining",
                        value=value,
                    )
                elif key == "bytes":
                    size.add_metric([backend], value)
                else:
                    counts.add_metric([backend, key], value)
        yield counts
        yield size
        for key, value in report.get("metrics", {}).items():
            yield GaugeMetricFamily("cache_warmer_" + key, key, value=value)


def main():  # pragma: no cover
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run today's jobs now unless already started",
    )
    args = parser.parse_args()
    cfg = config.load(os.environ.get("CONFIG_FILE", "/config/config.yaml"))
    path = Path(os.environ.get("STATE_FILE", "/state/status.json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    schedule = cfg.schedule
    tz = ZoneInfo(schedule.timezone)
    if not args.once:
        metrics = CollectorRegistry()
        metrics.register(Metrics(path, cfg.demand_file))
        start_http_server(9817, registry=metrics)
    while True:
        with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.once:
                run_day(cfg, path, datetime.datetime.now(tz))
                return
            state = read_json(path)
            now = datetime.datetime.now(tz)
            due = datetime.datetime.fromtimestamp(state.get("next_run", 0), tz)
            if (
                due.date() == now.date()
                and due <= now
                and now.time() < datetime.time.fromisoformat(schedule.window_end)
            ):
                run_day(cfg, path, now)
                state = read_json(path)
            if due <= now:
                due = scheduler.next_run_time(
                    schedule.timezone,
                    schedule.window_start,
                    schedule.window_end,
                    state.get("day"),
                )
                state["next_run"] = due.timestamp()
                save(path, state)
        logger.info("Next run at %s", due)
        scheduler.sleep_until(due)


if __name__ == "__main__":
    main()
