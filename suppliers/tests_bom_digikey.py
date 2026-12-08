"""🟥 DigiKey для оцінки BOM: suppliers/services/digikey_parts.py (ProductSearch v4 → деталі як у Mouser),
platforms.py, оцінка на кількох платформах (batch), файли для digikey.de, порівняння Mouser ↔ DigiKey («кожну там,
де дешевше»), сторінки й агент / MCP.

python manage.py test suppliers.tests_bom_digikey --settings=tabele.settings_test
"""
import io
from decimal import Decimal
from unittest import mock

from django.urls import reverse

from suppliers.models import BomEstimate, BomLine, MouserChoice
from suppliers.services import bom, bom_compare, digikey_parts, mouser_cart, platforms
from suppliers.services.mouser import MouserError, norm
from suppliers.tests_bom_compare import A_LINES
from suppliers.tests_mouser import Resp, _Base


def var(pn, pkg, breaks, stock=1000, moq=1, std=1, market=False):
    return {"DigiKeyProductNumber": pn, "PackageType": {"Name": pkg},
            "StandardPricing": [{"BreakQuantity": q, "UnitPrice": p, "TotalPrice": q * p} for q, p in breaks],
            "MyPricing": [], "QuantityAvailableforPackageType": stock, "MinimumOrderQuantity": moq,
            "StandardPackage": std, "MarketPlace": market, "MaxQuantityForDistribution": 0,
            **({"Supplier": {"Name": "Seller GmbH"}} if market else {})}


def product(mpn, mfr, variants, status="Active", photo="//mm.digikey.com/Images/x.jpg", lead="6"):
    return {"ManufacturerProductNumber": mpn, "Manufacturer": {"Name": mfr},
            "Description": {"ProductDescription": f"{mpn} short", "DetailedDescription": f"{mpn} detailed text"},
            "ProductUrl": f"https://www.digikey.de/de/products/detail/x/{mpn}/1", "DatasheetUrl": "//ds.example/x.pdf",
            "PhotoUrl": photo, "ProductStatus": {"Status": status}, "Discontinued": status == "Discontinued",
            "EndOfLife": False, "ManufacturerLeadWeeks": lead,
            "Category": {"Name": "Resistors", "ChildCategories": [{"Name": "Chip Resistor - Surface Mount",
                                                                     "ChildCategories": []}]},
            "Classifications": {"RohsStatus": "ROHS3 Compliant", "HtsusCode": "8533.21.0030",
                                "ExportControlClassNumber": "EAR99"},
            "Parameters": [{"ParameterText": "Resistance", "ValueText": "10 kOhms"},
                           {"ParameterText": "Tolerance", "ValueText": "-"}],
            "ProductVariations": variants}


CATALOG = [
    product("CRCW060310K0FKEA", "Vishay Dale", [
        var("541-10.0KHCT-ND", "Cut Tape (CT)", ((1, 0.10), (10, 0.05), (100, 0.02)), stock=90000),
        var("541-10.0KHTR-ND", "Tape & Reel (TR)", ((5000, 0.004),), stock=200000, moq=5000, std=5000),
        var("541-10.0KHDKR-ND", "Digi-Reel®", ((1, 0.10), (10, 0.05), (100, 0.02)), stock=90000),
    ]),
    product("LM358DR", "Texas Instruments", [
        var("296-1014-1-ND", "Cut Tape (CT)", ((1, 0.90), (10, 0.80), (100, 0.70)), stock=4000),
    ]),
    product("TPS7A2033PDBVR", "Texas Instruments", [
        var("296-TPS7A2033CT-ND", "Cut Tape (CT)", ((1, 1.00), (10, 0.95), (100, 0.50)), stock=5000),
    ]),
]


class FakeDigiKey:
    """requests.post для ProductSearch v4 /products/v4/search/keyword."""

    def __init__(self, products=CATALOG):
        self.products = list(products)
        self.calls = []
        self.status = 200

    def __call__(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        if self.status != 200:
            return Resp({"detail": "nope"}, self.status)
        kw = str(json["Keywords"])
        k = norm(kw)
        exact, others = [], []
        for p in self.products:
            pns = [norm(v["DigiKeyProductNumber"]) for v in p["ProductVariations"]]
            mpn = norm(p["ManufacturerProductNumber"])
            if k in pns or k == mpn:
                exact.append(p)
            elif " " in kw and all(w in p["Description"]["DetailedDescription"].lower() for w in kw.lower().split()):
                others.append(p)
            elif " " not in kw and mpn.startswith(k):
                others.append(p)
        return Resp({"ExactMatches": exact, "Products": others[:json.get("Limit", 10)],
                     "ProductsCount": len(exact) + len(others), "SearchLocaleUsed": {"Currency": "EUR", "Site": "DE"}})


class _DK(_Base):
    def setUp(self):
        super().setUp()
        from bots.models import DigiKeyConfig
        cfg = DigiKeyConfig.get()
        cfg.client_id, cfg.client_secret, cfg.locale_currency, cfg.locale_site = "cid", "sec", "EUR", "DE"
        cfg.save()
        old = digikey_parts.MIN_INTERVAL
        digikey_parts.MIN_INTERVAL = 0
        self.addCleanup(setattr, digikey_parts, "MIN_INTERVAL", old)
        self.dk = FakeDigiKey()
        for target, kw in (("suppliers.services.digikey_parts.requests.post", {"side_effect": self.dk}),
                           ("bots.services.digikey.get_token", {"return_value": "tok"})):
            p = mock.patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def dk_estimate(self, lines, boards="1, 10, 100", batch=""):
        est = bom.create(self.user, "Test DK", lines, boards=boards, platform="digikey", batch=batch)
        bom.match(est)
        est.refresh_from_db()
        return est


class ClientTests(_DK):
    def test_part_mapping(self):
        parts = digikey_parts.Client().search_numbers(["CRCW060310K0FKEA"])
        by = {p["mouser_pn"]: p for p in parts}
        self.assertEqual(set(by), {"541-10.0KHCT-ND", "541-10.0KHTR-ND", "541-10.0KHDKR-ND"})
        ct, tr, dkr = by["541-10.0KHCT-ND"], by["541-10.0KHTR-ND"], by["541-10.0KHDKR-ND"]
        self.assertEqual((ct["platform"], ct["mpn"], ct["manufacturer"]), ("digikey", "CRCW060310K0FKEA", "Vishay Dale"))
        self.assertEqual(ct["breaks"], [[1, "0.1"], [10, "0.05"], [100, "0.02"]])
        self.assertEqual((ct["reel"], ct["mult"], ct["min"], ct["stock"]), (False, 1, 1, 90000))
        self.assertEqual((tr["reel"], tr["mult"], tr["min"]), (True, 5000, 5000))
        self.assertTrue(dkr["reel"])
        self.assertEqual(ct["image"], "https://mm.digikey.com/Images/x.jpg")
        self.assertEqual(ct["datasheet"], "https://ds.example/x.pdf")
        self.assertEqual((ct["lead_days"], ct["category"], ct["currency"]), (42, "Chip Resistor - Surface Mount", "EUR"))
        self.assertEqual(ct["params"], {"Resistance": "10 kOhms"})
        self.assertEqual(ct["hts"], {"HTSUS": "8533.21.0030", "ECCN": "EAR99"})
        call = self.dk.calls[0]
        self.assertTrue(call["url"].endswith("/products/v4/search/keyword"))
        self.assertEqual(call["json"]["Keywords"], "CRCW060310K0FKEA")
        self.assertEqual(call["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(call["headers"]["X-DIGIKEY-Client-Id"], "cid")
        digikey_parts.Client().search_numbers(["CRCW060310K0FKEA"])              # з кешу — без запиту
        self.assertEqual(len(self.dk.calls), 1)
        self.assertEqual(digikey_parts.calls_today(), 1)

    def test_exact_and_prefix(self):
        c = digikey_parts.Client()
        self.assertEqual({p["mpn"] for p in c.search_numbers(["296-1014-1-ND"])}, {"LM358DR"})
        self.assertEqual(c.search_numbers(["LM358"]), [])                         # точний — не за початком
        self.assertEqual({p["mpn"] for p in c.search_numbers(["LM358"], exact=False)}, {"LM358DR"})
        self.assertEqual({p["mpn"] for p in c.search_keyword("detailed text", limit=5)},
                         {"CRCW060310K0FKEA", "LM358DR", "TPS7A2033PDBVR"})

    def test_obsolete_and_marketplace(self):
        self.dk.products = [product("OLD1", "X", [var("1-OLD1-ND", "Bulk", ((1, 2.0),), market=True)],
                                    status="Discontinued at Digi-Key")]
        p = digikey_parts.Client().search_numbers(["OLD1"])[0]
        self.assertTrue(p["obsolete"])
        self.assertEqual((p["marketplace"], p["seller"]), (True, "Seller GmbH"))

    def test_errors(self):
        from bots.models import DigiKeyConfig
        self.dk.status = 401
        with self.assertRaises(MouserError) as e:
            digikey_parts.Client().search_numbers(["LM358DR"])
        self.assertEqual(e.exception.code, "bad_key")
        self.dk.status = 429
        with self.assertRaises(MouserError) as e:
            digikey_parts.Client().search_numbers(["TPS7A2033PDBVR"])
        self.assertEqual(e.exception.code, "rate_limited")
        DigiKeyConfig.objects.update(client_id="")
        self.assertFalse(platforms.ready("digikey"))
        self.assertIn("Client ID", platforms.missing("digikey"))
        with self.assertRaises(MouserError) as e:
            digikey_parts.Client().search_numbers(["X123"])
        self.assertEqual(e.exception.code, "no_key")


class EstimateTests(_DK):
    def test_create_many_and_match(self):
        a, b = bom.create_many(self.user, "Board", [dict(x) for x in A_LINES], ["digikey", "mouser"])
        self.assertEqual((a.platform, b.platform), ("mouser", "digikey"))
        self.assertTrue(a.batch and a.batch == b.batch)
        self.assertEqual([s.pk for s in bom.siblings(a)], [b.pk])
        self.assertEqual(b.currency, "EUR")
        bom.match(b)
        b.refresh_from_db()
        lines = {ln.mpn: ln for ln in b.lines.all()}
        crcw = lines["CRCW060310K0FKEA"]
        self.assertEqual(crcw.mouser_pn, "541-10.0KHCT-ND")                       # не котушка для малих кількостей
        self.assertEqual(crcw.part["platform"], "digikey")
        self.assertEqual(lines["06033C104KAT2A"].match, BomLine.NONE)             # на DigiKey немає
        self.assertFalse(any(c["url"].startswith("https://www.mouser") for c in self.dk.calls))
        single = bom.create_many(self.user, "Only", [dict(A_LINES[0])], [])
        self.assertEqual([(e.platform, e.batch) for e in single], [("mouser", "")])

    def test_choice_per_platform(self):
        est = self.dk_estimate([{"mpn": "CRCW060310K0FKEA", "qty_per": 1}])
        ln = est.lines.get()
        bom.choose(ln, "541-10.0KHDKR-ND", self.user)
        self.assertEqual(MouserChoice.objects.get(platform="digikey").mouser_pn, "541-10.0KHDKR-ND")
        m = self.estimate([{"mpn": "CRCW060310K0FKEA", "qty_per": 1}])                # Mouser свого вибору не бере
        self.assertEqual(m.lines.get().mouser_pn, "71-CRCW060310K0FKEA")
        again = self.dk_estimate([{"mpn": "CRCW060310K0FKEA", "qty_per": 1}])
        self.assertEqual(again.lines.get().mouser_pn, "541-10.0KHDKR-ND")
        with self.assertRaises(bom.BomError):
            bom.choose(again.lines.get(), "NOPE-ND", self.user)

    def test_digikey_column_hint(self):
        headers = ["Digi-Key Part Number", "Qty", "Ref"]
        mapping = bom.guess(headers)
        self.assertEqual(mapping.get(0), "digikey")
        lines = bom.rows_to_lines(headers, [["296-1014-1-ND", "1", "U1"]], mapping)
        self.assertEqual(lines[0]["dk_hint"], "296-1014-1-ND")
        est = bom.create(self.user, "H", lines, platform="digikey")
        bom.match(est)
        ln = est.lines.get()
        self.assertEqual((ln.mouser_pn, ln.match), ("296-1014-1-ND", BomLine.EXACT))

    def test_upload_files_for_digikey(self):
        est = self.dk_estimate([dict(x) for x in A_LINES])
        cols, rows = mouser_cart.upload_table(est, 10)
        self.assertEqual([h for _, h, _ in cols][:3], ["Digi-Key Part Number", "Quantity", "Customer Reference"])
        pns = [r[0] for r in rows]
        self.assertIn("541-10.0KHCT-ND", pns)
        lm = est.lines.get(mpn="LM358DR")
        _, only = mouser_cart.upload_table(est, 10, only={lm.pk})
        self.assertEqual([r[0] for r in only], ["296-1014-1-ND"])
        self.assertIn("Digi-Key Part Number,Quantity", mouser_cart.csv_text(est, 10))
        from suppliers.services import bom_columns
        heads = [h for h, _k, _i in bom_columns.estimate_columns(["mouser_pn", "stock"], [1], "en", "digikey")]
        self.assertEqual(heads, ["DigiKey No.", "DigiKey stock"])

    def test_mail_texts_for_digikey(self):
        from suppliers.services import bom_mail
        est = self.dk_estimate([dict(A_LINES[0])])
        subject, body = bom_mail.default_text(est, "en", ["estimate", "upload"], boards=10)
        self.assertIn("DigiKey", subject)
        self.assertNotIn("Mouser", body)
        self.assertIn("digikey.de (BOM Manager)", body)
        files = bom_mail.files(est, self.user, ["estimate", "upload"], "en", boards=10)
        self.assertTrue(all("DigiKey_" in f["name"] for f in files))

    def test_alternatives_search_on_digikey(self):
        from suppliers.services import mouser_alt
        est = self.dk_estimate([{"mpn": "NOTEXIST1", "description": "detailed text", "qty_per": 1}])
        res = mouser_alt.find(est.lines.get(), refresh=True)
        self.assertEqual(res["platform"], "digikey")
        self.assertTrue(res["parts"])
        self.assertTrue(all(p["mouser_pn"].endswith("-ND") for p in res["parts"]))


class CrossCompareTests(_DK):
    def pair(self):
        m = self.estimate([dict(x) for x in A_LINES])
        d = self.dk_estimate([dict(x) for x in A_LINES])
        BomEstimate.objects.filter(pk__in=[m.pk, d.pk]).update(batch="b1")
        m.refresh_from_db()
        d.refresh_from_db()
        return m, d

    def test_cheaper_and_mix(self):
        m, d = self.pair()
        res = bom_compare.compare(m, d, [10])
        self.assertTrue(res["cross"])
        self.assertEqual((res["name_a"], res["name_b"]), ("Mouser", "DigiKey"))
        by = {(r["a"] or r["b"])["mpn"] or (r["a"] or r["b"])["description"]: r for r in res["rows"]}
        self.assertNotIn("part", {r["kind"] for r in res["rows"]})
        self.assertEqual(by["CRCW060310K0FKEA"]["cells"][0]["cheaper"], "b")
        self.assertEqual(by["LM358DR"]["cells"][0]["cheaper"], "a")
        self.assertEqual(by["06033C104KAT2A"]["cells"][0]["cheaper"], "a")        # на DigiKey немає — Mouser
        self.assertIn("Jumper", by)                                               # без MPN — за описом, у парі
        self.assertTrue(by["Jumper"]["a"] and by["Jumper"]["b"])
        t = res["totals"][0]
        mix = t["mix"]
        self.assertLessEqual(mix["total"], t["a"])
        self.assertLessEqual(mix["total"], t["b"])
        self.assertEqual(mix["save_a"], t["a"] - mix["total"])
        crcw, lm = by["CRCW060310K0FKEA"]["cells"][0], by["LM358DR"]["cells"][0]
        self.assertLess(crcw["b_total"], crcw["a_total"])
        self.assertLess(lm["a_total"], lm["b_total"])
        self.assertEqual(mix["total"], t["a"] - (crcw["a_total"] - crcw["b_total"])
                         - sum((c["a_total"] - c["b_total"] for r in res["rows"] for c in r["cells"]
                                if c.get("cheaper") == "b" and r is not by["CRCW060310K0FKEA"]), Decimal(0)))
        self.assertGreater(mix["b"], 0)
        self.assertGreater(mix["a"], 0)
        picks_a, picks_b = bom_compare.pick_lines(res, "a", 10), bom_compare.pick_lines(res, "b", 10)
        self.assertIn(m.lines.get(mpn="LM358DR").pk, picks_a)
        self.assertIn(d.lines.get(mpn="CRCW060310K0FKEA").pk, picks_b)
        self.assertNotIn(d.lines.get(mpn="LM358DR").pk, picks_b)
        text = bom_compare.text(res)
        self.assertIn("кожну там, де дешевше", text)
        self.assertIn("дешевше DigiKey", text)
        sheet = bom_compare.xlsx(res)
        self.assertTrue(sheet.startswith(b"PK"))

    def test_tie_counts_like_files(self):
        """Однакова ціна — на A: у лічильниках «кожну там, де дешевше» так само, як у файлах pick_lines."""
        m, d = self.pair()
        res = bom_compare.compare(m, d, [10])
        c = next(r for r in res["rows"] if r["a"] and r["b"] and r["cells"][0]["cheaper"] == "b")["cells"][0]
        c["b_total"], c["cheaper"] = c["a_total"], None
        mix = bom_compare._mix(res["rows"], 0, None, None)
        got = {}
        for side in "ab":
            ids = set(bom_compare.pick_lines(res, side, 10))
            got[side] = sum(1 for r in res["rows"] if r[side] and ids & set(r[side]["line_ids"]))
        self.assertEqual((mix["a"], mix["b"]), (got["a"], got["b"]))


class PagesTests(_DK):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_new_on_two_platforms(self):
        url = reverse("admin:suppliers_bomestimate_new")
        r = self.client.get(url)
        self.assertContains(r, 'name="platforms" value="digikey" checked')
        r = self.client.post(url, {"name": "Board X", "text": "MPN\tQty\tRef\nLM358DR\t2\tU1,U2\n", "boards": "5",
                                   "platforms": ["mouser", "digikey"]})
        token = r.context["table"]["token"]
        on = {p["key"]: p["on"] for p in r.context["plats"]}
        self.assertEqual(on, {"mouser": True, "digikey": True, "jlcpcb": False})   # JLCPCB — лише якщо вибрати
        cols = {f"col_{c['i']}": c["field"] for c in r.context["table"]["cols"]}
        r = self.client.post(url, {"stage": "create", "token": token, "platforms": ["mouser", "digikey"], **cols})
        ests = list(BomEstimate.objects.filter(name="Board X").order_by("pk"))
        self.assertEqual([e.platform for e in ests], ["mouser", "digikey"])
        self.assertEqual(ests[0].batch, ests[1].batch)
        self.assertTrue(r.url.startswith(reverse("admin:suppliers_bomestimate_work", args=[ests[0].pk])))
        dk = ests[1]
        self.assertEqual(dk.lines.get().mouser_pn, "296-1014-1-ND")             # пошук пройшов (jobs не у фоні)
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[dk.pk]))
        self.assertContains(r, "Деталь DigiKey")
        self.assertContains(r, "⚖️ Порівняти платформи")
        self.assertContains(r, "BOM Manager")
        self.assertNotContains(r, "Створити кошик Mouser")
        self.assertNotContains(r, "📜 Замовлення Mouser")
        r = self.client.get(reverse("admin:suppliers_bomestimate_mouser_xlsx", args=[dk.pk]) + "?boards=5")
        self.assertIn("DigiKey_5pcs", r["Content-Disposition"])
        r = self.client.post(reverse("admin:suppliers_bomestimate_action", args=[dk.pk]), {"do": "cart", "boards": "5"})
        dk.refresh_from_db()
        self.assertFalse(dk.cart_key)
        r = self.client.get(reverse("admin:suppliers_bomestimate_search", args=[dk.pk]) + "?q=LM358DR")
        self.assertEqual(r.json()["parts"][0]["mouser_pn"], "296-1014-1-ND")
        r = self.client.get(reverse("admin:suppliers_bomestimate_changelist") + "?platform=digikey")
        self.assertContains(r, "🟥 DigiKey")

    def test_compare_page_and_pick_file(self):
        from openpyxl import load_workbook
        m = self.estimate([dict(x) for x in A_LINES])
        d = self.dk_estimate([dict(x) for x in A_LINES])
        url = reverse("admin:suppliers_bomestimate_compare")
        r = self.client.get(url + f"?a={d.pk}&b={m.pk}&boards=10")                # різні платформи — їхня сторінка
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("admin:suppliers_bomestimate_platforms"), r["Location"])
        r = self.client.get(r["Location"])
        self.assertEqual([c["est"].pk for c in r.context["res"]["cols"]], [m.pk, d.pk])   # Mouser — перша колонка
        self.assertContains(r, "Порівняння платформ")
        r = self.client.get(url + f"?a={d.pk}&b={m.pk}&boards=10&pair=1")         # «↔ Детально дві оцінки»
        self.assertEqual(r.context["a"].pk, m.pk)
        self.assertContains(r, "🏆 Кожну там, де дешевше")
        self.assertContains(r, "🏆 DigiKey")
        r = self.client.get(url + f"?a={m.pk}&b={d.pk}&keep=1&boards=10&export=pick&side=b&n=10")
        self.assertIn("DigiKey_10pcs_cheaper", r["Content-Disposition"])
        ws = load_workbook(io.BytesIO(r.content)).active
        pns = [row[0] for row in ws.iter_rows(min_row=2, values_only=True)]
        self.assertIn("541-10.0KHCT-ND", pns)
        self.assertNotIn("296-1014-1-ND", pns)
        r = self.client.get(url + f"?a={m.pk}&b={d.pk}&keep=1&export=pick&side=x&n=10")
        self.assertEqual(r.status_code, 404)


class AgentToolTests(_DK):
    def ctx(self):
        from agent import tools
        from agent.models import AgentTask
        return tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))

    def call(self, tool, **args):
        from agent import tools
        out, err = tools.run(self.ctx(), tool, args)
        self.assertFalse(err, out)
        return out

    def test_search_estimate_and_propose(self):
        out = self.call("mouser_search", part_numbers=["LM358DR"], platform="digikey")
        self.assertIn("DigiKey · 🌍 DE · EUR — знайдено", out)
        self.assertIn("296-1014-1-ND", out)
        self.assertIn("пакування Cut Tape (CT)", out)
        out = self.call("estimate_bom", lines=[{"mpn": "LM358DR", "qty_per": 1}, {"mpn": "CRCW060310K0FKEA",
                                                                                 "qty_per": 2}],
                        boards=[10], platforms=["mouser", "digikey"])
        self.assertIn("🟥 DigiKey", out)
        self.assertIn("Де дешевше", out)
        self.assertEqual(BomEstimate.objects.count(), 0)                        # без збереження
        out = self.call("propose_bom_estimate", lines=[{"mpn": "LM358DR", "qty_per": 1}], platforms=["digikey"],
                        evidence="тест")
        from agent.models import AgentProposal
        from agent.tools_mouser import apply
        p = AgentProposal.objects.latest("pk")
        self.assertIn("DigiKey", p.new_value)
        apply(p, self.user)
        est = BomEstimate.objects.get()
        self.assertEqual(est.platform, "digikey")
        self.assertEqual(est.lines.get().mouser_pn, "296-1014-1-ND")
        out = self.call("find_bom_estimates")
        self.assertIn("DigiKey", out)


class CopyToPlatformTests(_DK):
    """Наявна оцінка Mouser → та сама на DigiKey: bom.copy_to, дія списку, «＋ Ще на DigiKey», MCP."""

    def mouser_est(self):
        m = self.estimate([dict(x) for x in A_LINES])
        m.boards, m.spare_pct = "5, 50", 10
        m.save(update_fields=["boards", "spare_pct"])
        return m

    def test_copy_keeps_bom_and_searches_anew(self):
        m = self.mouser_est()
        ln = m.lines.get(mpn="TPS7A2033PDBVR")
        ln.note = "DNP — не ставиться · 🔁 заміна для TPS7A2033PDBVR: X (TI) · Mouser не відповідає: Timeout"
        ln.position = 9
        ln.save(update_fields=["note", "position"])
        d, created = bom.copy_to(m, "digikey", self.user)
        m.refresh_from_db()
        self.assertTrue(created)
        self.assertTrue(m.batch)
        self.assertEqual((d.platform, d.batch, d.name, d.boards, d.spare_pct), ("digikey", m.batch, m.name, "5, 50", 10))
        self.assertEqual(d.currency, "EUR")
        got = {x.mpn: x for x in d.lines.all()}
        self.assertEqual(len(got), m.lines.count())
        self.assertEqual(got["TPS7A2033PDBVR"].position, 9)
        self.assertEqual(got["TPS7A2033PDBVR"].note, "DNP — не ставиться")
        self.assertEqual(got["CRCW060310K0FKEA"].qty_per, Decimal("2"))
        self.assertTrue(all(not x.part and not x.mouser_pn for x in got.values()))
        self.assertEqual([e.pk for e in bom.siblings(m)], [d.pk])
        again, created = bom.copy_to(m, "digikey", self.user)              # уже є — та сама, без дубля
        self.assertEqual((again.pk, created), (d.pk, False))
        self.assertEqual(BomEstimate.objects.filter(batch=m.batch).count(), 2)
        with self.assertRaises(bom.BomError):
            bom.copy_to(m, "mouser", self.user)
        with self.assertRaises(bom.BomError):
            bom.copy_to(m, "ebay", self.user)

    def test_list_action_and_compare(self):
        self.client.force_login(self.user)
        m = self.mouser_est()
        r = self.client.post(reverse("admin:suppliers_bomestimate_changelist"),
                             {"action": "copy_platforms", "_selected_action": [m.pk]})
        d = BomEstimate.objects.get(platform="digikey")
        self.assertTrue(r["Location"].startswith(reverse("admin:suppliers_bomestimate_work", args=[d.pk])))
        self.assertEqual(d.status, BomEstimate.PRICED)                     # пошук пройшов (у тестах — одразу)
        self.assertEqual(d.lines.get(mpn="LM358DR").mouser_pn, "296-1014-1-ND")
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[m.pk]))
        self.assertContains(r, "⚖️ Порівняти платформи")
        self.assertNotContains(r, "Ще на DigiKey")
        res = bom_compare.compare(m, d, [5])
        self.assertTrue(res["cross"])
        # ще раз — нової оцінки немає
        self.client.post(reverse("admin:suppliers_bomestimate_changelist"),
                         {"action": "copy_platforms", "_selected_action": [m.pk, d.pk]})
        self.assertEqual(BomEstimate.objects.count(), 2)

    def test_work_page_button(self):
        self.client.force_login(self.user)
        m = self.mouser_est()
        url = reverse("admin:suppliers_bomestimate_work", args=[m.pk])
        r = self.client.get(url)
        self.assertContains(r, "Ще на DigiKey")
        self.assertContains(r, 'name="platform" value="digikey"')
        act = reverse("admin:suppliers_bomestimate_action", args=[m.pk])
        self.assertEqual(self.client.get(act, {"do": "platform", "platform": "digikey"}).status_code, 405)
        r = self.client.post(act, {"do": "platform", "platform": "digikey"})
        d = BomEstimate.objects.get(platform="digikey")
        self.assertTrue(r["Location"].startswith(reverse("admin:suppliers_bomestimate_work", args=[d.pk])))
        r = self.client.post(act, {"do": "platform", "platform": "digikey"})
        self.assertEqual(r["Location"], reverse("admin:suppliers_bomestimate_work", args=[d.pk]))
        self.assertEqual(BomEstimate.objects.count(), 2)

    def test_mcp(self):
        from agent import tools
        from agent.models import AgentProposal, AgentTask
        from agent.tools_mouser import apply
        m = self.mouser_est()
        ctx = tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))
        out, err = tools.run(ctx, "estimate_bom", {"estimate": m.pk})
        self.assertFalse(err, out)
        self.assertIn("DigiKey", out)
        self.assertIn(f"(оцінка #{m.pk} — ціни Mouser як збережено)", out)
        self.assertEqual(BomEstimate.objects.count(), 1)                    # без збереження
        out, err = tools.run(ctx, "propose_bom_estimate", {"estimate": m.pk, "evidence": "порівняти з DigiKey"})
        self.assertFalse(err, out)
        p = AgentProposal.objects.latest("pk")
        self.assertEqual(p.data, {"action": "copy", "estimate": m.pk, "platforms": ["digikey"]})
        self.assertEqual(apply(p, self.user), "")
        d = BomEstimate.objects.get(platform="digikey")
        self.assertEqual(d.batch, BomEstimate.objects.get(pk=m.pk).batch)
        out, err = tools.run(ctx, "propose_bom_estimate", {"estimate": m.pk, "evidence": "ще раз"})
        self.assertTrue(err)
        self.assertIn("уже є", out)
