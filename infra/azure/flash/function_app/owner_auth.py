"""Decide whether a request for the signed build comes from the owner.

The caller sends a Microsoft Entra access token for this gateway. The signature is checked against
the tenant's published keys, then the issuer, audience, expiry, scope and the owner's object id.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import jwt

SCOPE = "download"


class OwnerAuth:
    def __init__(self, tenant_id: str, client_id: str, owner_object_id: str,
                 signing_key: Callable[[str], Any] | None = None) -> None:
        if not (tenant_id and client_id and owner_object_id):
            raise ValueError("owner sign-in is not configured")
        self.issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
        self.client_id = client_id
        self.owner_object_id = owner_object_id
        if signing_key is None:
            keys = jwt.PyJWKClient(f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys")
            signing_key = lambda token: keys.get_signing_key_from_jwt(token).key
        self._signing_key = signing_key

    def status(self, authorization: str) -> int:
        """200 for the owner, 403 for another signed-in account, 401 for anything else."""
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return 401
        try:
            claims = jwt.decode(token, self._signing_key(token), algorithms=["RS256"], audience=self.client_id,
                                issuer=self.issuer, options={"require": ["exp", "iss", "aud"]})
        except jwt.PyJWTError:
            return 401
        if claims.get("oid") != self.owner_object_id or SCOPE not in str(claims.get("scp", "")).split():
            return 403
        return 200
