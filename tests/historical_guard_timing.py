"""Bounded wall-time observations for the public historical guard qualification."""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic_ns

STAGES = ("first_worker", "resumed_worker", "control_evaluator", "candidate_evaluator_readback")


@dataclass
class _Stage:
    name: str
    start: int
    end: int | None = None
    status: str = "running"
    disposition: str | None = None


class GuardTiming:
    def __init__(self, clock=monotonic_ns):
        self.clock = clock
        self.last = 0
        self.origin = self._read_clock()
        self.stages = []
        self.active = None
        self.summary_digest = None
        self.finished = False

    def _read_clock(self):
        value = self.clock()
        if type(value) is not int or value < 0:
            raise ValueError("clock must return nonnegative integer nanoseconds")
        if value < self.last:
            raise ValueError("clock reversed")
        self.last = value
        return value

    @contextmanager
    def stage(self, name):
        if self.finished or self.active is not None or len(self.stages) >= len(STAGES):
            raise ValueError("stage cannot start")
        if self.stages and self.stages[-1].status != "returned":
            raise ValueError("cannot continue after a failed stage")
        if name != STAGES[len(self.stages)]:
            raise ValueError("stage order mismatch")
        stage = _Stage(name, self._read_clock() - self.origin)
        self.stages.append(stage)
        self.active = stage
        try:
            yield stage
        except BaseException:
            stage.status = "raised"
            raise
        else:
            stage.status = "returned"
        finally:
            try:
                stage.end = self._read_clock() - self.origin
            except ValueError:
                stage.status = "clock_error"
                raise
            finally:
                self.active = None

    def summary(self, summary_bytes):
        if self.finished or self.active is not None or len(self.stages) != len(STAGES):
            raise ValueError("summary requires all stages")
        if any(stage.status != "returned" for stage in self.stages):
            raise ValueError("summary requires returned stages")
        if self.summary_digest is not None:
            raise ValueError("summary already recorded")
        self.summary_digest = "sha256:" + sha256(summary_bytes).hexdigest()

    def finish(self):
        if self.finished or self.active is not None:
            raise ValueError("cannot finish timing")
        outer = self._read_clock() - self.origin
        self.finished = True
        records = [{"name": s.name, "status": s.status, "start_ns": s.start,
                    "end_ns": s.end, "elapsed_ns": None if s.end is None else s.end - s.start,
                    "disposition": s.disposition} for s in self.stages]
        records.extend({"name": name, "status": "not_started", "start_ns": None,
                        "end_ns": None, "elapsed_ns": None, "disposition": None}
                       for name in STAGES[len(records):])
        measured = sum(s["elapsed_ns"] for s in records if s["elapsed_ns"] is not None)
        clock_error = any(s.status == "clock_error" for s in self.stages)
        return {"qualification": "historical-guard-timing-v1", "summary_sha256": self.summary_digest,
                "outer_elapsed_ns": outer, "stages_elapsed_ns": measured,
                "other_elapsed_ns": None if clock_error else outer - measured,
                "stages": records, "tokens": None, "gpu": None, "energy": None, "cost": None}
