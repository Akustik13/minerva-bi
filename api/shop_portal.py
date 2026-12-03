"""🏪 Портал магазину на сайті (sevskiy.de/marketplace) — від імені співробітника, що увійшов.

Кожен запит — ключ сайту (прив'язаний до магазину) + заголовок X-Staff-Token: `portal_token`, який Minerva видала при
вході співробітника (`POST shop/staff/login/` з `portal: true`, shop/portal.py). Без нього — 401, ключ сам по собі
цих даних не відкриває. Що видно — за правами людини в Minerva (замовлення й суми, покупці, товари).

    GET shop/portal/                                   — хто, вкладки замовлень з лічильниками, останні, огляд 30 днів
    GET shop/portal/orders/                            — ?group (new / ready / to_ship / prepay / pay_later /
                                                         unpaid / shipped / delivered / quotes / cancelled / all;
                                                         ready — оплачені й рахунок / Nachnahme, prepay — чекають
                                                         передоплати (не в new), pay_later — решта неоплачених,
                                                         unpaid — усі неоплачені), q,
                                                         since, until, payment_method, country,
                                                         with_account, limit ≤ 200, offset
    GET shop/portal/orders/{номер}/                    — замовлення повністю
    GET shop/portal/orders/{номер}/documents/{файл}/   — PDF документа замовлення
    GET shop/portal/customers/                         — покупці з акаунтом (q, verified, has_orders, has_cart, order…)
    GET shop/portal/customers/{id}/                    — картка покупця
    GET shop/portal/products/                          — позиції магазину (і сховані): ?q, visible, category, stock
                                                         (in / out / incoming), price (yes / no), lifecycle, sort
                                                         (sku / name / price / -price / available / -available /
                                                         new) → + facets (лічильники фільтрів)
    GET shop/portal/stats/                             — огляд за ?days (1 / 7 / 30 / 90 / 365 / 730)

Крок 2 — 📥 прийом замовлень (shop/intake.py; дозволено — за роллю orders.edit, правом змінювати замовлення в
Minerva й налаштуваннями магазину):
    POST shop/portal/orders/{номер}/{accept|reject|ship|paid|note}/ — {expect, ship_by | reason | carrier, tracking,
                                                         notify | text} → {ok, message, order}
    GET|POST shop/portal/intake/                       — хто приймає / кому передає (зміна — settings.edit +
                                                         shop.change_shop)
    ?group=overdue у orders/ — нові, що чекають прийняття довше «Прийняти протягом, год».

Крок 3 — ⬆️ публікація товарів (shop/portal_products.py; пропонує роль із products.edit, публікує — products.publish,
запис — з правами людини в Minerva):
    GET  shop/portal/publish/                          — пропозиції: ?status (open / draft / pending / published /
                                                         rejected / withdrawn / all), mine, q, limit, offset
    POST shop/portal/publish/                          — {id?, sku, values, note, action draft | submit}
    GET  shop/portal/publish/form/                     — ?sku — що зараз у Minerva (зміна / у магазин) або порожньо
    GET  shop/portal/publish/{id}/                     — пропозиція: diff «було → пропонують, зараз», дії
    POST shop/portal/publish/{id}/{submit|withdraw|approve|reject}/ — {force | reason}
    GET|POST shop/portal/publish/settings/             — режим (review / direct) і кому повідомляти

Логіка даних — shop/customer_data.py (те саме, що /shop/customers/, /shop/orders/ і MCP).
"""
from django.http import FileResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from shop import customer_data as data
from shop import intake, portal
from shop import portal_products as pp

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
    shop_key_only = True          # api/key_insight: інший ключ — 403 «Лише для ключа сайту, прив'язаного до магазину»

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

    def row(self, o):
        r = data.order_row(o)
        r["waiting"] = intake.waiting(o, self.shop)
        r["products"] = data.order_items(o)          # що замовили (список порталу; к-сть усіх — `items`)
        return r

    def detail(self, o):
        d = data.order_detail(o)
        d["waiting"] = intake.waiting(o, self.shop)
        d["internal_note"] = o.internal_note
        d["actions"] = intake.actions(self.staff, self.shop, o)
        d["history"] = intake.history(o)
        d["carriers"] = intake.CARRIERS
        d["ship_mail"] = self.shop.intake_ship_mail
        return d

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
        if args.get("group") == "overdue":
            args.pop("group")
            return self.paged(data.orders(self.shop, **args).filter(intake.overdue_q(self.shop)), self.row)
        return self.paged(data.orders(self.shop, **args), self.row)


class PortalOrderView(_Portal):
    """Замовлення: позиції, адреси, статус і дати, оплати, відправлення, документи."""

    def get(self, request, number):
        self.need("orders")
        return Response(self.detail(data.order(number, self.shop)))


class PortalOrderActionView(_Portal):
    """📥 Дія із замовленням (shop/intake.py): accept / reject / ship / paid / note → {ok, message, order}."""
    http_method_names = ["post", "options"]

    def post(self, request, number, do):
        self.need("orders")
        body = request.data if isinstance(request.data, dict) else {}
        out = intake.act(self.staff, self.shop, number, do, body)
        out["order"] = self.detail(data.order(number, self.shop))
        return Response(out)


class PortalIntakeView(_Portal):
    """📥 Хто приймає нові замовлення, хто відправляє, кому повідомляти (GET — бачить кожен з доступом до порталу)."""
    http_method_names = ["get", "post", "options"]

    def get(self, request):
        return Response(intake.settings_of(self.shop, self.staff))

    def post(self, request):
        body = request.data if isinstance(request.data, dict) else {}
        changed = intake.save_settings(self.shop, self.staff, body)
        self.shop.refresh_from_db()
        out = intake.settings_of(self.shop, self.staff)
        out.update(ok=True, changed=changed, message="Збережено." if changed else "Без змін.")
        return Response(out)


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
        limit, offset = _page(request)
        return Response(data.listing_page(self.shop, request.query_params, limit, offset))


class _Publish(_Portal):
    """⬆️ Публікація товарів: помилки з переліком полів (`fields`)."""

    def handle_exception(self, exc):
        if isinstance(exc, pp.PublishError):
            return Response({"ok": False, "code": exc.code, "message": exc.message, "fields": exc.fields},
                            status=exc.status)
        return super().handle_exception(exc)

    def need_see(self):
        if not pp.can_see(self.staff):
            raise portal.PortalError(403, "forbidden", "У Minerva немає права бачити асортимент магазину.")

    def body(self):
        return self.request.data if isinstance(self.request.data, dict) else {}


class PortalPublishView(_Publish):
    """⬆️ Пропозиції товарів магазину (GET) і нова / змінена пропозиція (POST)."""
    http_method_names = ["get", "post", "options"]

    def get(self, request):
        self.need_see()
        qs, counts = pp.requests_for(self.shop, self.staff, request.query_params)
        limit, offset = _page(request)
        out = pp.overview(self.shop, self.staff)
        out.update(counts=counts, count=qs.count(), limit=limit, offset=offset,
                   results=[pp.row(r) for r in qs[offset:offset + limit]])
        return Response(out)

    def post(self, request):
        self.need_see()
        req, message = pp.save(self.staff, self.shop, self.body())
        return Response({"ok": True, "message": message, "request": pp.detail(pp.get(self.shop, req.pk), self.staff)})


class PortalPublishFormView(_Publish):
    """Що показати у формі: товар за артикулом (зараз у Minerva) або порожньо для нового; категорії, поля."""

    def get(self, request):
        self.need_see()
        return Response(pp.form(self.shop, self.staff, request.query_params.get("sku", "")))


class PortalPublishItemView(_Publish):
    """Пропозиція: що змінюють (було → пропонують, зараз у Minerva), коментарі, рішення, доступні дії."""

    def get(self, request, pk):
        self.need_see()
        return Response(pp.detail(pp.get(self.shop, pk), self.staff))


class PortalPublishActionView(_Publish):
    """Дія з пропозицією: submit / withdraw / approve ({force}) / reject ({reason})."""
    http_method_names = ["post", "options"]

    def post(self, request, pk, do):
        self.need_see()
        message = pp.act(self.staff, self.shop, pk, do, self.body())
        return Response({"ok": True, "message": message, "request": pp.detail(pp.get(self.shop, pk), self.staff)})


class PortalPublishSettingsView(_Publish):
    """Публікація з порталу: перевірка чи одразу, кому повідомляти (GET — кожен з доступом до порталу)."""
    http_method_names = ["get", "post", "options"]

    def get(self, request):
        return Response(pp.settings_of(self.shop, self.staff))

    def post(self, request):
        changed = pp.save_settings(self.shop, self.staff, self.body())
        self.shop.refresh_from_db()
        out = pp.settings_of(self.shop, self.staff)
        out.update(ok=True, changed=changed, message="Збережено." if changed else "Без змін.")
        return Response(out)


class PortalStatsView(_Portal):
    """Огляд магазину за період (імена покупців і суми — лише з правами)."""

    def get(self, request):
        if not (self.rights["orders"] or self.rights["customers"]):
            raise portal.PortalError(403, "forbidden", "У Minerva немає права це бачити.")
        return Response(data.stats(self.shop, request.query_params.get("days", 30),
                                   people=self.rights["customers"], money=self.rights["orders"]))
