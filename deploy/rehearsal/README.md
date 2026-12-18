# Isolated synthetic acceptance stand

This is a local acceptance launcher, not a production deployment or SSO.
It requires the project's locked Python environment, PostgreSQL server tools
and a renderer. It does not install software, read `.env` or use corporate
model, messenger or Jira credentials. Do not expose it through a proxy/tunnel.

```sh
sh deploy/rehearsal/run.sh preflight
sh deploy/rehearsal/run.sh serve --state-dir /private/tmp/ideco-rehearsal-demo --port 8767
```

Open http://127.0.0.1:8767 and select **Сотрудник Ideco**. Create a material
with product `шлюз`, description `Учебный шлюз` and source **Учебный шлюз ·
приёмочный источник**. All product assertions are fictional. The app creates
real durable jobs, source snapshots, ledger receipts and Office/PDF drafts
using deterministic synthetic provider answers. No remote model is called.

The launcher provisions its own marked private state directory and local
PostgreSQL using a private Unix socket, with TCP disabled. Web and worker
are separate processes; the worker uses restricted coordinator/application
roles. The parent owns cluster startup/shutdown and never receives a foreign
DSN. An instance lock refuses a second launcher on the same state directory.
Closing the launcher stops its child and PostgreSQL while preserving data.
Run the same serve command to reopen that state and its stored sessions.

The synthetic Jira uses a separate private SQLite store that persists
requests, attachments and event history, with atomic correlation-id deduping,
contiguous immutable events and bounded storage. It is not a live Jira
adapter. `active.json` contains only the stand's local Unix connection
metadata and process identity; it is not a file for production credentials.

## Reviewer-side test controls

Use a second terminal. The operator CLI injects fixed fictional events;
there are no browser endpoints for impersonating reviewer/product accounts.
Find the issue ID with `status`, then send events to that exact issue:

```sh
sh deploy/rehearsal/run.sh status --state-dir /private/tmp/ideco-rehearsal-demo
sh deploy/rehearsal/run.sh event --state-dir /private/tmp/ideco-rehearsal-demo --issue LAB-1 --kind question
sh deploy/rehearsal/run.sh event --state-dir /private/tmp/ideco-rehearsal-demo --issue LAB-1 --kind answer
sh deploy/rehearsal/run.sh event --state-dir /private/tmp/ideco-rehearsal-demo --issue LAB-1 --kind changes
```

On the review page, poll the result and check the corrected file. In the
administrator profile approve the exact upload ID/hash for processing;
return to its employee owner and adopt the correction. This creates a new
version and a new job. Read the new issue ID from the status command.
`--kind approve` writes a reviewer pass followed by a distinct product
approval and Done for that exact issue/file. Complete both content and final
issues for the new version.

**Expected final result:** the artifact remains unavailable for release or
download, because the evidence and agents are synthetic. Do not flip their
synthetic flags to manufacture a successful customer release. Real-agent
acceptance and the ordinary production gates remain required.

```sh
sh deploy/rehearsal/run.sh control --state-dir /private/tmp/ideco-rehearsal-demo --action stop-worker
sh deploy/rehearsal/run.sh control --state-dir /private/tmp/ideco-rehearsal-demo --action start-worker
sh deploy/rehearsal/run.sh control --state-dir /private/tmp/ideco-rehearsal-demo --action stop
```

Use the web Cancel action to check cancellation. The explicit `revoke`
command deactivates only the fictional employee membership in this stand;
its session and old authorization version must then fail. This intentionally
remains revoked across restarts. Use a new state directory for a fresh run;
the launcher never resets a previous access decision automatically.

## Renderer isolation

The default native mode is restricted to this artificial corpus. A native
LibreOffice subprocess is not an operating-system sandbox.

The existing isolated one-shot renderer can instead be selected by an
operator using an approved locally present image by immutable digest:

```sh
sh deploy/rehearsal/run.sh preflight --renderer-image "$IDECO_RENDERER_IMAGE"
sh deploy/rehearsal/run.sh serve --state-dir /private/tmp/ideco-rehearsal-oci --renderer-image "$IDECO_RENDERER_IMAGE"
```

Build/approval instructions are in [../renderer/README.md](../renderer/README.md).
Preflight refuses missing Docker/image; it never pulls, installs or starts
a daemon. ContainerRenderer explicitly uses the local Unix Docker endpoint
with no network, read-only root, non-root UID, no capabilities, bounded
resources/tmp and daemon-side cleanup. The renderer receives only bounded
Office/draft bytes; it receives no database credentials or socket mounts.
The trusted host coordinator owns Docker authority. This launcher does not
put the Docker socket inside an agent or web container.

Docker/Podman are unavailable on the development Mac: OCI image build,
execution and Linux isolation must still be checked on an approved Docker
host. Passing native checks does not establish those properties. Official
PPTX master and letter-template packaging remain separate requirements.

## Backup and restoration rehearsal

Stop the stand first. This operator command acquires its instance lock,
starts only that private PostgreSQL, dumps it and copies the synthetic
remote, restores into a newly created empty database, compares **every
application table including file bytes and review records**, validates the
restricted roles and removes only its disposable restore database:

```sh
sh deploy/rehearsal/run.sh recovery-check --state-dir /private/tmp/ideco-rehearsal-demo
```

Backups stay in the stand's private `backups/<unique-id>` directory. The
source database is never overwritten. The printed JSON proof contains
counts and hashes, not document bodies or credentials. A running instance
is rejected; this is a quiescent synthetic rehearsal, not a production
backup/retention/RPO policy. Existing migration checksum validation runs on
each reopened stand. No server service, schedule or autostart is installed.

## Local service-notification inbox

After creating eligible service events, an explicit operator command prepares and
dispatches at most 100 notifications to a private persistent synthetic inbox:

```sh
sh deploy/rehearsal/run.sh notifications --state-dir /private/tmp/ideco-rehearsal-demo
```

The admin notification page displays those delivery attempts; its Prepare button
only queues events. No live sender or background notification service is enabled.
See [access-notifications-mobile.md](../../docs/access-notifications-mobile.md).
