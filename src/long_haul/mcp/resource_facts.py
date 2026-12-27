"""Server-side resource facts for a current, authenticated repository use.

An admitted host supplies pins and evidence. No MCP operation accepts these
objects from a tool, and the result never authorizes capability dispatch.
"""
from __future__ import annotations

import ssl
from datetime import UTC, datetime
from typing import Literal

from pydantic import Field, field_validator

from ..resource_policy import (
    AuthorityClass,
    PolicyDecisionStatus,
    ResourceAction,
    ResourcePolicyEvaluator,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from ..resource_policy_models import canonical_json
from ..work.contracts import WorkContract, work_contract_fingerprint
from ..work.repository_models import FrozenProjection, content_digest, repository_path
from .mtls_sessions import MutualTLSSessions, SessionIdentity


class RepositoryUsePins(FrozenProjection):
    """Reviewed as one binding by the host, including the exact path and source."""

    path: str
    content_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    contract_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    request_fingerprint: str = Field(pattern=r"^resource-use-v1:[0-9a-f]{64}$")
    policy_fingerprint: str = Field(pattern=r"^resource-policy-v1:[0-9a-f]{64}$")
    evaluator_implementation: str = Field(pattern=r"^resource-policy-evaluator-v1:sha256:[0-9a-f]{64}$")
    _path = field_validator("path")(repository_path)


class ResourceFacts(FrozenProjection):
    """Bounded decision inputs for caller policy. Raw subject and rule data stay with the host."""

    schema_version: Literal[1] = 1
    action: ResourceAction
    status: PolicyDecisionStatus
    authority_class: AuthorityClass
    evaluated_at: datetime
    admission_fingerprint: str
    session_fingerprint: str
    contract_fingerprint: str
    request_fingerprint: str
    policy_fingerprint: str
    evaluator_implementation: str
    decision_fingerprint: str


def _check_review(pins, contract, request, profile):
    if (work_contract_fingerprint(contract) != pins.contract_fingerprint
            or request.fingerprint != pins.request_fingerprint
            or profile.fingerprint != pins.policy_fingerprint
            or ResourcePolicyEvaluator.implementation_reference() != pins.evaluator_implementation):
        raise ValueError("resource use differs from the admitted review")
    extension = contract.repository_work
    if (extension is None or not contract.permits_path(pins.path)
            or request.repository_id != extension.source.repository_id
            or request.contract_id != contract.contract_id or request.mission_id != contract.mission_id):
        raise ValueError("resource use is outside the reviewed repository contract")
    if (profile.authority_class is not AuthorityClass.REPOSITORY_REFERENCE
            or profile.identity.content_digest != pins.content_digest
            or profile.identity.resource_id != request.resource_id):
        raise ValueError("resource use requires the exact reviewed repository reference")


def _fingerprint(data):
    return content_digest(canonical_json(data).encode())


def evaluate_repository_use(
    sessions: MutualTLSSessions, connection: ssl.SSLSocket, pins: RepositoryUsePins,
    contract: WorkContract, request: ResourceUseRequest, profile: ResourcePolicyProfile,
) -> ResourceFacts:
    """Evaluate one reviewed action on a live session, independently of capability policy."""
    # Snapshot mutable host models. Revalidate before comparing identities or projecting facts.
    pins = RepositoryUsePins.model_validate(pins.model_dump())
    contract = WorkContract.model_validate(contract.model_dump())
    request = ResourceUseRequest.model_validate(request.model_dump())
    profile = ResourcePolicyProfile.model_validate(profile.model_dump())
    _check_review(pins, contract, request, profile)

    def evaluate(identity: SessionIdentity) -> ResourceFacts:
        now = datetime.now(UTC)
        if (request.caller_id != identity.session_id or request.crew_id != identity.crew_id
                or request.now > now or now >= identity.expires_at):
            raise ValueError("resource use lacks a matching current session")
        effective = request.model_copy(update={"now": now})
        decision = ResourcePolicyEvaluator().evaluate(profile, effective)
        if (decision.request_id != effective.request_id or decision.resource_id != effective.resource_id
                or decision.policy_id != profile.policy_id
                or decision.request_fingerprint != effective.fingerprint or decision.evaluated_at != now
                or decision.policy_fingerprint != pins.policy_fingerprint
                or decision.evaluator_implementation != pins.evaluator_implementation):
            raise ValueError("resource decision does not match the current use")
        session = {"crew": identity.crew_id, "session": identity.session_id,
                   "embodiment": identity.embodiment_id, "expires": identity.expires_at.isoformat()}
        return ResourceFacts(
            status=decision.status, action=effective.action, authority_class=profile.authority_class,
            evaluated_at=now, admission_fingerprint=pins.fingerprint, session_fingerprint=_fingerprint(session),
            contract_fingerprint=pins.contract_fingerprint, request_fingerprint=decision.request_fingerprint,
            policy_fingerprint=pins.policy_fingerprint, evaluator_implementation=pins.evaluator_implementation,
            decision_fingerprint=_fingerprint(decision.model_dump(mode="json")),
        )

    return sessions.run_authenticated(connection, evaluate)
