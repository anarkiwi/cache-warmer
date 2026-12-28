import hashlib
import io
import json
import urllib.error
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from cache_warmer import registry
from cache_warmer.config import DockerRegistryConfig

IMAGE = "library/ubuntu"
MIRROR = "http://registry:5000"
TAG = f"{IMAGE}:latest"


def _digest(payload):
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _json(**fields):
    return json.dumps(fields).encode()


def _descriptor(payload):
    return {"digest": _digest(payload), "size": len(payload)}


def _link(tmp_path, tag="latest", digest="old", image=IMAGE):
    link = (
        tmp_path
        / "docker/registry/v2/repositories"
        / image
        / "_manifests/tags"
        / tag
        / "current/link"
    )
    link.parent.mkdir(parents=True)
    link.write_text(digest)
    return link


def _config(tmp_path, **kwargs):
    return SimpleNamespace(
        docker_registry=DockerRegistryConfig(MIRROR + "/", str(tmp_path), **kwargs)
    )


class _Server:
    """Record the HTTP contract at each of the three endpoints."""

    def __init__(self):
        self.tokens = []
        self.heads = []
        self.gets = []
        self.manifests = {}
        self.data = {}
        self.headers = {}
        self.auth = _json(access_token="secret")

    def __call__(self, request, timeout):
        assert timeout > 0
        url = urlsplit(request.full_url)
        headers = {}
        if url.hostname == "auth.docker.io":
            self.tokens.append(parse_qs(url.query)["scope"][0])
            body = self.auth
        elif url.hostname == "registry-1.docker.io":
            assert request.get_method() == "HEAD"
            assert request.get_header("Authorization") == "Bearer secret"
            assert "application/vnd.oci.image.index.v1+json" in request.get_header(
                "Accept"
            )
            ref = url.path.removeprefix("/v2/").replace("/manifests/", ":")
            self.heads.append(ref)
            body = self.manifests[ref]
            if isinstance(body, bytes):
                headers = {"Docker-Content-Digest": _digest(body), **self.headers}
                body = b""
        else:
            assert request.full_url.startswith(MIRROR + "/v2/")
            assert request.get_header("Authorization") is None
            assert request.get_method() == "GET"
            path = url.path.removeprefix(f"/v2/{IMAGE}/")
            self.gets.append(path)
            body = self.data[path]
        if isinstance(body, int):
            raise urllib.error.HTTPError(request.full_url, body, "error", {}, None)
        response = io.BytesIO(body)
        response.headers = headers
        return response


@pytest.fixture(name="server")
def registry_server(monkeypatch):
    stub = _Server()
    monkeypatch.setattr(urllib.request, "urlopen", stub)
    return stub


def test_scan_cache(tmp_path):
    assert not registry.scan_cache(str(tmp_path))
    _link(tmp_path)
    _link(tmp_path, "22.04", image="org/nested/repo")
    assert registry.scan_cache(str(tmp_path)) == {
        (IMAGE, "latest"): "old",
        ("org/nested/repo", "22.04"): "old",
    }


def test_demand_order_and_token_scope(tmp_path, server):
    hits = {TAG: 4, f"{IMAGE}:alpha": 2, "org/app:latest": 3}
    for ref in [*hits, f"{IMAGE}:cold", "tactira/local:latest"]:
        image, tag = ref.split(":")
        _link(tmp_path, tag, _digest(b"same"), image)
        server.manifests[ref] = b"same"
    server.headers["RateLimit-Remaining"] = "39;w=21600"
    cfg = _config(tmp_path, hot_tags=["tactira/local:latest"])
    assert registry.run(cfg, hits) == {"excluded": 2, "unchanged": 3, "remaining": 39}
    assert server.heads == [TAG, "org/app:latest", f"{IMAGE}:alpha"]
    assert server.tokens == [
        "repository:library/ubuntu:pull",
        "repository:org/app:pull",
    ]
    assert not server.gets


@pytest.mark.parametrize(
    "response, outcome",
    [(b"{}", "refreshed"), (b"stale", "failed"), (503, "failed")],
)
def test_refresh_preserves_tag_link(tmp_path, server, response, outcome):
    link = _link(tmp_path)
    server.manifests[TAG] = b"{}"
    server.data["manifests/latest"] = response
    assert registry.run(_config(tmp_path)) == {outcome: 1}
    assert server.gets == ["manifests/latest"]
    assert link.read_text() == "old"


@pytest.mark.parametrize("endpoint", ["auth", "head", "mirror"])
def test_circuit_breaks_on_first_429(tmp_path, server, endpoint):
    _link(tmp_path)
    _link(tmp_path, "next", image="other/repo")
    server.manifests[TAG] = 429 if endpoint == "head" else b"{}"
    server.data["manifests/latest"] = 429
    if endpoint == "auth":
        server.auth = 429
    assert registry.run(_config(tmp_path)) == {"rate_limited": 2, "remaining": 0}
    assert server.tokens == [f"repository:{IMAGE}:pull"]


def test_bad_token(tmp_path, server):
    _link(tmp_path)
    server.auth = b"{}"
    assert registry.run(_config(tmp_path)) == {"failed": 1}
    assert not server.heads


def test_failed_tag_does_not_stop_run(tmp_path, server):
    _link(tmp_path, "alpha")
    _link(tmp_path, digest=_digest(b"same"))
    server.manifests[f"{IMAGE}:alpha"] = 404
    server.manifests[TAG] = b"same"
    assert registry.run(_config(tmp_path)) == {"failed": 1, "unchanged": 1}


def test_hot_tag_first_even_when_uncached(tmp_path, server):
    _link(tmp_path, "alpha")
    server.headers["RateLimit-Remaining"] = "0;w=21600"
    server.manifests[TAG] = server.data["manifests/latest"] = b"{}"
    result = registry.run(_config(tmp_path, hot_tags=[TAG]), {f"{IMAGE}:alpha": 40})
    assert result == {"remaining": 0, "rate_limited": 2}
    assert not server.gets
    assert server.heads == [TAG]


def test_only_target_platforms_and_unique_blobs_within_budget(tmp_path, server):
    config = _json(os="linux", architecture="arm")
    payload = b"abc" * 50000
    manifest = _json(
        config=_descriptor(config),
        layers=[_descriptor(payload), _descriptor(payload), _descriptor(b"too big")],
    )
    target = {"os": "linux", "architecture": "arm", "variant": "v7"}
    index = _json(
        manifests=[
            {"platform": {**target, "variant": "v6"}, **_descriptor(b"skip")},
            {"platform": target, **_descriptor(manifest)},
            {"platform": {"os": "unknown", "architecture": "unknown"}},
            {},
        ]
    )
    _link(tmp_path, digest=_digest(index))
    server.manifests[TAG] = index
    server.data = {
        "manifests/latest": index,
        "manifests/" + _digest(manifest): manifest,
        "blobs/" + _digest(config): config,
        "blobs/" + _digest(payload): payload,
    }
    budget = len(config) + len(payload)
    cfg = _config(
        tmp_path, hot_tags=[TAG], platforms=["linux/arm/v7"], layer_budget_bytes=budget
    )
    assert registry.run(cfg, {}) == {
        "unchanged": 1,
        "bytes": budget,
        "budget_skipped": 1,
    }
    assert server.gets == list(server.data)


def test_single_image_checks_config_platform(tmp_path, server):
    config = _json(os="linux", architecture="arm64")
    manifest = _json(config=_descriptor(config), layers=[_descriptor(b"skip")])
    server.manifests[TAG] = server.data["manifests/latest"] = manifest
    server.data["blobs/" + _digest(config)] = config
    cfg = _config(tmp_path, hot_tags=[TAG], layer_budget_bytes=1024)
    assert registry.run(cfg) == {"refreshed": 1, "bytes": len(config)}
    assert server.gets == list(server.data)


@pytest.mark.parametrize("corrupt", [b"wrong", b""])
def test_corrupt_blob_reserves_budget_across_tags(tmp_path, server, corrupt):
    config = _json(os="linux", architecture="amd64")
    for tag, payload in [("latest", b"valid"), ("next", b"next")]:
        manifest = _json(config=_descriptor(config), layers=[_descriptor(payload)])
        server.manifests[f"{IMAGE}:{tag}"] = server.data[f"manifests/{tag}"] = manifest
    server.data["blobs/" + _digest(config)] = config
    server.data["blobs/" + _digest(b"valid")] = corrupt
    cfg = _config(
        tmp_path, hot_tags=[TAG, f"{IMAGE}:next"], layer_budget_bytes=len(config) + 5
    )
    assert registry.run(cfg) == {
        "failed": 1,
        "refreshed": 1,
        "bytes": len(config),
        "budget_skipped": 1,
    }
    assert server.gets == [
        "manifests/latest",
        "blobs/" + _digest(config),
        "blobs/" + _digest(b"valid"),
        "manifests/next",
    ]


def test_index_child_digest_checked_before_blobs(tmp_path, server):
    child = _descriptor(b"trusted")
    index = _json(
        manifests=[{"platform": {"os": "linux", "architecture": "amd64"}, **child}]
    )
    server.manifests[TAG] = server.data["manifests/latest"] = index
    server.data["manifests/" + child["digest"]] = b"{}"
    cfg = _config(tmp_path, hot_tags=[TAG], layer_budget_bytes=4096)
    assert registry.run(cfg) == {"failed": 1}
    assert server.gets == list(server.data)


@pytest.mark.parametrize(
    "bad",
    ["bad", "../private:x", "host:5002/img:tag", "a/b:foo?x", "library/app@sha256:00"],
)
def test_bad_hot_reference(tmp_path, bad):
    with pytest.raises(ValueError, match="hot_tags"):
        registry.run(_config(tmp_path, hot_tags=[bad]))


def test_local_layers_skip_mirror_and_budget(tmp_path, server):
    config = _json(os="linux", architecture="amd64")
    layer = b"cached"
    for payload in [config, layer]:
        key = _digest(payload).split(":")[1]
        path = tmp_path / "docker/registry/v2/blobs/sha256" / key[:2] / key / "data"
        path.parent.mkdir(parents=True)
        path.write_bytes(payload)
    manifest = _json(
        config=_descriptor(config), layers=[_descriptor(layer), _descriptor(b"new")]
    )
    server.manifests[TAG] = server.data["manifests/latest"] = manifest
    server.data["blobs/" + _digest(b"new")] = b"new"
    cfg = _config(tmp_path, hot_tags=[TAG], layer_budget_bytes=3)
    assert registry.run(cfg) == {"refreshed": 1, "bytes": 3}
    assert server.gets == list(server.data)
