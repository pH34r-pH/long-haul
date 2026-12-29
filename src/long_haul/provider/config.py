"""Configuration of the Long Haul local model provider (`long-haul provider`).

One provider offers several local models to T3 Code through one Pi provider entry. Each model names
the server the gateway starts for it: a llama.cpp `llama-server` with one of the measured local
placement profiles, or any OpenAI-compatible server started from a command line.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from ..local_presets import WORKERS

MODEL_ID = r"^[a-z0-9][a-z0-9._-]{0,63}$"
SECTION_NAME = r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$"
PLACEHOLDERS = ("{port}", "{context}", "{api_key}")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


MetadataField = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")]


class ReadinessCheck(_Strict):
    """Host expectations for a backend's JSON metadata, checked after health succeeds."""

    path: str = Field("/props", pattern=r"^/[A-Za-z0-9/_.-]*$")
    context_field: MetadataField | None = None
    expected: dict[MetadataField, StrictStr | StrictInt | StrictBool | tuple[StrictStr, ...]] = {}
    sha256: dict[MetadataField, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = {}

    @model_validator(mode="after")
    def _distinct_fields(self):
        fields = [*self.expected, *self.sha256]
        if self.context_field:
            fields.append(self.context_field)
        if not fields or len(set(fields)) != len(fields):
            raise ValueError("readiness requires one or more distinct metadata fields")
        return self


class LlamaServerBackend(_Strict):
    """A llama.cpp `llama-server` for one model.

    `resident-mtp2`, `partial-mmap-mtp2`, `single-cuda` and `cpu` reuse the measured flags of the
    native Windows executor (`long-haul local`). `generic` is a plain all-layers-on-GPU launch for a
    dense GGUF that fits one device.
    """

    kind: Literal["llama-server"] = "llama-server"
    server: Path
    model: Path = Field(description="GGUF file or the first shard of a split GGUF")
    profile: Literal["resident-mtp2", "partial-mmap-mtp2", "single-cuda", "cpu", "generic", "kolibri", "ministral"]
    devices: str | None = Field(None, description="CUDA ordinals or UUIDs, comma separated")
    cpu_moe_layers: int | None = Field(None, ge=0, le=64)
    draft_depth: int | None = Field(None, ge=0, le=2)
    kv_cache: Literal["f16", "q8_0"] | None = None
    gpu_layers: int = Field(99, ge=0, le=999)
    library_path: tuple[Path, ...] = Field(
        (), description="folders searched first for the server's libraries, such as a CUDA toolkit's bin folder "
                        "when cudart and cuBLAS are not next to llama-server")
    extra_args: tuple[str, ...] = ()
    readiness: ReadinessCheck | None = None

    @model_validator(mode="after")
    def _worker_settings(self):
        if self.profile in WORKERS and (
            self.cpu_moe_layers is not None or self.draft_depth is not None
            or self.kv_cache is not None or self.gpu_layers != 99 or self.extra_args
            or (self.profile == "kolibri" and self.devices is not None)
        ):
            raise ValueError("worker preset conflicts with manual placement or server overrides")
        return self

    @property
    def cuda_devices_required(self) -> int:
        """CUDA devices the profile needs; the provider refuses to start it with fewer visible."""
        if self.profile in ("cpu", "kolibri") or (self.profile == "generic" and self.gpu_layers == 0):
            return 0
        return 2 if self.profile in ("resident-mtp2", "partial-mmap-mtp2") else 1


class CommandBackend(_Strict):
    """Any OpenAI-compatible server started from a command line, such as a LookAtMyQuant server.

    `command` and `environment` values may contain `{port}`, `{context}` and (environment only)
    `{api_key}`. The server must listen on 127.0.0.1 at `{port}` and answer `health_path` with
    HTTP 200 once it can take requests.
    """

    kind: Literal["command"] = "command"
    command: tuple[str, ...] = Field(min_length=1)
    environment: dict[str, str] = {}
    working_directory: Path | None = None
    health_path: str = Field("/health", pattern=r"^/[A-Za-z0-9/_.-]*$")
    api_key_environment: str | None = Field(None, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    readiness: ReadinessCheck | None = None


Backend = Annotated[LlamaServerBackend | CommandBackend, Field(discriminator="kind")]


class HarnessProfile(_Strict):
    """What the gateway lets one model see of the client's request.

    T3 hands Pi its whole tool catalog (82 tools, about 17,000 tokens of schema) and a system prompt
    written for that catalog, whatever the model. A smaller model pays for both on every new thread
    and does better with a few general tools and only the instructions that apply to them, so each
    model names the tools it keeps, in priority order, and the system prompt sections it goes without.
    """

    tools_allow: tuple[str, ...] | None = Field(
        None, description="tool-name globs in priority order; omit to keep every tool the client sends")
    tools_deny: tuple[str, ...] = Field((), description="tool-name globs removed even when allowed")
    tool_description_chars: int | None = Field(
        None, ge=40, le=20_000, description="trim each tool and parameter description to this length")
    tool_budget_chars: int | None = Field(
        None, ge=200, le=1_000_000, description="serialized size the kept tools may take; lower priorities drop first")
    system_drop_blocks: tuple[Annotated[str, Field(pattern=SECTION_NAME)], ...] = Field(
        (), description="names of <name>…</name> system prompt sections to remove, such as instructions "
                        "for tools the model does not get")
    system_drop_lines: tuple[Annotated[str, Field(min_length=1)], ...] = Field(
        (), description="system prompt lines to remove wherever they appear, compared without surrounding spaces")


SERVING_FIELDS = ("context", "max_output", "reasoning", "startup_seconds", "backend")


class ModelEntry(_Strict):
    id: str = Field(pattern=MODEL_ID)
    label: str = Field(min_length=1, max_length=80)
    context: int = Field(ge=2048, le=1_048_576, description="serving context in tokens")
    max_output: int = Field(4096, ge=256, le=131_072)
    reasoning: bool = False
    startup_seconds: float = Field(600, gt=0, le=3600)
    variant_of: str | None = Field(
        None, pattern=MODEL_ID, description="another model whose server and serving settings this one shares; "
                                            "only the label and harness differ, so switching between them is instant")
    harness: HarnessProfile | None = None
    backend: Backend

    @model_validator(mode="after")
    def _output_fits(self):
        if isinstance(self.backend, LlamaServerBackend) and self.backend.profile in WORKERS and self.reasoning:
            raise ValueError("worker presets disable hidden reasoning")
        if self.max_output >= self.context:
            raise ValueError(f"{self.id}: max_output must be smaller than the serving context")
        return self


class AdmissionHook(_Strict):
    """A command asked before a model starts, and again while one runs.

    It admits the work when it exits 0 and prints a JSON object whose `admitted` field is true.
    Exit code 3 or `admitted: false` is its answer that the work must wait. A model starts only on a
    clear yes. A loaded model unloads at once on an answered no; when the command fails, times out
    or prints no answer, the model stays loaded for up to `unanswered_grace_seconds` while the
    command is asked again, so one slow check on a busy host does not cost a reload.
    """

    command: tuple[str, ...] = Field(min_length=1)
    recheck_seconds: float = Field(60, ge=5, le=3600)
    timeout_seconds: float = Field(45, gt=0, le=120)
    unanswered_grace_seconds: float = Field(300, ge=0, le=3600)


class PiOptions(_Strict):
    binary: Path | None = Field(None, description="existing pi or pi.cmd; omit to install Pi into the provider root")
    package: str = "@earendil-works/pi-coding-agent@1.5.2"
    tools: tuple[str, ...] | None = Field(None, description="Pi --tools allowlist; omit for Pi's defaults")


class ProviderConfig(_Strict):
    schema_version: Literal[1] = 1
    instance_id: str = Field("long_haul", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    provider_id: str = Field("long-haul", pattern=MODEL_ID)
    display_name: str = Field("Long Haul", min_length=1, max_length=80)
    port: int = Field(8812, ge=1024, le=65535)
    idle_seconds: int = Field(900, ge=30, le=86_400)
    default_model: str
    models: tuple[ModelEntry, ...] = Field(min_length=1)
    admission: AdmissionHook | None = None
    pi: PiOptions = PiOptions()

    @model_validator(mode="before")
    @classmethod
    def _fill_variants(cls, raw):
        """A variant takes its base model's serving settings, so the two can share one server."""
        models = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(models, (list, tuple)):
            return raw
        bases = {model.get("id"): model for model in models if isinstance(model, dict) and not model.get("variant_of")}
        filled = []
        for model in models:
            base = bases.get(model.get("variant_of")) if isinstance(model, dict) else None
            if base is not None:
                model = {**{key: base[key] for key in SERVING_FIELDS if key in base}, **model}
            filled.append(model)
        return {**raw, "models": filled}

    @model_validator(mode="after")
    def _model_ids(self):
        ids = [entry.id for entry in self.models]
        if len(set(ids)) != len(ids):
            raise ValueError("model ids must be unique")
        if self.default_model not in ids:
            raise ValueError(f"default_model {self.default_model!r} is not one of {ids}")
        for entry in self.models:
            if entry.variant_of is not None:
                self._check_variant(entry)
        return self

    def _check_variant(self, entry: ModelEntry) -> None:
        base = self.model(entry.variant_of)
        if base is None or base.variant_of is not None:
            raise ValueError(f"{entry.id}: variant_of must name a configured model that is not itself a variant")
        if any(getattr(entry, key) != getattr(base, key) for key in SERVING_FIELDS):
            raise ValueError(f"{entry.id}: a variant shares {base.id}'s server, so only its label and harness may differ")

    def model(self, model_id: str) -> ModelEntry | None:
        return next((entry for entry in self.models if entry.id == model_id), None)

    def serving(self, model_id: str) -> ModelEntry | None:
        """The model whose server answers `model_id`: its base model for a variant, else itself."""
        entry = self.model(model_id)
        return self.model(entry.variant_of) if entry is not None and entry.variant_of else entry


def _absolute(value: str | None, base: Path) -> str | None:
    if value is None:
        return None
    path = Path(value)
    return str(path if path.is_absolute() else (base / path).resolve())


def load(path: Path) -> ProviderConfig:
    """Read a provider configuration; relative file paths are relative to the file's folder."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    base = path.resolve().parent
    for entry in raw.get("models", []):
        backend = entry.get("backend", {})
        for key in ("server", "model", "working_directory"):
            if key in backend:
                backend[key] = _absolute(backend[key], base)
    if isinstance(raw.get("pi"), dict) and raw["pi"].get("binary"):
        raw["pi"]["binary"] = _absolute(raw["pi"]["binary"], base)
    return ProviderConfig.model_validate(raw)


def missing_files(config: ProviderConfig) -> list[str]:
    """Files the configuration names that do not exist on this machine."""
    missing = []
    for entry in config.models:
        if entry.variant_of:
            continue  # the same files as its base model
        backend = entry.backend
        if isinstance(backend, LlamaServerBackend):
            for path in (backend.server, backend.model):
                if not path.is_file():
                    missing.append(f"{entry.id}: {path}")
        else:
            executable = Path(backend.command[0])
            if executable.is_absolute() and not executable.is_file():
                missing.append(f"{entry.id}: {executable}")
            if backend.working_directory and not backend.working_directory.is_dir():
                missing.append(f"{entry.id}: {backend.working_directory}")
    if config.pi.binary and not config.pi.binary.is_file():
        missing.append(f"pi: {config.pi.binary}")
    return missing
