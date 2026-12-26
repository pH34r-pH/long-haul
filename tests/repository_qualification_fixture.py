"""Select pinned public fixture context and read back the arithmetic fixture."""

from dataclasses import replace

from test_repository_context import admission, selection

from long_haul.work.harness import semantic_trace_bytes
from long_haul.work.repository_attempt import readback_repository_attempt
from long_haul.work.repository_context import (
    select_repository_context,
    verify_repository_context,
)
from long_haul.work.repository_models import (
    ContextLookup,
    DigestReference,
    content_digest,
)
from long_haul.work.trace_replay import replay_trajectory


def select_fixture_context(source, work, session, paths):
    """Admit the contract's base tree even when the working checkout contains a later answer."""
    extension = work.repository_work
    use = {
        "caller_id": session.session_id,
        "crew_id": session.crew_id,
        "contract_id": work.contract_id,
        "mission_id": work.mission_id,
        "purpose": "repository-task",
    }
    spec = selection(
        *(ContextLookup(path=path) for path in paths),
        task=extension.task,
        environment=extension.environment,
        use=use,
    )
    permissions = {}
    for lookup in spec.lookups:
        grant = admission(source.read(lookup.path))
        request = grant.request.model_copy(update={**use, "repository_id": source.source.repository_id})
        permissions[lookup.path] = replace(grant, request=request)
    view = select_repository_context(source, spec, permissions)
    assert verify_repository_context(source, view.manifest, permissions) == view
    work.repository_work = extension.model_copy(update={
        "context_manifest": DigestReference(reference="artifact:context", digest=view.manifest.fingerprint),
    })
    return view, permissions


def public_fixture_readback(binding, snapshot, events):
    """Keep the producer pins separate from the byte projections under test."""
    contract, profile = binding.contract, binding.profile
    result, packet = binding.result, binding.packet
    task = contract.repository_work
    if (task is None or task.source.repository_id != "fixture/repository"
            or task.source.data_class != "public" or task.source.visibility != "public"
            or task.source.materials or task.context_manifest.reference != "artifact:context"
            or contract.contract_id != "fixture-contract" or contract.mission_id != "fixture-mission"):
        raise ValueError("expected the public arithmetic fixture")
    if snapshot.candidate != packet.candidate:
        raise ValueError("evaluator packet differs from the frozen fixture candidate")
    trace = semantic_trace_bytes(events)
    progress = replay_trajectory(
        result.model_dump_json().encode(), trace,
        expected_result_fingerprint=binding.expected_result_fingerprint, max_bytes=64 * 1024,
    )
    independent = readback_repository_attempt(
        contract, profile, result, packet,
        expected_result_fingerprint=binding.expected_result_fingerprint,
        expected_packet_fingerprint=binding.expected_packet_fingerprint,
    )
    return {
        "result_fingerprint": binding.expected_result_fingerprint,
        "packet_fingerprint": binding.expected_packet_fingerprint,
        "candidate_fingerprint": snapshot.candidate.fingerprint,
        "task_fingerprint": task.fingerprint,
        "task": task.model_dump(mode="json"),
        "contract_digest": content_digest(contract.model_dump_json().encode()),
        "evaluator_fingerprint": profile.fingerprint,
        "trace_digest": content_digest(trace),
        "observed_events": progress["observed_events"],
        "progress": progress["replay"],
        "implementation": progress["implementation"],
        "sealed_disposition": independent.disposition.value,
    }
