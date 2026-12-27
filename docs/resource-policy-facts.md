# Private resource facts

Use `long_haul.resource_policy_facts.export_resource_facts` to give a
private evaluator a deterministic JSON-LD view of a reviewed resource.
Keep the [complete policy](resource-policy.md#compact-json-ld-interchange)
and its trusted provenance. This smaller view omits permissions, duties,
payloads and operational identities. It cannot replace the authoring record.

## Admission and readback

Supply the exact root policy fingerprint and the complete transitive
source set with its reviewed fingerprints. Obtain these independently
from the record. The request must identify the root, caller, current time
and applicable authenticated context. Request `derive` for the purpose
`resource-policy-facts` and audience `private-evaluator`. Every source,
including redaction inputs, must allow the same operation. A pending
deletion, expired retention or outstanding duty blocks the export.

```python
from long_haul.resource_policy_facts import export_resource_facts, verify_resource_facts

review = dict(
    expected_policy_fingerprint=root_pin,
    source_policies=tuple(ancestors),
    expected_source_fingerprints=ancestor_pins,
)
data, decision = export_resource_facts(root, request, **review)
current_decision = verify_resource_facts(data, root, fresh_request, **review)
```

The decision stays with the caller. At readback supply fresh context and
time. The verifier evaluates admission again and compares the exact bytes
without parsing external contexts. Even an unchanged graph can become
inadmissible. Never authorize a use from a reference, a fingerprint or a
claim in the graph.

## What a consumer can read

- [PROV-O](https://www.w3.org/TR/prov-o/) links the root entity to direct
  source entities and their policy fingerprints. `lh:redactedFrom` identifies
  a redaction input. If provenance is present, exactly one activity must
  generate the root and use exactly its direct sources. The graph links
  that activity to its agent, software reference and recorded times.
  Unrelated activities and ancestor details stay out of the graph.
- [DQV](https://www.w3.org/TR/vocab-dqv/) measurements refer to the root
  and a typed metric. Each recorded measurement has its own identifier
  even if the metric repeats. The value preserves its type. The graph
  records the evaluator reference, optional `lh:unit` and observation time.
  A recorded score carries no claim of independent validation.
- [DPV 2.0](https://www.w3.org/community/reports/dpvcg/CG-FINAL-dpv-20240801/)
  uses the [pinned Community Group vocabulary](../contracts/resource-policy/dpv-source-pin.json).
  An explicit subject produces a `PersonalDataProcess`. Other supplied
  privacy facts use a `Process`. Missing subjects say nothing about anonymity.
  Typed nodes distinguish categories, subjects, purposes, processing, legal
  bases, recipients, storage locations, risks and measures. A storage
  duration with a fixed end uses `UntilTimeDuration` and the absolute UTC
  instant `lh:retentionUntil`. A local `lh:consentReference` points to
  evidence. It establishes no consent. An empty profile adds no process.

Each privacy list entry also carries a local `lh:sourcePointer`. For
example, `/privacy/purposes/0` refers to the first purpose in the
reviewed root policy's JSON export. Verify the graph and root fingerprint
before using these pointers. A reader with separate access to the policy
can recover the original values and order, including duplicate references.
The graph alone discloses the field names and positions.

The inline context is fixed. References use opaque identifiers scoped
to the reviewed root fingerprint and role. These can be correlated or
guessed by a reader with candidate inputs. The graph also contains
literal activity types, metric names, units, times and measurement values.
Treat the entire graph and the separate decision as private. Public
distribution requires its own reviewed projection and authorization.

The [offline tests](../tests/test_resource_policy_facts.py) exercise
admission, RDFLib readback, changed bytes and expiry at the precise
retention boundary. Install the [policy test dependencies](../contracts/resource-policy/test-requirements.txt)
to run the RDF checks.
