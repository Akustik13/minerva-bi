from decimal import Decimal

from rest_framework import serializers
from sales.models import SalesOrder, SalesOrderLine
from inventory.models import Product, ProductCategory, Location, InventoryTransaction
from crm.models import Customer
from shipping.models import Shipment
from .models import Webhook, WebhookDelivery, WEBHOOK_EVENTS


# ── Склад ─────────────────────────────────────────────────────────────────────

class StockFieldsMixin(serializers.Serializer):
    """Поля залишків — потребують queryset з inventory.services.stock.annotate_stock()."""
    on_hand   = serializers.DecimalField(source="_on_hand",   max_digits=18, decimal_places=3, read_only=True)
    reserved  = serializers.DecimalField(source="_reserved",  max_digits=18, decimal_places=3, read_only=True)
    available = serializers.DecimalField(source="_available", max_digits=18, decimal_places=3, read_only=True)
    incoming  = serializers.DecimalField(source="_incoming",  max_digits=18, decimal_places=3, read_only=True)
    in_stock  = serializers.SerializerMethodField()
    low_stock = serializers.SerializerMethodField()
    last_movement_at = serializers.DateTimeField(source="_last_movement", read_only=True)

    def get_in_stock(self, obj):
        return getattr(obj, "_available", 0) > 0

    def get_low_stock(self, obj):
        return bool(obj.reorder_point) and getattr(obj, "_available", 0) <= obj.reorder_point


class StockSerializer(StockFieldsMixin, serializers.ModelSerializer):
    """Компактний залишок для синхронізації з магазином."""

    class Meta:
        model  = Product
        fields = ["sku", "name", "category", "unit_type", "is_active",
                  "on_hand", "reserved", "available", "incoming",
                  "in_stock", "low_stock", "reorder_point", "lead_time_days",
                  "sale_price", "last_movement_at"]


class StockCheckItemSerializer(serializers.Serializer):
    sku = serializers.CharField()
    qty = serializers.DecimalField(max_digits=12, decimal_places=3, min_value=Decimal("0.001"))


class StockCheckSerializer(serializers.Serializer):
    items = StockCheckItemSerializer(many=True, allow_empty=False)


class MovementSerializer(serializers.ModelSerializer):
    sku      = serializers.CharField(source="product.sku", read_only=True)
    location = serializers.CharField(source="location.code", read_only=True)
    performed_by = serializers.CharField(source="performed_by.username", read_only=True, default=None)

    class Meta:
        model  = InventoryTransaction
        fields = ["id", "tx_type", "sku", "qty", "location", "ref_doc",
                  "external_key", "tx_date", "created_at", "performed_by"]


class MovementCreateSerializer(serializers.Serializer):
    sku      = serializers.CharField()
    tx_type  = serializers.ChoiceField(choices=["Incoming", "Outgoing", "Adjustment"])
    qty      = serializers.DecimalField(max_digits=18, decimal_places=3,
                                        help_text="Incoming/Outgoing — додатне; Adjustment — зі знаком")
    location = serializers.CharField(required=False, allow_blank=True,
                                     help_text="Код локації; за замовчуванням — з налаштувань складу")
    ref_doc  = serializers.CharField(required=False, allow_blank=True, max_length=255)
    external_key = serializers.CharField(required=False, allow_blank=True, max_length=200,
                                         help_text="Ключ ідемпотентності (повтор не дублює рух)")
    tx_date  = serializers.DateTimeField(required=False)


class StockCountSerializer(serializers.Serializer):
    sku      = serializers.CharField()
    qty      = serializers.DecimalField(max_digits=18, decimal_places=3, min_value=Decimal("0"))
    location = serializers.CharField(required=False, allow_blank=True)
    ref_doc  = serializers.CharField(required=False, allow_blank=True, max_length=255)


class LocationSerializer(serializers.ModelSerializer):
    class Meta:
        model  = Location
        fields = ["id", "code", "name", "location_type", "is_active"]


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model  = ProductCategory
        fields = ["slug", "name", "color", "icon", "order"]


# ── Інтернет-магазин ──────────────────────────────────────────────────────────

class ShopProductSerializer(serializers.ModelSerializer):
    """Каталог магазину ключа: лише те, що потрібно сайту (без закупівельних цін).
    Потребує queryset з Prefetch(..., to_attr="_listings") позицій цього магазину."""
    price     = serializers.SerializerMethodField()
    available = serializers.DecimalField(source="_available", max_digits=18, decimal_places=3, read_only=True)
    incoming  = serializers.DecimalField(source="_incoming", max_digits=18, decimal_places=3, read_only=True)
    in_stock  = serializers.SerializerMethodField()
    image_url     = serializers.SerializerMethodField()
    datasheet_url = serializers.SerializerMethodField()
    last_movement_at = serializers.DateTimeField(source="_last_movement", read_only=True)
    price_breaks  = serializers.SerializerMethodField(help_text="[{min_qty, unit_price}] — ціна за шт. від кількості")
    offer  = serializers.SerializerMethodField(help_text="Діюча акція: {percent, until, regular_price, "
                                                         "regular_price_breaks} або null")
    is_new = serializers.SerializerMethodField(help_text="Новинка (бейдж «Neu», угорі каталогу)")
    tech_attributes = serializers.SerializerMethodField(help_text="Технічні параметри {назва: значення}")
    price_origin = serializers.SerializerMethodField(
        help_text="Звідки price: listing (ціна позиції) / sale_price (ціна продажу) / base (базові ціни за курсом) / null")
    base_prices = serializers.SerializerMethodField(
        help_text="Базові ціни товару у своїй валюті {currency, price_breaks} або null")
    lifecycle_status = serializers.SerializerMethodField(help_text="active | nrnd | discontinued (з урахуванням магазину)")
    successor = serializers.SerializerMethodField(help_text="Рекомендована заміна {sku, name} для NRND / EOL або null")
    media = serializers.SerializerMethodField(
        help_text="Перевірені фото й даташит {image, datasheet}: {sha256, size, content_type, ext, source url|file, "
                  "stale, updated_at, url} або null (немає — сайт показує свій файл); media = null — вимкнено в Minerva")
    min_qty = serializers.SerializerMethodField(
        help_text="Найменша кількість, яку можна замовити (лот); 1 — без обмежень")
    qty_step = serializers.SerializerMethodField(
        help_text="Крок від min_qty: min_qty 1000 і крок 1000 → 1000, 2000, 3000…; 1 — будь-яка кількість")
    qty_choices = serializers.SerializerMethodField(
        help_text="Лише ці кількості [1000, 5000, 10000] (тоді min_qty / qty_step не діють); [] — без списку")

    class Meta:
        model  = Product
        fields = ["sku", "name", "name_export", "category", "unit_type", "manufacturer",
                  "price", "price_breaks", "price_origin", "offer", "is_new", "lifecycle_status", "successor",
                  "min_qty", "qty_step", "qty_choices",
                  "base_prices", "available", "incoming", "in_stock", "lead_time_days",
                  "net_weight_g", "image_url", "datasheet_url", "media", "tech_attributes", "last_movement_at"]

    def _lot(self, obj):
        from shop.lots import payload, product_rule, rule_for
        listing = self._listing(obj)
        return payload(rule_for(listing) if listing else product_rule(obj))

    def get_min_qty(self, obj):
        return self._lot(obj)["min_qty"]

    def get_qty_step(self, obj):
        return self._lot(obj)["qty_step"]

    def get_qty_choices(self, obj):
        return self._lot(obj)["qty_choices"]

    def get_media(self, obj):
        from shop import media
        enabled = self.context.get("_media_enabled")
        if enabled is None:   # один раз на запит (контекст спільний для всього списку)
            enabled = self.context["_media_enabled"] = media.settings_obj().enabled
        if not enabled:
            return None
        rows = getattr(obj, "_media", None)
        rows = {r.kind: r for r in (rows if rows is not None else obj.shop_media.all())}
        request = self.context.get("request")
        return {kind: media.payload(rows.get(kind), request) for kind in media.KINDS}

    @staticmethod
    def _listing(obj):
        rows = getattr(obj, "_listings", None)
        return rows[0] if rows else None

    def get_price(self, obj):
        from shop.services import price_breaks
        rows = price_breaks(self._listing(obj)) if self._listing(obj) else []
        return float(rows[0]["unit_price"]) if rows else None

    def get_offer(self, obj):
        from shop.services import offer_info
        listing = self._listing(obj)
        info = offer_info(listing) if listing else None
        if not info:
            return None
        return {"percent": float(info["percent"]), "until": info["until"],
                "regular_price": float(info["regular_price"]),
                "regular_price_breaks": [{"min_qty": r["min_qty"], "unit_price": float(r["unit_price"])}
                                         for r in info["regular_price_breaks"]]}

    def get_lifecycle_status(self, obj):
        listing = self._listing(obj)
        return listing.effective_lifecycle if listing else obj.lifecycle_status

    def to_representation(self, obj):
        data = super().to_representation(obj)
        listing = self._listing(obj)
        shop = getattr(listing, "shop", None)
        if shop is not None and shop.bridge_fields:   # 🔁 правило Minerva для POST /orders/ (shop: true)
            # «під замовлення» при нульовому залишку приймається, якщо товар не знятий з виробництва (EOL —
            # лише із залишку, 409 insufficient_stock); check_stock: true від сайту — завжди лише із залишку
            data["allow_backorder"] = data.get("lifecycle_status") != Product.Lifecycle.DISCONTINUED
        return data

    def get_successor(self, obj):
        listing = self._listing(obj)
        s = listing.effective_successor if listing else (obj.successor if obj.successor_id else None)
        return {"sku": s.sku, "name": s.name or s.sku} if s and s.is_active else None

    def get_tech_attributes(self, obj):
        return split_attributes(obj.tech_attributes)[0]

    def get_price_origin(self, obj):
        from shop.services import price_origin
        listing = self._listing(obj)
        return price_origin(listing) if listing else None

    def get_base_prices(self, obj):
        from inventory.services.base_prices import normalize
        from shop.lots import cut, product_rule, rule_for
        listing = self._listing(obj)
        # з лотом — без ціни за 1 шт. і ступенів нижче лоту (як price_breaks)
        rows = cut(normalize(obj.base_prices), rule_for(listing) if listing else product_rule(obj))
        if not rows:
            return None
        return {"currency": obj.base_price_currency,
                "price_breaks": [{"min_qty": r["min_qty"], "unit_price": float(r["unit_price"])} for r in rows]}

    def get_is_new(self, obj):
        from shop.services import is_new
        listing = self._listing(obj)
        return bool(listing and is_new(listing))

    def get_price_breaks(self, obj):
        from shop.services import price_breaks
        listing = self._listing(obj)
        if not listing:
            return []
        return [{"min_qty": r["min_qty"], "unit_price": float(r["unit_price"])} for r in price_breaks(listing)]

    def get_in_stock(self, obj):
        return getattr(obj, "_available", 0) > 0

    def _abs(self, url):
        request = self.context.get("request")
        if url and request and url.startswith("/"):
            return request.build_absolute_uri(url)
        return url or None

    def get_image_url(self, obj):
        return self._abs(obj.image_display_url)

    def get_datasheet_url(self, obj):
        return self._abs(obj.datasheet_display_url)


# ── Товари ────────────────────────────────────────────────────────────────────

def split_attributes(attrs) -> tuple[dict, dict]:
    """tech_attributes товару → (технічні параметри, службові коди).

    Набір ключів різний для різних товарів і категорій (стягується з DigiKey), тому віддається як є:
    параметри — людські назви («Frequency Range», «Gain»…), коди — camelCase-ключі DigiKey
    (hts, eccnNumber, rohsStatus…). Порожні значення пропускаються."""
    params, codes = {}, {}
    for key, value in (attrs or {}).items() if isinstance(attrs, dict) else []:
        if value is None or (isinstance(value, str) and not value.strip()) or value in ([], {}):
            continue
        key = str(key).strip()
        (codes if key[:1].islower() and " " not in key else params)[key] = value
    return params, codes


def base_prices_payload(product):
    """Базові ціни товару для API: {currency, price_breaks, source, updated_at, updated_by} або None."""
    from inventory.services.base_prices import normalize
    rows = normalize(product.base_prices)
    if not rows:
        return None
    return {
        "currency": product.base_price_currency,
        "price_breaks": [{"min_qty": r["min_qty"], "unit_price": float(r["unit_price"])} for r in rows],
        "source": product.base_prices_source or None,
        "updated_at": product.base_prices_updated_at,
        "updated_by": product.base_prices_updated_by or None,
    }


def _hide_below_lot(obj, data) -> None:
    """Ключ сайту магазину: товар продається лотом (shop/lots.py) — без ціни за 1 шт. («Ціна продажу») і ступенів
    базових цін нижче лоту. Лот — позиції магазину ключа (prefetch `_shop_listing`), інакше з картки товару."""
    from shop.lots import cut, product_rule, rule_for
    own = getattr(obj, "_shop_listing", None)
    rule = rule_for(own[0]) if own else product_rule(obj)
    if rule.any:
        return
    if "sale_price" in data:
        data["sale_price"] = None
    base = data.get("base_prices")
    if base and base.get("price_breaks"):
        base["price_breaks"] = cut(base["price_breaks"], rule)


class ProductSerializer(serializers.ModelSerializer):
    image_url     = serializers.SerializerMethodField()
    datasheet_url = serializers.SerializerMethodField()
    tech_attributes = serializers.SerializerMethodField(
        help_text="Технічні параметри {назва: значення} — набір різний для різних товарів/категорій")
    compliance = serializers.SerializerMethodField(
        help_text="Службові коди DigiKey {hts, eccnNumber, rohsStatus, …} — лише заповнені")
    base_prices = serializers.SerializerMethodField(
        help_text="Базові ціни за кількістю: {currency, price_breaks[], source, updated_at, updated_by} або null")

    class Meta:
        model  = Product
        fields = ["id", "sku", "sku_short", "name", "name_export", "category",
                  "kind", "unit_type", "manufacturer", "purchase_price",
                  "sale_price", "reorder_point", "lead_time_days", "is_active",
                  "lifecycle_status", "hs_code", "country_of_origin", "net_weight_g", "notes",
                  "image_url", "datasheet_url", "tech_attributes", "compliance", "base_prices",
                  "updated_at"]

    INTERNAL_FIELDS = ("purchase_price", "reorder_point", "notes")   # не для ключа сайту магазину

    def to_representation(self, obj):
        data = super().to_representation(obj)
        if self.context.get("public_only"):
            for name in self.INTERNAL_FIELDS:
                data.pop(name, None)
            _hide_below_lot(obj, data)
        return data

    def get_tech_attributes(self, obj):
        return split_attributes(obj.tech_attributes)[0]

    def get_base_prices(self, obj):
        return base_prices_payload(obj)

    def get_compliance(self, obj):
        return split_attributes(obj.tech_attributes)[1]

    def _abs(self, url):
        request = self.context.get("request")
        if url and request and url.startswith("/"):
            return request.build_absolute_uri(url)
        return url or None

    def get_image_url(self, obj):
        return self._abs(obj.image_display_url)

    def get_datasheet_url(self, obj):
        return self._abs(obj.datasheet_display_url)


class ProductWithStockSerializer(StockFieldsMixin, ProductSerializer):
    class Meta(ProductSerializer.Meta):
        fields = ProductSerializer.Meta.fields + [
            "on_hand", "reserved", "available", "incoming",
            "in_stock", "low_stock", "last_movement_at",
        ]


# ── Доставка ──────────────────────────────────────────────────────────────────

def carrier_tracking_url(carrier_type, tn):
    """Публічне посилання трекінгу (та сама логіка, що в ShipmentAdmin)."""
    if not tn:
        return None
    ct = (carrier_type or "").lower()
    if ct == "ups" or tn.startswith("1Z"):
        return f"https://www.ups.com/track?tracknum={tn}&requester=WT/trackdetails"
    if ct == "dhl" or tn.startswith(("JD", "00")):
        return f"https://www.dhl.com/en/express/tracking.html?AWB={tn}&brand=DHL"
    if ct == "fedex":
        return f"https://www.fedex.com/apps/fedextrack/?tracknumbers={tn}"
    return None


class ShipmentSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source="order.order_number", read_only=True, default=None)
    order_source = serializers.CharField(source="order.source", read_only=True, default=None)
    carrier      = serializers.CharField(source="carrier.name", read_only=True)
    carrier_type = serializers.CharField(source="carrier.carrier_type", read_only=True)
    tracking_url = serializers.SerializerMethodField()

    class Meta:
        model  = Shipment
        fields = ["id", "order", "order_source", "order_number", "status",
                  "carrier", "carrier_type", "carrier_service",
                  "tracking_number", "tracking_url", "carrier_status_label",
                  "carrier_delayed", "eta_from", "eta_to", "delivered_at",
                  "recipient_name", "recipient_country",
                  "created_at", "submitted_at"]

    def get_tracking_url(self, obj):
        return carrier_tracking_url(obj.carrier.carrier_type, obj.tracking_number)


# ── Замовлення ────────────────────────────────────────────────────────────────

class SalesOrderLineSerializer(serializers.ModelSerializer):
    product_sku = serializers.CharField(source="product.sku", read_only=True)

    class Meta:
        model  = SalesOrderLine
        fields = ["id", "product", "product_sku", "sku_raw", "qty",
                  "unit_price", "total_price", "currency"]


class SalesOrderListSerializer(serializers.ModelSerializer):
    """Compact serializer used for list endpoint (no nested lines)."""

    class Meta:
        model  = SalesOrder
        fields = ["id", "source", "order_number", "order_date", "status",
                  "client", "total_price", "currency", "affects_stock",
                  "shipped_at", "tracking_number", "addr_country"]


class SalesOrderDetailSerializer(serializers.ModelSerializer):
    """Full serializer used for retrieve / patch."""

    lines     = SalesOrderLineSerializer(many=True, read_only=True)
    shipments = ShipmentSerializer(many=True, read_only=True)

    class Meta:
        model  = SalesOrder
        fields = "__all__"
        # stock_first_at — «📌 товар першим» черги на товар; ставить людина в картці замовлення
        read_only_fields = ["source", "order_number", "customer_key", "status_source", "stock_first_at"]


class OrderLineInputSerializer(serializers.Serializer):
    sku        = serializers.CharField(required=False, help_text="SKU або аліас товару")
    product    = serializers.IntegerField(required=False, help_text="ID товару (альтернатива sku)")
    qty        = serializers.DecimalField(max_digits=12, decimal_places=3, min_value=Decimal("0.001"))
    unit_price = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True)

    def validate(self, attrs):
        if not attrs.get("sku") and not attrs.get("product"):
            raise serializers.ValidationError("Вкажіть 'sku' або 'product'.")
        return attrs


class OrderCreateSerializer(serializers.ModelSerializer):
    """
    Створення замовлення зовнішнім магазином. Рядки — за SKU.
    Логіка створення — в views.SalesOrderViewSet.create (потрібен контекст ключа).
    """
    source      = serializers.CharField(required=False, allow_blank=True, max_length=32)
    lines       = OrderLineInputSerializer(many=True, allow_empty=False)
    check_stock = serializers.BooleanField(required=False, default=False, write_only=True,
                                           help_text="Відхилити (409), якщо товару недостатньо")
    note        = serializers.CharField(required=False, allow_blank=True, max_length=500,
                                        write_only=True, source="internal_note")
    shop        = serializers.BooleanField(
        required=False, default=False, write_only=True,
        help_text="Замовлення магазину ключа: лише видимі позиції цього магазину, ціни (зі ступенями) — "
                  "завжди з Minerva, unit_price/total_price ігноруються",
    )
    quote       = serializers.BooleanField(
        required=False, default=False, write_only=True,
        help_text="Запит пропозиції: тип документа QUOTE, без списання складу і без цін; "
                  "невідомі SKU записуються в нотатку",
    )
    # Кабінет покупця (shop/accounts.py) — лише для shop/quote; у SalesOrder не записуються
    customer_session = serializers.CharField(
        required=False, allow_blank=True, max_length=100, write_only=True,
        help_text="Ключ сесії покупця (або заголовок X-Customer-Session): замовлення з'явиться в його кабінеті",
    )
    vat_rate = serializers.DecimalField(
        required=False, allow_null=True, max_digits=5, decimal_places=2, min_value=0, max_value=100,
        write_only=True, help_text="Ставка ПДВ, яку порахував сайт (для сум у кабінеті)",
    )
    billing = serializers.DictField(required=False, write_only=True,
                                    help_text="Платіжна адреса: company, name, street, zip, city, country, vat_id …")
    lang = serializers.ChoiceField(choices=["de", "en"], required=False, write_only=True)
    customer_ref = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=60,
        help_text="Номер замовлення клієнта (Bestell-Nr. Kunde, «Your Reference»): текст до 60 знаків, провідні нулі "
                  "зберігаються. Без поля — з note «Bestell-Nr. Kunde: …» (Kompatibilitätsmodus).",
    )

    class Meta:
        model  = SalesOrder
        fields = [
            "source", "order_number", "order_date", "document_type", "affects_stock",
            "status", "shipping_deadline", "currency", "total_price",
            "shipping_cost", "shipping_currency", "shipping_courier",
            "client", "contact_name", "email", "phone", "buyer_vat_id",
            "addr_street", "addr_city", "addr_zip", "addr_state", "addr_country",
            "ship_name", "ship_company", "ship_phone", "ship_email", "ship_vat_id",
            "shipping_address", "note", "lines", "check_stock", "shop", "quote",
            "payment_method", "payment_status", "payment_reference",
            "customer_session", "vat_rate", "billing", "lang", "customer_ref",
        ]
        validators = []  # дублікат (source, order_number) обробляється ідемпотентно у view

    def validate_addr_country(self, v):
        return (v or "").upper()

    def validate_customer_ref(self, v):
        from shop.bridge import clean_customer_ref
        try:
            return clean_customer_ref(v)
        except ValueError as e:
            raise serializers.ValidationError(str(e))


class CustomerSerializer(serializers.ModelSerializer):
    class Meta:
        model  = Customer
        fields = ["id", "external_key", "name", "email", "phone", "company",
                  "country", "addr_street", "addr_city", "addr_zip",
                  "segment", "status", "source", "notes",
                  "created_at", "updated_at"]
        read_only_fields = ["external_key", "created_at", "updated_at"]


# ── Вебхуки ───────────────────────────────────────────────────────────────────

class WebhookSerializer(serializers.ModelSerializer):
    events = serializers.ListField(
        child=serializers.ChoiceField(choices=[e for e, _ in WEBHOOK_EVENTS]),
        required=False, help_text="Порожньо = всі події",
    )

    class Meta:
        model  = Webhook
        fields = ["id", "name", "url", "events", "order_sources", "is_active", "secret",
                  "created_at", "last_delivery_at", "last_status_code", "consecutive_failures"]
        read_only_fields = ["secret", "created_at", "last_delivery_at", "last_status_code",
                            "consecutive_failures"]

    def validate_url(self, v):
        if not v.lower().startswith(("https://", "http://")):
            raise serializers.ValidationError("Лише http(s) URL.")
        from .webhooks import unsafe_target
        problem = unsafe_target(v, allow_private=False)     # ключ API — лише публічні адреси (без SSRF у мережу NAS)
        if problem:
            raise serializers.ValidationError(problem)
        return v

    def validate_events(self, v):
        from .webhooks import event_scope
        request = self.context.get("request")
        key = getattr(request, "auth", None)
        if not hasattr(key, "has_scope"):
            return v
        shop_key = bool(getattr(key, "shop_id", None) or getattr(key, "default_source", ""))
        for event in v or []:            # «усі події» (порожньо) — лише ті, на які ключ має право (webhooks.emit)
            scope = event_scope(event, shop_key)
            if scope and not key.has_scope(scope):
                raise serializers.ValidationError(f"Подія {event} — лише для ключа з правом {scope}.")
        return v

    def to_representation(self, obj):
        data = super().to_representation(obj)
        request = self.context.get("request")
        key = getattr(request, "auth", None)
        # секрет підпису — лише ключу, що створив вебхук (сесія адмінки його не бачить — є в картці вебхука)
        if not (hasattr(key, "has_scope") and obj.api_key_id == key.pk):
            from core.secrets import mask
            data["secret"] = mask(obj.secret)
        return data


class WebhookDeliverySerializer(serializers.ModelSerializer):
    """Тіло відповіді отримувача ключу не віддається (інакше вебхук читав би чужі адреси) — лише код і стан;
    текст помилки видно в адмінці."""
    class Meta:
        model  = WebhookDelivery
        fields = ["id", "event", "status", "attempts", "response_code",
                  "next_attempt_at", "created_at", "delivered_at", "payload"]
