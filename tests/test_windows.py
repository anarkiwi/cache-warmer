from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cache_warmer import config, windows
from cache_warmer.windows import SLICE

HOST = "1d.tlu.dl.delivery.mp.microsoft.com"
PATH = "/filestreamingservice/files/12345678-abcd-abcd-1234-0123456789ab"
CAB = f"/d/msdownload/update/software/2026/12/test_{'a' * 40}.cab"
FILE = {"host": HOST, "path": PATH, "size": SLICE + 4, "seen": [0]}


def _config(**options):
    return SimpleNamespace(
        windows_update=config.WindowsUpdateConfig("http://cache:3129", **options)
    )


def _response(status="MISS", body=b"data", code=206):
    response = MagicMock(status=code)
    response.getheader.side_effect = {
        "Content-Range": f"bytes {SLICE}-{SLICE+3}/{SLICE+4}",
        "Content-Length": "4",
        "X-Cache": status,
    }.get
    response.read.return_value = body
    response.__enter__.return_value = response
    return response


@pytest.fixture(name="cache")
def _cache(monkeypatch):
    cache = MagicMock()
    monkeypatch.setattr(windows, "HTTPConnection", cache)
    return cache


def test_slice_coverage_and_rank():
    bigger = {**FILE, "size": 7 * SLICE, "seen": [4, 0, 4]}
    gaps = windows._gaps([bigger, FILE, {**bigger, "seen": [2]}])
    assert [(key[2], start, end) for _, _, key, start, end in gaps] == [
        (SLICE + 4, 1, 2),
        (7 * SLICE, 1, 2),
        (7 * SLICE, 3, 4),
        (7 * SLICE, 5, 7),
    ]
    assert not windows._gaps([{**FILE, "seen": [0, 1]}])


def test_download_and_verify(cache):
    cache.return_value.getresponse.side_effect = [_response(), _response("HIT")]
    assert windows.run(_config(budget_bytes=4), [FILE]) == {"warmed": 1, "bytes": 4}
    assert cache.call_args.args == ("cache:3129",)
    assert cache.return_value.request.call_count == 2
    cache.return_value.request.assert_called_with(
        "GET",
        PATH,
        headers={
            "Host": HOST,
            "User-Agent": "cache-warmer/windows",
            "Range": f"bytes={SLICE}-{SLICE+3}",
        },
    )


def test_seed_and_daily_budget(tmp_path, cache):
    file = tmp_path / "config.yaml"
    file.write_text(
        "schedule: {timezone: UTC, window_start: '01:00', window_end: '02:00'}\n"
        "apt_cacher_ng: {url: 'http://apt'}\n"
        "proxpi: {url: 'http://pip', cache_dir: /cache}\n"
        "windows_update:\n"
        "  url: http://cache:3129\n"
        f"  budget_bytes: {SLICE}\n"
        "  seeds:\n"
        "    - host: download.windowsupdate.com\n"
        f"      path: {CAB}\n"
        f"      size: {SLICE + 1}\n",
        encoding="utf-8",
    )
    first = _response("HIT", b"x" * SLICE)
    first.getheader.side_effect = {
        "Content-Range": f"bytes 0-{SLICE-1}/{SLICE+1}",
        "Content-Length": str(SLICE),
        "X-Cache": "HIT",
    }.get
    cache.return_value.getresponse.return_value = first
    assert windows.run(config.load(file)) == {"cached": 1, "deferred": 1}
    cache.return_value.request.assert_called_once()
    assert cache.return_value.request.call_args.args == ("GET", CAB)


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "download.windowsupdate.com.example.org"},
        {"path": PATH + "?token=secret"},
        {"path": CAB.replace("software", "..")},
        {"size": 0},
        {"seen": [2]},
        {"seen": [-1]},
    ],
)
def test_reject_invalid_inputs(changes, cache):
    with pytest.raises(ValueError):
        windows.run(_config(budget_bytes=SLICE), [{**FILE, **changes}])
    cache.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [_response(code=302), _response(code=200), _response(body=b""), OSError()],
)
def test_failed_response(cache, response):
    cache.return_value.getresponse.side_effect = [response]
    assert windows.run(_config(budget_bytes=SLICE), [FILE]) == {"failed": 1}
    assert cache.call_count == 1


@pytest.mark.parametrize("retry", [_response(), _response("HIT", b"oops")])
def test_require_matching_hit(cache, retry):
    cache.return_value.getresponse.side_effect = [_response(), retry]
    assert windows.run(_config(budget_bytes=SLICE), [FILE]) == {"unverified": 1}


def test_no_time_remaining(cache):
    assert windows.run(_config(budget_bytes=SLICE, timeout_seconds=0), [FILE]) == {
        "deferred": 1
    }
    cache.assert_not_called()
