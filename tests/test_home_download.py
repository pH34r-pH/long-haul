"""Verified, resumable downloads and the signed catalog, all against the scripted transport (no network)."""
from __future__ import annotations

import json

import pytest

from long_haul.home.catalog import (CatalogError, HmacVerifier, bundled_catalog, canonical, load_signed_catalog,
                                    sign_catalog)
from long_haul.home.download import (CancelToken, DownloadCancelled, DownloadError, DownloadManager, HttpTransport,
                                     TransportError, sha256_file)
from long_haul.home.fixtures import ScriptedTransport, fixture_catalog

CATALOG = fixture_catalog()
MODEL = CATALOG.models[0]
WEIGHTS = next(f for f in MODEL.files if f.kind == "weights")


def manager(tmp_path, transport=None, **kwargs):
    kwargs.setdefault("progress_interval", 0.0)
    kwargs.setdefault("free_bytes", lambda: 10 ** 12)
    return DownloadManager(tmp_path / "models", tmp_path / "staging", transport or ScriptedTransport(), **kwargs)


def staged(tmp_path):
    return sorted(p.name for p in (tmp_path / "staging").glob("*")) if (tmp_path / "staging").exists() else []


def test_clean_download_installs_atomically_and_verifies(tmp_path):
    events = []
    m = manager(tmp_path)
    m.run(MODEL, emit=events.append)
    assert m.is_installed(MODEL)
    for f in MODEL.files:
        assert sha256_file(m.model_dir(MODEL) / f.name) == f.sha256
    assert staged(tmp_path) == []  # no half files left behind
    assert m.remaining_bytes(MODEL) == 0
    progress = [e for e in events if e["type"] == "progress"]
    assert progress and progress[-1]["bytes_done"] == progress[-1]["bytes_total"] == MODEL.total_bytes
    assert events[-1]["type"] == "done"


def test_install_marker_is_written_last(tmp_path):
    t = ScriptedTransport()
    t.fail_after = {u: 50_000 for u in t.blobs}
    m = manager(tmp_path, t, max_retries=0)
    with pytest.raises(DownloadError):
        m.run(MODEL)
    assert not (m.model_dir(MODEL) / "install.json").exists() and not m.is_installed(MODEL)


def test_interrupted_download_resumes_from_the_bytes_on_disk(tmp_path):
    t = ScriptedTransport()
    t.fail_after = {WEIGHTS.url: 200_000}
    m = manager(tmp_path, t, max_retries=0)
    with pytest.raises(DownloadError) as caught:
        m.run(MODEL)
    assert caught.value.code == "interrupted"
    part = tmp_path / "staging" / f"{MODEL.id}--{WEIGHTS.name}.part"
    assert 0 < part.stat().st_size < WEIGHTS.size_bytes and not m.is_installed(MODEL)
    t.requests.clear()
    m.run(MODEL)  # the network has recovered
    assert m.is_installed(MODEL)
    first = next(o for u, o in t.requests if u.endswith("weights.gguf"))
    assert first == 200_000  # picked up where it left off, not from zero


def test_a_dropped_connection_is_retried_automatically(tmp_path):
    t = ScriptedTransport()
    t.fail_after = {u: 100_000 for u in t.blobs}
    events = []
    manager(tmp_path, t, max_retries=2).run(MODEL, emit=events.append)
    assert any(e["type"] == "retrying" for e in events)
    assert manager(tmp_path, t).is_installed(MODEL)


def test_changed_remote_identity_discards_the_old_partial_file(tmp_path):
    t = ScriptedTransport()
    t.fail_after = {WEIGHTS.url: 150_000}
    m = manager(tmp_path, t, max_retries=0)
    with pytest.raises(DownloadError):
        m.run(MODEL)
    for url in t.blobs:
        t.etags[url] = '"someone-replaced-this-file"'
    t.requests.clear()
    events = []
    m.run(MODEL, emit=events.append)
    assert any(e["type"] == "identity_changed" for e in events)
    assert next(o for u, o in t.requests if u.endswith("weights.gguf")) == 0  # never mixed with the old bytes
    assert m.is_installed(MODEL)


def test_server_size_that_differs_from_the_release_is_refused(tmp_path):
    t = ScriptedTransport()
    t.size_override[WEIGHTS.url] = WEIGHTS.size_bytes + 1
    m = manager(tmp_path, t)
    with pytest.raises(DownloadError) as caught:
        m.run(MODEL)
    assert caught.value.code == "size_mismatch" and not m.is_installed(MODEL)


def test_corrupt_download_is_removed_and_never_activated(tmp_path):
    t = ScriptedTransport()
    t.corrupt.add(WEIGHTS.url)
    m = manager(tmp_path, t)
    with pytest.raises(DownloadError) as caught:
        m.run(MODEL)
    assert caught.value.code == "corrupt"
    assert not (m.model_dir(MODEL) / WEIGHTS.name).exists() and staged(tmp_path) == []
    t.corrupt.clear()
    m.run(MODEL)  # a clean retry from nothing works
    assert m.is_installed(MODEL)


def test_cancellation_keeps_progress_and_the_retry_is_atomic(tmp_path):
    t = ScriptedTransport()
    token = CancelToken()
    m = manager(tmp_path, t)

    def emit(event):
        if event["type"] == "progress" and event["bytes_done"] >= 128 * 1024:
            token.cancel()

    with pytest.raises(DownloadCancelled):
        m.run(MODEL, token, emit)
    assert not m.is_installed(MODEL)
    assert not (m.model_dir(MODEL) / WEIGHTS.name).exists()  # nothing half-finished under its real name
    part = tmp_path / "staging" / f"{MODEL.id}--{WEIGHTS.name}.part"
    assert part.exists() and part.stat().st_size > 0
    t.requests.clear()
    m.run(MODEL)
    assert m.is_installed(MODEL) and next(o for u, o in t.requests if u.endswith("weights.gguf")) > 0


def test_not_enough_disk_stops_before_downloading_anything(tmp_path):
    t = ScriptedTransport()
    m = manager(tmp_path, t, free_bytes=lambda: 1024)
    with pytest.raises(DownloadError) as caught:
        m.run(MODEL)
    assert caught.value.code == "disk_low" and t.requests == []


def test_unpinned_release_is_refused_not_guessed(tmp_path):
    pending = bundled_catalog().models[0]
    assert pending.release_pending
    with pytest.raises(DownloadError) as caught:
        manager(tmp_path).run(pending)
    assert caught.value.code == "unpinned"


def test_verified_files_are_not_downloaded_again(tmp_path):
    t = ScriptedTransport()
    m = manager(tmp_path, t)
    m.run(MODEL)
    assert m.verified_bytes(MODEL) == {f.name: f.size_bytes for f in MODEL.files}
    t.requests.clear()
    m.run(MODEL)
    assert t.requests == []


def test_a_modified_file_no_longer_counts_as_verified(tmp_path):
    m = manager(tmp_path)
    m.run(MODEL)
    path = m.model_dir(MODEL) / WEIGHTS.name
    data = bytearray(path.read_bytes())
    data[0] ^= 1
    path.write_bytes(bytes(data))  # same size, new mtime
    assert WEIGHTS.name not in m.verified_bytes(MODEL)
    assert m.remaining_bytes(MODEL) == WEIGHTS.size_bytes


def test_plain_http_downloads_are_refused():
    transport = HttpTransport()
    with pytest.raises(DownloadError) as caught:
        transport.identity("http://example.invalid/model.gguf")
    assert caught.value.code == "refused_url"
    with pytest.raises(DownloadError):
        list(transport.fetch("ftp://example.invalid/model.gguf", 0, None))


def test_scripted_transport_reports_missing_files():
    with pytest.raises(TransportError):
        ScriptedTransport().identity("https://fixture.invalid/nothing")


# ---------------------------------------------------------------- the signed catalog

KEY = b"fixture-signing-key"


def test_signed_catalog_round_trips():
    raw = sign_catalog(CATALOG, HmacVerifier(KEY))
    loaded = load_signed_catalog(raw, HmacVerifier(KEY))
    assert loaded.version == CATALOG.version and [m.id for m in loaded.models] == [m.id for m in CATALOG.models]
    assert loaded.models[0].files == CATALOG.models[0].files


def test_invalid_signature_is_rejected():
    raw = sign_catalog(CATALOG, HmacVerifier(KEY))
    with pytest.raises(CatalogError) as caught:
        load_signed_catalog(raw, HmacVerifier(b"a-different-key"))
    assert caught.value.code == "invalid_signature"


def test_tampered_catalog_is_rejected():
    envelope = json.loads(sign_catalog(CATALOG, HmacVerifier(KEY)))
    envelope["catalog"]["models"][0]["files"][0]["url"] = "https://evil.example/model.gguf"
    with pytest.raises(CatalogError) as caught:
        load_signed_catalog(json.dumps(envelope), HmacVerifier(KEY))
    assert caught.value.code == "invalid_signature"
    assert canonical({"b": 1, "a": 2}) == b'{"a":2,"b":1}'


@pytest.mark.parametrize("raw", [b"not json", b"{}", b'{"catalog": 1, "signature": "00"}', b'{"catalog": {}, "signature": "zz"}'])
def test_malformed_envelopes_are_rejected(raw):
    with pytest.raises(CatalogError) as caught:
        load_signed_catalog(raw, HmacVerifier(KEY))
    assert caught.value.code == "malformed"


def test_unsupported_schema_is_rejected():
    verifier = HmacVerifier(KEY)
    body = {**CATALOG.to_dict(), "schema": 99}
    envelope = {"catalog": body, "key_id": "x", "signature": verifier.sign(canonical(body)).hex()}
    with pytest.raises(CatalogError) as caught:
        load_signed_catalog(json.dumps(envelope), verifier)
    assert caught.value.code == "unsupported_schema"
