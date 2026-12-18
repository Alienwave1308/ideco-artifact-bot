"""User-facing progress from authorized summaries; never a release decision."""

from hashlib import sha256
import json

# Only fixed text is displayed. Exception messages and raw error codes stay out
# of these explanations; the technical queue states keep their original meaning.
CAUSES = {
    "budget_exceeded": ("budget_paused", "Доступного бюджета недостаточно для следующего вызова.", "Проверьте бюджет с администратором и продолжите после изменения лимита.", True),
    "api_capacity_busy": ("capacity_paused", "Все доступные API-слоты заняты.", "Дождитесь завершения текущих вызовов, затем продолжите задание.", True),
    "budget_period_missing": ("configuration", "Бюджет на текущий период ещё не настроен.", "Обратитесь к администратору для настройки бюджета.", True),
    "job_call_limit": ("blocked", "Достигнут предел API-вызовов этого задания.", "Обратитесь к администратору для проверки причин; повтор этапа не увеличивает предел.", False),
    "agent_not_configured": ("configuration", "Обязательный агент ещё не подключён.", "Администратору нужно подключить и проверить агента.", True),
    "official_master_not_supplied": ("configuration", "Не предоставлена официальная мастер-презентация.", "Передайте администратору утверждённый мастер.", True),
    "renderer_not_configured": ("configuration", "Сервис сборки файлов ещё не настроен.", "Обратитесь к администратору для настройки сборки.", True),
    "jira_review_not_configured": ("configuration", "Сервис продуктового ревью ещё не настроен.", "Администратору нужно подключить согласованный сервис ревью.", True),
    "outbound_policy_not_approved": ("configuration", "Политика передачи данных не утверждена.", "Нужно согласование владельца данных и ИБ.", True),
    "corpus_not_approved_for_provider": ("configuration", "Передача выбранных источников провайдеру не согласована.", "Согласуйте источники с владельцем данных.", True),
    "unsafe_input_quarantined": ("quarantined", "Входной материал требует проверки безопасности.", "Обратитесь к администратору; материал нельзя отправлять агентам до проверки.", False),
    "unsafe_office_relationship": ("quarantined", "В файле обнаружены небезопасные внешние связи.", "Передайте безопасную копию материала на повторную проверку.", False),
    "no_relevant_sources": ("sources_required", "В выбранных источниках нет подходящих фрагментов.", "Создайте задание с подходящими разрешёнными источниками.", False),
    "source_or_membership_changed": ("sources_required", "Доступ к источникам изменился.", "Проверьте доступ и создайте задание с актуальными источниками.", False),
    "manual_revision_required": ("needs_revision", "Материал требует исправлений.", "Исправьте черновик и сохраните новую версию для повторных проверок.", False),
    "invalid_agent_output": ("technical_error", "Ответ агента не прошёл проверку формата или доказательств.", "Передайте администратору номер задания для проверки агента.", True),
    "renderer_timeout": ("technical_error", "Сборка файла не завершилась за отведённое время.", "Обратитесь к администратору; после устранения причины можно повторить этап.", True),
    "container_renderer_timeout": ("technical_error", "Сборка файла не завершилась за отведённое время.", "Обратитесь к администратору; после устранения причины можно повторить этап.", True),
    "renderer_failed": ("technical_error", "Не удалось собрать файл.", "Передайте администратору номер задания для проверки сборки.", True),
    "release_not_enabled": ("release_blocked", "Выдача материалов ещё не включена.", "Дождитесь допуска рабочего конвейера администратором.", False),
    "jira_review_not_releasable": ("release_blocked", "Тестовое или устаревшее согласование не разрешает выдачу.", "Нужны действующие согласования для этой версии и точных файлов.", False),
    "synthetic_knowledge_source": ("release_blocked", "Источник содержит тестовый ответ эксперта.", "Для рабочего выпуска нужен утверждённый источник.", False),
    "newer_material_version_exists": ("needs_revision", "У материала появилась более новая версия.", "Продолжите работу в задании новой версии.", False),
}
LABELS = {
    "budget_paused":"Пауза по бюджету", "capacity_paused":"Ожидаем свободный API-слот", "resuming":"Продолжаем проверки",
    "queued":"В очереди", "running":"Выполняется", "succeeded":"Завершено",
    "cancelled":"Отменено", "failed":"Техническая ошибка", "needs_reconciliation":"Нужна сверка расходов",
    "waiting_review":"Ожидаем согласования", "needs_input":"Есть вопросы продакту",
    "needs_revision":"Нужны правки", "configuration":"Нужна настройка",
    "quarantined":"Материал на проверке безопасности", "sources_required":"Нужны источники",
    "technical_error":"Техническая ошибка", "release_blocked":"Выдача недоступна", "blocked":"Нужна проверка",
}
REVIEW_TEXT = {
    "approved": ("resuming", "Согласование получено для текущей фазы.", "Конвейер продолжит обязательные проверки; повторный запуск не требуется."),
    "pending": ("waiting_review", "Ожидаем ревьюера или подтверждение продакта.", "Дождитесь согласования. Повторный запуск не требуется."),
    "needs_input": ("needs_input", "Ревьюер задал вопрос продакту.", "Откройте вопросы и правки; ответ должен поступить от продакта."),
    "needs_revision": ("needs_revision", "Ревьюер запросил новую версию материала.", "Откройте вопросы и правки, проверьте исправленный файл и примите новую версию."),
    "rejected": ("needs_revision", "Материал отклонён на ревью.", "Посмотрите замечания и подготовьте новую версию."),
    "expired": ("blocked", "Срок ожидания согласования истёк.", "Обратитесь к администратору для нового цикла согласования."),
    "quarantined": ("quarantined", "Результат ревью требует проверки безопасности.", "Обратитесь к администратору; согласование не разрешает выдачу."),
    "cancelled": ("blocked", "Ревью этой версии отменено.", "Продолжите работу в задании актуальной версии."),
}
DEFAULT = ("blocked", "Обязательный этап не завершён.", "Передайте администратору номер задания для проверки причины.", False)


def failure_reason(code):
    if code.startswith("jira_review_"):
        state = code.removeprefix("jira_review_")
        if state in REVIEW_TEXT:
            return REVIEW_TEXT[state][1]
    return CAUSES.get(code, DEFAULT)[1]


def present_job(job, reviews=(), *, result_unavailable=False):
    status = job["status"]
    review_id = None
    retry = False
    poll = status in {"queued", "running"}
    reason, next_action = "", ""
    state = status if status in LABELS else "blocked"
    if status == "blocked":
        step = next((s for s in job["steps"] if s["status"] == "blocked"), {})
        code = step.get("error_code") or ""
        review = reviews[-1] if reviews else None
        review_state = review["state"] if review else code.removeprefix("jira_review_")
        if code.startswith("jira_review_") and review_state in REVIEW_TEXT:
            state, reason, next_action = REVIEW_TEXT[review_state]
            review_id = str(review["id"]) if review else None
            poll = review_state in {"pending", "needs_input", "needs_revision", "approved"}
        else:
            state, reason, next_action, retry = CAUSES.get(code, DEFAULT)
    elif status == "needs_reconciliation":
        reason = "Исход API-вызова пока не подтверждён; резерв сохранён."
        next_action = "Администратору нужно сверить расход. Повторный вызов до сверки не начнётся."
    elif status == "failed":
        reason = "Не удалось завершить этап."
        next_action = "Передайте администратору номер задания; не повторяйте платный вызов без проверки его исхода."
    elif status == "cancelled":
        reason = "Задание отменено; выдача остановлена."
        next_action = "При необходимости создайте новое задание."
    elif status == "queued":
        reason = "Задание сохранено и ожидает свободного исполнителя."
        next_action = "Состояние обновится автоматически."
    elif status == "running":
        reason = "Конвейер выполняет текущий этап."
        next_action = "Состояние обновится автоматически."
    if result_unavailable:
        state, reason, next_action, retry = ("release_blocked", "Материал больше не имеет действующего допуска к выдаче.",
                                            "Проверьте актуальную версию, источники и обязательные согласования.", False)
        poll = False
    refresh = {"status":status,"cancel":job.get("cancel_requested",False),
               "steps":[(s["step_key"],s["status"],s["attempts"],s.get("error_code")) for s in job["steps"]],
               "reviews":[(str(r["id"]),r["state"]) for r in reviews] if status == "blocked" else []}
    return {"state":state,"label":LABELS[state],"reason":reason,"next_action":next_action,
            "retry":retry,"poll":poll,"review_id":review_id,
            "refresh_token":sha256(json.dumps(refresh,sort_keys=True).encode()).hexdigest()}
