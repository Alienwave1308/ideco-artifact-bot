# CI activation pending repository permission

`verify.yml` is a reviewed GitHub Actions template with SHA-pinned official actions, read-only permissions, PostgreSQL/native Office rendering and offline synthetic tests. YAML was parsed locally and the test suite passed locally.

The current GitHub OAuth connection refused to publish an active workflow because it lacks `workflow` scope. No permissions were expanded and no remote CI run is claimed. A repository owner with existing workflow-writing authorization can place this file at `.github/workflows/verify.yml` through the normal reviewed change process. Then verify the Actions run for that exact commit, including Linux dependencies and PDF rendering; local macOS results do not prove CI passed.
