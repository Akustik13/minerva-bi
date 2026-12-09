"""⏱ «Коли буде» для кожного тиражу оцінки BOM (suppliers/services/bom_eta.py): зі складу / поставка вже їде /
заводський строк / невідомо, «100 шт одразу, решта 900», коли буде все на тираж; таблиця оцінки (колонки ⏱,
сортування), ⬇ Excel, ✉️ лист, ⚖️ порівняння платформ (склад і ⏱ кожної), MCP. Mouser / DigiKey / JLCPCB імітуються.

python manage.py test suppliers.tests_bom_eta --settings=tabele.settings_test
"""
import datetime as dt
import html
import io
import json
import re

from django.test import SimpleTestCase
from django.urls import reverse
from openpyxl import load_workbook

from suppliers.services import bom, bom_columns, bom_compare_many, bom_eta, bom_mail
from suppliers.tests_bom_platforms import _All
from suppliers.tests_mouser import _Base

TODAY = dt.date(2026, 12, 9)
PART = {"mouser_pn": "863-X", "stock": 100, "lead_days": 84,
        "on_order": [{"qty": 300, "date": "2027-01-20"}, {"qty": 500, "date": "2027-01-10"}]}


class CellTests(SimpleTestCase):
    def test_kinds(self):
        self.assertEqual(bom_eta.cell(80, PART, TODAY)["kind"], "stock")
        e = bom_eta.cell(80, PART, TODAY)
        self.assertEqual((e["days"], e["now"], e["rest"]), (0, 80, 0))
        e = bom_eta.cell(500, PART, TODAY)                     # 100 на складі + 500 до 10.01 — вистачає
        self.assertEqual((e["kind"], e["date"], e["date_t"], e["days"]), ("order", "2027-01-10", "10.01.2027", 32))
        self.assertEqual((e["now"], e["rest"]), (100, 400))
        e = bom_eta.cell(800, PART, TODAY)                     # потрібні обидві поставки — дата пізнішої
        self.assertEqual((e["kind"], e["date"]), ("order", "2027-01-20"))
        e = bom_eta.cell(1000, PART, TODAY)                    # поставок мало — заводський строк від сьогодні
        self.assertEqual((e["kind"], e["days"], e["date"]), ("lead", 84, "2027-03-03"))
        self.assertEqual((e["now"], e["rest"]), (100, 900))
        e = bom_eta.cell(10, {"mouser_pn": "C1", "stock": 0, "presale": True}, TODAY)
        self.assertEqual((e["kind"], e["days"], e["date"]), ("presale", None, ""))
        e = bom_eta.cell(10, {"mouser_pn": "C1", "stock": 4}, TODAY)
        self.assertEqual((e["kind"], e["now"], e["rest"]), ("unknown", 4, 6))
        self.assertEqual(bom_eta.cell(0, PART, TODAY, own=True)["kind"], "own")
        self.assertIsNone(bom_eta.cell(5, {}, TODAY))           # деталь не знайдена
        self.assertIsNone(bom_eta.cell(0, PART, TODAY))
        e = bom_eta.cell(500, {**PART, "on_order": [{"qty": 900, "date": "2026-11-01"}]}, TODAY)
        self.assertEqual((e["kind"], e["days"]), ("order", 0))  # дата вже минула — не від'ємні дні

    def test_bad_data_does_not_break(self):
        part = {"mouser_pn": "X", "stock": "abc", "lead_days": "", "on_order": [{"qty": "x", "date": "soon"}, "junk"]}
        self.assertEqual(bom_eta.cell(5, part, TODAY)["kind"], "unknown")

    def test_variant_worst_and_sort(self):
        stock = bom_eta.cell(10, PART, TODAY)
        order = bom_eta.cell(500, PART, TODAY)
        lead = bom_eta.cell(1000, PART, TODAY)
        unknown = bom_eta.cell(10, {"mouser_pn": "C1", "stock": 0}, TODAY)
        v = bom_eta.variant([stock, order, None, lead, unknown])
        self.assertEqual((v["kind"], v["days"], v["unknown"], v["late"]), ("lead", 84, 1, 2))
        self.assertEqual(bom_eta.variant([stock, None])["kind"], "stock")
        self.assertEqual(bom_eta.variant([unknown])["kind"], "unknown")
        self.assertIsNone(bom_eta.variant([None, None]))
        self.assertEqual(bom_eta.worst([stock, order])["kind"], "order")
        self.assertEqual(bom_eta.worst([lead, unknown])["kind"], "unknown")   # невідоме — найгірше
        self.assertEqual([bom_eta.sort_key(x) for x in (stock, order, lead, unknown, None)], [0, 32, 84, None, None])

    def test_texts(self):
        lead = bom_eta.cell(1000, PART, TODAY)
        self.assertEqual(bom_eta.text(lead), "100 шт одразу, решта 900 — ~84 дн. (до ~03.03.2027)")
        self.assertEqual(bom_eta.text(lead, "en"), "100 pcs now, the remaining 900 – ~84 days (by ~2027-03-03)")
        self.assertEqual(bom_eta.text(bom_eta.cell(10, PART, TODAY), "de"), "ab Lager")
        unknown = bom_eta.cell(10, {"mouser_pn": "C1", "stock": 0}, TODAY)
        self.assertEqual(bom_eta.variant_text(bom_eta.variant([bom_eta.cell(10, PART, TODAY)])),
                         "усе є на складі — одразу")
        self.assertEqual(bom_eta.variant_text(bom_eta.variant([lead, unknown])),
                         "решта буде до ~03.03.2027; строк невідомий: 1 поз.")
        self.assertEqual(bom_eta.variant_text(bom_eta.variant([bom_eta.cell(500, PART, TODAY)]), "de"),
                         "alles bis 10.01.2027")
        self.assertEqual(bom_eta.text(None), "")


class EstimateTests(_Base):
    def setUp(self):
        super().setUp()
        self.est = self.estimate([{"mpn": "LM358DR2G", "refs": "U1", "qty_per": 1},       # склад Mouser — 10 шт
                                  {"mpn": "LM358DR", "refs": "U2", "qty_per": 1}],         # 5000 шт
                                 boards="5, 100")
        self.client.force_login(self.user)

    def test_plan_cells_and_variants(self):
        data = bom.plan(self.est, save=False)
        u1 = next(r for r in data["rows"] if r["line"].refs == "U1")
        self.assertEqual(u1["cells"][0]["eta"]["kind"], "stock")
        e = u1["cells"][1]["eta"]
        self.assertEqual((e["kind"], e["days"], e["now"], e["rest"]), ("lead", 84, 10, 90))
        v5, v100 = data["variants"]
        self.assertEqual(v5["eta"]["kind"], "stock")
        self.assertEqual((v100["eta"]["kind"], v100["eta"]["days"]), ("lead", 84))
        saved = bom.plan(self.est)                                            # summary — у JSON без помилок
        self.est.refresh_from_db()
        self.assertEqual(self.est.summary["variants"][1]["eta"]["kind"], "lead")
        self.assertEqual(saved["variants"][1]["eta"]["kind"], "lead")

    def test_page_columns_sort_and_tile(self):
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        for key in ("w0", "w1"):
            self.assertContains(r, f'data-sort="{key}"')
        self.assertContains(r, "⏱ 100 шт")
        self.assertContains(r, 'value="w1:-1"')
        self.assertContains(r, "Коли буде на 100 шт — найпізніше")
        self.assertContains(r, 'id="bw-eta-on"')
        self.assertContains(r, "✅ зі складу")
        self.assertContains(r, "🏭 ~84 дн.")
        self.assertContains(r, "10 шт одразу, решта 90")
        self.assertContains(r, "усе є на складі — одразу")                    # тираж 5 шт
        self.assertContains(r, "усе буде ~ до")                               # тираж 100 шт
        body = r.content.decode()
        sv = {json.loads(html.unescape(m))["refs"]: json.loads(html.unescape(m))
              for m in re.findall(r'data-sv="([^"]*)"', body)}
        self.assertEqual((sv["U1"]["w0"], sv["U1"]["w1"]), (0, 84))
        self.assertEqual((sv["U2"]["w0"], sv["U2"]["w1"]), (0, 0))

    def test_excel_and_mail(self):
        ws = load_workbook(io.BytesIO(bom_columns.estimate_xlsx(self.est))).active
        head = [c.value for c in ws[1]]
        self.assertIn("100 шт: коли буде", head)
        col = head.index("100 шт: коли буде") + 1
        vals = [ws.cell(row=i, column=col).value for i in (2, 3)]
        self.assertTrue(any(v and v.startswith("10 шт одразу, решта 90 — ~84 дн.") for v in vals), vals)
        self.assertIn("зі складу", vals)
        flat = [c.value for row in ws.iter_rows() for c in row if c.value]
        self.assertIn("Коли буде все", flat)
        self.assertTrue(any(isinstance(v, str) and v.startswith("усе буде ~ до") for v in flat))
        ws = load_workbook(io.BytesIO(bom_columns.estimate_xlsx(self.est, lang="en"))).active
        self.assertIn("100 pcs: availability", [c.value for c in ws[1]])
        _subject, body = bom_mail.default_text(self.est, "de", [])
        self.assertIn("Verfügbarkeit: alles ab Lager – sofort", body)
        self.assertIn("Verfügbarkeit: alles bis ca.", body)

    def test_saved_columns_get_eta(self):
        p = self.user.profile                                                # вибір, збережений до ⏱
        p.ui_prefs = {bom_columns.PREF_KEY: {"estimate": ["position", "mpn", "v_total"],
                                             "estimate_seen": [k for k in bom_columns.ESTIMATE_KEYS if k != "v_eta"]}}
        p.save(update_fields=["ui_prefs"])
        self.assertIn("v_eta", bom_columns.prefs(self.user)["estimate"])     # нова колонка — сама
        bom_columns.save(self.user, estimate=["position", "mpn", "v_total"])  # вимкнули вже знаючи — не вертається
        self.assertNotIn("v_eta", bom_columns.prefs(self.user)["estimate"])
        p.refresh_from_db()                                                  # без колонок тиражів — не вмикається
        p.ui_prefs = {bom_columns.PREF_KEY: {"estimate": ["position", "mpn"],
                                             "estimate_seen": [k for k in bom_columns.ESTIMATE_KEYS if k != "v_eta"]}}
        p.save(update_fields=["ui_prefs"])
        self.assertEqual(bom_columns.prefs(self.user)["estimate"], ["position", "mpn"])

    def test_agent_text(self):
        from agent.tools_mouser import _plan_text
        out = _plan_text(self.est, bom.plan(self.est, save=False))
        self.assertIn("⏱ усе є на складі — одразу", out)
        self.assertIn("⏱ 10 шт одразу, решта 90 — ~84 дн.", out)


class PlatformsTests(_All):
    def test_stock_and_eta_per_platform(self):
        self.client.force_login(self.user)
        m, d, j = self.three()
        res = bom_compare_many.compare([m, d, j], [10])
        row = next(r for r in res["rows"] if r["mpn"] == "LM358DR")
        for v in row["cells"][0]["vals"]:
            if v and v["pstock"] is not None:
                self.assertIn(v["eta"]["kind"], bom_eta.KINDS)
        self.assertTrue(any(v and v["pstock"] is not None for v in row["cells"][0]["vals"]))
        self.assertEqual(len(res["totals"][0]["eta"]), 3)
        out = bom_compare_many.text(res)
        self.assertIn("⏱ ", out)
        self.assertRegex(out, r"\(склад \d+")
        ws = load_workbook(io.BytesIO(bom_compare_many.xlsx(res))).active
        flat = [c.value for r in ws.iter_rows() for c in r if c.value]
        self.assertIn("Mouser: на складі", flat)
        self.assertIn("Mouser: коли буде все", flat)
        r = self.client.get(reverse("admin:suppliers_bomestimate_platforms"),
                            {"ids": f"{m.pk},{d.pk},{j.pk}", "boards": "10"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "на складі ")
        self.assertContains(r, "⏱ ")
