"""Exercise the access service with a synthetic, stateful repository boundary."""

from hashlib import sha256
from uuid import UUID

import pytest

from core.auth.policies import AuthorizationService
from core.contracts import (
    Lifecycle, MaterialResource, OrganizationKind, Principal, Role,
    SourceDocument, SourceMetadata, Visibility,
)
from core.errors import AccessDenied
from core.knowledge.service import ScopedKnowledgeService


def identity():
    return Principal(user_id=UUID(int=20), organization_id=UUID(int=2),
                     organization_kind=OrganizationKind.PARTNER,
                     roles=frozenset({Role.PARTNER}), authz_version=1)


def document(doc_id, title, *, org=1, org_kind=OrganizationKind.IDECO,
             visibility=Visibility.APPROVED_EXTERNAL):
    content = f"Synthetic body of {title}"
    return SourceDocument(
        resource=MaterialResource(id=UUID(int=doc_id), organization_id=UUID(int=org),
                                  organization_kind=org_kind, owner_id=UUID(int=20),
                                  visibility=visibility, status=Lifecycle.APPROVED),
        title=title, content=content, content_sha256=sha256(content.encode()).hexdigest(),
    )


class Repository:
    def __init__(self):
        self.docs = {
            d.resource.id: d for d in [
                document(100, "Approved NGFW"),
                document(101, "Internal NGFW", visibility=Visibility.INTERNAL_IDECO),
                document(102, "Partner B NGFW", org=3, org_kind=OrganizationKind.PARTNER,
                         visibility=Visibility.PRIVATE_ORGANIZATION),
                document(103, "Partner A NGFW", org=2, org_kind=OrganizationKind.PARTNER,
                         visibility=Visibility.PRIVATE_ORGANIZATION),
            ]
        }
        self.loads = []
        self.on_load = None

    def iter_metadata(self, principal):
        return [SourceMetadata(**d.model_dump(exclude={"content"})) for d in self.docs.values()]

    def get_metadata(self, document_id):
        d = self.docs.get(document_id)
        return SourceMetadata(**d.model_dump(exclude={"content"})) if d else None

    def load_document(self, scope):
        self.loads.append(scope.resource_id)
        if self.on_load:
            return self.on_load(scope)
        return self.docs.get(scope.resource_id)


class Directory:
    def __init__(self):
        self.current = identity()

    def get_principal(self, user_id):
        return self.current


@pytest.fixture
def system():
    repository, directory = Repository(), Directory()
    return repository, directory, ScopedKnowledgeService(repository, AuthorizationService(directory))


def test_search_never_returns_internal_or_foreign_titles(system):
    repository, _, service = system
    result = service.search(identity(), "ngfw")
    assert [row.title for row in result] == ["Approved NGFW", "Partner A NGFW"]
    assert repository.loads == []


@pytest.mark.parametrize("doc_id", [101, 102, 999])
def test_direct_id_denies_unauthorized_and_missing_sources_before_reading_body(system, doc_id):
    repository, _, service = system
    with pytest.raises(AccessDenied):
        service.get(identity(), UUID(int=doc_id))
    assert repository.loads == []


def test_one_forbidden_source_prevents_partial_batch_loading(system):
    repository, _, service = system
    with pytest.raises(AccessDenied):
        service.get_many(identity(), (UUID(int=100), UUID(int=101)))
    assert repository.loads == []


def test_authorized_content_is_loaded_with_bound_scope(system):
    repository, _, service = system
    docs = service.get_many(identity(), (UUID(int=100), UUID(int=103), UUID(int=100)))
    assert [d.content for d in docs] == ["Synthetic body of Approved NGFW", "Synthetic body of Partner A NGFW"]
    assert repository.loads == [UUID(int=100), UUID(int=103)]


def test_revocation_during_content_load_prevents_delivery(system):
    repository, directory, service = system

    def revoke(scope):
        directory.current = None
        return repository.docs[scope.resource_id]

    repository.on_load = revoke
    with pytest.raises(AccessDenied):
        service.get(identity(), UUID(int=100))


def test_reclassified_document_between_index_and_body_is_not_delivered(system):
    repository, _, service = system

    def reclassify(scope):
        doc = repository.docs[scope.resource_id]
        resource = MaterialResource(**(doc.resource.model_dump() | {"visibility": Visibility.INTERNAL_IDECO}))
        return SourceDocument(**(doc.model_dump() | {"resource": resource}))

    repository.on_load = reclassify
    with pytest.raises(AccessDenied):
        service.get(identity(), UUID(int=100))


def test_content_hash_mismatch_is_not_delivered(system):
    repository, _, service = system

    def tamper(scope):
        doc = repository.docs[scope.resource_id]
        return SourceDocument(**(doc.model_dump() | {"content": "Changed body"}))

    repository.on_load = tamper
    with pytest.raises(AccessDenied):
        service.get(identity(), UUID(int=100))


def test_cached_body_cannot_bypass_reclassification_in_storage(system):
    repository, _, service = system

    def cached_after_revoke(scope):
        cached = repository.docs[scope.resource_id]
        resource = MaterialResource(**(cached.resource.model_dump() | {"visibility": Visibility.INTERNAL_IDECO}))
        repository.docs[scope.resource_id] = SourceDocument(**(cached.model_dump() | {"resource": resource}))
        return cached

    repository.on_load = cached_after_revoke
    with pytest.raises(AccessDenied):
        service.get(identity(), UUID(int=100))


def test_earlier_document_is_rechecked_before_batch_release(system):
    repository, _, service = system

    def change_first_when_loading_second(scope):
        if scope.resource_id == UUID(int=103):
            old = repository.docs[UUID(int=100)]
            resource = MaterialResource(**(old.resource.model_dump() | {"visibility": Visibility.INTERNAL_IDECO}))
            repository.docs[UUID(int=100)] = SourceDocument(**(old.model_dump() | {"resource": resource}))
        return repository.docs[scope.resource_id]

    repository.on_load = change_first_when_loading_second
    with pytest.raises(AccessDenied):
        service.get_many(identity(), (UUID(int=100), UUID(int=103)))


def test_unauthenticated_or_revoked_search_does_not_return_cached_metadata(system):
    _, directory, service = system
    service.search(identity(), "NGFW")
    directory.current = None
    with pytest.raises(AccessDenied):
        service.search(identity(), "NGFW")


def test_search_revalidates_classification_before_releasing_titles(system):
    repository, _, service = system

    def stale_metadata(principal):
        old = repository.docs[UUID(int=100)]
        yield SourceMetadata(**old.model_dump(exclude={"content"}))
        resource = MaterialResource(**(old.resource.model_dump() | {"visibility": Visibility.INTERNAL_IDECO}))
        repository.docs[UUID(int=100)] = SourceDocument(**(old.model_dump() | {"resource": resource}))

    repository.iter_metadata = stale_metadata
    with pytest.raises(AccessDenied):
        service.search(identity(), "NGFW")
