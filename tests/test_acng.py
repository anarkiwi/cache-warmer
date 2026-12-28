"""APT target validation and signed repository integration through a local proxy."""

import hashlib
import subprocess
import tempfile
import threading
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cache_warmer import acng
from cache_warmer.config import AcngConfig


@pytest.mark.parametrize(
    "distro,release,arch,host,key",
    [
        ("ubuntu", "noble", "amd64", "archive.ubuntu.com", "ubuntu-archive"),
        ("ubuntu", "jammy", "arm64", "ports.ubuntu.com", "ubuntu-archive"),
        ("debian", "bookworm", "arm64", "deb.debian.org", "debian-archive"),
        (
            "raspios",
            "bookworm",
            "armhf",
            "raspbian.raspberrypi.com",
            "raspbian-archive",
        ),
        ("raspios", "bookworm", "arm64", "deb.debian.org", "debian-archive"),
        ("raspios", "trixie", "armhf", "deb.debian.org", "debian-archive"),
    ],
)
def test_sources(distro, release, arch, host, key):
    sources = acng.generate_sources(distro, release, arch)
    assert host in sources and key in sources
    assert all("[signed-by=/" in line for line in sources.splitlines())
    if distro == "raspios":
        assert "raspberrypi-archive-keyring.gpg" in sources
        assert "archive.raspberrypi.com/debian" in sources
    if "deb.debian.org" in sources:
        assert f"debian-security {release}-security" in sources
    if distro == "ubuntu":
        assert f"{release}-backports" in sources
        assert ("security.ubuntu.com" in sources) == (arch == "amd64")


@pytest.mark.parametrize(
    "source",
    [
        "# nothing\n",
        "deb http://example.invalid stable main",
        "deb [trusted=yes] http://example.invalid stable main",
        "deb [signed-by=/missing-key.gpg] http://example.invalid stable main",
        "deb [signed-by=/a.gpg trusted=yes] http://example.invalid stable main",
    ],
)
def test_reject_unsafe_sources(source):
    with pytest.raises((ValueError, FileNotFoundError)):
        acng._rewrite_sources(source, "amd64")


@pytest.mark.parametrize(
    "arch,proxy", [("../foo", "http://proxy"), ("amd64", "DIRECT")]
)
def test_invalid_target(arch, proxy):
    with pytest.raises(ValueError):
        acng._prewarm(arch, "deb http://example.invalid stable main", proxy)


def test_counts_and_continues(tmp_path):
    (tmp_path / "extra.arm64.list").write_text("example")
    cfg = SimpleNamespace(
        apt_cacher_ng=AcngConfig(
            "http://proxy",
            ["bad", "other:test:amd64", "ubuntu:../bad:amd64", "debian:trixie:armhf"],
            str(tmp_path),
        )
    )
    with patch.object(
        acng, "_prewarm", side_effect=[subprocess.TimeoutExpired("apt-get", 300), None]
    ) as warm:
        assert acng.run(cfg) == {"failed": 4, "success": 1}
        assert warm.call_args.args == ("arm64", "example", "http://proxy")


def _signed_repo(home):
    home.mkdir(mode=0o700)

    def gpg(*args, data=None):
        return subprocess.run(
            [
                "gpg",
                "--homedir",
                str(home),
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                *args,
            ],
            input=data,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout

    gpg("--quick-generate-key", "apt@example.invalid", "ed25519", "sign", "1d")
    packages = (
        b"Package: fixture\nVersion: 1\nArchitecture: arm64\nDescription: Test\n\n"
    )
    index = "main/binary-arm64/Packages"
    release = (
        f"Suite: stable\nCodename: stable\nDate: {formatdate(usegmt=True)}\n"
        "Architectures: arm64\nComponents: main\nSHA256:\n"
        f" {hashlib.sha256(packages).hexdigest()} {len(packages)} {index}\n"
    )
    return gpg("--export"), {
        "InRelease": gpg("--clearsign", data=release.encode()),
        index: packages,
    }


def test_recording_proxy(monkeypatch):
    """Verify APT uses the proxy and fetches only authenticated arm64 indexes."""
    base = "http://repo.invalid/dists/stable/"
    requests = []

    class Proxy(BaseHTTPRequestHandler):
        def do_GET(self):  # pylint: disable=invalid-name
            requests.append(self.path)
            data = files.get(self.path.removeprefix(base))
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with (
        tempfile.TemporaryDirectory() as tmp,
        HTTPServer(("127.0.0.1", 0), Proxy) as server,
    ):
        root = Path(tmp)
        root.chmod(0o755)
        key, files = _signed_repo(root / "gnupg")
        keyring = root / "fixture.gpg"
        keyring.write_bytes(key)
        source = f"# local test\n\ndeb [signed-by={keyring}] http://repo.invalid stable main\n"
        proxy = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("no_proxy", "repo.invalid")
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            acng._prewarm("arm64", source, proxy)
            assert base + "InRelease" in requests
            assert base + "main/binary-arm64/Packages" in requests
            assert not any("amd64" in path for path in requests)
            with pytest.raises(RuntimeError):
                acng._prewarm(
                    "arm64", source + source.replace("stable", "missing"), proxy
                )
            files["InRelease"] = files["InRelease"].replace(
                b"Suite: stable", b"Suite: tampered"
            )
            with pytest.raises(RuntimeError):
                acng._prewarm("arm64", source, proxy)
        finally:
            server.shutdown()
            thread.join(timeout=5)
