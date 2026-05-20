# iDeco Artifact Bot — контекст проекта

## Что это

Телеграм-бот и VK Max бот для менеджеров по продажам Ideco.
Раздаёт маркетинговые артефакты (баттл-карты, презентации, листовки и др.)
и отвечает на вопросы через AI-ассистента на основе внутренней документации.

## Стек

- Python 3.10, aiogram 3.13 (Telegram), aiohttp polling (VK Max)
- SQLite — каталог артефактов + база знаний + пользователи
- Claude API (Anthropic) — AI-ассистент с двухпроходным RAG
- SOCKS5-прокси — для Telegram и Claude API (обход гео-ограничений)
- systemd-сервис на Ubuntu VPS

## Архитектура

```
main.py               — запуск обоих ботов через asyncio.gather
config.py             — все настройки из .env
catalog/db.py         — SQLite: артефакты, knowledge_docs, пользователи
storage/files.py      — хранение файлов на диске (/mnt/data/artifacts)
bot/handlers/
  user.py             — Telegram: меню, поиск, AI-ассистент
  admin.py            — Telegram: загрузка/замена/удаление артефактов (только админы)
adapters/max_bot.py   — VK Max: polling, полный аналог Telegram-бота
ai/
  assistant.py        — двухпроходный RAG (Claude)
  extractor.py        — извлечение текста из PDF/PPTX/DOCX/EML
import_knowledge.py   — импорт docs/v22/*.md + Outline API → knowledge_docs
```

## Категории артефактов

`battle-card`, `presentation`, `leaflet`, `other`, `buyers-guide`, `spec-sheet`, `compliance`

## AI-ассистент (двухпроходный RAG)

**Pass 1** — Claude получает индекс всех документов (`[A:1] Название (тип, вендор)` / `[K:1] Название`),
выбирает релевантные ID вида `A:7, K:3`.

**Pass 2** — по выбранным ID грузится полный контент, Claude отвечает строго по материалам.

Правила: только предоставленные материалы, точность до символа, прямой отказ при отсутствии данных.

## База знаний

- `docs/v22/*.md` — 39 файлов технической документации Ideco NGFW v22
- Outline API — маркетинговые гайды и мессаджинг (импорт через `import_knowledge.py`)
- Текст артефактов — извлекается из файлов через `extract_content.py` и сохраняется в БД

## Переменные окружения (.env)

См. `.env.example`. Обязательные:
`BOT_TOKEN`, `ADMIN_IDS`, `MAX_BOT_TOKEN`, `MAX_ADMIN_IDS`,
`CLAUDE_API_KEY`, `PROXY_URL`, `ARTIFACTS_DIR`, `DB_PATH`,
`OUTLINE_TOKEN`, `OUTLINE_API`, `OUTLINE_ROOT_ID`

## Деплой

```bash
rsync -av --exclude='.env' --exclude='__pycache__' -e "ssh -i ~/.ssh/KEY" \
  ./ user@host:/opt/ideco-artifact-bot/
ssh user@host "sudo systemctl restart ideco-bot"
```

## Безопасность (закрытые уязвимости)

- Все секреты в `.env`, не в коде
- Параметризованные SQL-запросы (нет SQL injection)
- `os.path.basename()` при сохранении файлов (нет path traversal)
- `tempfile.NamedTemporaryFile` вместо `mktemp()` (нет TOCTOU)
- Whitelist расширений при загрузке: PDF, PPTX, DOCX, XLSX, EML
- Rate limiting AI: 5 запросов / 60 сек на пользователя
- Проверка `user_id in ADMIN_IDS` на всех админских командах
- `int(id)` в командах обёрнут в `try/except ValueError`
