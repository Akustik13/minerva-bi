from __future__ import annotations

from decimal import Decimal
from typing import Optional

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.core.validators import MinValueValidator
from django.core.exceptions import ValidationError


class ProductCategory(models.Model):
    """Словник категорій товарів — редагується з адмін-інтерфейсу."""
    slug  = models.CharField("Код (slug)", max_length=64, unique=True,
                             help_text="Латиниця, без пробілів. Зберігається в товарах.")
    name  = models.CharField("Назва", max_length=128)
    color = models.CharField("Колір бейджу", max_length=16, default="#607d8b",
                             help_text="HEX, напр. #e91e63")
    # значок перед назвою в бейджі (inventory/category_badges.py: палітра, перевірка, вигляд); порожньо — без значка
    icon  = models.CharField("Значок бейджу", max_length=8, blank=True, default="",
                             help_text="Емодзі перед назвою категорії в списках; порожньо — без значка.")
    order = models.PositiveSmallIntegerField("Порядок", default=0)

    # ── Митне оформлення (CN23) ────────────────────────────────────────────────
    customs_hs_code = models.CharField(
        "HS-Code (категорія)", max_length=20, blank=True, default="",
        help_text="Загальний HS-код для категорії — підставляється якщо у товару не заданий власний",
    )
    customs_description_de = models.CharField(
        "Опис товару (DE/EN)", max_length=255, blank=True, default="",
        help_text="Наприклад: Antennen, Kabel, Elektronische Bauteile. "
                  "Друкується в CN23 → Description of Contents",
    )
    customs_country_of_origin = models.CharField(
        "Країна походження (ISO 2)", max_length=2, blank=True, default="DE",
        help_text="Дефолт для товарів категорії без заданої країни. ISO-2: DE, UA, CN, US…",
    )

    class Meta:
        ordering = ["order", "name"]
        verbose_name = _("Категорія товару")
        verbose_name_plural = _("Категорії товарів")

    def __str__(self):
        return self.name

    @property
    def label(self) -> str:
        """«📡 Антени» — значок і назва (списки вибору, фільтри; без значка — лише назва)."""
        return f"{self.icon} {self.name}" if self.icon else self.name

    @property
    def badge_html(self):
        """Бейдж категорії, як у списках: значок + назва на кольорі категорії."""
        from inventory.category_badges import badge
        return badge(self.name, self.color, self.icon)


class Product(models.Model):
    """Single SKU entry.

    - Stock is NOT stored here (derived from InventoryTransaction)
    - For assemblies we keep a simple BOM (ProductComponent)
    """

    class Kind(models.TextChoices):
        FINISHED = "finished", "Готовий товар (для продажу)"
        COMPONENT = "component", "Компонент (для складання)"

    class BomType(models.TextChoices):
        NONE = "none", "Без BOM"
        KEY = "key", "Ключові компоненти (простий BOM)"
        # 🏭 виріб збирають наперед (LNA: плата + чіп + корпус): продаж списує лише готовий виріб, компоненти —
        # «🔧 Зібрати N» (inventory/services/assembly.py); «Ключові компоненти» — комплект при відправці
        ASSEMBLED = "assembled", "🏭 Збирається заздалегідь (виробництво)"

    class UnitType(models.TextChoices):
        """Визначає тип одиниці виміру товару"""
        PIECE = "piece", "Штуки (цілі числа)"
        METER = "meter", "Метри (дробні числа)"
        KILOGRAM = "kilogram", "Кілограми (дробні числа)"
        LITER = "liter", "Літри (дробні числа)"
        SET = "set", "Комплекти (цілі числа)"

    sku = models.CharField("Артикул (SKU)", max_length=255, unique=True)
    sku_short = models.CharField("Короткий артикул", max_length=255, blank=True, default="")
    name = models.CharField("Назва", max_length=255, blank=True, default="")
    name_export = models.CharField(
        "Назва (EN/DE) для документів", max_length=255, blank=True, default="",
        help_text="Англійська або німецька назва — друкується у Packing List, Proforma та CN23. "
                  "Якщо порожньо — використовується основна назва.",
    )
    category = models.CharField("Категорія", max_length=64, default="other",
                               help_text="Оберіть з довідника або введіть slug вручну")

    class Lifecycle(models.TextChoices):
        ACTIVE       = "active", "Активний"
        NRND         = "nrnd", "Не рекомендовано для нових розробок (NRND)"
        DISCONTINUED = "discontinued", "Знято з виробництва (EOL)"

    lifecycle_status = models.CharField(
        "Життєвий цикл", max_length=16, choices=Lifecycle.choices, default=Lifecycle.ACTIVE,
        help_text="NRND — радимо нову версію; EOL — знято з виробництва, в магазині продається лише залишок.",
    )
    successor = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="predecessors",
        verbose_name="Рекомендована заміна (нова версія)",
        help_text="Показується на сайті біля NRND / EOL товару як «Nachfolger».",
    )
    kind = models.CharField(
        "Тип товару",
        max_length=20,
        choices=Kind.choices,
        default=Kind.FINISHED,
        help_text="Готовий товар — виріб для продажу; компонент — запчастина для складання за BOM"
    )
    bom_type = models.CharField(
        "BOM (комплектація)",
        max_length=20,
        choices=BomType.choices,
        default=BomType.NONE,
        help_text="Ключові компоненти — комплект при відправці: продаж списує виріб і його компоненти (антена + "
                  "кабель). Збирається заздалегідь — виріб збирають наперед кнопкою «🔧 Зібрати» (компоненти "
                  "списуються тоді), продаж списує лише готовий виріб. Без BOM — простий товар"
    )
    
    # НОВЕ ПОЛЕ: тип одиниці виміру
    unit_type = models.CharField(
        "Одиниця виміру",
        max_length=20, 
        choices=UnitType.choices, 
        default=UnitType.PIECE,
        help_text="Визначає чи товар вимірюється в цілих числах (штуки) чи дробних (метри, кг)"
    )
    
    manufacturer   = models.CharField("Виробник", max_length=255, blank=True, default="")
    purchase_price = models.DecimalField("Ціна закупки", max_digits=18, decimal_places=4,
                                         null=True, blank=True)
    sale_price     = models.DecimalField("Ціна продажу", max_digits=18, decimal_places=4,
                                         null=True, blank=True)
    reorder_point  = models.PositiveIntegerField("Точка дозамовлення", default=0,
                                                 help_text="При залишку нижче цього значення — дозамовити")
    lead_time_days = models.PositiveSmallIntegerField("Термін поставки (дні)", null=True, blank=True)
    notes = models.TextField("Нотатки", blank=True, default="")
    # ── Базові ціни за кількістю (ступені) — власні ціни Minerva ──
    # Початково можуть бути імпортовані з DigiKey; далі змінюються вручну. Кожна зміна — у ProductPriceHistory.
    base_prices = models.JSONField(
        "Базові ціни (ступені)", default=list, blank=True,
        help_text='[{"min_qty": 1, "unit_price": "4.89"}, {"min_qty": 10, "unit_price": "4.52"}, …]',
    )
    base_price_currency = models.CharField("Валюта базових цін", max_length=3, default="EUR")
    base_prices_source = models.CharField("Звідки базові ціни", max_length=200, blank=True, default="")
    base_prices_updated_at = models.DateTimeField("Базові ціни змінено", null=True, blank=True)
    base_prices_updated_by = models.CharField("Ким змінено базові ціни", max_length=150, blank=True, default="")
    tech_attributes = models.JSONField(
        "Технічні атрибути", default=dict, blank=True,
        help_text="Технічні параметри компонента (частота, смуга, тип тощо). Синхронізується з DigiKey лістингом."
    )
    is_active = models.BooleanField("Активний", default=True,
                                    help_text="Неактивний товар не показується в аналізі запасів і огляді складу.")

    # ── Інтернет-магазин (сайт, API /api/v1/shop/products/) ──
    shop_visible = models.BooleanField(
        "Показувати в інтернет-магазині", default=False, db_index=True,
        help_text="Товар з'являється в магазині на сайті (через API).",
    )
    shop_price = models.DecimalField(
        "Ціна в магазині (нетто)", max_digits=18, decimal_places=4, null=True, blank=True,
        help_text="Порожньо — використовується «Ціна продажу».",
    )
    # Лот в інтернет-магазинах за замовчуванням (shop/lots.py); позиція магазину може задати свій
    shop_min_qty = models.PositiveIntegerField(
        "Мін. замовлення в магазинах, шт.", default=1, validators=[MinValueValidator(1)],
        help_text="Менше покупець замовити не може; ціна за 1 шт. і ступені нижче на сайті не показуються. "
                  "1 — без обмежень.",
    )
    shop_qty_step = models.PositiveIntegerField(
        "Крок, шт.", default=1, validators=[MinValueValidator(1)],
        help_text="Від мінімуму кроками: мін. 1000 і крок 1000 → 1000, 2000, 3000… 1 — будь-яка кількість.",
    )
    shop_qty_choices = models.JSONField(
        "Лише ці кількості", default=list, blank=True,
        help_text="Напр. «1000; 5000; 10000» — покупець вибирає одну з них (мінімум і крок тоді не діють).",
    )

    # ── Митне оформлення ─────────────────────────────────────────────────────
    hs_code           = models.CharField("HS-код (митний)", max_length=20, blank=True, default="")
    country_of_origin = models.CharField("Країна виробника", max_length=2, blank=True, default="")
    net_weight_g      = models.DecimalField("Вага нетто (г/шт)", max_digits=12, decimal_places=4,
                                           null=True, blank=True)
    WEIGHT_SOURCES = [
        ("", "—"),
        ("datasheet", "📄 З даташита"),
        ("manual", "✍️ Внесено вручну"),
        ("customs", "🛃 З митної декларації"),
        ("agent", "🤖 Агент"),
    ]
    net_weight_source = models.CharField("Звідки вага", max_length=12, blank=True, default="",
                                         choices=WEIGHT_SOURCES)
    net_weight_note   = models.CharField(
        "Вага: примітка", max_length=300, blank=True, default="",
        help_text="Цитата з даташита або результат перевірки («у даташиті ваги немає»).",
    )
    net_weight_checked_at = models.DateTimeField("Даташит на вагу перевірено", null=True, blank=True)

    # ── Медіа та документи ────────────────────────────────────────────────────
    datasheet_url  = models.URLField("Посилання на Datasheet", blank=True, default="")
    datasheet_file = models.FileField(
        "Datasheet (PDF файл)", upload_to="products/datasheets/",
        null=True, blank=True,
        help_text="Завантажте PDF з ПК. Якщо заповнено — має пріоритет над посиланням.",
    )
    image_url     = models.URLField("Зображення (URL)", blank=True, default="")
    image         = models.ImageField("Зображення (файл)", upload_to="products/images/",
                                      null=True, blank=True)
    image_key     = models.CharField(
        "Фото: спільний файл", max_length=120, blank=True, default="",
        help_text="Для посилань за правилом (Налаштування складу). Порожньо — артикул товару; "
                  "однакове значення в кількох товарах = одне спільне фото.")
    datasheet_key = models.CharField(
        "Даташит: спільний файл", max_length=120, blank=True, default="",
        help_text="Порожньо — артикул товару; однакове значення в кількох товарах = один спільний даташит.")
    updated_at    = models.DateTimeField("Змінено", auto_now=True, db_index=True,
                                         help_text="Будь-яка зміна картки товару (для API changed_since / RAG).")

    class Meta:
        verbose_name = "Товар"
        verbose_name_plural = "Товари"

    def __str__(self) -> str:
        return self.sku

    def save(self, *args, **kwargs):
        # auto_now не спрацьовує при save(update_fields=[…]) без updated_at — додаємо його
        fields = kwargs.get("update_fields")
        if fields is not None and "updated_at" not in fields:
            kwargs["update_fields"] = list(fields) + ["updated_at"]
        super().save(*args, **kwargs)

    @property
    def image_display_url(self) -> str:
        """Returns best available image URL without raising ValueError on empty ImageField."""
        if self.image and self.image.name:
            try:
                return self.image.url
            except Exception:
                pass
        return self.image_url or ""

    @property
    def datasheet_display_url(self) -> str:
        """Returns uploaded datasheet URL if available, else datasheet_url."""
        if self.datasheet_file and self.datasheet_file.name:
            try:
                return self.datasheet_file.url
            except Exception:
                pass
        return self.datasheet_url or ""

    @property
    def shop_effective_price(self):
        """Ціна для інтернет-магазину: shop_price, інакше sale_price."""
        return self.shop_price if self.shop_price is not None else self.sale_price

    def is_fractional_unit(self) -> bool:
        """Повертає True якщо товар може мати дробну кількість"""
        return self.unit_type in [
            self.UnitType.METER,
            self.UnitType.KILOGRAM,
            self.UnitType.LITER,
        ]

    def get_decimal_places(self) -> int:
        """Повертає кількість десяткових знаків для цього типу товару"""
        if self.is_fractional_unit():
            return 3
        return 0


class ProductAlias(models.Model):
    alias = models.CharField("Аліас (інший артикул)", max_length=255, unique=True)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, verbose_name="Товар")

    class Meta:
        verbose_name = "Аліас артикула"
        verbose_name_plural = "Аліаси артикулів"

    def __str__(self) -> str:
        return self.alias


class Location(models.Model):
    class LocationType(models.TextChoices):
        FINISHED = "finished", "Готова продукція 🏭"
        COMPONENTS = "components", "Компоненти & Матеріали 🔧"
        PCB = "pcb", "Плати (PCB) 🟩"
        OTHER = "other", "Інше (загальний склад)"

    # склади, що приймають будь-який товар (готовий і компонент); «Готова продукція» — лише готові,
    # «Компоненти & Матеріали» — лише компоненти (stock._check_location_kind)
    MIXED_TYPES = ("other", "pcb")

    code = models.CharField("Код", max_length=50, unique=True, blank=True,
                            help_text="Порожньо — Minerva дасть код сама з назви (напр. «Плати» → PLATY).")
    name = models.CharField("Назва", max_length=255, blank=True, default="")
    location_type = models.CharField(
        "Тип складу",
        max_length=20,
        choices=LocationType.choices,
        default=LocationType.OTHER,
        help_text="Що тут може лежати: «Готова продукція» — лише готові товари, «Компоненти & Матеріали» — "
                  "лише компоненти, «Плати (PCB)» і «Інше» — будь-що.",
    )
    # вигляд мітки складу в списках (inventory/location_look.py); порожньо — значок / колір типу складу
    icon = models.CharField("Значок", max_length=8, blank=True, default="",
                            help_text="Емодзі перед кодом складу в списках; порожньо — значок типу складу.")
    color = models.CharField("Колір", max_length=16, blank=True, default="",
                             help_text="Колір мітки складу; порожньо — колір типу складу.")
    is_active = models.BooleanField("Активна", default=True)

    class Meta:
        verbose_name = "Локація складу"
        verbose_name_plural = "📍 Локації складу"

    def __str__(self) -> str:
        return f"{self.code} ({self.get_location_type_display()})"

    def save(self, *args, **kwargs):
        # код порожній — з назви (або типу), без повтору; назва порожня — код
        self.code = (self.code or "").strip()
        if not self.code:
            from inventory.location_look import make_code
            self.code = make_code(self.name, self.location_type, exclude_pk=self.pk)
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = list(set(kwargs["update_fields"]) | {"code"})
        super().save(*args, **kwargs)


class InventoryTransaction(models.Model):
    class TxType(models.TextChoices):
        INCOMING   = "Incoming",   "Прихід (Incoming)"
        OUTGOING   = "Outgoing",   "Витрата (Outgoing)"
        ADJUSTMENT = "Adjustment", "Коригування (Adjustment)"
        RESERVED   = "Reserved",   "Резерв"

    tx_type = models.CharField("Тип руху", max_length=20, choices=TxType.choices)
    qty = models.DecimalField("Кількість", max_digits=18, decimal_places=3)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, verbose_name="Товар")
    location = models.ForeignKey(Location, on_delete=models.CASCADE, verbose_name="Локація")
    ref_doc = models.CharField("Документ / підстава", max_length=255, blank=True, default="",
                               help_text="Напр. «Брак 29.10» або «Повернення 102497269».")
    external_key = models.CharField("Ключ руху", max_length=255, unique=True,
                                    help_text="Унікальний ключ: повтор з тим самим ключем не створює другий рух.")
    tx_date = models.DateTimeField("Дата руху", default=timezone.now)
    created_at = models.DateTimeField("Записано", auto_now_add=True)
    performed_by = models.ForeignKey(
        "auth.User",
        null=True, blank=True,
        on_delete=models.SET_NULL,
        verbose_name="Виконавець",
        related_name="inventory_transactions",
    )

    class Meta:
        verbose_name = "Рух складу"
        verbose_name_plural = "Транзакції (рухи складу)"
        indexes = [
            models.Index(fields=["product", "location"]),
            models.Index(fields=["tx_type"]),
            models.Index(fields=["tx_date"]),
        ]

    def __str__(self) -> str:
        return f"{self.tx_type} {self.qty} {self.product} ({self.location})"

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.product and self.qty:
            if not self.product.is_fractional_unit():
                if self.qty != int(self.qty):
                    raise ValidationError({
                        'qty': f'Товар "{self.product.sku}" вимірюється в штуках. '
                               f'Кількість має бути цілим числом.'
                    })

        # Перевіра: компоненти не мають бути на finished складі
        if self.product and self.location:
            is_component = self.product.kind == Product.Kind.COMPONENT
            is_finished_location = self.location.location_type == Location.LocationType.FINISHED

            if is_component and is_finished_location:
                raise ValidationError(
                    f'⚠️ Компонент "{self.product.sku}" не може бути розміщений '
                    f'на складі готової продукції "{self.location.code}". '
                    f'Використайте склад компонентів.'
                )

            # І навпаки: готові товари на компонентному складі (попередження)
            is_finished_product = self.product.kind == Product.Kind.FINISHED
            is_components_location = self.location.location_type == Location.LocationType.COMPONENTS

            if is_finished_product and is_components_location:
                raise ValidationError(
                    f'⚠️ Готова продукція "{self.product.sku}" не повинна бути на складі компонентів. '
                    f'Використайте склад готової продукції.'
                )


class ProductComponent(models.Model):
    parent = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="components")
    component = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="used_in")
    qty_per = models.DecimalField(
        max_digits=18, 
        decimal_places=3, 
        default=Decimal("1.000"),
        validators=[MinValueValidator(Decimal('0.001'))],
        help_text="Кількість компонента на одиницю готового виробу"
    )
    optional = models.BooleanField(default=False)
    note = models.CharField(max_length=255, blank=True, default="")
    # Заміни: однакова група в кількох рядках — компоненти замінюють один одного (кабель 1 м на дві антени по
    # 0,5 або готовий кабель 0,5 м); при списанні й броні — за черговістю (inventory.services.stock.kit_slots)
    alt_group = models.CharField(
        "🔁 Заміна (група)", max_length=40, blank=True, default="",
        help_text="Однакова назва в кількох рядках — ці компоненти замінюють один одного (кожен зі своєю "
                  "кількістю на виріб). Порожньо — звичайний компонент.",
    )
    alt_order = models.PositiveSmallIntegerField(
        "Черговість", default=1,
        help_text="У групі заміни: 1 — брати першим, решту — коли першого не вистачає.",
    )

    class Meta:
        unique_together = (("parent", "component"),)

    def __str__(self) -> str:
        return f"{self.parent.sku} needs {self.qty_per}x {self.component.sku}"


class Supplier(models.Model):
    name           = models.CharField("Назва", max_length=255, unique=True)
    contact_person = models.CharField("Контактна особа", max_length=255, blank=True, default="")
    email          = models.EmailField("Email", blank=True, default="")
    phone          = models.CharField("Телефон", max_length=50, blank=True, default="")
    website        = models.URLField("Веб-сайт", blank=True, default="")
    payment_terms  = models.CharField("Умови оплати", max_length=100, blank=True, default="",
                                      help_text="напр. Net 30, Prepayment, 50/50")
    currency       = models.CharField("Валюта", max_length=3, blank=True, default="EUR")
    notes          = models.TextField("Нотатки", blank=True, default="")
    addr_street    = models.CharField("Вулиця, будинок", max_length=300, blank=True, default="")
    addr_city      = models.CharField("Місто", max_length=100, blank=True, default="")
    addr_zip       = models.CharField("Поштовий індекс", max_length=20, blank=True, default="")
    addr_country   = models.CharField("Країна (ISO 2)", max_length=2, blank=True, default="")

    # ── 🏭 Постачальники: категорії, стан, звідки взявся (suppliers/ — контакти, візитки, запити, аналіз) ──
    # 🚦 етап — один на постачальника, у порядку роботи (suppliers/services/stages.py: групи, переходи, історія)
    STATUS_ACTIVE, STATUS_POTENTIAL, STATUS_PAUSED, STATUS_BLOCKED = "active", "potential", "paused", "blocked"
    STATUS_REVIEW, STATUS_CONTACT, STATUS_WAITING, STATUS_REPLIED, STATUS_TESTING, STATUS_REJECTED = (
        "review", "contact", "waiting", "replied", "testing", "rejected")
    STATUS_CHOICES = [
        (STATUS_POTENTIAL, "🌱 Нові"),
        (STATUS_REVIEW, "🔍 Перевірити"),
        (STATUS_CONTACT, "✉️ Написати"),
        (STATUS_WAITING, "⏳ Чекаємо відповідь"),
        (STATUS_REPLIED, "💬 Відповіли"),
        (STATUS_TESTING, "🧪 Тестуємо"),
        (STATUS_ACTIVE, "✅ Працюємо"),
        (STATUS_PAUSED, "⏸ Не зараз"),
        (STATUS_REJECTED, "✖ Не підходить"),
        (STATUS_BLOCKED, "⛔ Не працювати"),
    ]
    SOURCE_CHOICES = [("manual", "вручну"), ("mail", "з листа"), ("card", "з візитки / флаєра"),
                      ("discover", "знайдено в пошті"), ("ai", "AI"), ("import", "імпорт / API")]
    categories = models.ManyToManyField(
        "suppliers.SupplierCategory", blank=True, related_name="suppliers", verbose_name="Категорії",
        help_text="Виробники кабелів, виробники плат, закупка компонентів… — постачальник може бути в кількох.")
    status = models.CharField("Етап", max_length=12, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    stage_reason = models.CharField(
        "Чому", max_length=300, blank=True, default="",
        help_text="Коротко, чому відсіяли чи відклали: «MOQ 10 000», «дорого», «не відповідають», «лише кабелі». "
                  "Для «✖ Не підходить» — обов'язково.")
    next_step = models.CharField("Наступний крок", max_length=200, blank=True, default="",
                                 help_text="Що зробити далі: «надіслати RFQ на плати», «попросити зразки»…")
    next_date = models.DateField("Коли", null=True, blank=True)
    stage_at = models.DateTimeField("Етап з", null=True, blank=True, editable=False)
    description = models.TextField("Що роблять / продають", blank=True, default="",
                                   help_text="Коротко: продукція, технології, сильні сторони.")
    vat_id = models.CharField("VAT ID / USt-IdNr.", max_length=40, blank=True, default="")
    domains = models.CharField(
        "Поштові домени", max_length=300, blank=True, default="",
        help_text="Через кому, напр. «pcbway.com, pcbway.cn» — листи з цих доменів належать постачальнику "
                  "(домен з email, сайту й контактних осіб Minerva бере й так).")
    rating = models.PositiveSmallIntegerField("Наша оцінка", null=True, blank=True,
                                              help_text="1–5 ⭐ — ваша оцінка; Minerva рахує й свою з закупівель і пошти.")
    source = models.CharField("Звідки взявся", max_length=12, choices=SOURCE_CHOICES, default="manual", blank=True)
    created_at = models.DateTimeField("Додано", null=True, blank=True, default=timezone.now)

    def __str__(self) -> str:
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.status == self.STATUS_REJECTED and not (self.stage_reason or "").strip():
            raise ValidationError({"stage_reason": "Напишіть коротко, чому не підходить — через пів року це "
                                                   "знадобиться."})


class PurchaseOrder(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ORDERED = "ordered", "Ordered"
        PARTIAL = "partial", "Partial"
        RECEIVED = "received", "Received"
        CANCELLED = "cancelled", "Cancelled"

    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchase_orders",
                                null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    code = models.CharField(max_length=32, unique=True, null=True, blank=True)
    order_date = models.DateField(default=timezone.now)
    expected_date = models.DateField(null=True, blank=True)
    received_date = models.DateField(null=True, blank=True)
    shipping_service = models.CharField(max_length=255, blank=True, default="")
    tracking_number = models.CharField(max_length=255, blank=True, default="")
    total_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=8, blank=True, default="EUR")
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Замовлення, яке зробила зовнішня система (CRM) і передала через REST API (inventory/services/purchases.py)
    external_source = models.CharField(
        "Зовнішня система", max_length=32, blank=True, default="",
        help_text="Звідки прийшло замовлення через API (напр. crm). Порожньо — створено в Minerva.")
    external_id = models.CharField(
        "Номер у зовнішній системі", max_length=64, blank=True, default="",
        help_text="Одне замовлення на пару «система + номер»: повтор з тим самим номером оновлює це замовлення.")
    supplier_order_no = models.CharField(
        "Номер замовлення / підтвердження постачальника", max_length=64, blank=True, default="")
    ordered_skus = models.CharField(
        "Що замовляли (артикули)", max_length=500, blank=True, default="",
        help_text="Через кому. Minerva дописує сама з документів закупівлі — назва Gerber-архіву «TR240401-01.zip», "
                  "файли в архіві, тема листа, артикули каталогу в рахунку. Можна виправити: ваше лишається, нове "
                  "лише додається. На склад не впливає (позиції — нижче).")
    delivered_reported_at = models.DateTimeField(
        "Доставку повідомила зовнішня система", null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["external_source", "external_id"], condition=~models.Q(external_id=""),
                                    name="po_unique_external_order"),
        ]

    def save(self, *args, **kwargs):
        creating = self.pk is None
        super().save(*args, **kwargs)
        if (self.code is None or self.code == "") and self.pk:
            self.code = f"PO-{self.pk}"
            super().save(update_fields=["code"])

    def __str__(self) -> str:
        return self.code or f"PO-{self.pk or '?'}"


class PurchaseOrderLine(models.Model):
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, null=True, blank=True)
    description = models.CharField(max_length=255, blank=True, default="")
    qty_ordered = models.DecimalField(max_digits=18, decimal_places=3, default=Decimal("0"))
    qty_received = models.DecimalField(max_digits=18, decimal_places=3, default=Decimal("0"))
    unit_price = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=8, blank=True, default="EUR")
    notes = models.CharField(max_length=255, blank=True, default="")
    external_line_id = models.CharField(
        "Позиція у зовнішній системі", max_length=64, blank=True, default="",
        help_text="За цим номером API знаходить позицію при оновленні й доставці (інакше — за артикулом).")
    external_sku = models.CharField(
        "Артикул із зовнішньої системи", max_length=100, blank=True, default="",
        help_text="Як його передала зовнішня система (товару з таким артикулом у Minerva може не бути).")

    def __str__(self) -> str:
        p = self.product.sku if self.product_id else (self.description or "line")
        return f"{self.purchase_order}: {p}"

    def clean(self):
        from django.core.exceptions import ValidationError
        
        if self.product:
            if self.qty_ordered and not self.product.is_fractional_unit():
                if self.qty_ordered != int(self.qty_ordered):
                    raise ValidationError({
                        'qty_ordered': f'Товар "{self.product.sku}" вимірюється в штуках. '
                                      f'Замовлена кількість має бути цілим числом.'
                    })
            
            if self.qty_received and not self.product.is_fractional_unit():
                if self.qty_received != int(self.qty_received):
                    raise ValidationError({
                        'qty_received': f'Товар "{self.product.sku}" вимірюється в штуках. '
                                       f'Отримана кількість має бути цілим числом.'
                    })


def validate_url_template(value: str):
    """Правило посилання: http(s)://…; {key} — місце для артикула (або спільного файлу)."""
    if value and not value.strip().startswith(("http://", "https://")):
        raise ValidationError("Посилання має починатися з http:// або https://, "
                              "напр. https://example.com/download.php?file={key}.pdf")


def complete_url_template(value: str, ext: str) -> str:
    """Лише початок адреси («…?file=») → «…?file={key}.pdf»: артикул і розширення в кінці."""
    value = (value or "").strip()
    return value + "{key}" + ext if value and "{key}" not in value else value


class InventorySettings(models.Model):
    """Налаштування модуля складу — синглтон (завжди pk=1)."""

    class DeductOn(models.TextChoices):
        CREATION  = "creation",  "При створенні замовлення"
        SHIPPED   = "shipped",   "При зміні статусу на «Відправлено»"
        DELIVERED = "delivered", "При зміні статусу на «Доставлено»"

    deduct_on = models.CharField(
        "Списувати товар зі складу",
        max_length=16,
        choices=DeductOn.choices,
        default=DeductOn.CREATION,
        help_text="Коли автоматично зменшувати залишок при продажах.",
    )
    add_on_po_receive = models.BooleanField(
        "Додавати при надходженні закупівлі",
        default=True,
        help_text="Автоматично збільшувати залишок при зміні qty_received у замовленні на закупівлю.",
    )
    default_location = models.CharField(
        "Локація за замовчуванням",
        max_length=50,
        default="MAIN",
        help_text="Код складської локації для нових транзакцій (наприклад: MAIN, WAREHOUSE-A).",
    )
    API_DELIVERY_RECEIVE, API_DELIVERY_ARRIVED = "receive", "arrived"
    api_delivery_mode = models.CharField(
        "Зовнішня система повідомила «доставлено»", max_length=10, default=API_DELIVERY_RECEIVE,
        choices=[(API_DELIVERY_RECEIVE, "Одразу оприбуткувати на склад (без дублікатів)"),
                 (API_DELIVERY_ARRIVED, "Лише позначити «прибуло» — оприбуткує склад у Minerva")],
        help_text="REST API /purchase-orders/…/deliveries/ (закупівлі, які зробила CRM). "
                  "Оприбуткування — як «Додавати при надходженні закупівлі».")
    # 📥 Вхідна посилка (Відправлення «📥 До нас») стала «Доставлено» — shipping/services/incoming.py on_delivered
    INCOMING_OFF, INCOMING_NOTIFY, INCOMING_ARRIVED, INCOMING_RECEIVE = "off", "notify", "arrived", "receive"
    incoming_delivered = models.CharField(
        "📥 Вхідну посилку доставлено", max_length=10, default=INCOMING_NOTIFY,
        choices=[(INCOMING_OFF, "— Нічого (лише загальне сповіщення про відправлення)"),
                 (INCOMING_NOTIFY, "🔔 Повідомити — лист і Telegram з закупівлею й позиціями"),
                 (INCOMING_ARRIVED, "📦 Повідомити й позначити закупівлю «прибуло» — оприбутковує людина"),
                 (INCOMING_RECEIVE, "✅ Повідомити й одразу оприбуткувати на склад")],
        help_text="Коли трекінг показав «Доставлено» для вхідної посилки (📥 До нас) з закупівлею. Оприбуткування — "
                  "усе, що ще не отримано за закупівлею, один раз; кілька посилок на одну закупівлю — коли доставлені "
                  "всі. Недовкладення чи пересорт тоді треба виправляти вручну.")
    incoming_notify_email = models.BooleanField(
        "✉️ Повідомлення на пошту", default=True,
        help_text="Адреси й SMTP — «Налаштування → Сповіщення».")
    incoming_notify_telegram = models.BooleanField(
        "💬 Повідомлення в Telegram", default=True,
        help_text="Бот і чат — «Налаштування → Сповіщення».")
    allow_negative_stock = models.BooleanField(
        "Дозволити від'ємний залишок",
        default=True,
        help_text="Дозволити відвантаження навіть якщо залишок менший за 0.",
    )
    low_stock_alert_enabled = models.BooleanField(
        "Попередження про низький залишок",
        default=True,
        help_text="Попередження в інтерфейсі: сторінка «Сигнали» (і лічильник у меню) та картка «Критичний склад» "
                  "на дашборді — товари, яких вистачить менш ніж на 1,5 місяця або доступно не більше «Точки "
                  "дозамовлення». Листи про критичний залишок — окремо, у налаштуваннях сповіщень.",
    )
    use_reservation = models.BooleanField(
        "Бронювати замовлення (не списувати одразу)",
        default=False,
        help_text=(
            "При надходженні замовлення — створювати резерв (🔒 Резерв) замість негайного списання. "
            "Товар залишається на складі, але позначається як зарезервований. "
            "При переведенні замовлення у «Відправлено» — резерв автоматично конвертується у фактичне списання."
        ),
    )

    # ── RFQ / Email замовлення ────────────────────────────────────────────────
    rfq_show_sku = models.BooleanField(
        "Показувати SKU в листі",
        default=True,
    )
    rfq_show_item_no = models.BooleanField(
        "Показувати №пп",
        default=True,
    )
    rfq_show_cable_params = models.BooleanField(
        "Показувати технічні параметри (cable params)",
        default=False,
        help_text="Додає стовпець з tech_attributes до таблиці в листі.",
    )
    rfq_email_subject = models.CharField(
        "Тема листа",
        max_length=255,
        default="Bestellung / Order Request",
    )
    rfq_email_greeting = models.TextField(
        "Вступний текст",
        default=(
            "Sehr geehrte Damen und Herren,\n\n"
            "hiermit möchten wir folgende Artikel bestellen:"
        ),
    )
    rfq_email_signature = models.TextField(
        "Підпис",
        default="Mit freundlichen Grüßen",
    )

    # ── Посилання на фото й даташити за правилом (inventory/services/media_links.py) ──
    datasheet_url_template = models.CharField(
        "Правило: посилання на даташит", max_length=300, blank=True, default="",
        validators=[validate_url_template],
        help_text="{key} — артикул товару (або «Даташит: спільний файл»), напр. "
                  "https://sevskiy.i234.me/datasheets/download.php?file={key}.pdf")
    image_url_template = models.CharField(
        "Правило: посилання на фото", max_length=300, blank=True, default="",
        validators=[validate_url_template],
        help_text="{key} — артикул товару (або «Фото: спільний файл»), напр. "
                  "https://sevskiy.i234.me/pictures/download.php?file={key}.jpg")

    class Meta:
        verbose_name = _("Налаштування складу")
        verbose_name_plural = _("⚙️ Налаштування складу")

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def save(self, *args, **kwargs):
        self.pk = 1
        self.datasheet_url_template = complete_url_template(self.datasheet_url_template, ".pdf")
        self.image_url_template = complete_url_template(self.image_url_template, ".jpg")
        super().save(*args, **kwargs)


class RFQEmailTemplate(models.Model):
    """Email template for RFQ orders, configurable per product category."""
    name = models.CharField("Назва шаблону", max_length=100)
    category = models.ForeignKey(
        'ProductCategory', on_delete=models.SET_NULL, null=True, blank=True,
        verbose_name="Категорія товарів",
        help_text="Порожньо = шаблон за замовчуванням",
        related_name='rfq_templates',
    )
    subject = models.CharField("Тема листа", max_length=255, default="Order Request")
    greeting = models.CharField(
        "Вітання", max_length=255, default="Hi {contact_person},",
        help_text="{contact_person} замінюється на ім'я контактної особи постачальника",
    )
    intro = models.TextField("Текст вступу", default="I have a new urgent RFQ:")
    signature = models.TextField("Підпис", default="Best regards,")
    footer_note = models.TextField(
        "Нотатка після таблиці", blank=True, default="",
        help_text="Наприклад: 'Please note that cable length L is measured...'",
    )
    use_cable_columns = models.BooleanField(
        "Кабельні колонки", default=False,
        help_text="Розбирає SKU кабелю (CA-…-MCx.xx-…) та формує окремі колонки: довжина, товщина, з'єднувачі",
    )
    diagram = models.ImageField(
        "Схема / зображення", upload_to='rfq_diagrams/', null=True, blank=True,
        help_text="Вставляється після таблиці в панелі Email кошика",
    )
    diagram_in_body = models.BooleanField(
        "Вставити схему в тіло листа", default=True,
        help_text="Якщо увімкнено — зображення буде вбудоване в HTML-листі. "
                  "Якщо вимкнено — показується тільки як прев'ю у панелі кошика.",
    )

    class Meta:
        verbose_name = "Шаблон RFQ Email"
        verbose_name_plural = "\U0001f4e7 Шаблони RFQ Email"
        ordering = ['category__order', 'name']

    def __str__(self):
        cat = self.category.name if self.category_id else "За замовчуванням"
        return f"{self.name} [{cat}]"


class IncomingShipment(models.Model):
    """Відстеження вхідних відправлень від постачальників."""

    class Status(models.TextChoices):
        PENDING    = 'pending',    'Очікує відправлення'
        IN_TRANSIT = 'in_transit', 'В дорозі'
        CUSTOMS    = 'customs',    'На митниці'
        ARRIVED    = 'arrived',    'Прибув на склад'
        DELIVERED  = 'delivered',  'Отримано'
        EXCEPTION  = 'exception',  'Проблема'

    purchase_order       = models.ForeignKey(
        PurchaseOrder, on_delete=models.CASCADE,
        related_name='incoming_shipments',
        verbose_name='Замовлення (PO)', null=True, blank=True,
    )
    carrier              = models.ForeignKey(
        'shipping.Carrier', on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name='Перевізник (API)',
    )
    carrier_name         = models.CharField('Перевізник', max_length=100, blank=True, default='')
    tracking_number      = models.CharField('Номер відстеження', max_length=255, blank=True, default='')
    tracking_url         = models.URLField('Посилання трекінгу', blank=True, default='')
    status               = models.CharField('Статус', max_length=20,
                                            choices=Status.choices, default=Status.PENDING)
    carrier_status_label = models.CharField('Статус від перевізника', max_length=255, blank=True, default='')
    origin_country       = models.CharField('Країна відправлення', max_length=3, blank=True, default='')
    origin_city          = models.CharField('Місто відправлення', max_length=100, blank=True, default='')
    expected_date        = models.DateField('Очікувана дата', null=True, blank=True)
    shipped_date         = models.DateField('Відправлено', null=True, blank=True)
    received_date        = models.DateField('Отримано', null=True, blank=True)
    notes                = models.TextField('Нотатки', blank=True, default='')
    tracking_events      = models.JSONField('Події трекінгу', default=list, blank=True)
    last_tracked_at      = models.DateTimeField('Останній трекінг', null=True, blank=True)
    created_at           = models.DateTimeField(auto_now_add=True)
    updated_at           = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = _('Вхідне відправлення')
        verbose_name_plural = _('Вхідні відправлення')
        ordering            = ['-created_at']

    def __str__(self):
        parts = []
        name = self.carrier_name or (self.carrier.name if self.carrier_id else '')
        if name:
            parts.append(name)
        if self.tracking_number:
            parts.append(self.tracking_number)
        if self.purchase_order_id:
            parts.append(f'← {self.purchase_order}')
        return ' '.join(parts) or f'#{self.pk}'



class PurchaseReceipt(models.Model):
    """Одна доставка закупівлі, про яку повідомила зовнішня система через API.

    Одна на (замовлення, delivery_key): повтор того самого повідомлення нічого не додає на склад."""
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="receipts",
                                       verbose_name="Закупівля")
    delivery_key = models.CharField("Ключ доставки", max_length=120,
                                    help_text="delivery_id зовнішньої системи, tracking:<номер> або all")
    delivered_at = models.DateTimeField("Доставлено", default=timezone.now)
    tracking_number = models.CharField("Трек-номер", max_length=255, blank=True, default="")
    lines = models.JSONField("Позиції", default=list, blank=True,
                             help_text="[{line, sku, qty}] — що привезла ця доставка (booked — чи оприбутковано)")
    booked = models.BooleanField("Оприбутковано на склад", default=True,
                                 help_text="Ні — лише позначено «прибуло» (налаштування складу)")
    source = models.CharField("Звідки", max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("Доставка закупівлі (API)")
        verbose_name_plural = _("Доставки закупівель (API)")
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["purchase_order", "delivery_key"],
                                               name="po_receipt_unique_delivery")]

    def __str__(self):
        return f"{self.purchase_order} · {self.delivery_key}"


def po_document_path(instance, filename):
    """MEDIA/purchase_orders/<закупівля>/<категорія>/<файл> — доступ лише з розділом «Склад» (tabele/media.py)."""
    return f"purchase_orders/{instance.purchase_order_id}/{instance.category or 'other'}/{filename}"


class PurchaseOrderDocument(models.Model):
    """📎 Документ закупівлі за категоріями: запит, пропозиція, наше замовлення, підтвердження, рахунок, оплата,
    відвантаження, митниця, сертифікати, рекламація, фото (плати, товар, коробки, упаковка). Логіка —
    inventory/services/po_documents.py; перетягнути файли на сторінку закупівлі — static/admin/js/po_drop.js."""
    RFQ, QUOTE, ORDER, CONFIRMATION = "rfq", "quote", "order", "confirmation"
    INVOICE, PAYMENT, SHIPPING, CUSTOMS = "invoice", "payment", "shipping", "customs"
    QUALITY, CLAIM, PHOTO, OTHER = "quality", "claim", "photo", "other"
    CATEGORIES = [
        (RFQ, "💬 Наш запит (RFQ)"),
        (QUOTE, "📝 Пропозиція / ціни постачальника"),
        (ORDER, "🛒 Наше замовлення (PO)"),
        (CONFIRMATION, "✅ Підтвердження замовлення"),
        (INVOICE, "🧾 Рахунок (Invoice, Proforma)"),
        (PAYMENT, "💳 Оплата"),
        (SHIPPING, "📦 Відвантаження й доставка"),
        (CUSTOMS, "🛃 Митниця"),
        (QUALITY, "📄 Сертифікати й якість"),
        (CLAIM, "↩️ Рекламація, повернення, кредит-нота"),
        (PHOTO, "📷 Фото (плати, товар, коробки, упаковка)"),
        (OTHER, "📎 Інше"),
    ]
    UPLOAD, MAIL, AGENT = "upload", "mail", "agent"
    SOURCES = [(UPLOAD, "📤 Завантажено"), (MAIL, "📧 З листа"), (AGENT, "🤖 Агент з листа")]

    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="documents",
                                       verbose_name="Закупівля")
    category = models.CharField("Категорія", max_length=20, choices=CATEGORIES, default=OTHER, db_index=True)
    file = models.FileField("Файл", upload_to=po_document_path, max_length=300)
    title = models.CharField("Назва", max_length=200, blank=True, default="",
                             help_text="Порожньо — назва файлу.")
    doc_date = models.DateField("Дата документа", null=True, blank=True)
    amount = models.DecimalField("Сума", max_digits=14, decimal_places=2, null=True, blank=True,
                                 help_text="Для рахунку й оплати — сума документа.")
    currency = models.CharField("Валюта", max_length=8, blank=True, default="")
    note = models.CharField("Примітка", max_length=255, blank=True, default="")
    source = models.CharField("Звідки", max_length=10, choices=SOURCES, default=UPLOAD)
    source_ref = models.CharField(max_length=40, blank=True, default="", db_index=True,
                                  help_text="msg:<лист>:<номер вкладення> — щоб не додати те саме вкладення двічі")
    email_message = models.ForeignKey("email_assistant.EmailMessage", null=True, blank=True,
                                      on_delete=models.SET_NULL, related_name="+", verbose_name="Лист")
    sha256 = models.CharField(max_length=64, blank=True, default="", db_index=True)
    uploaded_by = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+", verbose_name="Додав")
    created_at = models.DateTimeField("Додано", auto_now_add=True)

    class Meta:
        verbose_name = "Документ закупівлі"
        verbose_name_plural = "📎 Документи закупівлі"
        ordering = ["purchase_order", "category", "-doc_date", "-created_at"]

    def __str__(self):
        return self.title or self.file_name

    @property
    def file_name(self) -> str:
        import os
        return os.path.basename(self.file.name or "")

    def save(self, *args, **kwargs):
        if self.file and not self.sha256:                # завантажено вручну — відбиток для «вже є»
            import hashlib
            digest = hashlib.sha256()
            try:
                for chunk in self.file.chunks():
                    digest.update(chunk)
                self.sha256 = digest.hexdigest()
            except (OSError, ValueError):
                pass
        if not self.title and self.file:
            self.title = self.file_name[:200]
        super().save(*args, **kwargs)


class ProductPriceHistory(models.Model):
    """Історія змін базових цін товару: хто, коли, звідки, було → стало."""
    SOURCE_CHOICES = [
        ("digikey", "Імпорт з DigiKey"),
        ("manual", "Вручну"),
        ("api", "API"),
        ("migration", "Перенесення даних"),
    ]
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="price_history",
                                verbose_name="Товар")
    created_at = models.DateTimeField("Коли", auto_now_add=True)
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="+", verbose_name="Користувач")
    user_label = models.CharField("Хто", max_length=150, blank=True, default="")
    source = models.CharField("Джерело", max_length=12, choices=SOURCE_CHOICES, default="manual")
    currency = models.CharField("Валюта", max_length=3, blank=True, default="")
    old_prices = models.JSONField("Було", default=list, blank=True)
    new_prices = models.JSONField("Стало", default=list, blank=True)
    note = models.CharField("Примітка", max_length=255, blank=True, default="")
    # {"old_currency": "USD", "rate": "0.86", "rate_from": "USD", "rate_to": "EUR",
    #  "read": {"from": "DigiKey", "currency": "USD", "prices": [...]}} — для історії «що в що перевели»
    details = models.JSONField("Подробиці", default=dict, blank=True)

    class Meta:
        verbose_name = "Зміна базових цін"
        verbose_name_plural = "Історія базових цін"
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.product.sku}: {self.get_source_display()} {self.created_at:%d.%m.%Y %H:%M}"


class MediaLinkCheck(models.Model):
    """Перевірка посилань на фото й даташити за правилом — синглтон (pk=1): стан запуску й звіт для сторінки
    «🔗 Посилання за правилом». Змінюється лише через .update() (inventory/services/media_links.py)."""
    state = models.JSONField("Стан", default=dict, blank=True)
    rows = models.JSONField("Звіт", default=list, blank=True)

    class Meta:
        verbose_name = "Перевірка посилань на фото й даташити"
        verbose_name_plural = "Перевірка посилань на фото й даташити"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


class AIFillRun(models.Model):
    """🤖 Запуск «AI: заповнити з даташита, посилань і тексту» (inventory/services/ai_fill.py): що людина дала, що AI
    запропонував і скільки це коштувало. Бачить лише автор (панель картки — «🕘 Попередні заповнення»); у базі —
    щоб результат можна було відкрити знову в іншій вкладці й після оновлення сервера."""
    TARGETS = [("product", "Картка товару"), ("digikey", "Картка DigiKey")]
    STATUSES = [("running", "Працює"), ("done", "Готово"), ("error", "Помилка")]

    job_id = models.CharField("Завдання", max_length=32, unique=True)
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE, related_name="ai_fill_runs",
                              verbose_name="Хто запускав")
    target = models.CharField("Що заповнювали", max_length=10, choices=TARGETS, default="product")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="ai_fill_runs", verbose_name="Товар")
    listing_id = models.PositiveIntegerField("Лістинг DigiKey", null=True, blank=True, db_index=True)
    model = models.CharField("Модель", max_length=40, blank=True, default="")
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default="running")
    inputs = models.JSONField("Що дали AI", default=dict, blank=True,
                              help_text="Партномер, посилання, початок тексту, назви файлів, «🌐», «📄 даташит товару»")
    result = models.JSONField("Що запропонував AI", null=True, blank=True)
    error = models.CharField("Помилка", max_length=500, blank=True, default="")
    cost_usd = models.DecimalField("Вартість, $", max_digits=10, decimal_places=4, default=Decimal("0"))
    searches = models.PositiveIntegerField("Пошуків", default=0)
    fetches = models.PositiveIntegerField("Прочитано сторінок", default=0)
    created_at = models.DateTimeField("Запущено", auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField("Завершено", null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "AI-заповнення картки"
        verbose_name_plural = "AI-заповнення карток"

    def __str__(self) -> str:
        return f"{self.get_target_display()} · {self.created_at:%d.%m.%Y %H:%M}" if self.created_at else self.job_id
