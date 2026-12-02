"""Only the owner's own Entra token may fetch the signed build."""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

import pytest

jwt = pytest.importorskip("jwt")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")

_PATH = Path(__file__).resolve().parents[1] / "infra/azure/flash/function_app/owner_auth.py"
_SPEC = importlib.util.spec_from_file_location("flash_owner_auth", _PATH)
owner_auth = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(owner_auth)

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _auth():
    return owner_auth.OwnerAuth("tenant", "client", "owner", signing_key=lambda _token: KEY.public_key())


def _header(key=KEY, **changes):
    claims = {"iss": "https://login.microsoftonline.com/tenant/v2.0", "aud": "client", "oid": "owner",
              "scp": "download", "exp": int(time.time()) + 300}
    claims.update(changes)
    return "Bearer " + jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256")


def test_owner_token_is_accepted():
    assert _auth().status(_header()) == 200


@pytest.mark.parametrize("changes", [{"oid": "someone-else"}, {"oid": None}, {"scp": "other"}, {"scp": None}])
def test_other_accounts_and_scopes_are_forbidden(changes):
    assert _auth().status(_header(**changes)) == 403


@pytest.mark.parametrize("changes", [
    {"aud": "another-app"}, {"iss": "https://login.microsoftonline.com/another/v2.0"},
    {"exp": 1}, {"exp": None}, {"key": OTHER_KEY},
])
def test_invalid_tokens_are_refused(changes):
    assert _auth().status(_header(**changes)) == 401


@pytest.mark.parametrize("header", ["", "Bearer", "Bearer not-a-token", "Basic abc"])
def test_missing_or_malformed_headers_are_refused(header):
    assert _auth().status(header) == 401


def test_unsigned_tokens_are_refused():
    token = jwt.encode({"oid": "owner", "aud": "client"}, None, algorithm="none")
    assert _auth().status("Bearer " + token) == 401


def test_missing_configuration_is_an_error():
    with pytest.raises(ValueError):
        owner_auth.OwnerAuth("tenant", "client", "")
