"""Private persistent synthetic Jira for local acceptance, never a live adapter."""

from contextlib import contextmanager, closing
from hashlib import sha256
from pathlib import Path
import os
import sqlite3

from integrations.jira.contracts import IssueSnapshot, ReviewEvent


def private_directory(path, marker_name, marker_value):
    root = Path(path).absolute()
    if any(p.is_symlink() for p in (root, *root.parents)):
        # macOS /tmp itself is a symlink; callers use /private/tmp explicitly.
        raise ValueError("Explicit non-symlink state directory required")
    if root.exists():
        marker = root / marker_name
        if any(root.iterdir()) and (not marker.is_file() or marker.is_symlink() or marker.read_text() != marker_value):
            raise ValueError("Directory is not owned by this synthetic service")
        if root.stat().st_uid != os.getuid():
            raise ValueError("State directory owner mismatch")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    root.chmod(0o700)
    marker = root / marker_name
    # A validated marker is immutable. Rewriting it briefly truncates the file
    # and makes another worker reject the otherwise valid directory.
    if not marker.exists():
        marker.write_text(marker_value)
    marker.chmod(0o600)
    return root


class PersistentJira:
    synthetic = True

    def __init__(self, root):
        self.root = private_directory(root, ".synthetic-jira-v1", "synthetic-jira-v1")
        self.path = self.root / "remote.sqlite"
        if self.path.is_symlink():
            raise ValueError("Invalid synthetic remote database")
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS issues(id TEXT PRIMARY KEY, correlation TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL, snapshot TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS files(issue_id TEXT NOT NULL REFERENCES issues(id),id TEXT NOT NULL,data BLOB NOT NULL,PRIMARY KEY(issue_id,id))")

    @contextmanager
    def _db(self):
        if self.path.is_symlink() or self.path.stat().st_uid != os.getuid():
            raise ValueError("Invalid synthetic database ownership")
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            with db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
                yield db

    @staticmethod
    def _file(db, issue, ident, data):
        if not isinstance(data, bytes) or len(data) > 20000000:
            raise ValueError("Bounded synthetic attachment required")
        old = db.execute("SELECT data FROM files WHERE issue_id=? AND id=?", (issue, ident)).fetchone()
        if old:
            if old[0] != data:
                raise ValueError("Attachment is immutable")
            return
        used = db.execute("SELECT coalesce(sum(length(data)),0) FROM files").fetchone()[0]
        if used+len(data) > 128000000:
            raise ValueError("Synthetic remote storage quota reached")
        db.execute("INSERT INTO files VALUES(?,?,?)", (issue, ident, data))

    def submit(self, request, policy, data, pdf):
        if len(data) > 10000000:
            raise ValueError("Bounded Office input required")
        pdf_hash = sha256(pdf).hexdigest() if pdf is not None else None
        if (request.artifact_hash, request.pdf_hash) != (sha256(data).hexdigest(), pdf_hash):
            raise ValueError("Submission bytes mismatch")
        fingerprint = sha256((request.model_dump_json()+policy.digest).encode()).hexdigest()
        with self._db() as db:
            old = db.execute("SELECT id,fingerprint FROM issues WHERE correlation=?", (str(request.correlation_id),)).fetchone()
            if old:
                if old[1] != fingerprint:
                    raise ValueError("Conflicting idempotent submission")
                return old[0]
            count = db.execute("SELECT count(*) FROM issues").fetchone()[0]
            if count >= 1000:
                raise ValueError("Synthetic issue limit reached")
            issue = f"{policy.project_key}-{count+1}"
            snapshot = IssueSnapshot(issue_id=issue, project_key=policy.project_key,
                                     label=policy.label, request=request, status_id="open")
            db.execute("INSERT INTO issues VALUES(?,?,?,?)", (issue, str(request.correlation_id), fingerprint, snapshot.model_dump_json()))
            self._file(db, issue, "submitted", data)
            if pdf is not None:
                self._file(db, issue, "submitted-pdf", pdf)
            return issue

    @staticmethod
    def _snapshot(db, issue):
        row = db.execute("SELECT snapshot FROM issues WHERE id=?", (issue,)).fetchone()
        if row is None:
            raise ValueError("Synthetic issue not found")
        return IssueSnapshot.model_validate_json(row[0])

    def snapshot(self, issue):
        with self._db() as db:
            return self._snapshot(db, issue)

    def append(self, issue, item):
        item = ReviewEvent.model_validate_json(item.model_dump_json())
        with self._db() as db:
            old = self._snapshot(db, issue)
            same = next((e for e in old.events if e.id == item.id), None)
            if same:
                if same != item:
                    raise ValueError("Synthetic event is immutable")
                return
            if item.sequence != len(old.events)+1:
                raise ValueError("Contiguous event sequence required")
            updated = old.model_copy(update={"events": old.events+(item,)})
            db.execute("UPDATE issues SET snapshot=? WHERE id=?", (updated.model_dump_json(), issue))

    def set_status(self, issue, status):
        with self._db() as db:
            updated = self._snapshot(db, issue).model_copy(update={"status_id": status})
            db.execute("UPDATE issues SET snapshot=? WHERE id=?", (updated.model_dump_json(), issue))

    def put_attachment(self, issue, ident, data):
        with self._db() as db:
            self._file(db, issue, ident, data)

    def attachment(self, issue, ident):
        with self._db() as db:
            row = db.execute("SELECT data FROM files WHERE issue_id=? AND id=?", (issue, ident)).fetchone()
            if row is None:
                raise ValueError("Synthetic attachment not found")
            return row[0]

    def result_attachments(self, issue):
        self.put_attachment(issue, "result-final", self.attachment(issue, "submitted"))
        snapshot = self.snapshot(issue)
        pdf_id = None
        if snapshot.request.pdf_hash:
            pdf_id = "result-final-pdf"
            self.put_attachment(issue, pdf_id, self.attachment(issue, "submitted-pdf"))
        return "result-final", pdf_id
