"""
Одноразовый скрипт: извлекает текст из всех артефактов без content.
Запускать вручную: python extract_content.py
"""

import logging
from catalog.db import init_db, list_artifacts_without_content, set_artifact_content
from ai.extractor import extract

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger(__name__)


def main() -> None:
    init_db()
    artifacts = list_artifacts_without_content()
    log.info("Артефактов без контента: %d", len(artifacts))
    ok = fail = skip = 0
    for a in artifacts:
        text = extract(a.file_path)
        if text:
            set_artifact_content(a.id, text)
            log.info("OK  [%d] %s (%d chars)", a.id, a.title, len(text))
            ok += 1
        else:
            log.warning("SKIP [%d] %s — текст не извлечён", a.id, a.title)
            skip += 1
    log.info("Готово: %d OK, %d пропущено, %d ошибок", ok, skip, fail)


if __name__ == "__main__":
    main()
