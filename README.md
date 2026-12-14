# Ideco Artifact Bot

Telegram/VK Max бот для сейл-менеджеров компании Ideco. Хранит маркетинговые материалы (баттл-карты, презентации, листовки и т.д.) и выдаёт их по запросу через удобное меню или поиск по тексту.

---

## Содержание

- [Как пользоваться (для менеджеров)](#как-пользоваться-для-менеджеров)
- [Команды администратора](#команды-администратора)
- [Как добавить / обновить материалы](#как-добавить--обновить-материалы)
- [Конфигурация (.env)](#конфигурация-env)
- [Деплой](#деплой)
- [Управление сервисом](#управление-сервисом)
- [Структура проекта](#структура-проекта)
- [Архитектура (для разработчика и ИИ-агентов)](#архитектура-для-разработчика-и-ии-агентов)
- [Частые задачи — как менять код](#частые-задачи--как-менять-код)
- [БД и хранилище файлов](#бд-и-хранилище-файлов)

---

## Как пользоваться (для менеджеров)

Откройте бота в Telegram и нажмите `/start`. Откроется меню с разделами:

| Раздел | Что внутри |
|--------|-----------|
| ⚔️ Баттл-карты | Сравнение с конкурентами по вендорам |
| 🖥️ Презентации | Слайды для встреч с клиентами |
| 📄 Листовки | Короткие материалы для раздачи |
| ✉️ Шаблоны писем | Готовые шаблоны для переписки |
| 📖 Buyers Guide | Руководства по выбору решения |
| 📊 ТТХ / Спецификации | Технические характеристики |
| 📜 Нормативная база | Compliance-документы |

**Поиск по тексту:** просто напишите что ищете в чат, например `баттл-карта fortinet` или `сравнение checkpoint`. Бот найдёт нужный файл и пришлёт его.

**Конструктор презентации** (кнопка 🧩): опишите задачу — бот подберёт нужные слайды из разных презентаций и соберёт кастомный PPTX, который можно сразу скачать или получить в PDF.

**ИИ-ассистент** (кнопка 🤖, если включён): задайте вопрос по продукту или конкурентам — бот ответит на основе загруженных материалов и документации.

---

## Команды администратора

Доступны только пользователям, чьи Telegram ID указаны в `ADMIN_IDS`.

| Команда | Что делает |
|---------|-----------|
| `/upload` | Загрузить новый артефакт. Бот попросит файл, затем метаданные. |
| `/replace <id>` | Заменить файл существующего артефакта (версия инкрементируется). |
| `/list` | Показать весь каталог с ID, типами и версиями. |
| `/delete <id>` | Мягкое удаление артефакта (помечается неактивным, файл остаётся). |
| `/retag <id>` | Изменить вендора, теги или описание артефакта. |

---

## Как добавить / обновить материалы

### Через Telegram (рекомендуется)

1. Откройте бота, напишите `/upload`
2. Отправьте файл (PDF, PPTX, DOCX, XLSX, EML — до 50 МБ)
3. Введите метаданные в формате:
   ```
   тип | вендор | название | описание | теги
   ```
   Пример:
   ```
   battle-card | Fortinet | Баттл-карта Fortinet vs CheckPoint | Сравнение по NGFW | ngfw,firewall,сравнение
   ```

**Допустимые типы:** `battle-card`, `presentation`, `leaflet`, `other`, `buyers-guide`, `spec-sheet`, `compliance`

Вендор, описание и теги можно оставить пустыми (просто `||`).

### Обновить файл артефакта

```
/replace 42
```
Отправьте новый файл — версия автоматически увеличится.

### Обновить метаданные (без замены файла)

```
/retag 42
```
Введите: `новый_вендор | новые_теги | новое_описание`

### Импорт базы знаний (документация)

Документация для ИИ-ассистента хранится в таблице `knowledge_docs`. Импортируется из двух источников:

```bash
# Из локальных MD-файлов (docs/v22/) и Outline API
OUTLINE_TOKEN=xxx OUTLINE_ROOT_ID=yyy python import_knowledge.py

# Извлечь текст из всех загруженных файлов (нужно для поиска и ИИ)
python extract_content.py
```

---

## Конфигурация (.env)

Файл `/opt/ideco-artifact-bot/.env` — переменные не коммитятся в репозиторий.

| Переменная | Обязательная | Описание |
|-----------|:---:|---------|
| `BOT_TOKEN` | ✅ | Токен Telegram-бота (от @BotFather) |
| `ADMIN_IDS` | ✅ | Telegram ID администраторов через запятую: `123456,789012` |
| `ARTIFACTS_DIR` | — | Путь к папке с файлами (дефолт: `/mnt/data/artifacts`) |
| `DB_PATH` | — | Путь к SQLite базе (дефолт: `/mnt/data/catalog.db`) |
| `PROXY_URL` | — | SOCKS5-прокси для Telegram API: `socks5://host:port` |
| `MAX_BOT_TOKEN` | — | Токен VK Max бота (опционально) |
| `MAX_ADMIN_IDS` | — | Telegram ID админов для VK Max-бота |
| `CLAUDE_API_KEY` | — | API-ключ Anthropic для ИИ-ассистента |
| `AI_ENABLED` | — | Включить ИИ: `true` / `false` (дефолт: `true`) |
| `OUTLINE_TOKEN` | — | Токен Outline Wiki для импорта документации |
| `OUTLINE_ROOT_ID` | — | ID корневой коллекции в Outline |

**Выключить ИИ-ассистента** (например, на время апрува ИБ):
```bash
echo "AI_ENABLED=false" >> /opt/ideco-artifact-bot/.env
sudo systemctl restart ideco-bot
```

---

## Деплой

### Первый раз

```bash
# Клонировать репо локально и настроить .env на сервере
ssh -i ~/.ssh/ideco_bot_ed25519 ubuntu@111.88.247.181
nano /opt/ideco-artifact-bot/.env  # заполнить переменные

# Задеплоить с локальной машины
./deploy.sh
```

`deploy.sh` делает:
1. `rsync` — синхронизирует файлы на сервер (кроме `.git`, `.venv`, `__pycache__`)
2. Проверяет наличие LibreOffice (нужен для PDF-конвертации)
3. Устанавливает Python-зависимости в virtualenv
4. Копирует systemd-сервис и делает `systemctl restart ideco-bot`

### После правок в коде

```bash
./deploy.sh
```

Скрипт идемпотентен — можно запускать сколько угодно раз.

### Сервер

| Параметр | Значение |
|---------|---------|
| IP | `111.88.247.181` |
| Пользователь | `ubuntu` |
| SSH-ключ | `~/.ssh/ideco_bot_ed25519` |
| Проект | `/opt/ideco-artifact-bot/` |
| Диск с артефактами | `/mnt/data/` (20 GB, отдельный volume) |

---

## Управление сервисом

```bash
# Подключиться к серверу
ssh -i ~/.ssh/ideco_bot_ed25519 ubuntu@111.88.247.181

# Статус бота
sudo systemctl status ideco-bot

# Перезапуск (например, после правки .env)
sudo systemctl restart ideco-bot

# Логи в реальном времени
sudo journalctl -u ideco-bot -f

# Последние 50 строк логов
sudo journalctl -u ideco-bot -n 50 --no-pager

# Логи только с ошибками
sudo journalctl -u ideco-bot -n 100 --no-pager | grep -i error
```

---

## Структура проекта

```
ideco-artifact-bot/
├── main.py                  # Точка входа: запускает Telegram + VK Max боты параллельно
├── config.py                # Читает .env, типизированные переменные конфига
├── requirements.txt         # Python-зависимости
├── deploy.sh                # Скрипт деплоя на сервер
├── ideco-bot.service        # systemd unit-файл
│
├── bot/
│   └── handlers/
│       ├── user.py          # Весь пользовательский интерфейс: меню, поиск, builder, ИИ
│       └── admin.py         # Команды /upload /replace /list /delete /retag
│
├── adapters/
│   └── max_bot.py           # Адаптер VK Max: polling, загрузка файлов, ИИ-запросы
│
├── catalog/
│   └── db.py                # Все операции с SQLite: артефакты, пользователи, knowledge_docs
│
├── storage/
│   └── files.py             # Сохранение файлов на диск: структура папок по типу/вендору
│
├── ai/
│   ├── assistant.py         # 2-pass RAG: отбор документов → генерация ответа (Claude)
│   └── extractor.py         # Извлечение текста из PDF/PPTX/DOCX для индекса
│
├── builder/
│   └── merge.py             # Сборка PPTX из слайдов разных файлов + конвертация в PDF
│
├── docs/
│   └── v22/                 # Техническая документация Ideco NGFW (MD-файлы для ИИ)
│
├── import_knowledge.py      # CLI: импорт документации из docs/ и Outline API
├── extract_content.py       # CLI: извлечение текста из всех артефактов без content
└── import_outline.py        # CLI: импорт только из Outline Wiki
```

---

## Архитектура (для разработчика и ИИ-агентов)

### Поток данных — пользовательский запрос

```
Пользователь → /start или текстовое сообщение
    ↓
cmd_start / фоллбэк-хендлер (user.py)
    ↓
  [текст] → search_artifacts(query) → список Artifact
  [кнопка] → callback по cat:/ven:/grp: → список Artifact
    ↓
_send_group(message, artifacts)
    ├── _send_single() — один файл → answer_document()
    └── _send_media_group() — несколько → media group
```

### Поток данных — Конструктор презентации

```
pb_start → менеджер вводит текст
    ↓
select_for_builder(prompt) — Claude выбирает ID презентаций
    ↓
cb_pb_manual — ручная корректировка выбора (тоглы)
    ↓
cb_pb_confirm → merge.merge_slides(artifact_paths, slide_indices)
    ↓
PPTX → bot.send_document()
pb_get_pdf → merge.to_pdf(pptx_path) через LibreOffice → bot.send_document()
```

### ИИ-ассистент (2-pass RAG)

```
Вопрос пользователя
    ↓
Pass 1: Claude claude-opus-4-7 видит индекс всех документов (заголовки)
        → возвращает список ID: "A:1, A:7, K:3"
    ↓
Pass 2: Claude claude-opus-4-7 видит полный текст выбранных документов
        → возвращает структурированный ответ с источниками
```

Управляется флагами `AI_ENABLED` и `CLAUDE_API_KEY` в конфиге. При `AI_ENABLED=false` кнопка «🤖 Спросить AI» скрывается из меню.

### База данных (SQLite)

Файл: `/mnt/data/catalog.db`

**Таблица `artifacts`** — маркетинговые материалы:
- `id`, `type`, `vendor`, `title`, `description`, `tags` — метаданные
- `file_path` — абсолютный путь на диске
- `file_id` — кэшированный Telegram file_id (чтобы не перезагружать каждый раз)
- `version` — инкрементируется при /replace
- `active` — 0 при удалении (мягкое удаление)
- `content` — извлечённый текст для полнотекстового поиска и ИИ

**Таблица `knowledge_docs`** — документация для ИИ:
- `title`, `content`, `source_url` — документ
- Заполняется через `import_knowledge.py`

**Таблица `users`** — учёт новых пользователей (для онбординга).

### Хранилище файлов

```
/mnt/data/artifacts/
  battle-card/
    fortinet/
      баттл-карта-fortinet-vs-cisco.pdf
    checkpoint/
  presentation/
    general/
  leaflet/
    ...
```

Структура создаётся автоматически при загрузке (`storage/files.py`).

---

## Частые задачи — как менять код

### Добавить новый тип артефакта

1. `bot/handlers/user.py`, список `CATEGORIES` (~строка 110):
   ```python
   ("my-new-type", "🆕 Новый тип"),
   ```
2. Новый тип сразу появится в меню. Больше ничего менять не нужно.

### Изменить текст онбординга (приветствие при первом /start)

`bot/handlers/user.py`, константа `ONBOARDING` (~строка 122).

### Добавить новую команду администратора

Добавить хендлер в `bot/handlers/admin.py` по образцу существующих. Проверка прав — через `is_admin(message.from_user.id)`.

### Изменить модель ИИ

`ai/assistant.py`, строка `MODEL = "claude-opus-4-7"`. Менять осторожно — разные модели дают разное качество отбора документов в Pass 1.

### Добавить поддержку нового формата файлов

1. `bot/handlers/admin.py`, `ALLOWED_EXTENSIONS` — добавить расширение
2. `ai/extractor.py` — добавить ветку для извлечения текста из нового формата

### Добавить новый мессенджер

Создать адаптер по образцу `adapters/max_bot.py`. Подключить в `main.py` как ещё одну корутину в `asyncio.gather()`.

### Поменять системный промпт ИИ

`ai/assistant.py`, константы `SYSTEM_ANSWER` и `SYSTEM_SELECT`. `SYSTEM_ANSWER` — основные правила ответа (строгость, формат). `SYSTEM_SELECT` — правила для отбора документов в Pass 1.

---

## Локальный запуск (для разработки)

```bash
git clone <repo_url>
cd ideco-artifact-bot

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Создать .env с минимальным набором:
cat > .env << EOF
BOT_TOKEN=your_token_here
ADMIN_IDS=your_telegram_id
ARTIFACTS_DIR=./data/artifacts
DB_PATH=./data/catalog.db
AI_ENABLED=false
EOF

python main.py
```

LibreOffice нужен только для функции "Получить PDF" в конструкторе презентаций. На macOS: `brew install --cask libreoffice`.

---

## Известные ограничения и нюансы

- **Telegram file_id** кэшируется в БД — если файл пересоздан (не через /replace), кэш нужно сбросить вручную через `sqlite3 /mnt/data/catalog.db "UPDATE artifacts SET file_id=NULL WHERE id=X"`.
- **Удаление сообщений**: Telegram разрешает удалять сообщения только в течение 48 часов. Бот обрабатывает этот случай через `try/except TelegramBadRequest`.
- **VK Max**: адаптер работает через polling (long polling к `botapi.max.ru`). При одновременном запуске с Telegram оба работают параллельно через `asyncio.gather`.
- **Конвертация PDF**: использует LibreOffice в headless-режиме. Конвертация блокирующая (один файл за раз) — защищено `asyncio.Lock()`.
- **ИИ**: при отсутствии `CLAUDE_API_KEY` или `AI_ENABLED=false` все AI-функции молча отключаются, меню упрощается.

## Разработка нового ядра Ideco AI

Статус и локальные проверки ветки релиза: [docs/release-2.0.md](docs/release-2.0.md).

Локальные проверки без токенов, ботов и вызовов провайдера:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pytest -q
.venv/bin/python -m pip check
```

Lock-файл фиксирует тестовое окружение Python 3.13/macOS; совместимость production проверяется отдельно. Новые `core/contracts.py`, `core/auth/policies.py` и `core/knowledge/service.py` ещё не подключены к legacy-обработчикам. Наличие policy-тестов не означает, что старые боты уже изолируют партнёров.

Для `import_outline.py` требуется `OUTLINE_TOKEN` из окружения; импорт Python-модуля не запускает синхронизацию. Удаление прежнего литерала в локальном коде не отзывает старый ключ и не удаляет его из опубликованной истории Git.
