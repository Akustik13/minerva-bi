"""
suppliers/models.py — 🏭 Постачальники: категорії, контактні особи, візитки й флаєри, історія, аналізи, запити (RFQ).

Сам постачальник — inventory.Supplier (картка в «📦 Склад → Постачальники»); тут — усе, що навколо нього.
Логіка — suppliers/services/*.py, сторінки — suppliers/admin.py і suppliers/admin_supplier.py (вбудовано в картку).
"""
import os
import uuid

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.utils import timezone


class SupplierCategory(models.Model):
    """Група постачальників: «Виробники кабелів», «Виробники плат», «Закупка компонентів»… Можна вкладати."""
    name = models.CharField("Назва", max_length=120, unique=True)
    icon = models.CharField("Значок", max_length=8, blank=True, default="🏭")
    # своя картинка замість емодзі (suppliers/icons.py: PNG до 128 px); емодзі лишається там, де картинки не буває
    icon_image = models.ImageField("Своя картинка", upload_to="supplier_categories/", blank=True, max_length=255)
    color = models.CharField("Колір", max_length=7, blank=True, default="#5b8def", help_text="#rrggbb")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="children",
                               verbose_name="Входить до")
    order = models.PositiveIntegerField("Порядок", default=100)
    description = models.TextField("Опис", blank=True, default="")
    request_template = models.CharField(
        "Форма запиту (RFQ)", max_length=20, blank=True, default="",
        help_text="Які поля пропонувати в запиті постачальникам цієї категорії (плати — стекап, шари…). "
                  "Порожньо — загальна форма.")
    is_active = models.BooleanField("Діє", default=True)

    class Meta:
        ordering = ["order", "name"]
        verbose_name = "Категорія постачальників"
        verbose_name_plural = "🗂 Категорії постачальників"

    def __str__(self):
        return f"{self.icon} {self.name}".strip()

    @property
    def icon_html(self):
        """Своя картинка, якщо є, інакше емодзі — для списків, плиток, форм (у тексті / <option> — лише емодзі)."""
        from django.utils.html import format_html
        if self.icon_image:
            return format_html('<img src="{}" alt="" class="sp-cat-img" style="width:1.3em;height:1.3em;'
                               'object-fit:contain;vertical-align:-0.3em;border-radius:3px">', self.icon_image.url)
        return format_html("{}", self.icon or "")

    @property
    def path(self) -> str:
        names, node, seen = [], self, set()
        while node is not None and node.pk not in seen:
            seen.add(node.pk)
            names.append(node.name)
            node = node.parent
        return " → ".join(reversed(names))


class SupplierContact(models.Model):
    """Контактна особа постачальника (у фірмі їх кілька: продаж, інженер, бухгалтерія…)."""
    SOURCES = [("manual", "вручну"), ("mail", "з листа"), ("card", "з візитки"), ("ai", "AI")]
    supplier = models.ForeignKey("inventory.Supplier", on_delete=models.CASCADE, related_name="contacts",
                                 verbose_name="Постачальник")
    name = models.CharField("Ім'я", max_length=200)
    position = models.CharField("Посада / відділ", max_length=200, blank=True, default="")
    email = models.EmailField("Email", blank=True, default="")
    phone = models.CharField("Телефон", max_length=60, blank=True, default="")
    mobile = models.CharField("Мобільний / WhatsApp / WeChat", max_length=80, blank=True, default="")
    notes = models.TextField("Нотатки", blank=True, default="")
    is_primary = models.BooleanField("Основний", default=False)
    is_active = models.BooleanField("Працює там", default=True)
    source = models.CharField("Звідки", max_length=10, choices=SOURCES, default="manual", blank=True)
    created_at = models.DateTimeField("Додано", default=timezone.now)

    class Meta:
        ordering = ["-is_primary", "name"]
        verbose_name = "Контактна особа"
        verbose_name_plural = "Контактні особи"

    def __str__(self):
        return self.name


def _media_path(instance, filename):
    ext = os.path.splitext(filename or "")[1].lower()[:8] or ".jpg"
    return f"suppliers/cards/{timezone.now():%Y/%m}/{uuid.uuid4().hex}{ext}"


class SupplierMedia(models.Model):
    """📷 Візитка, флаєр, фото стенду… — з них створено / доповнено постачальника; наші примітки й позначки."""
    CARD, FLYER, PHOTO, OTHER = "card", "flyer", "photo", "other"
    KINDS = [(CARD, "🪪 Візитка"), (FLYER, "📄 Флаєр / каталог"), (PHOTO, "📷 Фото"), (OTHER, "📎 Інше")]
    NEW, READ, APPLIED, FAILED = "new", "read", "applied", "failed"
    STATES = [(NEW, "нове"), (READ, "прочитано AI"), (APPLIED, "внесено"), (FAILED, "не вдалося прочитати")]
    MARKS = [("star", "⭐ Важливий"), ("fair", "🎪 З виставки"), ("meet", "🤝 Зустрічались"),
             ("check", "❗ Перевірити"), ("sample", "📦 Попросити зразки"), ("price", "💶 Чекаємо ціни"),
             ("cheap", "💸 Дешево"), ("quality", "🏅 Якість"), ("no", "👎 Не підходить")]
    # 👥 Хто це для нас — постачальник (🏭 у постачальники) чи клієнт (👤 у CRM); категорії — лише постачальників
    R_SUPPLIER, R_CUSTOMER, R_OTHER = "supplier", "customer", "other"
    ROLES = [("", "❔ Ще не вказано"), (R_SUPPLIER, "🏭 Постачальник"), (R_CUSTOMER, "👤 Клієнт"), (R_OTHER, "🤝 Інше")]

    supplier = models.ForeignKey("inventory.Supplier", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="media", verbose_name="Постачальник")
    contact = models.ForeignKey(SupplierContact, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="media", verbose_name="Контактна особа")
    # візитка покупця — у CRM клієнтом (suppliers/services/cards.py to_customer)
    customer = models.ForeignKey("crm.Customer", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="business_cards", verbose_name="Клієнт CRM")
    kind = models.CharField("Що це", max_length=8, choices=KINDS, default=CARD)
    role = models.CharField("Хто це", max_length=8, choices=ROLES, blank=True, default="", db_index=True)
    role_ai = models.BooleanField("Хто це — підказав AI", default=False)
    image = models.FileField("Фото", upload_to=_media_path)
    image_back = models.FileField("Зворотний бік", upload_to=_media_path, blank=True, default="")
    # перша версія знімка до «✏️ Редагувати фото» (повернути / обрізати) — «↺ Оригінал» повертає її
    image_original = models.FileField("Оригінал", upload_to=_media_path, blank=True, default="")
    image_back_original = models.FileField("Оригінал зворотного боку", upload_to=_media_path, blank=True, default="")
    title = models.CharField("Назва", max_length=200, blank=True, default="")
    event = models.CharField("Де взяли", max_length=200, blank=True, default="",
                             help_text="Виставка, зустріч… напр. «electronica 2026, хол B3»")
    note = models.TextField("Наші примітки", blank=True, default="")
    marks = models.JSONField("Позначки", default=list, blank=True)
    state = models.CharField("Стан", max_length=8, choices=STATES, default=NEW)
    extracted = models.JSONField("Що прочитав AI", default=dict, blank=True)
    qr_text = models.TextField("QR-код", blank=True, default="",
                               help_text="Розшифрований текст QR-коду з фото (vCard, посилання…) — suppliers/services/qr.py")
    error = models.TextField(blank=True, default="")
    cost_usd = models.DecimalField(max_digits=8, decimal_places=4, default=0)
    categories = models.ManyToManyField(SupplierCategory, blank=True, related_name="+",
                                        verbose_name="Категорії для нового постачальника")
    preset = models.ForeignKey("SupplierCardPreset", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+", verbose_name="Пресет")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField("Додано", default=timezone.now)
    # 📱 знімок з додатка «Minerva Візитки»: його id на телефоні — повторне надсилання (зник інтернет посеред
    # вивантаження) не створює другої візитки (suppliers/services/card_app.py)
    client_uuid = models.CharField("ID знімка в додатку", max_length=40, blank=True, default="", db_index=True)
    # 👁 хто бачить: усі, хто має доступ до постачальників, або 🔒 лише той, хто зняв (suppliers/services/card_access.py)
    TEAM, PRIVATE = "team", "private"
    VISIBILITY = [(TEAM, "👥 Бачать усі"), (PRIVATE, "🔒 Лише я")]
    visibility = models.CharField("Хто бачить", max_length=8, choices=VISIBILITY, default=TEAM, db_index=True)
    # звідки фото: 📱 додаток (device — який телефон), 🌐 сторінка «📷 Візитка / флаєр», 🏭 картка постачальника
    S_APP, S_WEB, S_SUPPLIER, S_OTHER = "app", "web", "supplier", "other"
    SOURCES = [(S_APP, "📱 Додаток на телефоні"), (S_WEB, "🌐 Сторінка «📷 Візитка / флаєр»"),
               (S_SUPPLIER, "🏭 Картка постачальника"), (S_OTHER, "📎 Інше")]
    source = models.CharField("Звідки", max_length=8, choices=SOURCES, blank=True, default="")
    device = models.ForeignKey("CardAppDevice", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="cards", verbose_name="Телефон")

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Візитка / флаєр"
        verbose_name_plural = "📷 Візитки й флаєри"

    def __str__(self):
        return self.title or self.get_kind_display()

    def marks_text(self) -> str:
        names = dict(self.MARKS)
        return " ".join(names[m] for m in (self.marks or []) if m in names)


class SupplierMediaPhoto(models.Model):
    """📎 Ще фото до тієї самої візитки (група): друга візитка тієї самої фірми (інша людина), флаєр, каталог,
    продукт, стенд — AI читає їх разом з візиткою (suppliers/services/card_photos.py, ai.card)."""
    CARD, FLYER, CATALOG, PRODUCT, STAND, OTHER = "card", "flyer", "catalog", "product", "stand", "other"
    KINDS = [(CARD, "🪪 Ще візитка"), (FLYER, "📄 Флаєр"), (CATALOG, "📚 Каталог / прайс"),
             (PRODUCT, "📦 Продукт / зразок"), (STAND, "🎪 Стенд"), (OTHER, "📷 Інше")]

    media = models.ForeignKey(SupplierMedia, on_delete=models.CASCADE, related_name="photos",
                              verbose_name="Візитка / флаєр")
    kind = models.CharField("Що це", max_length=8, choices=KINDS, default=CARD)
    image = models.FileField("Фото", upload_to=_media_path)
    note = models.CharField("Підпис", max_length=300, blank=True, default="")
    qr_text = models.TextField("QR-код", blank=True, default="")
    order = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField("Додано", default=timezone.now)
    # 📱 id фото на телефоні — повтор після обриву зв'язку не додає другого
    client_uuid = models.CharField("ID фото в додатку", max_length=40, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["order", "pk"]
        verbose_name = "Ще фото до візитки"
        verbose_name_plural = "Ще фото до візиток"

    def __str__(self):
        return self.get_kind_display()


class SupplierCardPreset(models.Model):
    """📌 Пресет візиток: «electronica 2026, хол B3» — що підставити в кожне нове фото (де взяли, вид, позначки,
    примітка, категорії, AI). Свій або спільний для всіх (колеги на тій самій виставці); за замовчуванням —
    UserProfile.ui_prefs["supplier_card_preset"] людини (suppliers/admin_supplier.py)."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    name = models.CharField("Назва", max_length=120)
    event = models.CharField("Де взяли", max_length=200, blank=True, default="")
    kind = models.CharField("Що це", max_length=8, choices=SupplierMedia.KINDS, default=SupplierMedia.CARD)
    role = models.CharField("Хто це", max_length=8, choices=SupplierMedia.ROLES, blank=True, default="",
                            help_text="Напр. «наш стенд на виставці» — відвідувачі: 👤 клієнти")
    marks = models.JSONField("Позначки", default=list, blank=True)
    note = models.TextField("Примітка", blank=True, default="")
    categories = models.ManyToManyField(SupplierCategory, blank=True, related_name="+")
    read_ai = models.BooleanField("Читати AI", default=True)
    model = models.CharField("Модель AI", max_length=40, blank=True, default="")
    shared = models.BooleanField("Для всіх", default=False)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]
        verbose_name = "Пресет візиток"
        verbose_name_plural = "Пресети візиток"

    def __str__(self):
        return self.name


class CardAppDevice(models.Model):
    """📱 Телефон з додатком «Minerva Візитки» — підключений QR-кодом зі сторінки «📱 Додаток на телефон» під
    акаунтом людини (suppliers/services/card_app.py). У базі — лише SHA-256 ключа; «🚫 Відключити» — revoked_at."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+",
                             verbose_name="Користувач")
    name = models.CharField("Телефон", max_length=120, blank=True, default="")
    token_hash = models.CharField(max_length=64, unique=True)
    token_hint = models.CharField(max_length=8, blank=True, default="")
    app_version = models.CharField("Версія додатка", max_length=20, blank=True, default="")
    created_at = models.DateTimeField("Підключено", default=timezone.now)
    last_seen_at = models.DateTimeField("Востаннє на зв'язку", null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    revoked_at = models.DateTimeField("Відключено", null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Телефон з додатком візиток"
        verbose_name_plural = "📱 Телефони з додатком візиток"

    def __str__(self):
        return self.name or f"📱 #{self.pk}"


class SupplierEvent(models.Model):
    """🕘 Історія постачальника: звідки взявся, що додали, які аналізи й запити — «звідки все пішло»."""
    CREATED, MAIL, CARD, CONTACT, AI, REQUEST, NOTE, MERGE, STAGE = (
        "created", "mail", "card", "contact", "ai", "request", "note", "merge", "stage")
    KINDS = [(CREATED, "🆕 Створено"), (MAIL, "✉️ Лист"), (CARD, "📷 Візитка / флаєр"), (CONTACT, "👤 Контакт"),
             (AI, "🧠 AI"), (REQUEST, "📨 Запит"), (NOTE, "📝 Примітка"), (MERGE, "🔀 Злиття"),
             (STAGE, "🚦 Етап")]
    supplier = models.ForeignKey("inventory.Supplier", on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=10, choices=KINDS, default=NOTE)
    text = models.TextField(blank=True, default="")
    message = models.ForeignKey("email_assistant.EmailMessage", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+")
    media = models.ForeignKey(SupplierMedia, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    request = models.ForeignKey("SupplierRequest", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "Подія постачальника"
        verbose_name_plural = "Історія постачальників"


class SupplierAnalysis(models.Model):
    """Збережений аналіз: ✉️ пошта за період (кожна людина — свій, листи лише її скриньок), 🧠 AI-оцінка,
    🌐 інформація з інтернету. Показується останній кожного виду."""
    MAIL, AI, WEB = "mail", "ai", "web"
    KINDS = [(MAIL, "✉️ Пошта"), (AI, "🧠 AI-оцінка"), (WEB, "🌐 З інтернету")]
    supplier = models.ForeignKey("inventory.Supplier", on_delete=models.CASCADE, related_name="analyses")
    kind = models.CharField(max_length=6, choices=KINDS)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    date_from = models.DateField(null=True, blank=True)
    date_to = models.DateField(null=True, blank=True)
    result = models.JSONField(default=dict, blank=True)
    text = models.TextField(blank=True, default="")
    model = models.CharField(max_length=40, blank=True, default="")
    cost_usd = models.DecimalField(max_digits=8, decimal_places=4, default=0)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]


class SupplierMailIgnore(models.Model):
    """«🔎 Постачальники з пошти»: адреса / @домен — не постачальник (більше не пропонувати)."""
    key = models.CharField(max_length=254, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    created_at = models.DateTimeField(default=timezone.now)


# ── 📨 Запити постачальникам (RFQ) ────────────────────────────────────────────

class SupplierRequest(models.Model):
    """Один запит — кільком постачальникам: що треба (форма + текст), файли (ZIP, Gerber, креслення), кому.
    Кожен отримувач — свій лист і своя гілка; відповіді Minerva сама знаходить у пошті."""
    DRAFT, SENT, ANSWERED, CLOSED, CANCELLED = "draft", "sent", "answered", "closed", "cancelled"
    STATUSES = [(DRAFT, "📝 Чернетка"), (SENT, "📤 Надіслано, чекаємо"), (ANSWERED, "📥 Є відповіді"),
                (CLOSED, "✅ Вирішено"), (CANCELLED, "✖ Скасовано")]
    OPEN = (SENT, ANSWERED)
    LANGS = [("en", "English"), ("de", "Deutsch"), ("uk", "Українська")]

    code = models.CharField("Номер", max_length=20, unique=True, editable=False)
    title = models.CharField("Що запитуємо", max_length=200)
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=DRAFT, db_index=True)
    template = models.CharField("Форма", max_length=20, blank=True, default="generic")
    category = models.ForeignKey(SupplierCategory, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="requests", verbose_name="Категорія постачальників")
    project = models.ForeignKey("projects.Project", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="supplier_requests", verbose_name="Проєкт")
    group = models.CharField("Група / тема", max_length=120, blank=True, default="", db_index=True,
                             help_text="Щоб не плутати: «Плати для X», «Ціни на виробництво 2026»… — запити з тією "
                                       "самою групою стоять разом.")
    specs = models.JSONField("Параметри", default=dict, blank=True)
    quantities = models.CharField("Кількості", max_length=120, blank=True, default="",
                                  help_text="Через «;», напр. «10; 100; 500» — ціна на кожну.")
    language = models.CharField("Мова листа", max_length=2, choices=LANGS, default="en")
    subject = models.CharField("Тема листа", max_length=250, blank=True, default="")
    body = models.TextField("Текст листа", blank=True, default="")
    # копія кожному листу запиту (колеги…) і — галочкою — іншим контактним особам того самого постачальника
    cc = models.CharField("Копія (CC) кожному листу", max_length=500, blank=True, default="")
    cc_contacts = models.BooleanField("Копія іншим контактним особам постачальника", default=False)
    reply_by = models.DateField("Чекаємо відповідь до", null=True, blank=True)
    account = models.ForeignKey("email_assistant.EmailAccount", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+", verbose_name="З якої скриньки")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+", verbose_name="Хто веде")
    decision = models.TextField("Рішення / підсумок", blank=True, default="")
    analysis = models.JSONField(default=dict, blank=True)
    # 📋 копія іншого запиту (services/rfq_copy.py): з якого, і що ще не перевірено {ключ поля: значення при копіюванні}
    copied_from = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="copies",
                                    verbose_name="Копія запиту")
    review = models.JSONField("Перевірити після копіювання", default=dict, blank=True)
    # 🧠 витрати AI на цей запит: {"usd", "calls", "models": {модель: {calls, usd}}, "kinds": {дія: {calls, usd}}}
    ai_usage = models.JSONField("Витрати AI", default=dict, blank=True)
    # 🔎 «Не відповідь на запит» — листи, які людина відкинула в «Знайти пропущені відповіді» (suppliers/services/rfq_match.py)
    missed_skip = models.JSONField("Не відповіді", default=list, blank=True)
    # ➕ свої колонки таблиці пропозицій (services/rfq_columns.py): [{key, name, kind price | text, hint}]
    columns = models.JSONField("Свої колонки", default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Запит постачальникам"
        verbose_name_plural = "📨 Запити постачальникам (RFQ)"

    def __str__(self):
        return f"{self.code} · {self.title}"

    def save(self, *args, **kwargs):
        if self.code:
            return super().save(*args, **kwargs)
        for _ in range(5):   # RFQ-РРРР-NNN; два збереження збіглися — повтор з новим номером
            self.code = self._next_code()
            try:
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError:
                self.code = ""
        raise IntegrityError("Не вдалося видати номер запиту")

    @classmethod
    def _next_code(cls) -> str:
        prefix = f"RFQ-{timezone.localdate().year}-"
        numbers = [int(c[len(prefix):]) for c in cls.objects.filter(code__startswith=prefix)
                   .values_list("code", flat=True) if c[len(prefix):].isdigit()]
        return f"{prefix}{(max(numbers) if numbers else 0) + 1:03d}"

    @property
    def is_open(self) -> bool:
        return self.status in self.OPEN


def _request_path(instance, filename):
    from inventory.services.po_documents import safe_name
    return f"supplier_requests/{instance.request_id}/{uuid.uuid4().hex[:8]}_{safe_name(filename)}"


class SupplierRequestFile(models.Model):
    """Файл запиту: ZIP, Gerber, креслення, BOM… — іде вкладенням кожному отримувачу."""
    request = models.ForeignKey(SupplierRequest, on_delete=models.CASCADE, related_name="files")
    file = models.FileField(upload_to=_request_path, max_length=300)
    name = models.CharField(max_length=255)
    size = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["pk"]


class SupplierRequestRecipient(models.Model):
    """Кому пішов запит: свій лист, своя гілка, відповідь, ціна й строк (вручну або з AI), рішення."""
    PLANNED, SENT, FAILED, REPLIED, QUOTED, DECLINED, SILENT = (
        "planned", "sent", "failed", "replied", "quoted", "declined", "silent")
    STATES = [(PLANNED, "⏳ Ще не надіслано"), (SENT, "📤 Надіслано"), (FAILED, "⚠️ Не надіслано"),
              (REPLIED, "📥 Відповів"), (QUOTED, "💶 Є пропозиція"), (DECLINED, "🙅 Відмовився"),
              (SILENT, "🔕 Не відповів")]
    WAITING = (SENT,)

    request = models.ForeignKey(SupplierRequest, on_delete=models.CASCADE, related_name="recipients")
    supplier = models.ForeignKey("inventory.Supplier", on_delete=models.CASCADE, related_name="request_recipients")
    contact = models.ForeignKey(SupplierContact, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    email = models.CharField("Email", max_length=254)
    cc = models.CharField("Копія", max_length=500, blank=True, default="")
    state = models.CharField("Стан", max_length=8, choices=STATES, default=PLANNED, db_index=True)
    error = models.TextField(blank=True, default="")
    message_id = models.CharField(max_length=500, blank=True, default="")
    sent_message = models.ForeignKey("email_assistant.EmailMessage", null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name="+")
    thread = models.ForeignKey("email_assistant.EmailThread", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    reply_message = models.ForeignKey("email_assistant.EmailMessage", null=True, blank=True,
                                      on_delete=models.SET_NULL, related_name="+")
    # 📥 відповідь окремою гілкою (інша адреса, без номера запиту) — теж листування цього рядка (rfq_match.link)
    extra_threads = models.ManyToManyField("email_assistant.EmailThread", blank=True, related_name="+",
                                           verbose_name="Ще гілки листування")
    sent_at = models.DateTimeField(null=True, blank=True)
    replied_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)
    price = models.DecimalField("Ціна за шт.", max_digits=14, decimal_places=4, null=True, blank=True)
    total = models.DecimalField("Сума", max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField("Валюта", max_length=3, blank=True, default="")
    tiers = models.JSONField("Ціни за кількістю", default=list, blank=True)
    # для чесного порівняння (services/rfq_compare.py): разові витрати окремо від ціни за шт. і що входить у ціну
    one_time = models.JSONField("Разові витрати", default=list, blank=True,
                                help_text='[{"name": "Stencil", "amount": "30.00", "qty": null}] — qty: лише для цієї кількості')
    includes = models.JSONField("Що входить у ціну", default=list, blank=True,
                                help_text='["pcb", "assembly", "components"]; порожньо — невідомо')
    lead_days = models.PositiveIntegerField("Строк, днів", null=True, blank=True)
    shipping = models.DecimalField("Доставка", max_digits=12, decimal_places=2, null=True, blank=True)
    valid_until = models.DateField("Пропозиція діє до", null=True, blank=True)
    quote_note = models.TextField("Умови / примітки", blank=True, default="")
    ai = models.JSONField(default=dict, blank=True)
    chosen = models.BooleanField("Вибрано", default=False)
    # Рішення з проєкту (projects/sourcing.py): кому що доручили — кілька переможців на різні партії; кого не взяли й чому
    award = models.CharField("Що доручили", max_length=200, blank=True, default="",
                             help_text="Партія, кількість, строк: «партія 1 · 1500 шт · до 15.03»")
    reject_reason = models.CharField("Чому не взяли", max_length=255, blank=True, default="")
    # 🏷 позначка рядка в таблиці пропозицій: {color, stickers, text, by, at} — suppliers/services/rfq_marks.py
    label = models.JSONField("Позначка", default=dict, blank=True)
    # ➕ значення своїх колонок запиту: {key: {v: {кількість: сума} | текст, src: ai | user | agent, at}}
    extra = models.JSONField("Свої колонки", default=dict, blank=True)

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["request", "supplier"], name="rfq_one_per_supplier")]

    def __str__(self):
        return f"{self.request.code} → {self.supplier}"


def _reply_path(instance, filename):
    from inventory.services.po_documents import safe_name
    return (f"supplier_requests/{instance.recipient.request_id}/replies/{instance.recipient_id}/"
            f"{uuid.uuid4().hex[:8]}_{safe_name(filename)}")


class SupplierRequestLetter(models.Model):
    """✉️ «Написати кожному»: складений (AI чи шаблоном) лист одному постачальнику запиту — зберігається, щоб
    надіслати пізніше без нового складання (і без нових токенів AI); правки людини — сюди ж. Свій у кожної людини:
    текст зібрано з її листів, бачить і надсилає лише вона. sent_at — коли пішов."""
    request = models.ForeignKey(SupplierRequest, on_delete=models.CASCADE, related_name="rfq_letters")
    recipient = models.ForeignKey(SupplierRequestRecipient, on_delete=models.CASCADE, related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    to = models.CharField("Кому", max_length=500, blank=True, default="")
    cc = models.CharField("Копія", max_length=500, blank=True, default="")
    subject = models.CharField("Тема", max_length=500, blank=True, default="")
    body = models.TextField("Текст", blank=True, default="")
    reply_message = models.ForeignKey("email_assistant.EmailMessage", null=True, blank=True,
                                      on_delete=models.SET_NULL, related_name="+")
    wish = models.TextField("Що просили написати", blank=True, default="")
    mode = models.CharField(max_length=10, blank=True, default="")
    send = models.BooleanField("Надіслати", default=True)
    note = models.CharField(max_length=300, blank=True, default="")
    error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField("Надіслано", null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["recipient", "user"], name="rfq_letter_one_per_user")]
        verbose_name = "Лист постачальнику (Написати кожному)"
        verbose_name_plural = "Листи постачальникам (Написати кожному)"

    def __str__(self):
        return f"{self.recipient_id} · {self.subject[:60]}"


class SupplierReplyFile(models.Model):
    """📎 Вкладення з листа постачальника у відповідь на запит (пропозиція, прайс, креслення…) — лежить у запиті.
    Окремо від SupplierRequestFile: ті йдуть вкладенням кожному отримувачу, ці — ні. Той самий файл двічі
    (вміст — sha256) у рядку зберігається раз."""
    recipient = models.ForeignKey(SupplierRequestRecipient, on_delete=models.CASCADE, related_name="reply_files")
    message = models.ForeignKey("email_assistant.EmailMessage", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+")
    index = models.SmallIntegerField("№ вкладення в листі", default=-1)
    file = models.FileField(upload_to=_reply_path, max_length=300)
    name = models.CharField(max_length=255)
    size = models.PositiveIntegerField(default=0)
    content_type = models.CharField(max_length=100, blank=True, default="")
    sha256 = models.CharField(max_length=64, blank=True, default="")
    received_at = models.DateTimeField("Коли надіслали", null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-received_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["recipient", "sha256"], name="rfq_reply_file_once")]

    def __str__(self):
        return self.name


# ── 🧮 Оцінка BOM і Mouser (suppliers/services/mouser.py — API, bom.py — оцінка, mouser_cart.py — кошик,
#    mouser_orders.py — замовлення Mouser → закупівлі) ─────────────────────────────────────────────────────────────

class MouserSettings(models.Model):
    """🔌 Підключення Mouser — синглтон (pk = 1). Ключі Search API і Cart / Order API — різні (My Mouser → APIs)."""
    search_key = models.CharField("Ключ Search API", max_length=100, blank=True, default="",
                                  help_text="Пошук деталей, ціни, склад. My Mouser → APIs → Search API.")
    order_key = models.CharField("Ключ Cart / Order API", max_length=100, blank=True, default="",
                                 help_text="Кошик і історія замовлень. My Mouser → APIs → Order API.")
    country_code = models.CharField("Країна (ISO 2)", max_length=2, default="DE",
                                    help_text="Ціни й наявність — як для цієї країни (DE — mouser.de).")
    currency_code = models.CharField("Валюта", max_length=3, default="EUR")
    site = models.CharField("Сайт Mouser", max_length=60, default="www.mouser.de",
                            help_text="Для посилань на деталі, кошик і замовлення.")
    cart_url = models.CharField(
        "Адреса кошика на сайті", max_length=300, default="https://www.mouser.de/Cart/",
        help_text="Кошик, створений через API, належить акаунту ключа Cart / Order: відкрийте сайт Mouser під цим "
                  "акаунтом. {cart_key} у адресі — номер кошика, якщо ваш сайт Mouser приймає його в посиланні.")
    spare_pct = models.PositiveSmallIntegerField(
        "Запас на втрати, %", default=0, help_text="Додається до потреби кожної позиції нових оцінок BOM.")
    use_stock = models.BooleanField(
        "Враховувати наш склад", default=True,
        help_text="Позиція, що є товаром Minerva: купується лише те, чого бракує (вільне на складі).")
    optimize_breaks = models.BooleanField(
        "Брати вигідніший ступінь ціни", default=True,
        help_text="Якщо більша кількість за ступенем коштує не дорожче — купується вона (90 шт → 100 шт дешевше).")
    orders_auto = models.BooleanField(
        "Замовлення Mouser → закупівлі автоматично", default=False,
        help_text="Cron раз на кілька годин забирає історію замовлень Mouser і створює / оновлює закупівлі (PO).")
    orders_interval_hours = models.PositiveSmallIntegerField("Як часто, годин", default=6)
    orders_days = models.PositiveSmallIntegerField(
        "Історія за днів", default=60, help_text="Скільки днів назад дивитись в історію замовлень Mouser.")
    orders_synced_at = models.DateTimeField("Востаннє забрано замовлення", null=True, blank=True)
    orders_result = models.CharField("Результат", max_length=500, blank=True, default="")
    supplier = models.ForeignKey("inventory.Supplier", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+", verbose_name="Картка постачальника Mouser",
                                 help_text="Порожньо — знайдеться за назвою «Mouser» або створиться сама.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "🔌 Підключення Mouser"
        verbose_name_plural = "🔌 Підключення Mouser"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return "Підключення Mouser"


class BomEstimate(models.Model):
    """🧮 Оцінка BOM: позиції (MPN, кількість на плату) → деталі Mouser, ціни для кількох тиражів, кошик Mouser."""
    SRC_FILE, SRC_PASTE, SRC_PRODUCT, SRC_AGENT = "file", "paste", "product", "agent"
    SOURCES = [(SRC_FILE, "📄 Файл"), (SRC_PASTE, "📋 Вставлено"), (SRC_PRODUCT, "🔩 BOM товару"),
               (SRC_AGENT, "🤖 Агент")]
    NEW, PRICING, PRICED, ERROR = "new", "pricing", "priced", "error"
    STATUSES = [(NEW, "Нова"), (PRICING, "⏳ Рахується"), (PRICED, "✓ Пораховано"), (ERROR, "⚠️ Помилка")]
    MOUSER, DIGIKEY, JLCPCB = "mouser", "digikey", "jlcpcb"
    PLATFORMS = [(MOUSER, "🟦 Mouser"), (DIGIKEY, "🟥 DigiKey"), (JLCPCB, "🟩 JLCPCB")]

    name = models.CharField("Назва", max_length=200)
    platform = models.CharField("Де шукати", max_length=10, choices=PLATFORMS, default=MOUSER,
                                help_text="suppliers/services/platforms.py")
    batch = models.CharField("Той самий BOM на інших платформах", max_length=32, blank=True, default="",
                             db_index=True, help_text="Однаковий у оцінок, створених з одного BOM для кількох платформ.")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+", verbose_name="Хто створив")
    source = models.CharField("Звідки", max_length=10, choices=SOURCES, default=SRC_FILE)
    source_name = models.CharField("Файл / товар", max_length=255, blank=True, default="")
    product = models.ForeignKey("inventory.Product", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+", verbose_name="Виріб (BOM товару)")
    project = models.ForeignKey("projects.Project", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="bom_estimates", verbose_name="Проєкт")
    boards = models.CharField("Тиражі (плат / виробів)", max_length=100, default="1, 10, 100",
                              help_text="Через кому: для кожної кількості — своя ціна й сума.")
    spare_pct = models.PositiveSmallIntegerField("Запас на втрати, %", default=0)
    use_stock = models.BooleanField("Враховувати наш склад", default=True)
    optimize_breaks = models.BooleanField("Брати вигідніший ступінь ціни", default=True)
    currency = models.CharField("Валюта", max_length=3, blank=True, default="")
    # 🌍 у якому регіоні й валюті питати ціни (platforms.REGIONS / CURRENCIES; діє там, де платформа це вміє —
    # DigiKey; Mouser — регіон і валюта акаунта, JLCPCB — USD); порожньо — як у налаштуваннях платформи
    price_region = models.CharField("Регіон цін", max_length=2, blank=True, default="")
    price_currency = models.CharField("Валюта цін (запит)", max_length=3, blank=True, default="")
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=NEW)
    priced_at = models.DateTimeField("Пораховано", null=True, blank=True)
    summary = models.JSONField("Підсумок", default=dict, blank=True)
    error = models.CharField("Помилка", max_length=500, blank=True, default="")
    cart_key = models.CharField("Кошик Mouser", max_length=40, blank=True, default="")
    cart_boards = models.PositiveIntegerField("Кошик на тираж", null=True, blank=True)
    cart = models.JSONField("Кошик (як відповів Mouser)", default=dict, blank=True)
    cart_at = models.DateTimeField("Кошик оновлено", null=True, blank=True)
    purchase_order = models.ForeignKey("inventory.PurchaseOrder", null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="bom_estimates", verbose_name="Закупівля")
    notes = models.TextField("Примітки", blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "🧮 Оцінка BOM"
        verbose_name_plural = "🧮 Оцінки BOM"

    def __str__(self):
        return self.name


class BomLine(models.Model):
    """Позиція BOM: що (MPN / виробник / опис), скільки на плату, яка деталь Mouser і що про неї відомо."""
    PENDING, EXACT, CHOSEN, SEVERAL, NONE, ERROR = "", "exact", "chosen", "several", "none", "error"
    MATCHES = [(PENDING, "—"), (EXACT, "✓ Знайдено"), (CHOSEN, "✋ Вибрано"), (SEVERAL, "❔ Кілька варіантів"),
               (NONE, "✗ Не знайдено"), (ERROR, "⚠️ Помилка")]

    estimate = models.ForeignKey(BomEstimate, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveIntegerField("№", default=0)
    refs = models.TextField("Позначення (R1, C2…)", blank=True, default="")
    mpn = models.CharField("Артикул виробника (MPN)", max_length=120, blank=True, default="")
    manufacturer = models.CharField("Виробник", max_length=120, blank=True, default="")
    description = models.CharField("Опис", max_length=300, blank=True, default="")
    qty_per = models.DecimalField("На 1 плату", max_digits=12, decimal_places=3, default=1)
    mouser_hint = models.CharField("Mouser № з BOM", max_length=80, blank=True, default="")
    dk_hint = models.CharField("DigiKey № з BOM", max_length=80, blank=True, default="")
    jlc_hint = models.CharField("JLCPCB / LCSC C-номер з BOM", max_length=20, blank=True, default="")
    product = models.ForeignKey("inventory.Product", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+", verbose_name="Товар Minerva")
    skip = models.BooleanField("Не купувати (DNP / є своє)", default=False)
    match = models.CharField("Підбір", max_length=10, choices=MATCHES, blank=True, default=PENDING)
    mouser_pn = models.CharField("Номер деталі (Mouser / DigiKey)", max_length=80, blank=True, default="")
    part = models.JSONField("Деталь (знімок Mouser / DigiKey)", default=dict, blank=True)
    candidates = models.JSONField("Інші варіанти", default=list, blank=True)
    note = models.CharField("Примітка", max_length=300, blank=True, default="")

    class Meta:
        ordering = ["position", "pk"]
        verbose_name = "Позиція BOM"
        verbose_name_plural = "Позиції BOM"

    def __str__(self):
        return f"{self.position}. {self.mpn or self.mouser_pn or self.description[:40]}"


class MouserChoice(models.Model):
    """✋ Вибір людини: цей MPN купуємо як цю деталь (на своїй платформі) — наступні оцінки BOM беруть її одразу."""
    platform = models.CharField("Платформа", max_length=10, choices=BomEstimate.PLATFORMS, default=BomEstimate.MOUSER)
    mpn_key = models.CharField("MPN (нормалізовано)", max_length=120)
    mpn = models.CharField("MPN", max_length=120)
    mouser_pn = models.CharField("Номер деталі (Mouser / DigiKey)", max_length=80)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Вибір деталі (Mouser / DigiKey / JLCPCB)"
        verbose_name_plural = "Вибір деталей (Mouser / DigiKey / JLCPCB)"
        constraints = [models.UniqueConstraint(fields=["platform", "mpn_key"], name="suppliers_choice_platform_mpn")]

    def __str__(self):
        return f"{self.mpn} → {self.mouser_pn}"
