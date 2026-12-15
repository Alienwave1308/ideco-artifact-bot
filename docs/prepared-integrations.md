# Prepared integrations: offline implementation, not live connection

This block prepares Telegram/MAX handlers, identity linking, Outline snapshots and methodology governance for local tests. **No real bot, Outline workspace, webhook subscription or server was connected.** Credentials and infrastructure remain unavailable. New code reads no credentials on import and has no automatic startup, polling or subscription.

`main.py`, existing `bot/handlers/` and `adapters/max_bot.py` remain the legacy runtime. They have **not** been cut over, and their direct catalogue/model paths have not acquired the new policies. Do not deploy the legacy entry point expecting the prepared channel protections. The next operator task after access is to register the prepared handlers in a separately reviewed startup configuration and validate the existing catalogue/menu/builder workflows. No silent production switch or claim that all old bot bypasses are removed is made here.

## Shared core and identity

`ChannelService(pipeline, bots)` uses the existing Workspace/Pipeline/UserData/Uploads services. A bot registry explicitly maps channel names to verified numeric bot IDs; there are no default real bot IDs. The web's `WebConfig.channel_bots` is empty by default. Identity is namespaced by channel, bot ID and external user ID, then resolved to the current user/org/membership version on every action and delivery.

Link flow:

1. In a real authenticated web session, select the configured bot and provide the external ID returned by that bot's `/id` command. The demo web profiles are not production authentication.
2. `POST /api/channels/challenge` issues a five-minute, single-use random token bound to the exact platform, bot, external ID and current principal. Only its hash is stored; at most five unconsumed challenges per principal are allowed.
3. Send `/link TOKEN` to that bot in a private conversation. A foreign sender/platform/bot, expired token or stale membership cannot consume it. An active link owned by someone else is never silently replaced.
4. `POST /api/channels/unlink` revokes the owner's links for a channel. Membership revocation/version changes invalidate all linked-channel access. Web logout expires its session; explicit channel unlink/revocation is a separate action.

Commands in the prepared service: `/id`, `/help`, `/link`, `/new`, `/review`, `/cobrand`, `/sources`, `/jobs`, `/status ID`, `/checks ID`, `/result ID`, `/file ID`, `/cancel ID`, `/feedback ID TEXT`. Plain text searches only authorized sources; it does not call a model. Group requests never expose private material. New jobs are durable, idempotent by bot/sender/event and limited to five per minute across the user's channels. Duplicate event content changes conflict instead of creating a second paid job. All model calls remain in the worker/budget gateway.

Callbacks accept only the new bounded namespace and valid job UUIDs; legacy catalogue IDs or cached file IDs cannot request delivery. Reports expose check status; final text/files use the same release gate as the web. Access is revalidated immediately before transport calls; source/manifest/version changes invalidate release. Revocation cannot retract bytes already delivered to a messaging platform. Messenger replies are not promised exactly once after ambiguous transport failures, while durable job creation prevents an automatic duplicate model run.

## Prepared Telegram runtime

A trusted startup supplies an SDK Bot and calls `await prepare_telegram(bot, service, expected_bot_id)`, then registers the returned aiogram router. It verifies `get_me()` against the expected numeric bot ID and binds the exact Bot instance. A username or presence of a token is not accepted as identity proof. Callback authorization uses the user who clicked, not the bot-authored message sender.

Text is sent without HTML parsing. Long results are offered as a complete gated file instead of silently truncating them. Incoming documents are downloaded only for an authorized private sender into a bounded in-memory buffer, then passed to existing quarantine; no arbitrary path is accepted. Unexpected handler failures produce a constant log code rather than logging the update/link token. Existing account sessions and personal Telegram conversations are not used.

## Prepared MAX runtime

The operator supplies separate platform and credential-free upload clients and calls `await prepare_max(api, service, expected_bot_id, webhook_secret)`. This checks `/me` before returning an app. The bounded webhook requires a strong secret in `X-Max-Bot-Api-Secret`, rejects oversized/invalid requests and handles commands through the shared core. It does not register subscriptions or open a public port. Approved HTTPS ingress, certificates, authentication secret handling, event timing/retries and a live smoke test remain operator prerequisites.

The platform origin is pinned to the current official endpoint; TLS verification cannot be disabled, including through an unverified custom SSL context. An explicitly approved CA can be installed into a verifying context by the operator without disabling hostname/certificate checks. API credentials are never forwarded to uploaded-file storage. Upload hosts default to an empty allowlist, redirects are not followed, and rights are rechecked after upload before sending the file message. No automatic file-token reuse/retry bypass is introduced. Incoming MAX attachment URLs are not downloaded: users are directed to the private web upload until an approved download-host policy and live contract are supplied.

Private dialog events without chat_id use the documented user_id destination; group/unknown recipients cannot masquerade as private scope. The prepared API shape and file receipts must still be checked against the actual deployed MAX integration before activation.

## Outline read-only snapshots

The trusted operator supplies an explicit HTTPS origin, read-only key, namespace and approved collection IDs to `Outline`. Only `documents.list` and `documents.info` are allowed. JSON size, document/text/corpus/page counts and scope are bounded. Offset pagination never follows a remote nextPath URL with credentials; duplicate/shifting pages, missing pagination proof, auth failures and malformed responses cannot produce a complete snapshot. Redirects are refused. No attachment download or write API is called.

Snapshots pin document IDs, collection, remote update version, title/text hashes and available/quarantined/unavailable states. Repeated identical complete snapshots are stored idempotently in coordinator-only quarantine, never published into RAG. Differences report changed IDs and deletion/access-revocation **candidates**; incomplete snapshots cannot authorize mass deletion. This does not yet revoke or update a running Outline-backed corpus: no such live corpus is wired here. During real integration, source owners must reconcile ACL/classification, changes, revocations and caches through the controlled import/review process before any source is usable by a model or partner. Service-key visibility is not proof of end-user or external-publication rights.

## Methodology governance

Internal users can propose versioned instructions through `/methodology`; partners cannot. Only a separate `methodology_owner` can approve the exact content hash with owner/evaluation references; an ordinary admin or the proposer cannot self-approve. Proposed content and completed approvals are immutable. Explicit head selection/rollback checks the expected current head, records its reason and is scoped to the organization/stage.

`runtime_changed: false` is intentional: selecting a governance version does not hot-swap a running registry, supplied agent code or model. The operator must install an approved exact manifest under the existing quality/release policy. Approval references are human attestations; they do not prove a real agent passed evaluation. User preferences and feedback do not enter this workflow automatically.

## Verification and activation handover

Tests inject fake SDK objects and httpx transports and use isolated temporary PostgreSQL. Cross-channel tests create a job via the prepared Telegram boundary, release through MAX/web with a fake provider and deny all three after membership revocation. They verify boundaries and orchestration, not messaging-platform availability or model quality. HTTP tests cover challenge and methodology role/CSRF boundaries. No paid benchmark or real external API call occurs.

Before activation: receive credentials through the operator's secret channel; verify actual bot IDs, source scope and deployment SHA; finish real SSO/partner identity; approve MAX TLS/webhook/upload hosts; rehearse routing/callback/upload/file behavior with test accounts; review catalogue/menu/builder parity and explicitly switch the entry point; verify revocation, retries, budget and worker behavior in staging. Keep delivery disabled until real agents, approved data and acceptance are complete. Existing CI activation remains blocked by the GitHub connection's missing workflow scope. No server, personal account or system trust store is modified by this preparation.

Primary contracts checked during implementation: [MAX bot identity](https://dev.max.ru/docs-api/methods/GET/me), [MAX webhook](https://dev.max.ru/docs-api/methods/POST/subscriptions/), [MAX uploads](https://dev.max.ru/docs-api/methods/POST/uploads/), [Outline requests and pagination](https://www.getoutline.com/developers). Actual server versions remain unverified.
