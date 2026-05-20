"""
VK Max bot adapter.
API: https://botapi.max.ru  |  Docs: https://dev.max.ru/docs
Auth: заголовок  Authorization: <token>  (без Bearer)
"""

import asyncio
import json
import logging
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path

import aiohttp

import config
from catalog.db import (
    search_artifacts, get_artifact, set_file_id, is_new_user,
    list_by_type, list_by_type_vendor, list_vendors, add_artifact,
)
from storage.files import save_file
from ai.assistant import ask as ai_ask

log = logging.getLogger(__name__)

MAX_API = "https://botapi.max.ru"

_upload_sessions: dict[int, dict] = {}
_ai_sessions: set[int] = set()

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

UPLOAD_PROMPT = (
    "📤 Загрузка артефакта\n\n"
    "Отправьте файл (PDF, PPTX, DOCX, XLSX, EML, до 50 МБ).\n\n"
    "Напишите «отмена» для выхода."
)

META_PROMPT = (
    "Введите метаданные:\n"
    "тип | вендор | название | описание | теги\n\n"
    "Пример:\n"
    "battle-card | CheckPoint | Баттл-карта vs CheckPoint | | ngfw\n\n"
    "Типы: battle-card, presentation, leaflet, other, buyers-guide, spec-sheet, compliance\n"
    "Вендор и описание можно оставить пустыми.\n"
    "Напишите «отмена» для выхода."
)


class MaxApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        super().__init__(f"{status} {code}: {message}")

ONBOARDING = (
    "Добро пожаловать в базу маркетинговых материалов Ideco!\n\n"
    "Здесь вы найдёте всё для работы с клиентами: баттл-карты, презентации, "
    "листовки, шаблоны писем и многое другое.\n\n"
    "Как пользоваться:\n\n"
    "📌 Кнопками — выберите нужный раздел в меню.\n\n"
    "🔍 Поиском — напишите что ищете, например:\n"
    "• баттл-карта Fortinet\n"
    "• презентация для промышленности\n\n"
    "Если нужного материала нет — обратитесь в отдел маркетинга."
)

CATEGORIES = [
    ("battle-card",  "⚔️ Баттл-карты"),
    ("presentation", "🖥️ Презентации"),
    ("leaflet",      "📄 Листовки"),
    ("other",        "✉️ Шаблоны писем"),
    ("buyers-guide", "📖 Buyers Guide"),
    ("spec-sheet",   "📊 ТТХ / Спецификации"),
    ("compliance",   "📜 Нормативная база"),
]
CAT_LABEL = dict(CATEGORIES)


class MaxBot:
    def __init__(self, token: str) -> None:
        self._token = token
        self._marker = 0
        self._session: aiohttp.ClientSession | None = None

    # ── HTTP-методы ──────────────────────────────────────────────────────────

    def _headers(self) -> dict:
        return {"Authorization": self._token, "Content-Type": "application/json"}

    async def _get(self, path: str, **params) -> dict:
        async with self._session.get(f"{MAX_API}{path}", params=params,
                                     headers=self._headers()) as r:
            r.raise_for_status()
            return await r.json()

    async def _post(self, path: str, body: dict, **params) -> dict:
        async with self._session.post(f"{MAX_API}{path}", json=body,
                                      params=params, headers=self._headers()) as r:
            if not r.ok:
                text = await r.text()
                log.error("Max POST %s params=%s → %s: %s", path, params, r.status, text)
                try:
                    err = json.loads(text)
                    raise MaxApiError(r.status, err.get("code", ""), err.get("message", text))
                except (json.JSONDecodeError, KeyError):
                    r.raise_for_status()
            return await r.json()

    async def _patch(self, path: str, body: dict, **params) -> dict:
        async with self._session.patch(f"{MAX_API}{path}", json=body,
                                       params=params, headers=self._headers()) as r:
            if not r.ok:
                text = await r.text()
                log.warning("Max PATCH %s params=%s → %s: %s", path, params, r.status, text)
                r.raise_for_status()
            return await r.json()

    async def _delete(self, path: str, **params) -> None:
        async with self._session.delete(f"{MAX_API}{path}",
                                        params=params, headers=self._headers()) as r:
            if not r.ok:
                text = await r.text()
                log.debug("Max DELETE %s → %s: %s", path, r.status, text)

    # ── Публичные методы ─────────────────────────────────────────────────────

    async def send_text(self, chat_id: int, text: str,
                        buttons: list[list[dict]] | None = None) -> None:
        body: dict = {"text": text}
        if buttons:
            body["attachments"] = [_keyboard_attachment(buttons)]
        await self._post("/messages", body, chat_id=chat_id)

    async def send_file(self, chat_id: int, file_path: str, caption: str = "") -> None:
        """Загружает файл на Max и отправляет в чат."""
        file_token = await self._upload_file(file_path)
        if not file_token:
            await self.send_text(chat_id, f"⚠️ Не удалось отправить файл: {Path(file_path).name}")
            return
        body: dict = {
            "attachments": [{"type": "file", "payload": {"token": file_token}}],
        }
        if caption:
            body["text"] = caption
        for attempt in range(6):
            try:
                await self._post("/messages", body, chat_id=chat_id)
                return
            except MaxApiError as e:
                if e.code == "attachment.not.ready" and attempt < 5:
                    wait = 2 * (attempt + 1)
                    log.info("Max: file not ready, retry %d/5 in %ds", attempt + 1, wait)
                    await asyncio.sleep(wait)
                else:
                    raise

    async def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            await self._post("/answers", {"notification": text}, callback_id=callback_id)
        except Exception as e:
            log.debug("Max answer_callback error (non-critical): %s", e)

    async def edit_message(self, msg_id: str, chat_id: int, text: str,
                           buttons: list[list[dict]] | None = None) -> None:
        body: dict = {"text": text}
        if buttons:
            body["attachments"] = [_keyboard_attachment(buttons)]
        try:
            await self._patch("/messages", body, message_id=msg_id)
        except Exception as e:
            log.warning("Max: edit failed (%s), sending new message", e)
            await self.send_text(chat_id, text, buttons=buttons)

    async def delete_message(self, msg_id: str) -> None:
        try:
            await self._delete("/messages", message_id=msg_id)
        except Exception as e:
            log.debug("Max delete_message non-critical: %s", e)

    async def _edit_or_send(self, msg_id: str | None, chat_id: int, text: str,
                            buttons: list[list[dict]] | None = None) -> None:
        if msg_id:
            await self.edit_message(msg_id, chat_id, text, buttons)
        else:
            await self.send_text(chat_id, text, buttons=buttons)

    async def _send_loading(self, chat_id: int) -> str | None:
        try:
            result = await self._post("/messages", {"text": "⏳ Загружаю файл, подождите..."}, chat_id=chat_id)
            return result.get("body", {}).get("mid")
        except Exception as e:
            log.debug("Max: could not send loading msg: %s", e)
            return None

    # ── Upload ───────────────────────────────────────────────────────────────

    async def _upload_file(self, file_path: str) -> str | None:
        # Шаг 1: получить URL для загрузки
        try:
            data = await self._post("/uploads", {}, type="file")
            upload_url = data["url"]
        except Exception as e:
            log.error("Max: upload URL error: %s", e)
            return None

        # Шаг 2: загрузить файл
        try:
            with open(file_path, "rb") as f:
                form = aiohttp.FormData()
                form.add_field("data", f, filename=Path(file_path).name)
                async with self._session.post(upload_url, data=form) as r:
                    r.raise_for_status()
                    result = await r.json()
                    return result.get("token")
        except Exception as e:
            log.error("Max: file upload error %s: %s", file_path, e)
            return None

    # ── Polling loop ─────────────────────────────────────────────────────────

    async def run(self) -> None:
        async with aiohttp.ClientSession() as session:
            self._session = session
            log.info("Max bot started (polling)")
            while True:
                try:
                    await self._poll_once()
                except aiohttp.ClientError as e:
                    log.error("Max poll network error: %s", e)
                    await asyncio.sleep(5)
                except Exception as e:
                    log.error("Max poll error: %s", e)
                    await asyncio.sleep(5)

    async def _poll_once(self) -> None:
        data = await self._get("/updates", marker=self._marker, timeout=25, limit=100)
        self._marker = data.get("marker", self._marker)
        for update in data.get("updates", []):
            try:
                await self._dispatch(update)
            except Exception as e:
                log.error("Max dispatch error: %s", e)

    # ── Роутер событий ───────────────────────────────────────────────────────

    async def _dispatch(self, update: dict) -> None:
        utype = update.get("update_type")
        log.debug("Max update: %s", update)
        if utype == "message_created":
            await self._on_message(update["message"])
        elif utype == "message_callback":
            await self._on_callback(update["callback"], update.get("message", {}))
        else:
            log.info("Max unknown update_type=%s keys=%s", utype, list(update.keys()))

    async def _on_message(self, msg: dict) -> None:
        chat_id = msg["recipient"]["chat_id"]
        user_id = msg["sender"]["user_id"]
        text = (msg.get("body") or {}).get("text", "").strip()
        attachments = (msg.get("body") or {}).get("attachments", [])

        # Admin upload state machine
        session = _upload_sessions.get(user_id)
        if session:
            if session["state"] == "waiting_file":
                file_att = next((a for a in attachments if a.get("type") == "file"), None)
                if file_att:
                    await self._handle_upload_file(chat_id, user_id, file_att)
                elif text.lower() in ("отмена", "/cancel", "cancel"):
                    _upload_sessions.pop(user_id, None)
                    await self.send_text(chat_id, "Загрузка отменена.")
                    await self._send_main_menu(chat_id, user_id)
                else:
                    await self.send_text(chat_id,
                                         "Пожалуйста, отправьте файл. Напишите «отмена» для выхода.")
                return
            elif session["state"] == "waiting_meta":
                if text.lower() in ("отмена", "/cancel", "cancel"):
                    Path(session.get("tmp_path", "")).unlink(missing_ok=True)
                    _upload_sessions.pop(user_id, None)
                    await self.send_text(chat_id, "Загрузка отменена.")
                    await self._send_main_menu(chat_id, user_id)
                elif text:
                    await self._handle_upload_meta(chat_id, user_id, text)
                else:
                    await self.send_text(chat_id, "Введите метаданные текстом.")
                return

        # AI-chat mode
        if user_id in _ai_sessions:
            if text.lower() in ("отмена", "/cancel", "cancel"):
                _ai_sessions.discard(user_id)
                await self._send_main_menu(chat_id, user_id)
            else:
                await self._handle_ai_question(chat_id, user_id, text)
            return

        if not text:
            return

        if text in ("/start", "/begin", "start"):
            if is_new_user(int(user_id)):
                await self.send_text(chat_id, ONBOARDING)
            await self._send_main_menu(chat_id, user_id)
            return

        results = search_artifacts(text)
        if not results:
            await self.send_text(chat_id, "Ничего не найдено. Попробуйте другой запрос.")
            await self._send_main_menu(chat_id, user_id)
            return

        groups = _group_artifacts(results)
        if len(groups) == 1:
            await self._send_group(chat_id, groups[0])
        else:
            buttons = [
                [{"text": _group_label(g),
                  "type": "callback",
                  "payload": "grp:" + ",".join(str(a.id) for a in g)}]
                for g in groups[:10]
            ]
            await self.send_text(chat_id,
                                 f"Найдено {len(groups)} документов. Выберите нужный:",
                                 buttons=buttons)

    async def _on_callback(self, cb: dict, msg: dict) -> None:
        callback_id = cb["callback_id"]
        chat_id = msg.get("recipient", {}).get("chat_id")
        user_id = cb.get("user", {}).get("user_id")
        data = cb.get("payload", "")
        msg_id = msg.get("body", {}).get("mid")

        await self.answer_callback(callback_id)

        if not chat_id:
            return

        if data == "menu":
            await self._edit_or_send(msg_id, chat_id,
                                     "Выберите раздел или напишите что ищете:",
                                     buttons=self._main_menu_buttons(user_id))

        elif data == "ai_ask":
            if not config.AI_ENABLED:
                await self.send_text(chat_id, "AI-ассистент временно недоступен.")
                return
            _ai_sessions.add(user_id)
            await self._edit_or_send(
                msg_id, chat_id,
                "🤖 AI-ассистент Ideco\n\n"
                "Задайте вопрос — отвечу строго на основе документации и маркетинговых материалов.\n\n"
                "Например: Какие системные требования? Чем отличается от Fortigate?\n\n"
                "Напишите «отмена» для выхода.",
                buttons=[[{"text": "◀️ Отмена", "type": "callback", "payload": "ai_cancel"}]],
            )

        elif data == "ai_cancel":
            _ai_sessions.discard(user_id)
            await self._edit_or_send(msg_id, chat_id,
                                     "Выберите раздел или напишите что ищете:",
                                     buttons=self._main_menu_buttons(user_id))

        elif data == "admin_upload":
            if user_id not in config.MAX_ADMIN_IDS:
                return
            _upload_sessions[user_id] = {"state": "waiting_file"}
            await self._edit_or_send(msg_id, chat_id, UPLOAD_PROMPT)

        elif data.startswith("cat:"):
            type_ = data[4:]
            if type_ == "battle-card":
                vendors = list_vendors(type_)
                buttons = [[{"text": v, "type": "callback",
                             "payload": f"ven:{type_}:{v}"}] for v in vendors]
                buttons.append([{"text": "◀️ Назад", "type": "callback", "payload": "menu"}])
                await self._edit_or_send(msg_id, chat_id,
                                         "⚔️ Баттл-карты — выберите конкурента:",
                                         buttons=buttons)
            else:
                artifacts = list_by_type(type_)
                groups = _group_artifacts(artifacts)
                buttons = [
                    [{"text": _group_label(g), "type": "callback",
                      "payload": "grp:" + ",".join(str(a.id) for a in g)}]
                    for g in groups[:15]
                ]
                buttons.append([{"text": "◀️ Назад", "type": "callback", "payload": "menu"}])
                label = CAT_LABEL.get(type_, type_)
                await self._edit_or_send(msg_id, chat_id, f"{label}:", buttons=buttons)

        elif data.startswith("ven:"):
            _, type_, vendor = data.split(":", 2)
            artifacts = list_by_type_vendor(type_, vendor)
            groups = _group_artifacts(artifacts)
            if len(groups) == 1:
                await self.delete_message(msg_id)
                await self._send_group(chat_id, groups[0])
            else:
                buttons = [
                    [{"text": _group_label(g), "type": "callback",
                      "payload": "grp:" + ",".join(str(a.id) for a in g)}]
                    for g in groups
                ]
                buttons.append([{"text": "◀️ Назад", "type": "callback",
                                  "payload": f"cat:{type_}"}])
                await self._edit_or_send(msg_id, chat_id, f"⚔️ {vendor}:", buttons=buttons)

        elif data.startswith("grp:"):
            ids = [int(x) for x in data[4:].split(",")]
            artifacts = [get_artifact(i) for i in ids if get_artifact(i)]
            await self.delete_message(msg_id)
            await self._send_group(chat_id, artifacts)

    # ── Отправка файлов ──────────────────────────────────────────────────────

    async def _handle_ai_question(self, chat_id: int, user_id: int, query: str) -> None:
        if not config.AI_ENABLED:
            await self.send_text(chat_id, "AI-ассистент временно недоступен.")
            return
        if not _ai_allowed(user_id):
            await self.send_text(chat_id, "⏳ Слишком много запросов. Подождите немного и попробуйте снова.")
            return

        thinking_mid = None
        try:
            result_ref = await self._post("/messages", {"text": "🤔 Анализирую материалы..."}, chat_id=chat_id)
            thinking_mid = result_ref.get("body", {}).get("mid")
        except Exception:
            pass

        result = await ai_ask(query)

        if thinking_mid:
            await self.delete_message(thinking_mid)

        await self.send_text(chat_id, result.text)
        await self.send_text(
            chat_id,
            "Задать ещё вопрос или выйти?",
            buttons=[
                [{"text": "🤖 Ещё вопрос", "type": "callback", "payload": "ai_ask"}],
                [{"text": "◀️ В главное меню", "type": "callback", "payload": "ai_cancel"}],
            ],
        )

    async def _handle_upload_file(self, chat_id: int, user_id: int, attachment: dict) -> None:
        payload = attachment.get("payload", {})
        url = payload.get("url")
        filename = payload.get("name") or f"upload_{user_id}"

        ext = Path(filename).suffix.lower()
        if ext not in (".pdf", ".pptx", ".docx", ".xlsx", ".eml"):
            await self.send_text(chat_id,
                                 f"⚠️ Формат {ext or 'неизвестен'} не поддерживается.\n"
                                 "Допустимые: PDF, PPTX, DOCX, XLSX, EML")
            return

        if not url:
            await self.send_text(chat_id, "⚠️ Не удалось получить ссылку на файл.")
            return

        await self.send_text(chat_id, "⏳ Скачиваю файл...")
        try:
            async with self._session.get(url) as r:
                r.raise_for_status()
                content = await r.read()
        except Exception as e:
            log.error("Max admin: download error: %s", e)
            await self.send_text(chat_id, "⚠️ Ошибка скачивания. Попробуйте ещё раз.")
            return

        safe_filename = Path(filename).name
        with tempfile.NamedTemporaryFile(suffix=Path(safe_filename).suffix, delete=False) as tf:
            tf.write(content)
            tmp_path = tf.name

        _upload_sessions[user_id] = {"state": "waiting_meta", "tmp_path": tmp_path, "filename": safe_filename}
        await self.send_text(chat_id, f"✅ Файл получен: {filename}\n\n{META_PROMPT}")

    async def _handle_upload_meta(self, chat_id: int, user_id: int, text: str) -> None:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 3:
            await self.send_text(chat_id, "⚠️ Нужно минимум 3 части: тип | вендор | название")
            return

        type_ = parts[0].lower()
        valid_types = {t for t, _ in CATEGORIES}
        if type_ not in valid_types:
            await self.send_text(chat_id,
                                 f"⚠️ Неверный тип: {type_}\n"
                                 f"Допустимые: {', '.join(t for t, _ in CATEGORIES)}")
            return

        vendor = parts[1] if len(parts) > 1 else ""
        title = parts[2] if len(parts) > 2 else ""
        description = parts[3] if len(parts) > 3 else ""
        tags = parts[4] if len(parts) > 4 else ""

        session = _upload_sessions.pop(user_id)
        tmp_path = session["tmp_path"]
        filename = session["filename"]
        try:
            final_path = save_file(tmp_path, type_, vendor, filename)
            artifact_id = add_artifact(
                type_=type_, vendor=vendor, title=title,
                description=description, tags=tags,
                file_path=final_path, uploaded_by=user_id,
            )
            await self.send_text(chat_id, f"✅ Сохранено (ID: {artifact_id})\n{title}")
        except Exception as e:
            log.error("Max admin: save artifact error: %s", e)
            await self.send_text(chat_id, f"⚠️ Ошибка сохранения: {e}")
            _upload_sessions[user_id] = session
            return
        finally:
            Path(tmp_path).unlink(missing_ok=True)

        await self._send_main_menu(chat_id, user_id)

    def _main_menu_buttons(self, user_id: int | None = None) -> list[list[dict]]:
        buttons = []
        pair = []
        for type_, label in CATEGORIES:
            pair.append({"text": label, "type": "callback", "payload": f"cat:{type_}"})
            if len(pair) == 2:
                buttons.append(pair)
                pair = []
        if pair:
            buttons.append(pair)
        if config.AI_ENABLED:
            buttons.append([{"text": "🤖 Спросить AI", "type": "callback", "payload": "ai_ask"}])
        if user_id and user_id in config.MAX_ADMIN_IDS:
            buttons.append([{"text": "📤 Загрузка артефактов", "type": "callback",
                             "payload": "admin_upload"}])
        return buttons

    async def _send_main_menu(self, chat_id: int, user_id: int | None = None) -> None:
        await self.send_text(chat_id, "Выберите раздел или напишите что ищете:",
                             buttons=self._main_menu_buttons(user_id))

    async def _send_group(self, chat_id: int, artifacts: list) -> None:
        if not artifacts:
            return
        first = artifacts[0]
        caption = f"{first.vendor} — {first.title}" if first.vendor else first.title

        loading_mid = await self._send_loading(chat_id)
        try:
            for i, a in enumerate(artifacts):
                await self.send_file(chat_id, a.file_path, caption if i == 0 else "")
        finally:
            if loading_mid:
                await self.delete_message(loading_mid)

        back_btn = [[{"text": "◀️ В главное меню", "type": "callback", "payload": "menu"}]]
        await self.send_text(chat_id, "Нужно что-то ещё?", buttons=back_btn)


# ── Утилиты ──────────────────────────────────────────────────────────────────

def _group_key(a) -> str:
    return f"{a.type}|{a.vendor or ''}|{a.title.lower().strip()}"


def _group_artifacts(artifacts: list) -> list[list]:
    groups: dict[str, list] = {}
    for a in artifacts:
        groups.setdefault(_group_key(a), []).append(a)
    return list(groups.values())


def _group_label(group: list) -> str:
    a = group[0]
    formats = "/".join(Path(x.file_path).suffix.lstrip(".").upper() for x in group)
    label = f"{a.vendor} — {a.title}" if a.vendor else a.title
    return f"{label} [{formats}]"[:64] if formats else label[:64]


def _keyboard_attachment(buttons: list[list[dict]]) -> dict:
    """Формирует вложение-клавиатуру для Max API."""
    return {
        "type": "inline_keyboard",
        "payload": {"buttons": buttons},
    }
