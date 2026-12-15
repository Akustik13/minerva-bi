"""🔢 Номери продукції — реєстр номерів плат і виробів, які ми розробляємо (колишня таблиця Online_Product_Catalogue).

Номер = тип (2 літери) + частота / застосування (2 цифри) + хто створив (2 цифри) + порядковий номер у цій групі
(2 цифри): «TB240401» — Test / eval. board · ISM, WLAN, Bluetooth (2.45 GHz) · автор 04 · перший. Варіанти й ревізії
плати — суфіксом через дефіс («AN220213-01C», артикул складу «AN220213-01C-175-MHF1»).

Логіка — лише product_numbers/services.py (видача номера під блокуванням рядка налаштувань, розбір, пошук),
підбір без AI — rules.py, з AI — assist.py, імпорт / експорт Excel — excel.py.
"""
import re

from django.conf import settings
from django.db import models

TYPE_RE = re.compile(r"^[A-Z]{2}$")
CODE_RE = re.compile(r"^\d{2}$")


class ProductType(models.Model):
    """Тип виробу: AN — Antenna (passive), TB — Test / eval. board…"""
    code = models.CharField("Код", max_length=2, unique=True, help_text="Дві великі латинські літери, напр. AN")
    name = models.CharField("Назва", max_length=120)
    keywords = models.TextField("Слова для підбору", blank=True,
                                help_text="Через кому: як ще кажуть про цей тип (антена, antenna, ant…). "
                                          "Ними підбирає номер без AI.")
    is_active = models.BooleanField("Активний", default=True)
    order = models.PositiveIntegerField("Порядок", default=0)

    class Meta:
        ordering = ["order", "code"]
        verbose_name = "Тип виробу"
        verbose_name_plural = "🏷 Типи виробів"

    def __str__(self):
        return f"{self.code} — {self.name}"


class Application(models.Model):
    """Частота / застосування: 08 — ISM, IoT, SIGFOX, LoRa (868 MHz), 24 — ISM, WLAN, Bluetooth (2.45 GHz)…"""
    code = models.CharField("Код", max_length=2, unique=True, help_text="Дві цифри, напр. 24")
    name = models.CharField("Назва", max_length=160)
    band_from_mhz = models.DecimalField("Частота від, МГц", max_digits=10, decimal_places=4, null=True, blank=True)
    band_to_mhz = models.DecimalField("Частота до, МГц", max_digits=10, decimal_places=4, null=True, blank=True)
    keywords = models.TextField("Слова для підбору", blank=True,
                                help_text="Через кому: bluetooth, ble, wifi… Ними підбирає номер без AI.")
    is_active = models.BooleanField("Активний", default=True)
    order = models.PositiveIntegerField("Порядок", default=0)

    class Meta:
        ordering = ["order", "code"]
        verbose_name = "Частота / застосування"
        verbose_name_plural = "📡 Частоти й застосування"

    def __str__(self):
        return f"{self.code} — {self.name}"


class Creator(models.Model):
    """Хто створив (розробник): код 01…99 і ім'я. Користувач Minerva — щоб номер підставлявся сам."""
    code = models.CharField("Код", max_length=2, unique=True, help_text="Дві цифри, напр. 04")
    name = models.CharField("Ім'я", max_length=120)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, verbose_name="Користувач Minerva", null=True, blank=True,
                                on_delete=models.SET_NULL, related_name="product_number_creator")
    is_active = models.BooleanField("Активний", default=True)

    class Meta:
        ordering = ["code"]
        verbose_name = "Хто створив"
        verbose_name_plural = "👷 Хто створив (розробники)"

    def __str__(self):
        return f"{self.code} — {self.name}"


class NumberCustomer(models.Model):
    """Клієнт для номерів (Customer / Cust. No. з таблиці), за бажанням — клієнт CRM."""
    name = models.CharField("Назва", max_length=160, unique=True)
    code = models.CharField("Cust. No.", max_length=10, blank=True)
    crm_customer = models.ForeignKey("crm.Customer", verbose_name="Клієнт CRM", null=True, blank=True,
                                     on_delete=models.SET_NULL, related_name="product_number_customers")
    is_active = models.BooleanField("Активний", default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "Клієнт номерів"
        verbose_name_plural = "👥 Клієнти номерів"

    def __str__(self):
        return f"{self.name} ({self.code})" if self.code else self.name


class ProductNumber(models.Model):
    """Один номер продукції (рядок колишньої таблиці)."""
    DISCUSSION, STOPPED, DEVELOPMENT = "discussion", "stopped", "development"
    PROTO_ORDERED, PROTO_READY = "proto_ordered", "proto_ready"
    PATENT_PENDING, PATENT_GRANTED = "patent_pending", "patent_granted"
    RELEASED, AVAILABLE, OBSOLETE = "released", "available", "obsolete"
    STATUSES = [
        (DISCUSSION, "Обговорюється"),
        (STOPPED, "Зупинено / скасовано"),
        (DEVELOPMENT, "У розробці"),
        (PROTO_ORDERED, "Прототипи замовлено"),
        (PROTO_READY, "Прототипи є"),
        (PATENT_PENDING, "Патент подано"),
        (PATENT_GRANTED, "Патент отримано"),
        (RELEASED, "Випущено (даташит, флаєри)"),
        (AVAILABLE, "Серійно, є в наявності"),
        (OBSOLETE, "Застаріло"),
    ]
    IMPORT, MINERVA, AI, API, MCP = "import", "minerva", "ai", "api", "mcp"
    SOURCES = [(IMPORT, "Імпорт з Excel"), (MINERVA, "Minerva вручну"), (AI, "Minerva з AI-підбором"),
               (API, "REST API"), (MCP, "Агент (MCP)")]

    number = models.CharField("Номер", max_length=60, db_index=True,
                              help_text="Як пишемо: TB240401 або з варіантом AN240202-04H")
    base = models.CharField("Основа", max_length=8, db_index=True, help_text="8 знаків без варіанта: TB240401")
    suffix = models.CharField("Варіант", max_length=50, blank=True)
    type = models.ForeignKey(ProductType, verbose_name="Тип", null=True, blank=True, on_delete=models.PROTECT,
                             related_name="numbers")
    application = models.ForeignKey(Application, verbose_name="Частота / застосування", null=True, blank=True,
                                    on_delete=models.PROTECT, related_name="numbers")
    creator = models.ForeignKey(Creator, verbose_name="Хто створив", null=True, blank=True, on_delete=models.PROTECT,
                                related_name="numbers")
    serial = models.PositiveSmallIntegerField("Порядковий", default=0)
    description = models.TextField("Опис (Version description)", blank=True)
    customer = models.ForeignKey(NumberCustomer, verbose_name="Клієнт", null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name="numbers")
    status = models.CharField("Стан", max_length=20, choices=STATUSES, default=DEVELOPMENT, db_index=True)
    modified_on = models.DateField("Остання зміна", null=True, blank=True)
    hfss_file = models.CharField("Файл HFSS", max_length=255, blank=True)
    altium_file = models.CharField("Файл Altium", max_length=255, blank=True)
    gerber_files = models.TextField("Файли Gerber", blank=True)
    variants = models.TextField("Варіанти й ревізії", blank=True,
                                help_text="Напр. AN220201-01C_Rev002 — по одному в рядку")
    notes = models.TextField("Примітки", blank=True)
    project = models.ForeignKey("projects.Project", verbose_name="Проєкт", null=True, blank=True,
                                on_delete=models.SET_NULL, related_name="product_numbers")
    request_text = models.TextField("Що просили (для AI-підбору)", blank=True)
    source = models.CharField("Звідки", max_length=10, choices=SOURCES, default=MINERVA)
    excel_row = models.PositiveIntegerField("Рядок у таблиці Excel", null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name="Хто взяв у Minerva", null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField("Взято", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        ordering = ["base", "suffix", "pk"]
        verbose_name = "Номер продукції"
        verbose_name_plural = "🔢 Номери продукції"
        indexes = [models.Index(fields=["type", "application", "creator", "serial"], name="pn_group_idx")]

    def __str__(self):
        return self.number

    @property
    def group(self) -> str:
        """Перші 6 знаків: тип + частота + автор (TB2404)."""
        return self.base[:6]


class NumberSettings(models.Model):
    """Налаштування номерів (один запис, pk=1). Рядок ще й замок: видача номера — під select_for_update."""
    MODELS = [("claude-haiku-5-5", "Claude Haiku 5.5 — найдешевше"),
              ("claude-sonnet-5-5", "Claude Sonnet 5.5 — рекомендовано"),
              ("claude-opus-5-5", "Claude Opus 5.5 — найточніше")]
    ai_enabled = models.BooleanField("AI-підбір номера", default=True,
                                     help_text="Вимкнено — підбір лише за словами довідників, без витрат на AI")
    ai_model = models.CharField("Модель AI", max_length=40, choices=MODELS, default="claude-sonnet-5-5")
    default_status = models.CharField("Стан нового номера", max_length=20, choices=ProductNumber.STATUSES,
                                      default=ProductNumber.DEVELOPMENT)
    undo_minutes = models.PositiveSmallIntegerField("Скасувати взятий номер можна протягом, хв", default=30)
    last_import_at = models.DateTimeField("Останній імпорт", null=True, blank=True)
    last_import = models.JSONField("Підсумок останнього імпорту", default=dict, blank=True)

    class Meta:
        verbose_name = "Налаштування номерів"
        verbose_name_plural = "⚙️ Налаштування номерів"

    def __str__(self):
        return "Налаштування номерів продукції"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    get = load
