import re
import time
from collections import defaultdict, deque
from pathlib import Path

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, FSInputFile, BufferedInputFile,
    InlineKeyboardMarkup, InlineKeyboardButton,
)

import config
from catalog.db import (
    search_artifacts, get_artifact, get_artifacts_by_ids, set_file_id,
    list_by_type, list_by_type_vendor, list_vendors, is_new_user, Artifact,
)
from ai.assistant import ask as ai_ask, select_for_builder
from builder.merge import (
    merge_pptx, remove_slides, slide_count, pptx_to_pdf, count_slides_in_file,
)

# Rate limiter: max 5 AI requests per user per 60 seconds
_AI_LIMIT = 5
_AI_WINDOW = 60
_ai_timestamps: dict[int, deque] = defaultdict(deque)


def _ai_allowed(user_id: int) -> bool:
    now = time.monotonic()
    q = _ai_timestamps[user_id]
    while q and now - q[0] > _AI_WINDOW:
        q.popleft()
    if len(q) >= _AI_LIMIT:
        return False
    q.append(now)
    return True


def _convert_table(block: str) -> str:
    """Convert markdown table to plain key — value lines."""
    lines = [l for l in block.strip().splitlines()
             if not re.match(r"^\|[\s\-:|]+\|$", l.strip())]
    result = []
    for i, line in enumerate(lines):
        cells = [c.strip() for c in line.strip().strip("|").split("|") if c.strip()]
        if not cells:
            continue
        if i == 0:
            result.append("<b>" + " | ".join(cells) + "</b>")
        elif len(cells) == 2:
            result.append(f"{cells[0]}: {cells[1]}")
        else:
            result.append(" | ".join(cells))
    return "\n".join(result)


def md_to_html(text: str) -> str:
    # Escape HTML entities first
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    # Tables (multiline block starting and ending with |)
    text = re.sub(
        r"(\|.+\|\n)+",
        lambda m: _convert_table(m.group(0)) + "\n",
        text,
    )

    # Horizontal rules
    text = re.sub(r"^(\-{3,}|\*{3,}|_{3,})\s*$", "", text, flags=re.MULTILINE)

    # Blockquotes
    text = re.sub(r"^&gt;\s?(.+)$", r"<i>\1</i>", text, flags=re.MULTILINE)

    # Headers
    text = re.sub(r"^#{1,6}\s+(.+)$", r"<b>\1</b>", text, flags=re.MULTILINE)

    # Bold
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)

    # Italic
    text = re.sub(r"\*([^\*\n]+?)\*", r"<i>\1</i>", text)
    text = re.sub(r"(?<![_\w])_([^_\n]+?)_(?![_\w])", r"<i>\1</i>", text)

    # Inline code
    text = re.sub(r"`([^`\n]+?)`", r"<code>\1</code>", text)

    # Collapse excess blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


class AIChat(StatesGroup):
    waiting = State()


class SlideBuilder(StatesGroup):
    prompting = State()   # waiting for manager's text prompt
    choosing = State()    # manual toggle selection
    editing = State()     # reviewing assembled PPTX, tweaking slides

router = Router()

# ── Конфиг категорий ────────────────────────────────────────────────────────

CATEGORIES = [
    ("battle-card",  "⚔️ Баттл-карты"),
    ("presentation", "🖥️ Презентации"),
    ("leaflet",      "📄 Листовки"),
    ("other",        "✉️ Шаблоны писем"),
    ("buyers-guide", "📖 Buyers Guide"),
    ("spec-sheet",   "📊 ТТХ / Спецификации"),
    ("compliance",   "📜 Нормативная база"),
]

CATEGORY_LABEL = {k: v for k, v in CATEGORIES}

ONBOARDING = (
    "<b>Добро пожаловать в базу маркетинговых материалов Ideco!</b>\n\n"
    "Здесь вы найдёте всё для работы с клиентами: баттл-карты, презентации, "
    "листовки, шаблоны писем и многое другое.\n\n"
    "<b>Как пользоваться:</b>\n\n"
    "📌 <b>Кнопками</b> — выберите нужный раздел в меню и нажмите на документ. "
    "Файл придёт сразу.\n\n"
    "🔍 <b>Поиском</b> — просто напишите что ищете, например:\n"
    "• баттл-карта Fortinet\n"
    "• презентация для промышленности\n"
    "• buyers guide\n\n"
    "Бот найдёт подходящие документы и предложит выбор.\n\n"
    "Если нужного материала нет — обратитесь в отдел маркетинга."
)

WELCOME = (
    "<b>Артефакты Ideco</b>\n\n"
    "Выберите раздел или напишите что ищете — например:\n"
    "<i>баттл-карта fortinet, презентация промышленность</i>"
)

UPLOAD_RULES = (
    "<b>📤 Загрузка артефактов — правила</b>\n\n"

    "<b>Поддерживаемые форматы:</b>\n"
    "PDF, PPTX, DOCX, XLSX, EML (до 50 МБ)\n\n"

    "<b>Категории:</b>\n"
    "• <code>battle-card</code> — баттл-карты\n"
    "• <code>presentation</code> — презентации\n"
    "• <code>leaflet</code> — листовки\n"
    "• <code>other</code> — шаблоны писем и прочее\n"
    "• <code>buyers-guide</code> — Buyers Guide\n"
    "• <code>spec-sheet</code> — ТТХ и спецификации\n"
    "• <code>compliance</code> — нормативная база\n\n"

    "<b>Как загрузить:</b>\n"
    "1. Нажмите кнопку ниже или отправьте /upload\n"
    "2. Отправьте файл\n"
    "3. Введите метаданные в формате:\n"
    "<code>тип | вендор | название | описание | теги</code>\n\n"

    "<b>Пример:</b>\n"
    "<code>battle-card | Fortinet | Баттл-карта Ideco vs Fortinet | Сравнение по цене и функционалу | ngfw,сравнение</code>\n\n"

    "<b>Для замены существующего файла:</b>\n"
    "Отправьте /replace <code>ID</code> — ID можно узнать через /list\n\n"

    "⚠️ Перед загрузкой убедитесь, что файл актуален и согласован с командой маркетинга."
)


BUILDER_DISCLAIMER = (
    "⚠️ <b>Внимание!</b>\n\n"
    "Презентация собирается автоматически из разных файлов. "
    "Форматирование и шрифты могут отображаться некорректно.\n\n"
    "<b>Ответственность за качество итоговой презентации несёт тот, кто её собрал.</b>\n\n"
    "Продолжить?"
)

_BUILDER_SUPPORTED_EXT = {".pptx", ".ppt", ".pdf"}


def _builder_best_artifact(group: list[Artifact]) -> Artifact | None:
    """Prefer PPTX/PPT over PDF in a group."""
    for ext in (".pptx", ".ppt", ".pdf"):
        for a in group:
            if Path(a.file_path).suffix.lower() == ext:
                return a
    return None


def _builder_keyboard(
    groups: list[list[Artifact]], selected_ids: list[int]
) -> InlineKeyboardMarkup:
    rows = []
    for g in groups[:20]:
        best = _builder_best_artifact(g)
        if best is None:
            continue
        is_on = best.id in selected_ids
        mark = "✓ " if is_on else "○ "
        label = (best.vendor + " — " if best.vendor else "") + best.title
        rows.append([InlineKeyboardButton(
            text=(mark + label)[:64],
            callback_data=f"pb_t:{best.id}",
        )])
    n = len(selected_ids)
    build_label = f"🔨 Собрать ({n} выбрано)" if n else "🔨 Собрать"
    rows.append([
        InlineKeyboardButton(text=build_label, callback_data="pb_ok"),
        InlineKeyboardButton(text="◀️ Назад", callback_data="pb_cancel"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ── Клавиатуры ──────────────────────────────────────────────────────────────

def _main_menu(user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = []
    pair = []
    for type_, label in CATEGORIES:
        pair.append(InlineKeyboardButton(text=label, callback_data=f"cat:{type_}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="🧩 Собрать презентацию", callback_data="pb_start")])
    if config.AI_ENABLED:
        rows.append([InlineKeyboardButton(text="🤖 Спросить AI", callback_data="ai_ask")])
    rows.append([InlineKeyboardButton(text="🔍 Поиск по тексту", callback_data="search_hint")])
    if user_id and user_id in config.ADMIN_IDS:
        rows.append([InlineKeyboardButton(text="📤 Загрузка артефактов", callback_data="admin_upload")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _vendor_menu(type_: str) -> InlineKeyboardMarkup:
    vendors = list_vendors(type_)
    rows = []
    pair = []
    for v in vendors:
        pair.append(InlineKeyboardButton(text=v, callback_data=f"ven:{type_}:{v}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _artifact_list_menu(artifacts: list[Artifact], back_cb: str) -> InlineKeyboardMarkup:
    groups = _group_artifacts(artifacts)
    rows = []
    for g in groups[:15]:
        label = _group_button_label(g)
        cb = "grp:" + ",".join(str(a.id) for a in g)
        rows.append([InlineKeyboardButton(text=label, callback_data=cb)])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ── Хендлеры ────────────────────────────────────────────────────────────────

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    uid = message.from_user.id
    if is_new_user(uid):
        await message.answer(ONBOARDING, parse_mode="HTML")
    await message.answer(WELCOME, parse_mode="HTML", reply_markup=_main_menu(uid))


@router.message(F.text)
async def handle_search(message: Message) -> None:
    query = message.text.strip()
    results = search_artifacts(query)

    if not results:
        await _route_to_ai(message, query)
        return

    groups = _group_artifacts(results)

    if len(groups) == 1:
        await _send_group(message, groups[0])
        return

    keyboard = _artifact_list_menu(results, "menu")
    await message.answer(
        f"Найдено <b>{len(groups)}</b> документов. Выберите нужный:",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def _route_to_ai(message: Message, query: str) -> None:
    if not config.AI_ENABLED:
        await message.answer(
            "AI-ассистент временно недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu")
            ]]),
        )
        return
    if not _ai_allowed(message.from_user.id):
        await message.answer(
            f"⏳ Слишком много запросов. Подождите немного и попробуйте снова.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu")
            ]]),
        )
        return
    thinking = await message.answer("🤔 Анализирую материалы...")
    result = await ai_ask(query)
    await thinking.delete()
    if result.found_context:
        await message.answer(md_to_html(result.text), parse_mode="HTML")
    else:
        await message.answer(
            "❌ Информация по запросу не найдена. Попробуйте другой вопрос или выберите раздел.",
        )
    await message.answer(
        "Нужно что-то ещё?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🤖 Ещё вопрос AI", callback_data="ai_ask")],
            [InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu")],
        ]),
    )


@router.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery) -> None:
    await callback.message.edit_text(
        WELCOME, parse_mode="HTML",
        reply_markup=_main_menu(callback.from_user.id),
    )
    await callback.answer()


@router.callback_query(F.data == "admin_upload")
async def cb_admin_upload(callback: CallbackQuery) -> None:
    if callback.from_user.id not in config.ADMIN_IDS:
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.message.edit_text(
        UPLOAD_RULES,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📤 Загрузить файл", callback_data="do_upload")],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="menu")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "do_upload")
async def cb_do_upload(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.answer("Отправьте команду /upload чтобы начать загрузку.")


@router.callback_query(F.data == "search_hint")
async def cb_search_hint(callback: CallbackQuery) -> None:
    await callback.answer(
        "Просто напишите запрос в чат — например: 'баттл-карта cisco'",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("cat:"))
async def cb_category(callback: CallbackQuery) -> None:
    type_ = callback.data[4:]
    label = CATEGORY_LABEL.get(type_, type_)

    # Для баттл-карт сначала выбор вендора
    if type_ == "battle-card":
        await callback.message.edit_text(
            f"<b>{label}</b>\n\nВыберите конкурента:",
            parse_mode="HTML",
            reply_markup=_vendor_menu(type_),
        )
        await callback.answer()
        return

    artifacts = list_by_type(type_)
    if not artifacts:
        await callback.answer("В этом разделе пока нет файлов.", show_alert=True)
        return

    groups = _group_artifacts(artifacts)
    keyboard = _artifact_list_menu(artifacts, "menu")
    await callback.message.edit_text(
        f"<b>{label}</b>\n\nДокументов: {len(groups)}. Выберите нужный:",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("ven:"))
async def cb_vendor(callback: CallbackQuery) -> None:
    _, type_, vendor = callback.data.split(":", 2)
    artifacts = list_by_type_vendor(type_, vendor)

    if not artifacts:
        await callback.answer("Файлы не найдены.", show_alert=True)
        return

    groups = _group_artifacts(artifacts)

    # Если один документ (возможно в нескольких форматах) — сразу шлём
    if len(groups) == 1:
        await callback.message.delete()
        await _send_group(callback.message, groups[0])
        await callback.answer()
        return

    back_cb = f"cat:{type_}"
    keyboard = _artifact_list_menu(artifacts, back_cb)
    await callback.message.edit_text(
        f"<b>⚔️ {vendor}</b>\n\nВыберите версию:",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("grp:"))
async def cb_group_pick(callback: CallbackQuery) -> None:
    ids = [int(x) for x in callback.data[4:].split(",")]
    artifacts = [get_artifact(i) for i in ids]
    artifacts = [a for a in artifacts if a]
    if not artifacts:
        await callback.answer("Документ не найден.", show_alert=True)
        return
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    await _send_group(callback.message, artifacts)
    await callback.answer()


# ── Конструктор презентаций ──────────────────────────────────────────────────

@router.callback_query(F.data == "pb_start")
async def cb_pb_start(callback: CallbackQuery, state: FSMContext) -> None:
    all_prs = list_by_type("presentation")
    if not any(_builder_best_artifact(g) for g in _group_artifacts(all_prs)):
        await callback.answer("Нет доступных презентаций.", show_alert=True)
        return

    await state.set_state(SlideBuilder.prompting)
    await state.update_data(pb_selected=[])
    await callback.message.edit_text(
        "🧩 <b>Конструктор презентации</b>\n\n"
        "Опишите что нужно собрать — тема, аудитория, конкуренты и т.д.\n\n"
        "<i>Например: «презентация для промышленного клиента, акцент на сравнение с Fortinet»</i>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔧 Выбрать вручную", callback_data="pb_manual")],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="pb_cancel")],
        ]),
    )
    await callback.answer()


@router.message(SlideBuilder.prompting, F.text)
async def pb_on_prompt(message: Message, state: FSMContext) -> None:
    prompt = message.text.strip()
    if prompt.lower() in ("отмена", "/cancel"):
        await state.clear()
        await message.answer(WELCOME, parse_mode="HTML", reply_markup=_main_menu(message.from_user.id))
        return

    thinking = await message.answer("🤖 Подбираю презентации...")
    ids = await select_for_builder(prompt)
    await thinking.delete()

    all_prs = list_by_type("presentation")
    groups = _group_artifacts(all_prs)
    usable = [g for g in groups if _builder_best_artifact(g) is not None]

    if not ids:
        await message.answer(
            "❌ Не удалось подобрать презентации по этому запросу. Попробуйте другое описание или выберите вручную.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔧 Выбрать вручную", callback_data="pb_manual")],
                [InlineKeyboardButton(text="◀️ В главное меню", callback_data="pb_cancel")],
            ]),
        )
        return

    # Filter to only IDs that are actually available as best-artifact in a group
    available_ids = {_builder_best_artifact(g).id for g in usable}
    selected = [i for i in ids if i in available_ids]

    if not selected:
        await message.answer(
            "❌ Подобранные презентации не найдены в каталоге. Попробуйте выбрать вручную.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔧 Выбрать вручную", callback_data="pb_manual")],
                [InlineKeyboardButton(text="◀️ В главное меню", callback_data="pb_cancel")],
            ]),
        )
        return

    await state.set_state(SlideBuilder.choosing)
    await state.update_data(pb_selected=selected)

    artifacts = get_artifacts_by_ids(selected)
    names = "\n".join(f"• {a.title}" + (f" ({a.vendor})" if a.vendor else "") for a in artifacts)
    await message.answer(
        f"✅ <b>AI подобрал {len(selected)} презентации(-ий):</b>\n\n{names}\n\n"
        "Можно скорректировать список или сразу собрать.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"🔨 Собрать ({len(selected)} выбрано)", callback_data="pb_ok")],
            [InlineKeyboardButton(text="✏️ Скорректировать", callback_data="pb_manual")],
            [InlineKeyboardButton(text="◀️ Отмена", callback_data="pb_cancel")],
        ]),
    )


@router.callback_query(F.data == "pb_manual")
async def cb_pb_manual(callback: CallbackQuery, state: FSMContext) -> None:
    all_prs = list_by_type("presentation")
    groups = _group_artifacts(all_prs)
    usable = [g for g in groups if _builder_best_artifact(g) is not None]

    data = await state.get_data()
    selected: list[int] = data.get("pb_selected", [])
    await state.set_state(SlideBuilder.choosing)

    await callback.message.edit_text(
        "🧩 <b>Конструктор презентации</b>\n\n"
        "Выберите презентации, которые нужно объединить в одну (минимум 2):",
        parse_mode="HTML",
        reply_markup=_builder_keyboard(usable, selected),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pb_t:"), SlideBuilder.choosing)
async def cb_pb_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    artifact_id = int(callback.data[5:])
    data = await state.get_data()
    selected: list[int] = list(data.get("pb_selected", []))

    if artifact_id in selected:
        selected.remove(artifact_id)
    else:
        if len(selected) >= 10:
            await callback.answer("Максимум 10 презентаций за раз.", show_alert=True)
            return
        selected.append(artifact_id)

    await state.update_data(pb_selected=selected)

    all_prs = list_by_type("presentation")
    groups = _group_artifacts(all_prs)
    usable = [g for g in groups if _builder_best_artifact(g) is not None]
    await callback.message.edit_reply_markup(reply_markup=_builder_keyboard(usable, selected))
    await callback.answer()


@router.callback_query(F.data == "pb_ok", SlideBuilder.choosing)
async def cb_pb_ok(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected: list[int] = data.get("pb_selected", [])

    if len(selected) < 2:
        await callback.answer("Выберите минимум 2 презентации.", show_alert=True)
        return

    await callback.message.edit_text(BUILDER_DISCLAIMER, parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Понял, собрать", callback_data="pb_confirm")],
            [InlineKeyboardButton(text="◀️ Назад к выбору", callback_data="pb_back")],
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "pb_back")
async def cb_pb_back(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected: list[int] = data.get("pb_selected", [])
    all_prs = list_by_type("presentation")
    groups = _group_artifacts(all_prs)
    usable = [g for g in groups if _builder_best_artifact(g) is not None]

    await callback.message.edit_text(
        "🧩 <b>Конструктор презентации</b>\n\n"
        "Выберите презентации, которые нужно объединить в одну (минимум 2):",
        parse_mode="HTML",
        reply_markup=_builder_keyboard(usable, selected),
    )
    await callback.answer()


@router.callback_query(F.data == "pb_confirm")
async def cb_pb_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected: list[int] = data.get("pb_selected", [])

    status_msg = await callback.message.edit_text("⏳ Собираю презентацию, подождите...")
    await callback.answer()

    try:
        artifacts = get_artifacts_by_ids(selected)
        paths = [a.file_path for a in artifacts]

        import asyncio as _asyncio
        pptx_bytes = await _asyncio.to_thread(merge_pptx, paths)

        total = slide_count(pptx_bytes)

        # Build slide-range description per source
        ranges: list[str] = []
        start = 1
        for a in artifacts:
            n = count_slides_in_file(a.file_path)
            if n > 0:
                end = start + n - 1
                label = f"{start}–{end} — {a.title}"
                if a.vendor:
                    label += f" ({a.vendor})"
                ranges.append(label)
                start += n

        await status_msg.delete()

        doc = BufferedInputFile(pptx_bytes, filename="presentation.pptx")
        await callback.message.answer_document(
            doc,
            caption=f"🧩 <b>Черновик: {total} слайдов</b>",
            parse_mode="HTML",
        )

        ranges_text = "\n".join(f"• {r}" for r in ranges) if ranges else ""
        await state.set_state(SlideBuilder.editing)
        await state.update_data(pb_pptx=pptx_bytes)
        await callback.message.answer(
            f"📊 <b>Слайды по презентациям:</b>\n{ranges_text}\n\n"
            "Напишите что изменить:\n"
            "• <code>убери слайды 3, 5</code>\n"
            "• <code>оставь только 1-4, 8</code>\n\n"
            "Или забирайте как есть:",
            parse_mode="HTML",
            reply_markup=_edit_keyboard(),
        )

    except Exception as exc:
        await status_msg.edit_text(f"❌ Ошибка при сборке: {exc}")
        await state.clear()
        await callback.message.answer(
            "Нужно что-то ещё?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu"),
            ]]),
        )


def _edit_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📄 Получить PDF", callback_data="pb_get_pdf")],
        [InlineKeyboardButton(text="✅ Готово, спасибо", callback_data="pb_done")],
    ])


@router.message(SlideBuilder.editing, F.text)
async def pb_on_edit(message: Message, state: FSMContext) -> None:
    text = message.text.strip()
    if text.lower() in ("отмена", "/cancel"):
        await state.clear()
        await message.answer(WELCOME, parse_mode="HTML", reply_markup=_main_menu(message.from_user.id))
        return

    data = await state.get_data()
    pptx_bytes: bytes = data.get("pb_pptx", b"")
    if not pptx_bytes:
        await state.clear()
        return

    total = slide_count(pptx_bytes)
    lower = text.lower()

    is_remove = any(w in lower for w in ("убери", "удали", "убрать", "удалить", "remove"))
    is_keep = any(w in lower for w in ("оставь", "оставить", "keep", "только"))

    if not is_remove and not is_keep:
        await message.answer(
            "Не понял команду. Напишите, например:\n"
            "• <code>убери слайды 3, 5</code>\n"
            "• <code>оставь только 1-4, 8</code>",
            parse_mode="HTML",
        )
        return

    indices = _parse_slide_indices(text)
    if not indices:
        await message.answer("Не нашёл номера слайдов в запросе.")
        return

    if is_keep:
        keep_set = set(indices)
        to_remove = [i for i in range(1, total + 1) if i not in keep_set]
    else:
        to_remove = indices

    if not to_remove:
        await message.answer("Нечего удалять — все указанные слайды уже есть или их нет.")
        return

    import asyncio as _asyncio
    new_bytes = await _asyncio.to_thread(remove_slides, pptx_bytes, to_remove)
    new_total = slide_count(new_bytes)

    await state.update_data(pb_pptx=new_bytes)

    doc = BufferedInputFile(new_bytes, filename="presentation.pptx")
    await message.answer_document(
        doc,
        caption=f"🧩 <b>Обновлено: {new_total} слайдов</b>",
        parse_mode="HTML",
    )
    await message.answer(
        "Можно редактировать дальше или забирать:",
        reply_markup=_edit_keyboard(),
    )


@router.callback_query(F.data == "pb_get_pdf")
async def cb_pb_get_pdf(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    pptx_bytes: bytes = data.get("pb_pptx", b"")
    if not pptx_bytes:
        await callback.answer("Нет данных для конвертации.", show_alert=True)
        return

    status = await callback.message.answer("⏳ Конвертирую в PDF...")
    await callback.answer()

    try:
        pdf_bytes = await pptx_to_pdf(pptx_bytes)
        await status.delete()
        doc = BufferedInputFile(pdf_bytes, filename="presentation.pdf")
        await callback.message.answer_document(
            doc,
            caption="📄 <b>Готово</b>",
            parse_mode="HTML",
        )
        await state.clear()
        await callback.message.answer(
            "Нужно что-то ещё?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu"),
            ]]),
        )
    except Exception as exc:
        await status.edit_text(f"❌ Ошибка конвертации: {exc}")


@router.callback_query(F.data == "pb_done")
async def cb_pb_done(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text(
        WELCOME, parse_mode="HTML",
        reply_markup=_main_menu(callback.from_user.id),
    )
    await callback.answer()


@router.callback_query(F.data == "pb_cancel")
async def cb_pb_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text(
        WELCOME, parse_mode="HTML",
        reply_markup=_main_menu(callback.from_user.id),
    )
    await callback.answer()


# ── AI-ассистент ────────────────────────────────────────────────────────────

@router.callback_query(F.data == "ai_ask")
async def cb_ai_ask(callback: CallbackQuery, state: FSMContext) -> None:
    if not config.AI_ENABLED:
        await callback.answer("AI-ассистент временно недоступен.", show_alert=True)
        return
    await state.set_state(AIChat.waiting)
    await callback.message.edit_text(
        "🤖 <b>AI-ассистент Ideco</b>\n\n"
        "Задайте вопрос — отвечу строго на основе документации и маркетинговых материалов.\n\n"
        "<i>Например: Какие системные требования у Ideco NGFW? "
        "Чем отличается от Fortigate? Какие лицензии есть?</i>\n\n"
        "Напишите «отмена» для выхода.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад", callback_data="ai_cancel")]
        ]),
    )
    await callback.answer()


@router.callback_query(F.data == "ai_cancel")
async def cb_ai_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.message.edit_text(
        WELCOME, parse_mode="HTML",
        reply_markup=_main_menu(callback.from_user.id),
    )
    await callback.answer()


@router.message(AIChat.waiting, F.text)
async def ai_answer(message: Message, state: FSMContext) -> None:
    query = message.text.strip()
    if query.lower() in ("отмена", "/cancel", "cancel"):
        await state.clear()
        await message.answer(WELCOME, parse_mode="HTML", reply_markup=_main_menu(message.from_user.id))
        return

    if not _ai_allowed(message.from_user.id):
        await message.answer(f"⏳ Слишком много запросов. Подождите немного и попробуйте снова.")
        return

    thinking = await message.answer("🤔 Анализирую материалы...")
    result = await ai_ask(query)
    await thinking.delete()

    await message.answer(md_to_html(result.text), parse_mode="HTML")
    await message.answer(
        "Задать ещё вопрос или вернуться в меню?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🤖 Ещё вопрос", callback_data="ai_ask")],
            [InlineKeyboardButton(text="◀️ В главное меню", callback_data="ai_cancel")],
        ]),
    )


# ── Отправка файлов ─────────────────────────────────────────────────────────

async def _send_group(message: Message, artifacts: list[Artifact]) -> None:
    first = artifacts[0]
    caption = (
        f"<b>{first.title}</b>\n"
        f"📁 {CATEGORY_LABEL.get(first.type, first.type)}"
        + (f" | {first.vendor}" if first.vendor else "")
        + f"\nВерсия: {first.version}"
    )

    if len(artifacts) == 1:
        await _send_single(message, artifacts[0], caption)
    else:
        await _send_media_group(message, artifacts, caption)

    await message.answer(
        "Нужно что-то ещё?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="◀️ В главное меню", callback_data="menu")
        ]]),
    )



async def _send_single(message: Message, artifact: Artifact, caption: str) -> None:
    if artifact.file_id:
        await message.answer_document(artifact.file_id, caption=caption, parse_mode="HTML")
        return
    doc = FSInputFile(artifact.file_path)
    sent = await message.answer_document(doc, caption=caption, parse_mode="HTML")
    if sent.document:
        set_file_id(artifact.id, sent.document.file_id)


async def _send_media_group(message: Message, artifacts: list[Artifact], caption: str) -> None:
    media = []
    for i, a in enumerate(artifacts):
        file = a.file_id if a.file_id else FSInputFile(a.file_path)
        item: dict = {"type": "document", "media": file}
        if i == 0:
            item["caption"] = caption
            item["parse_mode"] = "HTML"
        media.append(item)

    sent_messages = await message.answer_media_group(media=media)

    for i, a in enumerate(artifacts):
        if not a.file_id and i < len(sent_messages):
            msg = sent_messages[i]
            if msg.document:
                set_file_id(a.id, msg.document.file_id)


# ── Утилиты ─────────────────────────────────────────────────────────────────

def _group_key(a: Artifact) -> str:
    return f"{a.type}|{a.vendor or ''}|{a.title.lower().strip()}"


def _group_artifacts(artifacts: list[Artifact]) -> list[list[Artifact]]:
    groups: dict[str, list[Artifact]] = {}
    for a in artifacts:
        groups.setdefault(_group_key(a), []).append(a)
    return list(groups.values())


def _parse_slide_indices(text: str) -> list[int]:
    """Extract 1-based slide numbers from text like 'убери 3, 5, 7-9'."""
    indices: set[int] = set()
    for m in re.finditer(r'(\d+)\s*[-–]\s*(\d+)', text):
        indices.update(range(int(m.group(1)), int(m.group(2)) + 1))
    remaining = re.sub(r'\d+\s*[-–]\s*\d+', '', text)
    for m in re.finditer(r'\d+', remaining):
        indices.add(int(m.group()))
    return sorted(indices)


def _group_button_label(group: list[Artifact]) -> str:
    a = group[0]
    formats = "/".join(Path(x.file_path).suffix.lstrip(".").upper() for x in group)
    label = a.title
    if a.vendor:
        label = f"{a.vendor} — {label}"
    if formats:
        label += f" [{formats}]"
    return label[:64]
