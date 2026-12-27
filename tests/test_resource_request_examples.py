"""Portable v1 request and decision examples for independent consumers."""
import hashlib
import json
from pathlib import Path

import pytest

from long_haul.resource_policy import (
    ResourcePolicyEvaluator,
    ResourcePolicyProfile,
    ResourceUseRequest,
)
from long_haul.resource_policy_models import canonical_json

RAW = (Path(__file__).parents[1] / "contracts/resource-policy/request-examples-v1.json").read_bytes()
EXAMPLES = json.loads(RAW)


def test_pinned_resource_request_examples():
    assert hashlib.sha256(RAW).hexdigest() == "a3bad9140f16070c651adc68346e74bb66aaf88e5b640cbb6d8959fd6c068697"
    assert EXAMPLES["schema"] == "long-haul-resource-use-examples/v1"
    assert EXAMPLES["provenance"] == "synthetic"
    identity = hashlib.sha256(canonical_json(EXAMPLES["source"]).encode()).hexdigest()
    assert EXAMPLES["profile"]["identity"]["resource_id"] == "urn:dae:source:sha256:" + identity


@pytest.mark.parametrize("case", EXAMPLES["cases"], ids=lambda case: case["case"])
def test_request_identity_and_permission_are_independent(case):
    if case["expect"] == "invalid_request":
        with pytest.raises(ValueError):
            ResourceUseRequest.model_validate(case["input"])
        return
    request = ResourceUseRequest.model_validate(case["input"])
    assert request.model_dump(mode="json") == case["request"]
    if case["expect"] == "invalid_binding":
        assert request.fingerprint != case["decision"]["request_fingerprint"]
        return
    profile = ResourcePolicyProfile.model_validate(EXAMPLES["profile"])
    decision = ResourcePolicyEvaluator().evaluate(profile, request)
    assert decision.status.value == case["expect"]
    assert request.fingerprint == case["decision"]["request_fingerprint"]
    # The observed evaluator implementation includes the local Python runtime.
    raw = decision.model_dump(mode="json", exclude={"evaluator_implementation"})
    assert raw == {k: v for k, v in case["decision"].items() if k != "evaluator_implementation"}
