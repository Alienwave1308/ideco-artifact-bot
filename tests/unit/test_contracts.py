from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from core.contracts import (
    Channel, ChannelIdentity, JobRequest, JobResult, JobStatus, MaterialResource,
    OrganizationKind, Principal, Role, TaskKind, UsageRecord,
)
from core.errors import AccessDenied


def principal(**changes):
    data = dict(user_id=uuid4(), organization_id=uuid4(), organization_kind=OrganizationKind.IDECO,
                roles=frozenset({Role.USER}), authz_version=1)
    return Principal(**(data | changes))


def test_core_import_has_no_dependency_on_bot_config(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    script = "import sys; sys.path.insert(0,sys.argv[1]); import core.contracts,core.auth.policies; assert 'config' not in sys.modules"
    result = subprocess.run([sys.executable, "-c", script, str(root)], cwd=tmp_path,
                            env={"PATH": os.defpath}, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("changes", [
    {"user_id": "not-an-id"}, {"authz_version": 0}, {"authz_version": True},
    {"roles": frozenset({"admin"})}, {"organization_kind": "partner"},
    {"organization_kind": OrganizationKind.PARTNER, "roles": frozenset({Role.ADMIN})},
    {"roles": frozenset({Role.PARTNER})}, {"untrusted_extra": "ignored?"},
])
def test_invalid_or_inconsistent_principal_is_rejected(changes):
    with pytest.raises(ValidationError):
        principal(**changes)


def test_principal_is_immutable():
    identity = principal()
    with pytest.raises(ValidationError):
        identity.authz_version = 999


def test_channel_identity_namespaces_identical_numeric_ids():
    telegram = ChannelIdentity(channel=Channel.TELEGRAM, external_user_id=123)
    max_user = ChannelIdentity(channel=Channel.MAX, external_user_id=123)
    assert telegram != max_user
    assert len({telegram, max_user}) == 2


@pytest.mark.parametrize("value", [0, -1, True, "123"])
def test_channel_identity_rejects_noncanonical_user_id(value):
    with pytest.raises(ValidationError):
        ChannelIdentity(channel=Channel.TELEGRAM, external_user_id=value)


def test_job_input_cannot_assign_tenant_or_roles():
    with pytest.raises(ValidationError):
        JobRequest(task_kind=TaskKind.GENERATE, brief="Overview", organization_id=uuid4())


@pytest.mark.parametrize("brief", ["", "  \n\t"])
def test_empty_job_brief_is_rejected(brief):
    with pytest.raises(ValidationError):
        JobRequest(task_kind=TaskKind.GENERATE, brief=brief)


def test_job_json_round_trip_preserves_source_references():
    source_id = uuid4()
    request = JobRequest(task_kind=TaskKind.REVIEW, brief="Check this material", source_ids=(source_id,))
    restored = JobRequest.model_validate_json(request.model_dump_json())
    assert restored.source_ids == (source_id,)
    assert restored.task_kind is TaskKind.REVIEW


def test_approved_job_cannot_omit_material_version():
    with pytest.raises(ValidationError):
        JobResult(job_id=uuid4(), status=JobStatus.APPROVED)


@pytest.mark.parametrize("changes", [
    {"input_tokens": -1}, {"output_tokens": True}, {"cost_usd": 0.1},
    {"cost_usd": Decimal("NaN")}, {"cost_usd": Decimal("Infinity")},
    {"cost_usd": Decimal("-0.01")}, {"provider_request_id": ""},
])
def test_usage_rejects_ambiguous_or_invalid_accounting(changes):
    values = dict(input_tokens=10, output_tokens=20, cost_usd=Decimal("0.000123"),
                  provider_request_id="synthetic-call")
    with pytest.raises(ValidationError):
        UsageRecord(**(values | changes))


def test_usage_keeps_exact_decimal_cost():
    usage = UsageRecord(input_tokens=10, output_tokens=20, cost_usd=Decimal("0.000123"),
                        provider_request_id="synthetic-call")
    assert usage.cost_usd == Decimal("0.000123")


def test_public_access_error_never_includes_internal_reason():
    error = AccessDenied("internal_doc_or_tenant_mismatch")
    public = error.as_public()
    assert public["code"] == "access_denied"
    assert UUID(public["correlation_id"])
    assert "internal_doc_or_tenant_mismatch" not in str(public)
    assert "internal_doc_or_tenant_mismatch" not in str(error)
