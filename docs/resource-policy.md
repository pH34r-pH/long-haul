# Long-Haul Resource Policy Profile

Long-Haul needs one interoperable answer to two different questions:

1. **What is this resource, where did it come from, and what constraints apply?**
2. **May this authenticated caller perform this action for this purpose now?**

The resource profile answers the first question and supplies policy facts for the second. It does not replace caller authentication, Cedar authorization, `WorkContract`, MCP enforcement, evaluator evidence, or human review.

## Application-profile pattern

The profile follows the W3C Profiles Vocabulary pattern. It composes existing standards rather than creating a new general-purpose ontology:

| Dimension | Standard projection |
|---|---|
| Application-profile identity and resources | W3C PROF and `dct:conformsTo` |
| Permission, prohibition, duty, constraint | W3C ODRL 2.2 |
| AI-specific actions | [Local action identifiers with pinned ODRL AI draft references](resource-policy-native-odrl.md#draft-action-references) |
| Source and transformation lineage | W3C PROV-O |
| Catalog/resource/distribution metadata | DCAT 3 and Dublin Core |
| Privacy, purpose, processing, consent, retention | Version-pinned DPV 2.0 profile |
| Quality measurements and certificates | W3C DQV |
| Dataset/corpus packaging | MLCommons Croissant 1.1 |
| Software/model/dataset BOM and license facts | SPDX 3.0.1 |
| Signed processing receipts | in-toto attestations |

ODRL AI Vocabulary and DPV 2.0 are Community Group outputs, not W3C Recommendations. Their exact versions must remain pinned and visible in evidence.

The reviewed ODRL AI working-draft source is pinned at commit `a4da7f9b42b2c5b02eff2aa644d9180b6e272ad2`; the [source manifest](../contracts/resource-policy/odrl-ai-source-pin.json) records the exact upstream paths and SHA-256 hashes. Run `python scripts/verify_odrl_ai_source.py --source-dir <download-directory>` against the two original upstream files to verify the pin without contacting the network. The pinned HTML describes the actions, but its accompanying Turtle file is a TODO skeleton. The pin is evidence of the source reviewed, not an executable ontology or a qualified interchange mapping. Upgrades require reviewing the source and action hierarchy again.

The DPV 2.0 release source is pinned in the [DPV manifest](../contracts/resource-policy/dpv-source-pin.json). Run `python scripts/verify_dpv_source.py --source <downloaded-dpv.ttl>` to verify locally supplied bytes without network access. This verifies source identity. The [private resource facts projection](resource-policy-facts.md) uses the pinned vocabulary for recorded claims. It cannot validate consent or legal basis.

To obtain the exact source once and then verify it offline:

```sh
mkdir -p /tmp/long-haul-odrl-ai
curl -fsSL https://raw.githubusercontent.com/w3c/odrl/a4da7f9b42b2c5b02eff2aa644d9180b6e272ad2/ai-vocab/index.html -o /tmp/long-haul-odrl-ai/index.html
curl -fsSL https://raw.githubusercontent.com/w3c/odrl/a4da7f9b42b2c5b02eff2aa644d9180b6e272ad2/ai-vocab/ai-vocab.ttl -o /tmp/long-haul-odrl-ai/ai-vocab.ttl
python scripts/verify_odrl_ai_source.py --source-dir /tmp/long-haul-odrl-ai
```

Runtime code uses the Pydantic projection in `long_haul.resource_policy`. `profile_json_schema()` exports the JSON/YAML authoring schema. `ResourcePolicyProfile.to_jsonld()` remains a preview. The corresponding SHACL shape requires a linked, explicitly typed ODRL policy.

### Compact JSON-LD interchange

`long_haul.resource_policy_interchange.export_policy_jsonld(profile)` serializes the complete authoring record with a fixed inline context. Ordered fields use RDF lists, including rule actions, duties, and lineage. The compact record includes the profile's existing fingerprint, which also identifies the record URI. [JSON-LD 1.1](https://www.w3.org/TR/json-ld11/)

`import_policy_jsonld(data, expected_fingerprint=reviewed_fingerprint)` accepts the compact form offline against a fingerprint supplied by independently reviewed control. It checks the canonical record, including its context, type, identifier, and nested fields. Whitespace and key order may vary. A valid import is evidence of content identity. Existing authenticated admission and the evaluator govern actual use.

The SHACL record shape checks the graph structure of the compact record.
The [RDF consumer fixture](../tests/test_resource_policy_rdf_consumer.py)
uses RDFLib to read synthetic JSON-LD, write N-Triples, and read the graph
back. It reconstructs the authoring fields and fingerprint from the RDF
values. Reordered actions or lineage and a changed consent flag break the
binding even when the record still carries the old digest. This check
uses only the fixed synthetic graph. The runtime importer continues to
require the compact form and a separately reviewed fingerprint.

### Application profiles

The policy pin is `resource-policy-v1:` followed by SHA-256 of the canonical
UTF-8 JSON model with null fields omitted. Keep list order and defaults.
The pin covers the policy. Each consumer also checks the identity of the
resource or facts below. The exclusions describe what the projection may
carry or claim. A schema check alone cannot enforce them.

| Projection | Required input and binding | Optional | Excluded |
| --- | --- | --- | --- |
| [Repository context v2](../src/long_haul/work/repository_models.py) | Source and excerpt SHA-256, line range, authority and data classes, per-action policy, request and evaluator identities. Pin the canonical manifest in the contract. | Symbol, truncation counts | Control instructions, raw text in the manifest, reuse of a search decision for augmentation |
| [Dataset or corpus](resource-policy-croissant.md) | Published `DatasetRelease`, ordered files with hashes, policy bound to the canonical release fingerprint and a metadata derivation decision | Citation | File contents, private policy details or inferred training rights |
| [Software, model or dataset inventory](resource-policy-spdx.md) | Canonical `SpdxBomManifest` SHA-256, creator, time, root, complete dependency graph, exact package hashes and reviewed policies | Dependencies where present, applicable package attributes | Unreachable packages, invented license or attestation claims |
| [Private record](../contracts/pi-nacre-conformance-v1.json) | Reviewed policy, applicable privacy and retention constraints, bound scope, recipient, purpose and policy decision. Compare request and evaluator pins for evaluated grants. | Consent references, representable crew or repository restrictions | Raw memory in a receipt, lossy audience or absence constraints, implicit consent to capture |
| [Published distribution](resource-policy-dcat.md) | Public archive URI, media type, size, SHA-256, license, publication time, receipt and reviewed descriptor fingerprint, including receipt digest | Public rights references | Private source identifiers, unreleased data and implied republication rights |
| [Multimodal evidence](../tests/test_resource_policy_evidence.py) | Evidence authority, resource ID, exact byte SHA-256, bare media type and one pinned generation activity | Tool version, timestamps, reviewed attestation references | Embedded payloads, wildcard media types, unlinked declared sources and automatic acceptance |

For a screenshot, accessibility tree or other capture, call
`import_evidence_policy` in `long_haul.resource_policy_interchange` with
the reviewed compact record and fingerprint. Supply independent
`resource_id`, `content_digest` (`sha256:` and 64 lowercase hex digits),
`media_type` (exact type/subtype without parameters) and `activity_id`.
Exactly one activity must generate that artifact. Its `used` set must
equal the union of the derivation and redaction sources. Record tooling
separately in `software_reference`. Reviewers must establish completeness of the lineage
and check the actual bytes, recorder and any attestation separately.
The importer never fetches evidence. Evaluate the requested action against
the full policy closure, even for a redacted derivative. A matching capture
alone cannot establish task success.

For an independent dataset reader, see the
[Experiment Compiler corpus verifier](https://github.com/pH34r-pH/experiment-compiler/pull/198).
Its file checks and policy admission remain separate from metadata export.
Actual corpus collection and device capture have their own prerequisites
under [#246](https://github.com/pH34r-pH/long-haul/issues/246) and
[#247](https://github.com/pH34r-pH/long-haul/issues/247).

Install `contracts/resource-policy/test-requirements.txt` alongside the development dependencies to run the policy conformance tests locally.

## Local authority classes

External rights and provenance vocabularies do not determine whether Long-Haul may interpret content as institutional control. The profile therefore adds a deliberately small operational class:

- `authoritative-control`
- `reviewed-task`
- `accepted-memory`
- `repository-reference`
- `external-source`
- `generated-content`
- `evaluator-evidence`
- `unknown`

The class is derived from authenticated source, provenance, policy, and review. Content cannot self-promote by containing profile-shaped text. A README, memory, issue, tool result, generated document, or imported JSON-LD remains data unless the control plane independently admits its authority.

## Actions are independent

Use the following mapping when requesting an operation. Each action is
a distinct local [ODRL profile](resource-policy-native-odrl.md) term
under `urn:long-haul:odrl:action:`. A single operation can require
several decisions. A purpose must match the reviewed rule. Where the
request allows omission, an unknown value cannot establish absence.

| Operation | Action | Explicit purpose required |
|---|---|---|
| Inspect source content | `read` | No |
| Create a lexical, vector or graph index | `index` | No |
| Search an index or retrieve results | `search` | No |
| Insert content into model context or recall | `ai-augment` | Yes |
| Evaluate a system against the resource | `evaluate` | Yes |
| Mine patterns from a collection | `data-mining` | Yes |
| Train or adapt a non-generative model | `ai-training` | Yes |
| Train or adapt a generative model | `generative-ai-training` | Yes |
| Transform, redact or derive metadata | `derive` | Yes |
| Attach labels or annotations | `annotate` | Yes |
| Deliver a copy to another audience | `distribute` | Yes |
| Publish a resource | `publish` | Yes |
| Keep a copy within its retention period | `retain` | No |
| Remove a copy under a cleanup policy | `delete` | No |

For example, [private fact export](resource-policy-facts.md) requires
`derive` for `resource-policy-facts` on the root and each source.
A search followed by model use requires both `search` and
`ai-augment`. Recorded privacy purposes further restrict these requests.

Permission to perform one action never implies another. In particular:

- indexing does not imply model augmentation;
- model augmentation does not imply training;
- evaluation does not imply training;
- training does not imply publication;
- public accessibility does not imply training permission.

Consequential actions require an explicit purpose. Missing policy produces `UNKNOWN`, which enforcement treats as fail-closed.

## Evaluation semantics

`ResourcePolicyEvaluator` evaluates the resource-side policy deterministically against a normalized request containing authenticated caller and Long-Haul context. It returns:

- `ALLOW`
- `DENY`
- `REQUIRE_CONSENT`
- `REQUIRE_REVIEW`
- `UNKNOWN`
- `CONFLICT`
- `EXPIRED`
- `RETRACTED`
- `UNAVAILABLE`

The result is an input to Long-Haul authorization. The caller still needs ordinary capability, mission, contract, sandbox, resource, and institutional authorization.

Rules:

1. Explicit prohibitions and incompatible lifecycle state fail closed.
2. Matching permission and prohibition is a conflict, not implicit precedence.
3. Missing permission is unknown, never allow.
4. Unsatisfied duties require consent or review.
5. Stale or superseded resources require review.
6. Retraction, deletion, expiry, and unavailable state cannot be optimized away.
7. A derived resource use is allowed only when every relevant source policy allows the same action and purpose.
8. Redaction or anonymization creates a new derived resource with its own identity and evidence; it does not rewrite the source.

Decisions bind the complete authenticated request fingerprint. Derived decisions require identical action, purpose, caller, context, and time across sources and retain each source policy fingerprint. Unscoped prohibitions apply to every purpose; privacy purpose, invalidation, deletion-required, and retention boundaries cannot be overridden by a permission. Explicit deletion permission permits cleanup of expired or invalidated resources without granting other use.

### Consent and legal basis at the time of use

For a policy with `legal_basis` or `consent_references`, supply one
`privacy.basis_review` covering every listed reference. Use the latest
start, earliest deadline and earliest known withdrawal across them.
All three kinds of reference must be nonempty and free of surrounding
whitespace. Validation rejects ambiguous references without rewriting them.
If there is no shared interval, withhold approval. The following
example uses synthetic references.

```yaml
privacy:
  legal_basis: [dpv:Consent]
  consent_references: [urn:fixture:consent]
  basis_review:
    review_reference: urn:fixture:review
    valid_from: "2026-12-01T00:00:00Z"
    valid_until: "2027-01-01T00:00:00Z"
    withdrawn_at: "2026-12-26T00:00:00Z"
```

The start is inclusive. Expiry returns `EXPIRED` at the deadline.
Withdrawal returns `DENY` from that instant onward, even when a duty
was fulfilled earlier. A future start requires review. Omit
`withdrawn_at` when there is no recorded withdrawal. Use timestamps
with time zones. Review the current policy and replace its independent
pin whenever the decision changes. An old pin cannot reveal a later
withdrawal by itself.

A consent duty requires a consent reference, a current review and
separately admitted evidence of duty fulfillment. The same reference
requirement applies to the pinned DPV Consent term. Other basis
identifiers remain opaque. Missing consent evidence requires consent.
A missing review for another legal basis requires review. These checks
also apply to each source of a derivative. A separate deletion permission
can still authorize cleanup. Any consent duty on that permission remains
binding.

The complete review is private and covered by the policy fingerprint.
Older records without the optional field retain their canonical bytes.
Readers must use an admitted evaluator that enforces this field before
granting use. Control code verifies the underlying evidence, refreshes
the pins and supplies the actual invocation time. The evaluator checks
the resulting record and cannot establish whether consent is lawful.

### Source and request checks

Use `ResourcePolicyEvaluator.evaluate_all` for a derived use. Supply the independently admitted policies for all sources named by `derived_from` and `redacted_from`, including transitive sources. A missing source or cycle changes an otherwise allowed intersection to `UNKNOWN`. Existing blocks, including expiry and retraction, keep their status. Each request must identify its corresponding resource or the evaluator raises `ValueError` to prevent misattributed source fingerprints.

The single-profile `evaluate` entry point also returns `UNKNOWN` when a permitted use requires a source it cannot check. This protects consumers such as repository context and trace annotation that accept one policy. A single-resource request to delete the derivative still follows its own explicit cleanup policy. It confers no permission over its sources.

Policy profiles, caller identity, fulfilled-duty evidence, and time are admitted by authenticated control code. Loading a profile-shaped object from repository text does not authenticate it. Consumers must compare exact reviewed policy fingerprints before invoking this evaluator; its result does not authenticate its input issuer or assert legal validity.

For optional crew, mission, contract, repository and audience context, a missing value is unknown unless authenticated control explicitly supplies the field name in `known_absent_context`. The evaluator returns `UNKNOWN` if an otherwise applicable prohibition cannot be ruled out because one of its required context values is unknown. A verified absence can rule out a prohibition requiring a value; the absence claim is included in the request fingerprint. An absence claim is not proof by itself: admission code must authenticate it and must not copy it from governed content or untrusted tool arguments. A field cannot be both present and asserted absent. Existing request fingerprints are unchanged when no absence claim is supplied, but decisions for incomplete context can become more restrictive.

For actions where purpose is optional, omitted or `None` purpose is unknown. A permission with no listed purposes applies only when authenticated control establishes that there is no purpose and includes `purpose` in `known_absent_context`; an unknown purpose cannot satisfy it. Likewise, a prohibition scoped to a purpose remains unresolved when purpose is unknown. Existing callers that intentionally perform a no-purpose operation, including deletion, must supply the authenticated absence claim; no resource or untrusted tool may assert it. Actions that require a purpose cannot use this absence claim.

New policy decisions carry an evaluator identity derived from the policy source files and Python, Pydantic, and pydantic-core version strings. The evaluator refuses to produce a decision if those observed inputs differ from its import-time snapshot; derived decisions require all source decisions to have the same identity. Older decisions without this field remain explicitly unversioned and retain their legacy serialization. An identity is a content reference, not an attestation of loaded code, host integrity, package provenance, or authorization. Trusted control must independently admit the expected implementation and current input state; consumers must not treat a self-asserted identity or an old decision as proof of a new evaluation.

The Pi/Nacre policy receipt projection carries the full request fingerprint and the evaluator identity when present, and preserves legacy receipts without inventing either field. Projection alone does not authenticate the request, verify the implementation identity, or enforce a policy decision; downstream admission must authenticate and compare them against trusted expectations before using the receipt.

An evaluated grant for a particular repository retains its `repository_id`.
The producer checks the action, purpose, caller and any bound crew, mission,
contract and repository before constructing the launch and again before
writing it. A missing or different repository cannot satisfy an explicit
restriction. Use a reader that enforces this field. The Nacre v1 projection
cannot express an audience restriction or a declared absence of context.
Obtain a compatible reviewed request before launch if either is required.
The producer rejects a grant that would lose these constraints, change a
reviewed identifier through trimming, or contradict its evaluation time,
permission, prohibition or outstanding duty. The check retains denials
and separately authorized inventory grants.

The [v1 request examples](../contracts/resource-policy/request-examples-v1.json) pair synthetic author input, normalized requests and original policy decisions. Compare canonical escaped-ASCII JSON with sorted keys and compact separators. Include default null fields and duties. Omit an empty `known_absent_context` from the request fingerprint, sort a nonempty list and reject contradictory absence. The Unicode example, unsupported fingerprint version and explicit publication denial test independent consumer implementations. A consumer missing support for a field must refuse that request or implement the field semantics before admitting it. The fixture pins the source revision and Apache-2.0 tooling license. Its evaluator reference records the producing environment and grants no rights to any other material.

[Pi/Nacre conformance v1](../contracts/pi-nacre-conformance-v1.json) is the synthetic producer/reader fixture maintained by Nacre. Both suites pin its bytes. Launch projections use 1–32 unique trimmed scopes (type 1–64 characters, ID 1–256), bounded recipient and purpose strings, at most 64 decisions, and a 32 KiB serialized file limit. The writer rechecks the entire projection before publishing it. An invalid request is distinct from a valid query with no eligible results. The reader excludes incompatible purposes, recipients and policy revisions. Retrieved items retain source, scope and policy, and never enter independent acceptance as proof.

## Enforcement boundary

The intended control flow is:

```text
resource profile + requested action/purpose
    -> deterministic resource-policy decision
    -> normalized policy facts
    -> Cedar / Long-Haul caller-aware authorization
    -> MCP or execution-fabric invocation check
    -> provenance-bearing decision and outcome events
```

Do not implement separate ODRL/DPV interpretations in each tool or adapter. Repository context, Nacre Recall, trajectory corpora, publication, and private-data products consume the same normalized evaluator.

### Authenticated repository resource decisions

Use [evaluate_repository_use](../src/long_haul/mcp/resource_facts.py)
inside the trusted host to prepare caller-policy inputs. For each action
the host supplies one independent `RepositoryUsePins` binding for the
repository path, content digest, exact work contract, original use request,
reviewed policy and admitted evaluator. Resolve the path and source bytes
against the contract's frozen repository before review. This function
checks those assertions together. It does not read the file, establish
the source of the pins or accept them from MCP arguments. Recheck current
rights, duty evidence and revocations before supplying the binding.

The existing mutual TLS registry rechecks the live session and crew.
The request caller is the session ID, as in the Pi worker. The evaluator
runs again at server time. Its result keeps each status distinct. A
mismatch fails without producing facts. Retain the original admission,
current session evidence and policy in the trusted store. To replay,
substitute the recorded evaluation time in the reviewed request and
compare the effective request fingerprint and canonical decision digest.
The projection omits the raw identities, path, text and rule details.
Keep even these digests internal.

The facts are one input to a separate caller policy. An `ALLOW` for one
action is neither a grant to dispatch nor evidence for another action.
For lexical model context, check both search and augmentation through the
existing repository delivery path. The MCP catalog and invocation remain
deny-only. No Cedar authorizer, live capability or publication is enabled.

## Initial consumers

- repository context manifests and sealed evaluator inputs;
- Nacre Recall sources, memories, recall envelopes, and capture proposals;
- code-agent trajectory and training corpora;
- Knowledge, Tone, DSL, and Experiment Compiler packages;
- Personal Algorithm, Family Tree, Wardriver, and Society private data;
- multimodal application/device evidence.

## Validation

Run the ordinary test suite and export the authoring artifacts:

```bash
python -m pytest tests/test_resource_policy.py
python scripts/export_resource_policy_profile.py
```

The exporter performs no network resolution. External standards identifiers are metadata and profile dependencies, not mutable runtime imports.
