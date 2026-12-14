from collections.abc import Iterable
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from core.auth.policies import AuthorizationService
from core.contracts import Action, Principal, ResourceScope, SourceDocument, SourceMetadata
from core.errors import AccessDenied


class KnowledgeRepository(Protocol):
    """Storage boundary, not a public API.

    A production adapter must additionally enforce scope in SQL/RLS. Legacy
    catalog rows without classification must never be treated as external.
    The PostgreSQL adapter in db.repositories additionally enforces SQL/RLS.
    """

    def iter_metadata(self, principal: Principal) -> Iterable[SourceMetadata]: ...
    def get_metadata(self, document_id: UUID) -> SourceMetadata | None: ...
    def load_document(self, scope: ResourceScope) -> SourceDocument | None: ...


class ScopedKnowledgeService:
    def __init__(self, repository: KnowledgeRepository, authorization: AuthorizationService) -> None:
        self._repository = repository
        self._authorization = authorization

    def search(self, principal: Principal, query: str) -> list[SourceMetadata]:
        # GENERATE is the baseline content-service capability, checked before
        # asking storage for metadata and again before releasing the response.
        self._authorization.authorize(principal, Action.GENERATE)
        result = []
        for metadata in self._repository.iter_metadata(principal):
            try:
                self._authorize(principal, metadata)
            except AccessDenied:
                continue
            if query.casefold() in metadata.title.casefold():
                result.append(metadata)
        self._authorization.authorize(principal, Action.GENERATE)
        for metadata in result:
            self._validate_current(principal, metadata)
        return sorted(result, key=lambda row: row.title.casefold())

    def get(self, principal: Principal, document_id: UUID) -> SourceDocument:
        return self.get_many(principal, (document_id,))[0]

    def get_many(self, principal: Principal, document_ids: Iterable[UUID]) -> list[SourceDocument]:
        self._authorization.authorize(principal, Action.GENERATE)
        selected = []
        # Authorize the complete batch before loading a single document body.
        for document_id in dict.fromkeys(document_ids):
            metadata = self._repository.get_metadata(document_id)
            if metadata is None or metadata.resource.id != document_id:
                raise AccessDenied("source_not_available")
            selected.append((metadata, self._authorize(principal, metadata)))
        result = []
        for metadata, scope in selected:
            document = self._repository.load_document(scope)
            if document is None:
                raise AccessDenied("source_not_available")
            actual_metadata = SourceMetadata(**document.model_dump(exclude={"content"}))
            if (actual_metadata != metadata
                    or sha256(document.content.encode("utf-8")).hexdigest() != metadata.content_sha256):
                raise AccessDenied("source_version_changed")
            # A revoke or reclassification during I/O must prevent delivery.
            self._authorize(principal, actual_metadata)
            result.append(document)
        self._authorization.authorize(principal, Action.GENERATE)
        # Re-read classification at release time, including earlier members of a
        # batch. A cached body must not bypass a newly restricted storage row.
        for document in result:
            expected = SourceMetadata(**document.model_dump(exclude={"content"}))
            self._validate_current(principal, expected)
        return result

    def _validate_current(self, principal: Principal, expected: SourceMetadata) -> None:
        current = self._repository.get_metadata(expected.resource.id)
        if current != expected:
            raise AccessDenied("source_version_changed")
        self._authorize(principal, current)

    def _authorize(self, principal: Principal, metadata: SourceMetadata) -> ResourceScope:
        return self._authorization.authorize(
            principal, Action.USE_AS_SOURCE, metadata.resource, metadata.review,
        )
