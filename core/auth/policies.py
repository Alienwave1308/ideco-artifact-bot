"""Deny-by-default policy, shared by every future channel adapter.

No role bypasses material ACL. Approved external source publication and
successful review of generated material are independent controls.
"""

from typing import Protocol
from uuid import UUID

from core.contracts import (
    Action, Lifecycle, MaterialKind, MaterialResource, OrganizationKind,
    Principal, ResourceScope, ReviewApproval, ReviewVerdict, Role, Visibility,
)
from core.errors import AccessDenied

_CONTENT_ACTIONS = frozenset({Action.READ, Action.DOWNLOAD, Action.USE_AS_SOURCE})
_MANAGEMENT_ROLES = {
    Action.MANAGE_ACCESS: Role.ADMIN,
    Action.MANAGE_BUDGET: Role.ADMIN,
    Action.APPROVE_AGENT_VERSION: Role.METHODOLOGY_OWNER,
}


def authorize(
    principal: Principal | None,
    action: Action,
    resource: MaterialResource | None = None,
    review: ReviewApproval | None = None,
) -> ResourceScope:
    """Evaluate a trusted, current server-side membership and resource snapshot.

    Channel services use AuthorizationService to refresh membership. Callers must
    not accept Principal, resource classification or review approval from users.
    """
    if principal is None or not principal.active or not principal.roles:
        raise AccessDenied("inactive_or_missing_membership")
    if not isinstance(action, Action):
        raise AccessDenied("unknown_action")

    if action in _CONTENT_ACTIONS:
        base_role = Role.PARTNER if principal.organization_kind is OrganizationKind.PARTNER else Role.USER
        if base_role not in principal.roles or resource is None:
            raise AccessDenied("content_capability_required")
        _authorize_material(principal, resource, review)
    else:
        if resource is not None:
            raise AccessDenied("unexpected_resource")
        if action is Action.GENERATE:
            role = Role.PARTNER if principal.organization_kind is OrganizationKind.PARTNER else Role.USER
        else:
            role = _MANAGEMENT_ROLES.get(action)
        if role is None or role not in principal.roles:
            raise AccessDenied("missing_capability")

    return ResourceScope(
        user_id=principal.user_id, organization_id=principal.organization_id,
        authz_version=principal.authz_version, action=action,
        resource_id=resource.id if resource else None,
        resource_version=resource.version if resource else None,
    )


def _authorize_material(
    principal: Principal, resource: MaterialResource, review: ReviewApproval | None,
) -> None:
    if resource.status is Lifecycle.ARCHIVED:
        raise AccessDenied("archived_resource")
    same_org = (principal.organization_id == resource.organization_id
                and principal.organization_kind is resource.organization_kind)
    visibility = resource.visibility
    allowed = (
        visibility is Visibility.APPROVED_EXTERNAL
        and resource.organization_kind is OrganizationKind.IDECO
        and resource.status is Lifecycle.APPROVED
    ) or (
        visibility is Visibility.INTERNAL_IDECO
        and same_org and principal.organization_kind is OrganizationKind.IDECO
    ) or (
        visibility is Visibility.PRIVATE_ORGANIZATION and same_org
    ) or (
        visibility is Visibility.PRIVATE_USER and same_org and principal.user_id == resource.owner_id
    )
    if not allowed:
        raise AccessDenied("material_acl")
    if principal.organization_kind is OrganizationKind.PARTNER and resource.kind is MaterialKind.GENERATED:
        if (review is None or review.material_id != resource.id
                or review.material_version != resource.version
                or review.verdict is not ReviewVerdict.PASSED or review.blocking):
            raise AccessDenied("matching_successful_review_required")


class PrincipalDirectory(Protocol):
    """Persistent identity adapter supplies current membership on every call."""

    def get_principal(self, user_id: UUID) -> Principal | None: ...


class AuthorizationService:
    def __init__(self, directory: PrincipalDirectory) -> None:
        self._directory = directory

    def authorize(
        self, principal: Principal, action: Action,
        resource: MaterialResource | None = None, review: ReviewApproval | None = None,
    ) -> ResourceScope:
        if not isinstance(principal, Principal):
            raise AccessDenied("missing_trusted_identity")
        current = self._directory.get_principal(principal.user_id)
        if current is None or current != principal:
            raise AccessDenied("membership_changed")
        return authorize(current, action, resource, review)
