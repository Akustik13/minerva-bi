"""
shipping/models.py — Модуль управління відправленнями
Підтримка: Jumingo, DHL, UPS, FedEx (розширюється через сервіси)
"""
from decimal import Decimal
from django.conf import settings
from django.db import models
from django.utils import timezone


class Invoice(models.Model):
    """Інвойс Sevskiy GmbH → DigiKey Marketplace."""

    digikey_order_no   = models.CharField("DigiKey Order No.", max_length=50, db_index=True)
    sales_order        = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="invoices",
        verbose_name="Замовлення",
    )
    invoice_number     = models.CharField("Номер інвойсу", max_length=20, unique=True)
    invoice_date       = models.DateField("Дата інвойсу", auto_now_add=True)
    order_date         = models.DateField("Дата замовлення")
    shipment_date      = models.DateField("Дата відправки", null=True, blank=True)

    subtotal           = models.DecimalField("Subtotal", max_digits=10, decimal_places=2, default=0)
    discount_amount    = models.DecimalField("Знижка", max_digits=10, decimal_places=2, default=0)
    shipping_charges   = models.DecimalField("Доставка", max_digits=10, decimal_places=2, default=0)
    vat_amount         = models.DecimalField("ПДВ (VAT)", max_digits=10, decimal_places=2, default=0)
    total_amount       = models.DecimalField("Разом з ПДВ", max_digits=10, decimal_places=2, default=0)

    shipped_to_company = models.CharField("Компанія отримувача", max_length=200)
    shipped_to_vat     = models.CharField("VAT ID отримувача", max_length=50, blank=True, default="")
    shipped_to_json    = models.JSONField("Адреса отримувача (повна)", default=dict, blank=True)

    line_items         = models.JSONField("Позиції", default=list, blank=True)
    docx_file          = models.FileField("Файл .docx", upload_to="invoices/", null=True, blank=True)
    pdf_file           = models.FileField("Файл .pdf",  upload_to="invoices/", null=True, blank=True)

    created_by         = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Автор",
    )
    created_at         = models.DateTimeField("Створено", auto_now_add=True)

    class Meta:
        verbose_name        = "Інвойс"
        verbose_name_plural = "Інвойси"
        ordering            = ["-invoice_number"]

    def __str__(self):
        return f"Invoice #{self.invoice_number} — {self.digikey_order_no}"


class PackingList(models.Model):
    """Пакувальний лист з власного Word-шаблону (shipping/services/packing_list_service.py)."""

    number      = models.CharField("Номер", max_length=30, db_index=True)
    pl_date     = models.DateField("Дата")
    sales_order = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="packing_lists", verbose_name="Замовлення",
    )
    shipment = models.ForeignKey(
        "shipping.Shipment", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="packing_lists", verbose_name="Відправлення",
    )
    # {"company","contact","street","city_line","country","phone","email"}
    ship_to = models.JSONField("Отримувач", default=dict, blank=True)
    # [{"dims": "24 x 16 x 5", "gross_kg": 0.39,
    #   "lines": [{"description","part_no","qty","unit_net_kg"}]}]
    parcels = models.JSONField("Коробки", default=list, blank=True)
    signer_name     = models.CharField("Підписант", max_length=120, blank=True, default="")
    signer_position = models.CharField("Посада", max_length=120, blank=True, default="")

    docx_file  = models.FileField("Файл .docx", upload_to="packing_lists/", null=True, blank=True)
    pdf_file   = models.FileField("Файл .pdf",  upload_to="packing_lists/", null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Автор",
    )
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name        = "Пакувальний лист"
        verbose_name_plural = "Пакувальні листи"
        ordering            = ["-created_at"]

    def __str__(self):
        return f"Packing List #{self.number}"

    @property
    def total_gross_kg(self):
        return round(sum(float(p.get("gross_kg") or 0) for p in self.parcels or []), 3)


class CommercialInvoice(models.Model):
    """Комерційний інвойс клієнту з власного Word-шаблону (shipping/services/commercial_invoice_service.py).
    Не плутати з Invoice (інвойси для DigiKey Marketplace, /invoices/)."""

    number      = models.CharField("Номер", max_length=30, db_index=True)
    inv_date    = models.DateField("Дата")
    sales_order = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="commercial_invoices", verbose_name="Замовлення",
    )
    shipment = models.ForeignKey(
        "shipping.Shipment", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="commercial_invoices", verbose_name="Відправлення",
    )
    ship_to         = models.JSONField("Отримувач", default=dict, blank=True)
    billing_address = models.TextField("Billing address", blank=True, default="")
    currency        = models.CharField("Валюта", max_length=3, default="USD")
    # [{"description","part_no","hs_code","origin","qty","unit_value","product_id"}]
    lines           = models.JSONField("Позиції", default=list, blank=True)
    shipping_cost   = models.DecimalField("Пакування і доставка", max_digits=12, decimal_places=2, default=0)
    incoterm        = models.CharField("Incoterm", max_length=10, blank=True, default="DAP")
    export_reason   = models.CharField("Reason of export", max_length=100, blank=True, default="commercial sale")
    payment_terms   = models.CharField("Payment terms", max_length=200, blank=True, default="advance payment.")
    signer_name     = models.CharField("Підписант", max_length=120, blank=True, default="")
    signer_position = models.CharField("Посада", max_length=120, blank=True, default="")

    docx_file  = models.FileField("Файл .docx", upload_to="commercial_invoices/", null=True, blank=True)
    pdf_file   = models.FileField("Файл .pdf",  upload_to="commercial_invoices/", null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name="Автор",
    )
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        verbose_name        = "Комерційний інвойс"
        verbose_name_plural = "Комерційні інвойси"
        ordering            = ["-created_at"]

    def __str__(self):
        return f"Commercial Invoice #{self.number}"

    @property
    def goods_total(self):
        from decimal import Decimal
        return sum((Decimal(str(l.get("qty") or 0)) * Decimal(str(l.get("unit_value") or 0))
                    for l in self.lines or []), Decimal(0)).quantize(Decimal("0.01"))

    @property
    def total_amount(self):
        return self.goods_total + (self.shipping_cost or 0)


class Carrier(models.Model):
    """Перевізник / платформа доставки з API-налаштуваннями."""

    class CarrierType(models.TextChoices):
        JUMINGO = "jumingo", "Jumingo (агрегатор)"
        DHL     = "dhl",     "DHL"
        UPS     = "ups",     "UPS"
        FEDEX   = "fedex",   "FedEx"
        OTHER   = "other",   "Інше"

    name         = models.CharField("Назва", max_length=100)
    carrier_type = models.CharField("Тип", max_length=20,
                                    choices=CarrierType.choices,
                                    default=CarrierType.JUMINGO)
    is_active    = models.BooleanField("Активний", default=True)
    is_default   = models.BooleanField("За замовчуванням", default=False)

    # ── API credentials ──────────────────────────────────────────────────────
    api_key    = models.CharField("API ключ", max_length=500,
                                  blank=True, default="",
                                  help_text="Jumingo: X-AUTH-TOKEN | DHL: API Key | UPS/FedEx: Client ID")
    api_secret = models.CharField("API Secret / пароль", max_length=500,
                                  blank=True, default="",
                                  help_text="DHL: API Secret | UPS/FedEx: Client Secret | Jumingo: не використовується")
    api_url    = models.CharField("API URL / режим", max_length=300,
                                  blank=True, default="",
                                  help_text="DHL: «test» для sandbox | UPS: «sandbox» для sandbox | решта: порожньо = production")
    track_api_key = models.CharField(
        "Tracking API Key", max_length=200, blank=True, default="",
        help_text="DHL Shipment Tracking – Unified API ключ (developer.dhl.com → My Apps). "
                  "Окремий від API ключа для тарифів.",
    )
    connection_uuid = models.CharField(
        "Connection UUID / Account №", max_length=100, blank=True, default="",
        help_text="Jumingo: UUID інтеграції | DHL: Account Number експорту й Innerdeutsch (9 цифр; відправник — "
                  "Німеччина) | UPS: Account Number (6 символів)",
    )
    import_account = models.CharField(
        "DHL: акаунт імпорту / третьої країни", max_length=20, blank=True, default="",
        help_text="DHL Express Import + Drittland (9 цифр): посилки, де відправник за кордоном — до нас або між "
                  "двома іншими країнами. Порожньо — для всіх посилок «Account №».",
    )

    # ── Дані відправника (звідси беруться при кожному відправленні) ──────────
    sender_name    = models.CharField("Ім'я відправника", max_length=200, blank=True, default="")
    sender_company = models.CharField("Компанія відправника", max_length=200, blank=True, default="")
    sender_street  = models.CharField("Вулиця, будинок", max_length=300, blank=True, default="")
    sender_city    = models.CharField("Місто", max_length=100, blank=True, default="")
    sender_zip     = models.CharField("Поштовий індекс", max_length=20, blank=True, default="")
    sender_country = models.CharField("Країна (ISO 2)", max_length=2, blank=True, default="DE",
                                      help_text="Двобуквений код: DE, UA, PL, US...")
    sender_state   = models.CharField("Штат / провінція відправника", max_length=100, blank=True, default="",
                                      help_text="Для США/Канади: дволітерний код (CA, NY, TX). Обов'язково для UPS з US-адресою.")
    sender_phone   = models.CharField("Телефон відправника", max_length=50, blank=True, default="")
    sender_email   = models.EmailField("Email відправника", blank=True, default="")

    notes = models.TextField("Нотатки", blank=True, default="")

    class Meta:
        verbose_name        = "Перевізник"
        verbose_name_plural = "Перевізники"
        ordering            = ["-is_default", "name"]

    def __str__(self):
        return f"{self.name} ({self.get_carrier_type_display()})"

    def save(self, *args, **kwargs):
        # Тільки один перевізник може бути за замовчуванням
        if self.is_default:
            Carrier.objects.exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)


class Shipment(models.Model):
    """Відправлення — пов'язане із замовленням SalesOrder."""

    class Status(models.TextChoices):
        DRAFT       = "draft",       "Чернетка"
        SUBMITTED   = "submitted",   "Передано перевізнику"
        LABEL_READY = "label_ready", "Етикетка готова"
        IN_TRANSIT  = "in_transit",  "В дорозі"
        DELIVERED   = "delivered",   "Доставлено"
        ERROR       = "error",       "Помилка"
        CANCELLED   = "cancelled",   "Скасовано"

    # ── Зв'язки ───────────────────────────────────────────────────────────────
    order   = models.ForeignKey(
        "sales.SalesOrder", on_delete=models.PROTECT,
        related_name="shipments", verbose_name="Замовлення",
        null=True, blank=True,
    )
    jlc_order = models.ForeignKey(
        "jlcpcb.JLCOrder", on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="shipments", verbose_name="JLCPCB замовлення",
    )
    # 📤 від нас (замовлення клієнта, оформлення в перевізника) / 📥 до нас (постачальник, JLCPCB) — лише трекінг
    OUT, IN = "out", "in"
    DIRECTIONS = [(OUT, "📤 Від нас"), (IN, "📥 До нас")]
    direction = models.CharField("Напрямок", max_length=3, choices=DIRECTIONS, default=OUT, db_index=True)
    purchase_order = models.ForeignKey(
        "inventory.PurchaseOrder", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="parcels", verbose_name="Закупівля (PO)",
        help_text="Вхідна посилка від постачальника: що в ній — позиції закупівлі; прибула — оприбуткуйте PO.",
    )
    carrier = models.ForeignKey(
        Carrier, on_delete=models.PROTECT,
        verbose_name="Перевізник"
    )
    status  = models.CharField("Статус", max_length=20,
                               choices=Status.choices, default=Status.DRAFT)

    # ── Дані відправника (перекривають Carrier якщо заповнені) ───────────────
    sender_name    = models.CharField("Ім'я відправника", max_length=200, blank=True, default="")
    sender_company = models.CharField("Компанія відправника", max_length=200, blank=True, default="")
    sender_street  = models.CharField("Вулиця відправника", max_length=300, blank=True, default="")
    sender_city    = models.CharField("Місто відправника", max_length=100, blank=True, default="")
    sender_zip     = models.CharField("ZIP відправника", max_length=20, blank=True, default="")
    sender_country = models.CharField("Країна відправника (ISO 2)", max_length=2, blank=True, default="")
    sender_phone   = models.CharField("Телефон відправника", max_length=50, blank=True, default="")
    sender_state   = models.CharField("Штат / провінція відправника", max_length=100, blank=True, default="")
    sender_email   = models.EmailField("Email відправника", blank=True, default="")

    # ── Дані отримувача (копіюються з замовлення при створенні) ───────────────
    recipient_name    = models.CharField("Контактна особа", max_length=255, blank=True, default="")
    recipient_company = models.CharField("Компанія", max_length=255, blank=True, default="")
    recipient_street  = models.CharField("Вулиця, будинок", max_length=300, blank=True, default="")
    recipient_city    = models.CharField("Місто", max_length=100, blank=True, default="")
    recipient_zip     = models.CharField("Поштовий індекс", max_length=20, blank=True, default="")
    recipient_state   = models.CharField("Штат / провінція", max_length=100, blank=True, default="",
                                         help_text="США/Канада: дволітерний код (CA, NY, TX). Інші країни: повна назва регіону.")
    recipient_country = models.CharField("Країна (ISO 2)", max_length=2, blank=True, default="",
                                         help_text="Двобуквений код: UA, PL, DE, US...")
    recipient_phone   = models.CharField("Телефон", max_length=50, blank=True, default="")
    recipient_email   = models.EmailField("Email", blank=True, default="")

    # ── Параметри посилки ─────────────────────────────────────────────────────
    weight_kg   = models.DecimalField("Вага (кг)", max_digits=8, decimal_places=3, default=1)
    length_cm   = models.DecimalField("Довжина (см)", max_digits=6, decimal_places=1,
                                      null=True, blank=True)
    width_cm    = models.DecimalField("Ширина (см)", max_digits=6, decimal_places=1,
                                      null=True, blank=True)
    height_cm   = models.DecimalField("Висота (см)", max_digits=6, decimal_places=1,
                                      null=True, blank=True)
    description      = models.CharField("Опис вмісту (макс. 35 символів)", max_length=300,
                                        blank=True, default="",
                                        help_text="Для митниці: напр. 'Electronic components'")
    EXPORT_REASON_CHOICES = [
        ("Commercial", "Commercial — продаж (Sale)"),
        ("Gift",       "Gift — подарунок"),
        ("Sample",     "Sample — зразок / тестовий виріб"),
        ("Return",     "Return — повернення"),
        ("Repair",     "Repair — ремонт / гарантія"),
        ("Personal",   "Personal Effects — особисті речі"),
        ("Other",      "Other — інше / рекламація"),
    ]
    export_reason    = models.CharField(
        "Причина експорту", max_length=20,
        choices=EXPORT_REASON_CHOICES, default="Commercial",
        help_text="Для митної декларації (CN23, commercial invoice).",
    )

    # ── UPS: платник доставки ─────────────────────────────────────────────────
    UPS_BILLING_SHIPPER     = "shipper"
    UPS_BILLING_RECEIVER    = "receiver"
    UPS_BILLING_THIRD_PARTY = "third_party"
    UPS_BILLING_CHOICES = [
        ("shipper",     "Відправник (BillShipper) — стандарт"),
        ("receiver",    "Отримувач (BillReceiver) — акаунт UPS отримувача"),
        ("third_party", "Третя сторона (BillThirdParty)"),
    ]
    ups_billing = models.CharField(
        "UPS: платник доставки", max_length=15,
        choices=UPS_BILLING_CHOICES, default="shipper",
        help_text="Хто оплачує вартість доставки. Застосовується тільки для UPS.",
    )
    ups_billing_account = models.CharField(
        "UPS: акаунт платника", max_length=50, blank=True,
        help_text="Номер UPS-акаунту отримувача або третьої сторони.",
    )
    ups_billing_postal = models.CharField(
        "UPS: індекс платника", max_length=20, blank=True,
        help_text="Поштовий індекс адреси платника (потрібен для BillReceiver/BillThirdParty).",
    )
    ups_billing_country = models.CharField(
        "UPS: країна платника", max_length=2, blank=True,
        help_text="Код країни платника (DE, GB, US...).",
    )
    UPS_DUTIES_CHOICES = [
        ("receiver",    "Отримувач — стандарт (DAP)"),
        ("shipper",     "Відправник (DDP) — наш UPS-акаунт"),
        ("third_party", "Третя сторона — інший UPS-акаунт"),
    ]
    ups_duties_billing = models.CharField(
        "UPS: платник мита/податків", max_length=15,
        choices=UPS_DUTIES_CHOICES, default="receiver",
    )
    ups_duties_account = models.CharField("UPS: акаунт платника мита", max_length=50, blank=True)
    ups_duties_postal  = models.CharField("UPS: індекс платника мита", max_length=20, blank=True)
    ups_duties_country = models.CharField("UPS: країна платника мита", max_length=2, blank=True)
    ups_payer_addresses = models.JSONField(
        "UPS: адреси третіх сторін", default=dict, blank=True,
        help_text='{"billing": {...}, "duties": {...}} — name, company, street, city, state',
    )
    declared_value   = models.DecimalField("Задекларована вартість", max_digits=10,
                                           decimal_places=2, null=True, blank=True)
    declared_currency = models.CharField("Валюта", max_length=3, default="EUR")

    INSURANCE_NONE     = "none"
    INSURANCE_STANDARD = "standard"
    INSURANCE_PREMIUM  = "premium"
    INSURANCE_CHOICES  = [
        ("none",     "Ohne Versicherung — базова відповідальність перевізника (безкоштовно)"),
        ("standard", "Standard — стандартне страхування до задекларованої вартості"),
        ("premium",  "Premium — підвищене страхування (повне покриття)"),
    ]
    insurance_type   = models.CharField(
        "Страхування", max_length=20,
        choices=INSURANCE_CHOICES, default="none",
        help_text="Тип страхування посилки у Jumingo. 'Ohne' = тільки базова відповідальність.",
    )

    reference        = models.CharField("Референс/номер замовлення", max_length=100,
                                        blank=True, default="",
                                        help_text="Буде надруковано на етикетці")

    # ── Результат від перевізника ─────────────────────────────────────────────
    carrier_shipment_id = models.CharField("ID відправлення (перевізник)",
                                           max_length=200, blank=True, default="")
    tracking_number     = models.CharField("Трекінг номер", max_length=200,
                                           blank=True, default="")
    package_tracking    = models.JSONField(
        "Трек-номери коробок", default=list, blank=True,
        help_text="Кілька коробок в одному відправленні UPS: у кожної свій номер (на її етикетці); "
                  "перший зазвичай збігається з трек-номером відправлення.",
    )
    label_url           = models.URLField("URL етикетки (PDF)", max_length=500,
                                          blank=True, default="")
    customs_url         = models.URLField("URL митної декларації (PDF)", max_length=500,
                                          blank=True, default="")
    carrier_price       = models.DecimalField("Вартість доставки", max_digits=8,
                                              decimal_places=2, null=True, blank=True)
    carrier_currency    = models.CharField("Валюта вартості", max_length=3,
                                           blank=True, default="EUR")
    carrier_service     = models.CharField("Послуга перевізника", max_length=200,
                                           blank=True, default="",
                                           help_text="Наприклад: DHL Express, UPS Standard")
    selected_tariff_id  = models.CharField("ID тарифу Jumingo", max_length=50,
                                           blank=True, default="")
    jumingo_order_number = models.CharField("Номер замовлення Jumingo", max_length=50,
                                            blank=True, default="")
    customs_articles    = models.JSONField("Митна декларація (артикули)", null=True, blank=True,
                                           help_text="Заповнюється автоматично при створенні відправлення")

    # ── Custom invoice (для UPS Paperless Document API) ─────────────────────────
    use_custom_invoice  = models.BooleanField(
        "Використовувати свій інвойс", default=False,
        help_text="Якщо вкл — завантажити свій PDF інвойс замість UPS автогенерації"
    )
    custom_invoice_pdf  = models.FileField(
        "Файл інвойсу (PDF)", upload_to="shipments/invoices/",
        null=True, blank=True,
        help_text="PDF інвойс/CN23/CN22 вашої компанії"
    )
    export_mrn = models.CharField(
        "MRN (Ausfuhrbegleitdokument)", max_length=18, blank=True, default="",
        help_text="Movement Reference Number з ABD митного брокера (18 знаків, напр. 26DE760298696748B4). "
                  "UPS: передається при оформленні (Shipment.MovementReferenceNumber).",
    )
    shop_confirm_dismissed = models.BooleanField(
        "Не пропонувати підтвердження в магазині", default=False,
        help_text="Банер «Підтвердити відправлення» відхилено для цього відправлення.",
    )
    shop_confirmed_at = models.DateTimeField(
        "Підтверджено в магазині", null=True, blank=True,
        help_text="Коли відправлення цієї посилки підтверджено в магазині (DigiKey тощо). "
                  "Посилка частини замовлення: банер більше не пропонує підтвердити її вдруге.",
    )
    customer_notified_at = models.DateTimeField(
        "Клієнту написано про посилку", null=True, blank=True,
        help_text="Лист клієнту про відправку саме цієї посилки (замовлення частинами: кожна посилка — свій лист "
                  "зі своїм трек-номером і вмістом).",
    )
    ups_document_id     = models.CharField(
        "UPS Document ID", max_length=100, blank=True, default="",
        help_text="ID документу з Paperless Document API (заповнюється автоматично)"
    )

    # ── Розширені поля статусу від перевізника ────────────────────────────────
    carrier_status_label = models.CharField(
        "Статус перевізника", max_length=200, blank=True, default="",
        help_text="Текстовий статус від API перевізника (напр. «Unterwegs»)"
    )
    carrier_delayed = models.BooleanField(
        "Затримка доставки", default=False,
        help_text="Перевізник підтвердив затримку посилки"
    )
    eta_from = models.DateField(
        "Очікувана доставка від", null=True, blank=True,
        help_text="Початок вікна очікуваної доставки"
    )
    eta_to = models.DateField(
        "Очікувана доставка до", null=True, blank=True,
        help_text="Кінець вікна очікуваної доставки"
    )
    carrier_eta = models.DateField(
        "Орієнтовна дата доставки (тариф)", null=True, blank=True,
        help_text="Дата з тарифу перевізника, заповнюється при бронюванні",
    )
    last_delay_notified = models.DateField(
        "Останнє сповіщення про затримку", null=True, blank=True,
        help_text="Дата останнього відправленого Telegram-сповіщення про затримку",
    )
    delivered_at = models.DateTimeField(
        "Фактична дата доставки", null=True, blank=True,
        help_text="Фактична дата і час доставки від API перевізника",
    )
    handed_over_at = models.DateTimeField(
        "Передано перевізнику (Übergabe)", null=True, blank=True,
        help_text="Коли посилку фізично забрав перевізник — перше сканування в перевізника (трекінг UPS / DHL) або "
                  "вручну. Не етикетка, не «Передано перевізнику» в Minerva і не доставка. З цього сайт бере дату "
                  "відправки й повну відправку замовлення.",
    )
    handed_over_source = models.CharField("Звідки час передачі", max_length=12, blank=True, default="")

    # ── Технічні поля ─────────────────────────────────────────────────────────
    raw_request  = models.JSONField("Запит (JSON)", null=True, blank=True)
    raw_response = models.JSONField("Відповідь (JSON)", null=True, blank=True)
    error_message = models.TextField("Повідомлення про помилку", blank=True, default="")
    notes         = models.TextField("Нотатки", blank=True, default="")

    created_at   = models.DateTimeField("Створено", auto_now_add=True)
    submitted_at = models.DateTimeField("Відправлено", null=True, blank=True)
    created_by   = models.ForeignKey("auth.User", on_delete=models.SET_NULL,
                                     null=True, blank=True, verbose_name="Автор")

    class Meta:
        verbose_name        = "Відправлення"
        verbose_name_plural = "Відправлення"
        ordering            = ["-created_at"]

    def __str__(self):
        return f"#{self.pk} {self.carrier} → {self.recipient_name} [{self.get_status_display()}]"

    def copy_from_order(self):
        """Заповнює дані отримувача з пов'язаного замовлення."""
        o = self.order

        # Prefer dedicated ship_* fields (actual delivery recipient).
        # Fall back to billing contact fields for backward compatibility.
        ship_name    = getattr(o, 'ship_name',    None)
        ship_company = getattr(o, 'ship_company', None)
        ship_phone   = getattr(o, 'ship_phone',   None)
        ship_email   = getattr(o, 'ship_email',   None)

        if ship_name or ship_company:
            self.recipient_name    = ship_name    or ''
            self.recipient_company = ship_company or ''
        else:
            # Legacy fallback: derive from billing fields
            contact = getattr(o, 'contact_name', '') or ''
            client  = o.client or ''
            if contact:
                self.recipient_company = client
                self.recipient_name    = contact
            else:
                self.recipient_name    = client
                self.recipient_company = ''

        self.recipient_phone = ship_phone or o.phone or ''
        self.recipient_email = ship_email or o.email or ''
        self.reference       = o.order_number or ''

        # Пріоритет: структуровані поля addr_*
        if o.addr_street or o.addr_city:
            self.recipient_street  = o.addr_street  or ""
            self.recipient_city    = o.addr_city    or ""
            self.recipient_zip     = o.addr_zip     or ""
            self.recipient_state   = o.addr_state   or ""
            self.recipient_country = o.addr_country or ""
        else:
            # Fallback: парсимо legacy TextField
            addr = (o.shipping_address or "").strip()
            lines = [l.strip() for l in addr.splitlines() if l.strip()]
            if lines:
                self.recipient_street = lines[0]
                if len(lines) >= 2:
                    last = lines[-1]
                    parts = last.split(" ", 1)
                    token = parts[0].replace("-", "").replace(" ", "")
                    if token.isalnum() and len(token) <= 7:
                        self.recipient_zip  = parts[0]
                        self.recipient_city = parts[1].strip() if len(parts) > 1 else ""
                    else:
                        self.recipient_city = last
            # Країна з регіону
            from config.country_utils import normalize_to_iso2
            self.recipient_country = normalize_to_iso2(o.shipping_region or "")


class ShipmentPackage(models.Model):
    """Окрема коробка у відправленні — для multi-package відправлень.

    Якщо коробок немає — сервіси беруть розміри безпосередньо з Shipment.
    Якщо є хоча б одна коробка — використовуються ТІЛЬКИ вони.
    """

    shipment  = models.ForeignKey(
        Shipment, on_delete=models.CASCADE,
        related_name="packages", verbose_name="Відправлення",
    )
    weight_kg = models.DecimalField("Вага (кг)",    max_digits=8, decimal_places=3, default=1)
    length_cm = models.DecimalField("Довжина (см)", max_digits=6, decimal_places=1, default=30)
    width_cm  = models.DecimalField("Ширина (см)",  max_digits=6, decimal_places=1, default=20)
    height_cm = models.DecimalField("Висота (см)",  max_digits=6, decimal_places=1, default=15)
    quantity  = models.PositiveSmallIntegerField(
        "Однакових коробок", default=1,
        help_text="Кількість коробок з однаковими розмірами та вагою",
    )
    items_distribution = models.JSONField(
        "Розподіл товарів в коробці",
        null=True, blank=True,
        help_text="JSON: які товари та кількість в цій коробці",
    )

    class Meta:
        verbose_name        = "Коробка"
        verbose_name_plural = "Коробки"
        ordering            = ["pk"]

    def __str__(self):
        return (
            f"{self.length_cm}×{self.width_cm}×{self.height_cm} см, "
            f"{self.weight_kg} кг"
            + (f" ×{self.quantity}" if self.quantity and self.quantity > 1 else "")
        )


class ShipmentLine(models.Model):
    """Що з замовлення лежить у цій посилці (відправлення частинами).

    Відправлення без жодного рядка — уся кількість замовлення (як завжди було). Рядки є лише тоді, коли в
    посилці не все замовлення: 150 / 150 / 250 з 150 / 150 / 300. Логіка — shipping/services/parcels.py."""

    shipment = models.ForeignKey(
        Shipment, on_delete=models.CASCADE, related_name="lines", verbose_name="Відправлення",
    )
    order_line = models.ForeignKey(
        "sales.SalesOrderLine", on_delete=models.CASCADE,
        related_name="shipment_lines", verbose_name="Позиція замовлення",
    )
    qty = models.DecimalField("Кількість у посилці", max_digits=12, decimal_places=3)

    class Meta:
        verbose_name        = "Позиція посилки"
        verbose_name_plural = "Позиції посилки"
        ordering            = ["order_line_id"]
        constraints = [
            models.UniqueConstraint(fields=["shipment", "order_line"], name="shipmentline_unique_line"),
        ]

    def __str__(self):
        return f"#{self.shipment_id}: {self.order_line_id} × {self.qty}"


# ─────────────────────────────────────────────────────────────────────────────
# PACKAGING MATERIALS
# ─────────────────────────────────────────────────────────────────────────────

class PackagingMaterial(models.Model):
    """Пакувальний матеріал — коробка, конверт, тощо."""

    class BoxType(models.TextChoices):
        BOX      = 'box',      '📦 Коробка'
        ENVELOPE = 'envelope', '✉️ Конверт'
        TUBE     = 'tube',     '🗄️ Тубус'
        BAG      = 'bag',      '🛍️ Пакет'
        CUSTOM   = 'custom',   '⚙️ Інше'

    class SizeClass(models.TextChoices):
        XS = 'XS', 'XS — до 1 л'
        S  = 'S',  'S — 1…5 л'
        M  = 'M',  'M — 5…15 л'
        L  = 'L',  'L — 15…35 л'
        XL = 'XL', 'XL — від 35 л'

    name      = models.CharField('Назва', max_length=255, blank=True, default='',
                                 help_text='Залиш порожнім — заповниться автоматично з розмірів')
    code      = models.CharField(
        'Код', max_length=20, blank=True, default='', db_index=True,
        help_text='Короткий код коробки для наклейки й штрихкоду, напр. BX-M-02. «🏷 Класифікація, назви й '
                  'коди…» у списку підкаже його сам.')
    size_class = models.CharField(
        'Клас розміру', max_length=4, blank=True, default='', choices=SizeClass.choices,
        help_text='Порожньо — за об’ємом (XS до 1 л, S до 5 л, M до 15 л, L до 35 л, XL більше).')
    box_type  = models.CharField('Тип', max_length=20,
                                 choices=BoxType.choices, default=BoxType.BOX)
    length_cm = models.DecimalField('Довжина (см)', max_digits=6, decimal_places=1)
    width_cm  = models.DecimalField('Ширина (см)',  max_digits=6, decimal_places=1)
    height_cm = models.DecimalField('Висота (см)',  max_digits=6, decimal_places=1)
    fold_heights = models.CharField(
        'Можна скласти до висоти (см)', max_length=60, blank=True, default='',
        help_text='Коробка з насічками, яку можна зробити нижчою: висоти через кому, напр. «22, 16». Довжина й '
                  'ширина ті самі; це та сама коробка — один запас на складі, посилка 30×30×16 її теж списує, '
                  'а рекомендація складає коробку до найменшої висоти, у яку вміщується товар.')

    tare_weight_kg = models.DecimalField('Вага порожньої (кг)', max_digits=6, decimal_places=3,
                                         default=0, help_text='Вага самої коробки без вмісту')
    max_weight_kg  = models.DecimalField('Макс. вага вмісту (кг)', max_digits=6, decimal_places=3,
                                         null=True, blank=True,
                                         help_text='Максимально допустима вага товарів')
    cost   = models.DecimalField('Вартість за шт', max_digits=8, decimal_places=2,
                                 null=True, blank=True)
    notes  = models.TextField('Нотатки', blank=True, default='')
    is_active = models.BooleanField('Активна', default=True)
    merged_into = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='merged_from',
        verbose_name='Злито в',
        help_text='Коробку злили в іншу («📊 Використання й схожі»): її відправлення рахуються й списуються як ціль. '
                  'Повернули з архіву — знову окрема коробка.')
    merged_at = models.DateTimeField('Коли злито', null=True, blank=True)

    # ── Запас на складі (shipping/services/packaging_stock.py) ────────────────
    track_stock = models.BooleanField(
        'Вести облік на складі', default=False,
        help_text='Скільки таких коробок є. Оформлене відправлення з коробкою цих розмірів списує її, '
                  'скасоване — повертає; прихід і інвентаризація — у картці.')
    stock_qty = models.IntegerField('На складі, шт', default=0)
    min_stock = models.PositiveIntegerField(
        'Мінімальний запас, шт', null=True, blank=True,
        help_text='Залишилось стільки або менше — повідомлення «мало, треба купити» '
                  '(кому й куди — «Налаштування доставки» → «📦 Запас коробок»). Порожньо — без повідомлень.')
    reorder_qty = models.PositiveIntegerField(
        'Скільки докуповувати, шт', null=True, blank=True,
        help_text='Підказка в повідомленні «мало коробок».')
    buy_url = models.URLField('Де купувати', max_length=500, blank=True, default='',
                              help_text='Посилання на товар у постачальника — буде в повідомленні.')
    stock_since = models.DateTimeField(
        'Облік з', null=True, blank=True,
        help_text='Відправлення, оформлені раніше, коробку не списують (вони вже враховані в кількості).')
    low_notified_at = models.DateTimeField('Попередили «мало»', null=True, blank=True)

    class Meta:
        verbose_name        = 'Пакувальний матеріал'
        verbose_name_plural = 'Пакувальні матеріали'
        ordering            = ['box_type', 'length_cm', 'width_cm']
        constraints = [models.UniqueConstraint(fields=['code'], condition=~models.Q(code=''),
                                               name='packagingmaterial_code_unique')]

    def _dim_str(self):
        return f'{self.length_cm}×{self.width_cm}×{self.height_cm} см'

    def save(self, *args, **kwargs):
        self.code = (self.code or '').strip().upper()
        if not self.name and self.length_cm and self.width_cm and self.height_cm:
            self.name = self._dim_str()
        if self.track_stock and not self.stock_since:      # облік почався зараз — давні відправлення не списують
            from django.utils import timezone
            self.stock_since = timezone.now()
        elif not self.track_stock:
            self.stock_since = None
        if self.is_active and self.merged_into_id:          # повернули з архіву — знову окрема коробка
            self.merged_into, self.merged_at = None, None
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'merged_into', 'merged_at'}
        super().save(*args, **kwargs)

    @staticmethod
    def parse_fold_heights(text):
        """«22, 16» / «22;16» / «22 16» → ([Decimal висоти], [неправильні частини])."""
        import re
        from decimal import Decimal, InvalidOperation
        good, bad = [], []
        for part in re.split(r'[,;\s/]+', str(text or '').replace('см', ' ').replace('cm', ' ')):
            if not part:
                continue
            try:
                v = Decimal(part.replace(',', '.')).quantize(Decimal('0.1'))
            except InvalidOperation:
                bad.append(part)
                continue
            if v <= 0:
                bad.append(part)
            elif v not in good:
                good.append(v)
        return good, bad

    @property
    def heights(self):
        """Висоти, до яких можна скласти: повна першою, далі нижчі (лише менші за повну)."""
        from decimal import Decimal
        full = Decimal(self.height_cm or 0)
        folds, _ = self.parse_fold_heights(self.fold_heights)
        return [full] + sorted((h for h in folds if h < full), reverse=True)

    def clean(self):
        from django.core.exceptions import ValidationError
        super().clean()
        folds, bad = self.parse_fold_heights(self.fold_heights)
        if bad:
            raise ValidationError({'fold_heights': f'Не число: {", ".join(bad)}. Пишіть висоти через кому, напр. «22, 16».'})
        if self.height_cm is not None:
            folds = [h for h in folds if h != self.height_cm]        # повна висота в переліку — не помилка
            if any(h > self.height_cm for h in folds):
                raise ValidationError({'fold_heights': 'Висота складеної коробки має бути меншою за «Висоту» '
                                                       f'({self.height_cm} см).'})
        self.fold_heights = ', '.join(f'{h.normalize():f}' for h in sorted(folds, reverse=True))

    @property
    def volume_cm3(self):
        return round(float(self.length_cm) * float(self.width_cm) * float(self.height_cm), 1)

    @property
    def default_min(self):
        """«Мінімальний запас за замовчуванням» з «Налаштувань доставки» (раз на об'єкт)."""
        if not hasattr(self, '_default_min'):
            self._default_min = ShippingSettings.get().packaging_default_min
        return self._default_min

    @property
    def effective_min(self):
        """Свій «Мінімальний запас», інакше — за замовчуванням; None — «мало» не буває."""
        return self.min_stock if self.min_stock is not None else self.default_min

    @property
    def is_low(self):
        m = self.effective_min
        return bool(self.track_stock and m is not None and self.stock_qty <= m)

    def __str__(self):
        return self.name or self._dim_str()


class PackagingMovement(models.Model):
    """Рух запасу коробки: прихід, списання відправленням, повернення (відправлення скасовано), інвентаризація.
    Залишок — PackagingMaterial.stock_qty; тут — журнал з балансом після руху."""

    class Kind(models.TextChoices):
        PURCHASE = 'purchase', '📥 Прихід'
        SHIPMENT = 'shipment', '📦 Відправлення'
        RETURN   = 'return',   '↩ Повернення (відправлення скасовано)'
        ADJUST   = 'adjust',   '🧮 Інвентаризація'

    material = models.ForeignKey(PackagingMaterial, on_delete=models.CASCADE, related_name='movements',
                                 verbose_name='Коробка')
    kind = models.CharField('Що', max_length=12, choices=Kind.choices)
    qty = models.IntegerField('Кількість', help_text='+ прихід, − списання')
    balance = models.IntegerField('Залишок після')
    shipment = models.ForeignKey(Shipment, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='packaging_movements', verbose_name='Відправлення')
    note = models.CharField('Примітка', max_length=255, blank=True, default='')
    user = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True, verbose_name='Хто')
    created_at = models.DateTimeField('Коли', auto_now_add=True)

    class Meta:
        verbose_name        = 'Рух коробок'
        verbose_name_plural = 'Рухи коробок'
        ordering            = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.material} {self.qty:+d} → {self.balance}'


class PackagingMerge(models.Model):
    """🔀 Злиття коробок (shipping/services/packaging_usage.merge): що злили в яку, скільки кожна мала до злиття
    (`snapshot`) і все, що потрібно для «↩ Відкотити» (`undo_data`)."""
    target = models.ForeignKey(PackagingMaterial, on_delete=models.SET_NULL, null=True, related_name='merges',
                               verbose_name='Ціль')
    boxes = models.ManyToManyField(PackagingMaterial, related_name='merged_in', blank=True,
                                   verbose_name='Злиті коробки')
    created_at = models.DateTimeField('Коли', auto_now_add=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='+', verbose_name='Хто')
    via = models.CharField('Звідки', max_length=20, blank=True, default='')
    snapshot = models.JSONField('До злиття', default=dict, blank=True)
    result = models.JSONField('Що зроблено', default=dict, blank=True)
    undo_data = models.JSONField('Для відкату', default=dict, blank=True)
    undone_at = models.DateTimeField('Відкочено', null=True, blank=True)
    undone_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name='+', verbose_name='Хто відкотив')

    class Meta:
        verbose_name        = 'Злиття коробок'
        verbose_name_plural = 'Злиття коробок'
        ordering            = ['-created_at', '-pk']

    def __str__(self):
        return f'#{self.pk} → {self.target}'


class ProductPackaging(models.Model):
    """Рекомендована упаковка для конкретного товару."""

    product   = models.ForeignKey(
        'inventory.Product', on_delete=models.CASCADE,
        related_name='packaging_recommendations', verbose_name='Товар',
    )
    packaging = models.ForeignKey(
        PackagingMaterial, on_delete=models.CASCADE,
        verbose_name='Упаковка',
    )
    qty_per_box        = models.PositiveSmallIntegerField(
        'Товарів в коробку', default=1,
        help_text='Скільки одиниць товару вміщується в одну коробку',
    )
    estimated_weight_g = models.PositiveIntegerField(
        'Орієнт. вага посилки (г)', null=True, blank=True,
        help_text='Якщо порожньо — розраховується автоматично з ваги товару + коробки',
    )
    is_default = models.BooleanField('Рекомендована', default=True,
                                     help_text='Основна рекомендація для цього товару')
    notes      = models.TextField('Нотатки', blank=True, default='')

    class Meta:
        verbose_name        = 'Рекомендована упаковка'
        verbose_name_plural = 'Рекомендовані упаковки'
        ordering            = ['-is_default']

    def save(self, *args, **kwargs):
        if not self.estimated_weight_g:
            nw = getattr(self.product, 'net_weight_g', None)
            if nw:
                self.estimated_weight_g = (
                    nw * self.qty_per_box + int(self.packaging.tare_weight_kg * 1000)
                )
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.product.sku} → {self.packaging}'


class OrderPackaging(models.Model):
    """Фактична упаковка конкретного замовлення — для статистики."""

    order     = models.ForeignKey(
        'sales.SalesOrder', on_delete=models.CASCADE,
        related_name='packaging_used', verbose_name='Замовлення',
    )
    packaging = models.ForeignKey(
        PackagingMaterial, on_delete=models.PROTECT,
        verbose_name='Упаковка',
    )
    qty_boxes       = models.PositiveSmallIntegerField('Кількість коробок', default=1)
    actual_weight_g = models.PositiveIntegerField(
        'Фактична вага (г)', null=True, blank=True,
        help_text='Фактична вага готової посилки',
    )
    notes      = models.TextField('Нотатки', blank=True, default='')
    created_at = models.DateTimeField('Зафіксовано', auto_now_add=True)

    class Meta:
        verbose_name        = 'Упаковка замовлення'
        verbose_name_plural = 'Упаковки замовлень'
        ordering            = ['-created_at']

    def __str__(self):
        return f'{self.order} → {self.packaging} ×{self.qty_boxes}'



def default_shop_confirm_sources():
    return ["digikey"]


class ShippingSettings(models.Model):
    """Глобальні налаштування доставки — singleton (pk=1)."""

    auto_tracking_enabled = models.BooleanField(
        "Автоматичне оновлення трекінгу", default=False,
        help_text="Вмикає автоматичне опитування API перевізників для всіх активних відправлень.",
    )
    tracking_interval_minutes = models.PositiveSmallIntegerField(
        "Інтервал оновлення (хвилини)", default=30,
        help_text="Як часто оновлювати трекінг. Cron повинен запускати команду частіше цього інтервалу.",
    )
    last_tracking_run = models.DateTimeField(
        "Останній запуск", null=True, blank=True,
        help_text="Заповнюється автоматично після кожного успішного запуску.",
    )
    ups_log_max_entries = models.PositiveSmallIntegerField(
        "UPS лог — макс. записів", default=20,
        help_text="Скільки останніх UPS API запитів/відповідей зберігати у лог-файлі (1–200).",
    )
    api_log_max_entries = models.PositiveSmallIntegerField(
        "API лог — макс. записів (DHL/FedEx/Jumingo/DigiKey)", default=20,
        help_text="Скільки останніх записів зберігати для DHL, FedEx, Jumingo, DigiKey (1–500).",
    )

    class Meta:
        verbose_name        = "Налаштування"
        verbose_name_plural = "Налаштування"

    def __str__(self):
        return "Налаштування доставки & трекінгу"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    tracking_log_max_entries = models.PositiveSmallIntegerField(
        "Лог трекінгу — макс. записів", default=500,
        help_text="Скільки останніх спроб трекінгу зберігати у базі (100–2000).",
    )
    delay_notify_enabled = models.BooleanField(
        "Сповіщення про затримки", default=True,
        help_text="Вмикає Telegram-сповіщення коли посилка затримується або ETA прострочена.",
    )
    delay_notify_frequency = models.CharField(
        "Частота сповіщень про затримки", max_length=20,
        choices=[
            ("once",       "Один раз (при першому виявленні)"),
            ("daily",      "Щодня (поки затримка не усунена)"),
            ("every_sync", "Кожен раз при синхронізації"),
        ],
        default="once",
        help_text="Як часто надсилати Telegram-сповіщення про одну і ту ж затриману посилку.",
    )
    prefer_tracking_number = models.BooleanField(
        "Пріоритет трекінг-номера", default=True,
        help_text=(
            "Якщо є трекінг-номер — спочатку запитати пряму API перевізника "
            "(DHL Tracking Unified, UPS), лише потім Jumingo. "
            "Допомагає коли Jumingo показує «Етикетка готова», а посилка вже в дорозі."
        ),
    )
    status_upgrade_only = models.BooleanField(
        "Тільки підвищувати статус", default=True,
        help_text=(
            "Не знижувати статус при синхронізації "
            "(наприклад «В дорозі» → «Етикетка готова» буде ігноровано). "
            "Рекомендовано: увімкнено."
        ),
    )
    trust_cached_tracking = models.BooleanField(
        "Довіряти кешу при збої API", default=False,
        help_text=(
            "Якщо API перевізника недоступний — використати кешований статус "
            "з попереднього запиту. "
            "ВИМКНЕНО за замовчуванням: старий кеш «Доставлено» може хибно "
            "закрити замовлення яке ще в дорозі."
        ),
    )
    order_status_lock_delivered = models.BooleanField(
        "Блокувати статус після «Доставлено»", default=True,
        help_text=(
            "Не дозволяти автоматичному трекінгу знижувати статус замовлення "
            "з «Доставлено» назад до «Відправлено». "
            "Рекомендовано: увімкнено."
        ),
    )
    STATUS_PRIORITY_CARRIER     = "carrier"
    STATUS_PRIORITY_MARKETPLACE = "marketplace"
    STATUS_PRIORITY_HIGHEST     = "highest"
    STATUS_CONFLICT_CHOICES = [
        ("highest",     "Вищий статус — найбільш просунутий (поточна поведінка)"),
        ("carrier",     "Перевізник (UPS/DHL) — якщо відправлення активне, не ставити «Доставлено» з маркетплейсу"),
        ("marketplace", "Маркетплейс (DigiKey) — завжди вірити статусу замовлення"),
    ]
    status_conflict_priority = models.CharField(
        "Пріоритет при конфлікті статусів", max_length=20,
        choices=STATUS_CONFLICT_CHOICES, default="highest",
        help_text=(
            "Що робити якщо різні джерела показують різний статус. "
            "Наприклад: DigiKey каже «Доставлено», а UPS — «В дорозі».<br>"
            "<b>Вищий статус</b> — беремо найбільш просунутий (DigiKey виграє).<br>"
            "<b>Перевізник</b> — поки відправлення активне (UPS/DHL не delivered), "
            "маркетплейс не може встановити «Доставлено».<br>"
            "<b>Маркетплейс</b> — статус DigiKey/маркетплейсу завжди в пріоритеті."
        ),
    )

    shop_confirm_prompt = models.BooleanField(
        "Пропонувати підтвердити відправлення в магазині", default=True,
        help_text="На сторінці відправлення з етикеткою/трекінгом показувати банер «Підтвердити відправлення», "
                  "поки замовлення не позначене як відправлене.",
    )
    shop_confirm_sources = models.JSONField(
        "Для яких джерел (магазинів)", default=default_shop_confirm_sources, blank=True,
        help_text="DigiKey — підтвердження через DigiKey API (автоматично або вручну). "
                  "Інші — замовлення позначається як «Відправлено» в Minerva.",
    )

    # ── 📦 Запас коробок (shipping/services/packaging_stock.py) ───────────────
    packaging_alert_enabled = models.BooleanField(
        "Повідомляти, коли коробок мало", default=True,
        help_text="Коли запас коробки (з обліком на складі) опускається до її «Мінімального запасу».",
    )
    packaging_alert_email = models.BooleanField("✉️ Листом", default=True)
    packaging_alert_telegram = models.BooleanField("💬 У Telegram", default=True)
    packaging_alert_repeat_days = models.PositiveSmallIntegerField(
        "Нагадувати кожні N днів", default=0,
        help_text="Поки коробок мало — нагадувати знову через стільки днів. 0 — лише раз.",
    )
    packaging_default_min = models.PositiveIntegerField(
        "Мінімальний запас за замовчуванням, шт", null=True, blank=True, default=3,
        help_text="Для коробок з обліком, у яких свій «Мінімальний запас» не вписано: залишилось стільки або "
                  "менше — «⚠️ Мало» у звіті й повідомлення. Порожньо — такі коробки «мало» не бувають.",
    )

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class TrackingRule(models.Model):
    """Правило трекінгу — який сервіс використовувати для певного типу перевізника."""

    TRACKER_CHOICES = [
        ("jumingo",   "Jumingo"),
        ("dhl",       "DHL (MyDHL+ API)"),
        ("dhl_track", "DHL Tracking Unified"),
        ("ups",       "UPS"),
        ("fedex",     "FedEx"),
    ]

    carrier_type = models.CharField(
        "Тип перевізника", max_length=20,
        choices=Carrier.CarrierType.choices,
    )
    priority = models.PositiveSmallIntegerField(
        "Пріоритет", default=1,
        help_text="1=основний, 2=перший fallback, 3=другий fallback",
    )
    tracker = models.CharField(
        "Сервіс трекінгу", max_length=20,
        choices=TRACKER_CHOICES,
    )
    enabled = models.BooleanField("Увімкнено", default=True)
    interval_override = models.PositiveSmallIntegerField(
        "Інтервал (хв, 0=глобальний)", default=0,
    )
    tracking_number_prefix = models.CharField(
        "Префікс трекінг-номера", max_length=20, blank=True, default="",
        help_text=(
            "Якщо вказано — правило застосовується ТІЛЬКИ для трекінг-номерів з цим префіксом. "
            "Приклади: 1Z (UPS), JD (DHL Paket), 7489 (DHL Express). "
            "Порожньо = матчить за типом перевізника."
        ),
    )

    class Meta:
        ordering = ["carrier_type", "priority"]
        unique_together = [["carrier_type", "priority", "tracking_number_prefix"]]
        verbose_name = "Правило трекінгу"
        verbose_name_plural = "Правила трекінгу"

    def __str__(self):
        prefix_info = f" [{self.tracking_number_prefix}*]" if self.tracking_number_prefix else ""
        return f"{self.get_carrier_type_display()}{prefix_info} → {self.get_tracker_display()} (p{self.priority})"


class AddressBook(models.Model):
    """Адресна книга відправлень — збережені адреси відправників та отримувачів."""

    class Category(models.TextChoices):
        CLIENT   = "client",    "Клієнт"
        SUPPLIER = "supplier",  "Постачальник"
        SENDER   = "sender",    "Відправник (склад)"
        WAREHOUSE= "warehouse", "Склад/партнер"
        OTHER    = "other",     "Інше"

    name        = models.CharField("Ім'я", max_length=150)
    company     = models.CharField("Компанія", max_length=150, blank=True, default="")
    category    = models.CharField("Категорія", max_length=20,
                                   choices=Category.choices, default=Category.CLIENT)
    is_sender   = models.BooleanField("Відправник", default=False,
                                      help_text="Позначити як типового відправника")
    email       = models.EmailField("Email", blank=True, default="")
    phone       = models.CharField("Телефон", max_length=30, blank=True, default="")
    addr_street = models.CharField("Вулиця, будинок", max_length=200, blank=True, default="")
    addr_city   = models.CharField("Місто", max_length=100, blank=True, default="")
    addr_zip    = models.CharField("Поштовий індекс", max_length=20, blank=True, default="")
    addr_state  = models.CharField("Штат / провінція", max_length=100, blank=True, default="")
    addr_country= models.CharField("Країна (ISO 2)", max_length=2, blank=True, default="")
    owner       = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="address_book_entries",
        verbose_name="Власник",
        help_text="Порожньо = спільний запис (видно всім); вказано = особистий",
    )
    notes       = models.TextField("Нотатки", blank=True, default="")
    use_count   = models.PositiveIntegerField("Використань", default=0)
    created_at  = models.DateTimeField("Створено", auto_now_add=True)
    updated_at  = models.DateTimeField("Оновлено", auto_now=True)

    class Meta:
        ordering = ["-use_count", "name"]
        verbose_name = "Адреса"
        verbose_name_plural = "Адресна книга"

    def __str__(self):
        parts = [self.name]
        if self.company:
            parts.append(self.company)
        if self.addr_city:
            parts.append(self.addr_city)
        if self.addr_country:
            parts.append(self.addr_country)
        return " · ".join(parts)


class TrackingAttemptLog(models.Model):
    """Журнал спроб трекінгу — хто що пробував і з яким результатом."""

    shipment = models.ForeignKey(
        Shipment, null=True, on_delete=models.SET_NULL,
        related_name="tracking_logs", verbose_name="Відправлення",
    )
    tracker     = models.CharField("Сервіс", max_length=20)
    success     = models.BooleanField("Успіх")
    status_found = models.CharField("Знайдений статус", max_length=100, blank=True)
    error       = models.TextField("Помилка", blank=True)
    duration_ms = models.PositiveIntegerField("Час (мс)", default=0)
    created_at  = models.DateTimeField("Час", auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Лог трекінгу"
        verbose_name_plural = "Лог трекінгу"

    def __str__(self):
        status = "✅" if self.success else "❌"
        return f"{status} {self.tracker} #{self.shipment_id} {self.created_at:%d.%m %H:%M}"
