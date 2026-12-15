"""Read-only catalogue planning and guarded staging import. Never infer identities."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
import json, sqlite3
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid5
from core.coordination import canonical, transaction, require_actor, event
from core.errors import AccessDenied


def digest_file(path, limit=100000000):
    digest = sha256()
    size = 0
    with Path(path).open("rb") as stream:
        while chunk := stream.read(65536):
            size += len(chunk)
            if size > limit:
                raise ValueError("Source exceeds migration limit")
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class Entry:
    kind: str
    legacy_id: int
    version: int
    title: str
    text: str
    file_data: bytes | None
    issues: tuple[str, ...] = ()

    @property
    def file_hash(self):
        return (
            sha256(self.file_data).hexdigest() if self.file_data is not None else None
        )

    @property
    def body_hash(self):
        return sha256(self.text.encode()).hexdigest()

    @property
    def digest(self):
        return sha256(
            canonical(
                {
                    "kind": self.kind,
                    "id": self.legacy_id,
                    "version": self.version,
                    "title": self.title,
                    "body_hash": self.body_hash,
                    "file_hash": self.file_hash,
                    "issues": self.issues,
                }
            ).encode()
        ).hexdigest()


@dataclass(frozen=True)
class Plan:
    dataset_id: UUID
    source_hash: str
    entries: tuple[Entry, ...]
    excluded_inactive: int

    @property
    def digest(self):
        return sha256(
            canonical(
                {
                    "dataset": str(self.dataset_id),
                    "source_hash": self.source_hash,
                    "entries": [e.digest for e in self.entries],
                    "excluded_inactive": self.excluded_inactive,
                }
            ).encode()
        ).hexdigest()

    def report(self):
        return {
            "dataset_id": str(self.dataset_id),
            "plan_hash": self.digest,
            "source_hash": self.source_hash,
            "entries": len(self.entries),
            "files": sum(e.file_data is not None for e in self.entries),
            "excluded_inactive": self.excluded_inactive,
            "issues": [
                {"kind": e.kind, "legacy_id": e.legacy_id, "codes": e.issues}
                for e in self.entries
                if e.issues
            ],
            "classification": "unclassified",
            "status": "draft",
            "legacy_channel_ids": "not_migrated",
        }


def build_plan(sqlite_path, files_root, dataset_id):
    source = Path(sqlite_path).resolve(strict=True)
    root = Path(files_root).resolve(strict=True)
    if not isinstance(dataset_id, UUID) or not root.is_dir():
        raise ValueError("Explicit source namespace and files root required")
    wal = Path(str(source) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Use a frozen SQLite backup without pending WAL")
    before = digest_file(source)
    conn = sqlite3.connect("file:" + quote(str(source)) + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    entries = []
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not {"artifacts", "knowledge_docs"} <= tables:
            raise ValueError("Unknown legacy schema")
        excluded = conn.execute(
            "SELECT count(*) FROM artifacts WHERE active<>1 OR active IS NULL"
        ).fetchone()[0]
        for kind, query in [
            (
                "artifact",
                "SELECT id,version,title,content,file_path FROM artifacts WHERE active=1 ORDER BY id LIMIT 1001",
            ),
            (
                "knowledge",
                "SELECT id,1 AS version,title,content,NULL AS file_path FROM knowledge_docs ORDER BY id LIMIT 1001",
            ),
        ]:
            for row in conn.execute(query):
                if len(entries) >= 1000:
                    raise ValueError("Split source into reviewed batches")
                text = row["content"] or ""
                title = row["title"]
                version = row["version"]
                issues = []
                data = None
                if (
                    not isinstance(title, str)
                    or not title.strip()
                    or len(title) > 300
                    or not isinstance(text, str)
                    or len(text) > 200000
                    or not isinstance(version, int)
                    or not 1 <= version <= 100000
                ):
                    raise ValueError("Invalid source metadata")
                if kind == "artifact":
                    raw = Path(row["file_path"])
                    candidate = raw if raw.is_absolute() else root / raw
                    try:
                        if ".." in raw.parts or any(
                            p.is_symlink()
                            for p in [candidate, *candidate.parents]
                            if p != root
                        ):
                            raise ValueError("Unsafe source path")
                        resolved = candidate.resolve(strict=True)
                        if (
                            not resolved.is_relative_to(root)
                            or not resolved.is_file()
                            or resolved.stat().st_size > 5000000
                        ):
                            raise ValueError("Unsafe source file")
                        with resolved.open("rb") as stream:
                            data = stream.read(5000001)
                        if len(data) > 5000000:
                            raise ValueError("Source grew")
                    except (ValueError, OSError):
                        issues.append("file_missing_or_outside_root")
                entries.append(
                    Entry(kind, row["id"], version, title, text, data, tuple(issues))
                )
                if sum(len(e.file_data or b"") for e in entries) > 50000000:
                    raise ValueError("Migration batch too large")
    finally:
        conn.close()
    if digest_file(source) != before:
        raise ValueError("Source changed during planning")
    return Plan(dataset_id, before, tuple(entries), excluded)


def apply_plan(operator, actor, plan, expected_hash):
    if (
        not isinstance(plan, Plan)
        or plan.digest != expected_hash
        or any(e.issues for e in plan.entries)
    ):
        raise ValueError("Reviewed complete plan required")
    inserted = skipped = 0
    from psycopg import Connection
    from psycopg.pq import TransactionStatus

    if (
        not isinstance(operator, Connection)
        or operator.info.transaction_status != TransactionStatus.IDLE
    ):
        raise ValueError(
            "Separate idle operator connection required; runtime credentials cannot import sources"
        )
    with operator.transaction():
        conn = operator
        privileged = conn.execute(
            "SELECT rolsuper OR rolbypassrls AS allowed FROM pg_roles WHERE rolname=current_user"
        ).fetchone()["allowed"]
        if not privileged:
            raise ValueError("Separate migration operator role required")
        require_actor(conn, actor, admin=True)
        name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
        if not name.startswith(("ideco_test_", "ideco_demo_", "ideco_staging_")):
            raise ValueError("Import only supports isolated staging databases")
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            ("legacy:" + str(plan.dataset_id),),
        )
        for entry in plan.entries:
            ident = uuid5(plan.dataset_id, f"{entry.kind}:{entry.legacy_id}")
            old = conn.execute(
                "SELECT l.entry_hash,m.owner_id,m.organization_id FROM ideco.legacy_imports l JOIN ideco.materials m ON m.id=l.material_id WHERE l.dataset_id=%s AND l.kind=%s AND l.legacy_id=%s",
                (plan.dataset_id, entry.kind, entry.legacy_id),
            ).fetchone()
            if old:
                if (old["owner_id"], old["organization_id"]) != (
                    actor.user_id,
                    actor.organization_id,
                ):
                    raise AccessDenied()
                if old["entry_hash"] != entry.digest:
                    raise ValueError(
                        "Existing imported entry differs; explicit version migration required"
                    )
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO ideco.materials(id,organization_id,organization_kind,owner_id,visibility,status,kind,current_version) VALUES(%s,%s,%s,%s,'unclassified','draft','source',%s)",
                (
                    ident,
                    actor.organization_id,
                    actor.organization_kind.value,
                    actor.user_id,
                    entry.version,
                ),
            )
            conn.execute(
                "INSERT INTO ideco.source_versions(material_id,version,title,content_sha256) VALUES(%s,%s,%s,%s)",
                (ident, entry.version, entry.title, entry.body_hash),
            )
            conn.execute(
                "INSERT INTO ideco.document_contents(material_id,version,content) VALUES(%s,%s,%s)",
                (ident, entry.version, entry.text),
            )
            conn.execute(
                "INSERT INTO ideco.legacy_imports(dataset_id,kind,legacy_id,material_id,entry_hash,file_hash,file_data) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (
                    plan.dataset_id,
                    entry.kind,
                    entry.legacy_id,
                    ident,
                    entry.digest,
                    entry.file_hash,
                    entry.file_data,
                ),
            )
            inserted += 1
        event(
            conn,
            plan.dataset_id,
            "legacy_staging_imported",
            f"legacy:{plan.digest}",
            {"plan_hash": plan.digest, "inserted": inserted},
        )
    return {"inserted": inserted, "skipped": skipped, "plan_hash": plan.digest}


def main():
    parser = argparse.ArgumentParser(
        description="Read-only dry-run only; never writes SQLite or PostgreSQL."
    )
    parser.add_argument("--sqlite", type=Path, required=True)
    parser.add_argument("--files-root", type=Path, required=True)
    parser.add_argument("--dataset-id", type=UUID, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    plan = build_plan(args.sqlite, args.files_root, args.dataset_id)
    args.output.write_text(
        json.dumps(plan.report(), ensure_ascii=False, indent=2) + "\n"
    )
    return int(any(e.issues for e in plan.entries))


if __name__ == "__main__":
    raise SystemExit(main())
