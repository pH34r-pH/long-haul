"""Authenticated Pi/Nacre launch projection for Long-Haul work sessions.

Long-Haul writes one owner-only context file for a Pi process. The model cannot
select caller identity, memory scope, state root, or resource-policy evidence
through prompt or tool arguments.
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from ..resource_policy import (
    RESOURCE_POLICY_PROFILE_ID,
    PolicyDecision,
    PolicyDecisionStatus,
    ResourceAction,
    ResourceUseRequest,
)
from ..work import WorkContract, WorkSession

PI_NACRE_CONTEXT_SCHEMA_VERSION = 1
PI_NACRE_CONTEXT_MODE = "long-haul-authenticated"
_SHA256_REFERENCE = r"^sha256:[0-9a-f]{64}$"


# Match the Nacre reader's trimmed character counts before serializing.
_Short = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=64)]
_Identity = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=256)]
_Reference = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=512)]
_Evidence = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=1024)]
_EventRef = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=2048)]


class PiNacreScope(BaseModel):
    scope_type: _Short
    scope_id: _Identity


class PiNacrePolicyReceipt(BaseModel):
    resource_id: _Reference
    profile_id: Literal[RESOURCE_POLICY_PROFILE_ID] = RESOURCE_POLICY_PROFILE_ID
    policy_id: _Reference
    policy_fingerprint: _Identity
    action: _Short
    purpose: _Identity
    status: _Short
    evaluated_at: str = Field(min_length=1, max_length=128)
    caller_id: _Identity | None = None
    crew_id: _Identity | None = None
    mission_id: _Identity | None = None
    contract_id: _Identity | None = None
    repository_id: _Reference | None = None
    reason: str = ""
    evaluator_implementation: str | None = Field(default=None, pattern=r"^resource-policy-evaluator-v1:sha256:[0-9a-f]{64}$")
    request_fingerprint: str | None = Field(default=None, pattern=r"^resource-use-v1:[0-9a-f]{64}$")

    @field_validator("evaluated_at")
    @classmethod
    def aware_evaluation(cls, value: str) -> str:
        if datetime.fromisoformat(value.strip()).tzinfo is None:
            raise ValueError("Nacre receipt evaluated_at must be timezone-aware")
        return value.strip()

    @model_serializer(mode="wrap")
    def serialize_legacy(self, handler):
        result = handler(self)
        for field in ("evaluator_implementation", "request_fingerprint", "repository_id"):
            if getattr(self, field) is None:
                result.pop(field, None)
        return result


class PiNacreCallerContext(BaseModel):
    mode: Literal[PI_NACRE_CONTEXT_MODE] = PI_NACRE_CONTEXT_MODE
    caller_id: _Identity
    profile_id: _Identity
    session_id: _Identity
    crew_id: _Identity
    mission_id: _Identity
    contract_id: _Identity
    repository_id: _Reference | None = None
    evidence_ref: _Evidence


class PiNacreLaunchOptions(BaseModel):
    profile_id: _Identity
    evidence_ref: _Evidence
    repository_id: _Reference | None = None
    scopes: list[PiNacreScope] = Field(min_length=1, max_length=32)
    purpose: _Identity = "mission-assistance"
    policy_decisions: list[PiNacrePolicyReceipt] = Field(default_factory=list, max_length=64)
    reference_manifest_sha256: str | None = Field(default=None, pattern=_SHA256_REFERENCE)
    source_event_refs: list[_EventRef] = Field(default_factory=list, max_length=64)
    capture_proposals: bool = False


class PiNacreLaunchContext(BaseModel):
    caller_context: PiNacreCallerContext
    scopes: list[PiNacreScope] = Field(min_length=1, max_length=32)
    purpose: _Identity
    policy_decisions: list[PiNacrePolicyReceipt] = Field(default_factory=list, max_length=64)
    reference_manifest_sha256: str | None = Field(default=None, pattern=_SHA256_REFERENCE)
    source_event_refs: list[_EventRef] = Field(default_factory=list, max_length=64)
    capture_proposals: bool = False
    schema_version: Literal[1] = PI_NACRE_CONTEXT_SCHEMA_VERSION

    @model_validator(mode="after")
    def unique_scopes_and_events(self) -> PiNacreLaunchContext:
        scope_keys = {(scope.scope_type, scope.scope_id) for scope in self.scopes}
        if len(scope_keys) != len(self.scopes):
            raise ValueError("Nacre scopes must be unique")
        if len(set(self.source_event_refs)) != len(self.source_event_refs):
            raise ValueError("source_event_refs must be unique")
        return self


def _validate_grant(request: ResourceUseRequest, decision: PolicyDecision) -> None:
    if decision.status is not PolicyDecisionStatus.ALLOW:
        return
    if not decision.matched_permissions or decision.matched_prohibitions or decision.unsatisfied_duties:
        raise ValueError("Nacre grant lacks an unopposed, fulfilled permission")
    if request.audience_id is not None or request.known_absent_context:
        raise ValueError("Nacre v1 cannot preserve an audience or an explicit context absence")
    # The wire reader trims text. Never turn a different evaluated identifier
    # into the identity of this launch by normalizing it after the decision.
    for value in (
        request.resource_id, request.purpose, request.caller_id, request.crew_id,
        request.mission_id, request.contract_id, request.repository_id,
        decision.policy_id, decision.policy_fingerprint,
    ):
        if value is not None and value != value.strip():
            raise ValueError("Nacre projection would change a reviewed identifier")


def nacre_policy_receipt(
    request: ResourceUseRequest,
    decision: PolicyDecision,
) -> PiNacrePolicyReceipt:
    """Bind one resource-policy decision to the request that produced it."""
    if request.request_id != decision.request_id:
        raise ValueError("resource-policy request and decision ids do not match")
    if request.resource_id != decision.resource_id:
        raise ValueError("resource-policy request and decision resources do not match")
    if request.fingerprint != decision.request_fingerprint:
        raise ValueError("resource-policy request binding does not match decision")
    if request.action is not ResourceAction.AI_AUGMENT:
        raise ValueError("Nacre recall requires an AI_AUGMENT resource request")
    if not request.purpose:
        raise ValueError("Nacre recall requires an explicit purpose")
    if not decision.policy_id or not decision.policy_fingerprint:
        raise ValueError("resource-policy decision lacks policy identity")
    if request.now != decision.evaluated_at:
        raise ValueError("resource-policy evaluation time differs from the request")
    _validate_grant(request, decision)
    return PiNacrePolicyReceipt(
        resource_id=request.resource_id,
        policy_id=decision.policy_id,
        policy_fingerprint=decision.policy_fingerprint,
        action=request.action.value,
        purpose=request.purpose,
        status=decision.status.value,
        evaluated_at=decision.evaluated_at.isoformat(),
        caller_id=request.caller_id,
        crew_id=request.crew_id,
        mission_id=request.mission_id,
        contract_id=request.contract_id,
        repository_id=request.repository_id,
        reason=decision.reason,
        evaluator_implementation=decision.evaluator_implementation,
        request_fingerprint=decision.request_fingerprint,
    )


def _verify_launch_grants(context: PiNacreLaunchContext) -> None:
    """Check the producer's grants without changing wire-level no-context queries."""
    caller = context.caller_context
    for grant in context.policy_decisions:
        if grant.status != PolicyDecisionStatus.ALLOW.value:
            continue
        if grant.action not in (ResourceAction.AI_AUGMENT.value, ResourceAction.INDEX.value):
            raise ValueError("Nacre grant action is outside recall and inventory")
        if grant.purpose != context.purpose:
            raise ValueError("Nacre grant purpose differs from the launch")
        if grant.caller_id != caller.caller_id:
            raise ValueError("Nacre grant caller_id differs from the launch")
        for field in ("crew_id", "mission_id", "contract_id", "repository_id"):
            bound = getattr(grant, field)
            if bound is not None and bound != getattr(caller, field):
                raise ValueError(f"Nacre grant {field} differs from the launch")


def build_pi_nacre_context(
    *,
    session: WorkSession,
    contract: WorkContract,
    options: PiNacreLaunchOptions,
) -> PiNacreLaunchContext:
    """Build the only model-independent identity projection Pi may pass to Nacre."""
    if session.contract_id != contract.contract_id:
        raise ValueError("Pi session and WorkContract ids do not match")
    if not session.crew_id:
        raise ValueError("authenticated Pi/Nacre launch requires a crew id")
    context = PiNacreLaunchContext(
        caller_context=PiNacreCallerContext(
            caller_id=session.session_id,
            profile_id=options.profile_id,
            session_id=session.session_id,
            crew_id=session.crew_id,
            mission_id=contract.mission_id,
            contract_id=contract.contract_id,
            repository_id=options.repository_id,
            evidence_ref=options.evidence_ref,
        ),
        **options.model_dump(exclude={"profile_id", "evidence_ref", "repository_id"}),
    )
    _verify_launch_grants(context)
    return context


def _assert_safe_output_path(path: Path) -> Path:
    absolute = path.expanduser().absolute()
    if not path.is_absolute():
        raise ValueError("Pi/Nacre context path must be absolute")
    if absolute.is_symlink():
        raise PermissionError("Pi/Nacre context path cannot be a symlink")
    parent = absolute.parent
    if any(ancestor.is_symlink() for ancestor in (parent, *parent.parents)):
        raise PermissionError("Pi/Nacre context parent cannot be a symlink")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        parent.chmod(0o700)
    return absolute


def write_pi_nacre_context(path: Path, context: PiNacreLaunchContext) -> Path:
    """Atomically write an owner-only context document for one Pi process."""
    context = PiNacreLaunchContext.model_validate(context.model_dump())
    _verify_launch_grants(context)
    payload = (
        json.dumps(
            context.model_dump(mode="json", exclude_none=True),
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    if len(payload) > 32 * 1024:
        raise ValueError("Pi/Nacre launch context exceeds 32 KiB")
    target = _assert_safe_output_path(path)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        dir=target.parent,
    )
    temporary = Path(temporary_name)
    try:
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        if os.name == "posix":
            target.chmod(0o600)
    except Exception:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise
    return target


def pi_nacre_environment(
    *,
    context_file: Path,
    state_root: Path,
    python_executable: Path,
    module_name: str = "nacre_recall",
) -> dict[str, str]:
    """Return the explicit environment projection for the Pi extension."""
    paths = (context_file, state_root, python_executable)
    if any(not path.is_absolute() for path in paths):
        raise ValueError("Pi/Nacre environment paths must be absolute")
    return {
        "NACRE_RECALL_CALLER_CONTEXT_FILE": str(context_file),
        "NACRE_RECALL_STATE_ROOT": str(state_root),
        "NACRE_RECALL_PYTHON": str(python_executable),
        "NACRE_RECALL_MODULE": module_name,
    }
