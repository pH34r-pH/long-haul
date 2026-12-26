from __future__ import annotations

import pytest

from long_haul.bridge import flash_jobs as jobs
from long_haul.bridge.flash_sessions import FlashLedger, MemoryStore, ReplayError

KEY = b"k" * 32


def _solve(job: dict) -> dict:
    return {"count": len(job["input"]), "sum": sum(job["input"])}


def test_honest_result_is_accepted_and_binds_the_job() -> None:
    job = jobs.claim(KEY)
    accepted = jobs.verify(KEY, job["token"], _solve(job))
    assert accepted["job_id"] == job["jobId"] and job["contractId"] == jobs.CONTRACT_ID


def test_wrong_result_forged_expired_and_foreign_tokens_are_rejected() -> None:
    now = [100.0]
    job = jobs.claim(KEY, lambda: now[0])
    with pytest.raises(jobs.ResultRejected):
        jobs.verify(KEY, job["token"], {"count": job["input"].__len__(), "sum": 0}, lambda: now[0])
    with pytest.raises(jobs.ClaimError):
        jobs.verify(b"x" * 32, job["token"], _solve(job), lambda: now[0])
    body, sig = job["token"].split(".")
    with pytest.raises(jobs.ClaimError):
        jobs.verify(KEY, body + "." + sig[::-1], _solve(job), lambda: now[0])
    now[0] += jobs.WALL_SECONDS + 1
    with pytest.raises(jobs.ClaimError):
        jobs.verify(KEY, job["token"], _solve(job), lambda: now[0])
    with pytest.raises(jobs.ClaimError):
        jobs.verify(KEY, "garbage", {}, lambda: now[0])


def test_an_accepted_attempt_cannot_be_recorded_twice() -> None:
    ledger = FlashLedger(MemoryStore())
    job = jobs.claim(KEY)
    accepted = jobs.verify(KEY, job["token"], _solve(job))
    ledger.record_session(contract_id=jobs.CONTRACT_ID, job_id=accepted["job_id"], attempt_id=accepted["attempt_id"], tier="F0")
    with pytest.raises(ReplayError):
        ledger.record_session(contract_id=jobs.CONTRACT_ID, job_id=accepted["job_id"], attempt_id=accepted["attempt_id"], tier="F0")


def test_concurrent_writers_do_not_lose_updates() -> None:
    store = MemoryStore()
    a, b = FlashLedger(store), FlashLedger(store)
    a.record_session(contract_id="c", job_id="1", attempt_id="1", tier="F0")
    original_save = store.save
    calls = []

    def racing_save(state, token):
        if not calls:  # another instance wins the first write
            calls.append(1)
            a.record_session(contract_id="c", job_id="2", attempt_id="2", tier="F0")
        return original_save(state, token)

    store.save = racing_save
    b.record_session(contract_id="c", job_id="3", attempt_id="3", tier="F0")
    assert set(store.state["jobs"]) == {"1", "2", "3"}
