from django.db import models
from django.core.exceptions import ValidationError
from inventory.models import Product


class SalesSource(models.Model):
    """Словник джерел замовлень — редагується з адмін-інтерфейсу."""
    slug  = models.CharField("Код (slug)", max_length=32, unique=True,
                             help_text="Латиниця, без пробілів. Зберігається в замовленнях.")
    name  = models.CharField("Назва", max_length=128)
    color = models.CharField("Колір бейджу", max_length=16, default="#607d8b",
                             help_text="HEX, напр. #e91e63")
    order = models.PositiveSmallIntegerField("Порядок", default=0)

    class Meta:
        ordering = ["order", "name"]
        verbose_name = "Джерело замовлення"
        verbose_name_plural = "Джерела замовлень"

    def __str__(self):
        return self.name


class SalesOrder(models.Model):
    DOCUMENT_TYPE_CHOICES = [
        ("SALE", "Sale"), ("SAMPLE", "Sample"), ("TRANSFER", "Transfer"),
        ("WARRANTY", "Warranty"), ("QUOTE", "Запит пропозиції"), ("OTHER", "Other"),
    ]
    source          = models.CharField("Джерело", max_length=32, default="digikey",
                                       help_text="Код джерела з довідника «Джерела замовлень».")
    document_type   = models.CharField("Тип документа", max_length=16, choices=DOCUMENT_TYPE_CHOICES,
                                       default="SALE")
    affects_stock   = models.BooleanField(
        "Впливає на склад", default=True,
        help_text="Товар списується зі складу, замовлення входить у статистику дашборду. "
                  "Вимкнено — лише облік (зразки, тест).")
    order_number    = models.CharField("Номер замовлення", max_length=64)
    order_date      = models.DateField("Дата замовлення", null=True, blank=True)
    shipped_at      = models.DateField("Дата відправки", null=True, blank=True)
    delivered_at        = models.DateTimeField("Фактична доставка", null=True, blank=True)
    order_confirm_sent_at = models.DateTimeField(
        "📥 Підтвердження замовлення надіслано", null=True, blank=True,
        help_text="Дата/час надсилання email-підтвердження отримання замовлення"
    )
    ship_notify_sent_at = models.DateTimeField(
        "📧 Повідомлення клієнту надіслано", null=True, blank=True,
        help_text="Дата/час надсилання email-сповіщення про відправку"
    )
    shipping_courier   = models.CharField("Кур'єр", max_length=64,  blank=True, default="")
    tracking_number    = models.CharField("Трек-номер", max_length=128, blank=True, default="")
    # DigiKey Marketplace показує замовлення відправленим (підтвердили з Minerva чи вручну на supplier.digikey.com) —
    # банер «Відправку не підтверджено на DigiKey» більше не показується (bots/services/digikey.note_marketplace_shipped)
    marketplace_shipped_at = models.DateTimeField(
        "Магазин показує відправленим", null=True, blank=True,
        help_text="Коли DigiKey Marketplace уперше показав замовлення відправленим (синхронізація, «Трекінг з DigiKey» "
                  "або підтвердження з Minerva).")
    lieferschein_nr    = models.CharField("Lieferschein Nr", max_length=64,  blank=True, default="")
    shipping_region    = models.CharField("Регіон доставки", max_length=32,  blank=True, default="")
    shipping_address   = models.TextField("Адреса доставки (текстом)", blank=True, default="")
    client          = models.CharField("Клієнт / компанія", max_length=255, blank=True, default="")
    contact_name    = models.CharField(max_length=255, blank=True, default="", verbose_name="Контактна особа")
    phone           = models.CharField("Телефон", max_length=64,  blank=True, default="")
    email           = models.EmailField("Email", blank=True, default="")

    # --- CRM зв'язок ---
    customer_key = models.CharField(
        "Ключ клієнта CRM", 
        max_length=64, 
        blank=True, 
        default="",
        db_index=True,
        help_text="Посилання на Customer.external_key"
    )
    # ── Структурована адреса доставки ────────────────────────────────────────
    addr_street  = models.CharField("Вулиця, будинок", max_length=300, blank=True, default="")
    addr_city    = models.CharField("Місто",           max_length=100, blank=True, default="")
    addr_zip     = models.CharField("Поштовий індекс", max_length=20,  blank=True, default="")
    addr_state   = models.CharField("Штат / провінція", max_length=100, blank=True, default="",
                                    help_text="США/Канада: дволітерний код (CA, NY, TX). Інші країни: повна назва регіону.")
    addr_country = models.CharField("Країна (ISO 2)",  max_length=2,   blank=True, default="",
                                    help_text="Двобуквений код: DE, UA, PL, US...")
    # ── Отримувач посилки (може відрізнятись від білінгового клієнта) ─────────
    ship_name    = models.CharField("Ім'я отримувача", max_length=255, blank=True, default="",
                                    help_text="Особа, яка отримує посилку. Якщо порожньо — береться з «Контактна особа».")
    ship_company = models.CharField("Компанія отримувача", max_length=255, blank=True, default="",
                                    help_text="Якщо порожньо — береться з «Client».")
    ship_phone   = models.CharField("Телефон доставки", max_length=64, blank=True, default="",
                                    help_text="Якщо порожньо — береться з «Phone».")
    ship_email   = models.EmailField("Email доставки", blank=True, default="",
                                     help_text="Якщо порожньо — береться з «Email».")

    shipping_deadline  = models.DateField("Дедлайн відправки", null=True, blank=True)
    # ── Загальна сума замовлення ──
    STATUS_CHOICES = [
        ("received",   "Отримано"),
        ("processing", "В обробці"),
        ("shipped",    "Відправлено"),
        ("delivered",  "Доставлено"),
        ("cancelled",  "Скасовано"),
    ]
    status          = models.CharField("Статус", max_length=20, choices=STATUS_CHOICES, default="received")
    # ── Оплата (інтернет-магазин; розширюється під онлайн-оплату) ──
    PAYMENT_METHOD_CHOICES = [
        ("",           "—"),
        ("invoice",    "Рахунок (Rechnung)"),
        ("prepayment", "Передоплата (Vorkasse)"),
        ("cod",        "Накладений платіж (Nachnahme)"),
        ("paypal",     "PayPal"),
        ("stripe",     "Stripe"),
        ("other",      "Інше"),
    ]
    PAYMENT_STATUS_CHOICES = [
        ("",         "—"),
        ("unpaid",   "Не оплачено"),
        ("pending",  "Очікує оплати"),
        ("paid",     "Оплачено"),
        ("refunded", "Повернено"),
        ("failed",   "Помилка оплати"),
    ]
    payment_method = models.CharField("Спосіб оплати", max_length=20, blank=True, default="",
                                      choices=PAYMENT_METHOD_CHOICES)
    payment_status = models.CharField("Статус оплати", max_length=20, blank=True, default="",
                                      choices=PAYMENT_STATUS_CHOICES, db_index=True)
    payment_reference = models.CharField(
        "Референс оплати", max_length=128, blank=True, default="",
        help_text="ID транзакції PayPal/Stripe або призначення платежу",
    )
    status_source   = models.CharField(
        "Джерело статусу", max_length=100, blank=True, default="",
        help_text="Яке API або дія останньо змінила статус замовлення (заповнюється автоматично)"
    )
    total_price     = models.DecimalField("Сума замовлення", max_digits=18, decimal_places=2, null=True, blank=True)
    currency        = models.CharField(max_length=8, blank=True, default="USD", verbose_name="Валюта продажу")
    shipping_cost   = models.DecimalField("Вартість доставки", max_digits=10, decimal_places=2, default=0)
    shipping_currency = models.CharField(max_length=8, blank=True, default="EUR", verbose_name="Валюта доставки")
    is_flagged    = models.BooleanField("⭐ Важливе", default=False, db_index=True)
    internal_note = models.CharField("Нотатка", max_length=500, blank=True, default="")
    stock_first_at = models.DateTimeField(
        "📌 Товар — цьому замовленню першим", null=True, blank=True,
        help_text="Коли товару на всі незакриті замовлення не вистачає, це замовлення отримує його першим "
                  "(inventory.services.stock.queue_key). Ставить кнопка «📌» у блоці «Склад» картки.",
    )

    # ── EU Invoice ────────────────────────────────────────────────────────────
    eu_invoice_number = models.IntegerField(
        "EU Invoice №", null=True, blank=True,
        help_text="Номер рахунку-фактури для ЄС (автозаповнюється при генерації)",
    )
    eu_invoice_date = models.DateField(
        "Дата рахунку-фактури", null=True, blank=True,
    )
    buyer_vat_id = models.CharField(
        "VAT ID покупця", max_length=50, blank=True, default="",
        help_text="ПДВ маркетплейсу (напр. DigiKey DE815236628)",
    )
    ship_vat_id = models.CharField(
        "VAT ID отримувача", max_length=50, blank=True, default="",
        help_text="ПДВ отримувача (якщо є)",
    )
    customer_ref = models.CharField(
        "Номер замовлення клієнта (Your Reference)", max_length=60, blank=True, default="",
        help_text="Bestell-Nr. Kunde — номер, з яким клієнт замовляє у себе (провідні нулі зберігаються). Друкується "
                  "в англійських Order Confirmation / Invoice як «Your Reference». Не номер оплати й не трек-номер.",
    )

    class Meta:
        verbose_name = "Замовлення"
        verbose_name_plural = "Замовлення"
        unique_together = [("source", "order_number")]
        indexes = [
            models.Index(fields=["order_date"]),
            models.Index(fields=["status"]),
            models.Index(fields=["source"]),
            models.Index(fields=["addr_country"]),
        ]

    def save(self, *args, **kwargs):
        if self.shipping_courier:
            from sales.utils import normalize_courier
            self.shipping_courier = normalize_courier(self.shipping_courier)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.source}:{self.order_number}"

    @property
    def deadline_status(self):
        """Returns dict with deadline info for template rendering, or None."""
        if not self.shipping_deadline:
            return None
        from datetime import date
        today = date.today()
        days = (self.shipping_deadline - today).days
        if days < 0:
            return {'days': abs(days), 'icon': '🔴', 'label': f'Прострочено {abs(days)}д', 'color': '#c62828'}
        if days == 0:
            return {'days': 0, 'icon': '🔴', 'label': 'Дедлайн сьогодні!', 'color': '#c62828'}
        if days <= 3:
            return {'days': days, 'icon': '⚠️', 'label': f'Залишилось {days}д', 'color': '#e65100'}
        if days <= 7:
            return {'days': days, 'icon': '⏰', 'label': f'Залишилось {days}д', 'color': '#e65100'}
        return {'days': days, 'icon': '✅', 'label': f'Залишилось {days}д', 'color': '#2e7d32'}

    def order_total(self):
        """Сума з рядків якщо є unit_price, інакше total_price замовлення."""
        from django.db.models import Sum, F, ExpressionWrapper, DecimalField
        prefetched = getattr(self, '_prefetched_objects_cache', {}).get('lines')
        if prefetched is not None:   # список замовлень: позиції вже завантажені — без запиту на кожне замовлення
            from decimal import Decimal
            line_total = sum((l.qty * l.unit_price for l in prefetched
                              if l.qty is not None and l.unit_price is not None), Decimal('0'))
            return line_total or self.total_price or 0
        line_total = self.lines.aggregate(
            t=Sum(ExpressionWrapper(
                F('qty') * F('unit_price'),
                output_field=DecimalField(max_digits=18, decimal_places=2)
            ))
        )['t']
        return line_total or self.total_price or 0

    @property
    def crm_customer(self):
        """Returns linked CRM Customer (cached per instance)."""
        if not hasattr(self, '_crm_cust'):
            from crm.models import Customer
            self._crm_cust = None
            if self.customer_key:
                self._crm_cust = Customer.objects.filter(external_key=self.customer_key).first()
            if not self._crm_cust and self.email:
                self._crm_cust = Customer.objects.filter(email=self.email).first()
        return self._crm_cust


class SalesOrderLine(models.Model):
    order       = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="lines",
                                    verbose_name="Замовлення")
    product     = models.ForeignKey(Product, on_delete=models.PROTECT, verbose_name="Товар")
    sku_raw     = models.CharField("Артикул з джерела", max_length=128, blank=True, default="")
    qty         = models.DecimalField("Кількість", max_digits=12, decimal_places=3)
    # ── Ціни ──
    unit_price  = models.DecimalField("Ціна за од.", max_digits=18, decimal_places=4, null=True, blank=True)
    total_price = models.DecimalField("Сума", max_digits=18, decimal_places=4,  null=True, blank=True)
    currency    = models.CharField(max_length=8, blank=True, default="USD", verbose_name="Валюта")
    customs     = models.JSONField(
        "Митні дані на момент замовлення", default=dict, blank=True,
        help_text='{"hs_code", "origin", "net_weight_g", "unit_type", "source", "at"} — з картки товару, коли '
                  "замовлення прийшло з сайту (shop/bridge.py); пізніші зміни товару сюди не потрапляють.",
    )

    class Meta:
        verbose_name = "Позиція замовлення"
        verbose_name_plural = "Позиції замовлення"

    def __str__(self):
        return f"{self.order} {self.qty} {self.product.sku}"

    def line_total(self):
        if self.total_price:
            return self.total_price
        if self.unit_price and self.qty:
            return float(self.unit_price) * float(self.qty)
        return 0

    def clean(self):
        if self.product and self.qty:
            if not self.product.is_fractional_unit():
                if self.qty != int(self.qty):
                    raise ValidationError({
                        'qty': f'Товар "{self.product.sku}" вимірюється в штуках. '
                               f'Кількість має бути цілим числом.'
                    })


class SalesSettings(models.Model):
    """Налаштування модуля продажів — синглтон (завжди pk=1)."""
    local_docs_path = models.CharField(
        max_length=500, blank=True, default='',
        verbose_name='Шлях для локального збереження',
        help_text='Основна директорія на ПК куди копіювати документи. '
                  r'Приклад: C:\Users\name\Documents\Orders',
    )
    local_save_enabled = models.BooleanField(
        default=False,
        verbose_name='Зберігати копії локально',
        help_text='Якщо ввімкнено і вказано шлях — документи автоматично '
                  'копіюються на ПК при завантаженні та генерації.',
    )
    auto_save_to_server = models.BooleanField(
        default=True,
        verbose_name='Автоматично зберігати PDF на сервер',
        help_text='При натисканні 💾 на Пакувальному листі / Proforma / Митній декларації '
                  'зберігати PDF на сервер (без зайвого підтвердження).',
    )
    auto_save_labels_to_server = models.BooleanField(
        default=True,
        verbose_name='Зберігати мітки перевізника в документи замовлення',
        help_text='При створенні UPS/DHL мітки — автоматично копіювати PDF етикетки '
                  'і митної декларації у папку документів замовлення '
                  '(media/orders/{source}/{order_number}/).',
    )
    show_product_image_tooltip = models.BooleanField(
        default=True,
        verbose_name='Показувати фото товару при наведенні',
        help_text='У списку замовлень при наведенні на Артикул показує фото товару зі складу. '
                  'Вимкніть якщо це сповільнює роботу.',
    )

    show_pdf_preview = models.BooleanField(
        default=True,
        verbose_name='Відображення PDF при наведенні',
        help_text='У списку замовлень при наведенні на значок 📄 показує маленький попередній перегляд PDF.',
    )

    class MediaPriority(models.TextChoices):
        FILE_FIRST = "file", "📁 Локальний файл (пріоритет) → потім посилання"
        URL_FIRST  = "url",  "🔗 Посилання (пріоритет) → потім локальний файл"

    datasheet_priority = models.CharField(
        "Пріоритет: Datasheet PDF",
        max_length=8,
        choices=MediaPriority.choices,
        default=MediaPriority.FILE_FIRST,
        help_text="Якщо є і завантажений PDF, і URL — що показувати в таблиці/картках?",
    )
    image_priority = models.CharField(
        "Пріоритет: Фото товару",
        max_length=8,
        choices=MediaPriority.choices,
        default=MediaPriority.FILE_FIRST,
        help_text="Якщо є і завантажений файл, і URL — яке фото використовувати?",
    )

    class LabelOpenMode(models.TextChoices):
        VIEW     = "view",     "🔗 Відкрити в новій вкладці браузера"
        DOWNLOAD = "download", "⬇️ Завантажити файл"
        ASK      = "ask",      "❓ Запитувати щоразу"

    label_open_mode = models.CharField(
        "Дія при натисканні на мітку перевізника (PDF)",
        max_length=16,
        choices=LabelOpenMode.choices,
        default=LabelOpenMode.VIEW,
        help_text="Що робити при натисканні PDF-лінку мітки UPS/DHL у списку замовлень. "
                  "Якщо браузер не може відкрити PDF — автоматично завантажується.",
    )

    class DymoOpenMode(models.TextChoices):
        DOWNLOAD = "download", "⬇️ Завантажити .dymo файл"
        PRINT    = "print",    "🖨️ Друкувати на DYMO (служба DYMO Connect на цьому ПК)"
        ASK      = "ask",      "❓ Запитувати щоразу"

    dymo_open_mode = models.CharField(
        "Дія при натисканні 🖨️ Друкувати (DYMO мітка)",
        max_length=16,
        choices=DymoOpenMode.choices,
        default=DymoOpenMode.DOWNLOAD,
        help_text="«Завантажити» — зберігає .dymo файл у Downloads; "
                  "«Друкувати на DYMO» — друкує через службу DYMO Connect на цьому ПК (127.0.0.1:41951; "
                  "перегляд перед друком — «Друк на DYMO: перегляд перед друком») — DYMO Connect має бути "
                  "встановлена й запущена; "
                  "«Запитувати» — показує діалог вибору щоразу.",
    )

    class DymoLabelSource(models.TextChoices):
        GENERATE = "generate", "🧩 Сформувати з шаблону з актуальними даними (антени AN…, фільтри FT…, кабелі CA-…)"
        FILE     = "file",     "📄 Готовий .dymo файл з бази, як є"

    dymo_label_source = models.CharField(
        "Звідки брати етикетку DYMO",
        max_length=16,
        choices=DymoLabelSource.choices,
        default=DymoLabelSource.GENERATE,
        help_text="Загальне правило: файлу в базі немає — етикетка будь-якого товару формується з шаблону. "
                  "«Сформувати» — антени, фільтри й кабелі з шаблону навіть коли файл є: артикул, кількість "
                  "із замовлення, опис / частота / роз'єм зі складу або DigiKey, поточний рік; перший раз — "
                  "вікно перевірки. Інші товари з файлом — файл. "
                  "Правий клік на 🖨️ Друкувати — меню: «Завантажити з бази» / «Згенерувати й завантажити».",
    )

    class DymoPrintPreview(models.TextChoices):
        PREVIEW = "preview", "👁 Спершу перегляд: як виглядає, кількість копій, правки — потім друк"
        DIRECT  = "direct",  "⚡ Одразу на принтер, 1 копія"

    dymo_print_preview = models.CharField(
        "Друк на DYMO: перегляд перед друком",
        max_length=16,
        choices=DymoPrintPreview.choices,
        default=DymoPrintPreview.PREVIEW,
        help_text="Коли етикетка йде на принтер DYMO. Перегляд малює сама служба DYMO — так, як надрукує; "
                  "«✏️ Правки» — тексти й штрихкод лише для цього друку. Правий клік на 🖨️ — другий варіант.",
    )
    order_label_photos = models.BooleanField(
        "Фото артикулів на етикетці замовлення",
        default=True,
        help_text="Праворуч від списку позицій, коли їх не більше 4: одне фото — на всю висоту, кілька — "
                  "сіткою з номером позиції. Фото — з картки товару (файл або посилання). У вікні перегляду "
                  "перед друком — галочка «🖼 Фото артикулів» для одного друку.",
    )
    order_label_photo_style = models.CharField(
        "Як друкувати фото на етикетці замовлення",
        max_length=10, default="outline",
        choices=[("outline", "✏️ Контур — лише обриси й деталі, без заливки"),
                 ("gray", "◐ Сіре фото")],
        help_text="Контур: великі темні площі — лише обвідка, тонкі деталі (кабель) і написи — лініями; "
                  "термопринтер не друкує чорної плями. Сіре — як фото. У вікні перегляду можна змінити "
                  "для одного друку.",
    )
    dymo_origin_mark = models.BooleanField(
        "Позначка походження на етикетці",
        default=True,
        help_text="Дрібно, вертикально біля правого краю: A — з шаблону, B — файл з бази, "
                  "E — поправлено вручну; далі дата (напр. «A 29.10.26»).",
    )

    # ── Етикетка з шаблону (антени, фільтри, інші товари): вікно перевірки за замовчуванням (labels_app/product_label.py) ──
    class AntennaLabelSources(models.TextChoices):
        STOCK   = "stock",   "📦 Склад → 🔷 DigiKey → 📄 стара етикетка"
        FILE    = "file",    "📄 Стара етикетка → 📦 склад → 🔷 DigiKey"
        DIGIKEY = "digikey", "🔷 DigiKey → 📦 склад → 📄 стара етикетка"

    antenna_label_sources = models.CharField(
        "Етикетка з шаблону: звідки брати опис, частоту, роз'єм",
        max_length=16,
        choices=AntennaLabelSources.choices,
        default=AntennaLabelSources.STOCK,
        help_text="Береться перше непорожнє. Перевірене у вікні запам'ятовується для артикула й має перевагу. "
                  "«Стара етикетка» — тексти наявного .dymo файлу цього артикула.",
    )

    class AntennaLabelDigikey(models.TextChoices):
        DIGIKEY_ORDERS = "digikey_orders", "Лише на замовленнях DigiKey"
        ALWAYS         = "always",         "Завжди, якщо товар є на DigiKey"
        NEVER          = "never",          "Ні (можна ввімкнути галочкою у вікні)"

    antenna_label_digikey = models.CharField(
        "Етикетка з шаблону: рядок Digi-Key P/N",
        max_length=16,
        choices=AntennaLabelDigikey.choices,
        default=AntennaLabelDigikey.DIGIKEY_ORDERS,
    )

    class AntennaLabelWindow(models.TextChoices):
        AUTO   = "auto",   "Коли треба перевірити: перший раз, змінились дані, є зауваження"
        ERRORS = "errors", "Лише при помилках — попередження друк не зупиняють"
        ALWAYS = "always", "Завжди перед друком"

    antenna_label_window = models.CharField(
        "Етикетка з шаблону: коли показувати вікно перевірки",
        max_length=16,
        choices=AntennaLabelWindow.choices,
        default=AntennaLabelWindow.AUTO,
        help_text="Правий клік на 🖨️ Друкувати → «🔍 Перевірити дані етикетки…» відкриває вікно завжди.",
    )

    class Meta:
        verbose_name = 'Налаштування'
        verbose_name_plural = 'Налаштування'

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


from .models_invoice import InvoiceSettings, SalesInvoice  # noqa: E402,F401  — рахунки (Rechnung), sales/invoice_service.py
