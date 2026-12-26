"""Blob-backed ledger store with ETag-conditional writes (shared by the Function and the bridge)."""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


class BlobStore:
    """``container`` is an azure-storage-blob ContainerClient; one blob holds the whole ledger."""

    def __init__(self, container: Any, name: str = "flash-ledger.json") -> None:
        self.blob = container.get_blob_client(name)

    def load(self) -> tuple[dict[str, Any], str | None]:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            download = self.blob.download_blob()
        except ResourceNotFoundError:
            return {}, None
        data = json.loads(download.readall())
        return (data if isinstance(data, dict) else {}), download.properties.etag

    def save(self, state: Mapping[str, Any], token: str | None) -> bool:
        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceExistsError, ResourceModifiedError

        payload = json.dumps(state, separators=(",", ":")).encode()
        try:
            if token is None:
                self.blob.upload_blob(payload, overwrite=False)
            else:
                self.blob.upload_blob(payload, overwrite=True, etag=token, match_condition=MatchConditions.IfNotModified)
        except (ResourceExistsError, ResourceModifiedError):
            return False
        return True
