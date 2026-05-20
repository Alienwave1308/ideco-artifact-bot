import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import config


@dataclass
class Artifact:
    id: int
    type: str
    vendor: Optional[str]
    title: str
    description: Optional[str]
    tags: str
    file_path: str
    file_id: Optional[str]
    version: int
    uploaded_by: int
    uploaded_at: str
    active: int
    content: Optional[str] = None


@dataclass
class KnowledgeDoc:
    id: int
    title: str
    content: str
    source_url: str
    updated_at: str


def init_db() -> None:
    with _conn() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                first_seen TEXT DEFAULT (datetime('now'))
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS artifacts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                type        TEXT NOT NULL,
                vendor      TEXT,
                title       TEXT NOT NULL,
                description TEXT,
                tags        TEXT DEFAULT '',
                file_path   TEXT NOT NULL,
                file_id     TEXT,
                version     INTEGER DEFAULT 1,
                uploaded_by INTEGER NOT NULL,
                uploaded_at TEXT DEFAULT (datetime('now')),
                active      INTEGER DEFAULT 1,
                content     TEXT
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_docs (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                title      TEXT NOT NULL,
                content    TEXT NOT NULL,
                source_url TEXT DEFAULT '',
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        # migrate: add content column if upgrading from older schema
        try:
            con.execute("ALTER TABLE artifacts ADD COLUMN content TEXT")
        except Exception:
            pass


@contextmanager
def _conn():
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def add_artifact(
    type_: str,
    vendor: str,
    title: str,
    description: str,
    tags: str,
    file_path: str,
    uploaded_by: int,
) -> int:
    with _conn() as con:
        cur = con.execute(
            """INSERT INTO artifacts (type, vendor, title, description, tags, file_path, uploaded_by)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (type_, vendor or "", title, description or "", tags or "", file_path, uploaded_by),
        )
        return cur.lastrowid


def replace_artifact(artifact_id: int, file_path: str, file_id: Optional[str] = None) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE artifacts SET file_path=?, file_id=?, version=version+1 WHERE id=?",
            (file_path, file_id, artifact_id),
        )


def set_file_id(artifact_id: int, file_id: str) -> None:
    with _conn() as con:
        con.execute("UPDATE artifacts SET file_id=? WHERE id=?", (file_id, artifact_id))


def delete_artifact(artifact_id: int) -> None:
    with _conn() as con:
        con.execute("UPDATE artifacts SET active=0 WHERE id=?", (artifact_id,))


def retag_artifact(artifact_id: int, vendor: str, tags: str, description: str) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE artifacts SET vendor=?, tags=?, description=? WHERE id=?",
            (vendor, tags, description, artifact_id),
        )


def get_artifact(artifact_id: int) -> Optional[Artifact]:
    with _conn() as con:
        row = con.execute("SELECT * FROM artifacts WHERE id=? AND active=1", (artifact_id,)).fetchone()
    return Artifact(**dict(row)) if row else None


def list_artifacts() -> list[Artifact]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM artifacts WHERE active=1 ORDER BY type, vendor, title"
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def is_new_user(user_id: int) -> bool:
    """Возвращает True если пользователь первый раз. Сохраняет запись."""
    with _conn() as con:
        exists = con.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not exists:
            con.execute("INSERT INTO users (user_id) VALUES (?)", (user_id,))
            return True
    return False


def list_by_type(type_: str) -> list[Artifact]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM artifacts WHERE active=1 AND type=? ORDER BY vendor, title",
            (type_,),
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def list_by_type_vendor(type_: str, vendor: str) -> list[Artifact]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM artifacts WHERE active=1 AND type=? AND vendor=? ORDER BY title",
            (type_, vendor),
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def list_vendors(type_: str) -> list[str]:
    with _conn() as con:
        rows = con.execute(
            "SELECT DISTINCT vendor FROM artifacts WHERE active=1 AND type=? AND vendor!='' ORDER BY vendor",
            (type_,),
        ).fetchall()
    return [r[0] for r in rows]


def search_artifacts(query: str) -> list[Artifact]:
    q = f"%{query.lower()}%"
    with _conn() as con:
        rows = con.execute(
            """SELECT * FROM artifacts WHERE active=1 AND (
                lower(title) LIKE ? OR lower(type) LIKE ? OR
                lower(vendor) LIKE ? OR lower(tags) LIKE ? OR
                lower(description) LIKE ?
            ) ORDER BY type, vendor, title""",
            (q, q, q, q, q),
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def set_artifact_content(artifact_id: int, content: str) -> None:
    with _conn() as con:
        con.execute("UPDATE artifacts SET content=? WHERE id=?", (content, artifact_id))


def upsert_knowledge_doc(title: str, content: str, source_url: str) -> int:
    with _conn() as con:
        row = con.execute("SELECT id FROM knowledge_docs WHERE source_url=?", (source_url,)).fetchone()
        if row:
            con.execute(
                "UPDATE knowledge_docs SET title=?, content=?, updated_at=datetime('now') WHERE id=?",
                (title, content, row["id"]),
            )
            return row["id"]
        cur = con.execute(
            "INSERT INTO knowledge_docs (title, content, source_url) VALUES (?, ?, ?)",
            (title, content, source_url),
        )
        return cur.lastrowid


def search_knowledge(query: str) -> list[KnowledgeDoc]:
    q = f"%{query.lower()}%"
    with _conn() as con:
        rows = con.execute(
            """SELECT * FROM knowledge_docs WHERE
               lower(title) LIKE ? OR lower(content) LIKE ?
               ORDER BY title LIMIT 5""",
            (q, q),
        ).fetchall()
    return [KnowledgeDoc(**dict(r)) for r in rows]


def list_artifacts_without_content() -> list[Artifact]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM artifacts WHERE active=1 AND (content IS NULL OR content='')"
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def get_all_artifacts_index() -> list[Artifact]:
    """All active artifacts — metadata only (no content) for building index."""
    with _conn() as con:
        rows = con.execute(
            "SELECT id, type, vendor, title, description, tags, file_path, file_id, "
            "version, uploaded_by, uploaded_at, active FROM artifacts WHERE active=1 "
            "ORDER BY type, vendor, title"
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def get_artifacts_by_ids(ids: list[int]) -> list[Artifact]:
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    with _conn() as con:
        rows = con.execute(
            f"SELECT * FROM artifacts WHERE id IN ({placeholders}) AND active=1", ids
        ).fetchall()
    return [Artifact(**dict(r)) for r in rows]


def get_all_knowledge_index() -> list[KnowledgeDoc]:
    """All knowledge docs — no content, for building index."""
    with _conn() as con:
        rows = con.execute(
            "SELECT id, title, '' as content, source_url, updated_at FROM knowledge_docs ORDER BY id"
        ).fetchall()
    return [KnowledgeDoc(**dict(r)) for r in rows]


def get_knowledge_by_ids(ids: list[int]) -> list[KnowledgeDoc]:
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    with _conn() as con:
        rows = con.execute(
            f"SELECT * FROM knowledge_docs WHERE id IN ({placeholders})", ids
        ).fetchall()
    return [KnowledgeDoc(**dict(r)) for r in rows]
