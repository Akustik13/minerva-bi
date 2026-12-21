from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.db import models, transaction
from django.db.models import Sum


# ── CompanySettings (Singleton) ────────────────────────────────────────────────

class CompanySettings(models.Model):
    """Реквізити компанії — єдиний запис (pk=1)."""

    name           = models.CharField("Назва компанії", max_length=255, default="Моя компанія")
    legal_name     = models.CharField("Юридична назва", max_length=255, blank=True, default="")
    addr_street    = models.CharField("Адреса", max_length=300, blank=True, default="")
    addr_city      = models.CharField("Місто", max_length=100, blank=True, default="")
    addr_zip       = models.CharField("Поштовий індекс", max_length=20, blank=True, default="")
    addr_country   = models.CharField("Країна (ISO 2)", max_length=2, blank=True, default="")
    vat_id         = models.CharField("VAT ID / ІПН", max_length=50, blank=True, default="")
    iban           = models.CharField("IBAN", max_length=34, blank=True, default="")
    bank_name      = models.CharField("Банк", max_length=255, blank=True, default="")
    swift          = models.CharField("SWIFT/BIC", max_length=11, blank=True, default="")
    email          = models.EmailField("Email", blank=True, default="")
    phone          = models.CharField("Телефон (Tel)", max_length=50, blank=True, default="")
    fax            = models.CharField("Факс (Fax)", max_length=50, blank=True, default="")
    mobile         = models.CharField("Мобільний (Mob)", max_length=50, blank=True, default="")
    website        = models.CharField("Сайт", max_length=200, blank=True, default="")
    eori           = models.CharField("EORI номер", max_length=50, blank=True, default="")
    tax_id         = models.CharField("TAX ID (Steuernummer)", max_length=50, blank=True, default="")
    registration_court = models.CharField(
        "Реєстраційний суд (напр. Munich, HRB 208657)",
        max_length=100, blank=True, default="",
    )
    ceo_name       = models.CharField(
        "Підписант (для рахунків)", max_length=200, blank=True, default="",
        help_text="Ім'я та посада, напр.: Dr. Max Mustermann, CEO",
    )
    logo           = models.FileField("Логотип (PNG/JPG)", upload_to="accounting/logos/",
                                      null=True, blank=True)
    invoice_prefix    = models.CharField("Префікс рахунку", max_length=10, default="INV")
    next_number       = models.PositiveIntegerField("Наступний номер рахунку", default=1)
    invoice_signature = models.ImageField(
        "Підпис (для рахунків-фактур)", upload_to="accounting/",
        null=True, blank=True,
    )
    invoice_stamp = models.ImageField(
        "Печатка (для рахунків-фактур)", upload_to="accounting/",
        null=True, blank=True,
    )

    class Meta:
        verbose_name        = "Налаштування компанії"
        verbose_name_plural = "Налаштування компанії"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.pk = 1  # Singleton — завжди тільки один запис
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "CompanySettings":
        obj, _ = cls.objects.get_or_create(pk=1, defaults={"name": "Моя компанія"})
        return obj


# ── ExpenseCategory ────────────────────────────────────────────────────────────

class ExpenseCategory(models.Model):
    name   = models.CharField("Назва", max_length=100, unique=True)
    parent = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True,
        verbose_name="Батьківська категорія", related_name="children"
    )

    class Meta:
        verbose_name        = "Категорія витрат"
        verbose_name_plural = "Категорії витрат"
        ordering            = ["name"]

    def __str__(self):
        if self.parent_id:
            return f"{self.parent.name} → {self.name}"
        return self.name


# ── Invoice ────────────────────────────────────────────────────────────────────

class Invoice(models.Model):

    class Status(models.TextChoices):
        DRAFT     = "draft",     "Чернетка"
        SENT      = "sent",      "Надіслано"
        PAID      = "paid",      "Оплачено"
        OVERDUE   = "overdue",   "Прострочено"
        CANCELLED = "cancelled", "Скасовано"

    number       = models.CharField("Номер", max_length=30, unique=True,
                                    blank=True, editable=False)
    customer     = models.ForeignKey(
        "crm.Customer", on_delete=models.PROTECT,
        null=True, blank=True, verbose_name="Клієнт"
    )
    order        = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Замовлення"
    )
    status       = models.CharField(
        "Статус", max_length=20, choices=Status.choices,
        default=Status.DRAFT, db_index=True
    )
    currency     = models.CharField("Валюта", max_length=3, default="EUR")
    issue_date   = models.DateField("Дата виставлення", default=date.today)
    service_date = models.DateField("Дата послуги (Leistungsdatum)",
                                    null=True, blank=True)
    due_date     = models.DateField("Термін оплати", null=True, blank=True)
    vat_rate     = models.DecimalField(
        "VAT %", max_digits=5, decimal_places=2, default=Decimal("0"),
        help_text="0, 7, 19, 20 — залежно від країни/типу послуги"
    )
    notes        = models.TextField("Примітки", blank=True, default="")

    # Snapshot клієнта — незмінний після виставлення (юридична вимога)
    client_name  = models.CharField("Клієнт (snapshot)", max_length=255, blank=True, default="")
    client_addr  = models.TextField("Адреса (snapshot)", blank=True, default="")
    client_vat   = models.CharField("VAT клієнта", max_length=50, blank=True, default="")

    created_at   = models.DateTimeField("Створено", auto_now_add=True)

    class Meta:
        verbose_name        = "Рахунок-фактура"
        verbose_name_plural = "Рахунки-фактури"
        ordering            = ["-issue_date", "-id"]
        indexes             = [
            models.Index(fields=["status"]),
            models.Index(fields=["issue_date"]),
            models.Index(fields=["due_date"]),
        ]

    def __str__(self):
        return self.number or f"Invoice #{self.pk}"

    def save(self, *args, **kwargs):
        if self.number:
            return super().save(*args, **kwargs)
        # Номер видається під блокуванням рядка налаштувань: два одночасні збереження чекають одне одного,
        # а не читають той самий next_number (тоді друге падало на unique). Номер, уже зайнятий (лічильник
        # змінили назад), пропускається; не збереглось — лічильник відкочується разом із рахунком.
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = {*kwargs["update_fields"], "number"}
        CompanySettings.get()                                    # рядок-замок має існувати
        try:
            with transaction.atomic():
                cfg = CompanySettings.objects.select_for_update().get(pk=1)
                n = cfg.next_number
                while Invoice.objects.filter(number=self._format_number(cfg.invoice_prefix, n)).exists():
                    n += 1
                self.number = self._format_number(cfg.invoice_prefix, n)
                CompanySettings.objects.filter(pk=1).update(next_number=n + 1)
                super().save(*args, **kwargs)
        except Exception:
            self.number = ""                                     # номер не видано — наступне збереження візьме новий
            raise

    @staticmethod
    def _format_number(prefix: str, n: int) -> str:
        return f"{prefix}-{date.today().year}-{n:04d}"

    # ── Обчислювані поля ──────────────────────────────────────────────────────

    @property
    def subtotal(self) -> Decimal:
        return sum(
            (line.line_total for line in self.lines.all()),
            Decimal("0.00")
        )

    @property
    def vat_amount(self) -> Decimal:
        return (self.subtotal * self.vat_rate / 100).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.vat_amount

    @property
    def paid_amount(self) -> Decimal:
        agg = self.payments.aggregate(s=Sum("amount"))["s"]
        return agg or Decimal("0.00")

    @property
    def balance_due(self) -> Decimal:
        return self.total - self.paid_amount


# ── InvoiceLine ────────────────────────────────────────────────────────────────

class InvoiceLine(models.Model):
    invoice     = models.ForeignKey(Invoice, on_delete=models.CASCADE,
                                    related_name="lines", verbose_name="Рахунок")
    product     = models.ForeignKey(
        "inventory.Product", on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Товар"
    )
    description = models.CharField("Опис", max_length=500)
    quantity    = models.DecimalField("Кількість", max_digits=12, decimal_places=3,
                                      default=Decimal("1.000"))
    unit_price  = models.DecimalField("Ціна за одиницю", max_digits=18, decimal_places=4)
    discount    = models.DecimalField("Знижка %", max_digits=5, decimal_places=2,
                                      default=Decimal("0.00"))
    unit        = models.CharField("Од.вим.", max_length=20, blank=True, default="шт")

    class Meta:
        verbose_name        = "Рядок рахунку"
        verbose_name_plural = "Рядки рахунку"

    def __str__(self):
        return f"{self.description[:40]} × {self.quantity}"

    @property
    def line_total(self) -> Decimal:
        gross = self.quantity * self.unit_price
        disc  = gross * self.discount / 100
        return (gross - disc).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ── Payment ────────────────────────────────────────────────────────────────────

class Payment(models.Model):

    class Method(models.TextChoices):
        BANK    = "bank",    "Bank transfer"
        CARD    = "card",    "Card"
        CASH    = "cash",    "Cash"
        STRIPE  = "stripe",  "Stripe"
        PAYPAL  = "paypal",  "PayPal"
        CRYPTO  = "crypto",  "Crypto"

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE,
                                related_name="payments", verbose_name="Рахунок")
    date    = models.DateField("Дата", default=date.today)
    amount  = models.DecimalField("Сума", max_digits=18, decimal_places=2)
    method  = models.CharField("Метод", max_length=20,
                               choices=Method.choices, default=Method.BANK)
    notes   = models.TextField("Примітки", blank=True, default="")

    class Meta:
        verbose_name        = "Платіж"
        verbose_name_plural = "Платежі"
        ordering            = ["-date"]

    def __str__(self):
        return f"{self.invoice.number} — {self.amount} {self.invoice.currency}"


# ── Expense ────────────────────────────────────────────────────────────────────

class Expense(models.Model):
    date              = models.DateField("Дата", default=date.today, db_index=True)
    amount            = models.DecimalField("Сума", max_digits=18, decimal_places=2)
    currency          = models.CharField("Валюта", max_length=3, default="EUR")
    category          = models.ForeignKey(
        ExpenseCategory, on_delete=models.PROTECT,
        null=True, blank=True, verbose_name="Категорія"
    )
    supplier          = models.ForeignKey(
        "inventory.Supplier", on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Постачальник"
    )
    description       = models.CharField("Опис", max_length=500)
    receipt           = models.FileField("Чек/документ",
                                         upload_to="accounting/receipts/",
                                         null=True, blank=True)
    is_vat_deductible = models.BooleanField("VAT-deductible", default=False)

    class Meta:
        verbose_name        = "Витрата"
        verbose_name_plural = "Витрати"
        ordering            = ["-date"]

    def __str__(self):
        return f"{self.date} — {self.description[:40]} ({self.amount} {self.currency})"


# ── 💳 Підтвердження оплат (усе про операції — зашифроване, див. accounting/confirmations/) ──────────────

class PaymentVault(models.Model):
    """Налаштування підтверджень оплат — єдиний запис (pk=1). Ключі тут лише зашифровані."""

    gate_hash = models.CharField("Пароль бухгалтерії (хеш)", max_length=200, blank=True, default="")
    gate_set_at = models.DateTimeField("Пароль бухгалтерії змінено", null=True, blank=True)
    unlock_minutes = models.PositiveSmallIntegerField("Відкрито без дій, хв", default=30)
    key_file = models.TextField("Файл ключа inbox.key (закритий паролем власника)", blank=True, default="")
    key_id = models.CharField("ID ключа", max_length=16, blank=True, default="")
    key_set_at = models.DateTimeField("Ключ завантажено", null=True, blank=True)
    data_key = models.BinaryField("Ключ даних (зашифрований ключем власника)", null=True, blank=True)
    keyring = models.BinaryField("Приватні ключі (зашифровані ключем даних)", null=True, blank=True)
    rules = models.BinaryField("Правила категорій (зашифровані ключем даних)", null=True, blank=True)
    webhook = models.ForeignKey("api.Webhook", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+", verbose_name="Сайт (вебхук, яким підписуємо запит)")
    fetch_enabled = models.BooleanField("Забирати з сайту автоматично", default=True)
    fetch_minutes = models.PositiveSmallIntegerField("Як часто, хв", default=30)
    fetch_started_at = models.DateTimeField(null=True, blank=True)
    last_fetch_at = models.DateTimeField("Останній забір", null=True, blank=True)
    last_fetch_ok = models.BooleanField(null=True, blank=True)
    last_fetch_note = models.CharField(max_length=300, blank=True, default="")
    cron_seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Підтвердження оплат — налаштування"
        verbose_name_plural = "Підтвердження оплат — налаштування"

    def __str__(self):
        return "Підтвердження оплат"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "PaymentVault":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def has_key(self) -> bool:
        return bool(self.key_file and self.data_key)


class ConfirmationFile(models.Model):
    """Файл із сайту — як є, зашифрований ключем власника."""

    name = models.CharField("Файл", max_length=40, unique=True)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField(default=0)
    data = models.BinaryField()
    key_id = models.CharField(max_length=16, blank=True, default="")
    fetched_at = models.DateTimeField(auto_now_add=True)
    imported_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        verbose_name = "Файл підтверджень оплат"
        verbose_name_plural = "Файли підтверджень оплат"
        ordering = ["name"]

    def __str__(self):
        return self.name


class ConfirmationEntry(models.Model):
    """Одна операція — повністю зашифрована ключем даних (дата, сума, хто, призначення, категорія, нотатка)."""

    fp = models.CharField(max_length=32)
    seq = models.PositiveSmallIntegerField(default=0)
    data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Підтвердження оплати"
        verbose_name_plural = "Підтвердження оплат"
        constraints = [models.UniqueConstraint(fields=["fp", "seq"], name="accounting_confirmation_fp_seq")]

    def __str__(self):
        return f"#{self.pk}"


class ConfirmationCategory(models.Model):
    """Категорія операцій (назва — відкрито; що в ній і правила — зашифровано)."""

    class Kind(models.TextChoices):
        INCOME = "income", "Надходження"
        EXPENSE = "expense", "Витрата"
        TRANSFER = "transfer", "Переказ (не впливає на результат)"

    name = models.CharField("Назва", max_length=80, unique=True)
    kind = models.CharField("Вид", max_length=10, choices=Kind.choices, default=Kind.EXPENSE)
    icon = models.CharField("Значок", max_length=8, blank=True, default="")
    color = models.CharField("Колір", max_length=7, blank=True, default="")
    order = models.PositiveSmallIntegerField("Порядок", default=100)

    class Meta:
        verbose_name = "Категорія оплат"
        verbose_name_plural = "Категорії оплат"
        ordering = ["order", "name"]

    def __str__(self):
        return f"{self.icon} {self.name}".strip()


# ── 🛒 Amazon Business → рахунки → Pleo (логіка — лише accounting/amazon/) ────────────────────────────────

class AmazonPleoSettings(models.Model):
    """Підключення Amazon Business і Pleo — єдиний запис (pk=1). Ключі вписує людина, у формі вони приховані."""

    amazon_enabled = models.BooleanField(
        "Забирати покупки й рахунки Amazon Business", default=False,
        help_text="Cron забирає нові покупки (Reconciliation API) і PDF рахунків (Document API).")
    amazon_app_id = models.CharField(
        "App ID застосунку", max_length=200, blank=True, default="",
        help_text="amzn1.sp.solution.… — Solution Provider Portal → ваш застосунок. Потрібен для «🔑 Авторизувати».")
    amazon_client_id = models.CharField(
        "Client ID застосунку (LWA)", max_length=200, blank=True, default="",
        help_text="Solution Provider Portal → ваш застосунок → «View» біля LWA credentials.")
    amazon_client_secret = models.CharField("Client Secret застосунку (LWA)", max_length=300, blank=True, default="")
    amazon_refresh_token = models.CharField(
        "Refresh token", max_length=1000, blank=True, default="",
        help_text="З’являється один раз після «Allow» на сторінці авторизації Amazon Business (див. гід).")
    amazon_user_email = models.EmailField(
        "Email адміністратора Amazon Business", blank=True, default="",
        help_text="Надсилається в заголовку x-amz-user-email (частина запитів Amazon його вимагає). Порожньо — ні.")
    amazon_site = models.CharField("Сайт Amazon для авторизації", max_length=60, default="www.amazon.de",
                                   help_text="Де адміністратор Amazon Business натискає «Allow».")
    amazon_api_base = models.CharField("Адреса API", max_length=200, default="https://eu.business-api.amazon.com",
                                       help_text="Європа (amazon.de) — https://eu.business-api.amazon.com")
    amazon_marketplace_id = models.CharField("Marketplace ID", max_length=40, default="A1PA6795UKMFR9",
                                             help_text="A1PA6795UKMFR9 — Німеччина (amazon.de).")
    amazon_since = models.DateField(
        "Покупки від дати", null=True, blank=True,
        help_text="З якої дати забрати покупки першого разу. Порожньо — за останні 30 днів.")
    interval_minutes = models.PositiveSmallIntegerField(
        "Нові покупки — як часто, хв", default=60,
        help_text="Рахунки, які ще готуються, і надсилання в Pleo перевіряються щохвилини, поки є що робити.")

    pleo_enabled = models.BooleanField(
        "Прикріплювати рахунки до витрат у Pleo", default=False,
        help_text="Рахунок прикріплюється лише до витрати по картці, яку Minerva знайшла в Pleo "
                  "(та сама сума й валюта, дата поруч, продавець — Amazon, чека ще немає).")
    pleo_api_key = models.CharField(
        "Ключ API Pleo", max_length=500, blank=True, default="",
        help_text="Pleo → Settings → API Keys (права accounting-entries:read і accounting-entries:write). "
                  "Ключі API Pleo вмикає для компанії підтримка Pleo.")
    pleo_api_base = models.CharField("Адреса API Pleo", max_length=200, default="https://external.pleo.io")
    pleo_company_id = models.CharField(
        "ID компанії в Pleo", max_length=64, blank=True, default="",
        help_text="Порожньо — Minerva візьме його з ключа сама (під час перевірки чи першого надсилання).")
    pleo_cards = models.CharField(
        "Картки Pleo (останні 4 цифри)", max_length=200, blank=True, default="",
        help_text="Через кому, напр. «4821, 0937». Порожньо — будь-яка картка: покупку іншою карткою Minerva "
                  "просто не знайде серед витрат Pleo.")
    pleo_days = models.PositiveSmallIntegerField("Дата витрати — різниця до, днів", default=3)
    pleo_wait_days = models.PositiveSmallIntegerField(
        "Чекати витрату в Pleo, днів", default=14,
        help_text="Не знайшлась за цей час — «пари в Pleo немає» (можна знову: дія «🔄 Шукати в Pleo ще раз»).")

    started_at = models.DateTimeField(null=True, blank=True)
    synced_until = models.DateTimeField("Покупки забрано до", null=True, blank=True)
    last_fetch_at = models.DateTimeField("Востаннє забрано покупки", null=True, blank=True)
    last_run_at = models.DateTimeField("Останній запуск", null=True, blank=True)
    last_ok = models.BooleanField(null=True, blank=True)
    last_note = models.CharField("Результат", max_length=500, blank=True, default="")
    cron_seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "🛒 Amazon Business → Pleo: підключення"
        verbose_name_plural = "🛒 Amazon Business → Pleo: підключення"

    def __str__(self):
        return "Amazon Business → Pleo"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls) -> "AmazonPleoSettings":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @property
    def amazon_ready(self) -> bool:
        return bool(self.amazon_client_id and self.amazon_client_secret and self.amazon_refresh_token)

    @property
    def pleo_ready(self) -> bool:
        return bool(self.pleo_api_key)

    def card_list(self) -> list[str]:
        import re
        return re.findall(r"\b\d{4}\b", self.pleo_cards or "")


class AmazonPurchase(models.Model):
    """Покупка Amazon Business = одна транзакція (списання / повернення) з Reconciliation API."""

    CHARGE, REFUND, OVERREFUND = "CHARGE", "REFUND", "OVERREFUND"
    KINDS = [(CHARGE, "Покупка"), (REFUND, "Повернення"), (OVERREFUND, "Повернення понад суму")]

    INV_NEW, INV_WAIT, INV_DONE, INV_NONE = "new", "wait", "done", "none"
    INVOICE_STATES = [(INV_NEW, "⏳ Ще не запитано"), (INV_WAIT, "⏳ Amazon готує"), (INV_DONE, "📄 Є"),
                      (INV_NONE, "⚠️ Немає")]

    P_WAIT, P_SENDING, P_SENT, P_ACCEPTED, P_INBOX = "wait", "sending", "sent", "accepted", "inbox"
    P_NOT_FOUND, P_UNRESOLVED, P_ERROR, P_SKIP, P_NA = "not_found", "unresolved", "error", "skip", "na"
    P_HAS = "has"
    PLEO_STATES = [
        (P_WAIT, "⏳ Чекає витрату в Pleo"), (P_SENDING, "📤 Надсилається"), (P_SENT, "✅ Прикріплено в Pleo"),
        (P_ACCEPTED, "🕓 Pleo ще зіставляє"), (P_INBOX, "📥 У Receipt Inbox Pleo"),
        (P_HAS, "☑️ У Pleo вже є чек"),
        (P_NOT_FOUND, "❔ Пари в Pleo немає"), (P_UNRESOLVED, "⚠️ Pleo не знайшов картку / людину"),
        (P_ERROR, "⚠️ Помилка"), (P_SKIP, "🙈 Не надсилати"), (P_NA, "— Не для Pleo"),
    ]

    transaction_id = models.CharField("ID транзакції Amazon", max_length=120, unique=True)
    kind = models.CharField("Вид", max_length=12, choices=KINDS, default=CHARGE)
    date = models.DateTimeField("Дата")
    amount = models.DecimalField("Сума", max_digits=12, decimal_places=2, default=Decimal("0"))
    currency = models.CharField("Валюта", max_length=3, default="EUR")
    payment = models.CharField("Спосіб оплати", max_length=60, blank=True, default="")
    card_last4 = models.CharField("Картка (4 цифри)", max_length=4, blank=True, default="")
    buyer = models.CharField("Хто купив", max_length=200, blank=True, default="")
    seller = models.CharField("Продавець", max_length=300, blank=True, default="")
    title = models.CharField("Що куплено", max_length=500, blank=True, default="")
    order_ids = models.CharField("Замовлення Amazon", max_length=300, blank=True, default="")
    invoice_number = models.CharField("Номер рахунку", max_length=120, blank=True, default="")
    raw = models.JSONField("Дані Amazon", default=dict, blank=True)

    invoice_state = models.CharField("Рахунок", max_length=8, choices=INVOICE_STATES, default=INV_NEW)
    docs = models.JSONField(
        "Запити рахунків", default=list, blank=True,
        help_text="[{order, shipment, report, state, tries, at, note}] — один запит Document API на відправку.")
    invoice_note = models.CharField("Примітка до рахунку", max_length=300, blank=True, default="")

    pleo_state = models.CharField("Pleo", max_length=12, choices=PLEO_STATES, default=P_WAIT)
    pleo_entry_id = models.CharField("Витрата в Pleo", max_length=64, blank=True, default="")
    pleo_merchant = models.CharField("Продавець у Pleo", max_length=120, blank=True, default="")
    pleo_note = models.CharField("Примітка Pleo", max_length=300, blank=True, default="")
    pleo_sent_at = models.DateTimeField("Надіслано в Pleo", null=True, blank=True)
    pleo_since = models.DateTimeField("Шукати в Pleo від", null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Покупка Amazon Business"
        verbose_name_plural = "🛒 Покупки Amazon Business → Pleo"
        ordering = ["-date", "-pk"]
        indexes = [models.Index(fields=["invoice_state"], name="acc_amz_invoice_state"),
                   models.Index(fields=["pleo_state"], name="acc_amz_pleo_state")]

    def __str__(self):
        return f"{self.date:%d.%m.%Y} · {self.amount} {self.currency} · {self.order_ids or self.transaction_id}"

    def order_list(self) -> list[str]:
        return [o for o in (self.order_ids or "").split(", ") if o]


def _amazon_upload(instance, filename):
    from django.utils import timezone
    when = instance.purchase.date if instance.purchase_id and instance.purchase.date else timezone.now()
    return f"accounting/amazon/{when:%Y}/{when:%m}/{filename}"


class AmazonInvoiceFile(models.Model):
    """PDF рахунку чи кредит-ноти з Document API (файл — у MEDIA accounting/amazon/<рік>/<місяць>/)."""

    INVOICE, CREDIT = "invoice", "credit"

    purchase = models.ForeignKey(AmazonPurchase, on_delete=models.CASCADE, related_name="files",
                                 verbose_name="Покупка")
    file = models.FileField("Файл", upload_to=_amazon_upload, max_length=300)
    name = models.CharField("Назва", max_length=200)
    kind = models.CharField("Вид", max_length=8, default=INVOICE,
                            choices=[(INVOICE, "Рахунок"), (CREDIT, "Кредит-нота")])
    sha256 = models.CharField(max_length=64)
    size = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Рахунок Amazon (PDF)"
        verbose_name_plural = "Рахунки Amazon (PDF)"
        ordering = ["pk"]
        constraints = [models.UniqueConstraint(fields=["purchase", "sha256"], name="acc_amz_file_unique")]

    def __str__(self):
        return self.name
