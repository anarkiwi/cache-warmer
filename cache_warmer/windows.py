"""Warm missing Windows Update slices through a local HTTP cache."""

import hashlib
import logging
import re
import time
from collections import Counter
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from itertools import chain, pairwise
from urllib.parse import urlsplit

from tqdm import tqdm

from cache_warmer import catalog

logger = logging.getLogger(__name__)
SLICE = 1 << 20
HOST = re.compile(
    r"download\.windowsupdate\.com|(?:[a-z0-9-]+\.)*dl\.delivery\.mp\.microsoft\.com"
)
PATH = re.compile(
    r"/filestreamingservice/files/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    r"|/[cd]/msdownload/update/(?:[a-z0-9_-]+/)*[a-z0-9_.-]+_"
    r"(?:[0-9a-f]{40}|[0-9a-f]{64})\.(?:exe|cab|msu|psf|esd)",
    re.ASCII | re.IGNORECASE,
)


def _gaps(items):
    """Rank missing runs by bytes needed to complete the object, then gap size."""
    objects = {}
    for item in items:
        host, path, size = item["host"], item["path"], item["size"]
        if not HOST.fullmatch(host) or not PATH.fullmatch(path) or size <= 0:
            raise ValueError("invalid Windows Update object")
        seen = objects.setdefault((host, path, size), set())
        seen.update(item.get("seen", []))

    gaps = []
    for key, seen in objects.items():
        size = key[2]
        if any(not isinstance(i, int) or not 0 <= i * SLICE < size for i in seen):
            raise ValueError("invalid Windows Update slice index")
        missing = size - sum(min(SLICE, size - i * SLICE) for i in seen)
        total = (size + SLICE - 1) // SLICE
        for prev, end in pairwise([-1, *sorted(seen), total]):
            start = prev + 1
            if start < end:
                length = min(size, end * SLICE) - start * SLICE
                gaps.append((missing, length, key, start, end))
    return sorted(gaps, key=lambda gap: gap[:2])


def _fetch(target, key, start, length, deadline):
    host, path, size = key
    interval = f"{start}-{start + length - 1}"
    headers = {
        "Host": host,
        "User-Agent": "cache-warmer/windows",
        "Range": f"bytes={interval}",
    }
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Windows warming deadline exceeded")
    with closing(HTTPConnection(target, timeout=min(30, remaining))) as conn:
        conn.request("GET", path, headers=headers)
        with conn.getresponse() as response:
            if (
                response.status != 206
                or response.getheader("Content-Range") != f"bytes {interval}/{size}"
                or response.getheader("Content-Length") != str(length)
            ):
                raise ValueError(f"unexpected range response (HTTP {response.status})")
            payload = response.read(length + 1)
            if len(payload) != length:
                raise ValueError("invalid slice length")
            return response.getheader("X-Cache"), payload


def _slice(target, key, offset, length, deadline):
    status, payload = _fetch(target, key, offset, length, deadline)
    if status == "HIT":
        return payload, False
    if status in {"MISS", "EXPIRED"} and _fetch(
        target, key, offset, length, deadline
    ) == ("HIT", payload):
        return payload, True
    return None, False


def _msrt(target, marker, budget, deadline, counts):
    try:
        key, expected = catalog.msrt()
    except (HTTPException, OSError, ValueError) as exc:
        logger.warning("MSRT catalog failed: %s", exc)
        counts["failed"] += 1
        return None, 0
    if marker.is_file() and marker.read_text(encoding="ascii") == expected:
        counts["current"] += 1
        return key, 0
    if key[2] > budget:
        counts["deferred"] += 1
        return key, 0
    digest = hashlib.sha256()
    warmed = 0
    used = 0
    for offset in tqdm(range(0, key[2], SLICE), desc="MSRT x64", unit="slice"):
        length = min(SLICE, key[2] - offset)
        used += length
        payload, fresh = _slice(target, key, offset, length, deadline)
        if payload is None:
            counts["unverified"] += 1
            return key, used
        digest.update(payload)
        if fresh:
            warmed += length
    if digest.hexdigest() != expected:
        raise ValueError("MSRT SHA-256 differs from Microsoft Update Catalog")
    marker.write_text(expected, encoding="ascii")
    counts["msrt"] += 1
    counts["bytes"] += warmed
    return key, used


def run(cfg, demand=(), marker=None):
    config = cfg.windows_update
    target = urlsplit(config.url)
    if target.scheme != "http" or not target.hostname or target.path.strip("/"):
        raise ValueError("windows_update.url must be the HTTP cache origin")
    deadline = time.monotonic() + config.timeout_seconds
    budget = config.budget_bytes
    counts = Counter()
    failed = set()
    gaps = _gaps(chain(config.seeds, demand))
    if marker and budget:
        key, used = _msrt(target.netloc, marker, budget, deadline, counts)
        budget -= used
        gaps = [gap for gap in gaps if gap[2] != key]
    for _, _, key, start, end in tqdm(gaps, desc="Windows Update", unit="gap"):
        if key in failed:
            continue
        for index in range(start, end):
            offset = index * SLICE
            length = min(SLICE, key[2] - offset)
            if length > budget or time.monotonic() >= deadline:
                counts["deferred"] += 1
                return counts
            budget -= length
            try:
                payload, fresh = _slice(target.netloc, key, offset, length, deadline)
                if payload is None:
                    counts["unverified"] += 1
                elif fresh:
                    counts["warmed"] += 1
                    counts["bytes"] += length
                    continue
                else:
                    counts["cached"] += 1
                    continue
            except (HTTPException, OSError, ValueError) as exc:
                logger.warning("Windows Update cache failed: %s", exc)
                counts["failed"] += 1
            failed.add(key)
            break
    return counts
