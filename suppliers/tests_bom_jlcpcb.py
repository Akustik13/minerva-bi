"""🟩 JLCPCB для оцінки BOM: suppliers/services/jlc_parts.py (пошук сайту jlcpcb.com і Open API через
jlcpcb.services.parts_api — як майстер нового замовлення JLCPCB), platforms.py, ✋ вибір, спільний з майстром
(JLCPartChoice), Basic перед Extended, 🌍 передзамовлення, 🔁 аналоги одразу після пошуку, файл для jlcpcb.com,
порівняння з Mouser, сторінки й агент / MCP. Сайт і Open API JLCPCB — фейки з jlcpcb.tests_wizard.

python manage.py test suppliers.tests_bom_jlcpcb --settings=tabele.settings_test
"""
import io
from unittest import mock

from django.urls import reverse

from jlcpcb.models import JLCConfig, JLCPartChoice
from jlcpcb.services import parts_api
from jlcpcb.tests_wizard import OFFICIAL, FakeJLC, site_row
from suppliers.models import BomEstimate, BomLine, MouserChoice
from suppliers.services import bom, bom_compare, jlc_parts, mouser_alt, mouser_cart, platforms
from suppliers.services.mouser import MouserError, norm
from suppliers.tests_mouser import _Base

REAL_CLIENT = parts_api.Client

STOCK = [
    site_row("C25804", "0402WGF1002TCE", "UNI-ROYAL", "0402", "10kΩ ±1% 62.5mW Thick Film Resistor 0402",
             1_000_000, 0.0005),
    site_row("C11702", "0402WGF1002TCE-EXT", "UNI-ROYAL", "0402", "10kΩ ±1% 62.5mW Thick Film Resistor 0402",
             2_000_000, 0.0003, lib="expand"),
    site_row("C1525", "CL05B104KO5NNNC", "Samsung", "0402", "100nF ±10% 16V X7R 0402 Capacitor", 50_000, 0.001,
             category="Capacitors"),
    site_row("C1526", "CL05B104KO5NNNC", "Samsung", "0402", "100nF ±10% 16V X7R 0402 Capacitor", 900_000, 0.0009,
             lib="expand", category="Capacitors"),
    site_row("C8734", "STM32F103C8T6", "ST", "LQFP-48", "ARM MCU 72MHz 64KB Flash LQFP-48", 5, 3.2, lib="expand",
             category="Microcontrollers"),
    site_row("C8735", "STM32F103CBT6", "ST", "LQFP-48", "ARM MCU 72MHz 128KB Flash LQFP-48", 0, 4.1, lib="expand",
             alt="C99999", buy="0", category="Microcontrollers"),
]
PRESALE = [site_row("C77777", "GRM155R71C104KA88D", "Murata", "0402", "100nF ±10% 16V X7R 0402 Capacitor", 0,
                    0.002, lib="expand", category="Capacitors")]
for _r in STOCK:
    if _r["componentCode"] == "C8735":
        _r["noBuyReason"] = "This product is no longer manufactured."


class FakeSite:
    """Пошук сайту jlcpcb.com: presaleType «buy» — те, що JLCPCB докупить, інакше — склад JLCPCB."""

    def __init__(self):
        self.calls = []

    def __call__(self, body):
        self.calls.append(body)
        words = str(body["keyword"]).lower().split()
        rows = PRESALE if body.get("presaleType") == "buy" else STOCK
        hit = [r for r in rows if all(w in " ".join(str(v) for v in (r["componentCode"], r["componentModelEn"],
                                                                     r["describe"])).lower() for w in words)]
        return {"componentPageInfo": {"list": hit}}


class _JL(_Base):
    def setUp(self):
        super().setUp()
        cfg = JLCConfig.get()
        cfg.parts_site_search = True
        cfg.save()
        self.jlc = FakeJLC()
        self.site = FakeSite()
        p = mock.patch.object(parts_api, "Client", lambda *a, **k: REAL_CLIENT(api=self.jlc, site=self.site,
                                                                            site_enabled=True))
        p.start()
        self.addCleanup(p.stop)

    def jl_estimate(self, lines, boards="1, 10, 100", batch=""):
        est = bom.create(self.user, "Test JLC", lines, boards=boards, platform="jlcpcb", batch=batch)
        bom.match(est)
        est.refresh_from_db()
        return est


class ClientTests(_JL):
    def test_part_mapping(self):
        p = jlc_parts.part(parts_api.normalize(STOCK[0]))
        self.assertEqual((p["platform"], p["mouser_pn"], p["mpn"], p["manufacturer"]),
                         ("jlcpcb", "C25804", "0402WGF1002TCE", "UNI-ROYAL"))
        self.assertEqual((p["library"], p["prefer"], p["package"]), ("basic", 0, "Basic · 0402"))
        self.assertEqual((p["stock"], p["min"], p["currency"], p["presale"], p["obsolete"]),
                         (1_000_000, 1, "USD", False, False))
        self.assertEqual(p["breaks"][0], [1, "0.0005"])
        ext = jlc_parts.part(parts_api.normalize(STOCK[1]))
        self.assertEqual((ext["library"], ext["prefer"]), ("extended", 1))
        dead = jlc_parts.part(parts_api.normalize(STOCK[5]))
        self.assertTrue(dead["obsolete"])
        self.assertEqual(dead["replacement"], "C99999")
        self.assertIn("no longer manufactured", dead["lifecycle"])
        pre = jlc_parts.part(parts_api.normalize(PRESALE[0]))
        self.assertEqual((pre["presale"], pre["obsolete"]), (True, False))

    def test_numbers_exact_codes_and_presale(self):
        c = jlc_parts.Client()
        got = c.search_numbers(["0402WGF1002TCE", "C99999", "GRM155R71C104KA88D", "NOPE-1234"])
        codes = {p["mouser_pn"]: p for p in got}
        self.assertIn("C25804", codes)
        self.assertNotIn("C11702", codes)                       # «…-EXT» — інший MPN, не точний збіг
        self.assertEqual(codes["C99999"]["mpn"], "APM32F103C8T6")  # C-номер — Open API
        self.assertTrue(codes["C77777"]["presale"])              # 🌍 немає на складі — JLCPCB докупить
        self.assertTrue(any(b.get("presaleType") == "buy" and b["keyword"] == "GRM155R71C104KA88D"
                            for b in self.site.calls))
        self.assertFalse(any(b.get("presaleType") == "buy" and b["keyword"] == "0402WGF1002TCE"
                             for b in self.site.calls))         # на складі є — передзамовлення не питаємо
        loose = c.search_numbers(["0402WGF1002TCE"], exact=False)
        self.assertEqual({p["mouser_pn"] for p in loose}, {"C25804", "C11702"})

    def test_keyword_adds_presale_when_stock_is_thin(self):
        c = jlc_parts.Client()
        rows = c.search_keyword("100nF 0402", limit=10)
        self.assertEqual({p["mouser_pn"] for p in rows}, {"C1525", "C1526", "C77777"})
        self.site.calls.clear()
        rows = c.search_keyword("0402", limit=10)                       # на складі вистачає — без «buy»
        self.assertFalse(any(b.get("presaleType") for b in self.site.calls))

    def test_site_search_off(self):
        cfg = JLCConfig.get()
        cfg.parts_site_search = False
        cfg.save()
        self.assertFalse(platforms.ready("jlcpcb"))
        self.assertIn("Пошук деталей на сайті JLCPCB", platforms.missing("jlcpcb"))
        bad = jlc_parts.Client(api=REAL_CLIENT(api=None, site=self.site, site_enabled=False))
        with self.assertRaises(MouserError) as e:
            bad.search_numbers(["0402WGF1002TCE"])
        self.assertEqual(e.exception.code, "no_key")


class EstimateTests(_JL):
    def test_match_prefers_basic_and_reads_c_numbers(self):
        est = self.jl_estimate([
            {"mpn": "0402WGF1002TCE", "qty_per": 2, "refs": "R1, R2"},
            {"mpn": "CL05B104KO5NNNC", "qty_per": 4, "refs": "C1-C4"},
            {"mpn": "", "jlc_hint": "C99999", "qty_per": 1, "refs": "U2"},
        ])
        self.assertEqual(est.currency, "USD")
        got = {ln.refs: ln for ln in est.lines.all()}
        self.assertEqual(got["R1, R2"].mouser_pn, "C25804")
        self.assertEqual(got["C1-C4"].mouser_pn, "C1525")                 # Basic, хоч Extended дешевше
        self.assertEqual(got["U2"].mouser_pn, "C99999")
        self.assertEqual(got["U2"].match, BomLine.EXACT)

    def test_lcsc_column_is_read_from_file(self):
        headers = ["Designator", "Comment", "Quantity", "LCSC Part #"]
        guessed = bom.guess(headers)
        self.assertEqual(guessed[3], "jlcpcb")
        lines = bom.rows_to_lines(headers, [["U2", "MCU", "1", "C99999"], ["R1", "10k", "1", "not-a-code"]], guessed)
        self.assertEqual([ln["jlc_hint"] for ln in lines], ["C99999", ""])

    def test_choice_shared_with_jlc_wizard(self):
        JLCPartChoice.objects.create(key="m:" + norm("RC0402FR-0710KL"), part_code="C25804", label="RC0402FR-0710KL")
        est = self.jl_estimate([{"mpn": "RC0402FR-0710KL", "qty_per": 1, "refs": "R9"}])
        ln = est.lines.get()
        self.assertEqual((ln.mouser_pn, ln.match), ("C25804", BomLine.CHOSEN))
        # ✋ в оцінці JLCPCB → той самий вибір і в майстрі нового замовлення JLCPCB
        other = self.jl_estimate([{"mpn": "CL05B104KO5NNNC", "qty_per": 1, "refs": "C9"}])
        bom.choose(other.lines.get(), "C1526", self.user)
        self.assertEqual(JLCPartChoice.objects.get(key="m:CL05B104KO5NNNC").part_code, "C1526")
        self.assertEqual(MouserChoice.objects.get(platform="jlcpcb").mouser_pn, "C1526")
        self.assertFalse(MouserChoice.objects.filter(platform="mouser").exists())

    def test_start_finds_analogs_right_away(self):
        est = bom.create(self.user, "Auto", [
            {"mpn": "0402WGF1002TCE", "qty_per": 1, "refs": "R1"},
            {"mpn": "", "description": "Capacitor 100nF 16V X7R 0402", "qty_per": 2, "refs": "C2, C3"},
            {"mpn": "STM32F103CBT6", "qty_per": 1, "refs": "U1"},
        ], boards="10", platform="jlcpcb")
        with mock.patch("suppliers.services.mouser_alt.queries", return_value=["capacitor 100nF 0402"]):
            bom.start(est, self.user)
        got = {ln.refs: ln for ln in est.lines.all()}
        cap = got["C2, C3"]
        self.assertEqual(cap.mouser_pn, "C1525")                            # «✓ такий самий», Basic, у наявності
        self.assertEqual(cap.match, BomLine.SEVERAL)                        # людина перевіряє й ✋ бере
        self.assertIn("🔁 заміна", cap.note)
        mcu = got["U1"]                     # JLCPCB не продає STM32F103CBT6 → заміна, яку радить сам JLCPCB
        self.assertEqual((mcu.mouser_pn, mcu.match), ("C99999", BomLine.SEVERAL))
        self.assertIn("🔁 заміна", mcu.note)
        self.assertFalse(mcu.part.get("obsolete"))
        self.assertEqual(got["R1"].mouser_pn, "C25804")
        # Mouser — без автоматичних аналогів (як і було)
        self.assertFalse(platforms.info("mouser")["auto_alt"])

    def test_replace_obsolete_only_when_asked(self):
        est = self.jl_estimate([{"mpn": "STM32F103CBT6", "qty_per": 1, "refs": "U1"}], boards="1")
        ln = est.lines.get()
        ok = jlc_parts.part(parts_api.normalize(STOCK[4]))
        res = {"parts": [{**ok, "verdict": "same", "stock": 5, "price_need": "3.2", "obsolete": False,
                          "origin": ["search"], "reel": False, "price": "3.2", "price_qty": 1, "image": ""}],
               "need": 1}
        with mock.patch.object(mouser_alt, "find", return_value=res), \
                mock.patch.object(mouser_alt, "cached_part", return_value=ok):
            mouser_alt.find_many(est, propose=True)
            ln.refresh_from_db()
            self.assertEqual(ln.mouser_pn, "C8735")                          # без replace_obsolete — не чіпаємо
            mouser_alt.find_many(est, propose=True, replace_obsolete=True)
            ln.refresh_from_db()
            self.assertEqual((ln.mouser_pn, ln.match), ("C8734", BomLine.SEVERAL))

    def test_upload_file_for_jlcpcb(self):
        est = self.jl_estimate([{"mpn": "0402WGF1002TCE", "qty_per": 2, "refs": "R1, R2"}])
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(mouser_cart.xlsx_bytes(est, 10))).active
        self.assertEqual(ws.title, "JLCPCB BOM")
        heads = [c.value for c in ws[1]]
        for h in ("JLCPCB Part #", "Quantity", "Comment", "Designator"):
            self.assertIn(h, heads)
        row = dict(zip(heads, [c.value for c in ws[2]]))
        self.assertEqual(row["JLCPCB Part #"], "C25804")
        self.assertEqual(row["Designator"], "R1, R2")

    def test_copy_to_jlcpcb_and_compare_with_mouser(self):
        from shop.models import ShopSettings
        m = self.estimate([{"mpn": "LM358DR", "qty_per": 1, "refs": "U1"}], boards="10")
        j, created = bom.copy_to(m, "jlcpcb", self.user)
        self.assertTrue(created)
        j.refresh_from_db()
        self.assertEqual(j.platform, "jlcpcb")
        bom.match(j)
        j.refresh_from_db()
        self.assertEqual(j.currency, "USD")
        s = ShopSettings.get()
        s.fx_rates = {}
        s.save()
        with mock.patch.object(bom_compare, "ONLINE", False):
            res = bom_compare.compare(m, j, [10])
        self.assertTrue(res["cross"])
        self.assertIsNone(res["rate"])
        self.assertIsNone(res["totals"][0]["mix"])                          # без курсу «кожну там» не рахуємо
        s.fx_rates = {"USD": "0.9"}
        s.save()
        res = bom_compare.compare(m, j, [10])
        self.assertEqual(res["currency"], "EUR")
        self.assertIsNotNone(res["totals"][0]["mix"])


class PagesTests(_JL):
    def test_new_page_jlcpcb_unticked(self):
        self.client.force_login(self.user)
        r = self.client.get(reverse("admin:suppliers_bomestimate_new"))
        on = {p["key"]: p for p in r.context["plats"]}
        self.assertTrue(on["jlcpcb"]["ready"])
        self.assertFalse(on["jlcpcb"]["on"])
        self.assertContains(r, "🟩")

    def test_work_page_block(self):
        self.client.force_login(self.user)
        est = self.jl_estimate([
            {"mpn": "0402WGF1002TCE", "qty_per": 1, "refs": "R1"},
            {"mpn": "STM32F103C8T6", "qty_per": 1, "refs": "U1"},
            {"mpn": "GRM155R71C104KA88D", "qty_per": 1, "refs": "C1"},
        ])
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[est.pk]))
        self.assertEqual(r.context["jlc"]["extended"], 2)
        self.assertEqual(r.context["jlc"]["basic"], 1)
        self.assertEqual(r.context["jlc"]["presale"], 1)
        self.assertContains(r, "Для сайту JLCPCB")
        self.assertContains(r, "⏳ передзамовлення JLCPCB")
        self.assertContains(r, "Basic · 0402")
        self.assertContains(r, "Extended: 2")

    def test_list_action_copy_jlcpcb(self):
        self.client.force_login(self.user)
        m = self.estimate([{"mpn": "0402WGF1002TCE", "qty_per": 1, "refs": "R1"}])
        r = self.client.post(reverse("admin:suppliers_bomestimate_changelist"),
                             {"action": "copy_jlcpcb", "_selected_action": [m.pk]})
        j = BomEstimate.objects.get(platform="jlcpcb")
        self.assertTrue(r["Location"].startswith(reverse("admin:suppliers_bomestimate_work", args=[j.pk])))
        self.assertEqual(j.lines.get().mouser_pn, "C25804")
        self.client.post(reverse("admin:suppliers_bomestimate_changelist"),
                         {"action": "copy_platforms", "_selected_action": [m.pk]})
        self.assertEqual(set(BomEstimate.objects.values_list("platform", flat=True)), {"mouser", "digikey", "jlcpcb"})


class AgentToolTests(_JL):
    def call(self, tool, **args):
        from agent import tools
        from agent.models import AgentTask
        ctx = tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))
        out, err = tools.run(ctx, tool, args)
        self.assertFalse(err, out)
        return out

    def test_search_and_estimate_on_jlcpcb(self):
        out = self.call("mouser_search", part_numbers=["0402WGF1002TCE"], platform="jlcpcb")
        self.assertIn("C25804", out)
        out = self.call("estimate_bom", platforms=["mouser", "jlcpcb"], boards=[10],
                        lines=[{"mpn": "0402WGF1002TCE", "qty": 1, "refs": "R1"},
                               {"jlcpcb_pn": "C99999", "qty": 1, "refs": "U2", "description": "MCU"}])
        self.assertIn("JLCPCB", out)
        self.assertIn("C99999", out)
        self.assertIn("⚖️ Де дешевше: Mouser ↔ JLCPCB", out)
        self.assertEqual(BomEstimate.objects.count(), 0)                        # без збереження

    def test_bad_c_number(self):
        from agent import tools
        from agent.models import AgentTask
        ctx = tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))
        out, err = tools.run(ctx, "estimate_bom", {"platforms": ["jlcpcb"],
                                                   "lines": [{"jlcpcb_pn": "25804", "qty": 1}]})
        self.assertTrue(err)
        self.assertIn("C-номер", out)
