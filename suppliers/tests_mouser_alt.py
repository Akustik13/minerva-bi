"""🔁 Заміна для позиції BOM, якої немає на Mouser: параметри з опису, запити, вердикти, AI-аналоги (перевіряються на
Mouser), «знайти заміни для всіх», «✋ Взяти» без нового запиту, сторінка й MCP. Mouser імітується.

python manage.py test suppliers.tests_mouser_alt --settings=tabele.settings_test
"""
import json
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.urls import reverse

from suppliers.models import BomLine, MouserChoice
from suppliers.services import mouser_alt
from suppliers.tests_mouser import FakeMouser, Resp, _Base, raw

RES = "Thick Film Resistors - SMD"
HDR = "Headers & Wire Housings"


def part(pn, mpn, mfr, desc, cat, stock=10000, breaks=((1, "0,10 €"), (100, "0,01 €")), **kw):
    p = raw(pn, mpn, mfr, stock=stock, breaks=breaks, **kw)
    p.update(Description=f"{cat} {desc}", Category=cat)
    return p


class KeywordFake(FakeMouser):
    """Пошук за словами, як нечіткий пошук Mouser: деталі, у яких є хоч половина слів запиту."""

    def __call__(self, method, url, params=None, json=None, timeout=None, headers=None):
        if url.endswith("/api/v1/search/keyword"):
            self.calls.append((method, "/api/v1/search/keyword", dict(params or {}), json))
            words = [w.lower() for w in json["SearchByKeywordRequest"]["keyword"].split()]
            out = [p for p in self.parts
                   if sum(1 for w in words if w in p["Description"].lower()) * 2 >= len(words)]
            return Resp({"Errors": [], "SearchResults": {"NumberOfResult": len(out), "Parts": out}})
        return super().__call__(method, url, params=params, json=json, timeout=timeout, headers=headers)


class SpecsTests(SimpleTestCase):
    def test_line_descriptions(self):
        sp = mouser_alt.specs("Resistor 4,7k 1%, 0402", "R401, R402")
        self.assertEqual((sp["kind"], sp["ohm"], sp["tol"], sp["package"]), ("resistor", 4700.0, 1.0, "0402"))
        sp = mouser_alt.specs("Pin header 1x4, 2.54 mm, THT (debug UART)", "X303")
        self.assertEqual((sp["kind"], sp["positions"], sp["rows"], sp["pitch"], sp["mount"], sp["gender"]),
                         ("connector", 4, 1, 2.54, "tht", "male"))
        sp = mouser_alt.specs("Cap 100nF, 50V X7R 0603", "C1")
        self.assertAlmostEqual(sp["farad"], 1e-7)
        self.assertEqual((sp["volt"], sp["dielectric"], sp["package"]), (50.0, "X7R", "0603"))
        self.assertAlmostEqual(mouser_alt.specs("Резистор 4,7 кОм 1% 0402")["ohm"], 4700.0)
        self.assertAlmostEqual(mouser_alt.specs("4,7 мкФ 25В", "C2")["farad"], 4.7e-6)
        self.assertAlmostEqual(mouser_alt.specs("Shunt 10 mOhm 1% 2512 1W")["ohm"], 0.01)
        self.assertEqual(mouser_alt.specs("4k7 0603", "R3")["ohm"], 4700.0)
        self.assertEqual(mouser_alt.specs("Buchsenleiste 2x5 RM 2,54 gerade", "X1")["gender"], "female")
        self.assertEqual(mouser_alt.specs("USB-UART converter IC SSOP-20", "U3")["kind"], "ic")

    def test_queries_like_mouser(self):
        self.assertEqual(mouser_alt.queries(mouser_alt.specs("Resistor 4,7k 1%, 0402", "R1"))[0],
                         "resistor 4.7K ohm 0402 1%")
        self.assertEqual(mouser_alt.queries(mouser_alt.specs("100nF 0603 50V X7R", "C1"))[0],
                         "capacitor 0.1uF 0603 50V X7R")
        self.assertEqual(mouser_alt.queries(mouser_alt.specs("4.7nF 0402", "C1")), ["capacitor 4700pF 0402"])
        self.assertEqual(mouser_alt.queries(mouser_alt.specs("Pin header 1x4, 2.54 mm, THT", "X1"))[0],
                         "header 1x4 2.54mm")
        line = SimpleNamespace(description="Резистор 4,7k 1% 0402")
        self.assertNotIn("Резистор", mouser_alt.queries({}, line)[-1])               # Mouser шукає англійською

    def test_compare_verdicts(self):
        want = mouser_alt.specs("Resistor 4,7k 1%, 0402", "R1")

        def verdict(desc):
            return mouser_alt.compare(want, {"description": f"{RES} {desc}", "category": RES})

        self.assertEqual(verdict("1/16W 4.7K ohm 1% 0402")["verdict"], "same")
        better = verdict("1/16W 4.7K ohm 0.5% 0402")
        self.assertEqual(better["verdict"], "same")
        self.assertIn("better", [c["state"] for c in better["checks"]])
        self.assertEqual(verdict("4.7K ohm 0402")["verdict"], "close")                 # допуск не вказано
        bad = verdict("1/10W 4.7K ohm 5% 0603")
        self.assertEqual(bad["verdict"], "differs")
        self.assertEqual({c["key"]: c["have"] for c in bad["checks"] if c["state"] == "bad"},
                         {"tol": "± 5 %", "package": "0603"})
        want = mouser_alt.specs("Pin header 1x4, 2.54 mm, THT", "X1")
        hdr = {"description": f"{HDR} 1X4 Header Through Hole 2.54mm", "category": HDR}
        self.assertEqual(mouser_alt.compare(want, hdr)["verdict"], "same")             # «Headers» категорії — не стать
        hdr = {"description": f"{HDR} 6P SINGLE ROW 2.54MM", "category": HDR}
        self.assertEqual(mouser_alt.compare(want, hdr)["verdict"], "differs")
        hdr = {"description": f"{HDR} 1x4 Header Through Hole 2.54mm Right Angle", "category": HDR}
        self.assertEqual(mouser_alt.compare(want, hdr)["verdict"], "close")              # кута в BOM немає — прямий


class FileNameTests(SimpleTestCase):
    """Назви файлів кошторису — з назви кошторису, а не «Mouser-BOM-1-1»."""

    def _name(self, name, tail="Mouser_10pcs", ext="xlsx"):
        from datetime import date

        from suppliers.services import bom
        with mock.patch("suppliers.services.bom.timezone.localdate", return_value=date(2026, 12, 9)):
            return bom.file_name(SimpleNamespace(name=name, pk=7), tail, ext)

    def test_name_with_date_keeps_it(self):
        self.assertEqual(self._name("AoA Anchor Produkt BOM 2026-12-08"),
                         "AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_10pcs.xlsx")
        self.assertEqual(self._name("AoA_Anchor_Produkt_BOM_2026-12-08", "Mouser_prices"),
                         "AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_prices.xlsx")
        self.assertEqual(self._name("Board 08.12.2026", ext="csv"), "Board_08.12.2026_Mouser_10pcs.csv")

    def test_unsafe_characters_and_export_date(self):
        self.assertEqual(self._name('Board v3: "demo"/x?'), "Board_v3_demo_x_Mouser_10pcs_2026-12-09.xlsx")
        self.assertEqual(self._name("   "), "BOM-7_Mouser_10pcs_2026-12-09.xlsx")
        self.assertEqual(self._name("Плата антени"), "Плата_антени_Mouser_10pcs_2026-12-09.xlsx")


class AltTests(_Base):
    def setUp(self):
        super().setUp()
        self.fake.parts += [
            part("603-RC0402FR-074K7L", "RC0402FR-074K7L", "YAGEO", "1/16W 4.7K ohm 1% 0402", RES, stock=500000),
            part("71-CRCW04024K70FKED", "CRCW04024K70FKED", "Vishay", "1/16W 4.7K ohm 1% 0402", RES, stock=50),
            part("667-ERJ-2RKF4701X", "ERJ-2RKF4701X", "Panasonic", "1/10W 4.7K ohm 1% 0402", RES, stock=80000,
                 breaks=((1, "0,08 €"), (100, "0,02 €"))),
            part("603-RC0603JR-074K7L", "RC0603JR-074K7L", "YAGEO", "1/10W 4.7K ohm 5% 0603", RES, stock=900000),
            part("649-68001-104HLF", "68001-104HLF", "Amphenol FCI", "1X4 Header Through Hole 2.54mm", HDR),
            part("517-929834-01-04", "929834-01-04-RK", "3M", "4P SOCKET SINGLE ROW 2.54MM RCPT", HDR),
        ]
        fake = KeywordFake(self.fake.parts)
        patcher = mock.patch("suppliers.services.mouser.requests.request", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = fake
        self.est = self.estimate([
            {"mpn": "MCWR04X4701FTL", "manufacturer": "Multicomp Pro", "description": "Resistor 4,7k 1%, 0402",
             "refs": "R401, R402", "qty_per": 2},
            {"mpn": "2211S-04G", "manufacturer": "Multicomp Pro", "refs": "X303",
             "description": "Pin header 1x4, 2.54 mm, THT (debug UART)", "qty_per": 1},
            {"mpn": "LM358DR", "qty_per": 1},
        ], boards="1, 10, 100")
        self.res, self.hdr = self.est.lines.order_by("position")[:2]

    def kw_calls(self):
        return sum(1 for c in self.fake.calls if c[1] == "/api/v1/search/keyword")

    def test_find_ranks_explains_and_caches(self):
        self.assertEqual(self.res.match, BomLine.NONE)
        r = mouser_alt.find(self.res, boards=[1, 10, 100])
        self.assertEqual(r["need"], 200)
        pns = [p["mouser_pn"] for p in r["parts"]]
        self.assertEqual(pns[0], "603-RC0402FR-074K7L")              # такі самі параметри, у наявності, дешевше
        self.assertEqual(r["parts"][0]["verdict"], "same")
        by = {p["mouser_pn"]: p for p in r["parts"]}
        self.assertEqual(by["71-CRCW04024K70FKED"]["verdict"], "same")
        self.assertLess(pns.index("603-RC0402FR-074K7L"), pns.index("71-CRCW04024K70FKED"))   # 50 шт < 200
        self.assertEqual(by["667-ERJ-2RKF4701X"]["verdict"], "same")    # 1/10 W — більша потужність, не гірше
        self.assertEqual(by["603-RC0603JR-074K7L"]["verdict"], "differs")
        self.assertEqual(r["counts"]["same"], 3)
        self.assertIn("± 1 %", [w["text"] for w in r["want"]])
        calls = len(self.fake.calls)
        self.assertEqual(mouser_alt.find(self.res, boards=[1, 10, 100])["parts"], r["parts"])
        self.assertEqual(len(self.fake.calls), calls)                       # з кешу — без запитів
        self.assertLessEqual(r["calls"], mouser_alt.MAX_QUERIES + 1)

    def test_header_without_mixing_sockets(self):
        r = mouser_alt.find(self.hdr, boards=[100])
        by = {p["mouser_pn"]: p for p in r["parts"]}
        self.assertEqual(by["649-68001-104HLF"]["verdict"], "same")
        self.assertEqual(r["parts"][0]["mouser_pn"], "649-68001-104HLF")
        self.assertNotIn("same", [by[k]["verdict"] for k in by if k.startswith("517-")])
        self.assertTrue(all(p["verdict"] != "same" for p in r["parts"] if "Resistor" in p["description"]))

    def test_ai_equivalents_are_checked_on_mouser(self):
        line = BomLine.objects.create(estimate=self.est, position=9, mpn="MCWR04X4701FTL", refs="R7",
                                      manufacturer="Multicomp Pro", match=BomLine.NONE)
        reply = {"lines": [{"n": 1, "kind": "resistor", "params": {"ohm": 4700, "tol_pct": 1, "package": "0402",
                                                                  "watt": 0.0625},
                            "equivalents": [{"mpn": "RC0402FR-074K7L", "manufacturer": "YAGEO"},
                                            {"mpn": "MADE-UP-123", "manufacturer": "Nobody"}],
                            "queries": ["4.7K ohm 0402"], "note": "MCWR04 = 0402, 4701 = 4,7 кОм, F = 1 %"}]}
        with mock.patch("suppliers.services.ai.call", return_value=(json.dumps(reply), mouser_alt.Decimal("0.0042"))):
            r = mouser_alt.find(line, ai=True, boards=[10])
        self.assertTrue(r["ai"]["used"])
        self.assertEqual(r["ai"]["cost"], "0.0042")
        self.assertTrue(all(w["ai"] for w in r["want"] if w["key"] != "kind"))       # параметри — лише від AI
        by = {p["mouser_pn"]: p for p in r["parts"]}
        self.assertIn("ai", by["603-RC0402FR-074K7L"]["origin"])
        self.assertEqual(by["603-RC0402FR-074K7L"]["verdict"], "same")
        self.assertNotIn("MADE-UP-123", [p["mpn"] for p in r["parts"]])      # вигаданого Mouser не знайшов
        self.assertEqual([e["found"] for e in r["ai"]["equivalents"]], [True, False])
        part_calls = [c for c in self.fake.calls if c[1] == "/api/v1/search/partnumber"]
        self.assertIn("MADE-UP-123", part_calls[-1][3]["SearchByPartRequest"]["mouserPartNumber"])

    def test_ai_failure_does_not_stop_search(self):
        from suppliers.services import ai
        with mock.patch("suppliers.services.ai.call", side_effect=ai.AIError("Немає ключа AI")):
            r = mouser_alt.find(self.res, ai=True, boards=[10])
        self.assertEqual(r["ai"]["error"], "Немає ключа AI")
        self.assertEqual(r["parts"][0]["verdict"], "same")

    def test_obsolete_part_suggested_replacement_first(self):
        obs = BomLine.objects.create(estimate=self.est, position=8, mpn="OLD-4K7", description="Resistor 4.7k 1% 0402",
                                     refs="R8", match=BomLine.EXACT, mouser_pn="71-OLD",
                                     part={"mouser_pn": "71-OLD", "obsolete": True, "replacement": "CRCW04024K70FKED"})
        self.assertIn(obs, mouser_alt.targets(self.est))
        r = mouser_alt.find(obs, boards=[10])
        self.assertEqual(r["parts"][0]["mouser_pn"], "71-CRCW04024K70FKED")   # Mouser радить, є 50 ≥ 10
        self.assertIn("replacement", r["parts"][0]["origin"])

    def test_find_all_proposes_and_take_remembers(self):
        self.client.force_login(self.user)
        work = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        self.assertContains(work, "🔁 Знайти заміну</button>", count=2)                 # обидві «✗ не знайдено»
        self.assertContains(work, "🔁 Знайти заміни (2)")
        url = reverse("admin:suppliers_bomestimate_action", args=[self.est.pk])
        r = self.client.post(url, {"do": "alt_all", "propose": "on"})
        self.assertEqual(r.status_code, 302)
        self.res.refresh_from_db()
        self.hdr.refresh_from_db()
        self.assertEqual((self.res.match, self.res.mouser_pn), (BomLine.SEVERAL, "603-RC0402FR-074K7L"))
        self.assertIn("🔁 заміна", self.res.note)
        self.assertEqual(self.hdr.mouser_pn, "649-68001-104HLF")
        self.assertTrue(self.res.candidates and self.res.candidates[0]["verdict"] in ("same", "close"))
        self.assertFalse(MouserChoice.objects.filter(mpn="MCWR04X4701FTL").exists())   # лише після ✋ людини
        parts_before = sum(1 for c in self.fake.calls if c[1] == "/api/v1/search/partnumber")
        r = self.client.post(url, {"do": "choose", "line": self.res.pk, "mouser_pn": "667-ERJ-2RKF4701X"})
        self.res.refresh_from_db()
        self.assertEqual((self.res.match, self.res.mouser_pn), (BomLine.CHOSEN, "667-ERJ-2RKF4701X"))
        self.assertIn("🔁 заміна для MCWR04X4701FTL: ERJ-2RKF4701X", self.res.note)
        self.assertEqual(self.res.note.count("🔁"), 1)
        self.assertEqual(sum(1 for c in self.fake.calls if c[1] == "/api/v1/search/partnumber"), parts_before)
        self.assertEqual(MouserChoice.objects.get(mpn="MCWR04X4701FTL").mouser_pn, "667-ERJ-2RKF4701X")
        est2 = self.estimate([{"mpn": "MCWR04X4701FTL", "qty_per": 1}])               # наступний BOM — одразу
        self.assertEqual(est2.lines.get().mouser_pn, "667-ERJ-2RKF4701X")

    def test_alt_view_and_rights(self):
        self.client.force_login(self.user)
        url = reverse("admin:suppliers_bomestimate_alt", args=[self.est.pk])
        j = self.client.get(url, {"line": self.res.pk}).json()
        self.assertIsNone(j["result"])
        self.assertIn("0402", [w["text"] for w in j["want"]])
        job = self.client.post(url, {"line": self.res.pk}).json()["job"]
        s = self.client.get(reverse("admin:suppliers_bomestimate_job", args=[self.est.pk, job])).json()
        self.assertEqual(s["status"], "done")
        j = self.client.get(url, {"line": self.res.pk}).json()
        self.assertEqual(j["result"]["parts"][0]["mouser_pn"], "603-RC0402FR-074K7L")
        self.assertTrue(j["result"]["parts"][0]["price_t"])
        self.assertEqual(self.client.post(url, {"line": 999999}).status_code, 404)
        ro = User.objects.create_user("ro", "ro@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        self.client.force_login(ro)
        self.assertIn(self.client.post(url, {"line": self.res.pk}).status_code, (302, 403, 404))

    def test_mouser_excel_for_upload(self):
        """⬇ Excel для mouser.de: перший рядок — назви колонок; знайдене — Mouser №, не знайдене — MPN і виробник."""
        import io

        from openpyxl import load_workbook
        BomLine.objects.create(estimate=self.est, position=7, mpn="DNP-PART", skip=True, match=BomLine.NONE)
        self.client.force_login(self.user)
        r = self.client.get(reverse("admin:suppliers_bomestimate_mouser_xlsx", args=[self.est.pk]), {"boards": 10})
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'filename="{self.est.name.replace(" ", "_")}_Mouser_10pcs_', r["Content-Disposition"])
        rows = list(load_workbook(io.BytesIO(r.content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[0][:5], ("Mouser Part Number", "Quantity", "Customer Part Number",
                                       "Manufacturer Part Number", "Manufacturer"))
        by_mpn = {row[3]: row for row in rows[1:]}
        self.assertEqual(by_mpn["LM358DR"][0], "595-LM358DR")
        self.assertEqual(by_mpn["LM358DR"][1], 10)                                      # кількість — числом
        self.assertEqual(by_mpn["MCWR04X4701FTL"][:2], (None, 20))                     # Mouser шукатиме за MPN
        self.assertEqual(by_mpn["MCWR04X4701FTL"][4], "Multicomp Pro")
        self.assertNotIn("DNP-PART", by_mpn)
        self.assertEqual(self.client.get(reverse("admin:suppliers_bomestimate_mouser_xlsx", args=[self.est.pk]),
                                         {"boards": 7}).status_code, 404)
        csv = self.client.get(reverse("admin:suppliers_bomestimate_csv", args=[self.est.pk]), {"boards": 10})
        self.assertIn("Mouser Part Number,Quantity,Customer Part Number,Manufacturer Part Number", csv.content.decode())
        work = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        self.assertContains(work, "📗 Excel 10 шт")

    def call_tool(self, **args):
        from agent import tools
        from agent.models import AgentTask
        ctx = tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))
        out, err = tools.run(ctx, "mouser_alternatives", args)
        self.assertFalse(err, out)
        return out

    def test_mcp_tool_free_and_estimate_line(self):
        from agent import mcp, toolsets
        self.assertIn("mouser_alternatives", {t["name"] for t in toolsets.tools_for(self.user)})
        self.assertIn("mouser_alternatives", mcp.names(self.user))
        out = self.call_tool(description="Resistor 4,7k 1% 0402", refs="R1", qty=100)
        self.assertIn("[same] 603-RC0402FR-074K7L", out)
        self.assertIn("потрібно 100 шт", out)
        self.assertIn("✗ 0402 → 0603", out)
        out = self.call_tool(estimate=self.est.pk, position=2)
        self.assertIn("[same] 649-68001-104HLF", out)
        self.assertIsNotNone(mouser_alt.cached(self.hdr))                    # людина побачить те саме у вікні 🔁
