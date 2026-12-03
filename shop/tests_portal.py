"""🏪 Портал магазину на сайті (/marketplace/): вхід співробітника з `portal: true` → portal_token, дані — лише з ключем
сайту й цим токеном (api/shop_portal.py, shop/portal.py), групи замовлень (shop/customer_data.GROUPS).

python manage.py test shop.tests_portal --settings=tabele.settings_test
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.core import signing
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import APIKey
from config.models import SystemSettings
from inventory.models import Product
from sales.models import SalesOrder, SalesOrderLine

from . import customer_data, portal
from .models import Shop, ShopCustomer, ShopListing, ShopOrder, ShopSiteEvent, ShopStaff

LOGIN = "/api/v1/shop/staff/login/"


class PortalTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.today = timezone.localdate()
        self.shop = Shop.objects.create(name="Web", slug="webshop", accounts_enabled=True)
        self.other = Shop.objects.create(name="Other", slug="other")
        self.key = APIKey.objects.create(name="site", shop=self.shop, scopes=["products:read", "orders:read"])
        self.other_key = APIKey.objects.create(name="site2", shop=self.other, scopes=["products:read"])
        self.boss = User.objects.create_superuser("slava", "s@x.y", "geheim-123")
        self.staff = ShopStaff.objects.create(shop=self.shop, user=self.boss, role=ShopStaff.ROLE_VIEWER)
        self.ant = Product.objects.create(sku="AN220213-01C", name="Antenna 2.4 GHz", sale_price=Decimal("12"))
        self.hidden = Product.objects.create(sku="FT220407", name="Filter", sale_price=Decimal("8"))
        ShopListing.objects.create(shop=self.shop, product=self.ant, is_visible=True)
        ShopListing.objects.create(shop=self.shop, product=self.hidden, is_visible=False, price=Decimal("9.5"))
        self.buyer = ShopCustomer.objects.create(shop=self.shop, email="einkauf@firma.de", company="Firma GmbH",
                                                 email_verified_at=timezone.now())
        self.new = self.order("PO-1", status="received", payment="pending", method="prepayment", account=self.buyer)
        self.work = self.order("PO-2", status="processing", payment="paid", method="stripe")
        self.sent = self.order("PO-3", status="shipped", payment="paid")
        self.done = self.order("PO-4", status="delivered", payment="unpaid", method="invoice")
        self.cancel = self.order("PO-5", status="cancelled", payment="unpaid")
        self.quote = self.order("Q-1", doc="QUOTE")
        self.order("OTH-1", source="other")

    def order(self, number, status="received", payment="", method="", doc="SALE", source="webshop", account=None):
        o = SalesOrder.objects.create(source=source, order_number=number, client="Firma GmbH", email="e@f.de",
                                      currency="EUR", total_price=Decimal("10"), status=status, document_type=doc,
                                      order_date=self.today - datetime.timedelta(days=1), payment_status=payment,
                                      payment_method=method, affects_stock=True)
        SalesOrderLine.objects.create(order=o, product=self.ant, sku_raw=self.ant.sku, qty=Decimal(1),
                                      unit_price=Decimal("10"), total_price=Decimal("10"), currency="EUR")
        if account is not None:
            ShopOrder.objects.create(order=o, shop=self.shop, customer=account)
        return o

    def site(self, key=None):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {(key or self.key).key}")
        return c

    def login(self, login="slava", password="geheim-123", portal_flag=True):
        return self.site().post(LOGIN, {"login": login, "password": password, "portal": portal_flag}, format="json")

    def token(self):
        r = self.login()
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["portal_token"]

    def get(self, path, token, key=None, **params):
        return self.site(key).get("/api/v1/shop/portal/" + path, params, HTTP_X_STAFF_TOKEN=token)

    def test_login_gives_token_only_for_portal(self):
        r = self.login()
        d = r.json()
        self.assertTrue(d["portal_token"])
        self.assertEqual((d["portal_hours"], d["rights"]["orders"]), (portal.TOKEN_HOURS, True))
        self.assertIn("orders.view", d["permissions"])
        self.assertNotIn("portal_token", self.login(portal_flag=False).json())        # вхід в /admin/ — як був
        self.assertEqual(ShopSiteEvent.objects.filter(action="portal_login").count(), 1)
        self.assertEqual(self.login(password="falsch").status_code, 401)
        outsider = User.objects.create_user("nina", "n@x.y", "geheim-123", is_staff=True)
        self.assertEqual(self.login(login="nina").status_code, 401)                    # немає доступу до сайту
        self.assertTrue(outsider.is_active)

    def test_summary_and_groups(self):
        t = self.token()
        d = self.get("", t).json()
        self.assertEqual(d["me"]["username"], "slava")
        counts = {g["key"]: g["count"] for g in d["groups"]}
        # неоплачене — в одній вкладці: PO-1 (Vorkasse, не відправлено) — лише «Чекають оплати», не «Нові»;
        # PO-4 (рахунок, доставлено) — «Оплата після відправки»; «unpaid» — усі разом (для API)
        self.assertEqual(counts, {"new": 0, "ready": 1, "to_ship": 2, "prepay": 1, "pay_later": 1, "unpaid": 2,
                                  "shipped": 1, "delivered": 1, "quotes": 1, "cancelled": 1, "all": 6})
        self.assertEqual(len(d["recent"]), 6)
        self.assertEqual(d["stats"]["orders"]["total"], 6)
        to_ship = self.get("orders/", t, group="to_ship").json()
        self.assertEqual(sorted(o["order_number"] for o in to_ship["results"]), ["PO-1", "PO-2"])
        ready = self.get("orders/", t, group="ready").json()                       # оплачене — відправляти
        self.assertEqual([o["order_number"] for o in ready["results"]], ["PO-2"])
        prepay = self.get("orders/", t, group="prepay").json()                     # Vorkasse ще не оплачено
        self.assertEqual([o["order_number"] for o in prepay["results"]], ["PO-1"])
        unpaid = self.get("orders/", t, group="unpaid").json()
        self.assertEqual(sorted(o["order_number"] for o in unpaid["results"]), ["PO-1", "PO-4"])
        self.assertEqual(self.get("orders/", t, group="nope").status_code, 400)
        self.order("PO-6", status="processing", payment="unpaid", method="invoice")
        ready = self.get("orders/", t, group="ready").json()
        self.assertEqual(sorted(o["order_number"] for o in ready["results"]), ["PO-2", "PO-6"])
        self.order("PO-7", status="received", payment="unpaid", method="invoice")      # рахунок — обробляють
        self.order("PO-8", status="received", payment="paid", method="prepayment")      # Vorkasse оплачено
        new = self.get("orders/", t, group="new").json()
        self.assertEqual(sorted(o["order_number"] for o in new["results"]), ["PO-7", "PO-8"])
        later = self.get("orders/", t, group="pay_later").json()
        self.assertEqual(sorted(o["order_number"] for o in later["results"]), ["PO-4", "PO-6", "PO-7"])
        d = self.get("orders/PO-1/", t).json()
        self.assertEqual((d["status"], d["account"]["email"]), ("received", "einkauf@firma.de"))

    def test_list_shows_what_was_ordered(self):
        """Рядок списку порталу — що замовили: артикул, назва, к-сть (і позиції запиту пропозиції)."""
        SalesOrderLine.objects.create(order=self.work, product=self.hidden, sku_raw="FT220407", qty=Decimal("2.500"),
                                      unit_price=Decimal("8"), total_price=Decimal("20"), currency="EUR")
        ShopOrder.objects.create(order=self.quote, shop=self.shop, requested=[{"sku": "XX-NEU-1", "qty": 50}])
        t = self.token()
        rows = {o["order_number"]: o for o in self.get("orders/", t, group="all").json()["results"]}
        self.assertEqual(rows["PO-2"]["products"], [{"sku": "AN220213-01C", "name": "Antenna 2.4 GHz", "qty": 1},
                                                    {"sku": "FT220407", "name": "Filter", "qty": "2.5"}])
        self.assertEqual(rows["PO-2"]["items"], 2)
        self.assertEqual([p["sku"] for p in rows["Q-1"]["products"]], ["AN220213-01C", "XX-NEU-1"])
        recent = {o["order_number"]: o for o in self.get("", t).json()["recent"]}
        self.assertEqual(len(recent["PO-2"]["products"]), 2)
        self.assertEqual(self.get("orders/OTH-1/", t).status_code, 404)              # інший магазин

    def test_customers_and_products(self):
        t = self.token()
        rows = self.get("customers/", t).json()["results"]
        self.assertEqual([r["email"] for r in rows], ["einkauf@firma.de"])
        card = self.get(f"customers/{self.buyer.pk}/", t).json()
        self.assertEqual(card["orders_list"][0]["order_number"], "PO-1")
        products = self.get("products/", t).json()
        self.assertEqual([(p["sku"], p["visible"], str(p["price"])) for p in products["results"]],
                         [("AN220213-01C", True, "12.0"), ("FT220407", False, "9.5")])
        self.assertEqual(self.get("products/", t, visible="0").json()["count"], 1)
        self.assertEqual(self.get("stats/", t, days=7).json()["period"]["days"], 7)

    def test_product_filters_and_facets(self):
        from inventory.models import ProductCategory
        from inventory.services.stock import create_movement
        t = self.token()
        ProductCategory.objects.create(slug="antenna", name="Антени")
        Product.objects.filter(pk=self.ant.pk).update(category="antenna", name="", name_export="Antenna 2.4 GHz SMA")
        nop = Product.objects.create(sku="AD100", name="Adapter")                   # без ціни — «за запитом»
        ShopListing.objects.create(shop=self.shop, product=nop, is_visible=True)
        create_movement(product=self.ant, tx_type="Incoming", qty=50)                # замовлення тест-кейсу теж тримають

        def skus(**params):
            return [r["sku"] for r in self.get("products/", t, **params).json()["results"]]

        d = self.get("products/", t).json()
        f = d["facets"]
        self.assertEqual((f["total"], f["visible"], f["hidden"], f["no_price"], f["in_stock"], f["out_of_stock"]),
                         (3, 2, 1, 1, 1, 2))
        self.assertIn({"slug": "antenna", "name": "Антени", "icon": "", "count": 1}, f["categories"])
        row = next(r for r in d["results"] if r["sku"] == "AN220213-01C")
        self.assertEqual((row["name_export"], row["category_name"]), ("Antenna 2.4 GHz SMA", "Антени"))
        self.assertEqual(skus(category="antenna"), ["AN220213-01C"])
        self.assertEqual(skus(q="sma"), ["AN220213-01C"])                               # і назва EN/DE
        self.assertEqual(skus(price="no"), ["AD100"])
        self.assertEqual(skus(stock="in"), ["AN220213-01C"])
        self.assertEqual(skus(stock="out"), ["AD100", "FT220407"])
        self.assertEqual(skus(sort="-price"), ["AN220213-01C", "FT220407", "AD100"])   # без ціни — у кінці
        self.assertEqual(skus(sort="price", visible="1"), ["AN220213-01C", "AD100"])
        self.assertEqual(skus(sort="-available")[0], "AN220213-01C")
        self.assertEqual(skus(sort="nonsense"), ["AD100", "AN220213-01C", "FT220407"])  # невідоме — за артикулом

    def test_token_rules(self):
        self.assertEqual(self.get("", "").status_code, 401)                           # без входу — ні
        self.assertEqual(self.get("", "kaputt").status_code, 401)
        t = self.token()
        self.assertEqual(self.get("", t, key=self.other_key).status_code, 401)       # токен іншого магазину
        foreign = APIKey.objects.create(name="crm", scopes=["orders:read", "shop:read"])
        self.assertEqual(self.get("", t, key=foreign).status_code, 403)             # ключ без магазину
        old = signing.dumps({"s": self.staff.pk, "h": self.shop.pk}, salt=portal.SALT, compress=True)
        with self.settings():
            self.assertEqual(self.get("", old).status_code, 200)
        ShopStaff.objects.filter(pk=self.staff.pk).update(is_active=False)
        self.assertEqual(self.get("", t).status_code, 403)                          # доступ знято — одразу
        browser = APIClient()
        browser.force_login(self.boss)
        self.assertEqual(browser.get("/api/v1/shop/portal/").status_code, 403)      # сесія адмінки — ні

    def test_expired_token(self):
        t = self.token()
        later = timezone.now() + datetime.timedelta(hours=portal.TOKEN_HOURS + 1)
        from unittest import mock
        with mock.patch("django.core.signing.time.time", return_value=later.timestamp()):
            r = self.get("", t)
        self.assertEqual((r.status_code, r.json()["code"]), (401, "expired"))

    def test_rights_follow_minerva_roles(self):
        clerk = User.objects.create_user("clerk", "c@x.y", "geheim-123", is_staff=True)
        clerk.profile.role = "readonly"
        clerk.profile.save()
        ShopStaff.objects.create(shop=self.shop, user=clerk, role=ShopStaff.ROLE_VIEWER)
        r = self.login(login="clerk")
        self.assertEqual(r.status_code, 200, r.content)
        t = r.json()["portal_token"]
        d = self.get("", t).json()
        self.assertFalse(d["me"]["rights"]["orders"])
        self.assertEqual(d["groups"], [])
        self.assertEqual(self.get("orders/", t).status_code, 403)
        self.assertEqual(self.get("customers/", t).status_code, 403)

    def test_group_filter_in_rest(self):
        c = self.site(APIKey.objects.create(name="crm", scopes=["shop:read"]))
        got = c.get("/api/v1/shop/orders/", {"shop": "webshop", "group": "shipped"}).json()
        self.assertEqual([o["order_number"] for o in got["results"]], ["PO-3"])
        self.assertEqual(customer_data.group_counts(customer_data.orders(self.shop))["quotes"], 1)
