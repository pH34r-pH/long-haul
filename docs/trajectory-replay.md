# Replay a retained repository trajectory

Use `replay-trajectory` with a retained canonical `HarnessResult` and its semantic JSONL. Obtain the result fingerprint from the independent record of the attempt and use current resource-policy admission for access. The replay applies a caller-supplied read budget to the result, trace, and optional progress policy.

```sh
python -m long_haul replay-trajectory result.json semantic-trace.jsonl \
  --expected-result-fingerprint "$RETAINED_RESULT_FINGERPRINT" \
  --max-bytes "$READ_BUDGET_BYTES"
```

Add `--progress-policy progress-policy.json` to replay the same trajectory with alternate thresholds. For example, `{"repeated_failure_limit": 3}` changes the failure threshold and retains the other defaults. The receipt records the effective policy and the observed replay source and Python dependency identities. It rejects completed actions with mixed normalization identities because their argument fingerprints may be incomparable.

The receipt preserves the original terminal state, candidate disposition, and acceptance state. It separates lifecycle events from completed tool actions and identifies the sequences where the replay would signal an intervention. Replay reads the entire observed trace, including events after the first hypothetical stop. Zero-event failures remain visible. The summed durations are observed tool timings, with missing durations counted separately. Critical-path costs, dependency overlap, wall time saved, evaluator acceptance, and model performance require separate evidence.

## Check a repository retry after interruption

Use `long_haul.work.repository_resume` for a first attempt that produced
no candidate and ended in cancellation, timeout, a provider failure or a
harness crash. This reader is separate from the launch and retry policy.
It never authorizes restarting a worker or reusing a discarded workspace.

1. Retain the frozen contract, authorized repository context event and
   original result and trace. Keep the result fingerprint independently.
   The trusted event store must contain the worker's semantic actions and
   input receipts in their original order.
2. After cleanup, append `interruption_event(first_result)` on the control
   side. Retain the store's nonempty `ChainCheckpoint` independently before
   resuming. Rebuild the work checkpoint and render the bounded digest at
   that cutoff. Keep the original character limit.
3. A separately admitted retry starts a fresh session from the frozen base.
   Preserve its canonical result and trace and the independent result pin,
   even on failure. The hosted fixture uses a deterministic provider.
4. For readback, admit a bounded local event store under the applicable
   resource policy. The byte budget below covers the two result and trace
   pairs. Bound the event store separately before reading it.

```python
from long_haul.work.repository_resume import RetainedTrace, verify_interrupted_resume

retry_result = verify_interrupted_resume(
    contract, store, interruption_anchor,
    RetainedTrace(first_bytes, first_trace, first_pin),
    RetainedTrace(retry_bytes, retry_trace, retry_pin),
    max_bytes=read_budget, max_chars=original_digest_limit,
)
```

The reader verifies the event chain, projects only the anchored prefix,
and reconstructs the retry links. Later events cannot change that digest.
It returns the verified worker result with acceptance still unevaluated.
Only a settled frozen candidate with its own independent packet and packet
pin can proceed to `readback_repository_attempt`. Keep the interrupted
attempt and its cost in the record. A matching replay alone establishes
neither real-model competence nor scoring eligibility.

The fixture exercises the repository trace inputs for Long-Haul #118 and the #64 benchmark. Scored qualification requires the frozen task, independent evaluator, and admitted execution specified by those issues. [Trace-driven research](https://github.com/pH34r-pH/long-haul/issues/118) · [Repository benchmark](https://github.com/pH34r-pH/long-haul/issues/64)
