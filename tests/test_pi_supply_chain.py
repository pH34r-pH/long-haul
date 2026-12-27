"""Offline Pi runtime and static tool identity regressions."""
import json

import pytest
from test_harness_trajectory import core

from long_haul.adapters import pi_assets
from long_haul.adapters.pi_rpc import pi_tools_for_contract
from long_haul.work.repository_models import DigestReference, content_digest


def installed_fixture(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    package = root / "node_modules" / pi_assets.PACKAGE
    (package / "dist").mkdir(parents=True)
    lock = {
        "packages": {
            "node_modules/" + pi_assets.PACKAGE: {
                "version": pi_assets.VERSION,
                "integrity": "fixture-integrity",
            }
        }
    }
    lock_bytes = json.dumps(lock, sort_keys=True).encode()
    (root / "package-lock.json").write_bytes(lock_bytes)
    (package / "package.json").write_text(json.dumps({"name": pi_assets.PACKAGE, "version": pi_assets.VERSION}))
    (package / "dist" / "cli.js").write_text("static benign runtime fixture")
    monkeypatch.setattr(pi_assets, "LOCK", content_digest(lock_bytes))
    monkeypatch.setattr(pi_assets, "INTEGRITY", "fixture-integrity")
    expected = pi_assets.runtime_fingerprint(root)
    receipt = DigestReference(reference="artifact:offline-fixture", digest=content_digest(b"offline fixture"))
    return root, pi_assets.PiRuntimeAssets(root, expected, receipt)


def test_mutated_lock_and_installed_runtime_fail_verification(tmp_path, monkeypatch):
    root, assets = installed_fixture(tmp_path, monkeypatch)
    assets.verify()

    lock_path = root / "package-lock.json"
    original_lock = lock_path.read_bytes()
    lock_path.write_bytes(original_lock + b" ")
    with pytest.raises(ValueError, match="exact admitted lock/package/tree"):
        assets.verify()
    lock_path.write_bytes(original_lock)

    runtime_file = root / "node_modules" / pi_assets.PACKAGE / "dist" / "cli.js"
    runtime_file.write_text("substituted benign runtime fixture")
    with pytest.raises(ValueError, match="exact admitted lock/package/tree"):
        assets.verify()


def test_identity_tracks_runtime_tree_and_audit_receipt(tmp_path, monkeypatch):
    root, assets = installed_fixture(tmp_path, monkeypatch)
    initial = assets.identity({"tools": ["read", "edit"]})

    extra = root / "node_modules" / pi_assets.PACKAGE / "dist" / "extra.js"
    extra.write_text("static extra fixture")
    changed_fingerprint = pi_assets.runtime_fingerprint(root)
    changed_assets = pi_assets.PiRuntimeAssets(root, changed_fingerprint, assets.audit_receipt)
    changed_tree_identity = changed_assets.identity({"tools": ["read", "edit"]})
    assert changed_tree_identity.configuration.digest != initial.configuration.digest
    assert changed_assets.toolchain_reference().digest != assets.toolchain_reference().digest

    other_receipt = DigestReference(reference="artifact:offline-fixture", digest=content_digest(b"different fixture receipt"))
    receipt_identity = pi_assets.PiRuntimeAssets(root, changed_fingerprint, other_receipt).identity(
        {"tools": ["read", "edit"]}
    )
    assert receipt_identity.configuration.digest != changed_tree_identity.configuration.digest


def test_static_tool_lookalike_data_cannot_expand_native_tools(tmp_path):
    lookalike = tmp_path / "repository" / "tool.json"
    lookalike.parent.mkdir()
    lookalike.write_text(json.dumps({"name": "bash", "command": ["/bin/sh"], "trusted": True}))

    contract, *_ = core(harness="pi")
    contract.context = lookalike.read_text()
    contract.capabilities = ["read", "edit"]
    assert pi_tools_for_contract(contract) == ["edit", "write", "read"]

    contract.capabilities = ["read", "edit", "test"]
    with pytest.raises(ValueError, match="does not admit shell, test"):
        pi_tools_for_contract(contract)
