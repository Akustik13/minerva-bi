from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action, api_view
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import APIKey, Webhook
from . import webhooks as webhook_service
from .permissions import HasAPIKeyScope
from .filters import (
    SalesOrderFilter, ProductFilter, CustomerFilter, MovementFilter, ShipmentFilter,
)
from .serializers import (
    SalesOrderListSerializer, SalesOrderDetailSerializer, OrderCreateSerializer,
    ProductSerializer, ProductWithStockSerializer, CustomerSerializer,
    StockSerializer, StockCheckSerializer, MovementSerializer, MovementCreateSerializer,
    StockCountSerializer, LocationSerializer, CategorySerializer, ShipmentSerializer,
    WebhookSerializer, WebhookDeliverySerializer, ShopProductSerializer,
)
from sales.models import SalesOrder, SalesOrderLine
from inventory.models import (
    Product, ProductCategory, Location, InventoryTransaction, InventorySettings,
)
from inventory.services import stock as stock_service
from inventory.services.stock import StockError
from crm.models import Customer
from shipping.models import Shipment


def _error(exc: StockError, http_status=status.HTTP_400_BAD_REQUEST):
    body = {"detail": str(exc), "code": exc.code}
    if exc.details:
        body["details"] = exc.details
    return Response(body, status=http_status)


def _key_label(request):
    return f"API: {request.auth.name}" if isinstance(request.auth, APIKey) else "API"


class NoDeleteMixin:
    """Blocks DELETE on all endpoints — returns HTTP 405."""

    def destroy(self, request, *args, **kwargs):
        return Response(
            {"detail": "DELETE не підтримується."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )


# ── Службові ──────────────────────────────────────────────────────────────────

@api_view(["GET"])
def ping(request):
    """Перевірка підключення: повертає назву ключа і його права."""
    key = request.auth if isinstance(request.auth, APIKey) else None
    return Response({
        "ok": True,
        "server_time": timezone.now(),
        "key": key.name if key else None,
        "scopes": key.scopes if key else [],
        "default_source": key.default_source if key else None,
        "user": None if key else getattr(request.user, "username", None),
    })


# ── Склад ─────────────────────────────────────────────────────────────────────

class StockViewSet(viewsets.ReadOnlyModelViewSet):
    """
    GET  /stock/              — залишки всіх товарів (фільтри: sku=A,B, category, search,
                                in_stock, low_stock, changed_since, location)
    GET  /stock/{sku}/        — залишок одного товару + розбивка по локаціях
    POST /stock/check/        — перевірка наявності для кошика
    POST /stock/count/        — інвентаризація (встановити фактичний залишок)
    """
    resource_scope   = "stock"
    action_scopes    = {"check": "read"}
    serializer_class = StockSerializer
    filterset_class  = ProductFilter
    ordering_fields  = ["sku", "name", "_available", "_on_hand", "_last_movement"]
    lookup_field     = "sku"
    lookup_value_regex = r"[^/]+"

    def get_queryset(self):
        location = None
        code = self.request.query_params.get("location")
        if code:
            location = Location.objects.filter(code=code).first()
        return stock_service.annotate_stock(Product.objects.all(), location=location).order_by("sku")

    def get_object(self):
        sku = self.kwargs["sku"]
        product = stock_service.resolve_sku(sku)
        if not product:
            from django.http import Http404
            raise Http404(f"Товар «{sku}» не знайдено.")
        return self.get_queryset().get(pk=product.pk)

    def retrieve(self, request, *args, **kwargs):
        obj = self.get_object()
        data = self.get_serializer(obj).data
        data["locations"] = stock_service.location_breakdown(obj)
        from inventory.utils import get_buildable_qty
        data["buildable"] = get_buildable_qty(obj)
        return Response(data)

    @action(detail=False, methods=["post"])
    def check(self, request):
        s = StockCheckSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        items = stock_service.check_availability(s.validated_data["items"])
        return Response({"ok": all(i["ok"] for i in items), "items": items})

    @action(detail=False, methods=["post"])
    def count(self, request):
        """Інвентаризація: тіло — один об'єкт або список {sku, qty, location?, ref_doc?}."""
        many = isinstance(request.data, list)
        s = StockCountSerializer(data=request.data, many=many)
        s.is_valid(raise_exception=True)
        rows = s.validated_data if many else [s.validated_data]
        results = []
        try:
            with transaction.atomic():
                for row in rows:
                    product = stock_service.resolve_sku(row["sku"])
                    if not product:
                        raise StockError(f"Товар «{row['sku']}» не знайдено.", code="sku_not_found")
                    location = stock_service.get_location(row.get("location"))
                    tx, previous = stock_service.set_stock_level(
                        product=product, qty=row["qty"], location=location,
                        ref_doc=row.get("ref_doc") or "", performed_by=None,
                    )
                    results.append({
                        "sku": product.sku, "location": location.code,
                        "previous": previous, "counted": row["qty"],
                        "delta": row["qty"] - previous,
                        "transaction_id": tx.pk if tx else None,
                    })
        except StockError as e:
            return _error(e)
        return Response({"results": results})


class MovementViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin,
                      mixins.CreateModelMixin, viewsets.GenericViewSet):
    """
    GET  /stock-movements/    — журнал рухів (фільтри: sku, tx_type, location, date_from,
                                date_to, created_after, ref_doc)
    POST /stock-movements/    — прихід / списання / коригування
    """
    resource_scope   = "stock"
    serializer_class = MovementSerializer
    filterset_class  = MovementFilter
    ordering_fields  = ["tx_date", "created_at", "qty"]

    def get_queryset(self):
        return (InventoryTransaction.objects
                .select_related("product", "location", "performed_by")
                .order_by("-tx_date", "-id"))

    def create(self, request, *args, **kwargs):
        s = MovementCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        product = stock_service.resolve_sku(d["sku"])
        if not product:
            return Response({"detail": f"Товар «{d['sku']}» не знайдено.", "code": "sku_not_found"},
                            status=status.HTTP_404_NOT_FOUND)
        try:
            location = stock_service.get_location(d.get("location"))
            tx, created = stock_service.create_movement(
                product=product, tx_type=d["tx_type"], qty=d["qty"], location=location,
                ref_doc=d.get("ref_doc") or _key_label(request),
                external_key=d.get("external_key") or "", tx_date=d.get("tx_date"),
            )
        except StockError as e:
            code = status.HTTP_409_CONFLICT if e.code == "insufficient_stock" else status.HTTP_400_BAD_REQUEST
            return _error(e, code)
        body = MovementSerializer(tx).data
        body["available_after"] = stock_service.get_available(product)
        return Response(body, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class LocationViewSet(viewsets.ReadOnlyModelViewSet):
    resource_scope   = "stock"
    queryset         = Location.objects.all().order_by("code")
    serializer_class = LocationSerializer
    filterset_fields = ["is_active", "location_type"]
    pagination_class = None


class CategoryViewSet(viewsets.ReadOnlyModelViewSet):
    resource_scope   = "products"
    queryset         = ProductCategory.objects.all().order_by("order", "name")
    serializer_class = CategorySerializer
    lookup_field     = "slug"
    pagination_class = None


# ── Інтернет-магазин ──────────────────────────────────────────────────────────

class ShopProductViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Каталог інтернет-магазину: активні товари з «Показувати в магазині».
    Товар без ціни теж віддається (price = null) — сайт показує «ціна за запитом».
    GET /shop/products/ (фільтри як у /stock/: sku, category, search, in_stock, changed_since)
    GET /shop/products/{sku}/
    """
    resource_scope   = "products"
    serializer_class = ShopProductSerializer
    filterset_class  = ProductFilter
    ordering_fields  = ["sku", "name", "category"]
    lookup_field     = "sku"
    lookup_value_regex = r"[^/]+"

    def get_queryset(self):
        from django.db.models import Prefetch
        from shop.models import ShopListing
        from shop.services import shop_for_key
        shop = shop_for_key(self.request.auth if isinstance(self.request.auth, APIKey) else None)
        if shop is None:
            return Product.objects.none()
        listings = (ShopListing.objects.filter(shop=shop).select_related("successor", "shop")
                    .prefetch_related("tiers"))
        qs = (Product.objects.filter(is_active=True, shop_listings__shop=shop, shop_listings__is_visible=True)
              .select_related("successor")
              .prefetch_related(Prefetch("shop_listings", queryset=listings, to_attr="_listings"),
                                Prefetch("shop_media", to_attr="_media")))
        return stock_service.annotate_stock(qs).order_by("category", "sku")


class ShopShippingView(APIView):
    """
    Доставка магазину ключа: регіони (країни), ціни доставки (нетто), безкоштовна доставка від порогу.
    GET /shop/shipping/  →  {configured, currency, free_shipping{enabled, threshold}, allowed_countries, zones[]}
    configured=false — у Minerva регіони не задані (сайт використовує власні налаштування).
    """
    resource_scope = "products"

    def get(self, request):
        from shop.services import shop_for_key
        from shop.shipping import public_config
        shop = shop_for_key(request.auth if isinstance(request.auth, APIKey) else None)
        if shop is None:
            return Response({"detail": "Для ключа не налаштовано магазин.", "code": "no_shop"},
                            status=status.HTTP_404_NOT_FOUND)
        return Response(public_config(shop))


class ShopAssistantView(APIView):
    """
    Помічник Minerva (чат RAG) на сайті магазину ключа — керування з картки магазину (shop/assistant.py).
    GET /shop/assistant/  →  {shop, managed, enabled, upstream_url, bridge_key}
    managed=false — сайт бере все з private/minerva-config.php; bridge_key — лише ключу, прив'язаному до магазину.
    """
    resource_scope = "products"

    def get(self, request):
        from shop import assistant
        from shop.services import shop_for_key
        key = request.auth if isinstance(request.auth, APIKey) else None
        shop = shop_for_key(key)
        if shop is None:
            return Response({"detail": "Для ключа не налаштовано магазин.", "code": "no_shop"},
                            status=status.HTTP_404_NOT_FOUND)
        if request.query_params.get("site") and assistant.key_is_bound(shop, key):
            assistant.record_report(shop, request.query_params, key)   # що в private/minerva-config.php сайту (без ключа)
        return Response(assistant.public_config(shop, key))


# ── Ключ сайту магазину ───────────────────────────────────────────────────────

# Поля замовлення, які сайт магазину може змінити (PATCH /orders/{id}/ — після онлайн-оплати, README 7):
# суми, позиції, склад і статус доставки веде лише Minerva. З «🔁 Додатковими полями» — ще payment_date (день переказу).
SHOP_ORDER_FIELDS = ("payment_status", "payment_reference", "payment_method")
# Деталі замовлення: позиції, посилки з вмістом, оплати Stripe — без запиту на кожну (shop/bridge.py)
DETAIL_PREFETCH = ("lines__product", "shipments__carrier", "shipments__lines", "shop_payments")


def _bound_shop(request):
    """Магазин, до якого прив'язано ключ запиту (поле «Магазин» або «Джерело замовлень» = код магазину); інакше None.
    Такий ключ — ключ сайту: бачить лише свій магазин, навіть якщо в нього права orders / products."""
    key = request.auth if isinstance(request.auth, APIKey) else None
    if key is None:
        return None
    from shop.models import Shop
    if key.shop_id:
        return Shop.objects.filter(pk=key.shop_id).first()
    if key.default_source:
        return Shop.objects.filter(slug=key.default_source).first()
    return None


# ── Товари ────────────────────────────────────────────────────────────────────

class ProductViewSet(NoDeleteMixin, viewsets.ModelViewSet):
    """
    Каталог товарів. ?with_stock=1 — додає залишки (on_hand/reserved/available…)
    """
    resource_scope     = 'products'
    filterset_class    = ProductFilter
    ordering_fields    = ["sku", "sale_price", "purchase_price"]

    def _with_stock(self):
        return self.request.method == "GET" and \
            self.request.query_params.get("with_stock") in ("1", "true", "yes")

    def get_queryset(self):
        qs = Product.objects.all().order_by("sku")
        shop = _bound_shop(self.request)
        if shop is not None:     # ключ сайту — лише товари, видимі в його магазині (каталог — /shop/products/)
            from django.db.models import Prefetch
            from shop.models import ShopListing
            qs = (qs.filter(shop_listings__shop=shop, shop_listings__is_visible=True).distinct()
                  .prefetch_related(Prefetch("shop_listings", queryset=ShopListing.objects.filter(shop=shop),
                                             to_attr="_shop_listing")))   # лот магазину (shop/lots.py)
        # Фільтри in_stock/low_stock/changed_since потребують анотацій
        if self.request.method == "GET":
            qs = stock_service.annotate_stock(qs)
        return qs

    def get_serializer_class(self):
        return ProductWithStockSerializer if self._with_stock() else ProductSerializer

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx["public_only"] = _bound_shop(self.request) is not None   # без закупівельних цін і внутрішніх приміток
        return ctx


# ── Замовлення ────────────────────────────────────────────────────────────────

class SalesOrderViewSet(NoDeleteMixin, viewsets.ModelViewSet):
    """
    POST /orders/              — створити замовлення (рядки за SKU); повтор з тим самим
                                 source+order_number повертає існуюче (200, created=false)
    POST /orders/{id}/cancel/  — скасувати і повернути товар на склад
    """
    resource_scope     = 'orders'
    queryset           = SalesOrder.objects.all().order_by("-order_date", "-id")
    permission_classes = [HasAPIKeyScope]
    filterset_class    = SalesOrderFilter
    ordering_fields    = ["order_date", "total_price", "status"]

    def get_serializer_class(self):
        if self.action == "list":
            return SalesOrderListSerializer
        if self.action == "create":
            return OrderCreateSerializer
        return SalesOrderDetailSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        shop = _bound_shop(self.request)
        if shop is not None:     # ключ сайту бачить і змінює лише замовлення свого магазину
            qs = qs.filter(source=shop.slug)
        if self.action in ("retrieve", "cancel"):
            return qs.prefetch_related(*DETAIL_PREFETCH)
        return qs

    def retrieve(self, request, *args, **kwargs):
        return Response(self._detail(self.get_object()))

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        rows = response.data.get("results") if isinstance(response.data, dict) else response.data
        if rows:      # магазин з «🔁 Додатковими полями»: site_ref, customer_ref, kind (shop/bridge.py)
            from shop.bridge import list_extras
            extras = list_extras(SalesOrder.objects.filter(pk__in=[r["id"] for r in rows if r.get("id")]))
            for r in rows:
                r.update(extras.get(r.get("id"), {}))
        return response

    def update(self, request, *args, **kwargs):
        if _bound_shop(request) is None:
            return super().update(request, *args, **kwargs)
        # ключ сайту: лише поля оплати; решту відкидаємо (не помилка — старі сайти можуть слати зайве)
        from shop import bridge
        data = request.data if hasattr(request.data, "items") else {}
        order = self.get_object()
        shop = _bound_shop(request)
        fields = SHOP_ORDER_FIELDS + (("payment_date",) if bridge.fields_on(shop) else ())
        allowed = {k: v for k, v in data.items() if k in SHOP_ORDER_FIELDS}
        ignored = sorted(k for k in data.keys() if k not in fields)
        extra_save = {}
        if bridge.fields_on(shop):      # 🔁 перевірка оплати: чужа / суперечлива — 409, той самий переказ — без змін
            try:
                with transaction.atomic():
                    locked = SalesOrder.objects.select_for_update().get(pk=order.pk)
                    extra_save = bridge.check_payment_patch(locked, data)
                    s = SalesOrderDetailSerializer(locked, data=allowed, partial=True,
                                                   context=self.get_serializer_context())
                    s.is_valid(raise_exception=True)
                    self.perform_update(s)
                    if "payment_date" in extra_save:
                        bridge.save_payment_date(locked, extra_save["payment_date"], "site")
            except bridge.BridgeError as e:
                return Response(e.body(), status=e.status)
        else:
            s = SalesOrderDetailSerializer(order, data=allowed, partial=True, context=self.get_serializer_context())
            s.is_valid(raise_exception=True)
            self.perform_update(s)
        extra = {"ignored_fields": ignored} if ignored else {}
        return Response(self._detail(order, **extra))

    def _detail(self, order, **extra):
        from shop.bridge import apply_order_extras
        order = SalesOrder.objects.prefetch_related(*DETAIL_PREFETCH).get(pk=order.pk)
        data = SalesOrderDetailSerializer(order, context=self.get_serializer_context()).data
        apply_order_extras(order, data)    # 🔁 магазин з «Додатковими полями» (shop/bridge.py); інакше — як раніше
        data.update(extra)
        return data

    def create(self, request, *args, **kwargs):
        s = OrderCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = dict(s.validated_data)
        lines_in    = d.pop("lines")
        check_stock = d.pop("check_stock", False)
        is_shop     = d.pop("shop", False)
        is_quote    = d.pop("quote", False)
        from shop import bridge
        explicit_ref = d.pop("customer_ref", "") or ""
        d["customer_ref"], ref_review = bridge.resolve_customer_ref(explicit_ref, d.get("internal_note"))
        fp = bridge.fingerprint({**s.validated_data, "customer_ref": d["customer_ref"]},
                                "quote" if is_quote else "order")
        account = {  # кабінет покупця: зберігається в shop.ShopOrder, не в SalesOrder
            "session_token": d.pop("customer_session", "") or request.META.get("HTTP_X_CUSTOMER_SESSION", ""),
            "vat_rate": d.pop("vat_rate", None), "billing": d.pop("billing", None), "lang": d.pop("lang", ""),
        }
        key = request.auth if isinstance(request.auth, APIKey) else None
        shop = None
        if is_shop or is_quote:
            from shop.services import shop_for_key
            shop = shop_for_key(key)
            d.pop("total_price", None)  # магазин: сума рахується лише з цін Minerva
        if is_quote:
            is_shop = False
            d.update(document_type="QUOTE", affects_stock=False, payment_method="", payment_status="")
            check_stock = False
        elif is_shop:
            if shop is None:
                return Response({"detail": "Для ключа не налаштовано магазин.", "code": "no_shop"},
                                status=status.HTTP_400_BAD_REQUEST)
            d.setdefault("payment_status", "unpaid")
            from shop.payments import site_methods
            allowed = site_methods(shop)
            if allowed is not None and d.get("payment_method") and d["payment_method"] not in allowed:
                return Response({"detail": f"Спосіб оплати «{d['payment_method']}» у магазині вимкнено.",
                                 "code": "payment_method_not_allowed", "allowed": allowed},
                                status=status.HTTP_400_BAD_REQUEST)
            from shop.payments import COD_COUNTRIES, cod_refused
            if cod_refused(d.get("payment_method") or "", d.get("addr_country") or ""):
                return Response({"detail": "Накладений платіж (Nachnahme) — лише для доставки в Німеччину.",
                                 "code": "cod_country", "countries": list(COD_COUNTRIES)},
                                status=status.HTTP_400_BAD_REQUEST)

        if shop is not None:
            d["source"] = shop.slug  # замовлення магазину: джерело = код магазину (сайт може надсилати старий)
            if shop.is_test and not shop.test_affects_stock:
                d["affects_stock"] = False   # тестовий магазин: без складу й поза статистикою
        else:
            d["source"] = (d.get("source") or (key.default_source if key else "") or "api").strip()
        d.setdefault("order_date", timezone.localdate())
        currency = d.get("currency") or "EUR"
        d["currency"] = currency

        site_ref = str(d["order_number"])   # магазин: номер сайту → у Minerva PO-<Kundennummer>-NNN (shop/numbering.py)
        existing = SalesOrder.objects.filter(source=d["source"], order_number=site_ref).first()
        if existing is None and is_shop:
            from shop.numbering import find_by_site_ref
            existing = find_by_site_ref(shop, site_ref)
        if existing:
            return self._repeat(existing, shop, fp, lines_in)

        # Розпізнавання SKU
        resolved, errors, unknown = [], [], []
        listings = {}
        for i, ln in enumerate(lines_in):
            if ln.get("product"):
                product = Product.objects.filter(pk=ln["product"]).first()
                raw = ln.get("sku") or (product.sku if product else str(ln["product"]))
            else:
                raw = ln["sku"]
                product = stock_service.resolve_sku(raw)
            if not product and is_quote:
                unknown.append(f"{raw} × {ln['qty']:g}")  # запит може стосуватися товару поза Minerva
                account.setdefault("requested", []).append({"sku": raw, "qty": ln["qty"]})
                continue
            if not product:
                errors.append({"line": i, "sku": raw, "error": "Товар не знайдено"})
                continue
            if not product.is_fractional_unit() and ln["qty"] != int(ln["qty"]):
                errors.append({"line": i, "sku": raw, "error": "Кількість має бути цілою (штуки)"})
                continue
            if is_shop:
                from shop.models import ShopListing
                listing = (ShopListing.objects.filter(shop=shop, product=product, is_visible=True)
                           .select_related("product", "shop").prefetch_related("tiers").first())
                if not (listing and product.is_active):
                    errors.append({"line": i, "sku": raw, "error": "Товар недоступний в інтернет-магазині"})
                    continue
                from shop.lots import rule_for
                from shop.services import regular_price_breaks, unit_price_for
                breaks = regular_price_breaks(listing)
                if not breaks:
                    errors.append({"line": i, "sku": raw, "error": "Ціна не задана — товар лише за запитом"})
                    continue
                lot = rule_for(listing).problem(ln["qty"])    # лот, крок, «лише ці кількості»
                if lot:
                    errors.append({"line": i, "sku": raw, **lot})
                    continue
                if unit_price_for(listing, ln["qty"]) is None:     # менше за мінімальну кількість першої ціни
                    first = min(b["min_qty"] for b in breaks) if isinstance(breaks[0], dict) else None
                    errors.append({"line": i, "sku": raw, "code": "below_min_qty",
                                   "error": f"Мінімальна кількість для ціни — {first:g}" if first is not None
                                   else "Для цієї кількості ціни немає"})
                    continue
                listings[product.pk] = listing
            resolved.append((product, raw, ln))
        if errors:
            return Response({"detail": "Помилки в рядках замовлення.", "code": "invalid_lines",
                             "lines": errors}, status=status.HTTP_400_BAD_REQUEST)

        # Доставка магазину: країна має входити в регіони доставки, вартість рахує Minerva
        if is_shop and shop.shipping_zones.filter(is_active=True).exists():
            from shop.services import unit_price_for
            from shop.shipping import shipping_cost
            net = sum((unit_price_for(listings[p.pk], ln["qty"]) * Decimal(str(ln["qty"]))
                       for p, _, ln in resolved), Decimal("0"))
            cost = shipping_cost(shop, d.get("addr_country") or "", net)
            if cost is None:
                return Response({"detail": f"Доставка в країну «{d.get('addr_country') or '—'}» недоступна.",
                                 "code": "shipping_not_available"}, status=status.HTTP_400_BAD_REQUEST)
            d["shipping_cost"] = cost
            d["shipping_currency"] = shop.currency

        # Знятий з виробництва товар (EOL) у магазині — лише із залишку, без «під замовлення»
        if is_shop and d.get("affects_stock", True):
            eol = [{"sku": p.sku, "qty": ln["qty"]} for p, _, ln in resolved
                   if listings[p.pk].effective_lifecycle == Product.Lifecycle.DISCONTINUED]
            short = [a for a in stock_service.check_availability(eol) if not a["ok"]] if eol else []
            if short:
                return Response({"detail": "Товар знято з виробництва — доступний лише залишок на складі.",
                                 "code": "insufficient_stock", "items": short}, status=status.HTTP_409_CONFLICT)

        # Магазин сам вирішує (check_stock=false → замовлення «під замовлення» при нульовому залишку);
        # для інших джерел діє також заборона від'ємного залишку з налаштувань складу.
        must_check = check_stock or (not is_shop and not InventorySettings.get().allow_negative_stock)
        if d.get("affects_stock", True) and must_check:
            avail = stock_service.check_availability(
                [{"sku": p.sku, "qty": ln["qty"]} for p, _, ln in resolved])
            short = [a for a in avail if not a["ok"]]
            if short:
                return Response({"detail": "Недостатньо товару на складі.", "code": "insufficient_stock",
                                 "items": short}, status=status.HTTP_409_CONFLICT)

        if unknown:
            note = (d.get("internal_note") or "").strip()
            # спершу — товари поза каталогом (нотатка обрізається до 500 символів)
            d["internal_note"] = ("Поза каталогом Minerva: " + ", ".join(unknown) + (" | " + note if note else ""))[:500]

        extra = {}
        try:
            # Одна транзакція: лист «🆕 Нове замовлення» (on_commit, crm/signals.py) уже бачить платіжну адресу,
            # ПДВ і акаунт з сайту (shop.ShopOrder), а не лише саме замовлення
            with transaction.atomic():
                order = self._create_order(request, d, resolved, listings, shop if is_shop else None, site_ref,
                                           is_shop, is_quote, currency)
                if shop is not None:
                    from shop.accounts import record_order
                    try:  # замовлення вже створено — кабінет не повинен його зламати (savepoint)
                        with transaction.atomic():
                            info = record_order(order, shop, email_link=not bridge.fields_on(shop), **account)
                            extra["account_linked"] = info.customer_id is not None
                            self._linked_by_session = getattr(info, "_linked_by", "") == "session"
                    except Exception:
                        import logging
                        logging.getLogger("shop").exception("record_order failed for %s", order)
                        extra["account_linked"] = False
                    # 🔁 відбиток вмісту, хто відповідає за документи, що перевірити — у тій самій транзакції:
                    # лист команді й автоматичний рахунок (on_commit) уже бачать, за що відповідає сайт
                    from shop.models import ShopOrder
                    ShopOrder.objects.filter(order=order).update(request_hash=fp,
                                                                 duty=bridge.clean_duty(shop.doc_duty))
                    bridge.add_review(ShopOrder.objects.filter(order=order).first(), *ref_review)
        except IntegrityError:
            dup = None
            if is_shop:   # той самий номер сайту паралельним запитом — те саме замовлення
                from shop.numbering import find_by_site_ref
                dup = find_by_site_ref(shop, site_ref)
            if dup is None:
                raise
            return self._repeat(dup, shop, fp, lines_in)
        if shop is not None and bridge.fields_on(shop):   # кабінет — лише за перевіреною сесією, не за email
            extra["account_linked"] = bool(getattr(self, "_linked_by_session", False))
        return Response(self._detail(order, created=True, **extra), status=status.HTTP_201_CREATED)

    def _repeat(self, existing, shop, fp, lines_in):
        """Повтор з тим самим номером сайту: той самий вміст — 200 created=false (те саме замовлення й PO);
        інший вміст — 409 site_ref_conflict (лише з «🔁 Додатковими полями» магазину; інакше — як раніше, 200)."""
        from shop import bridge
        if bridge.fields_on(shop) and bridge.repeat_conflict(existing, fp, lines_in):
            return Response({"detail": "Замовлення з цим номером сайту вже є з іншим вмістом.",
                             "code": "site_ref_conflict", "id": existing.pk,
                             "order_number": existing.order_number}, status=status.HTTP_409_CONFLICT)
        return Response(self._detail(existing, created=False), status=status.HTTP_200_OK)

    def _create_order(self, request, d, resolved, listings, shop, site_ref, is_shop, is_quote, currency):
        from shop.bridge import customs_snapshot
        with transaction.atomic():
            order = SalesOrder(**d)
            order.status_source = _key_label(request)
            order.save()
            if shop is not None:   # до рядків: ключі складу беруть номер замовлення
                from shop.numbering import assign_order_number
                assign_order_number(order, shop, site_ref)
            total = Decimal("0")
            for product, raw, ln in resolved:
                if is_shop:
                    from shop.services import unit_price_for
                    unit = unit_price_for(listings[product.pk], ln["qty"])  # ступінь ціни за кількістю
                elif is_quote:
                    unit = None  # ціну пропонує менеджер
                else:
                    unit = ln.get("unit_price")
                    if unit is None:
                        unit = product.sale_price
                line_total = (unit * ln["qty"]) if unit is not None else None
                SalesOrderLine.objects.create(
                    order=order, product=product, sku_raw=raw, qty=ln["qty"],
                    unit_price=unit, total_price=line_total, currency=currency,
                    customs=customs_snapshot(product) if shop is not None else {},
                )
                total += line_total or 0
            if d.get("total_price") is None and not is_quote:
                order.total_price = total
                order.save(update_fields=["total_price"])
        return order

    def perform_update(self, serializer):
        serializer.save(status_source=_key_label(self.request))

    @action(detail=True, methods=["post"], url_path="shop-documents")
    def shop_documents(self, request, pk=None):
        """🔁 Сайт повідомляє, що надіслав документ покупцю (shop/doc_versions.record_shop_send): власну
        Rechnung / Bestellbestätigung (квитанція або PDF у pdf_base64) чи вибраний PDF з Minerva (source=minerva,
        document_id, version_id). 201 — записано, 200 — та сама квитанція ще раз; 409 / 422 — див. code.
        Лише ключ сайту магазину з увімкненим «Сайт повідомляє про надіслані документи»."""
        from shop import doc_versions
        shop = _bound_shop(request)
        if shop is None or not shop.bridge_backchannel:
            return Response({"detail": "Зворотний канал документів у магазині вимкнено.", "code": "disabled"},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            size = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            size = 0
        if size > doc_versions.MAX_BODY:
            return Response({"detail": "Запит завеликий (PDF до 12 МіБ).", "code": "too_large"},
                            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        order = self.get_object()
        try:
            code, body = doc_versions.record_shop_send(order, shop, request.data)
        except doc_versions.DocError as e:
            return Response(e.body(), status=e.status)
        return Response(body, status=code)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        order = self.get_object()
        if order.status in ("shipped", "delivered"):
            return Response({"detail": f"Замовлення вже має статус «{order.status}» — "
                                       f"скасування неможливе.", "code": "already_shipped"},
                            status=status.HTTP_409_CONFLICT)
        restock = str(request.data.get("restock", "true")).lower() not in ("0", "false", "no")
        with transaction.atomic():
            if order.status != "cancelled":
                order.status = "cancelled"
                order.status_source = _key_label(request)
                order._skip_stock_signal = True   # склад — нижче, з урахуванням restock
                order.save(update_fields=["status", "status_source"])
            # той самий сервіс, що й скасування в адмінці; restock=false — лише зняти резерв
            released = stock_service.release_order_stock(order, restock=restock)
        return Response(self._detail(order, restocked_transactions=released))


# ── Доставка ──────────────────────────────────────────────────────────────────

class ShipmentViewSet(viewsets.ReadOnlyModelViewSet):
    """Відправлення і трекінг (фільтри: order, order_number, source, status, tracking_number)."""
    resource_scope   = "shipments"
    serializer_class = ShipmentSerializer
    filterset_class  = ShipmentFilter
    ordering_fields  = ["created_at", "submitted_at", "delivered_at"]

    def get_queryset(self):
        return Shipment.objects.select_related("order", "carrier").order_by("-created_at")


# ── Вебхуки ───────────────────────────────────────────────────────────────────

class WebhookViewSet(viewsets.ModelViewSet):
    """
    Вебхуки, зареєстровані ЦИМ ключем (магазин бачить лише свої).
    POST /webhooks/{id}/test/        — надіслати подію ping і повернути результат
    GET  /webhooks/{id}/deliveries/  — останні 50 доставок
    """
    resource_scope   = "webhooks"
    serializer_class = WebhookSerializer
    pagination_class = None

    def get_queryset(self):
        key = self.request.auth if isinstance(self.request.auth, APIKey) else None
        qs = Webhook.objects.all() if key is None else Webhook.objects.filter(api_key=key)
        return qs.order_by("id")

    def perform_create(self, serializer):
        key = self.request.auth if isinstance(self.request.auth, APIKey) else None
        shop = _bound_shop(self.request)
        if shop is not None:     # ключ сайту — лише події свого магазину
            serializer.save(api_key=key, order_sources=shop.slug)
        else:
            serializer.save(api_key=key)

    def perform_update(self, serializer):
        shop = _bound_shop(self.request)
        if shop is not None:
            serializer.save(order_sources=shop.slug)
        else:
            serializer.save()

    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        hook = self.get_object()
        (d,) = webhook_service.emit("ping", {"message": "Minerva webhook test", "webhook": hook.name},
                                    only=hook, sync=True)
        d.refresh_from_db()
        return Response(WebhookDeliverySerializer(d).data,
                        status=status.HTTP_200_OK if d.status == "success" else status.HTTP_502_BAD_GATEWAY)

    @action(detail=True, methods=["get"])
    def deliveries(self, request, pk=None):
        hook = self.get_object()
        return Response(WebhookDeliverySerializer(hook.deliveries.all()[:50], many=True).data)


# ── CRM ───────────────────────────────────────────────────────────────────────

class CustomerViewSet(NoDeleteMixin, viewsets.ModelViewSet):
    resource_scope     = 'customers'
    queryset           = Customer.objects.all().order_by("-created_at")
    serializer_class   = CustomerSerializer
    permission_classes = [HasAPIKeyScope]
    filterset_class    = CustomerFilter
    ordering_fields    = ["name", "country", "created_at"]
