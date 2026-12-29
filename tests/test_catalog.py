import base64
import hashlib
from unittest.mock import MagicMock, patch

import pytest

from cache_warmer import catalog, windows, config

ID = "12345678-abcd-abcd-1234-0123456789ab"
BODY = b"test"
DIGEST = hashlib.sha256(BODY).digest()
PATH = (
    "/c/msdownload/update/software/uprl/2026/01/windows-kb890830-x64-v5.10_"
    + "a" * 40
    + ".exe"
)
ROW = f"""<tr id="row"><td><a id="{ID}_link">Windows Malicious Software Removal Tool x64 - v5.10 (KB890830)</a>
</td><td>Windows 11</td><td><span id="{ID}_originalSize">4</span></td></tr>"""
DIALOG = f"""downloadInformation[0].files[0].url = 'https://catalog.s.download.windowsupdate.com{PATH}';
downloadInformation[0].files[0].sha256 = '{base64.b64encode(DIGEST).decode()}';"""


def test_latest_x64():
    with patch.object(catalog, "HTTPSConnection") as conn:
        response = conn.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.side_effect = [
            (
                ROW
                + ROW.replace("5.10", "5.9")
                + ROW.replace("Windows 11", "Windows 7")
            ).encode(),
            DIALOG.encode(),
        ]
        assert catalog.msrt() == (("download.windowsupdate.com", PATH, 4), DIGEST.hex())
        assert ID in conn.return_value.request.call_args.args[2]
        response.status = 503
        with pytest.raises(ValueError, match="503"):
            catalog.msrt()


@pytest.mark.parametrize(
    "bad",
    [
        DIALOG.replace("v5.10", "v5.9"),
        DIALOG.replace("windowsupdate.com", "example.org"),
        "",
    ],
)
def test_reject_unexpected_payload(bad):
    with (
        patch.object(catalog, "_page", side_effect=[ROW, bad]),
        pytest.raises(ValueError),
    ):
        catalog.msrt()


def test_seed_once(tmp_path):
    cfg = MagicMock(
        windows_update=config.WindowsUpdateConfig(
            "http://cache", budget_bytes=4, msrt_x64=True
        )
    )
    marker = tmp_path / "release"
    with (
        patch.object(
            catalog,
            "msrt",
            return_value=(("download.windowsupdate.com", PATH, 4), DIGEST.hex()),
        ),
        patch.object(
            windows,
            "_slice",
            side_effect=[(b"oops", True), (None, False), (BODY, True)],
        ) as fetch,
    ):
        with pytest.raises(ValueError, match="SHA-256"):
            windows.run(cfg, marker=marker)
        assert not marker.exists()
        assert windows.run(cfg, marker=marker) == {"unverified": 1}
        cfg.windows_update.budget_bytes = 3
        assert windows.run(cfg, marker=marker) == {"deferred": 1}
        cfg.windows_update.budget_bytes = 4
        assert windows.run(cfg, marker=marker) == {"msrt": 1, "bytes": 4}
        assert windows.run(cfg, marker=marker) == {"current": 1}
        assert fetch.call_count == 3


def test_catalog_outage_keeps_demand(tmp_path):
    cfg = MagicMock(
        windows_update=config.WindowsUpdateConfig(
            "http://cache", budget_bytes=4, msrt_x64=True
        )
    )
    item = {"host": "download.windowsupdate.com", "path": PATH, "size": 4}
    with (
        patch.object(catalog, "msrt", side_effect=OSError()),
        patch.object(windows, "_slice", return_value=(BODY, True)),
    ):
        assert windows.run(cfg, [item], tmp_path / "release") == {
            "failed": 1,
            "warmed": 1,
            "bytes": 4,
        }
