# Material pipeline runtime

Implemented in `release/2.0`; not enabled for production. The supplied fact-check/review agents, their evaluations, provider credentials and disclosure approvals are still external dependencies. Default bindings are empty and release is disabled. Local `python -m web.demo` uses the real stage engine with synthetic identities/corpus and therefore stops at a missing mandatory agent, without issuing model calls.

## Execution and ownership

`PipelineStore.create()` atomically creates an owned document/run and an idempotent durable job. Its 18 ordered steps retrieve evidence, generate a draft, then perform fact checking, PMO review, Office rendering, design inspection and revision over at most three passes, followed by a delivery gate. Two corrective versions are allowed; unresolved findings require human intervention. Later passes are recorded as skipped when all checks pass. Review of submitted text starts with a manual immutable version; co-branding selects a separate `cobrand` binding.

Briefs carry product, audience, goal, material type and output format. Drafts are bounded structured blocks, never executable templates or HTML. Version IDs/hashes bind every report and generated file. Saving edits advances the document immediately and invalidates earlier delivery approval; optimistic version checks prevent overwriting concurrent edits. Web pages expose history, edits and check reports according to the current identity and source permissions. Downloads perform the full delivery gate again.

## Scoped RAG

`ScopedRetriever` checks current membership and source metadata access before loading bodies. It only uses approved current source versions, verifies hashes, quarantines suspicious passages and selects bounded lexical BM25 results. Each passage contains an immutable source/version/hash, deterministic chunk ID and exact offsets. Snapshots are checked again before each model dispatch and delivery. A snapshot from another user/organization or an obsolete/reclassified source cannot authorize access. No external embedding service or whole-corpus upload is implicit. Semantic/vector retrieval and retrieval quality tuning remain separate extensions requiring an approved evaluation corpus.

Initial bounds: 64 source candidates, 200,000 characters per document, 1,000,000 corpus characters, 2,000 chunks and 12 retrieved passages. Lexical retrieval can miss paraphrases or relevant sources beyond these bounds; absence of evidence blocks release rather than supporting an invented claim.

## Agents and operator configuration

`agents.bootstrap.configured_pipeline()` is the explicit trusted-server composition entry point. Supply a Workspace, Billing ledger, separate manifests for `generate`, `fact`, `review`, `revise` and optionally `cobrand`, plus provider clients. Each manifest identifies the stage, agent version, instructions, exact tariff/model and output limit. Stage adapters always use the budget gateway. Bindings, credentials, approvals and template paths cannot be supplied by a web request or model output.

For live Anthropic use, instantiate `AnthropicProvider.from_key()` in trusted startup with an explicitly provided corporate key. This module reads no environment or credential files. The adapter disables SDK retries, separates system policy/schema from untrusted input, strips tenant identity fields from outbound snapshots, permits text only and normalizes input/output/cache usage. Unknown outcomes retain budget holds for reconciliation. Provider idempotency is not assumed to guarantee exactly-once billing.

Enable disclosure only after the owner approves a named policy and exact `(str(source_uuid), version, sha256)` allowlist. Current ACL checks remain mandatory. Register current tariffs and quotas through the existing administrative path. To permit delivery, manifests must be enabled, evaluated, nonsynthetic and have owner approval/evaluation references; set `release_enabled` explicitly. These trusted operator attestations do not themselves prove quality. `agents.prompts` contains unapproved draft role instructions, not the awaited supplied agents.

Use the returned pipeline for the worker and pass its config to `create_app(..., pipeline_config=pipeline.config)` with `WebConfig.pipeline_enabled=True`. No HTTP endpoint can install agents or enable release. Production still requires real authentication, deployment/egress isolation, an operator worker lifecycle and channel integrations.

## Mandatory checks

Fact checking must account for every block. Factual claims identify exact material spans and cite exact text inside authorized retrieved chunks. Unsupported, contradicted or conflicting claims block delivery; malformed, fabricated, foreign or obsolete evidence is rejected. Citation existence verifies provenance, not semantic entailment: that depends on the real fact-check agent and its measured quality. A block incorrectly labelled editorial can evade semantic coverage; independent PMO review and evaluation are necessary.

PMO review requires four explicit results: product accuracy, approved positioning, external disclosure safety and injection resistance, plus complete version/block coverage. A failed or unavailable check blocks delivery. It cannot waive missing evidence or grant capabilities.

Design inspection uses actual generated Office bytes and a bounded local LibreOffice-to-PDF render. It checks brand stamp/logo/fonts/title palette, slide/page boundaries, rendered text coverage and PDF font substitution. External Office relationships are rejected before rendering. Letters use only a trusted server-selected private template and pin its hash. The provided package has no official PPTX master, so presentations remain blocked even if the draft layout passes other checks. These structural/render checks do not replace human visual acceptance or guarantee aesthetic quality.

Delivery rechecks current document/source versions, permissions, enabled/evaluated agent manifest hashes, renderer identity/version, brand/template hashes and artifact/PDF integrity. Passing synthetic adapters does not authorize release. Direct application SQL cannot read raw pipeline drafts, agent payloads or artifact bytes; the coordinator is a trusted service boundary.

## Injection and failure boundaries

Retrieved passages, briefs, drafts and agent findings are data. Agents receive no tools, shell, database credentials, tenant selection or arbitrary network destinations. Only trusted code retrieves sources, selects capabilities, calls the provider and authorizes downloads. Unicode-normalized/encoded-pattern screening and simple sensitive-data screening add quarantine signals; they are incomplete heuristics, not an absolute prompt-injection or DLP guarantee. The outbound source allowlist and capability boundaries remain necessary even when screening passes.

A model cannot mark a job released, alter a bill or skip required stages. Strict bounded JSON contracts reject extra fields and stale reports. Stage receipts and draft creation are committed atomically. A persisted settled response can be reused after a crash without a second paid dispatch. Uncertain provider outcomes block retry pending reconciliation. Manual resume of a blocked step is bounded to ten attempts; jobs also have a model-call cap and monetary quotas. Cancellation revokes delivery and preserves already incurred spending.

Native rendering is bounded by an isolated temporary directory/profile, process-group timeout, file/page limits and fixed executable arguments. It processes server-built Office documents, not arbitrary uploaded Office files. This is not an OS sandbox; isolate the renderer and restrict outbound network before processing real or user-uploaded files in production.

## Acceptance still required

Before a real pilot: install the supplied agents; receive positioning and official PPTX master; approve the external corpus/provider policy and corporate budget; integrate SSO/partner identity; evaluate factual coverage/entailment, conflicting/stale sources, benign/adversarial retrieval, injection attempts, disclosure leaks and brand/render quality on an approved representative set. Record thresholds, versions, human-reviewed findings and approval references. Tests with fake providers validate orchestration and security invariants, not model accuracy. Analytics is excluded from release one; token/cost/error accounting remains mandatory.
