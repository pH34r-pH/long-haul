# Native ODRL policy projection

`long_haul.resource_policy_odrl.export_native_odrl` projects reviewed resource
policy rules to an ODRL 2.2 Set. The caller supplies the independently
reviewed resource policy fingerprint. `verify_native_odrl` regenerates the
canonical graph from that source and rejects a different byte sequence.
Both operations use a fixed inline context and local data.
[ODRL Information Model](https://www.w3.org/TR/odrl-model/) · [ODRL Vocabulary and Expression](https://www.w3.org/TR/odrl-vocab/)

The versioned Long-Haul ODRL profile expands each rule into atomic actions
and principal assignments. ODRL constraints express inclusive date
limits, single values, and alternatives. The action IRIs are distinct
extensions of ODRL `use`; they preserve Long-Haul's separate read, index,
search, evaluation, training, and publication actions. The Set uses
ODRL `invalid` conflict handling. Permission duties carry their original
Long-Haul consent and review requirements. Prohibition duty declarations
appear as Long-Haul metadata because the runtime records them as facts.
The graph carries the source fingerprint, resource lifecycle,
retention and deletion facts, and lineage references.

## Draft action references

The [source pin](../contracts/resource-policy/odrl-ai-source-pin.json)
lists six local action names alongside their identifiers in the
[reviewed AI draft](https://github.com/w3c/odrl/blob/a4da7f9b42b2c5b02eff2aa644d9180b6e272ad2/ai-vocab/index.html).
The draft groups `ai-train-gen` under `ai-training`. Long-Haul uses
`generative-ai-training` for the former. The references document the
relationship for review. They assert neither equivalence nor inheritance.
The native graph uses distinct local action IRIs, each included in
`odrl:use`. The evaluator matches actions exactly in both permissions
and prohibitions. To prohibit both forms of training, list both actions.
Apply the same rule to indexing and search.

Never translate a broad external prohibition into a narrower local rule
by substituting a name. Keep the use blocked until trusted review has
established all applicable actions. The draft source verifier checks
identities and the hierarchy. It cannot authorize a translation.

## Context and qualified use

Long-Haul operands use the following authenticated context.

| Operand | Value |
| --- | --- |
| `purpose`, `crew`, `mission`, `contract`, `repository`, `audience` | Exact admitted request values |
| `purposeState` | `known-absent` only when authenticated control explicitly establishes that the request has no purpose |
| `admittedPolicy` | The reviewed policy fingerprint, available only after trusted control verifies the request's identity, lifecycle, retention, privacy, lineage, and any unresolved applicable prohibition |

The consumer must evaluate every required constraint and permission duty.
An unknown operand can leave a prohibition unresolved and must withhold
authorization until the consumer can establish the required context.
A purpose-free permission requires confirmed absence. A purpose-free
prohibition applies across purposes. A source digest or graph field cannot
supply the authenticated operand.

The [offline reader](../tests/test_resource_policy_odrl_consumer.py)
checks the reviewed policy and graph bytes before RDF parsing. It
interprets two synthetic read policies and compares each outcome to the
canonical evaluator. The cases vary caller, time, consent, purpose,
crew and authenticated absence, including consecutive requests with
different outcomes. The [session tests](../tests/test_mcp_resource_facts.py)
also bind purpose-free read and deletion to the reviewed request. These
fixtures cover a fixed subset. They do not admit third-party graphs,
give a general ODRL processor authority or enable live capabilities.

## Reproduce the checks

Install the development dependencies and
`contracts/resource-policy/test-requirements.txt`. Run the native RDF and
SHACL tests without network access.

```sh
python -m pytest -q tests/test_resource_policy_odrl.py tests/test_resource_policy_odrl_consumer.py tests/test_odrl_ai_source_pin.py tests/test_mcp_resource_facts.py
```
