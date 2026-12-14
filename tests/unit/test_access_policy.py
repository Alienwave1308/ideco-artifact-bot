from uuid import UUID

import pytest
from pydantic import ValidationError

from core.auth.policies import AuthorizationService, authorize
from core.contracts import (
    Action, Lifecycle, MaterialKind, MaterialResource, OrganizationKind,
    Principal, ReviewApproval, ReviewVerdict, Role, Visibility,
)
from core.errors import AccessDenied

IDECO = UUID(int=1)
PARTNER_A = UUID(int=2)
PARTNER_B = UUID(int=3)
EMPLOYEE = UUID(int=10)
PARTNER_USER = UUID(int=20)


def employee(roles=frozenset({Role.USER}), **changes):
    return Principal(**(dict(user_id=EMPLOYEE, organization_id=IDECO,
                            organization_kind=OrganizationKind.IDECO, roles=roles,
                            authz_version=1) | changes))


def partner(**changes):
    return Principal(**(dict(user_id=PARTNER_USER, organization_id=PARTNER_A,
                            organization_kind=OrganizationKind.PARTNER,
                            roles=frozenset({Role.PARTNER}), authz_version=1) | changes))


def material(**changes):
    return MaterialResource(**(dict(id=UUID(int=100), organization_id=IDECO,
                                   organization_kind=OrganizationKind.IDECO, owner_id=EMPLOYEE,
                                   visibility=Visibility.INTERNAL_IDECO,
                                   status=Lifecycle.APPROVED, version=1) | changes))


@pytest.mark.parametrize("actor,resource,allowed", [
    (employee(), material(), True),
    (partner(), material(), False),
    (partner(), material(visibility=Visibility.APPROVED_EXTERNAL), True),
    (partner(), material(visibility=Visibility.APPROVED_EXTERNAL, status=Lifecycle.DRAFT), False),
    (partner(), material(organization_id=PARTNER_B, organization_kind=OrganizationKind.PARTNER,
                         visibility=Visibility.PRIVATE_ORGANIZATION), False),
    (partner(), material(organization_id=PARTNER_A, organization_kind=OrganizationKind.PARTNER,
                         visibility=Visibility.PRIVATE_ORGANIZATION), True),
    (employee(frozenset({Role.USER, Role.ADMIN})),
     material(organization_id=PARTNER_A, organization_kind=OrganizationKind.PARTNER,
              visibility=Visibility.PRIVATE_ORGANIZATION), False),
    (employee(), material(visibility=Visibility.PRIVATE_USER), True),
    (employee(), material(visibility=Visibility.PRIVATE_USER, owner_id=UUID(int=999)), False),
    (employee(), material(visibility=Visibility.UNCLASSIFIED), False),
    (employee(), material(status=Lifecycle.ARCHIVED), False),
    (employee(active=False), material(), False),
    (employee(roles=frozenset()), material(), False),
    (None, material(), False),
])
@pytest.mark.parametrize("action", [Action.READ, Action.DOWNLOAD, Action.USE_AS_SOURCE])
def test_material_acl_applies_to_every_content_operation(actor, resource, allowed, action):
    if not allowed:
        with pytest.raises(AccessDenied):
            authorize(actor, action, resource)
        return
    scope = authorize(actor, action, resource)
    assert (scope.user_id, scope.organization_id, scope.resource_id, scope.resource_version) == (
        actor.user_id, actor.organization_id, resource.id, resource.version)
    assert scope.action is action


@pytest.mark.parametrize("visibility", [Visibility.INTERNAL_IDECO, Visibility.PRIVATE_USER,
                                      Visibility.PRIVATE_ORGANIZATION])
def test_employee_cannot_read_other_ideco_organization(visibility):
    with pytest.raises(AccessDenied):
        authorize(employee(), Action.READ, material(organization_id=UUID(int=900), visibility=visibility))


@pytest.mark.parametrize("action", [Action.READ, Action.DOWNLOAD, Action.USE_AS_SOURCE])
@pytest.mark.parametrize("review_case", ["absent", "failed", "stale", "different_material", "passed"])
def test_partner_generated_content_requires_matching_successful_review(action, review_case):
    resource = material(organization_id=PARTNER_A, organization_kind=OrganizationKind.PARTNER,
                        owner_id=PARTNER_USER, visibility=Visibility.PRIVATE_ORGANIZATION,
                        kind=MaterialKind.GENERATED, version=2)
    review = None if review_case == "absent" else ReviewApproval(
        material_id=resource.id if review_case != "different_material" else UUID(int=999),
        material_version=1 if review_case == "stale" else 2,
        verdict=ReviewVerdict.FAILED if review_case == "failed" else ReviewVerdict.PASSED,
    )
    if review_case == "passed":
        assert authorize(partner(), action, resource, review).resource_version == 2
    else:
        with pytest.raises(AccessDenied):
            authorize(partner(), action, resource, review)


def test_review_does_not_publish_internal_ideco_document():
    resource = material(kind=MaterialKind.GENERATED)
    review = ReviewApproval(material_id=resource.id, material_version=1, verdict=ReviewVerdict.PASSED)
    with pytest.raises(AccessDenied):
        authorize(partner(), Action.DOWNLOAD, resource, review)


def test_employee_can_read_own_draft_without_partner_review_gate():
    resource = material(kind=MaterialKind.GENERATED, status=Lifecycle.DRAFT, visibility=Visibility.PRIVATE_USER)
    assert authorize(employee(), Action.READ, resource).resource_id == resource.id


@pytest.mark.parametrize("actor,action,allowed", [
    (employee(), Action.GENERATE, True), (partner(), Action.GENERATE, True),
    (employee(), Action.MANAGE_BUDGET, False),
    (employee(frozenset({Role.ADMIN})), Action.MANAGE_BUDGET, True),
    (employee(frozenset({Role.ADMIN})), Action.MANAGE_ACCESS, True),
    (employee(frozenset({Role.ADMIN})), Action.APPROVE_AGENT_VERSION, False),
    (employee(frozenset({Role.METHODOLOGY_OWNER})), Action.APPROVE_AGENT_VERSION, True),
    (partner(), Action.MANAGE_ACCESS, False),
    (employee(frozenset({Role.MANAGER})), Action.MANAGE_BUDGET, False),
])
def test_capabilities_do_not_grant_unrelated_privileges(actor, action, allowed):
    if allowed:
        assert authorize(actor, action).action is action
    else:
        with pytest.raises(AccessDenied):
            authorize(actor, action)


def test_unknown_action_and_missing_resource_fail_closed():
    for action, resource in [("manage_everything", None), (Action.READ, None),
                              (Action.MANAGE_ACCESS, material())]:
        with pytest.raises(AccessDenied):
            authorize(employee(frozenset({Role.USER, Role.ADMIN})), action, resource)


def test_passed_review_with_blocking_findings_is_invalid():
    with pytest.raises(ValidationError):
        ReviewApproval(material_id=UUID(int=100), material_version=1,
                       verdict=ReviewVerdict.PASSED, blocking=True)


class Directory:
    def __init__(self, principal):
        self.current = principal

    def get_principal(self, user_id):
        return self.current if self.current and self.current.user_id == user_id else None


@pytest.mark.parametrize("change", ["removed", "inactive", "roles", "version", "organization"])
def test_authorization_reloads_membership_instead_of_trusting_stale_principal(change):
    original = employee()
    directory = Directory(original)
    service = AuthorizationService(directory)
    assert service.authorize(original, Action.READ, material()).resource_id == UUID(int=100)
    data = original.model_dump()
    updates = {"inactive": {"active": False}, "roles": {"roles": frozenset()},
               "version": {"authz_version": 2}, "organization": {"organization_id": UUID(int=901)}}
    directory.current = None if change == "removed" else Principal(**(data | updates[change]))
    with pytest.raises(AccessDenied):
        service.authorize(original, Action.READ, material())


def test_authorization_service_rejects_missing_or_unparsed_identity():
    service = AuthorizationService(Directory(employee()))
    for principal in [None, {"user_id": EMPLOYEE, "roles": ["admin"]}]:
        with pytest.raises(AccessDenied):
            service.authorize(principal, Action.READ, material())
