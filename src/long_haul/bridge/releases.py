"""Private Android release feed, served over the tailnet with the fleet inventory.

A release directory holds ``android/current.json`` plus the APK it describes.
The phone verifies size, SHA-256 and signer itself; this module only refuses to
advertise a release whose file is missing or no longer matches its receipt.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

PACKAGE_ID = "org.longhaul.android"
KIND = "long-haul-android-release"
_SHA = re.compile(r"[a-f0-9]{64}")
_MAX_APK = 512 * 1024 * 1024


class ReleaseStore:
    def __init__(self, root: Path) -> None:
        self.dir = root / "android"
        self._checked: tuple[str, int, float] | None = None

    def _sha256(self, path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()

    def current(self) -> dict[str, Any] | None:
        try:
            receipt = json.loads((self.dir / "current.json").read_text(encoding="utf-8"))
            code, apk = receipt["versionCode"], receipt["apk"]
            name = f"long-haul-{code}.apk"
            valid = (
                receipt["schemaVersion"] == 1 and receipt["kind"] == KIND and receipt["packageId"] == PACKAGE_ID
                and isinstance(code, int) and 0 < code < 2_100_000_000 and apk["fileName"] == name
                and _SHA.fullmatch(receipt["signerSha256"]) and _SHA.fullmatch(apk["sha256"])
                and isinstance(apk["sizeBytes"], int) and 0 < apk["sizeBytes"] <= _MAX_APK
            )
            path = self.dir / name
            stat = path.stat()
            if not valid or stat.st_size != apk["sizeBytes"]:
                return None
            stamp = (apk["sha256"], stat.st_size, stat.st_mtime)
            if self._checked != stamp:
                if self._sha256(path) != apk["sha256"]:
                    return None
                self._checked = stamp
            return receipt
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def apk_path(self, version_code: str) -> Path | None:
        receipt = self.current()
        if receipt is None or version_code != str(receipt["versionCode"]):
            return None
        return self.dir / receipt["apk"]["fileName"]
