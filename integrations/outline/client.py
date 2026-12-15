"""Bounded read-only Outline RPC client. Credentials are explicit, never loaded here."""

from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4
import json
import httpx
from psycopg.types.json import Jsonb
from core.coordination import canonical, transaction, require_actor
from core.pipeline.guards import screen, UnsafeInput


class OutlineUnavailable(RuntimeError):
    pass


def client(origin, token, *, transport=None):
    url = urlsplit(origin)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
        or url.username
        or url.password
        or url.port not in {None, 443}
    ):
        raise ValueError("Approved HTTPS origin required")
    if not isinstance(token, str) or not token.strip() or "\n" in token:
        raise ValueError("Explicit credential required")
    return httpx.AsyncClient(
        base_url=origin.rstrip("/"),
        headers={"Authorization": "Bearer " + token},
        follow_redirects=False,
        trust_env=False,
        timeout=15,
        transport=transport,
    )


@dataclass(frozen=True)
class Document:
    id: str
    collection_id: str
    remote_version: str
    title: str
    text: str
    state: str

    @property
    def digest(self):
        return sha256(canonical(self.__dict__).encode()).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    namespace: str
    collections: tuple[str, ...]
    documents: tuple[Document, ...]
    complete: bool

    @property
    def digest(self):
        return sha256(
            canonical(
                {
                    "namespace": self.namespace,
                    "collections": self.collections,
                    "documents": [d.digest for d in self.documents],
                    "complete": self.complete,
                }
            ).encode()
        ).hexdigest()

    def changes(self, previous):
        if (
            not self.complete
            or not previous.complete
            or (self.namespace, self.collections)
            != (previous.namespace, previous.collections)
        ):
            raise ValueError("Comparable complete snapshots required")
        old = {d.id: d for d in previous.documents}
        new = {d.id: d for d in self.documents}
        return {
            "changed": [
                d.id
                for d in self.documents
                if d.id not in old or d.digest != old[d.id].digest
            ],
            "revocation_candidates": sorted(
                (set(old) - set(new))
                | {d.id for d in self.documents if d.state != "available"}
            ),
            "requires_operator_review": True,
        }


class Outline:
    def __init__(self, http, namespace, collections):
        if (
            not namespace
            or len(namespace) > 100
            or not collections
            or len(collections) > 20
        ):
            raise ValueError("Explicit bounded source scope required")
        for ident in collections:
            UUID(ident)
        origin = urlsplit(str(http.base_url))
        if origin.scheme != "https":
            raise ValueError("HTTPS required")
        self.http, self.namespace, self.collections = (
            http,
            namespace,
            tuple(sorted(set(collections))),
        )

    async def rpc(self, method, body, *, allow_unavailable=False):
        if method not in {"documents.list", "documents.info"}:
            raise ValueError("Read-only RPC capability")
        try:
            async with self.http.stream(
                "POST", "/api/" + method, json=body
            ) as response:
                if allow_unavailable and response.status_code in {403, 404}:
                    return None
                if response.status_code != 200:
                    raise OutlineUnavailable("outline_rpc_unavailable")
                raw = bytearray()
                async for part in response.aiter_bytes():
                    raw.extend(part)
                    if len(raw) > 1000000:
                        raise OutlineUnavailable("outline_response_limit")
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("ok") is not True:
                raise OutlineUnavailable("outline_rpc_failed")
            return value
        except (httpx.HTTPError, ValueError, TypeError):
            raise OutlineUnavailable("outline_rpc_unavailable") from None

    async def snapshot(self):
        try:
            return await self._snapshot()
        except (KeyError, ValueError, TypeError):
            raise OutlineUnavailable("outline_document_schema") from None

    async def _snapshot(self):
        docs = []
        seen = set()
        total = 0
        for collection in self.collections:
            offset = 0
            for _ in range(20):
                result = await self.rpc(
                    "documents.list",
                    {"collectionId": collection, "limit": 50, "offset": offset},
                )
                page = result.get("data")
                if not isinstance(page, list) or len(page) > 50:
                    raise OutlineUnavailable("invalid_document_page")
                for item in page:
                    ident = str(UUID(item["id"]))
                    if ident in seen:
                        raise OutlineUnavailable("duplicate_or_shifting_pagination")
                    seen.add(ident)
                    if len(seen) > 500:
                        raise OutlineUnavailable("outline_document_limit")
                    info = await self.rpc(
                        "documents.info", {"id": ident}, allow_unavailable=True
                    )
                    if info is None:
                        docs.append(
                            Document(
                                ident, collection, "unavailable", "", "", "unavailable"
                            )
                        )
                        continue
                    data = info.get("data")
                    if (
                        not isinstance(data, dict)
                        or str(UUID(data["id"])) != ident
                        or str(UUID(data["collectionId"])) != collection
                    ):
                        raise OutlineUnavailable("outline_scope_mismatch")
                    title, text, version = (
                        data.get("title"),
                        data.get("text"),
                        data.get("updatedAt"),
                    )
                    if (
                        not isinstance(title, str)
                        or not 1 <= len(title) <= 300
                        or not isinstance(text, str)
                        or len(text) > 200000
                        or not isinstance(version, str)
                        or not 1 <= len(version) <= 100
                    ):
                        raise OutlineUnavailable("outline_document_schema")
                    total += len(text)
                    if total > 1000000:
                        raise OutlineUnavailable("outline_corpus_limit")
                    state = (
                        "unavailable"
                        if data.get("deletedAt") or data.get("archivedAt")
                        else "available"
                    )
                    try:
                        screen(title + "\n" + text, outbound=True)
                    except UnsafeInput:
                        state = "quarantined"
                    docs.append(
                        Document(ident, collection, version, title, text, state)
                    )
                pagination = result.get("pagination")
                if not isinstance(pagination, dict):
                    raise OutlineUnavailable("pagination_proof_missing")
                # Never follow a server-supplied nextPath URL with credentials.
                if not pagination.get("nextPath"):
                    if len(page) == 50:
                        raise OutlineUnavailable("ambiguous_full_last_page")
                    break
                next_offset = pagination.get("offset", offset) + pagination.get(
                    "limit", 50
                )
                if type(next_offset) is not int or next_offset <= offset or not page:
                    raise OutlineUnavailable("invalid_pagination")
                offset = next_offset
            else:
                raise OutlineUnavailable("outline_page_limit")
        return Snapshot(self.namespace, self.collections, tuple(docs), True)


def quarantine_snapshot(space, actor, snapshot):
    if not isinstance(snapshot, Snapshot) or not snapshot.complete:
        raise ValueError("Complete snapshot required")
    with transaction(space.core) as conn:
        require_actor(conn, actor, admin=True)
        ident = uuid4()
        row = conn.execute(
            "INSERT INTO ideco.outline_snapshots(id,source_namespace,organization_id,snapshot_hash,documents,complete) VALUES(%s,%s,%s,%s,%s,true) ON CONFLICT(source_namespace,organization_id,snapshot_hash) DO NOTHING RETURNING id",
            (
                ident,
                snapshot.namespace,
                actor.organization_id,
                snapshot.digest,
                Jsonb([d.__dict__ for d in snapshot.documents]),
            ),
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT id FROM ideco.outline_snapshots WHERE source_namespace=%s AND organization_id=%s AND snapshot_hash=%s",
                (snapshot.namespace, actor.organization_id, snapshot.digest),
            ).fetchone()
        ident = row["id"]
    return {"id": str(ident), "snapshot_hash": snapshot.digest, "published": False}
