"""Refresh signed APT indexes through apt-cacher-ng in isolated per-target roots."""

import logging
import os
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from tqdm import tqdm

logger = logging.getLogger(__name__)

KEYS = Path("/config/keyrings")
DEBIAN = Path("/usr/share/keyrings/debian-archive-keyring.gpg")
TOKEN = re.compile(r"[a-z0-9][a-z0-9-]*")


def generate_sources(distro: str, release: str, arch: str) -> str:
    if not TOKEN.fullmatch(release):
        raise ValueError("invalid release")

    def source(host, suite, components, key):
        return f"deb [signed-by={key}] http://{host} {suite} {components}\n"

    if distro == "ubuntu":
        if arch in ("amd64", "i386"):
            main = "archive.ubuntu.com/ubuntu"
            security = "security.ubuntu.com/ubuntu"
        else:
            main = security = "ports.ubuntu.com/ubuntu-ports"
        return "".join(
            source(
                security if pocket == "-security" else main,
                release + pocket,
                "main restricted universe multiverse",
                KEYS / "ubuntu-archive-keyring.gpg",
            )
            for pocket in ("", "-updates", "-backports", "-security")
        )

    if distro == "raspios" and arch == "armhf" and release == "bookworm":
        sources = source(
            "raspbian.raspberrypi.com/raspbian",
            release,
            "main contrib non-free rpi",
            KEYS / "raspbian-archive-keyring.gpg",
        )
    elif distro in ("debian", "raspios"):
        sources = "".join(
            source(
                (
                    "deb.debian.org/debian-security"
                    if pocket == "-security"
                    else "deb.debian.org/debian"
                ),
                release + pocket,
                "main contrib non-free non-free-firmware",
                DEBIAN,
            )
            for pocket in ("", "-updates", "-security")
        )
    else:
        raise ValueError("unknown distribution")
    if distro == "raspios":
        sources += source(
            "archive.raspberrypi.com/debian",
            release,
            "main",
            KEYS / "raspberrypi-archive-keyring.gpg",
        )
    return sources


def _rewrite_sources(sources: str, arch: str) -> str:
    if not TOKEN.fullmatch(arch):
        raise ValueError("invalid architecture")
    lines = []
    for raw in sources.splitlines():
        line = raw.partition("#")[0].strip()
        if not line:
            continue
        match = re.fullmatch(
            r"deb\s+\[signed-by=(/[\w./+-]+)\]\s+(http://\S+\s+.+)", line
        )
        if not match:
            raise ValueError(
                "expected deb [signed-by=/path/to/keyring] http://... suite"
            )
        key, repo = match.groups()
        if not Path(key).is_file():
            raise FileNotFoundError(f"missing APT keyring: {key}")
        lines.append(f"deb [arch={arch} signed-by={key}] {repo}")
    if not lines:
        raise ValueError("empty APT source list")
    return "\n".join(lines) + "\n"


def _prewarm(arch: str, sources: str, proxy_url: str) -> None:
    proxy = urlsplit(proxy_url)
    if proxy.scheme != "http" or not proxy.hostname:
        raise ValueError("expected an HTTP proxy URL")
    with tempfile.TemporaryDirectory(prefix="acng-prewarm-") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        for sub in (
            "etc/apt/apt.conf.d",
            "etc/apt/preferences.d",
            "etc/apt/sources.list.d",
            "var/lib/apt/lists/partial",
            "var/cache/apt/archives/partial",
            "var/lib/dpkg",
            "var/log/apt",
        ):
            (root / sub).mkdir(parents=True)
        status = root / "var/lib/dpkg/status"
        status.touch()
        (root / "etc/apt/sources.list").write_text(
            _rewrite_sources(sources, arch), encoding="utf-8"
        )
        conf = root / "apt.conf"
        conf.write_text(
            f'Dir "{root}";\n'
            f'Dir::State::status "{status}";\n'
            f'APT::Architecture "{arch}";\n'
            f'APT::Architectures {{ "{arch}"; }};\n'
            'Acquire::Languages "none";\n',
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                "apt-get",
                "-o",
                f"Acquire::http::Proxy={proxy_url}",
                "-o",
                f"Acquire::https::Proxy={proxy_url}",
                "--error-on=any",
                "update",
            ],
            env={"APT_CONFIG": str(conf), "PATH": os.environ["PATH"], "LC_ALL": "C"},
            text=True,
            capture_output=True,
            check=False,
            timeout=300,
        )
        if result.returncode or "Skipping acquire" in result.stderr:
            raise RuntimeError(
                result.stderr.strip() or f"apt-get exit {result.returncode}"
            )
        if not any((root / "var/lib/apt/lists").glob("*_Packages*")):
            raise RuntimeError("APT downloaded no package indexes")


def run(config) -> Counter:
    settings = config.apt_cacher_ng
    counts = Counter()
    extras = sorted(Path(settings.extras_dir).glob("*.list"))
    for entry in tqdm([*settings.matrix, *extras], desc="APT indexes", unit="target"):
        try:
            if isinstance(entry, Path):
                _, arch = entry.stem.rsplit(".", 1)
                sources = entry.read_text(encoding="utf-8")
            else:
                distro, release, arch = entry.split(":")
                sources = generate_sources(distro, release, arch)
            _prewarm(arch, sources, settings.url)
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            logger.error("APT failed target=%s: %s", entry, exc)
            counts["failed"] += 1
        else:
            logger.info("APT refreshed target=%s", entry)
            counts["success"] += 1
    return counts
