"""Refresh Docker Hub tags and warm selected platforms through a local mirror."""

import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from http.client import HTTPException
from pathlib import Path

logger = logging.getLogger(__name__)

UPSTREAM_URL = "https://registry-1.docker.io"
AUTH_URL = "https://auth.docker.io/token"
HTTP_TIMEOUT = 60
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ]
)
USER_AGENT = "cache-warmer/1.0"
TAG = re.compile(
    r"[a-z0-9]+(?:(?:[./]|_{1,2}|-+)[a-z0-9]+)*:[\w][\w.-]{0,127}", re.ASCII
)


def scan_cache(registry_dir: str) -> dict:
    """Read tag pointers without traversing layer, revision or upload trees."""
    repos = Path(registry_dir) / "docker/registry/v2/repositories"
    cached = {}
    for path, dirs, _ in repos.walk():
        if "_manifests" in dirs:
            image = path.relative_to(repos).as_posix()
            for link in path.glob("_manifests/tags/*/current/link"):
                try:
                    cached[image, link.parents[1].name] = link.read_text().strip()
                except OSError as exc:
                    logger.warning("Cannot read tag %s: %s", link, exc)
        dirs[:] = [name for name in dirs if not name.startswith("_")]
    return cached


def _request(url, method="GET", **headers):
    request = urllib.request.Request(
        url, method=method, headers={"User-Agent": USER_AGENT, **headers}
    )
    return urllib.request.urlopen(request, timeout=HTTP_TIMEOUT)


def _digest(value):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value or ""):
        raise ValueError("invalid or missing sha256 digest")
    return value


def _upstream(image, tag, tokens, counts):
    token, expiry = tokens.get(image, (None, 0))
    if time.monotonic() >= expiry:
        query = urllib.parse.urlencode(
            {"service": "registry.docker.io", "scope": f"repository:{image}:pull"}
        )
        with _request(f"{AUTH_URL}?{query}") as response:
            data = json.load(response)
        if not isinstance(data, dict):
            raise ValueError("invalid Docker Hub token response")
        token = data.get("token") or data.get("access_token")
        if not token:
            raise ValueError("missing Docker Hub token")
        tokens[image] = token, time.monotonic() + int(data.get("expires_in", 60))
    with _request(
        f"{UPSTREAM_URL}/v2/{image}/manifests/{tag}",
        "HEAD",
        Accept=MANIFEST_ACCEPT,
        Authorization=f"Bearer {token}",
    ) as response:
        remaining = response.headers.get("RateLimit-Remaining", "").split(";")[0]
        if remaining.isdecimal():
            counts["remaining"] = int(remaining)
        return _digest(response.headers.get("Docker-Content-Digest"))


def _manifest(base, reference, expected):
    with _request(f"{base}/manifests/{reference}", Accept=MANIFEST_ACCEPT) as response:
        body = response.read()
    if f"sha256:{hashlib.sha256(body).hexdigest()}" != expected:
        raise ValueError(f"mirror manifest differs from {expected}")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("invalid manifest")
    return result


def _wanted(platform, targets):
    if not isinstance(platform, dict) or not {"os", "architecture"} <= platform.keys():
        return False
    name = f"{platform['os']}/{platform['architecture']}"
    return name in targets or f"{name}/{platform.get('variant', '')}" in targets


def _verify(source, digest, size, config):
    hasher = hashlib.sha256()
    body = bytearray()
    while size:
        block = source.read(min(size, 1 << 16))
        if not block:
            raise ValueError(f"truncated blob {digest}")
        hasher.update(block)
        if config:
            body.extend(block)
        size -= len(block)
    if source.read(1) or f"sha256:{hasher.hexdigest()}" != digest:
        raise ValueError(f"corrupt blob {digest}")
    return json.loads(body) if config else None


class _Layers:
    """Reserve descriptor sizes before fetching, including unsuccessful transfers."""

    def __init__(self, cfg, counts):
        self.blobs = Path(cfg.cache_dir) / "docker/registry/v2/blobs/sha256"
        self.budget = cfg.layer_budget_bytes
        self.platforms = cfg.platforms
        self.counts = counts
        self.verified = {}

    def _blob(self, base, descriptor, *, config=False):
        digest = _digest(descriptor["digest"])
        if digest in self.verified:
            return self.verified[digest]
        size = descriptor["size"]
        if not isinstance(size, int) or size < 0:
            raise ValueError("invalid blob size")
        key = digest.removeprefix("sha256:")
        local = self.blobs / key[:2] / key / "data"
        if local.is_file():
            with local.open("rb") as source:
                data = _verify(source, digest, size, config)
        else:
            if size > self.budget:
                self.counts["budget_skipped"] += 1
                return None
            self.budget -= size
            with _request(f"{base}/blobs/{digest}") as response:
                if int(response.headers.get("Content-Length", size)) != size:
                    raise ValueError(f"unexpected size for {digest}")
                data = _verify(response, digest, size, config)
            self.counts["bytes"] += size
        self.verified[digest] = data
        return self.verified[digest]

    def warm(self, base, manifest):
        if "manifests" in manifest:
            for entry in manifest["manifests"]:
                if _wanted(
                    entry["platform"] if "platform" in entry else None, self.platforms
                ):
                    digest = _digest(entry["digest"])
                    child = _manifest(base, digest, digest)
                    self._image(base, child, entry["platform"])
        else:
            self._image(base, manifest, {})

    def _image(self, base, manifest, platform):
        config = self._blob(base, manifest["config"], config=True)
        if config is not None and _wanted({**platform, **config}, self.platforms):
            for layer in manifest["layers"]:
                self._blob(base, layer)


def run(config, demand=None) -> Counter:
    cfg = config.docker_registry
    cached = scan_cache(cfg.cache_dir)
    if not isinstance(cfg.hot_tags, list) or any(
        not isinstance(ref, str) or not TAG.fullmatch(ref) for ref in cfg.hot_tags
    ):
        raise ValueError("hot_tags must contain Docker Hub repository:tag references")
    hot = {ref: rank for rank, ref in enumerate(cfg.hot_tags)}
    for ref in hot:
        image, tag = ref.rsplit(":", 1)
        cached.setdefault((image, tag), None)
    counts = Counter()
    queue = []
    for (image, tag), digest in cached.items():
        ref = f"{image}:{tag}"
        hits = demand.get(ref, 0) if demand is not None else 0
        if (
            not TAG.fullmatch(ref)
            or image.startswith(tuple(cfg.exclude_prefixes))
            or (demand is not None and hits <= 0 and ref not in hot)
        ):
            counts["excluded"] += 1
            continue
        queue.append((hot.get(ref, len(hot)), -hits, image, tag, digest))

    tokens = {}
    layers = _Layers(cfg, counts)
    start = time.monotonic()
    for index, (_, _, image, tag, cached_digest) in enumerate(sorted(queue), 1):
        ref = f"{image}:{tag}"
        logger.info(
            "Docker %d/%d %s after %.1fs",
            index,
            len(queue),
            ref,
            time.monotonic() - start,
        )
        try:
            digest = _upstream(image, tag, tokens, counts)
            changed = cached_digest != digest
            warm = ref in hot and cfg.layer_budget_bytes > 0
            if (changed or warm) and counts.get("remaining") == 0:
                counts["rate_limited"] += len(queue) - index + 1
                break
            if changed or warm:
                base = f"{cfg.url.rstrip('/')}/v2/{image}"
                manifest = _manifest(base, tag, digest)
                if warm:
                    layers.warm(base, manifest)
            counts["refreshed" if changed else "unchanged"] += 1
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            logger.warning("Docker %s: %s", ref, exc)
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
                counts["remaining"] = 0
                counts["rate_limited"] += 1
            else:
                counts["failed"] += 1
        if counts.get("remaining") == 0:
            counts["rate_limited"] += len(queue) - index
            break
    logger.info("Docker registry done: %s", counts)
    return counts
