import datetime
from unittest.mock import Mock, patch

from prometheus_client import generate_latest

from cache_warmer import main


def test_once_per_day_and_failure_isolation(tmp_path):
    path = tmp_path / "state.json"
    data = tmp_path / "demand.json"
    cfg = Mock(demand_file=data)
    now = datetime.datetime.now(datetime.timezone.utc)
    main.save(
        data,
        {
            "timestamp": now.timestamp(),
            "proxpi": {"a": 1},
            "recent": ["b"],
            "registry": {},
            "windows": [{"size": 10}],
            "metrics": {"disk_bytes": 12},
        },
    )
    with (
        patch.object(main.acng, "run", side_effect=RuntimeError),
        patch.object(
            main.proxpi, "run", return_value={"success": 1, "bytes": 25}
        ) as pip,
        patch.object(main.windows, "run", return_value={"bytes": 10}) as windows,
        patch.object(
            main.registry, "run", return_value={"remaining": 2, "rate_limited": 3}
        ),
    ):
        main.run_day(cfg, path, now)
        main.run_day(cfg, path, now)
        windows.assert_called_once_with(cfg, demand=[{"size": 10}])
        pip.assert_called_once_with(cfg, demand={"a": 1}, recent=["b"])
    results = main.read_json(path)["results"]
    assert results["apt"]["ok"] == 0 and results["registry"]["ok"] == 0
    assert results["proxpi"]["success"] >= now.timestamp()
    text = generate_latest(main.Metrics(path, data)).decode()
    assert 'cache_warmer_warmed_bytes{backend="proxpi"} 25.0' in text
    assert "cache_warmer_registry_remaining 2.0" in text
    assert "cache_warmer_disk_bytes 12.0" in text
    assert 'cache_warmer_items{backend="apt",outcome="failed"} 1.0' in text


def test_missing_report_blocks_speculation(tmp_path):
    cfg = Mock(demand_file=tmp_path / "missing", docker_registry=None)
    path = tmp_path / "status"
    with (
        patch.object(main.acng, "run", return_value={"success": 5}),
        patch.object(main.proxpi, "run") as pip,
    ):
        main.run_day(cfg, path, datetime.datetime.now(datetime.timezone.utc))
    pip.assert_not_called()
    results = main.read_json(path)["results"]
    assert results["proxpi"]["ok"] == 0
    assert "registry" not in results
    assert results["windows"]["ok"] == 0
