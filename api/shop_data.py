"""👥 Інтернет-магазин через REST API: покупці (акаунти кабінету), їхні дані й замовлення, статистика — лише читання.

Право ключа `shop:read` («Інтернет-магазини — покупці, замовлення, статистика»). Ключ, прив'язаний до магазину (поле
«Магазин» або «Джерело замовлень» = код магазину — ключ сайту), бачить лише свій магазин; інший ?shop= → 404.
Не давайте це право ключу сайту без потреби: у відповідях — адреси й телефони покупців.

    GET /shop/shops/                         — магазини: код, назва, валюта, акаунтів, замовлень
    GET /shop/customers/                     — акаунти покупців: ?shop, q, verified, active, has_orders, has_cart,
                                               country, since, until (дата реєстрації), order (created / login / orders /
                                               last_order / email / company), limit ≤ 200, offset
    GET /shop/customers/{id|email}/          — акаунт: профіль, адреси, Kundennummer, кошик, замовлення, сума покупок,
                                               що шукав на сайті
    GET /shop/customers/{id|email}/orders/   — замовлення акаунта (ті самі фільтри, що /shop/orders/)
    GET /shop/orders/                        — замовлення магазину (з кабінету й без нього): ?shop, status (через кому),
                                               payment_status, payment_method, kind (order / quote), since, until,
                                               with_account, country, open (ще не відправлені), q, limit, offset
    GET /shop/orders/{номер}/                — замовлення: позиції, адреси, статус, оплата й онлайн-оплати, трекінг,
                                               документи (номер Minerva PO-… або номер сайту)
    GET /shop/orders/{номер}/documents/{файл}/ — PDF документа замовлення (лише з переліку documents)
    GET /shop/stats/                         — огляд за ?days (1 / 7 / 30 / 90 / 365 / 730): покупці, замовлення за
                                               статусами й оплатами, виручка у валюті Minerva, топ товарів і покупців,
                                               країни, кошики, пошук на сайті

Логіка — лише shop/customer_data.py (ним же — MCP agent/tools_shop.py). Сесія адмінки — лише читання, людині з
правом бачити акаунти покупців / замовлення (api/permissions.HasAPIKeyScope).
"""
from django.http import FileResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from shop import customer_data as data
from shop.models import Shop, ShopCustomer, ShopOrder

from .models import APIKey
from .views import _bound_shop


def _page(request, default=50):
    from agent.toolsets import clamp
    q = request.query_params
    return clamp(q.get("limit"), default, 1, data.LIMIT_MAX), clamp(q.get("offset"), 0, 0, 10 ** 6)


def _error(e: data.DataError):
    return Response({"error": e.code, "message": e.message}, status=e.status)


class _ShopView(APIView):
    resource_scope = "shop"
    http_method_names = ["get", "head", "options"]

    def only(self):
        return _bound_shop(self.request) if isinstance(self.request.auth, APIKey) else None

    def shop(self):
        return data.shop_ref(self.request.query_params.get("shop"), only=self.only())

    def handle_exception(self, exc):
        if isinstance(exc, data.DataError):
            return _error(exc)
        return super().handle_exception(exc)

    def paged(self, qs, row):
        limit, offset = _page(self.request)
        total = qs.count()
        nxt = None
        if offset + limit < total:       # наступна сторінка — та сама адреса з новим offset (порядок стабільний)
            params = self.request.query_params.copy()
            params["offset"], params["limit"] = str(offset + limit), str(limit)
            nxt = self.request.build_absolute_uri(self.request.path + "?" + params.urlencode())
        return Response({"count": total, "limit": limit, "offset": offset, "next": nxt,
                         "results": [row(x) for x in qs[offset:offset + limit]]})


ORDER_FILTERS = ("status", "payment_status", "payment_method", "kind", "since", "until", "with_account", "country",
                 "q", "group")


def _order_args(params) -> dict:
    out = {k: params.get(k) for k in ORDER_FILTERS if params.get(k) not in (None, "")}
    if params.get("open") not in (None, ""):
        out["open_only"] = params.get("open")
    return out


class ShopsView(_ShopView):
    """Магазини: код (джерело замовлень), назва, валюта, акаунтів покупців, замовлень."""
    queryset = Shop.objects.none()

    def get(self, request):
        return Response({"results": data.shops(self.only())})


class ShopCustomersView(_ShopView):
    """Акаунти покупців магазину (кабінет на сайті) з фільтрами й лічильниками."""
    queryset = ShopCustomer.objects.none()

    def get(self, request):
        p = request.query_params
        qs = data.customers(self.shop(), q=p.get("q", ""), verified=p.get("verified"), active=p.get("active"),
                            has_orders=p.get("has_orders"), has_cart=p.get("has_cart"), country=p.get("country", ""),
                            since=p.get("since"), until=p.get("until"), order=p.get("order", "created"),
                            only=self.only())
        return self.paged(qs, data.customer_row)


class ShopCustomerView(_ShopView):
    """Акаунт покупця: профіль, адреси, Kundennummer, кошик, останні замовлення, сума покупок, що шукав."""
    queryset = ShopCustomer.objects.none()

    def get(self, request, ref):
        c = data.customer(ref, self.shop(), only=self.only())
        return Response(data.customer_detail(c))


class ShopCustomerOrdersView(_ShopView):
    """Замовлення одного акаунта покупця."""
    queryset = ShopOrder.objects.none()

    def get(self, request, ref):
        c = data.customer(ref, self.shop(), only=self.only())
        qs = data.orders(None, account=c, **_order_args(request.query_params))
        return self.paged(qs, data.order_row)


class ShopOrdersView(_ShopView):
    """Замовлення магазину: статус, оплата, суми, покупець і його акаунт, трекінг."""
    queryset = ShopOrder.objects.none()

    def get(self, request):
        qs = data.orders(self.shop(), only=self.only(), **_order_args(request.query_params))
        return self.paged(qs, data.order_row)


class ShopOrderView(_ShopView):
    """Замовлення магазину: позиції, адреси, статус, онлайн-оплати, відправлення, документи."""
    queryset = ShopOrder.objects.none()

    def get(self, request, number):
        o = data.order(number, self.shop(), only=self.only())
        return Response(data.order_detail(o))


class ShopOrderDocumentView(_ShopView):
    """PDF документа замовлення — лише з переліку documents (те, що покупець бачить у кабінеті; з «🔁 Версіями
    документів» — будь-яка версія з переліку картки)."""
    queryset = ShopOrder.objects.none()

    def get(self, request, number, name):
        from shop import bridge, doc_versions
        from shop.accounts import AccountError, document_file
        o = data.order(number, self.shop(), only=self.only())
        if doc_versions.enabled(bridge.shop_of(o)):
            try:
                path = doc_versions.file_by_name(o, str(name))
            except doc_versions.Unreadable:
                raise data.DataError(503, "documents_unreadable", "Теку документів замовлення не прочитано.")
            if path is None:
                raise data.DataError(404, "not_found", "Документ не знайдено.")
            return FileResponse(open(path, "rb"), as_attachment=True, filename=str(name),
                                content_type="application/pdf")
        info = data._info(o)
        if not info.pk:
            raise data.DataError(404, "not_found", "Документ не знайдено.")
        try:
            path = document_file(info, name)
        except AccountError as e:
            raise data.DataError(e.status, e.code, e.message)
        return FileResponse(open(path, "rb"), as_attachment=True, filename=path.name,
                            content_type="application/pdf")


class ShopOrderDocumentVersionView(_ShopView):
    """🔁 Незмінний PDF версії документа за ID (shop/doc_versions.py) — лише з «Версіями документів» магазину."""
    queryset = ShopOrder.objects.none()

    def get(self, request, number, version_id):
        from shop import bridge, doc_versions
        o = data.order(number, self.shop(), only=self.only())
        if not doc_versions.enabled(bridge.shop_of(o)):
            raise data.DataError(404, "disabled", "Версії документів у магазині вимкнено.")
        try:
            path, name = doc_versions.version_file(o, version_id)
        except doc_versions.DocError as e:
            raise data.DataError(e.status, e.code, e.message)
        except doc_versions.Unreadable:
            raise data.DataError(503, "documents_unreadable", "Теку документів замовлення не прочитано.")
        response = FileResponse(open(path, "rb"), as_attachment=True, filename=name, content_type="application/pdf")
        response["X-Content-SHA256"] = path.stem
        return response


class ShopStatsView(_ShopView):
    """Огляд магазину за період: покупці, замовлення, виручка, топ товарів і покупців, країни, пошук на сайті."""
    queryset = Shop.objects.none()

    def get(self, request):
        return Response(data.stats(self.shop(), request.query_params.get("days", 30), only=self.only()))

