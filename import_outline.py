"""
Импорт всех артефактов из Outline в каталог бота.
Запускать на сервере: python import_outline.py
"""
import re
import os
import requests
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

OUTLINE_BASE = "https://marketing1.outline.ideco.dev"
OUTLINE_TOKEN = os.getenv("OUTLINE_TOKEN", "")
ROOT_DOC_ID = "362d73fe-f601-41dc-bb86-67fcb2b36c53"

ARTIFACTS_DIR = os.getenv("ARTIFACTS_DIR", "/mnt/data/artifacts")
DB_PATH = os.getenv("DB_PATH", "/mnt/data/catalog.db")
ADMIN_USER_ID = 315491492

# Маппинг заголовков разделов → тип артефакта
SECTION_TYPE_MAP = {
    "сравнения с конкурентами": "battle-card",
    "kaspersky ngfw":           "battle-card",
    "континент 4.2":            "battle-card",
    "pt ngfw":                  "battle-card",
    "usergate ngfw 7.3":        "battle-card",
    "palo alto ngfw":           "battle-card",
    "cisco asa":                "battle-card",
    "fortigate":                "battle-card",
    "checkpoint":               "battle-card",
    "презентации для мероприятий": "presentation",
    "презентации":              "presentation",
    "листовки":                 "leaflet",
    "шаблоны писем":            "email-template",
    "buyers guide":             "buyers-guide",
    "ттх таблица пак":          "spec-sheet",
    "соответствие нормативной базе": "compliance",
    "материалы по 117ому приказу фстэк": "compliance",
}

# Маппинг заголовков → вендор (для battle cards)
VENDOR_MAP = {
    "kaspersky ngfw":   "Kaspersky",
    "континент 4.2":    "Континент",
    "pt ngfw":          "PT",
    "usergate ngfw 7.3": "Usergate",
    "palo alto ngfw":   "Palo Alto",
    "cisco asa":        "Cisco",
    "fortigate":        "Fortigate",
    "checkpoint":       "CheckPoint",
}

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {OUTLINE_TOKEN}",
    "Content-Type": "application/json",
})


def api(endpoint, **payload):
    _require_token()
    r = session.post(f"{OUTLINE_BASE}/api/{endpoint}", json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def get_children(parent_id):
    data = api("documents.list", parentDocumentId=parent_id, limit=100)
    return data.get("data", [])


def get_doc(doc_id):
    data = api("documents.info", id=doc_id)
    return data.get("data", {})


def parse_attachments(text):
    """Извлекает [(filename, attachment_id), ...] из markdown-текста документа."""
    pattern = r'\[([^\]]+?)\]\(/api/attachments\.redirect\?id=([a-f0-9\-]+)\)'
    results = []
    for match in re.finditer(pattern, text):
        raw_name = match.group(1).strip()
        att_id = match.group(2)
        # Убираем размер файла в конце имени: "file.pdf 12345" → "file.pdf"
        filename = re.sub(r'\s+\d+$', '', raw_name).strip()
        if filename:
            results.append((filename, att_id))
    return results


def download_attachment(att_id, filename, dest_dir):
    url = f"{OUTLINE_BASE}/api/attachments.redirect?id={att_id}"
    r = session.get(url, stream=True, allow_redirects=True,
                    headers={"Authorization": f"Bearer {OUTLINE_TOKEN}"})
    r.raise_for_status()
    dest = Path(dest_dir) / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "wb") as f:
        for chunk in r.iter_content(8192):
            f.write(chunk)
    return str(dest)


def infer_type(title_lower, parent_title_lower):
    for key, val in SECTION_TYPE_MAP.items():
        if key in title_lower or key in parent_title_lower:
            return val
    return "other"


def infer_vendor(title_lower, parent_title_lower):
    for key, vendor in VENDOR_MAP.items():
        if key in title_lower or key in parent_title_lower:
            return vendor
    return ""


# ── Импорт в SQLite ──────────────────────────────────────────────────────────
import config  # noqa: E402

from catalog.db import init_db, add_artifact, set_file_id, search_artifacts  # noqa: E402
from storage.files import ensure_dirs, save_file  # noqa: E402

def process_doc(doc_id, parent_title="", depth=0):
    doc = get_doc(doc_id)
    title = doc.get("title", "")
    text = doc.get("text", "")
    title_lower = title.lower()
    parent_lower = parent_title.lower()

    indent = "  " * depth
    print(f"{indent}[{title}]")

    attachments = parse_attachments(text)
    for filename, att_id in attachments:
        artifact_type = infer_type(title_lower, parent_lower)
        vendor = infer_vendor(title_lower, parent_lower)

        # Проверяем, не загружен ли уже
        clean_name = Path(filename).stem
        existing = search_artifacts(clean_name)
        if any(a.file_id == att_id or Path(a.file_path).name == filename for a in existing):
            print(f"{indent}  ↩ пропуск (уже есть): {filename}")
            continue

        # Скачиваем
        tmp_dir = Path("/tmp/outline_import")
        tmp_dir.mkdir(exist_ok=True)
        print(f"{indent}  ↓ скачиваю: {filename} ...", end=" ", flush=True)
        try:
            local_path = download_attachment(att_id, filename, tmp_dir)
        except Exception as e:
            print(f"ОШИБКА: {e}")
            continue

        # Сохраняем в хранилище
        dst = save_file(local_path, artifact_type, vendor or "ideco", filename)
        os.remove(local_path)

        # Добавляем в каталог
        tags = f"{artifact_type},{vendor.lower()},{title_lower}".strip(",")
        artifact_id = add_artifact(
            type_=artifact_type,
            vendor=vendor,
            title=clean_name.replace("_", " ").replace("-", " "),
            description=f"Из раздела: {title}",
            tags=tags,
            file_path=dst,
            uploaded_by=ADMIN_USER_ID,
        )
        # Используем att_id как внешний идентификатор — не telegram file_id,
        # он будет закэширован при первой отправке
        print(f"OK (id={artifact_id})")

    # Рекурсия в дочерние документы
    children = get_children(doc_id)
    for child in children:
        process_doc(child["id"], parent_title=title, depth=depth + 1)


def _require_token() -> None:
    if not OUTLINE_TOKEN.strip():
        raise RuntimeError("OUTLINE_TOKEN is required to import from Outline")


def main() -> None:
    _require_token()
    config.DB_PATH = DB_PATH
    config.ARTIFACTS_DIR = ARTIFACTS_DIR
    init_db()
    ensure_dirs()
    print("=== Импорт артефактов из Outline ===")
    print(f"Хранилище: {ARTIFACTS_DIR}")
    print(f"База: {DB_PATH}")
    print()
    process_doc(ROOT_DOC_ID)
    print()
    print("=== Готово ===")


if __name__ == "__main__":
    main()
