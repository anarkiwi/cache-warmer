import urllib.error
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

import pytest
from packaging.version import Version

from cache_warmer import proxpi


def test_scan_cache_empty_dir(tmp_path):
    combos, sdists, files = proxpi.scan_cache(str(tmp_path))
    assert combos == {}
    assert sdists == set()
    assert files == set()


def test_scan_cache_nonexistent_dir():
    combos, sdists, files = proxpi.scan_cache("/nonexistent/path/xyz")
    assert combos == {}
    assert sdists == set()
    assert files == set()


def test_scan_cache_wheel(tmp_path):
    pkg_dir = tmp_path / "requests" / "packages"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "requests-2.32.0-py3-none-any.whl").touch()

    combos, _, files = proxpi.scan_cache(str(tmp_path))
    assert "requests-2.32.0-py3-none-any.whl" in files
    assert len(combos) == 1
    key = ("requests", "py3", "none", "any")
    assert key in combos


def test_scan_cache_sdist(tmp_path):
    pkg_dir = tmp_path / "requests" / "packages"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "requests-2.32.0.tar.gz").touch()

    _, sdists, files = proxpi.scan_cache(str(tmp_path))
    assert "requests" in sdists
    assert "requests-2.32.0.tar.gz" in files


def test_scan_cache_skips_metadata_and_tmp(tmp_path):
    pkg_dir = tmp_path / "requests" / "packages"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "requests-2.32.0-py3-none-any.whl.metadata").touch()
    (pkg_dir / "requests-2.32.0-py3-none-any.whl.tmp").touch()
    (pkg_dir / ".hidden").touch()

    _, _, files = proxpi.scan_cache(str(tmp_path))
    assert files == set()


def _http_error_404(url):
    return urllib.error.HTTPError(url, 404, "Not Found", MagicMock(), None)


def test_discover_endpoints_only_index():
    def fake_urlopen(req, **_):
        raise _http_error_404(req.full_url)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        endpoints = proxpi._discover_endpoints("http://proxy:5001")
    assert endpoints == ["/index"]


def test_discover_endpoints_finds_extras():
    call_count = [0]

    def fake_urlopen(req, **_):
        n = call_count[0]
        call_count[0] += 1
        if n < 2:
            resp = MagicMock()
            resp.__enter__ = lambda s: s
            resp.__exit__ = MagicMock(return_value=False)
            resp.status = 200
            return resp
        raise _http_error_404(req.full_url)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        endpoints = proxpi._discover_endpoints("http://proxy:5001")
    assert "/extra/0/index" in endpoints
    assert "/extra/1/index" in endpoints
    assert "/extra/2/index" not in endpoints


def test_fetch_index_found():
    data = {"files": [{"filename": "requests-2.32.0-py3-none-any.whl"}]}
    with patch("cache_warmer.proxpi._http_get_json", return_value=data):
        ep, result = proxpi._fetch_index("http://proxy:5001", ["/index"], "requests")
    assert ep == "/index"
    assert result["files"][0]["filename"] == "requests-2.32.0-py3-none-any.whl"


def test_fetch_index_all_404():
    with patch(
        "cache_warmer.proxpi._http_get_json",
        side_effect=urllib.error.HTTPError(
            "http://proxy:5001/index/requests/", 404, "Not Found", MagicMock(), None
        ),
    ):
        ep, result = proxpi._fetch_index(
            "http://proxy:5001", ["/index", "/extra/0/index"], "requests"
        )
    assert ep is None
    assert result is None


def test_redirect_stays_local():
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # pylint: disable=invalid-name
            paths.append(self.path)
            if self.path.endswith("large"):
                self.send_response(302)
                self.send_header("Location", "/upstream")
            else:
                self.send_response(200)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            assert proxpi._trigger_cache(url, "/index", "p", "large") == "redirected"
            assert proxpi._trigger_cache(url, "/index", "p", "small") == "served"
            assert paths == ["/index/p/large", "/index/p/small"]
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("wheels", [[], ["requests-2.31.0-py3-none-any.whl"]])
def test_run_warms_each_cached_package(tmp_path, wheels):
    pkg_dir = tmp_path / "requests" / "packages"
    for wheel in wheels:
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / wheel).touch()

    cfg = MagicMock()
    cfg.proxpi.url = "http://proxy:5001"
    cfg.proxpi.cache_dir = str(tmp_path)
    cfg.proxpi.workers = 1

    with patch("cache_warmer.proxpi._discover_endpoints", return_value=["/index"]):
        with patch("cache_warmer.proxpi._warm_package", return_value={}) as mock_wp:
            proxpi.run(cfg)
    assert mock_wp.call_count == len(wheels)


def test_warm_package_no_index():
    with patch("cache_warmer.proxpi._fetch_index", return_value=(None, None)):
        result = proxpi._warm_package(
            "http://proxy:5001", ["/index"], "requests", [], False, set()
        )
    assert result == {"": "failed"}


@pytest.mark.parametrize(
    "filename,sdist",
    [("requests-2.32.0-py3-none-any.whl", False), ("requests-2.32.0.tar.gz", True)],
)
def test_warm_package_triggers_newer_distribution(filename, sdist):
    index_data = {"files": [{"filename": filename}]}
    cached_combos = [] if sdist else [(("py3", "none", "any"), Version("2.31.0"))]
    with patch("cache_warmer.proxpi._fetch_index", return_value=("/index", index_data)):
        with patch(
            "cache_warmer.proxpi._trigger_cache", return_value="served"
        ) as mock_tc:
            result = proxpi._warm_package(
                "http://proxy:5001", ["/index"], "requests", cached_combos, sdist, set()
            )
    assert result == {index_data["files"][0]["filename"]: "served"}
    mock_tc.assert_called_once()


def test_warm_package_skips_already_cached_file():
    index_data = {
        "files": [{"filename": "requests-2.32.0-py3-none-any.whl", "yanked": False}]
    }
    cached_combos = [(("py3", "none", "any"), Version("2.31.0"))]
    cached_files = {"requests-2.32.0-py3-none-any.whl"}

    with patch("cache_warmer.proxpi._fetch_index", return_value=("/index", index_data)):
        with patch("cache_warmer.proxpi._trigger_cache") as mock_tc:
            result = proxpi._warm_package(
                "http://proxy:5001",
                ["/index"],
                "requests",
                cached_combos,
                False,
                cached_files,
            )
    assert result == {}
    mock_tc.assert_not_called()


def test_warm_package_skips_yanked():
    index_data = {
        "files": [{"filename": "requests-2.32.0-py3-none-any.whl", "yanked": True}]
    }
    cached_combos = [(("py3", "none", "any"), Version("2.31.0"))]

    with patch("cache_warmer.proxpi._fetch_index", return_value=("/index", index_data)):
        with patch("cache_warmer.proxpi._trigger_cache") as mock_tc:
            proxpi._warm_package(
                "http://proxy:5001", ["/index"], "requests", cached_combos, False, set()
            )
    mock_tc.assert_not_called()


def test_warm_only_demanded_files_and_confirm_on_disk(tmp_path):
    folder = tmp_path / "pypi" / "packages"
    folder.mkdir(parents=True)
    old = "requests-1-py3-none-any.whl"
    new = "requests-2-py3-none-any.whl"
    (folder / old).touch()
    (folder / "other-1-py3-none-any.whl").touch()
    cfg = MagicMock()
    cfg.proxpi.cache_dir = str(tmp_path)
    cfg.proxpi.workers = 1

    def store(*_args):
        (folder / new).write_bytes(b"abc")
        return "served"

    with (
        patch.object(proxpi, "_discover_endpoints", return_value=["/index"]),
        patch.object(
            proxpi,
            "_fetch_index",
            return_value=("/index", {"files": [{"filename": new}]}),
        ),
        patch.object(proxpi, "_trigger_cache", return_value="redirected") as trigger,
    ):
        assert proxpi.run(cfg, {old: 2}, [new])["unchanged"] == 1
        trigger.assert_not_called()
        counts = proxpi.run(cfg, {old: 2})
        assert counts["redirected"] == counts["unverified"] == 1
        trigger.side_effect = store
        counts = proxpi.run(cfg, {old: 2})
        assert counts["bytes"] == 3 and counts["success"] == 1
