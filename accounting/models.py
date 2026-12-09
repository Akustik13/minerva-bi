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
