"""Release catalog: which assistants exist, what files they need, and what was measured.

The catalog is data, not code. A downloaded catalog must carry a signature that a pinned
verifier accepts before anything in it is trusted. Weights hashes and sizes come from the release
manifest; an entry whose files lack a pinned URL or SHA-256 is ``release_pending`` and the
downloader refuses to activate it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from typing import Any, Protocol

CATALOG_SCHEMA = 1


class CatalogError(ValueError):
    """The catalog cannot be trusted. ``code`` is stable; the message is for the log."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ArtifactFile:
    name: str
    size_bytes: int
    url: str | None = None
    sha256: str | None = None
    kind: str = "weights"  # weights | runtime

    @property
    def pinned(self) -> bool:
        return bool(self.url) and bool(self.sha256) and len(self.sha256) == 64


@dataclass(frozen=True)
class Evidence:
    """One measurement on named hardware. Never extrapolated to other hardware."""

    id: str
    placement: str
    gpu_class: str | None
    gpu_count: int
    context_tokens: int
    decode_tps_min: float
    decode_tps_max: float
    measured_at: str  # ISO date
    source: str = ""
    incremental_watts: float | None = None


@dataclass(frozen=True)
class Placement:
    profile: str
    label: str
    min_gpus: int
    min_vram_mib_each: int
    min_ram_bytes: int
    min_driver: str | None = None
    experimental: bool = False
    evidence: tuple[Evidence, ...] = ()


@dataclass(frozen=True)
class CatalogModel:
    id: str
    name: str
    size_label: str
    blurb: str
    quality_rank: int
    license: str
    context_tokens: int
    files: tuple[ArtifactFile, ...]
    placements: tuple[Placement, ...]
    needs_gpu: bool = True
    qualified: bool = True  # False: listed for transparency, never offered

    @property
    def weights_bytes(self) -> int:
        return sum(f.size_bytes for f in self.files if f.kind == "weights")

    @property
    def total_bytes(self) -> int:
        return sum(f.size_bytes for f in self.files)

    @property
    def release_pending(self) -> bool:
        return not all(f.pinned for f in self.files)


@dataclass(frozen=True)
class Catalog:
    version: str
    issued_at: str
    models: tuple[CatalogModel, ...]

    def model(self, model_id: str) -> CatalogModel | None:
        return next((m for m in self.models if m.id == model_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {"schema": CATALOG_SCHEMA, "version": self.version, "issued_at": self.issued_at,
                "models": [asdict(m) for m in self.models]}


# ---------------------------------------------------------------- (de)serialisation

def _evidence(raw: dict[str, Any]) -> Evidence:
    return Evidence(**raw)


def _placement(raw: dict[str, Any]) -> Placement:
    raw = dict(raw)
    raw["evidence"] = tuple(_evidence(e) for e in raw.get("evidence", ()))
    return Placement(**raw)


def _model(raw: dict[str, Any]) -> CatalogModel:
    raw = dict(raw)
    raw["files"] = tuple(ArtifactFile(**f) for f in raw["files"])
    raw["placements"] = tuple(_placement(p) for p in raw.get("placements", ()))
    return CatalogModel(**raw)


def catalog_from_dict(raw: dict[str, Any]) -> Catalog:
    try:
        if raw.get("schema") != CATALOG_SCHEMA:
            raise CatalogError("unsupported_schema", f"catalog schema {raw.get('schema')!r} is not supported")
        return Catalog(version=str(raw["version"]), issued_at=str(raw["issued_at"]),
                       models=tuple(_model(m) for m in raw["models"]))
    except CatalogError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise CatalogError("malformed", f"catalog is malformed: {type(error).__name__}") from error


# ---------------------------------------------------------------- signatures

def canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


class Verifier(Protocol):
    def verify(self, message: bytes, signature: bytes) -> bool: ...


class HmacVerifier:
    """Shared-secret verifier for fixtures and offline builds. Production releases use Ed25519."""

    def __init__(self, key: bytes):
        self._key = key

    def sign(self, message: bytes) -> bytes:
        return hmac.new(self._key, message, hashlib.sha256).digest()

    def verify(self, message: bytes, signature: bytes) -> bool:
        return hmac.compare_digest(self.sign(message), signature)


class Ed25519Verifier:
    """Public-key verifier. Needs the optional `cryptography` package, which the installer bundles."""

    def __init__(self, public_key: bytes):
        self._public = public_key

    def verify(self, message: bytes, signature: bytes) -> bool:
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PublicKey,
            )
        except ImportError as error:  # pragma: no cover - environment dependent
            raise CatalogError("verifier_unavailable", "Ed25519 verification needs the cryptography package") from error
        try:
            Ed25519PublicKey.from_public_bytes(self._public).verify(signature, message)
        except (InvalidSignature, ValueError):
            return False
        return True


def sign_catalog(catalog: Catalog, signer: HmacVerifier, key_id: str = "fixture") -> bytes:
    body = catalog.to_dict()
    envelope = {"catalog": body, "key_id": key_id, "signature": signer.sign(canonical(body)).hex()}
    return json.dumps(envelope, sort_keys=True).encode("utf-8")


def load_signed_catalog(raw: bytes | str, verifier: Verifier) -> Catalog:
    """Parse and verify a signed envelope. Anything off raises `CatalogError`; nothing is half-trusted."""
    try:
        envelope = json.loads(raw)
        body, signature = envelope["catalog"], bytes.fromhex(envelope["signature"])
        if not isinstance(body, dict):
            raise TypeError("catalog body")
    except (ValueError, KeyError, TypeError) as error:
        raise CatalogError("malformed", "signed catalog envelope is malformed") from error
    if not verifier.verify(canonical(body), signature):
        raise CatalogError("invalid_signature", "catalog signature does not match")
    return catalog_from_dict(body)


# ---------------------------------------------------------------- the catalog that ships in the installer

_GIB = 1024 ** 3
QWEN4_ID = "qwen4-35b-a3b"
QWEN35_ID = "qwen3.5-9b"

_DUAL_1070_EVIDENCE = (
    Evidence(id="anchorage-2026-12-06-resident", placement="resident-mtp2", gpu_class="gtx-1070", gpu_count=2,
             context_tokens=8192, decode_tps_min=40.9, decode_tps_max=44.8, measured_at="2026-12-06",
             source="Anchorage qwen4 placement matrix"),
    Evidence(id="anchorage-2026-12-06-partial", placement="partial-mmap-mtp2", gpu_class="gtx-1070", gpu_count=2,
             context_tokens=8192, decode_tps_min=35.4, decode_tps_max=36.3, measured_at="2026-12-06",
             source="Anchorage qwen4 placement matrix"),
)


def bundled_catalog() -> Catalog:
    """Models whose sizes were checked locally.

    URLs and SHA-256 digests are filled in by the release manifest; until then the downloader
    refuses these entries (``release_pending``) instead of guessing.
    """
    qwen4 = CatalogModel(
        id=QWEN4_ID, name="Qwen 4", size_label="35B", quality_rank=100, license="Apache-2.0",
        blurb="A capable assistant for writing, explaining documents, and programming.",
        context_tokens=8192,
        files=(ArtifactFile("Qwen4-35B-A3B-UD-IQ2_XXS.gguf", 23_396_782_368),
               ArtifactFile("assistant-engine-win-x64.zip", 0, kind="runtime")),
        placements=(
            Placement("resident-mtp2", "Both graphics cards", min_gpus=2, min_vram_mib_each=7000,
                      min_ram_bytes=16 * _GIB, min_driver="528.33", evidence=_DUAL_1070_EVIDENCE[:1]),
            Placement("partial-mmap-mtp2", "Both graphics cards, lighter on memory", min_gpus=2,
                      min_vram_mib_each=7000, min_ram_bytes=8 * _GIB, min_driver="528.33",
                      evidence=_DUAL_1070_EVIDENCE[1:]),
            Placement("single-cuda", "One graphics card", min_gpus=1, min_vram_mib_each=8000,
                      min_ram_bytes=24 * _GIB, min_driver="528.33", experimental=True),
        ))
    qwen35 = CatalogModel(
        id=QWEN35_ID, name="Qwen 3.5", size_label="9B", quality_rank=60, license="Apache-2.0",
        blurb="A smaller, faster assistant for everyday writing and summaries.",
        context_tokens=8192,
        files=(ArtifactFile("Qwen3.5-9B-Q4_K_M.gguf", 5_680_522_464),
               ArtifactFile("assistant-engine-win-x64.zip", 0, kind="runtime")),
        placements=(Placement("generic", "Your graphics card", min_gpus=1, min_vram_mib_each=7000,
                              min_ram_bytes=8 * _GIB, min_driver="528.33", experimental=True),))
    lightweight = CatalogModel(
        id="lightweight-cpu", name="Small assistant", size_label="~1B", quality_rank=10, license="unknown",
        blurb="Planned fallback for computers without a graphics card.", context_tokens=4096,
        files=(ArtifactFile("lightweight.gguf", 0),), placements=(), needs_gpu=False, qualified=False)
    return Catalog(version="bundled-0", issued_at="2026-12-13", models=(qwen4, qwen35, lightweight))
