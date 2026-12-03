"""⬆️ Публікація товарів з порталу магазину (/marketplace/, крок 3): пропозиція нового товару / зміни, перевірка,
«✓ Опублікувати» з правами людини, «змінили після подання», чернетки, відкликати / відхилити, режим «одразу»,
повідомлення, сторінка Minerva «⬆️ Товари з порталу» (shop/portal_products.py, api/shop_portal.py,
shop/admin_portal_products.py).

python manage.py test shop.tests_portal_products --settings=tabele.settings_test
"""
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api.models import APIKey
from config.models import SystemSettings
from core.models import AuditLog
from inventory.models import Product, ProductCategory

from . import intake
from .models import Shop, ShopListing, ShopPriceTier, ShopProductRequest as R, ShopStaff

LOGIN = "/api/v1/shop/staff/login/"
PORTAL = "/api/v1/shop/portal/"


class PortalProductsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        intake.BACKGROUND = False
        self.addCleanup(setattr, intake, "BACKGROUND", True)
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.shop = Shop.objects.create(name="Web", slug="webshop", url="https://www.example.com")
        self.key = APIKey.objects.create(name="site", shop=self.shop, scopes=["products:read", "orders:read"])
        self.boss = User.objects.create_superuser("slava", "s@x.y", "geheim-123", first_name="Slava")
        self.mgr = User.objects.create_superuser("nina", "n@x.y", "geheim-123", first_name="Nina")
        self.view = User.objects.create_superuser("olga", "o@x.y", "geheim-123")
        ShopStaff.objects.create(shop=self.shop, user=self.boss, role=ShopStaff.ROLE_ADMIN)
        ShopStaff.objects.create(shop=self.shop, user=self.mgr, role=ShopStaff.ROLE_MANAGER)
        ShopStaff.objects.create(shop=self.shop, user=self.view, role=ShopStaff.ROLE_VIEWER)
        ProductCategory.objects.create(slug="antenna", name="Антени")
        self.ant = Product.objects.create(sku="AN220213-01C", name="Antenna", category="antenna",
                                          tech_attributes={"Gain": "2 dBi", "rohsStatus": "compliant"})
        self.listing = ShopListing.objects.create(shop=self.shop, product=self.ant, is_visible=True,
                                                  price=Decimal("12"))
        self.sent = []
        patcher = mock.patch("agent.notify.deliver", side_effect=lambda user, m, link: self.sent.append(
            (user.username, m["head"])) or "ok")
        patcher.start()
        self.addCleanup(patcher.stop)

    def site(self):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {self.key.key}")
        return c

    def token(self, login="nina"):
        r = self.site().post(LOGIN, {"login": login, "password": "geheim-123", "portal": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["portal_token"]

    def post(self, path, body, login="nina"):
        with self.captureOnCommitCallbacks(execute=True):
            return self.site().post(PORTAL + path, body, format="json", HTTP_X_STAFF_TOKEN=self.token(login))

    def get(self, path, login="nina", **params):
        return self.site().get(PORTAL + path, params, HTTP_X_STAFF_TOKEN=self.token(login))

    def new_product(self, login="nina", action="submit", **values):
        body = {"sku": "FT220407", "action": action, "note": "Neuer Filter",
                "values": dict({"name": "Filter 2.4 GHz", "name_export": "Bandpass filter 2.4 GHz", "category": "antenna",
                                "params": [{"name": "Frequency", "value": "2.4 GHz"}], "price": "8,50",
                                "tiers": [{"qty": 100, "price": "7.9"}, {"qty": 10, "price": "8.2"}],
                                "min_qty": "10", "visible": False, "hs_code": "8548 00 90"}, **values)}
        return self.post("publish/", body, login)

    # ── новий товар: пропозиція → перевірка → опубліковано ──

    def test_new_product_review_and_publish(self):
        r = self.new_product()
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["request"]
        self.assertEqual((d["kind"], d["status"]), ("new", "pending"))
        self.assertEqual(d["actions"]["approve"]["ok"], False)                    # менеджер не публікує
        self.assertIn(("slava", "⬆️ Товар на перевірку: FT220407"), self.sent)  # адміністратору сайту
        self.assertFalse(Product.objects.filter(sku="FT220407").exists())       # поки — нічого в Minerva
        self.assertEqual(self.get("", "slava").json()["publish"]["pending"], 1)
        item = self.get(f"publish/{d['id']}/", "slava").json()
        self.assertTrue(item["actions"]["approve"]["ok"])
        self.assertIn({"field": "tiers", "label": "Ступені цін", "kind": "tiers", "before": [],
                       "after": [[10, "8.2"], [100, "7.9"]], "now": [], "stale": False}, item["diff"])
        self.sent.clear()
        r = self.post(f"publish/{d['id']}/approve/", {}, "slava")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["request"]["status"], "published")
        p = Product.objects.get(sku="FT220407")
        self.assertEqual((p.name, p.category, p.hs_code, p.tech_attributes), ("Filter 2.4 GHz", "antenna", "85480090",
                                                                             {"Frequency": "2.4 GHz"}))
        l = ShopListing.objects.get(shop=self.shop, product=p)
        self.assertEqual((l.is_visible, l.price, l.min_qty, l.price_source), (False, Decimal("8.5"), 10, "manual"))
        self.assertEqual(list(l.tiers.values_list("min_qty", "unit_price")), [(10, Decimal("8.2")), (100, Decimal("7.9"))])
        self.assertTrue(AuditLog.objects.filter(action="create", object_id=str(p.pk)).exists())
        self.assertIn(("nina", "✅ Опубліковано: FT220407"), self.sent)            # автору
        req = R.objects.get(pk=d["id"])
        self.assertEqual((req.decided_by, req.decided_in, req.product), (self.boss, "portal", p))

    def test_viewer_and_validation(self):
        self.assertEqual(self.new_product(login="olga").status_code, 403)       # роль «Перегляд»
        r = self.new_product(price="abc", tiers=[{"qty": 10, "price": "1"}, {"qty": 10, "price": "2"}],
                             params=[{"name": "rohsStatus", "value": "x"}], category="nope")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.json()["fields"]), {"price", "tiers", "params", "category"})
        r = self.post("publish/", {"sku": "bad sku!", "values": {"name": "X"}})
        self.assertEqual((r.status_code, r.json()["code"]), (400, "sku"))
        r = self.post("publish/", {"sku": "NONAME-1", "values": {"price": "1"}})
        self.assertEqual(r.json()["fields"], {"name": "назва або назва EN / DE"})
        self.assertEqual(R.objects.count(), 0)

    # ── зміна наявного: лише змінене, «змінили після подання», службові коди лишаються ──

    def test_change_listing_stale_and_force(self):
        f = self.get("publish/form/", sku="an220213-01c").json()
        self.assertEqual((f["kind"], f["sku"], f["values"]["price"]), ("change", "AN220213-01C", "12"))
        self.assertEqual(f["values"]["params"], {"Gain": "2 dBi"})                 # без службових кодів
        values = dict(f["values"], price="11", params=[{"name": "Gain", "value": "3 dBi"}])
        r = self.post("publish/", {"sku": "AN220213-01C", "values": values})
        self.assertEqual(r.status_code, 200, r.content)
        req = R.objects.get()
        self.assertEqual((req.kind, req.data, req.before), ("change", {"params": {"Gain": "3 dBi"}, "price": "11"},
                                                            {"params": {"Gain": "2 dBi"}, "price": "12"}))
        # той самий артикул — вдруге не можна
        r = self.post("publish/", {"sku": "AN220213-01C", "values": {"price": "10"}})
        self.assertEqual((r.status_code, r.json()["code"], r.json()["fields"]), (409, "exists", {"id": req.pk}))
        # у Minerva змінили ціну після подання → перевірка зупиняється
        ShopListing.objects.filter(pk=self.listing.pk).update(price=Decimal("13"))
        r = self.post(f"publish/{req.pk}/approve/", {}, "slava")
        self.assertEqual((r.status_code, r.json()["code"], r.json()["fields"]), (409, "stale", {"price": "змінено в Minerva"}))
        self.assertTrue(self.get(f"publish/{req.pk}/", "slava").json()["stale"] == ["price"])
        r = self.post(f"publish/{req.pk}/approve/", {"force": True}, "slava")
        self.assertEqual(r.status_code, 200, r.content)
        self.listing.refresh_from_db()
        self.ant.refresh_from_db()
        self.assertEqual(self.listing.price, Decimal("11"))
        self.assertEqual(self.ant.tech_attributes, {"Gain": "3 dBi", "rohsStatus": "compliant"})
        self.assertEqual(R.objects.get().result["forced"], ["price"])
        r = self.post("publish/", {"sku": "AN220213-01C", "values": {"price": "11"}})
        self.assertEqual((r.status_code, r.json()["code"]), (400, "nothing"))     # уже так

    def test_full_form_as_the_site_sends_it(self):
        """Сайт шле всю форму (рядки, параметри й ступені парами, порожнє = ''): змінене — лише те, що змінили, навіть
        коли старі значення не пройшли б теперішньої перевірки (HS-код з пробілами, країна малими, ступінь від 1 шт.)."""
        Product.objects.filter(pk=self.ant.pk).update(
            hs_code="8529 10 90", country_of_origin="de", net_weight_g=Decimal("12.500"), manufacturer="Sevskiy",
            datasheet_url="https://example.com/a.pdf", tech_attributes={"Gain": "2 dBi", "Polarisation": "linear",
                                                                     "rohsStatus": "compliant"})
        ShopListing.objects.filter(pk=self.listing.pk).update(min_qty=5)
        ShopPriceTier.objects.create(listing=self.listing, min_qty=1, unit_price=Decimal("12.50"))
        v = self.get("publish/form/", sku="AN220213-01C").json()["values"]
        self.assertEqual((v["hs_code"], v["net_weight_g"], v["params"]), ("8529 10 90", "12.5",
                                                                           {"Gain": "2 dBi", "Polarisation": "linear"}))
        site = {k: ("" if x is None else x) for k, x in v.items()}
        site.update(params=[[n, x] for n, x in v["params"].items()], tiers=[[str(q), p] for q, p in v["tiers"]],
                    min_qty=str(v["min_qty"]), name="Antenna 2.4 GHz")
        r = self.post("publish/", {"sku": "AN220213-01C", "values": site})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(R.objects.get().data, {"name": "Antenna 2.4 GHz"})
        # один параметр змінили — решта як була, службовий код не видно й не чіпають
        site["params"] = [["Gain", "3 dBi"], ["Polarisation", "linear"]]
        r = self.post("publish/", {"id": R.objects.get().pk, "values": site, "action": "draft"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(R.objects.get().data["params"], {"Gain": "3 dBi", "Polarisation": "linear"})
        # новий параметр малою літерою — як і раніше, не можна (службові коди DigiKey)
        site["params"] = [["Gain", "2 dBi"], ["Polarisation", "linear"], ["impedance", "50"]]
        r = self.post("publish/", {"id": R.objects.get().pk, "values": site, "action": "draft"})
        self.assertEqual((r.status_code, list(r.json()["fields"])), (400, ["params"]))

    def test_base_price_becomes_manual_and_tiers_replace(self):
        ShopListing.objects.filter(pk=self.listing.pk).update(price_source="base")
        ShopPriceTier.objects.create(listing=self.listing, min_qty=50, unit_price=Decimal("10"))
        self.assertTrue(self.get("publish/form/", sku="AN220213-01C").json()["listing"]["price_from_base"])
        r = self.post("publish/", {"sku": "AN220213-01C", "values": {"tiers": [{"qty": 100, "price": "9"}]}}, "slava")
        r = self.post(f"publish/{r.json()['request']['id']}/approve/", {}, "slava")
        self.assertEqual(r.status_code, 200, r.content)
        self.listing.refresh_from_db()
        self.assertEqual(self.listing.price_source, "manual")
        self.assertEqual(list(self.listing.tiers.values_list("min_qty", flat=True)), [100])

    # ── чернетка, надіслати, відкликати, відхилити ──

    def test_draft_submit_withdraw_reject(self):
        r = self.new_product(action="draft")
        d = r.json()["request"]
        self.assertEqual(d["status"], "draft")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.get("publish/", "slava").json()["count"], 0)            # чужу чернетку не видно
        self.assertEqual(self.get("publish/").json()["counts"]["draft"], 1)
        r = self.post("publish/", {"id": d["id"], "values": {"name": "Filter 2.45 GHz"}, "action": "draft"})
        self.assertEqual(R.objects.get().data["name"], "Filter 2.45 GHz")
        self.assertEqual(self.post(f"publish/{d['id']}/submit/", {}).json()["request"]["status"], "pending")
        r = self.post(f"publish/{d['id']}/reject/", {"reason": ""}, "slava")
        self.assertEqual(r.status_code, 400)
        self.sent.clear()
        r = self.post(f"publish/{d['id']}/reject/", {"reason": "Kein Datenblatt"}, "slava")
        self.assertEqual(r.json()["request"]["status"], "rejected")
        self.assertIn(("nina", "✕ Відхилено: FT220407"), self.sent)
        self.assertEqual(self.post(f"publish/{d['id']}/withdraw/", {}).status_code, 409)
        d2 = self.new_product().json()["request"]                                   # закрите — можна знову
        self.assertEqual(self.post(f"publish/{d2['id']}/withdraw/", {}).json()["request"]["status"], "withdrawn")
        self.assertEqual(self.post(f"publish/{d2['id']}/approve/", {}, "nina").status_code, 403)

    # ── режим «одразу» і права в Minerva ──

    def test_direct_mode_and_minerva_rights(self):
        Shop.objects.filter(pk=self.shop.pk).update(publish_mode="direct")
        r = self.new_product(login="slava")
        self.assertEqual((r.json()["message"], r.json()["request"]["status"]), ("Опубліковано.", "published"))
        self.assertTrue(Product.objects.filter(sku="FT220407").exists())
        r = self.post("publish/", {"sku": "AN220213-01C", "values": {"price": "10"}})   # менеджер — на перевірку
        self.assertEqual(r.json()["request"]["status"], "pending")
        self.assertEqual(self.post("publish/", {"sku": "NEW-2", "values": {"name": "New"}}, "slava").json()["request"]["status"], "published")
        deny = lambda user, perm, obj=None: perm != "inventory.add_product"  # noqa: E731
        with mock.patch.object(User, "has_perm", deny):
            r = self.post("publish/", {"sku": "NEW-3", "values": {"name": "New 3"}}, "slava")
            self.assertEqual(r.json()["request"]["status"], "pending")
            self.assertIn("немає права додавати товари", r.json()["message"])
            item = self.get(f"publish/{r.json()['request']['id']}/", "slava").json()
            self.assertFalse(item["actions"]["approve"]["ok"])
            self.assertEqual(self.post(f"publish/{item['id']}/approve/", {}, "slava").status_code, 403)
        self.assertFalse(Product.objects.filter(sku="NEW-3").exists())

    def test_settings(self):
        s = self.get("publish/settings/", "slava").json()
        self.assertEqual((s["mode"], s["can_edit"]), ("review", True))
        r = self.post("publish/settings/", {"mode": "direct", "notify": [self.mgr.pk]}, "slava")
        self.assertEqual(r.json()["changed"], ["publish_mode", "publish_notify"])
        self.assertEqual(self.post("publish/settings/", {"mode": "x"}, "slava").status_code, 400)
        self.assertEqual(self.post("publish/settings/", {"mode": "review"}, "olga").status_code, 403)

    # ── Minerva: «⬆️ Товари з порталу» ──

    def test_minerva_page_decides(self):
        d = self.new_product().json()["request"]
        c = Client()
        c.force_login(self.boss)
        page = reverse("admin:shop_shopproductrequest_change", args=[d["id"]])
        html = c.get(page).content.decode()
        self.assertIn("✓ Опублікувати", html)
        self.assertIn("Bandpass filter 2.4 GHz", html)
        url = reverse("admin:shop_shopproductrequest_decide", args=[d["id"]])
        self.assertEqual(c.get(url).status_code, 403)
        c.post(url, {"do": "reject", "reason": ""})
        self.assertEqual(R.objects.get().status, "pending")
        with self.captureOnCommitCallbacks(execute=True):
            r = c.post(url, {"do": "approve"})
        self.assertRedirects(r, page, fetch_redirect_response=False)
        req = R.objects.get()
        self.assertEqual((req.status, req.decided_in), ("published", "minerva"))
        self.assertTrue(Product.objects.filter(sku="FT220407").exists())
        self.assertIn("Опубліковано", c.get(page).content.decode())
        self.assertEqual(c.get(reverse("admin:shop_shopproductrequest_changelist")).status_code, 200)
        self.assertIn("FT220407", c.get(reverse("admin:shop_shop_change", args=[self.shop.pk])).content.decode())
