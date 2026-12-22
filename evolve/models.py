"""🧬 Саморозвиток Minerva — побажання від LLM-чатів і людей → завдання на доробку (MD) → рішення людини → виконавець
Claude Code на ПК (гілка git) → людина зливає й оновлює сервер.

Логіка — evolve/services.py (побажання, рішення, виконавець), evolve/analysis.py (AI групує побажання в завдання, MD).
"""
from django.conf import settings
from django.db import models


class Wish(models.Model):
    """Одне побажання: що доробити, покращити, виправити — або ключовий механізм / критичний момент, який LLM
    помітила під час роботи. Той самий текст ще раз — не новий запис, а «просили N разів» (`times`)."""
    FEATURE, IMPROVE, BUG, MECHANISM, CRITICAL, DOCS = "feature", "improve", "bug", "mechanism", "critical", "docs"
    KINDS = [
        (FEATURE, "✨ Нова можливість"),
        (IMPROVE, "🛠 Покращення"),
        (BUG, "🐞 Помилка"),
        (MECHANISM, "⚙️ Ключовий механізм"),
        (CRITICAL, "⚠️ Критичний момент"),
        (DOCS, "📚 Гід / пояснення"),
    ]
    NEW, GROUPED, REJECTED, DONE = "new", "grouped", "rejected", "done"
    STATUSES = [
        (NEW, "🆕 Нове"),
        (GROUPED, "📦 У завданні"),
        (REJECTED, "✕ Відхилено"),
        (DONE, "✅ Зроблено"),
    ]
    MCP, AGENT, MANUAL, API = "mcp", "agent", "manual", "api"
    SOURCES = [
        (MCP, "🔌 LLM-чат через MCP"),
        (AGENT, "🤖 Агент Minerva"),
        (API, "🔗 REST API"),
        (MANUAL, "✍️ Людина"),
    ]

    title = models.CharField("Що зробити (коротко)", max_length=200)
    text = models.TextField("Опис", blank=True)
    kind = models.CharField("Вид", max_length=12, choices=KINDS, default=IMPROVE)
    area = models.CharField("Розділ Minerva", max_length=60, blank=True,
                            help_text="Напр. sales, inventory, email, shipping — або своїми словами")
    where = models.TextField("Де виникло", blank=True,
                             help_text="Що робили, яка сторінка чи інструмент, чого забракло")
    example = models.TextField("Приклад / кроки", blank=True)
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=NEW, db_index=True)
    source = models.CharField("Звідки", max_length=10, choices=SOURCES, default=MANUAL)
    client = models.CharField("Програма", max_length=80, blank=True,
                              help_text="Назва MCP-клієнта (Claude, ChatGPT…) або завдання агента")
    api_key = models.ForeignKey("api.APIKey", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+", verbose_name="Ключ API")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+", verbose_name="Людина")
    times = models.PositiveIntegerField("Просили разів", default=1)
    fingerprint = models.CharField(max_length=64, db_index=True, editable=False, default="")
    spec = models.ForeignKey("Spec", null=True, blank=True, on_delete=models.SET_NULL, related_name="wishes",
                             verbose_name="Завдання")
    note = models.TextField("Примітка", blank=True, help_text="Чому відхилено, що вирішили")
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Побажання"
        verbose_name_plural = "💡 Побажання до Minerva"
        ordering = ["-updated_at"]

    def __str__(self):
        return f"#{self.pk} {self.title}"

    @property
    def kind_icon(self) -> str:
        return dict(self.KINDS).get(self.kind, "").split(" ")[0]


class Spec(models.Model):
    """Завдання на доробку: коротко що й навіщо, що буде впроваджено, ризик і повне MD-завдання для Claude Code.
    Людина: ✅ прийняти (у чергу виконавця) / ✕ відхилити / 📋 скопіювати MD (реалізувати в чаті Claude Code)."""
    DRAFT, READY, APPROVED, RUNNING, DONE, FAILED, REJECTED, MANUAL, MERGED = (
        "draft", "ready", "approved", "running", "done", "failed", "rejected", "manual", "merged")
    STATUSES = [
        (DRAFT, "✏️ Чернетка"),
        (READY, "👀 Чекає рішення"),
        (APPROVED, "✅ Прийнято — у черзі виконавця"),
        (RUNNING, "⚙️ Виконується"),
        (DONE, "🏁 Готово на гілці — перевірте"),
        (FAILED, "⚠️ Не вдалося"),
        (REJECTED, "✕ Відхилено"),
        (MANUAL, "📋 Передано в чат Claude Code"),
        (MERGED, "🚀 Впроваджено"),
    ]
    LOW, MEDIUM, HIGH, CRITICAL = "low", "medium", "high", "critical"
    RISKS = [
        (LOW, "🟢 Низький"),
        (MEDIUM, "🟡 Середній"),
        (HIGH, "🟠 Високий"),
        (CRITICAL, "🔴 Критичний — лише вручну"),
    ]
    BUILD_MODELS = [                       # ID моделей — evolve/build_model.IDS
        ("auto", "🤖 Авто — Claude вирішить сам"),
        ("haiku", "Haiku 5.5 — дрібні зміни, найменше ліміту"),
        ("sonnet", "Sonnet 5.5 — звичайні завдання"),
        ("opus", "Opus 5.5 — складні завдання, найбільше ліміту"),
    ]

    title = models.CharField("Назва", max_length=200)
    summary = models.TextField("Коротко: що й навіщо", blank=True)
    changes = models.TextField("Що буде впроваджено", blank=True, help_text="По пункту в рядку")
    acceptance = models.TextField("Як перевірити, що готово", blank=True, help_text="По пункту в рядку")
    questions = models.TextField("Неясне / питання", blank=True, help_text="По пункту в рядку")
    areas = models.CharField("Розділи Minerva", max_length=200, blank=True,
                             help_text="Застосунки через кому: sales, inventory…")
    risk = models.CharField("Ризик", max_length=10, choices=RISKS, default=MEDIUM)
    risk_reasons = models.TextField("Чому такий ризик", blank=True)
    md = models.TextField("MD-завдання для Claude Code", blank=True)
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=READY, db_index=True)
    ai_model = models.CharField("Модель аналізу", max_length=40, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+", verbose_name="Хто склав")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+", verbose_name="Хто вирішив")
    decided_at = models.DateTimeField("Коли вирішено", null=True, blank=True)
    decision_note = models.TextField("Примітка до рішення", blank=True)
    # ── якою моделлю робити (evolve/build_model.py) ──
    build_model = models.CharField("Модель Claude для виконання", max_length=10, choices=BUILD_MODELS, default="auto")
    model_pick = models.CharField("Авто: що вибрав Claude", max_length=10, blank=True, default="")
    model_why = models.CharField("Авто: чому", max_length=500, blank=True, default="")
    model_used = models.CharField("Зроблено моделлю", max_length=60, blank=True, default="")
    # ── виконавець Claude Code на ПК (evolve/runner/evolve_runner.py) ──
    runner = models.CharField("Виконавець", max_length=80, blank=True)
    claimed_at = models.DateTimeField("Узято в роботу", null=True, blank=True)
    heartbeat_at = models.DateTimeField("Остання ознака роботи", null=True, blank=True)
    finished_at = models.DateTimeField("Закінчено", null=True, blank=True)
    attempts = models.PositiveSmallIntegerField("Спроб", default=0)
    branch = models.CharField("Гілка git", max_length=200, blank=True)
    commit = models.CharField("Коміт", max_length=64, blank=True)
    result = models.TextField("Що зробив Claude Code", blank=True)
    tests = models.TextField("Тести", blank=True)
    diffstat = models.TextField("Змінені файли", blank=True)
    log = models.TextField("Журнал", blank=True)
    cost_usd = models.DecimalField("Витрати, $", max_digits=8, decimal_places=4, default=0)
    # ── чи злито гілку в main: визначає виконавець за git (services.sync_states) ──
    merged_commit = models.CharField("Коміт у main", max_length=64, blank=True, default="")
    merged_at = models.DateTimeField("Злито в main", null=True, blank=True)
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name = "Завдання на доробку"
        verbose_name_plural = "🧾 Завдання на доробку"
        ordering = ["-updated_at"]

    def __str__(self):
        return f"#{self.pk} {self.title}"

    @property
    def risk_icon(self) -> str:
        return dict(self.RISKS).get(self.risk, "").split(" ")[0]

    def lines(self, field) -> list:
        return [ln.strip(" -•\t") for ln in str(getattr(self, field) or "").splitlines() if ln.strip(" -•\t")]


class EvolveSettings(models.Model):
    """Налаштування саморозвитку (один запис, pk=1)."""
    MODELS = [("claude-haiku-5-5", "Claude Haiku 5.5 — найдешевше"),
              ("claude-sonnet-5-5", "Claude Sonnet 5.5 — рекомендовано"),
              ("claude-opus-5-5", "Claude Opus 5.5 — найточніше")]
    enabled = models.BooleanField(
        "Приймати побажання від LLM", default=True,
        help_text="Інструмент suggest_improvement у MCP і агенті Minerva. Вимкнено — LLM про саморозвиток не "
                  "дізнаються, нові побажання не приймаються")
    daily_limit = models.PositiveSmallIntegerField(
        "Побажань на день від одного ключа / людини", default=40)
    prompt = models.TextField(
        "Що сказати LLM про саморозвиток", blank=True,
        help_text="Додається до інструкцій MCP-сервера. Порожньо — стандартний текст (evolve/services.PROMPT)")
    ai_model = models.CharField("Модель аналізу побажань", max_length=40, choices=MODELS,
                                default="claude-sonnet-5-5")
    VIA_RUNNER, VIA_API = "runner", "api"
    ANALYSIS_VIA = [(VIA_RUNNER, "Claude Code на ПК — підписка Claude"),
                    (VIA_API, "AI-ключ Minerva — оплата за API")]
    analysis_via = models.CharField(
        "Хто аналізує побажання", max_length=10, choices=ANALYSIS_VIA, default=VIA_RUNNER,
        help_text="Claude Code на ПК — аналіз бере той самий виконавець, на вашій підписці Claude (без оплати "
                  "за API), протягом 10 хв. AI-ключ Minerva — одразу на сервері, оплата за ключем Anthropic")
    runner_enabled = models.BooleanField(
        "Виконавець Claude Code може брати завдання", default=False,
        help_text="Скрипт evolve_runner.py на ПК розробки бере прийняті завдання й робить їх на окремій гілці git. "
                  "Вимкнено — прийняті завдання чекають, MD можна скопіювати й дати Claude Code вручну")
    runner_limit_pct = models.PositiveSmallIntegerField(
        "Скільки % ліміту підписки може взяти одне завдання", default=50,
        help_text="Claude Code сам повідомляє, яку частку п'ятигодинного ліміту підписки Claude уже використано. "
                  "Завдання, що взяло більше, виконавець зупиняє (зроблене лишається на гілці, «↺ Ще раз» "
                  "продовжить). 0 — без обмеження. Ліміт підписки вичерпано — завдання повертається в чергу й "
                  "продовжиться після скидання ліміту")
    runner_budget_usd = models.DecimalField(
        "Додаткове гальмо в $ (оцінка)", max_digits=6, decimal_places=2, default=0,
        help_text="Не гроші: на підписці Claude нічого не списується. Claude Code рахує, скільки це коштувало б за "
                  "цінами API, і зупиняється на цій сумі. Зазвичай не потрібне — є гальмо у відсотках. 0 — без")
    notify = models.BooleanField(
        "Повідомляти мене (лист і Telegram)", default=True,
        help_text="Завдання складено, виконавець закінчив або не зміг")
    runner_seen_at = models.DateTimeField("Виконавець звертався", null=True, blank=True)
    runner_name = models.CharField("Ім'я виконавця", max_length=80, blank=True)

    class Meta:
        verbose_name = "Налаштування саморозвитку"
        verbose_name_plural = "⚙️ Налаштування саморозвитку"

    def __str__(self):
        return "Налаштування саморозвитку Minerva"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class AnalysisRun(models.Model):
    """Аналіз побажань виконавцем Claude Code на ПК (підписка Claude, без інструментів): Minerva ставить у чергу,
    виконавець бере (`runner/claim/` → {analysis}), відповідає JSON (`runner/analysis/<pk>/report/`), Minerva
    перевіряє й складає завдання тими самими правилами (`analysis.make_specs`)."""
    QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
    STATUSES = [(QUEUED, "⏳ Чекає виконавця"), (RUNNING, "🧠 Аналізує Claude Code"), (DONE, "✓ Готово"),
                (FAILED, "⚠️ Не вдалося")]
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=QUEUED, db_index=True)
    wish_ids = models.JSONField("Побажання", default=list, blank=True)
    model = models.CharField("Модель", max_length=40, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+", verbose_name="Хто запустив")
    runner = models.CharField("Виконавець", max_length=80, blank=True)
    created_at = models.DateTimeField("Запущено", auto_now_add=True)
    claimed_at = models.DateTimeField("Узято", null=True, blank=True)
    finished_at = models.DateTimeField("Закінчено", null=True, blank=True)
    specs = models.JSONField("Складені завдання", default=list, blank=True)
    skipped = models.PositiveIntegerField("Не взято в завдання", default=0)
    error = models.TextField("Помилка", blank=True)
    cost_usd = models.DecimalField("Оцінка Claude Code, $", max_digits=8, decimal_places=4, null=True, blank=True)

    class Meta:
        ordering = ["-pk"]
        verbose_name = "Аналіз на ПК"
        verbose_name_plural = "Аналізи на ПК"

    def __str__(self):
        return f"Аналіз #{self.pk} · {self.get_status_display()}"
