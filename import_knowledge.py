"""
Импортирует документацию в knowledge_docs из двух источников:
  1. docs/v22/*.md  — техническая документация Ideco NGFW v22
  2. Outline API    — маркетинговые гайды и мессаджинг

Запускать вручную: python import_knowledge.py
"""

import os
import re
import logging
from pathlib import Path

import requests

import config
from catalog.db import init_db, upsert_knowledge_doc

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)

OUTLINE_API = os.getenv("OUTLINE_API", "https://marketing1.outline.ideco.dev/api")
OUTLINE_TOKEN = os.getenv("OUTLINE_TOKEN", "")
OUTLINE_ROOT_ID = os.getenv("OUTLINE_ROOT_ID", "StkimjP0F0")

DOCS_DIR = Path(__file__).parent / "docs" / "v22"


# ── Импорт локальных MD-файлов ───────────────────────────────────────────────

def import_local_docs() -> None:
    if not DOCS_DIR.exists():
        log.warning("Директория %s не найдена, пропускаем", DOCS_DIR)
        return

    files = sorted(DOCS_DIR.glob("*.md"))
    log.info("Найдено локальных MD-файлов: %d", len(files))
    for f in files:
        title = f.stem.replace("_", " ").strip()
        content = f.read_text(encoding="utf-8")
        content = md_clean(content)
        if not content:
            log.warning("SKIP %s (пусто)", f.name)
            continue
        uid = upsert_knowledge_doc(
            title=title,
            content=content,
            source_url=f"local://docs/v22/{f.name}",
        )
        log.info("OK   [%d] %s (%d chars)", uid, title, len(content))


# ── Импорт из Outline API ────────────────────────────────────────────────────

def outline_api(path: str, **body) -> dict:
    r = requests.post(
        f"{OUTLINE_API}{path}",
        json=body,
        headers={"Authorization": f"Bearer {OUTLINE_TOKEN}",
                 "Content-Type": "application/json"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def get_all_docs_in_collection(collection_id: str) -> list[dict]:
    docs = []
    offset = 0
    while True:
        try:
            data = outline_api("/documents.list", collectionId=collection_id,
                               limit=100, offset=offset)
        except Exception as e:
            log.error("Outline documents.list error: %s", e)
            break
        batch = data.get("data", [])
        docs.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
    return docs


def import_outline_doc(doc_id: str, depth: int = 0) -> None:
    try:
        doc = outline_api("/documents.info", id=doc_id)["data"]
    except Exception as e:
        log.error("Outline ошибка %s: %s", doc_id, e)
        return

    title = doc.get("title", "")
    content = md_clean(doc.get("text", "") or "")
    url = doc.get("url", "") or f"https://marketing1.outline.ideco.dev/doc/{doc_id}"
    collection_id = doc.get("collectionId")

    if content:
        uid = upsert_knowledge_doc(title=title, content=content, source_url=url)
        log.info("[root] %s (id=%d, %d chars)", title, uid, len(content))

    # Получаем все документы коллекции и фильтруем дочерние
    if not collection_id:
        return
    all_docs = get_all_docs_in_collection(collection_id)
    # Строим дерево: parent_id → children
    children_map: dict[str, list[dict]] = {}
    for d in all_docs:
        parent = d.get("parentDocumentId") or "__root__"
        children_map.setdefault(parent, []).append(d)

    def import_subtree(parent_id: str, depth: int) -> None:
        for child in children_map.get(parent_id, []):
            child_title = child.get("title", "")
            child_content = md_clean(child.get("text", "") or "")
            child_url = child.get("url", "") or f"https://marketing1.outline.ideco.dev/doc/{child['id']}"
            if child_content:
                uid = upsert_knowledge_doc(title=child_title, content=child_content, source_url=child_url)
                log.info("%s%s (id=%d, %d chars)", "  " * depth, child_title, uid, len(child_content))
            import_subtree(child["id"], depth + 1)

    import_subtree(doc_id, 1)


# ── Утилиты ──────────────────────────────────────────────────────────────────

def md_clean(text: str) -> str:
    text = re.sub(r"!\[.*?\]\(.*?\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", text)
    text = re.sub(r"#{1,6}\s*", "", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ── Точка входа ──────────────────────────────────────────────────────────────

def main() -> None:
    init_db()

    log.info("=== Техническая документация v22 ===")
    import_local_docs()

    log.info("=== Маркетинговые гайды (Outline) ===")
    if not OUTLINE_TOKEN:
        log.error("OUTLINE_TOKEN не задан в .env — импорт из Outline пропущен")
    else:
        import_outline_doc(OUTLINE_ROOT_ID)

    log.info("=== Импорт завершён ===")


if __name__ == "__main__":
    main()
