import os
import tempfile
from pathlib import Path

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message

import config
from catalog.db import (
    add_artifact, replace_artifact, delete_artifact, retag_artifact,
    list_artifacts, get_artifact, set_file_id,
)
from storage.files import save_file

router = Router()


def is_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


class UploadStates(StatesGroup):
    waiting_file = State()
    waiting_meta = State()


class ReplaceStates(StatesGroup):
    waiting_id = State()
    waiting_file = State()


class RetagStates(StatesGroup):
    waiting_id = State()
    waiting_meta = State()


# ── /upload ─────────────────────────────────────────────────────────────────

@router.message(Command("upload"))
async def cmd_upload(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "Отправьте файл артефакта.\n\n"
        "После загрузки я попрошу метаданные в формате:\n"
        "<code>тип | вендор | название | описание | теги</code>\n\n"
        "Пример:\n"
        "<code>battle-card | fortinet | Баттл-карта Fortinet vs Cisco | Сравнение по цене и функционалу | ngfw,firewall,сравнение</code>",
        parse_mode="HTML",
    )
    await state.set_state(UploadStates.waiting_file)


ALLOWED_EXTENSIONS = {".pdf", ".pptx", ".docx", ".xlsx", ".eml"}


@router.message(UploadStates.waiting_file, F.document)
async def upload_file_received(message: Message, state: FSMContext) -> None:
    filename = message.document.file_name or ""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        await message.answer(
            f"⚠️ Формат <code>{ext or 'неизвестен'}</code> не поддерживается.\n"
            "Допустимые: PDF, PPTX, DOCX, XLSX, EML",
            parse_mode="HTML",
        )
        return
    await state.update_data(
        file_id=message.document.file_id,
        filename=os.path.basename(filename),
    )
    await message.answer(
        "Файл получен. Теперь введите метаданные:\n"
        "<code>тип | вендор | название | описание | теги</code>",
        parse_mode="HTML",
    )
    await state.set_state(UploadStates.waiting_meta)


@router.message(UploadStates.waiting_meta, F.text)
async def upload_meta_received(message: Message, state: FSMContext) -> None:
    parts = [p.strip() for p in message.text.split("|")]
    if len(parts) < 3:
        await message.answer("Нужно минимум 3 поля: тип | вендор | название")
        return

    type_ = parts[0]
    vendor = parts[1] if len(parts) > 1 else ""
    title = parts[2] if len(parts) > 2 else ""
    description = parts[3] if len(parts) > 3 else ""
    tags = parts[4] if len(parts) > 4 else ""

    data = await state.get_data()
    file_id_tg = data["file_id"]
    filename = data["filename"]

    # скачиваем файл на диск
    bot = message.bot
    file = await bot.get_file(file_id_tg)
    suffix = os.path.splitext(filename)[1]
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
        tmp = tf.name
    try:
        await bot.download_file(file.file_path, tmp)
        local_path = save_file(tmp, type_, vendor, filename)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass

    artifact_id = add_artifact(type_, vendor, title, description, tags, local_path, message.from_user.id)
    set_file_id(artifact_id, file_id_tg)

    await message.answer(
        f"Артефакт сохранён. ID: <b>{artifact_id}</b>\n"
        f"<b>{title}</b> [{type_} / {vendor}]",
        parse_mode="HTML",
    )
    await state.clear()


# ── /replace ────────────────────────────────────────────────────────────────

@router.message(Command("replace"))
async def cmd_replace(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /replace <id>")
        return
    try:
        artifact_id = int(args[1])
    except ValueError:
        await message.answer("ID должен быть числом.")
        return
    artifact = get_artifact(artifact_id)
    if not artifact:
        await message.answer(f"Артефакт {artifact_id} не найден.")
        return
    await state.update_data(artifact_id=artifact_id, filename=os.path.basename(artifact.file_path))
    await message.answer(f"Отправьте новый файл для <b>{artifact.title}</b> (v{artifact.version} → v{artifact.version + 1})", parse_mode="HTML")
    await state.set_state(ReplaceStates.waiting_file)


@router.message(ReplaceStates.waiting_file, F.document)
async def replace_file_received(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    artifact_id = data["artifact_id"]
    artifact = get_artifact(artifact_id)

    bot = message.bot
    file = await bot.get_file(message.document.file_id)
    suffix = os.path.splitext(message.document.file_name)[1]
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
        tmp = tf.name
    try:
        await bot.download_file(file.file_path, tmp)
        local_path = save_file(tmp, artifact.type, artifact.vendor or "",
                               os.path.basename(message.document.file_name))
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass

    replace_artifact(artifact_id, local_path, message.document.file_id)
    await message.answer(f"Артефакт {artifact_id} обновлён до v{artifact.version + 1}.")
    await state.clear()


# ── /list ────────────────────────────────────────────────────────────────────

@router.message(Command("list"))
async def cmd_list(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    artifacts = list_artifacts()
    if not artifacts:
        await message.answer("Каталог пуст.")
        return

    lines = []
    for a in artifacts:
        vendor_str = f" / {a.vendor}" if a.vendor else ""
        lines.append(f"<b>#{a.id}</b> [{a.type}{vendor_str}] {a.title} (v{a.version})")

    await message.answer("\n".join(lines), parse_mode="HTML")


# ── /delete ──────────────────────────────────────────────────────────────────

@router.message(Command("delete"))
async def cmd_delete(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /delete <id>")
        return
    try:
        artifact_id = int(args[1])
    except ValueError:
        await message.answer("ID должен быть числом.")
        return
    artifact = get_artifact(artifact_id)
    if not artifact:
        await message.answer(f"Артефакт {artifact_id} не найден.")
        return
    delete_artifact(artifact_id)
    await message.answer(f"Артефакт #{artifact_id} <b>{artifact.title}</b> удалён.", parse_mode="HTML")


# ── /retag ───────────────────────────────────────────────────────────────────

@router.message(Command("retag"))
async def cmd_retag(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.answer("Использование: /retag <id>")
        return
    try:
        artifact_id = int(args[1])
    except ValueError:
        await message.answer("ID должен быть числом.")
        return
    artifact = get_artifact(artifact_id)
    if not artifact:
        await message.answer(f"Артефакт {artifact_id} не найден.")
        return
    await state.update_data(artifact_id=artifact_id)
    await message.answer(
        f"Текущие метаданные #{artifact_id}:\n"
        f"Вендор: {artifact.vendor}\nТеги: {artifact.tags}\nОписание: {artifact.description}\n\n"
        "Введите новые метаданные:\n"
        "<code>вендор | теги | описание</code>",
        parse_mode="HTML",
    )
    await state.set_state(RetagStates.waiting_meta)


@router.message(RetagStates.waiting_meta, F.text)
async def retag_meta_received(message: Message, state: FSMContext) -> None:
    parts = [p.strip() for p in message.text.split("|")]
    data = await state.get_data()
    artifact_id = data["artifact_id"]
    vendor = parts[0] if len(parts) > 0 else ""
    tags = parts[1] if len(parts) > 1 else ""
    description = parts[2] if len(parts) > 2 else ""
    retag_artifact(artifact_id, vendor, tags, description)
    await message.answer(f"Метаданные артефакта #{artifact_id} обновлены.")
    await state.clear()
