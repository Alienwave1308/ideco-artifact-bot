from uuid import UUID

from core.contracts import (
    Action,
    Lifecycle,
    MaterialKind,
    MaterialResource,
    OrganizationKind,
    Principal,
    ResourceScope,
    ReviewApproval,
    ReviewVerdict,
    Role,
    SourceDocument,
    SourceMetadata,
    Visibility,
)
from core.errors import AccessDenied
from db.postgres import Database


class PostgresPrincipalDirectory:
    def __init__(self, database: Database, organization_id: UUID) -> None:
        self._database, self._organization_id = database, organization_id

    def get_principal(self, user_id: UUID) -> Principal | None:
        with self._database.identity_session(
            user_id, self._organization_id
        ) as connection:
            row = connection.execute(
                """SELECT m.user_id,m.organization_id,o.kind,m.roles,m.authz_version,
                (m.active AND u.active AND o.active) AS active FROM ideco.memberships m
                JOIN ideco.users u ON u.id=m.user_id JOIN ideco.organizations o ON o.id=m.organization_id
                WHERE m.user_id=%s AND m.organization_id=%s""",
                (user_id, self._organization_id),
            ).fetchone()
        if row is None:
            return None
        return Principal(
            user_id=row["user_id"],
            organization_id=row["organization_id"],
            organization_kind=OrganizationKind(row["kind"]),
            roles=frozenset(Role(r) for r in row["roles"]),
            authz_version=row["authz_version"],
            active=row["active"],
        )


_METADATA_QUERY = """SELECT m.id,m.organization_id,m.organization_kind,m.owner_id,m.kind,m.visibility,m.status,
    m.current_version,m.review_version,m.review_verdict,m.review_blocking,v.title,v.content_sha256
    FROM ideco.materials m JOIN ideco.source_versions v ON v.material_id=m.id AND v.version=m.current_version"""


def _metadata(row) -> SourceMetadata:
    resource = MaterialResource(
        id=row["id"],
        organization_id=row["organization_id"],
        organization_kind=OrganizationKind(row["organization_kind"]),
        owner_id=row["owner_id"],
        version=row["current_version"],
        kind=MaterialKind(row["kind"]),
        visibility=Visibility(row["visibility"]),
        status=Lifecycle(row["status"]),
    )
    review = (
        None
        if row["review_version"] is None
        else ReviewApproval(
            material_id=resource.id,
            material_version=row["review_version"],
            verdict=ReviewVerdict(row["review_verdict"]),
            blocking=row["review_blocking"],
        )
    )
    return SourceMetadata(
        resource=resource,
        title=row["title"],
        content_sha256=row["content_sha256"],
        review=review,
    )


class PostgresKnowledgeRepository:
    """Bound to a trusted principal; every operation uses a new scoped transaction."""

    def __init__(
        self,
        database: Database,
        principal: Principal,
        *,
        max_document_chars: int = 200000
    ) -> None:
        self._database, self._principal = database, principal
        self._max_document_chars = max_document_chars

    def iter_metadata(self, principal: Principal) -> list[SourceMetadata]:
        if principal != self._principal:
            raise AccessDenied("repository_principal_mismatch")
        with self._database.session(principal) as connection:
            return [
                _metadata(r)
                for r in connection.execute(
                    _METADATA_QUERY + " ORDER BY m.id"
                ).fetchall()
            ]

    def get_metadata(self, document_id: UUID) -> SourceMetadata | None:
        with self._database.session(self._principal) as connection:
            row = connection.execute(
                _METADATA_QUERY + " WHERE m.id=%s", (document_id,)
            ).fetchone()
        return _metadata(row) if row else None

    def load_document(self, scope: ResourceScope) -> SourceDocument | None:
        if (
            scope.user_id != self._principal.user_id
            or scope.organization_id != self._principal.organization_id
            or scope.authz_version != self._principal.authz_version
            or scope.action is not Action.USE_AS_SOURCE
            or scope.resource_id is None
            or scope.resource_version is None
        ):
            raise AccessDenied("repository_scope_mismatch")
        with self._database.session(self._principal) as connection:
            row = connection.execute(
                _METADATA_QUERY + " WHERE m.id=%s AND m.current_version=%s",
                (scope.resource_id, scope.resource_version),
            ).fetchone()
            if row is None:
                return None
            content = connection.execute(
                "SELECT CASE WHEN length(content)<=%s THEN content END AS content FROM ideco.document_contents WHERE material_id=%s AND version=%s",
                (self._max_document_chars, scope.resource_id, scope.resource_version),
            ).fetchone()
            if content is None or content["content"] is None:
                return None
            return SourceDocument(
                **_metadata(row).model_dump(), content=content["content"]
            )
