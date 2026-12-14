"""Characterize the real SQLite catalogue before extracting its services."""

import sqlite3
from contextlib import closing


def add(catalog, *, title="NGFW overview", vendor="Ideco", type_="presentation"):
    return catalog.add_artifact(type_, vendor, title, "Product overview", "ngfw", "/synthetic.pptx", 1)


def test_search_matches_title_vendor_tags_and_description(catalog):
    artifact_id = add(catalog)
    for query in ["overview", "IDECO", "ngfw", "Product"]:
        assert [a.id for a in catalog.search_artifacts(query)] == [artifact_id]


def test_search_treats_sql_as_data(catalog):
    add(catalog)
    assert catalog.search_artifacts("' OR 1=1 --") == []
    assert len(catalog.list_artifacts()) == 1


def test_replace_changes_file_and_increments_version(catalog):
    artifact_id = add(catalog)
    catalog.set_file_id(artifact_id, "old-cache")
    catalog.replace_artifact(artifact_id, "/new.pptx", "new-cache")
    artifact = catalog.get_artifact(artifact_id)
    assert (artifact.file_path, artifact.file_id, artifact.version) == ("/new.pptx", "new-cache", 2)


def test_soft_deleted_material_is_absent_from_all_read_paths(catalog):
    active = add(catalog, title="Active")
    deleted = add(catalog, title="Deleted", vendor="Other")
    catalog.delete_artifact(deleted)
    assert catalog.get_artifact(deleted) is None
    assert catalog.search_artifacts("Deleted") == []
    assert [a.id for a in catalog.list_artifacts()] == [active]
    assert [a.id for a in catalog.list_by_type("presentation")] == [active]
    assert catalog.list_by_type_vendor("presentation", "Other") == []
    assert catalog.list_vendors("presentation") == ["Ideco"]
    assert [a.id for a in catalog.get_artifacts_by_ids([active, deleted])] == [active]
    assert [a.id for a in catalog.get_all_artifacts_index()] == [active]


def test_metadata_index_does_not_load_document_body(catalog):
    artifact_id = add(catalog)
    catalog.set_artifact_content(artifact_id, "synthetic long body")
    assert catalog.get_all_artifacts_index()[0].content is None
    assert catalog.get_artifacts_by_ids([artifact_id])[0].content == "synthetic long body"


def test_knowledge_upsert_preserves_id_by_source(catalog):
    doc_id = catalog.upsert_knowledge_doc("Old", "Before", "https://example.test/doc")
    assert catalog.upsert_knowledge_doc("New", "After", "https://example.test/doc") == doc_id
    assert [(d.title, d.content) for d in catalog.get_knowledge_by_ids([doc_id])] == [("New", "After")]
    assert catalog.get_all_knowledge_index()[0].content == ""
    assert [d.id for d in catalog.search_knowledge("After")] == [doc_id]


def test_first_seen_is_recorded_once(catalog):
    assert catalog.is_new_user(123) is True
    assert catalog.is_new_user(123) is False


def test_initialization_upgrades_catalog_without_content_column(catalog):
    import config

    with closing(sqlite3.connect(config.DB_PATH)) as con:
        con.execute("ALTER TABLE artifacts DROP COLUMN content")
        con.commit()
    catalog.init_db()
    artifact_id = add(catalog)
    catalog.set_artifact_content(artifact_id, "Migrated")
    assert catalog.get_artifact(artifact_id).content == "Migrated"


def test_empty_id_queries_return_no_materials(catalog):
    add(catalog)
    assert catalog.get_artifacts_by_ids([]) == []
    assert catalog.get_knowledge_by_ids([]) == []
