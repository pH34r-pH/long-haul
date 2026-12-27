"""Offered traffic is independent of actual token counts, placement and cache state."""
from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..models import canonical_json
from ..runtime import Timing
from .store import Workload


class MatrixWorkload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    prompt: str
    max_tokens: int = Field(default=32, ge=1, le=4096)
    temperature: float = Field(default=0, ge=0, allow_inf_nan=False)
    repetitions: int = Field(default=1, ge=1, le=100)
    shape: str | None = Field(default=None, min_length=1)
    seed: int | None = Field(default=None, strict=True, ge=0, le=2147483647)
    context_tokens: int | None = Field(default=None, strict=True, ge=1, le=2147483647)
    prompt_mode: Literal["runtime-default", "rendered"] = "runtime-default"

    @property
    def request_fields(self) -> dict:
        return self.model_dump(exclude={"name", "shape", "repetitions"})

    def observed(self, timing: Timing, *, width: int = 1) -> Workload:
        # Preserve old matrices' workload shape. Every comparative campaign
        # supplies a shape, even for one independent request.
        measured = Workload.from_timing(self.name, timing)
        if self.shape is None:
            return measured
        digest = hashlib.sha256(canonical_json({"width": width, **self.request_fields}).encode()).hexdigest()
        return Workload(**measured.model_dump(exclude={"shape", "request_digest"}),
                        shape=self.shape, request_digest=digest)


def crew_workloads(repetitions: int = 2, max_tokens: int = 128, seed: int = 7) -> list[MatrixWorkload]:
    """Synthetic fixed inputs. No model response becomes another request's context."""
    prefix = (
        "Mission: choose a placement for a 4 GiB working set. A and B each have 3 GiB "
        "of free VRAM. C has 6 GiB and a validated resident profile. A and B have only "
        "a relayed link. Require measured direct links for synchronous execution.\n"
    )
    repository = "\n".join(
        f"# src/convert_{index:02d}.py\ndef size_{index:02d}(gib):\n"
        f"    if gib {'<=' if index == 17 else '<'} 0:\n        raise ValueError\n    return gib * 1024\n"
        for index in range(40)
    )
    cases = [
        ("navigator", "independent", "List two measurements needed to compare inference throughput."),
        ("engineer", "independent", "Explain how to test a parser that accepts MiB and GiB."),
        ("plan", "shared-prefix", prefix + "As navigator, propose a plan and identify missing evidence."),
        ("challenge", "shared-prefix", prefix + "As engineer, challenge a proposed A+B split."),
        ("reconcile", "deliberation", prefix + (
            "Scripted independent positions: Navigator proposes C. Engineer objects that the required "
            "runtime identity was never measured on C. Summarize the objection and next check.")),
        ("resume", "resumption", ("Synthetic task digest: Fix parse_mib. Scope: parser.py only. "
         "Verified: 1 GiB maps to 1024 MiB. Unresolved: negative sizes pass. "
         "List the next edit and an independent check.")),
        ("patch", "engineering", ("Return a minimal Python patch to reject negatives before converting GiB "
         "to MiB. Preserve zero.\ndef to_mib(gib):\n    return gib * 1024\n")),
        ("review", "review", ("A patch adds 'if gib <= 0: raise ValueError' to a size converter "
         "that must allow zero. Identify the regression and give a failing test.")),
        ("investigate", "repository", repository + (
            "\nEach converter must allow zero and reject negatives. Identify the faulty file and function, "
            "quote the offending condition, and propose a regression test.")),
    ]
    return [MatrixWorkload(name=name, shape=shape, prompt=prompt, repetitions=repetitions,
                           max_tokens=max_tokens, seed=seed) for name, shape, prompt in cases]
