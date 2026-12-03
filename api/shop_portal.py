"""🏪 Портал магазину на сайті (sevskiy.de/marketplace) — лише читання, від імені співробітника, що увійшов.

Кожен запит — ключ сайту (прив'язаний до магазину) + заголовок X-Staff-Token: `portal_token`, який Minerva видала при
вході співробітника (`POST shop/staff/login/` з `portal: true`, shop/portal.py). Без нього — 401, ключ сам по собі
цих даних не відкриває. Що видно — за правами людини в Minerva (замовлення й суми, покупці, товари).

    GET shop/portal/                                   — хто, вкладки замовлень з лічильниками, останні, огляд 30 днів
    GET shop/portal/orders/                            — ?group (new / to_ship / unpaid / shipped / delivered / quotes /
                                                         cancelled / all), q, since, until, payment_method, country,
                                                         with_account, limit ≤ 200, offset
    GET shop/portal/orders/{номер}/                    — замовлення повністю
    GET shop/portal/orders/{номер}/documents/{файл}/   — PDF документа замовлення
    GET shop/portal/customers/                         — покупці з акаунтом (q, verified, has_orders, has_cart, order…)
    GET shop/portal/customers/{id}/                    — картка покупця
    GET shop/portal/products/                          — позиції магазину (і сховані): ?q, visible
    GET shop/portal/stats/                             — огляд за ?days (1 / 7 / 30 / 90 / 365 / 730)

Логіка даних — shop/customer_data.py (те саме, що /shop/customers/, /shop/orders/ і MCP).
"""
from django.http import FileResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from shop import customer_data as data
from shop import portal

from .models import APIKey
from .views import _bound_shop

ORDER_FILTERS = ("group", "q", "since", "until", "payment_method", "country", "with_account", "status")


def _page(request, default=50):
    from agent.toolsets import clamp
    q = request.query_params
    return clamp(q.get("limit"), default, 1, data.LIMIT_MAX), clamp(q.get("offset"), 0, 0, 10 ** 6)


class _Portal(APIView):
    """Ключ сайту + токен співробітника; self.shop, self.staff, self.rights."""
    http_method_names = ["get", "head", "options"]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        shop = _bound_shop(request) if isinstance(request.auth, APIKey) else None
        if shop is None:
            raise portal.PortalError(403, "no_shop", "Лише для ключа сайту, прив'язаного до магазину.")
        self.shop = shop
        self.staff = portal.staff_for(shop, request.META.get("HTTP_X_STAFF_TOKEN", ""))
        self.rights = portal.rights(self.staff)

    def handle_exception(self, exc):
        if isinstance(exc, (portal.PortalError, data.DataError)):
            return Response({"ok": False, "code": exc.code, "message": exc.message}, status=exc.status)
        return super().handle_exception(exc)

    def need(self, what):
        if not self.rights.get(what):
            raise portal.PortalError(403, "forbidden", "У Minerva немає права це бачити.")

    def paged(self, qs, row):
        limit, offset = _page(self.request)
        total = qs.count()
        return Response({"count": total, "limit": limit, "offset": offset,
                         "results": [row(x) for x in qs[offset:offset + limit]]})


class PortalSummaryView(_Portal):
    """Перша сторінка порталу: хто увійшов і що бачить, вкладки замовлень з лічильниками, останні замовлення, огляд."""

    def get(self, request):
        return Response(portal.summary(self.shop, self.staff))


class PortalOrdersView(_Portal):
    """Замовлення магазину за вкладкою (group) і фільтрами."""

    def get(self, request):
        self.need("orders")
        p = request.query_params
        args = {k: p.get(k) for k in ORDER_FILTERS if p.get(k) not in (None, "")}
        return self.paged(data.orders(self.shop, **args), data.order_row)


class PortalOrderView(_Portal):
    """Замовлення: позиції, адреси, статус і дати, оплати, відправлення, документи."""

    def get(self, request, number):
        self.need("orders")
        return Response(data.order_detail(data.order(number, self.shop)))


class PortalOrderDocumentView(_Portal):
    """PDF документа замовлення — лише з переліку documents."""

    def get(self, request, number, name):
        from shop.accounts import AccountError, document_file
        self.need("orders")
        info = data._info(data.order(number, self.shop))
        if not info.pk:
            raise data.DataError(404, "not_found", "Документ не знайдено.")
        try:
            path = document_file(info, name)
        except AccountError as e:
            raise data.DataError(e.status, e.code, e.message)
        return FileResponse(open(path, "rb"), as_attachment=True, filename=path.name, content_type="application/pdf")


class PortalCustomersView(_Portal):
    """Покупці магазину з акаунтом (кабінет на сайті)."""

    def get(self, request):
        self.need("customers")
        p = request.query_params
        qs = data.customers(self.shop, q=p.get("q", ""), verified=p.get("verified"), active=p.get("active"),
                            has_orders=p.get("has_orders"), has_cart=p.get("has_cart"), country=p.get("country", ""),
                            since=p.get("since"), until=p.get("until"), order=p.get("order", "created"))
        return self.paged(qs, data.customer_row)


class PortalCustomerView(_Portal):
    """Картка покупця: профіль, адреси, кошик, замовлення (суми — з правом на продажі), що шукав."""

    def get(self, request, ref):
        self.need("customers")
        c = data.customer(ref, self.shop)
        return Response(data.customer_detail(c, money=self.rights["orders"]))


class PortalProductsView(_Portal):
    """Позиції магазину (асортимент, і сховані): ціна нетто, доступно на складі, видимість."""

    def get(self, request):
        self.need("products")
        p = request.query_params
        limit, offset = _page(request)
        qs = data.listings(self.shop, q=p.get("q", ""), visible=p.get("visible"))
        total = qs.count()
        return Response({"count": total, "limit": limit, "offset": offset,
                         "results": data.listing_rows(qs[offset:offset + limit], self.shop)})


class PortalStatsView(_Portal):
    """Огляд магазину за період (імена покупців і суми — лише з правами)."""

    def get(self, request):
        if not (self.rights["orders"] or self.rights["customers"]):
            raise portal.PortalError(403, "forbidden", "У Minerva немає права це бачити.")
        return Response(data.stats(self.shop, request.query_params.get("days", 30),
                                   people=self.rights["customers"], money=self.rights["orders"]))
