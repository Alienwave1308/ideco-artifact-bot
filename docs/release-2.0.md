# Release 2.0 — development branch

This branch contains the next version of the service. It is not a deployed or accepted production release.

## Foundation

- Channel-independent, validated identity, material, review and usage contracts.
- Deny-by-default material policies, organization boundaries and current-membership checks.
- Scoped knowledge service with classification, version and content-hash checks before delivery.
- Regression coverage for the existing catalogue and presentation builder.
- Fix for duplicate package parts and ambiguous slide layouts when merging PPTX files.
- Telegram credentials are validated at channel startup rather than on catalogue import.
- Outline import uses an environment-provided token and only runs explicitly as a CLI.

The new access layer is not yet wired into the legacy bot handlers. Identity-provider integrations, persistent storage, budget gateway and durable jobs are separate development steps.

## Local checks

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pytest -q
.venv/bin/python -m pip check
```

The lock file records the tested development environment. The foundation was tested on Python 3.13/macOS. Tests use synthetic documents and temporary databases, without messenger or model-provider credentials.

Removing an embedded credential from the current file does not revoke it or remove it from repository history. Credential rotation and history remediation require the credential owner's action.
