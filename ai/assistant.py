"""
Two-pass RAG pipeline:
  Pass 1 — Claude reviews full document index, selects relevant doc IDs.
  Pass 2 — Full content of selected docs fed to Claude for final answer.
"""

import logging
import re
from dataclasses import dataclass

import anthropic
import httpx

import config
from catalog.db import (
    get_all_artifacts_index, get_artifacts_by_ids,
    get_all_knowledge_index, get_knowledge_by_ids,
    Artifact, KnowledgeDoc,
)

log = logging.getLogger(__name__)

MODEL = "claude-opus-4-7"
MAX_TOKENS_SELECT = 512
MAX_TOKENS_ANSWER = 2048
MAX_SELECTED_DOCS = 12  # cap to avoid huge context

SYSTEM_SELECT = """\
Ты — поисковый модуль корпоративной базы знаний Ideco.
Твоя единственная задача: по вопросу пользователя выбрать из индекса документы,
которые могут содержать ответ.

Верни ТОЛЬКО список идентификаторов в формате:
A:1, A:7, K:3, K:15

Где A: — артефакт (маркетинговый материал), K: — документация/база знаний.
Можно выбрать до 12 документов. Если ни один не подходит — верни: NONE
Никакого текста кроме списка идентификаторов.
"""

SYSTEM_ANSWER = """\
Ты — строгий корпоративный ассистент компании Ideco для менеджеров по продажам.

═══════════════════════════════════════════
АБСОЛЮТНЫЕ ПРАВИЛА — НАРУШЕНИЕ НЕДОПУСТИМО
═══════════════════════════════════════════

1. ТОЛЬКО ПРЕДОСТАВЛЕННЫЕ МАТЕРИАЛЫ.
   Используй ИСКЛЮЧИТЕЛЬНО документы из раздела «МАТЕРИАЛЫ» ниже.
   Запрещено использовать любые знания из обучающих данных, интернета или других источников.

2. ТОЧНОСТЬ ДО СИМВОЛА.
   Числа, версии, лимиты, требования — только те, что явно написаны в документах.
   Никаких округлений, допущений, экстраполяций.

3. ПРЯМОЙ ОТКАЗ ПРИ ОТСУТСТВИИ ДАННЫХ.
   Если в документах нет ответа — пиши: «В предоставленных материалах эта информация отсутствует.»
   Не пытайся угадать или «помочь» — это хуже, чем честный отказ.

4. ПРОТИВОРЕЧИЯ — ВЫНОСИ ЯВНО.
   Если в маркетинговых материалах и технической документации данные расходятся —
   укажи оба варианта с указанием источника каждого.

5. ЦИТИРУЙ ДОСЛОВНО ГДЕ КРИТИЧНО.
   При ответах на вопросы о характеристиках, ограничениях, требованиях —
   цитируй точную формулировку из документа.

═══════════════════════════
ФОРМАТ ОТВЕТА
═══════════════════════════

Текст отображается в Telegram — строго соблюдай правила форматирования:
• Заголовки: **жирный текст** (двойные звёздочки)
• Списки: дефис или цифра с точкой
• Характеристики: «Название: значение» на отдельной строке
• НЕЛЬЗЯ использовать: markdown-таблицы (|col|col|), горизонтальные разделители (---), HTML-теги

[Ответ — чётко, структурированно, на русском]

📚 Источники:
• [Название документа] — [что именно взято]
• ...

Если информации нет:
❌ В предоставленных материалах эта информация отсутствует.
   Рекомендую уточнить в: [отдел/источник если понятно из контекста]
"""


SYSTEM_SELECT_BUILDER = """\
Ты — ассистент по подбору маркетинговых материалов Ideco.
Задача: по описанию менеджера выбери из каталога презентации (тип presentation),
которые лучше всего подойдут для сборки кастомной презы под этот запрос.

Верни ТОЛЬКО список ID артефактов через запятую: 1, 5, 12
Максимум 8 презентаций. Если ни одна не подходит — верни: NONE
Никакого текста кроме списка чисел.
"""


async def select_for_builder(prompt: str) -> list[int]:
    """Pass-1 style selection — returns artifact IDs of relevant presentations."""
    if not config.CLAUDE_API_KEY:
        return []

    proxy = config.PROXY_URL or None
    http_client = httpx.AsyncClient(proxy=proxy) if proxy else None
    client = anthropic.AsyncAnthropic(api_key=config.CLAUDE_API_KEY, http_client=http_client)

    # Build index of presentation-type artifacts only
    lines = []
    for a in get_all_artifacts_index():
        if a.type != "presentation":
            continue
        meta = a.vendor or ""
        if a.description:
            meta += f" | {a.description[:80].replace(chr(10), ' ')}"
        lines.append(f"[{a.id}] {a.title} ({meta})")
    index_text = "\n".join(lines)

    try:
        resp = await client.messages.create(
            model=MODEL,
            max_tokens=256,
            system=SYSTEM_SELECT_BUILDER,
            messages=[{
                "role": "user",
                "content": f"КАТАЛОГ ПРЕЗЕНТАЦИЙ:\n\n{index_text}\n\n---\n\nЗАПРОС: {prompt}",
            }],
        )
        raw = resp.content[0].text.strip()
        log.debug("Builder selection: %s", raw)
    except Exception as e:
        log.error("Claude API error (builder select): %s", e)
        return []

    if raw.upper() == "NONE" or not raw:
        return []

    ids = []
    for token in re.split(r"[\s,;]+", raw):
        if token.isdigit():
            ids.append(int(token))
    return ids[:8]


@dataclass
class AIResponse:
    text: str
    sources: list[str]
    found_context: bool


async def ask(query: str) -> AIResponse:
    if not config.CLAUDE_API_KEY:
        return AIResponse(
            text="⚠️ AI-ассистент не настроен. Обратитесь к администратору.",
            sources=[],
            found_context=False,
        )

    proxy = config.PROXY_URL or None
    http_client = httpx.AsyncClient(proxy=proxy) if proxy else None
    client = anthropic.AsyncAnthropic(api_key=config.CLAUDE_API_KEY, http_client=http_client)

    # ── Pass 1: selection ────────────────────────────────────────────────────
    index_text = _build_index()
    try:
        sel_response = await client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS_SELECT,
            system=SYSTEM_SELECT,
            messages=[{
                "role": "user",
                "content": f"ИНДЕКС ДОКУМЕНТОВ:\n\n{index_text}\n\n---\n\nВОПРОС: {query}",
            }],
        )
        selection_raw = sel_response.content[0].text.strip()
        log.debug("Pass-1 selection: %s", selection_raw)
    except Exception as e:
        log.error("Claude API error (pass 1): %s", e)
        return AIResponse(text=f"⚠️ Ошибка AI: {e}", sources=[], found_context=False)

    if selection_raw.upper() == "NONE" or not selection_raw:
        return AIResponse(
            text="❌ В предоставленных материалах информация по вашему запросу отсутствует.\n"
                 "Попробуйте переформулировать вопрос или обратитесь в отдел маркетинга.",
            sources=[],
            found_context=False,
        )

    artifact_ids, knowledge_ids = _parse_selection(selection_raw)

    # ── Pass 2: answer ───────────────────────────────────────────────────────
    artifacts = get_artifacts_by_ids(artifact_ids[:MAX_SELECTED_DOCS])
    knowledge = get_knowledge_by_ids(knowledge_ids[:MAX_SELECTED_DOCS])

    if not artifacts and not knowledge:
        return AIResponse(
            text="❌ В предоставленных материалах информация по вашему запросу отсутствует.\n"
                 "Попробуйте переформулировать вопрос или обратитесь в отдел маркетинга.",
            sources=[],
            found_context=False,
        )

    context = _build_context(artifacts, knowledge)
    source_names = _source_names(artifacts, knowledge)

    try:
        ans_response = await client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS_ANSWER,
            system=SYSTEM_ANSWER,
            messages=[{
                "role": "user",
                "content": f"МАТЕРИАЛЫ ДЛЯ ОТВЕТА:\n\n{context}\n\n---\n\nВОПРОС: {query}",
            }],
        )
        answer = ans_response.content[0].text
    except Exception as e:
        log.error("Claude API error (pass 2): %s", e)
        return AIResponse(text=f"⚠️ Ошибка AI: {e}", sources=[], found_context=True)

    return AIResponse(text=answer, sources=source_names, found_context=True)


# ── Index builder ────────────────────────────────────────────────────────────

def _build_index() -> str:
    lines = []
    for a in get_all_artifacts_index():
        meta = f"{a.type}"
        if a.vendor:
            meta += f", {a.vendor}"
        if a.description:
            short_desc = a.description[:80].replace("\n", " ")
            meta += f" | {short_desc}"
        lines.append(f"[A:{a.id}] {a.title} ({meta})")
    for k in get_all_knowledge_index():
        lines.append(f"[K:{k.id}] {k.title}")
    return "\n".join(lines)


# ── Context builder ──────────────────────────────────────────────────────────

def _build_context(artifacts: list[Artifact], docs: list[KnowledgeDoc]) -> str:
    sep = "\n\n" + "=" * 60 + "\n\n"
    parts = []
    for a in artifacts:
        header = f"[АРТЕФАКТ A:{a.id}] {a.title}"
        if a.vendor:
            header += f" | Вендор: {a.vendor}"
        header += f" | Тип: {a.type}"
        body = ""
        if a.description:
            body += f"Описание: {a.description}\n"
        if a.tags:
            body += f"Теги: {a.tags}\n"
        if a.content:
            body += f"\nСодержимое:\n{a.content}"
        parts.append(f"{header}\n{body}".strip())
    for d in docs:
        parts.append(f"[ДОКУМЕНТАЦИЯ K:{d.id}] {d.title}\n\n{d.content}")
    return sep.join(parts)


def _source_names(artifacts: list[Artifact], docs: list[KnowledgeDoc]) -> list[str]:
    names = []
    for a in artifacts:
        name = a.title
        if a.vendor:
            name = f"{a.vendor} — {name}"
        names.append(name)
    for d in docs:
        names.append(d.title)
    return names


# ── Selection parser ─────────────────────────────────────────────────────────

def _parse_selection(raw: str) -> tuple[list[int], list[int]]:
    artifact_ids: list[int] = []
    knowledge_ids: list[int] = []
    for token in re.split(r"[\s,;]+", raw):
        m = re.match(r"([AaKk]):(\d+)", token)
        if not m:
            continue
        kind, num = m.group(1).upper(), int(m.group(2))
        if kind == "A":
            artifact_ids.append(num)
        else:
            knowledge_ids.append(num)
    return artifact_ids, knowledge_ids
