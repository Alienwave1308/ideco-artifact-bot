# Integration handover before credentials

Prepared against release/2.0. No production service, user account, access policy or real provider call is changed by this package.

| Boundary | Required non-secret configuration and owner input | Secret delivery | Acceptance before enabling |
| --- | --- | --- | --- |
| Employee SSO | Authelia issuer/discovery, client/audience, redirect URLs, trusted claims, role mapping, logout/revoke semantics; identity owner | Corporate secret store, server only | Bad issuer/audience/signature/state/nonce, expired/replayed login, membership revoke and CSRF must deny. Protocol adapter cannot be completed from a guessed issuer. |
| Partner identity | Confirmed portal protocol, stable subject/org IDs, membership source, lifecycle/revoke and account-link protocol; portal owner | Approved server credential channel | Cross-org lookup, impersonation, link replay, stale membership and channel ID collisions must deny. |
| Supplied agents | Code/prompts/skills, license, dependency list, version and content hash, input/output examples, tool requirements; PMO/vendor | No provider key inside supplied agent | Audit code/capabilities, adapt to strict JSON and gateway, record exact manifests, run contract and quality tests. Agent output never grants publication rights. |
| Knowledge | Approved source IDs/versions/hashes, classification, source-of-truth/conflict rules and corpus owner; PMO/IB | Approved private import path | Unknown classification, internal/foreign/stale sources and revoked access must deny. Approve provider disclosure separately from retrieval ACL. |
| Provider and spending | Corporate Anthropic workspace, permitted models/retention/region/egress, current rate cards, quotas, budget timezone and reconciliation owner | Corporate vault; trusted gateway only | Billing reservation/timeout/uncertain/reconciliation tests, actual usage and pricing validation; paid evaluation only within explicitly approved budget. |
| Brand/design | Official PPTX master, positioning, versioned profile and approved private letter template; marketing | Private template storage | Native and isolated render parity, fonts/logo/text/bounds and human visual review. Missing master/positioning remains blocking. |
| Infrastructure | Staging topology, verified current deployed SHA, backup/retention/RPO/RTO, process/network isolation and monitoring; DevOps/IB | Runtime secret injection | Migrations and recovery on disposable/staging DB, renderer isolation, SSO, health and all-channel smoke. Do not copy production data into public fixtures. |

## Activation order

1. Receive and audit inputs; record hashes and unresolved incompatibilities without secrets.
2. Import an approved classified corpus into staging; establish identity and revoke flows.
3. Build/verify the isolated renderer and install agent adapters through trusted startup. Keep delivery disabled.
4. Approve exact outbound source-version-hash tuples, tariffs and quotas. Complete offline controls and the agreed representative/held-out quality evaluation. Record versions, findings, actual costs and latency.
5. PMO/IB/product owner approve thresholds and readiness. Supply manifest approval/evaluation references and enable delivery explicitly for the agreed pilot scope.
6. Run employee/partner web and Telegram/MAX smoke tests; these channels are not integrated by this preparation block. Define support and stop conditions before widening the pilot.

## Rollback and stop conditions

Disable delivery/agent bindings on a mandatory check bypass, disclosure, invalid evidence, unaccounted spending or identity failure. Revalidate downloads rather than continuing to serve previously approved versions. Preserve uncertain budget holds and audit evidence; reconcile before retry. Use the previous reviewed image/config/manifest when compatible, without blindly rolling back schema or overwriting newer material versions. Restoration/migration rehearsal and real pilot sign-off remain outstanding.

## What the prepared checks prove

The checked-in synthetic set and offline controls exercise the implementation, not business factual accuracy. Manually submitted predictions are not a model benchmark until tied to real, reviewable executions and approved data/rubrics. Container flags and protocol tests are not a successful Docker run. A committed workflow is not evidence that CI ran successfully. See `evaluation/README.md`, `deploy/renderer/README.md` and `docs/pipeline-runtime.md` for limits.
