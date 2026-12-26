"""Let this host contribute toy-job compute while the owner keeps a switch on.

The work runs in a separate worker process and the bridge verifies the answer itself, so the
evidence keeps the rule that a worker never certifies its own result. It is the synthetic F0
toy job, not a benchmark or a qualification.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import Any

from . import flash_jobs as jobs
from .flash_sessions import FlashLedger

SOURCE = "host"
PAUSE_S = 5.0


def run_worker(job_input: list[int], timeout: float = 30.0) -> object:
    """Solve the toy job in a child process; the parent stays the verifier."""
    done = subprocess.run([sys.executable, "-m", "long_haul.bridge.toy_worker"], input=json.dumps(job_input),
                          capture_output=True, text=True, timeout=timeout, check=True)
    return json.loads(done.stdout)


class HostContributor:
    def __init__(self, ledger: FlashLedger, vessel: dict[str, Any], key: bytes, worker=run_worker) -> None:
        self.ledger, self.vessel, self.key, self.worker = ledger, vessel, key, worker
        self.accepted = 0
        self.error: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set(self, on: bool) -> None:
        with self._lock:
            if on and not self.running:
                self.error = None
                self._stop.clear()
                self.ledger.enroll(vessel_id=self.vessel["id"], name=self.vessel["name"],
                                   resources=self.vessel["resources"], tailscale_name=self.vessel["tailscaleName"])
                self._thread = threading.Thread(target=self._loop, name="host-contributor", daemon=True)
                self._thread.start()
            elif not on:
                self._stop.set()

    def run_once(self) -> None:
        job = jobs.claim(self.key)
        accepted = jobs.verify(self.key, job["token"], self.worker(job["input"]))
        self.ledger.record_session(contract_id=jobs.CONTRACT_ID, job_id=accepted["job_id"], attempt_id=accepted["attempt_id"],
                                   tier=jobs.TIER, source=SOURCE, vessel_id=self.vessel["id"])
        self.accepted += 1

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as error:  # noqa: BLE001 - surface any failure and stop the switch
                self.error = f"Stopped: {type(error).__name__}"
                return
            self._stop.wait(PAUSE_S)

    def state(self) -> dict[str, Any]:
        return {"on": self.running and not self._stop.is_set(), "accepted": self.accepted, "error": self.error,
                "vesselId": self.vessel["id"], "workload": "synthetic F0 toy job (CPU), not a benchmark"}
