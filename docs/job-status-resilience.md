# Job progress and local resilience checks

The queue keeps its existing technical states. Web `presentation` is an additive
read model, computed only after current ownership/membership authorization; it
never authorizes release or changes a reservation. HTML uses the same mapping as
`GET /api/jobs/{id}`. Unknown errors get a fixed explanation, not exception text.

| Condition | Display and next action |
| --- | --- |
| Pending reviewer/product approval | Wait for approval; open the owned review; no retry button |
| Reviewer question | Product owner must answer through the review process |
| Requested corrections/rejection | Check the corrected file and create a new version |
| Missing agent/master/data policy/renderer | Ask the administrator to configure the missing prerequisite |
| Budget unavailable | Pause before dispatch; check budget, then explicitly retry |
| API capacity occupied | Wait for a slot, then explicitly retry |
| Unknown billing outcome | Keep the reserve; administrator reconciliation remains mandatory |
| Quarantine | Security check required; no retry shortcut |
| Renderer/agent failure | Fixed technical explanation and job ID for the administrator |
| Release disabled/stale evidence | Delivery stays unavailable |

A safe refresh token covers technical step progress and review identities/states.
The browser polls sequentially, including while waiting for review, so a new
question or correction is visible even if `job.status` remains `blocked`.
Unsaved material/feedback input stops automatic reload and asks the user to save
or refresh. Saving uses the existing version/idempotency controls. Review links
are offered only to internal owners; partners keep the existing access rules.

Budget refusal previously fell through the generic pipeline exception handler and
made the job fail. Typed budget reasons now pause the job with a safe code, before
any provider dispatch. Resuming still passes every authorization, budget and
fencing check. Missing budget period, occupied API slots, monetary limit and
per-job call limit have distinct explanations. No automatic paid retry is added.

## Reproducing the bounded checks

Use the locked development environment and private disposable PostgreSQL:

```sh
.venv/bin/python -m pytest -q tests/unit/test_job_status.py \
  tests/postgres/test_job_status_web.py \
  tests/postgres/test_pipeline_resilience.py --require-postgres
.venv/bin/python -m pytest -q --require-postgres
```

The local contention drill submits 36 requests for 12 distinct jobs owned by two
users in the same organization, then runs six worker loops. Assertions cover one
version/generation receipt per job, 36 settled stage calls, no retained reserve or
overspend, cross-owner denial and disabled synthetic release. Elapsed time and
scenario size are written as JUnit suite properties, not a production throughput
claim. Separate native Office/PDF tests remain in the full suite.

Eight concurrent gateway attempts compete for a category balance sufficient for
one maximum reservation. One dispatch proceeds; seven are denied before provider
access, with one final charge. No paid provider is involved.

Three drills spawn and terminate a separate worker process: after dispatch but
before a reply, after reply settlement and after stage persistence but before
queue completion. Lease expiry is advanced in the disposable test DB. Unknown
outcome requires reconciliation and retains the reserve; persisted replies and
stage receipts are reused without a second dispatch or material version.

The renderer drill launches a real sleeping process through the native renderer's
process boundary. Only its wait deadline is shortened for the test. The actual
process-group kill and temporary-directory cleanup must execute; the pipeline
must retain no completed artifact and refuse delivery. It checks timeout handling,
not LibreOffice fidelity or an operating-system sandbox.

Sixteen concurrent replays of one fictional review event must leave one remote
event, one SQL review record and one state-change outbox event. This exposed and
fixed an evaluation-only marker-file race: existing valid directory markers are
no longer truncated on every remote client construction.

Browser checks use [the synthetic stand](../deploy/rehearsal/README.md).
Corporate Jira, agents, SSO, Outline, Telegram/MAX and production are outside these
checks. Docker is unavailable on the development Mac; OCI execution and Linux
isolation remain unverified. No migration or existing bot runtime cutover is part
of this block.
