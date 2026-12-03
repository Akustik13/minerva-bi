"""👥 Покупці, замовлення й статистика магазину через REST (`/shop/customers/`, `/shop/orders/`, `/shop/stats/`, право
shop:read — api/shop_data.py) і MCP (agent/tools_shop.py); логіка — shop/customer_data.py.

python manage.py test shop.tests_customer_data --settings=tabele.settings_test
"""
import datetime
import shutil
import tempfile
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from agent import tools, toolsets
from agent.models import AgentTask
from api.models import APIKey
from config.models import SystemSettings
from inventory.models import Product
from sales.models import SalesOrder, SalesOrderLine

from . import accounts, customer_data, search_assist
from .models import Shop, ShopCustomer, ShopOrder, ShopPayment


class _Data(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        over = override_settings(MEDIA_ROOT=self.media)
        over.enable()
        self.addCleanup(over.disable)
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.today = timezone.localdate()
        self.web = Shop.objects.create(name="Web", slug="webshop", accounts_enabled=True)
        self.other = Shop.objects.create(name="Other", slug="other")
        self.ant = Product.objects.create(sku="AN220213-01C", name="Antenna 2.4 GHz")
        self.buyer = ShopCustomer.objects.create(
            shop=self.web, email="einkauf@firma.de", company="Firma GmbH", name="Anna", phone="+49 1",
            country="DE", city="Berlin", street="Hauptstr. 1", zip="10115", password="pbkdf2_sha256$x$y$z",
            email_verified_at=timezone.now(), is_active=True, cart={"AN220213-01C": 3, "NOPE-1": 1})
        self.raw, _s = accounts.start_session(self.buyer)
        self.lazy = ShopCustomer.objects.create(shop=self.web, email="neu@kunde.at", country="AT")
        self.foreign = ShopCustomer.objects.create(shop=self.other, email="x@other.com",
                                                   email_verified_at=timezone.now())
        self.o1 = self.order("PO-31728-001", self.web, Decimal("100"), days_ago=2, account=self.buyer,
                             status="processing", payment="paid", method="stripe", site_ref="WS-1001")
        self.o2 = self.order("PO-31728-002", self.web, Decimal("40"), days_ago=10, account=self.buyer,
                             status="shipped", tracking="1ZTEST")
        self.guest = self.order("PO-0099", self.web, Decimal("25"), days_ago=1, email="gast@mail.de")
        self.quote = self.order("Q-77", self.web, Decimal("0"), days_ago=1, doc="QUOTE", account=self.buyer)
        self.cancel = self.order("PO-C", self.web, Decimal("999"), days_ago=1, status="cancelled")
        self.alien = self.order("OTH-1", self.other, Decimal("70"), days_ago=1)
        self.manual = self.order("DK-1", None, Decimal("10"), days_ago=1, source="digikey")
        ShopPayment.objects.create(order=self.o1, shop=self.web, session_id="cs_test_1", amount=Decimal("119"),
                                   status=ShopPayment.PAID, client_secret="cs_secret_xyz",
                                   url="https://checkout.stripe.com/secret")
        search_assist.record(self.web, "antenne 868", 3, customer=self.buyer)

    def order(self, number, shop, total, days_ago=0, account=None, status="received", payment="", method="",
              site_ref="", tracking="", doc="SALE", email="einkauf@firma.de", source=None):
        o = SalesOrder.objects.create(
            source=source or shop.slug, order_number=number, client="Firma GmbH", contact_name="Anna", email=email,
            addr_country="DE", currency="EUR", total_price=total, status=status, document_type=doc,
            order_date=self.today - datetime.timedelta(days=days_ago), payment_status=payment, payment_method=method,
            tracking_number=tracking, affects_stock=True)
        SalesOrderLine.objects.create(order=o, product=self.ant, sku_raw=self.ant.sku, qty=Decimal(2),
                                      unit_price=total / 2, total_price=total, currency="EUR")
        if shop is not None and (account is not None or site_ref):
            ShopOrder.objects.create(order=o, shop=shop, customer=account, site_ref=site_ref,
                                     vat_rate=Decimal("19") if number == "PO-31728-001" else None)
        return o

    def key(self, scopes=("shop:read",), **kw):
        k = APIKey.objects.create(name="crm", scopes=list(scopes), **kw)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {k.key}")
        return c


class RestTests(_Data):
    def test_needs_scope(self):
        r = self.key(scopes=["orders:read", "customers:read"]).get("/api/v1/shop/customers/")
        self.assertEqual(r.status_code, 403)
        self.assertIn("shop:read", r.json()["detail"])
        self.assertIn(self.key().post("/api/v1/shop/customers/", {}).status_code, (403, 405))   # лише читання

    def test_customers_list_and_filters(self):
        c = self.key()
        data = c.get("/api/v1/shop/customers/").json()
        self.assertEqual(data["count"], 3)
        row = next(x for x in data["results"] if x["email"] == "einkauf@firma.de")
        self.assertEqual((row["orders"], row["cart_items"], row["searches"], row["verified"], row["shop"]),
                         (3, 2, 1, True, "webshop"))
        self.assertNotIn("password", row)
        got = c.get("/api/v1/shop/customers/", {"shop": "webshop", "verified": "0"}).json()
        self.assertEqual([x["email"] for x in got["results"]], ["neu@kunde.at"])
        got = c.get("/api/v1/shop/customers/", {"q": "firma berlin", "has_orders": "1"}).json()
        self.assertEqual([x["id"] for x in got["results"]], [self.buyer.pk])
        got = c.get("/api/v1/shop/customers/", {"limit": 1, "offset": 1, "order": "email"}).json()
        self.assertEqual((got["count"], len(got["results"])), (3, 1))
        self.assertEqual(c.get("/api/v1/shop/customers/", {"shop": "nope"}).status_code, 404)
        self.assertEqual(c.get("/api/v1/shop/customers/", {"since": "gestern"}).status_code, 400)

    def test_customer_card(self):
        c = self.key()
        d = c.get(f"/api/v1/shop/customers/{self.buyer.pk}/").json()
        self.assertEqual(d["address"]["city"], "Berlin")
        self.assertEqual([x["sku"] for x in d["cart"]], ["AN220213-01C", "NOPE-1"])
        self.assertFalse(d["cart"][1]["in_catalog"])
        self.assertEqual([o["order_number"] for o in d["orders_list"]], ["Q-77", "PO-31728-001", "PO-31728-002"])
        self.assertEqual(d["spent"]["amount"], 140)                        # продажі; запит QUOTE — ні
        self.assertEqual(d["searched"][0]["query"], "antenne 868")
        self.assertEqual(d["active_sessions"], 1)
        text = str(d)
        for secret in ("pbkdf2", self.raw, "cs_secret_xyz"):
            self.assertNotIn(secret, text)
        same = c.get("/api/v1/shop/customers/einkauf@firma.de/").json()
        self.assertEqual(same["id"], self.buyer.pk)
        orders = c.get(f"/api/v1/shop/customers/{self.buyer.pk}/orders/", {"kind": "order"}).json()
        self.assertEqual([o["order_number"] for o in orders["results"]], ["PO-31728-001", "PO-31728-002"])
        self.assertEqual(c.get("/api/v1/shop/customers/999999/").status_code, 404)

    def test_orders_list_detail_and_document(self):
        c = self.key()
        data = c.get("/api/v1/shop/orders/").json()
        numbers = [o["order_number"] for o in data["results"]]
        self.assertIn("OTH-1", numbers)                                         # усі магазини
        self.assertNotIn("DK-1", numbers)                                       # не магазин
        got = c.get("/api/v1/shop/orders/", {"shop": "webshop", "status": "processing,shipped"}).json()
        self.assertEqual([o["order_number"] for o in got["results"]], ["PO-31728-001", "PO-31728-002"])
        got = c.get("/api/v1/shop/orders/", {"shop": "webshop", "with_account": "0"}).json()
        self.assertEqual(sorted(o["order_number"] for o in got["results"]), ["PO-0099", "PO-C"])
        got = c.get("/api/v1/shop/orders/", {"q": "1ztest"}).json()
        self.assertEqual([o["order_number"] for o in got["results"]], ["PO-31728-002"])
        got = c.get("/api/v1/shop/orders/", {"payment_status": "paid"}).json()
        self.assertEqual(got["results"][0]["account"]["id"], self.buyer.pk)
        d = c.get("/api/v1/shop/orders/WS-1001/").json()                       # номер сайту
        self.assertEqual(d["order_number"], "PO-31728-001")
        self.assertEqual((d["status"], d["payment_status"], d["net"], d["gross"]),
                         ("processing", "paid", 100, 119))
        self.assertEqual(d["payments"][0]["status"], "paid")
        self.assertNotIn("cs_secret_xyz", str(d))
        self.assertNotIn("checkout.stripe.com", str(d))
        self.assertEqual(d["lines"][0]["sku"], "AN220213-01C")
        self.assertEqual(c.get("/api/v1/shop/orders/PO-0099/").json()["account"], None)
        self.assertEqual(c.get("/api/v1/shop/orders/DK-1/").status_code, 404)
        folder = Path(self.media) / "orders" / "webshop" / "PO-31728-001"
        folder.mkdir(parents=True)
        (folder / "Auftragsbestaetigung_PO-31728-001.pdf").write_bytes(b"%PDF-1.4 test")
        (folder / "intern.pdf").write_bytes(b"%PDF-1.4 intern")
        d = c.get("/api/v1/shop/orders/PO-31728-001/").json()
        self.assertEqual([x["name"] for x in d["documents"]], ["Auftragsbestaetigung_PO-31728-001.pdf"])
        r = c.get("/api/v1/shop/orders/PO-31728-001/documents/Auftragsbestaetigung_PO-31728-001.pdf/")
        self.assertEqual((r.status_code, b"".join(r.streaming_content)), (200, b"%PDF-1.4 test"))
        self.assertEqual(c.get("/api/v1/shop/orders/PO-31728-001/documents/intern.pdf/").status_code, 404)

    def test_stats(self):
        s = self.key().get("/api/v1/shop/stats/", {"shop": "webshop", "days": 30}).json()
        self.assertEqual(s["customers"]["total"], 2)
        self.assertEqual(s["orders"]["total"], 5)
        self.assertEqual(s["orders"]["quotes"], 1)
        self.assertEqual(s["orders"]["by_status"]["cancelled"], 1)
        self.assertEqual(s["revenue"]["amount"], 165)                   # 100 + 40 + 25; скасоване й запит — ні
        self.assertEqual(s["top_products"][0]["sku"], "AN220213-01C")
        self.assertEqual(s["top_customers"][0]["id"], self.buyer.pk)
        self.assertEqual(s["searches"]["total"], 1)
        week = self.key().get("/api/v1/shop/stats/", {"shop": "webshop", "days": 7}).json()
        self.assertEqual(week["orders"]["total"], 4)                         # PO-31728-002 — 10 днів тому
        every = self.key().get("/api/v1/shop/stats/").json()
        self.assertEqual(every["shop"], None)
        self.assertEqual(every["orders"]["total"], 6)

    def test_site_key_sees_only_its_shop(self):
        c = self.key(shop=self.other)
        self.assertEqual([x["email"] for x in c.get("/api/v1/shop/customers/").json()["results"]], ["x@other.com"])
        self.assertEqual(c.get("/api/v1/shop/customers/", {"shop": "webshop"}).status_code, 404)
        self.assertEqual(c.get(f"/api/v1/shop/customers/{self.buyer.pk}/").status_code, 404)
        self.assertEqual([o["order_number"] for o in c.get("/api/v1/shop/orders/").json()["results"]], ["OTH-1"])
        self.assertEqual(c.get("/api/v1/shop/orders/PO-31728-001/").status_code, 404)
        self.assertEqual([s["shop"] for s in c.get("/api/v1/shop/shops/").json()["results"]], ["other"])
        self.assertEqual(c.get("/api/v1/shop/stats/").json()["shop"], "other")

    def test_shops(self):
        rows = {s["shop"]: s for s in self.key().get("/api/v1/shop/shops/").json()["results"]}
        self.assertEqual((rows["webshop"]["accounts"], rows["webshop"]["orders"]), (2, 5))

    def test_session_read_only_by_role(self):
        admin = User.objects.create_superuser("slava", "s@x.y", "p")
        self.client.force_login(admin)
        self.assertEqual(self.client.get("/api/v1/shop/customers/").status_code, 200)
        clerk = User.objects.create_user("clerk", "c@x.y", "p", is_staff=True)
        clerk.profile.role = "readonly"
        clerk.profile.save()
        self.client.force_login(clerk)
        self.assertEqual(self.client.get("/api/v1/shop/customers/").status_code, 403)


class McpToolTests(_Data):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_superuser("slava", "s@x.y", "p")

    def ctx(self, user=None):
        return tools.Context(AgentTask.objects.create(owner=user or self.user, title="t", instruction="t"))

    def call(self, name, ctx=None, **args):
        out, err = tools.run(ctx or self.ctx(), name, args)
        self.assertFalse(err, out)
        return out

    def test_tools_by_role(self):
        names = {t["name"] for t in toolsets.tools_for(self.user)}
        self.assertTrue({"find_shop_customers", "get_shop_customer", "find_shop_orders", "get_shop_order",
                         "shop_overview"} <= names)
        clerk = User.objects.create_user("clerk", "c@x.y", "p", is_staff=True)
        clerk.profile.role = "readonly"
        clerk.profile.save()
        clerk = User.objects.get(pk=clerk.pk)
        self.assertFalse({"find_shop_customers", "find_shop_orders"} & {t["name"] for t in toolsets.tools_for(clerk)})
        out, err = tools.run(self.ctx(clerk), "find_shop_customers", {})
        self.assertTrue(err, out)

    def test_customers_and_orders(self):
        out = self.call("find_shop_customers", shop="webshop", has_orders=True)
        self.assertIn("einkauf@firma.de", out)
        self.assertNotIn("neu@kunde.at", out)
        self.assertIn("<<<ПОКУПЦІ", out)
        card = self.call("get_shop_customer", customer="einkauf@firma.de")
        for text in ("Berlin", "PO-31728-001", "«antenne 868»", "AN220213-01C × 3", "Купив загалом: 140.00 EUR"):
            self.assertIn(text, card)
        self.assertNotIn("pbkdf2", card)
        orders = self.call("find_shop_orders", shop="webshop", payment_status="paid")
        self.assertIn("PO-31728-001 (сайт WS-1001)", orders)
        mine = self.call("find_shop_orders", customer=str(self.buyer.pk), kind="quote")
        self.assertIn("Q-77", mine)
        self.assertNotIn("PO-31728-002", mine)
        detail = self.call("get_shop_order", number="PO-31728-002")
        self.assertIn("1ZTEST", detail)
        self.assertIn("Відправлено", detail)
        out, err = tools.run(self.ctx(), "get_shop_order", {"number": "DK-1"})
        self.assertTrue(err)
        self.assertIn("немає", out)

    def test_overview(self):
        out = self.call("shop_overview", days=30)
        self.assertIn("webshop «Web»", out)
        self.assertIn("Виручка", out)
        one = self.call("shop_overview", shop="webshop", days=7)
        self.assertIn("Покупці з акаунтом: усього 2", one)
        self.assertIn("«antenne 868»", one)

    def test_rest_agent_tool(self):
        key = APIKey.objects.create(name="agent", scopes=["agent:read"], agent_user=self.user)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {key.key}")
        r = c.post("/api/v1/agent/tools/find_shop_orders/", {"shop": "webshop", "status": "shipped"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("PO-31728-002", str(r.json()))


class ServiceTests(_Data):
    def test_money_hidden(self):
        row = customer_data.order_row(self.o1, money=False)
        self.assertNotIn("net", row)
        s = customer_data.stats(self.web, 30, people=False, money=False)
        self.assertNotIn("revenue", s)
        self.assertNotIn("top_customers", s)
