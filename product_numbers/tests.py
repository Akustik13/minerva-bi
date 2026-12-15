"""🔢 Номери продукції: розбір, видача (наступний вільний, без дублів), довідка, підбір без AI і з AI (підмінено),
імпорт / експорт Excel, сторінка, REST API, MCP, картка проєкту.

python manage.py test product_numbers --settings=tabele.settings_test
"""
import io
import json
import re
from unittest import mock

import openpyxl
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api.models import APIKey
from inventory.models import Product
from product_numbers import assist, defaults, excel, rules, services
from product_numbers.models import (Application, Creator, NumberCustomer, NumberSettings, ProductNumber,
                                    ProductType)

LIST = "/admin/product_numbers/productnumber/"


def person(username, role):
    user = User.objects.create_user(username, f"{username}@x.y", "p", is_staff=True, first_name="Test",
                                    last_name=username.title())
    user.profile.role = role
    user.profile.save()
    return User.objects.get(pk=user.pk)


def workbook(rows, dict_rows=None) -> bytes:
    """Таблиця як Online_Product_Catalogue: довідники угорі, «---», заголовки «Product No.», рядки номерів."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A2"], ws["B2"], ws["D2"], ws["F2"], ws["H2"], ws["L2"] = ("Customer", "Cust. No.", "Product type",
                                                                   "Frequency / Application", "Created by",
                                                                   "Product status")
    dict_rows = dict_rows or [("Acme Antennas", "000", "AN", "Antenna (passive)", "08",
                               "ISM, IoT, SIGFOX, LoRa (868 MHz)", "01", "Anna Tester", "Under development"),
                              ("Beta GmbH", 17, "TB", "Test / eval. board", "24", "ISM. WLAN, Bluetooth (2.45 GHz)",
                               "02", "Bob Builder", "Prototypes available")]
    r = 3
    for row in dict_rows:
        for col, v in zip("ABDEFGHIL", row):
            ws[f"{col}{r}"] = v
        r += 1
    for col in "AEGIL":
        ws[f"{col}{r}"] = "---"
    head = r + 1
    for col, v in zip("CDFHJKLMNOPQ", ("Product No.", "Product type", "Frequency / Application", "Created by", "Ver.",
                                       "Last modified", "Product status", "Version description", "HFSS file name",
                                       "Altium file name", "Gerber file names", "Additional Notes")):
        ws[f"{col}{head}"] = v
    for i, row in enumerate(rows, head + 1):
        for col, v in row.items():
            ws[f"{col}{i}"] = v
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


class Base(TestCase):
    def setUp(self):
        cache.clear()
        from core.shared_cache import cache as shared
        shared.clear()
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        defaults.ensure()
        self.user = User.objects.create_superuser("slava", "s@x.y", "p", first_name="Max",
                                                  last_name="Muster")
        self.me = Creator.objects.create(code="04", name="Max Muster", user=self.user)
        self.other = Creator.objects.create(code="02", name="Ivan Petrenko")
        self.cust = NumberCustomer.objects.create(name="Muster GmbH", code="121")

    def num(self, number, **kw):
        p = services.parse(number)
        return ProductNumber.objects.create(
            number=p.number, base=p.base, suffix=p.suffix, serial=p.serial,
            type=ProductType.objects.filter(code=p.type).first(),
            application=Application.objects.filter(code=p.app).first(),
            creator=Creator.objects.filter(code=p.creator).first(), **kw)


class ParseTests(Base):
    def test_number_and_sku(self):
        p = services.parse("AN220213-01C-175-MHF1")
        self.assertEqual((p.base, p.suffix, p.type, p.app, p.creator, p.serial), ("AN220213", "-01C-175-MHF1", "AN",
                                                                                  "22", "02", 13))
        self.assertEqual(services.parse(" tb240401 ").number, "TB240401")
        self.assertEqual(services.parse("LA220101-01A_Rev001_2L").suffix, "-01A_REV001_2L")
        self.assertIsNone(services.parse("hello 12345"))
        self.assertIsNone(services.parse("XAN0802011"))           # частина довшого слова — не номер

    def test_prefix_and_status(self):
        self.assertEqual(services.prefix_of("an08"), "AN08")
        self.assertEqual(services.prefix_of("AN0802"), "AN0802")
        self.assertEqual(services.prefix_of("AN080"), "")
        self.assertEqual(services.normalize_status("Prototypes available "), ProductNumber.PROTO_READY)
        self.assertEqual(services.normalize_status("Prod. rel."), ProductNumber.RELEASED)
        self.assertEqual(services.normalize_status("Stopped / Canceled"), ProductNumber.STOPPED)
        self.assertEqual(services.normalize_status("nonsense"), "")

    def test_band_from_name(self):
        lo, hi = defaults.band_from_name("FM (JP: 76-90 MHz, RDW: 87.5-108 MHz)")
        self.assertEqual((float(lo), float(hi)), (76.0, 108.0))
        lo, hi = defaults.band_from_name("ISM, IoT, SIGFOX, LoRa (868/915 MHz)")
        self.assertEqual((float(lo), float(hi)), (868.0, 915.0))
        lo, hi = defaults.band_from_name("Wireless power transmission (100-200 kHz)")
        self.assertEqual((float(lo), float(hi)), (0.1, 0.2))
        self.assertEqual(defaults.band_from_name("5G"), (None, None))


class TakeTests(Base):
    def test_next_free_ignores_gaps_and_counts_variants(self):
        self.num("AN080201")
        self.num("AN080203")
        self.num("AN080205-04H")
        self.assertEqual(services.peek("AN", "08", "02")["number"], "AN080206")
        obj = services.take("AN", "08", "02", description="Monopole", user=self.user)
        self.assertEqual((obj.number, obj.serial, obj.status, obj.source), ("AN080206", 6, "development", "minerva"))
        self.assertEqual(obj.created_by, self.user)
        self.assertEqual(services.take("AN", "08", "02").number, "AN080207")

    def test_new_group_and_creator_from_user(self):
        obj = services.take("TB", "24", self.user, description="BLE anchor")
        self.assertEqual(obj.number, "TB240401")
        self.assertEqual(obj.creator, self.me)

    def test_errors(self):
        with self.assertRaises(services.NumberError):
            services.take("TB", "24", None)
        with self.assertRaises(services.NumberError):
            services.take("ZZ", "24", "04")
        with self.assertRaises(services.NumberError):
            services.take("TB", "24", "04", customer="Nobody")
        self.num("TB240499")
        with self.assertRaises(services.NumberError):
            services.take("TB", "24", "04")
        ProductType.objects.filter(code="FT").update(is_active=False)
        with self.assertRaises(services.NumberError):
            services.take("FT", "24", "04")

    def test_customer_project_status(self):
        from projects.models import Project
        pr = Project.objects.create(name="BLE")
        obj = services.take("TB", "24", "04", customer="Muster GmbH", project=pr, status="Prototypes ordered")
        self.assertEqual((obj.customer, obj.project, obj.status), (self.cust, pr, ProductNumber.PROTO_ORDERED))

    def test_undo(self):
        obj = services.take("TB", "24", "04", user=self.user)
        other = person("ivan", "manager")
        self.assertFalse(services.can_undo(obj, other))
        self.assertTrue(services.can_undo(obj, self.user))
        Product.objects.create(sku=obj.number + "-01A", name="Board")
        self.assertFalse(services.can_undo(obj, self.user))             # уже є товар з цим номером
        Product.objects.all().delete()
        self.assertEqual(services.undo(obj, self.user), "")
        self.assertEqual(services.peek("TB", "24", "04")["number"], "TB240401")

    def test_add_creator(self):
        u = person("nina", "manager")
        c = services.add_creator(u)
        self.assertEqual(c.code, "01")
        self.assertEqual(services.add_creator(u), c)                    # удруге — той самий
        self.num("AN080301")                                             # код 03 уже в номерах — не роздається
        u2 = person("oleh", "manager")
        self.assertEqual(services.add_creator(u2).code, "05")


class LookupTests(Base):
    def setUp(self):
        super().setUp()
        self.a = self.num("AN220213", description="Log-Periodic antenna", status=ProductNumber.PROTO_READY)
        self.dup1 = self.num("TB110401", description="Jammer")
        self.dup2 = self.num("TB110401", description="IoT EVB")
        Product.objects.create(sku="AN220213-01C-175-MHF1", name="LP antenna")

    def test_sku_finds_base(self):
        d = services.lookup("AN220213-01C-175-MHF1")
        self.assertEqual((d["kind"], d["base"], d["suffix"], d["found"]), ("number", "AN220213", "-01C-175-MHF1", True))
        self.assertEqual(d["records"][0]["description"], "Log-Periodic antenna")
        self.assertEqual([p["sku"] for p in d["products"]], ["AN220213-01C-175-MHF1"])
        self.assertEqual(d["group"]["next"], "AN220214")
        self.assertEqual([x["name"] for x in d["parts"]][:1], ["Antenna (passive)"])

    def test_duplicate_free_prefix_search(self):
        self.assertTrue(services.lookup("TB110401")["duplicate"])
        self.assertEqual(services.duplicate_numbers(), ["TB110401"])
        d = services.lookup("AN220299")
        self.assertFalse(d["found"])
        self.assertTrue(d["free"])
        self.assertFalse(services.lookup("AN220201")["free"])            # номери групи вже далі
        self.assertEqual(services.lookup("TB11")["total"], 2)
        self.assertEqual(services.lookup("periodic")["total"], 1)


class RulesTests(Base):
    def test_guess(self):
        g = rules.guess("роблю аоа блютуз анкер тесстова плата", self.user)
        self.assertEqual(g["applications"][0]["code"], "24")
        self.assertEqual({t["code"] for t in g["types"][:2]}, {"TM", "TB"})
        self.assertEqual(g["creator"], "04")
        g = rules.guess("антена LoRa 868 MHz для Muster GmbH", self.user)
        self.assertEqual((g["types"][0]["code"], g["applications"][0]["code"]), ("AN", "08"))
        self.assertEqual(g["customer"]["name"], "Muster GmbH")
        self.assertEqual(rules.guess("GPS active antenna with LNA")["types"][0]["code"], "AL")
        self.assertEqual(rules.guess("фільтр 433 МГц")["applications"][0]["code"], "05")
        self.assertEqual(rules.guess("antenna 915 MHz")["applications"][0]["code"], "09")

    def test_suggest_without_ai(self):
        self.num("TB240401", description="BLE anchor test board")
        d = assist.suggest("тестова плата для ble анкера", self.user, use_ai=False)
        self.assertEqual(d["source"], "rules")
        self.assertIn("TB240402", [o["number"] for o in d["options"]])
        self.assertIn("TB240401", [s["number"] for s in d["similar"]])


class AITests(Base):
    def ai(self, payload, text="BLE AoA anchor test board"):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        with mock.patch("email_assistant.ai_helper._call_ai_direct", return_value=raw) as call, \
                mock.patch("email_assistant.ai_helper.last_usage", return_value=None):
            out = assist.suggest(text, self.user)
        return out, call

    def test_ai_picks_codes_and_minerva_counts_number(self):
        self.num("TM240401", description="BLE AoA anchor")
        out, call = self.ai({"type": "TB", "application": "24", "creator": "", "description": "BLE AoA anchor test board",
                             "customer": "Muster GmbH", "status": "development", "reason": "тестова плата",
                             "similar": ["TM240401", "XX000000"],
                             "alternatives": [{"type": "TM", "application": "24", "reason": "якщо з радіо"},
                                              {"type": "QQ", "application": "24"}]})
        self.assertEqual(out["source"], "ai")
        self.assertEqual([o["number"] for o in out["options"]], ["TB240401", "TM240402"])   # QQ — немає в довіднику
        self.assertEqual(out["customer"]["name"], "Muster GmbH")
        self.assertEqual([s["number"] for s in out["similar"]][:1], ["TM240401"])
        prompt = call.call_args[0][0]
        self.assertIn("<<<ЗАПИТ", prompt)
        self.assertIn("TM240401", prompt)
        _, call2 = self.ai({"type": "AN", "application": "08"})        # той самий запит — з кешу, AI не викликається
        call2.assert_not_called()

    def test_bad_answer_falls_back_to_rules(self):
        out, _ = self.ai("not json at all", text="антена 868")
        self.assertEqual(out["source"], "rules")
        self.assertIn("AI", out["note"])
        out, _ = self.ai({"type": "ZZ", "application": "99"}, text="антена 433")
        self.assertEqual(out["source"], "rules")

    def test_ai_off(self):
        NumberSettings.objects.update_or_create(pk=1, defaults={"ai_enabled": False})
        out, call = self.ai({"type": "AN", "application": "08"}, text="антена 868")
        call.assert_not_called()
        self.assertEqual(out["source"], "rules")


class ExcelTests(Base):
    ROWS = [
        {"A": "Acme Antennas", "C": "AN080101", "D": "AN", "E": "Antenna (passive)", "F": "08", "H": "01", "J": "01",
         "K": "21.11.2018", "L": "Prototypes available", "M": "Monopole 30x12 mm", "N": "Monopole.aedt",
         "P": "AN080101_30x12mm", "R": "AN080101-01C_Rev002"},
        {"C": "TB240201", "D": "TB", "F": "24", "H": "02", "J": "01", "K": "28102025", "L": "Under development",
         "M": "Jammer"},
        {"C": "TB240201", "D": "TB", "F": "24", "H": "02", "J": "01", "L": "Under development", "M": "IoT EVB"},
        {"C": "TB240201", "D": "TB", "F": "24", "H": "02", "J": "01", "L": "Under development", "M": "IoT EVB"},
        {"C": "AN080102-04H", "L": "Prototypes available", "M": "variant H"},
        {"A": "---", "C": "---", "D": "---"},
        {"E": "Antenna (passive)", "G": "ISM, IoT, SIGFOX, LoRa (868 MHz)", "I": "Anna Tester", "J": "03",
         "M": "formula without cached number"},
        {"C": "garbage", "M": "x"},
    ]

    def test_import_and_idempotent(self):
        r = excel.import_file(workbook(self.ROWS))
        self.assertEqual((r["created"], r["unchanged"], r["creators"], r["customers"]), (5, 1, 1, 2))
        self.assertEqual(r["duplicates"], ["TB240201"])
        self.assertEqual([e["number"] for e in r["errors"]], ["garbage"])
        a = ProductNumber.objects.get(number="AN080101")
        self.assertEqual((a.status, a.customer.name, a.modified_on.isoformat(), a.creator.name),
                         (ProductNumber.PROTO_READY, "Acme Antennas", "2018-11-21", "Anna Tester"))
        self.assertEqual((a.hfss_file, a.gerber_files, a.variants), ("Monopole.aedt", "AN080101_30x12mm",
                                                                    "AN080101-01C_Rev002"))
        self.assertEqual(ProductNumber.objects.get(description="Jammer").modified_on.isoformat(), "2025-10-28")
        self.assertTrue(ProductNumber.objects.filter(number="AN080103").exists())        # з назв довідників
        self.assertEqual(ProductNumber.objects.get(number="AN080102-04H").suffix, "-04H")
        self.assertEqual(NumberCustomer.objects.get(name="Beta GmbH").code, "17")
        again = excel.import_file(workbook(self.ROWS))
        self.assertEqual((again["created"], again["updated"]), (0, 0))
        self.assertEqual(ProductNumber.objects.count(), 5)
        self.assertEqual(services.peek("AN", "08", "01")["number"], "AN080104")

    def test_dry_run_and_update(self):
        r = excel.import_file(workbook(self.ROWS), dry_run=True)
        self.assertEqual(r["created"], 5)
        self.assertEqual(ProductNumber.objects.count(), 0)
        self.assertFalse(NumberCustomer.objects.filter(name="Acme Antennas").exists())
        excel.import_file(workbook(self.ROWS))
        rows = [dict(self.ROWS[0], L="Product released ")]
        self.assertEqual(excel.import_file(workbook(rows))["updated"], 0)                # без галочки — не чіпає
        self.assertEqual(excel.import_file(workbook(rows), update=True)["updated"], 1)
        self.assertEqual(ProductNumber.objects.get(number="AN080101").status, ProductNumber.RELEASED)

    def test_export_roundtrip(self):
        excel.import_file(workbook(self.ROWS))
        data = excel.export(ProductNumber.objects.all())
        ProductNumber.objects.all().delete()
        r = excel.import_file(io.BytesIO(data))
        self.assertEqual(r["created"], 5)
        self.assertEqual(ProductNumber.objects.get(number="AN080101").variants, "AN080101-01C_Rev002")

    def test_not_the_table(self):
        wb = openpyxl.Workbook()
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        with self.assertRaises(ValueError):
            excel.read(buf)


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.c = Client()
        self.c.force_login(self.user)

    def test_list_quick_panel_and_search(self):
        self.num("AN220213", description="LP antenna")
        self.num("TB240401", description="BLE")
        r = self.c.get(LIST)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "pn-quick-data")
        self.assertContains(r, "Що розробляєте?")
        r = self.c.get(LIST + "?q=AN220213-01C-175")
        self.assertContains(r, "AN220213")
        self.assertNotContains(r, 'class="pn-num">TB240401')
        r = self.c.get(LIST + "?new=1&for_project=999&pq=AN22")
        self.assertEqual(r.status_code, 200)

    def test_take_undo_peek_lookup(self):
        url = reverse("admin:product_numbers_take")
        self.assertEqual(self.c.get(url).status_code, 405)
        r = self.c.post(url, json.dumps({"type": "TB", "application": "24", "creator": "04",
                                         "description": "BLE anchor", "customer": str(self.cust.pk)}),
                        content_type="application/json")
        d = r.json()
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["number"], "TB240401")
        self.assertEqual(ProductNumber.objects.get(pk=d["id"]).customer, self.cust)
        peek = self.c.get(reverse("admin:product_numbers_peek") + "?type=TB&application=24&creator=04").json()
        self.assertEqual(peek["number"], "TB240402")
        look = self.c.get(reverse("admin:product_numbers_lookup") + "?q=TB240401").json()
        self.assertEqual(look["records"][0]["description"], "BLE anchor")
        r = self.c.post(reverse("admin:product_numbers_undo", args=[d["id"]]))
        self.assertTrue(r.json()["ok"])
        self.assertFalse(ProductNumber.objects.exists())

    def test_viewer_cannot_take(self):
        ro = person("ro", "readonly")
        c = Client()
        c.force_login(ro)
        r = c.post(reverse("admin:product_numbers_take"), json.dumps({"type": "TB", "application": "24",
                                                                      "creator": "04"}),
                   content_type="application/json")
        self.assertIn(r.status_code, (302, 403))
        self.assertFalse(ProductNumber.objects.exists())

    def test_suggest_view(self):
        with mock.patch("email_assistant.ai_helper._call_ai_direct", return_value=""):
            r = self.c.post(reverse("admin:product_numbers_suggest"), json.dumps({"text": "антена 868"}),
                            content_type="application/json")
        d = r.json()
        self.assertEqual(d["source"], "rules")
        self.assertEqual(d["options"][0]["number"], "AN080401")

    def test_add_me(self):
        u = person("nina", "manager")
        c = Client()
        c.force_login(u)
        d = c.post(reverse("admin:product_numbers_add_me")).json()
        self.assertTrue(d["ok"], d)
        self.assertEqual(Creator.objects.get(user=u).code, d["code"])

    def test_manual_add(self):
        url = reverse("admin:product_numbers_productnumber_add")
        self.assertEqual(self.c.get(url).status_code, 302)                     # нове — швидкою панеллю
        r = self.c.post(url + "?manual=1", {"number": "an240202-04h", "description": "variant", "status": "development"})
        self.assertEqual(r.status_code, 302, r.content[:2000])
        obj = ProductNumber.objects.get(number="AN240202-04H")
        self.assertEqual((obj.base, obj.suffix, obj.type.code, obj.creator), ("AN240202", "-04H", "AN", self.other))
        r = self.c.post(url + "?manual=1", {"number": "AN240202-04H", "status": "development"})
        self.assertEqual(r.status_code, 200)                                     # уже є — помилка форми
        r = self.c.post(url + "?manual=1", {"number": "AN249902", "status": "development"})
        self.assertContains(r, "немає")

    def test_change_page_and_import_export(self):
        obj = self.num("AN220213", description="LP")
        Product.objects.create(sku="AN220213-01C", name="LP antenna")
        r = self.c.get(reverse("admin:product_numbers_productnumber_change", args=[obj.pk]))
        self.assertContains(r, "AN220213-01C")
        self.assertContains(r, "data-pn-copy")
        imp = reverse("admin:product_numbers_import")
        r = self.c.post(imp, {"file": _upload(ExcelTests.ROWS)})
        self.assertContains(r, "Що буде імпортовано")
        token = r.context["token"]
        self.assertEqual(ProductNumber.objects.count(), 1)
        r = self.c.post(imp, {"action": "apply", "token": token})
        self.assertContains(r, "Імпортовано")
        self.assertEqual(ProductNumber.objects.count(), 6)
        r = self.c.get(reverse("admin:product_numbers_export") + "?q=AN08")
        self.assertEqual(r["Content-Type"].split(";")[0],
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        ws = openpyxl.load_workbook(io.BytesIO(r.content)).active
        self.assertEqual({row[2] for row in ws.iter_rows(min_row=2, values_only=True)},
                         {"AN080101", "AN080102-04H", "AN080103"})

    def test_project_card_panel(self):
        from projects.models import Project
        pr = Project.objects.create(name="Muster GmbH LoRa")
        services.take("AN", "08", "04", description="LoRa PIFA", project=pr)
        r = self.c.get(reverse("admin:projects_project_change", args=[pr.pk]))
        self.assertContains(r, "AN080401")
        self.assertContains(r, f"for_project={pr.pk}")


def _upload(rows):
    from django.core.files.uploadedfile import SimpleUploadedFile
    return SimpleUploadedFile("table.xlsx", workbook(rows).getvalue(),
                              content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


class APITests(Base):
    URL = "/api/v1/product-numbers/"

    def setUp(self):
        super().setUp()
        self.key = APIKey.objects.create(name="altium", scopes=["product_numbers:read", "product_numbers:write"],
                                         agent_user=self.user)
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.key.key}")
        self.a = self.num("AN220213", description="LP antenna")

    def test_read(self):
        r = self.api.get(self.URL + "?q=AN22")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([x["number"] for x in r.json()["results"]], ["AN220213"])
        r = self.api.get(self.URL + "AN220213-01C-175/")
        self.assertEqual((r.json()["base"], r.json()["found"]), ("AN220213", True))
        self.assertEqual(self.api.get(self.URL + f"{self.a.pk}/").json()["number"], "AN220213")
        self.assertEqual(self.api.get(self.URL + "hello/").status_code, 400)
        r = self.api.get(self.URL + "next/?type=AN&application=22&creator=02")
        self.assertEqual(r.json()["number"], "AN220214")
        d = self.api.get(self.URL + "dictionaries/").json()
        self.assertEqual(d["me"], "04")
        r = self.api.post(self.URL + "suggest/", {"text": "антена 868", "ai": False}, format="json")
        self.assertEqual(r.json()["options"][0]["number"], "AN080401")

    def test_take_and_patch(self):
        r = self.api.post(self.URL, {"type": "TB", "application": "24", "creator": "04", "description": "BLE"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["number"], r.json()["source"]), ("TB240401", "api"))
        pk = r.json()["id"]
        r = self.api.patch(self.URL + f"{pk}/", {"status": "Prototypes ordered", "customer": "Muster GmbH"},
                           format="json")
        self.assertEqual((r.json()["status"], r.json()["customer"]), ("proto_ordered", "Muster GmbH"))
        self.assertEqual(self.api.patch(self.URL + f"{pk}/", {"number": "X"}, format="json").status_code, 400)
        r = self.api.post(self.URL, {"type": "ZZ", "application": "24", "creator": "04"}, format="json")
        self.assertEqual(r.json()["error"], "not_taken")

    def test_scopes_and_shop_key(self):
        APIKey.objects.filter(pk=self.key.pk).update(scopes=["product_numbers:read"])
        self.assertEqual(self.api.get(self.URL).status_code, 200)
        r = self.api.post(self.URL, {"type": "TB", "application": "24", "creator": "04"}, format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.api.post(self.URL + "suggest/", {"text": "антена 868", "ai": False},
                                       format="json").status_code, 200)
        APIKey.objects.filter(pk=self.key.pk).update(scopes=["products:read"])
        self.assertEqual(self.api.get(self.URL).status_code, 403)
        from shop.models import Shop
        shop = Shop.objects.create(name="Site", slug="site")
        APIKey.objects.filter(pk=self.key.pk).update(scopes=["product_numbers:read"], shop=shop)
        self.assertEqual(self.api.get(self.URL).status_code, 403)


class MCPTests(Base):
    def ctx(self, user=None):
        from agent import tools
        from agent.models import AgentTask
        return tools.Context(AgentTask.objects.create(owner=user or self.user, title="t", instruction="t"))

    def call(self, name, ctx=None, **args):
        from agent import tools
        out, err = tools.run(ctx or self.ctx(), name, args)
        self.assertFalse(err, out)
        return out

    def test_rights(self):
        from agent import mcp, toolsets
        names = {t["name"] for t in toolsets.tools_for(self.user)}
        self.assertTrue({"find_product_numbers", "get_product_number", "product_number_codes",
                         "suggest_product_number", "propose_product_number"} <= names)
        self.assertIn("propose_product_number", set(mcp.names(self.user)))
        ro = person("ro", "readonly")
        ro_names = {t["name"] for t in toolsets.tools_for(ro)}
        self.assertFalse({"suggest_product_number", "propose_product_number"} & ro_names)

    def test_read_tools(self):
        self.num("AN220213", description="LP antenna", customer=self.cust)
        Product.objects.create(sku="AN220213-01C", name="LP")
        self.assertIn("AN220213", self.call("find_product_numbers", query="AN22"))
        out = self.call("get_product_number", number="AN220213-01C-175")
        self.assertIn("LP antenna", out)
        self.assertIn("AN220213-01C", out)
        self.assertIn("наступний вільний AN220214", out)
        self.assertIn("TB Test / eval. board", self.call("product_number_codes"))
        out = self.call("suggest_product_number", text="антена 868", ai=False)
        self.assertIn("AN080401", out)

    def test_propose_take_and_update(self):
        from agent import decide
        from agent.models import AgentProposal
        ctx = self.ctx()
        out = self.call("propose_product_number", ctx=ctx, action="take", type="TB", application="24",
                        description="BLE anchor test board", customer="Muster GmbH", evidence="нарада 15.12")
        self.assertIn("TB240401", out)
        p = AgentProposal.objects.get(task=ctx.task)
        services.take("TB", "24", "04")                                  # хтось узяв раніше ✓
        self.assertEqual(decide.apply_one(p, self.user), "")
        p.refresh_from_db()
        obj = ProductNumber.objects.get(source=ProductNumber.MCP)
        self.assertEqual((obj.number, obj.customer, obj.description), ("TB240402", self.cust, "BLE anchor test board"))
        self.assertIn("TB240402", p.new_value)
        ctx2 = self.ctx()
        self.call("propose_product_number", ctx=ctx2, action="update", number="TB240402",
                  fields={"status": "proto_ordered"}, evidence="замовили")
        p2 = AgentProposal.objects.get(task=ctx2.task)
        self.assertEqual(decide.apply_one(p2, self.user), "")
        self.assertEqual(ProductNumber.objects.get(pk=obj.pk).status, ProductNumber.PROTO_ORDERED)
        from agent import tools
        _, err = tools.run(self.ctx(), "propose_product_number", {"action": "take", "type": "ZZ",
                                                                  "application": "24", "evidence": "x"})
        self.assertTrue(err)


class DuplicatesAndMeTests(Base):
    """«👷 Це я», повторне «Взяти» з тим самим описом, ↶ у «Ваших останніх», новий номер для дубля."""

    def setUp(self):
        super().setUp()
        self.c = Client()
        self.c.force_login(self.user)

    def take(self, client=None, **body):
        body = {"type": "TB", "application": "24", "creator": "04", **body}
        return (client or self.c).post(reverse("admin:product_numbers_take"), json.dumps(body),
                                       content_type="application/json")

    def test_link_creator(self):
        nina = person("nina", "manager")
        self.assertTrue(next(c for c in services.dictionaries(nina)["creators"] if c["code"] == "02")["free"])
        c = Client()
        c.force_login(nina)
        d = c.post(reverse("admin:product_numbers_add_me"), json.dumps({"code": "02"}),
                   content_type="application/json").json()
        self.assertEqual((d["ok"], d["code"]), (True, "02"))
        self.assertEqual(Creator.objects.get(code="02").user, nina)
        self.assertEqual(services.dictionaries(nina)["me"], "02")
        self.assertEqual(services.link_creator(nina, "02").code, "02")                 # удруге — те саме
        with self.assertRaises(services.NumberError):
            services.link_creator(nina, "04")                                           # уже має код 02
        oleh = person("oleh", "manager")
        with self.assertRaises(services.NumberError):
            services.link_creator(oleh, "02")                                           # код чужий
        with self.assertRaises(services.NumberError):
            services.link_creator(oleh, "77")                                           # такого немає

    def test_take_twice_with_same_description_asks(self):
        self.assertTrue(self.take(description="BLE anchor").json()["ok"])
        r = self.take(description=" ble  ANCHOR ")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["repeat"]["number"], "TB240401")
        self.assertEqual(ProductNumber.objects.count(), 1)
        d = self.take(description="BLE anchor", confirm="1").json()
        self.assertEqual((d["ok"], d["number"]), (True, "TB240402"))
        self.assertTrue(self.take(description="UWB tag").json()["ok"])                 # інший опис — без питань

    def test_recent_has_undo(self):
        self.take(description="BLE anchor")
        html = self.c.get(LIST).content.decode()
        data = json.loads(re.search(r'id="pn-quick-data"[^>]*>(.*?)</script>', html, re.S).group(1))
        self.assertEqual([(r["number"], r["undo"]) for r in data["recent"]], [("TB240401", True)])

    def test_renumber_duplicate(self):
        a = self.num("TB110401", description="Jammer")
        b = self.num("TB110401", description="IoT EVB")
        page = self.c.get(reverse("admin:product_numbers_productnumber_change", args=[b.pk]))
        self.assertContains(page, 'data-pn-renumber="')
        url = reverse("admin:product_numbers_renumber", args=[b.pk])
        self.assertEqual(self.c.get(url).status_code, 405)
        ro = person("ro", "readonly")
        c = Client()
        c.force_login(ro)
        self.assertEqual(c.post(url).status_code, 403)
        self.assertEqual(self.c.post(url).status_code, 302)
        b.refresh_from_db()
        a.refresh_from_db()
        self.assertEqual((a.number, b.number, b.base, b.serial), ("TB110401", "TB110402", "TB110402", 2))
        self.assertIn("Раніше TB110401", b.notes)
        self.assertEqual(services.duplicate_numbers(), [])
        with self.assertRaises(services.NumberError):
            services.renumber(b, self.user)                                             # дубля вже немає
        page = self.c.get(reverse("admin:product_numbers_productnumber_change", args=[b.pk]))
        self.assertNotContains(page, 'data-pn-renumber="')

    def test_suggest_uses_picked_creator_without_error(self):
        nina = person("nina", "manager")
        d = assist.suggest("антена 868", nina, use_ai=False)
        self.assertTrue(d["creator_missing"])
        self.assertEqual((d["options"][0]["number"], d["options"][0]["error"]), ("", ""))
        d = assist.suggest("антена 868", nina, use_ai=False, creator="02")
        self.assertEqual(d["options"][0]["number"], "AN080201")
        self.assertTrue(d["creator_missing"])                                           # підказка «👷 Це я» лишається
