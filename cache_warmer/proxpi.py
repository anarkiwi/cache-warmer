import concurrent.futures
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from tqdm import tqdm

from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion

logger = logging.getLogger(__name__)

USER_AGENT = "cache-warmer/1.0"
HTTP_TIMEOUT = 60
EXTRA_PROBE_LIMIT = 32


def _http_get_json(url: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.pypi.simple.v1+json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.load(resp)


def _discover_endpoints(base_url: str) -> list:
    endpoints = ["/index"]
    for n in range(EXTRA_PROBE_LIMIT):
        url = f"{base_url}/extra/{n}/index/"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                if 200 <= resp.status < 400:
                    endpoints.append(f"/extra/{n}/index")
                    continue
                break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                break
            logger.warning("probe /extra/%d/ returned %s", n, exc.code)
            break
        except urllib.error.URLError as exc:
            logger.warning("probe /extra/%d/ failed: %s", n, exc)
            break
    return endpoints


def scan_cache(cache_dir: str, demand=None) -> tuple:
    wheel_combos: dict = {}
    sdist_packages: set = set()
    cached_filenames: set = set()

    root = Path(cache_dir)
    if not root.is_dir():
        return wheel_combos, sdist_packages, cached_filenames

    for packages_dir in root.glob("*/packages"):
        if not packages_dir.is_dir():
            continue
        for path in packages_dir.rglob("*"):
            if not path.is_file():
                continue
            name = path.name
            if (
                name.endswith(".metadata")
                or name.endswith(".tmp")
                or name.startswith(".")
            ):
                continue
            cached_filenames.add(name)
            if demand is not None and name not in demand:
                continue
            try:
                if name.endswith(".whl"):
                    pkg, ver, _, tags = parse_wheel_filename(name)
                    cn = canonicalize_name(pkg)
                    for tag in tags:
                        key = (cn, tag.interpreter, tag.abi, tag.platform)
                        cur = wheel_combos.get(key)
                        if cur is None or ver > cur:
                            wheel_combos[key] = ver
                elif name.endswith((".tar.gz", ".zip")):
                    pkg, _ = parse_sdist_filename(name)
                    sdist_packages.add(canonicalize_name(pkg))
            except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
                continue

    return wheel_combos, sdist_packages, cached_filenames


def _fetch_index(base_url: str, endpoints: list, name: str) -> tuple:
    for ep in endpoints:
        url = f"{base_url}{ep}/{urllib.parse.quote(name)}/"
        try:
            data = _http_get_json(url)
            if data.get("files"):
                return ep, data
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                continue
            logger.warning("index fetch error for %s: %s", name, exc)
        except (urllib.error.URLError, json.JSONDecodeError) as exc:
            logger.warning("index fetch error for %s: %s", name, exc)
    return None, None


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _trigger_cache(base_url: str, endpoint: str, name: str, filename: str) -> str:
    url = f"{base_url}{endpoint}/{urllib.parse.quote(name)}/{urllib.parse.quote(filename, safe='')}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.build_opener(_LocalOnly).open(
            req, timeout=HTTP_TIMEOUT * 5
        ) as resp:
            while resp.read(1 << 16):
                pass
        return "served"
    except urllib.error.HTTPError as exc:
        exc.close()
        if 300 <= exc.code < 400:
            return "redirected"
        logger.error("download failed %s: %s", filename, exc)
    except urllib.error.URLError as exc:
        logger.error("download failed %s: %s", filename, exc)
    return "failed"


def _warm_package(
    base_url: str,
    endpoints: list,
    name: str,
    cached_combos: list,
    has_sdist: bool,
    cached_filenames: set,
) -> dict:
    endpoint, idx = _fetch_index(base_url, endpoints, name)
    if not idx or not endpoint:
        return {"": "failed"}

    allow_pre = any(v.is_prerelease for _, v in cached_combos)
    by_tag: dict = {}
    latest_sdist: tuple | None = None

    for f in idx.get("files", []):
        if f.get("yanked"):
            continue
        fname = f["filename"]
        try:
            if fname.endswith(".whl"):
                _, ver, _, tags = parse_wheel_filename(fname)
                if ver.is_prerelease and not allow_pre:
                    continue
                for tag in tags:
                    key = (tag.interpreter, tag.abi, tag.platform)
                    cur = by_tag.get(key)
                    if cur is None or ver > cur[0]:
                        by_tag[key] = (ver, fname)
            elif fname.endswith((".tar.gz", ".zip")):
                _, ver = parse_sdist_filename(fname)
                if ver.is_prerelease and not allow_pre:
                    continue
                if latest_sdist is None or ver > latest_sdist[0]:
                    latest_sdist = (ver, fname)
        except (InvalidWheelFilename, InvalidSdistFilename, InvalidVersion):
            continue

    wanted = {
        by_tag[key][1]
        for key, version in cached_combos
        if key in by_tag and by_tag[key][0] > version
    }
    if has_sdist and latest_sdist:
        wanted.add(latest_sdist[1])
    return {
        filename: _trigger_cache(base_url, endpoint, name, filename)
        for filename in sorted(wanted - cached_filenames)
    }


def run(config, demand=None, recent=()) -> Counter:
    cfg = config.proxpi
    base_url = cfg.url.rstrip("/")
    endpoints = _discover_endpoints(base_url)
    wheels, sdists, cached = scan_cache(cfg.cache_dir, demand)
    packages = {name: [] for name in sdists}
    priority = Counter()
    for (name, py, abi, plat), ver in wheels.items():
        packages.setdefault(name, []).append(((py, abi, plat), ver))
    if demand:
        for filename, count in demand.items():
            name = canonicalize_name(filename.split("-", 1)[0])
            priority[name] += count
    excluded = cached.union(recent)
    counts = Counter()
    attempted = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.workers) as executor:
        futures = {
            executor.submit(
                _warm_package,
                base_url,
                endpoints,
                pkg,
                packages[pkg],
                pkg in sdists,
                excluded,
            ): pkg
            for pkg in sorted(packages, key=lambda pkg: (-priority[pkg], pkg))
        }
        for future in tqdm(
            concurrent.futures.as_completed(futures),
            total=len(futures),
            desc="Proxpi",
            unit="package",
            mininterval=10,
        ):
            try:
                outcomes = future.result()
                if not outcomes:
                    counts["unchanged"] += 1
                for filename, outcome in outcomes.items():
                    if outcome == "failed":
                        counts["failed"] += 1
                    else:
                        if outcome == "redirected":
                            counts["redirected"] += 1
                        attempted.add(filename)
            except Exception:
                counts["failed"] += 1
                logger.exception("worker error for %s", futures[future])
    found = {}
    for path in Path(cfg.cache_dir).glob("*/packages/**/*"):
        if path.name in attempted and path.is_file():
            found[path.name] = path.stat().st_size
    counts["success"] = len(found)
    counts["bytes"] = sum(found.values())
    counts["unverified"] = len(attempted - found.keys())
    return counts
