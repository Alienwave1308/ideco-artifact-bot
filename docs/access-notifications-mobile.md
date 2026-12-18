# Existing-user access administration and local service delivery

This block extends the isolated release/2.0 web/core. It does not provision users,
replace SSO, connect messaging services or deploy to Ideco. Migration 009 follows
001–008 without changing their bytes. Runtime validation now requires forced RLS
on 41 application tables; schema_migrations is an additional operator-only table.

## Access administration

`/admin/access` and `GET /api/admin/access` list bounded pages of existing
membership metadata. Pagination uses both organization and user UUID; no names,
documents, jobs, credentials or identity-provider records are exposed.
`POST /api/admin/access/{user_id}` accepts organization ID, expected authz_version,
allowed roles, active membership flag, a bounded reason and an optional revoke
operation. No organization/user creation or global identity activation is exposed.
An inactive upstream user/organization remains unavailable regardless of this flag.

Every request resolves the stored session, checks current membership and CSRF,
then calls the trusted core. The core has no direct UPDATE grant on memberships.
The narrow `ideco.change_membership` function runs as the NOLOGIN/NOBYPASSRLS schema
owner under explicit identity RLS policies and fixed search_path. It checks a
current active internal administrator itself, serializes administrative changes,
requires a matching non-null version and rejects all changes to the actor's own
user. It validates role/base-role/organization boundaries; partners cannot receive
internal roles. Existing administrator/methodology separation remains in effect.

Each accepted mutation changes authz_version through the existing trigger and
writes an immutable before/after audit in the same transaction. The core adds an
outbox audit reference atomically. Duplicate/stale forms conflict instead of
silently applying twice. A concurrent mutual demotion of two administrators can
only complete once; the second caller has lost its authority. The schema function
is not an independent authentication service: it trusts the coordinator to supply
the authenticated actor. Its database credentials must never reach users/agents.

Old sessions, bot links and job principals no longer match after a role change,
block or explicit revoke. Re-enabling membership does not resurrect those old
versions. Existing uncertain API costs retain their reserves and reconciliation
requirements. Metadata administration never grants access to private materials.
Audit reasons are escaped and coordinator-only; operators should record a ticket
reference, not personal data, secrets or document text. Corporate identity mapping,
retention and production authorization policy still require owner acceptance.

## Service notifications

`core.notifications` projects only budget_threshold, job_failed and
job_needs_reconciliation from the existing outbox. Payload JSON is not selected
or forwarded. The message has fixed text, event kind, event UUID and record UUID;
its intended route is a trusted service-operations recipient, not an arbitrary
address supplied through a web request.

Migration 009 adds coordinator-only notification_deliveries with unique event_id,
status, stable delivery UUID, attempts, available_at, lease/fencing token and
receipt hash. A duplicate enqueue has no effect. Expired claims are recovered;
late acknowledgements cannot commit. Transient/unknown outcomes back off from
10 seconds up to 300 seconds. A permanent rejection or exhaustion stops automatic
sending. There are five attempts per cycle and at most three administrator-approved
additional cycles, bounded by twenty total attempts. Manual redrive uses the
expected attempt count and is audited without resetting history.

The dispatcher accepts only an explicit synthetic sink. No external recipient or
SDK is configured, and no notification loop starts in the ordinary web launcher.
The private SQLite `evaluation.notification_sink.LocalNotificationSink` persists
the stable delivery key and rejects conflicting contents. The same key is reused
after a crash between send and acknowledgement. Tests include termination of a
separate process at this boundary. This proves local sink deduplication; a future
external transport must provide matching idempotency/reconciliation. General
exactly-once delivery is not claimed. A receipt hash is evidence of this test
transport, not proof a person read a message.

`/admin/notifications` and its API show at most 100 records plus aggregate counts.
Preparing up to 100 outbox records and redriving a failed delivery require an
active administrator and Origin/CSRF. Preparing does not send anything. Last-error
text is a fixed code explanation; exceptions, source data and transport secrets
are not recorded. Live recipient authorization, bounded SDK behavior, provider
rate/egress policy and deployment remain separate prerequisites.

For an explicit local run against the marked synthetic stand:

```sh
sh deploy/rehearsal/run.sh notifications --state-dir /private/tmp/ideco-rehearsal-demo
```

This enqueues at most 100 eligible events and runs at most 100 dispatches into
that stand's private local inbox. It reads no corporate DSN, key or bot session.
Rerunning preserves the inbox and keys; stdout contains counts only. There is no
installed service, schedule, webhook or production sender.

## Mobile and keyboard use

The web adds a visible-on-focus skip link, focus targets, accessible horizontally
scrollable tables, 16px mobile form inputs, larger touch targets, wrapping action
buttons and stacked membership identifiers. Setting a relative containing block
on table-scroll prevents absolute screen-reader labels from expanding the page.
The table can still scroll horizontally within its own bounded region.

Browser checks used synthetic employee/partner/admin profiles, 320px and 390px
phone widths and a 768px tablet width. They cover creation/status/cancellation,
long Russian text, input preservation on resize, keyboard skip-to-main, access
revocation/audit, partner denial and a budget threshold delivered to the local
inbox. Desktop layout is also checked after restoring the viewport. This is a
browser viewport check, not testing on physical phones or full accessibility
certification. No official presentation master or real-agent quality is inferred.
