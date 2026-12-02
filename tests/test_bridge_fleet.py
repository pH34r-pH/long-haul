from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from long_haul.bridge.fleet import (
    FleetService,
    load_manifests,
    make_handler,
    tailnet_paths,
)
from long_haul.bridge.identity import ALL_ROLES, Role, StaticAuthenticator
from long_haul.models import Capacity, Resource, ResourceKind, Vessel

STATUS = {
    "Self": {"DNSName": "desk.ts.net.", "HostName": "desk", "Online": True},
    "Peer": {
        "a": {"DNSName": "pixel.ts.net.", "Online": True, "CurAddr": "", "Relay": "sea"},
        "b": {"DNSName": "ship.ts.net.", "Online": True, "CurAddr": "10.0.0.2:41641"},
        "c": {"DNSName": "gone.ts.net.", "Online": False, "Relay": "sea"},
    },
}
PHONE = Vessel(id="pixel", name="Pixel", class_name="light_craft", tailscale_name="pixel.ts.net", resources=[
    Resource(id="pixel-npu", kind=ResourceKind.NPU, model="Tensor", capacities=[Capacity(kind="compute", amount=4, unit="TOPS")])])


def test_paths_distinguish_direct_relay_and_offline() -> None:
    paths = tailnet_paths(STATUS)
    assert paths["ship.ts.net"] == {"online": True, "path": "direct"}
    assert paths["pixel.ts.net"] == {"online": True, "path": "relay"}
    assert paths["gone.ts.net"] == {"online": False, "path": None}
    assert paths["desk.ts.net"] == {"online": True, "path": "local"}
    assert tailnet_paths(None) == {}


def test_snapshot_labels_sources_and_keeps_unknowns_null(tmp_path) -> None:
    (tmp_path / "ok.yaml").write_text(json.dumps(PHONE.model_dump(mode="json")))
    (tmp_path / "bad.yaml").write_text("id: [")
    assert [v.id for v in load_manifests(tmp_path)] == ["pixel"]
    host = Vessel(id="desk", name="desk", class_name="station", tailscale_name="desk.ts.net")
    snap = FleetService(tmp_path, lambda: STATUS, lambda _: host).snapshot()
    desk, pixel = snap["vessels"]
    assert (desk["id"], desk["source"], desk["path"]) == ("desk", "discovered", "local")
    assert (pixel["source"], pixel["online"], pixel["path"]) == ("manifest", True, "relay")
    assert pixel["resources"][0]["computeTops"] == 4 and pixel["resources"][0]["memoryMiB"] is None


def _serve(roles):
    service = FleetService(None, lambda: STATUS, lambda _: None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, StaticAuthenticator("me", roles)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _get(server, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}{path}", timeout=5) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


@pytest.mark.parametrize(("roles", "path", "code"), [
    (ALL_ROLES, "/v1/fleet", 200), (frozenset({Role.WORKER}), "/v1/fleet", 403), (ALL_ROLES, "/nope", 404),
])
def test_http_enforces_role_and_route(roles, path, code) -> None:
    server = _serve(roles)
    try:
        assert _get(server, path)[0] == code
    finally:
        server.shutdown()


def _release(tmp_path, *, tamper=False):
    import hashlib

    from long_haul.bridge.releases import KIND, PACKAGE_ID

    (tmp_path / "android").mkdir()
    data = b"apk-bytes"
    (tmp_path / "android" / "long-haul-7.apk").write_bytes(b"APK-BYTES" if tamper else data)
    receipt = {"schemaVersion": 1, "kind": KIND, "packageId": PACKAGE_ID, "versionCode": 7, "versionName": "0.7",
               "signerSha256": "a" * 64,
               "apk": {"fileName": "long-haul-7.apk", "sizeBytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}}
    (tmp_path / "android" / "current.json").write_text(json.dumps(receipt))
    return receipt


def _serve_releases(root):
    from long_haul.bridge.releases import ReleaseStore

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(
        FleetService(None, lambda: STATUS, lambda _: None), StaticAuthenticator("me", ALL_ROLES), ReleaseStore(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_release_feed_serves_receipt_and_apk(tmp_path) -> None:
    receipt = _release(tmp_path)
    server = _serve_releases(tmp_path)
    try:
        assert _get(server, "/v1/releases/android/current") == (200, receipt)
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/v1/releases/android/apk/7", timeout=5) as r:
            assert r.read() == b"apk-bytes"
        assert _get(server, "/v1/releases/android/apk/8")[0] == 404
        assert _get(server, "/v1/releases/android/apk/../current.json")[0] == 404
    finally:
        server.shutdown()


def test_release_feed_refuses_a_file_that_no_longer_matches(tmp_path) -> None:
    _release(tmp_path, tamper=True)
    server = _serve_releases(tmp_path)
    try:
        assert _get(server, "/v1/releases/android/current")[0] == 404
    finally:
        server.shutdown()
