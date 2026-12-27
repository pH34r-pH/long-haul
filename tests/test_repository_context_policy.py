"""Portable policy tests with an in-memory provider, independent of Git and Pi."""
from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_repository_context import (
    NOW,
    admission,
    context,
    contract,
    reference,
    selection,
)

from long_haul.resource_policy import (
    PolicyRule,
    ResourceAction,
    ResourcePolicyEvaluator,
)
from long_haul.work.repository_context import (
    authorize_repository_context_delivery,
    render_repository_context,
    repository_context_event,
    select_repository_context,
    verify_repository_context,
)
from long_haul.work.repository_models import (
    ContextLookup,
    ContextProviderIdentity,
    RepositoryContextManifestV1,
    RepositoryContextManifestV2,
    RepositoryContextView,
    RepositoryDocument,
    RepositoryIdentity,
)


class Source:
    source = RepositoryIdentity(repository_id="fixture/repository", visibility="public", data_class="public",
                                commit="1" * 40, tree="2" * 40)
    identity = ContextProviderIdentity(name="memory", version="1", tool_versions=(),
                                       implementation=reference("memory"))
    reads = 0

    def read(self, path):
        self.reads += 1
        return RepositoryDocument(reference=reference("file", b"return 1"), text="return 1")


LEXICAL = ContextLookup(path="code.py", kind="lexical", query="return")
RANGE = ContextLookup(path="code.py")


def test_action_receipts_round_trip_and_do_not_enter_worker_payload():
    source = Source()
    view, admissions = context(source, selection(LEXICAL, RANGE))
    grant = admissions["code.py"]
    expected = [grant.request, grant.request.model_copy(update={"action": ResourceAction.SEARCH})]
    payload = render_repository_context(view)
    for item in view.manifest.items:
        requests = expected if item.lookup == LEXICAL else expected[:1]
        assert [use.action for use in item.allowed_uses] == [req.action for req in requests]
        assert [use.request_fingerprint for use in item.allowed_uses] == [req.fingerprint for req in requests]
        for use in item.allowed_uses:
            assert use.policy_fingerprint == grant.profile.fingerprint
            assert use.evaluator_implementation == ResourcePolicyEvaluator.implementation_reference()
            assert all(value not in payload for value in use.model_dump().values())
    assert RepositoryContextView.model_validate_json(view.model_dump_json()) == view
    assert verify_repository_context(source, view.manifest, admissions) == view
    event = repository_context_event(contract(view), view)
    assert event.payload["repository_context"]["manifest"]["reference"] == "artifact:repository-context-v2"
    authorize_repository_context_delivery(view, admissions, NOW + timedelta(seconds=2))


@pytest.mark.parametrize("op", [ResourceAction.AI_AUGMENT, ResourceAction.SEARCH])
def test_lexical_denial_precedes_source_access(op):
    source = Source()
    grant = admission(source.read("code.py"))
    grant.profile.permissions = [PolicyRule(rule_id="only-one-action", actions=[op], purposes=["repository-task"])]
    admissions = {"code.py": replace(grant, expected_policy_fingerprint=grant.profile.fingerprint)}
    view = select_repository_context(source, selection(LEXICAL), admissions)
    assert source.reads == 1  # Only the initial fixture setup.
    assert not view.excerpts and view.manifest.omissions[0].reason == "policy_denied"


@pytest.mark.parametrize(("field", "value"), [
    ("evaluator_implementation", None),
    ("evaluator_implementation", "resource-policy-evaluator-v1:sha256:" + "a" * 64),
    ("request_fingerprint", "resource-use-v1:" + "a" * 64),
    ("policy_fingerprint", "resource-policy-v1:" + "a" * 64),
])
def test_mismatched_search_decision_is_denied_before_read_and_at_current_use(monkeypatch, field, value):
    source = Source()
    view, admissions = context(source, selection(LEXICAL))
    reads = source.reads
    original = ResourcePolicyEvaluator.evaluate
    later = NOW + timedelta(seconds=1)

    def different_decision(evaluator, profile, request):
        decision = original(evaluator, profile, request)
        if request.action == ResourceAction.SEARCH and request.now == later:
            return decision.model_copy(update={field: value})
        return decision

    monkeypatch.setattr(ResourcePolicyEvaluator, "evaluate", different_decision)
    with pytest.raises(ValueError, match="incompatible"):
        authorize_repository_context_delivery(view, admissions, later)
    new = selection(LEXICAL, created_at=later)
    grant = admissions["code.py"]
    updated = replace(grant, request=grant.request.model_copy(update={"now": later}))
    rejected = select_repository_context(source, new, {"code.py": updated})
    assert source.reads == reads
    assert not rejected.excerpts and rejected.manifest.omissions[0].reason == "policy_denied"


def test_search_expiry_blocks_only_lexical_delivery():
    source = Source()
    grant = admission(source.read("code.py"))
    grant.profile.permissions = [
        PolicyRule(rule_id="augment", actions=[ResourceAction.AI_AUGMENT], purposes=["repository-task"]),
        PolicyRule(rule_id="search", actions=[ResourceAction.SEARCH], purposes=["repository-task"],
                   valid_until=NOW + timedelta(seconds=1)),
    ]
    admissions = {"code.py": replace(grant, expected_policy_fingerprint=grant.profile.fingerprint)}
    later = NOW + timedelta(seconds=2)
    view = select_repository_context(source, selection(LEXICAL), admissions)
    assert view.excerpts
    with pytest.raises(ValueError, match="expired"):
        authorize_repository_context_delivery(view, admissions, later)
    ordinary = select_repository_context(source, selection(RANGE), admissions)
    assert ordinary.excerpts
    authorize_repository_context_delivery(ordinary, admissions, later)


def test_schema_rejects_malformed_action_bindings():
    view, _ = context(Source(), selection(LEXICAL))
    item, = view.manifest.items
    augment, search = [use.model_dump() for use in item.allowed_uses]
    swapped = [{**augment, "request_fingerprint": search["request_fingerprint"]},
               {**search, "request_fingerprint": augment["request_fingerprint"]}]
    for uses in ([], [augment], [search, augment], [augment, augment], swapped,
                 [augment, {**search, "request_fingerprint": augment["request_fingerprint"]}],
                 [augment, {**search, "policy_fingerprint": "resource-policy-v1:" + "f" * 64}]):
        data = view.manifest.model_dump()
        data["items"][0]["allowed_uses"] = uses
        with pytest.raises(ValidationError):
            RepositoryContextManifestV2.model_validate(data)
    view, _ = context(Source(), selection(RANGE))
    data = view.manifest.model_dump()
    data["items"][0]["allowed_uses"] = [augment, search]
    with pytest.raises(ValidationError):
        RepositoryContextManifestV2.model_validate(data)


@pytest.mark.parametrize("tamper", ["search-request", "evaluator"])
def test_well_formed_but_unrelated_action_receipts_rejected_on_replay_and_delivery(tamper):
    source = Source()
    view, admissions = context(source, selection(LEXICAL))
    data = view.model_dump()
    uses = data["manifest"]["items"][0]["allowed_uses"]
    if tamper == "search-request":
        uses[1]["request_fingerprint"] = "resource-use-v1:" + "f" * 64
    else:
        for use in uses:
            use["evaluator_implementation"] = "resource-policy-evaluator-v1:sha256:" + "0" * 64
    changed = RepositoryContextView.model_validate(data)
    with pytest.raises(ValueError, match="policy changed"):
        verify_repository_context(source, changed.manifest, admissions)
    with pytest.raises(ValueError, match="per-action"):
        authorize_repository_context_delivery(changed, admissions, NOW)


def test_legacy_shape_reconstructs_exactly_but_must_be_reselected_before_delivery():
    source = Source()
    view, admissions = context(source, selection(LEXICAL))
    data = view.manifest.model_dump(mode="json")
    data.update(schema_version=1, profile="repository-context-v1")
    del data["items"][0]["allowed_uses"]
    legacy = RepositoryContextManifestV1.model_validate(data)
    assert legacy.model_dump(mode="json") == data
    old = verify_repository_context(source, legacy, admissions)
    assert old.manifest.fingerprint == legacy.fingerprint != view.manifest.fingerprint
    assert RepositoryContextView.model_validate_json(old.model_dump_json()) == old
    assert old.excerpts == view.excerpts
    with pytest.raises(ValueError, match="fresh v2 selection"):
        authorize_repository_context_delivery(old, admissions, NOW)
    with pytest.raises(ValueError, match="policy changed"):
        verify_repository_context(source, legacy, {})
    with pytest.raises(ValidationError):
        RepositoryContextManifestV1.model_validate(view.manifest.model_dump())
