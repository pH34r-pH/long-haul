"""Owner-supplied comparisons for the focused Python project runner."""

from __future__ import annotations

from pydantic import Field, model_validator

from .local_handoff import Text, _Record


class WorkerProfile(_Record):
    artifact_key: str = Field(pattern=r"^artifact-v2:[0-9a-f]{64}$")
    build_id: Text
    profile_id: Text
    evidence: Text
    planned: int = Field(gt=0)
    body: int = Field(ge=0)
    function: int | None = Field(default=None, ge=0)
    stage_below_percent: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def counts(self):
        if max(self.body, self.function or 0) > self.planned:
            raise ValueError("accepted tasks exceed planned tasks")
        return self

    @property
    def output(self):
        return "function" if (self.function or 0) > self.body else "body"

    @property
    def staged(self):
        return max(self.body, self.function or 0) * 100 < self.planned * self.stage_below_percent

    def verify(self, binding):
        if (
            binding is None
            or binding.artifact_key != self.artifact_key
            or binding.profile_id != self.profile_id
            or binding.runtime.build_id != self.build_id
        ):
            raise ValueError("worker profile does not match the active runtime and model")


def adapt(design, worker: WorkerProfile):
    """Resolve defaults before admission. Replaying an admission never reselects a shape."""
    if not isinstance(design, dict) or design.get("mode") != "focused" or "worker" in design:
        raise ValueError("supply a fresh focused design for worker adaptation")
    tasks = design.get("tasks")
    if not isinstance(tasks, dict) or not all(isinstance(t, dict) for t in tasks.values()):
        raise ValueError("expected task designs")
    return {
        **design,
        "worker": worker.model_dump(),
        "tasks": {key: {"output": worker.output, **task} for key, task in tasks.items()},
    }
