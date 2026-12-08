"""⚖️ JLCPCB чи Mouser (jlcpcb/services/compare.py) і інструменти MCP JLCPCB (agent/tools_jlc.py): пошук Mouser
пачками, порівняння за тією самою кількістю у валюті Minerva, наявність, плата за котушку, «найвигідніше» → «Звідки»,
сторінка майстра, перевірка BOM без збереження, пропозиції на ✓. JLCPCB, jlcpcb.com і Mouser — фейки.

python manage.py test jlcpcb.tests_compare --settings=tabele.settings_test
"""
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from jlcpcb.models import JLCDraft, JLCDraftLine, JLCPartChoice
from jlcpcb.services import compare, parts, wizard
from jlcpcb.tests_wizard import BOM, Base
from suppliers.models import BomEstimate, MouserSettings
from suppliers.services import mouser
from suppliers.tests_mouser import FakeMouser, raw

L = JLCDraftLine


class CompareBase(Base):
    def setUp(self):
        super().setUp()
        from shop.models import ShopSettings
        old = mouser.MIN_INTERVAL
        mouser.MIN_INTERVAL = 0
        self.addCleanup(setattr, mouser, "MIN_INTERVAL", old)
        cfg = MouserSettings.get()
        cfg.search_key = "s-key"
        cfg.save()
        s = ShopSettings.get()
        s.fx_rates = {"USD": "0.9"}                     # 1 USD = 0,90 EUR (валюта Minerva — EUR)
        s.save()
        self.mouser = FakeMouser([
            raw("603-0402WGF1002TCE", "0402WGF1002TCE", "UNI-ROYAL", stock=100000,
                breaks=((1, "0,10 €"), (100, "0,01 €"))),
            raw("81-GRM155R71C104KA8D", "GRM155R71C104KA88D", "Murata", stock=50000,
                breaks=((1, "0,05 €"), (10, "0,02 €"))),
            raw("511-STM32F103C8T6", "STM32F103C8T6", "STMicroelectronics", stock=1000,
                breaks=((1, "5,00 €"), (10, "4,00 €"))),
        ])
        p = mock.patch("suppliers.services.mouser.requests.request", side_effect=self.mouser)
        p.start()
        self.addCleanup(p.stop)

    def matched(self):
        d = self.draft()
        parts.match(d)
        return JLCDraft.objects.get(pk=d.pk)


class CompareTests(CompareBase):
    def test_lookup_batches_numbers_and_uses_jlc_mpn(self):
        d = self.matched()
        res = compare.lookup(d)
        self.assertEqual((res["lines"], res["found"], res["same"]), (4, 3, 3))
        numbers = [c for c in self.mouser.calls if c[1] == "/api/v1/search/partnumber"]
        self.assertEqual(len(numbers), 1)                                  # усі номери — одним запитом
        r = self.line(d, "R1,R2")
        self.assertEqual(r.external["mouser_pn"], "603-0402WGF1002TCE")    # MPN деталі, яку підібрав JLCPCB
        self.assertEqual(r.external["verdict"], "same")
        self.assertTrue(r.external["breaks"])
        self.assertFalse(self.line(d, "D1").external["found"])

    def test_compare_same_quantity_currency_fee_and_stock(self):
        d = self.matched()
        compare.lookup(d)
        res = compare.compare(d, my_parts={})
        self.assertEqual(res["currency"], "EUR")
        rows = {r["refs"]: r for r in res["rows"]}
        r = rows["R1,R2"]
        self.assertEqual(r["need"], 25)                                    # 2 × 10 плат + запас на втрати 0402
        self.assertEqual((r["jlc"]["total"], r["jlc_cost"]), (Decimal("0.01"), Decimal("0.01")))   # Basic — без плати
        self.assertEqual((r["mouser"]["buy"], r["mouser"]["total"]), (100, Decimal("1.00")))  # вигідніший ступінь
        self.assertEqual(r["mouser_cost"], Decimal("3.70"))                # + котушка 3 USD = 2,70 EUR
        self.assertEqual(r["best"], "jlc")
        c = rows["C1"]
        self.assertIsNone(c["jlc"])
        self.assertEqual((c["best"], c["auto"], c["mouser_cost"]), ("mouser", True, Decimal("3.00")))
        u = rows["U1"]                                                     # JLCPCB: на складі 5 з 10
        self.assertFalse(u["jlc"]["ok"])
        self.assertEqual(u["jlc_cost"], Decimal("31.50"))                  # 32 USD + Extended 3 USD
        self.assertEqual((u["best"], u["auto"]), ("mouser", True))         # дорожче, але є на складі
        self.assertEqual(rows["D1"]["best"], "")
        t = res["totals"]
        self.assertEqual((t["jlc"]["total"], t["jlc"]["missing"], t["jlc"]["short"]),
                         (Decimal("31.51"), 2, 1))
        self.assertEqual((t["mouser"]["total"], t["mouser"]["missing"]), (Decimal("49.40"), 1))
        self.assertEqual((t["mix"]["total"], t["mix"]["to_mouser"], t["mix"]["missing"]), (Decimal("45.71"), 2, 1))
        self.assertEqual(res["to_apply"], 2)
        self.assertIn("Найвигідніше", compare.text(res))

    def test_no_rate_is_not_mixed(self):
        from shop.models import ShopSettings
        s = ShopSettings.get()
        s.fx_rates = {}
        s.save()
        d = self.matched()
        compare.lookup(d)
        res = compare.compare(d, my_parts={})
        self.assertIn("USD", res["no_rate"])
        self.assertIsNone(res["rows"][0]["jlc_cost"])

    def test_similar_part_never_moves_by_itself(self):
        d = self.matched()
        compare.lookup(d)
        u = self.line(d, "U1")
        u.external = {**u.external, "verdict": "close"}
        u.save()
        row = next(r for r in compare.compare(d, my_parts={})["rows"] if r["refs"] == "U1")
        self.assertEqual((row["best"], row["auto"]), ("mouser", False))
        out = compare.apply_mix(d)
        self.assertEqual(out["kept"], 1)
        self.assertEqual(self.line(d, "U1").source, L.SRC_JLC)

    def test_apply_mix_sets_sources_and_back(self):
        d = self.matched()
        compare.lookup(d)
        out = compare.apply_mix(d)
        self.assertEqual((out["own"], out["jlc"]), (2, 0))
        self.assertEqual(self.line(d, "C1").source, L.SRC_OWN)
        r = self.line(d, "R1,R2")
        r.source = L.SRC_OWN
        r.save()
        self.assertEqual(compare.apply_mix(d)["jlc"], 1)                    # дешевше в JLCPCB → назад на склад
        self.assertEqual(self.line(d, "R1,R2").source, L.SRC_JLC)

    def test_alternatives_snapshot_keeps_breaks(self):
        d = self.matched()
        c1 = self.line(d, "C1")
        ext = parts._external(c1)
        self.assertEqual((ext["mouser_pn"], ext["verdict"]), ("81-GRM155R71C104KA8D", "same"))
        self.assertTrue(ext["breaks"])

    def test_no_mouser_key(self):
        cfg = MouserSettings.get()
        cfg.search_key = ""
        cfg.save()
        with self.assertRaises(compare.CompareError):
            compare.lookup(self.matched())


class ComparePageTests(CompareBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def act(self, d, **data):
        return self.client.post(reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]), data,
                                HTTP_ACCEPT="application/json")

    def test_compare_and_mix_from_page(self):
        d = self.matched()
        page = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertContains(page, "JLCPCB чи Mouser")
        self.assertContains(page, "Mouser ще не перевірено")
        r = self.act(d, action="compare")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["anchor"], "s-compare")
        page = self.client.get(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        self.assertContains(page, "Застосувати найвигідніше (2 поз.)")
        self.assertRegex(page.content.decode(), r"45[.,]71")
        r = self.act(d, action="mix")
        self.assertIn("на Mouser (📦 свої) — 2", r.json()["message"])
        self.assertEqual(self.line(d, "U1").source, L.SRC_OWN)

    def test_compare_needs_change_right_and_post(self):
        d = self.matched()
        ro = User.objects.create_user("ro", "ro@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        self.client.force_login(ro)
        self.assertNotEqual(self.act(d, action="mix").status_code, 200)
        self.assertEqual(self.line(d, "U1").source, L.SRC_JLC)
        self.client.force_login(self.user)
        r = self.client.get(reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]) + "?action=mix",
                            HTTP_ACCEPT="application/json")
        self.assertEqual(r.status_code, 405)


class MCPTests(CompareBase):
    def ctx(self):
        from agent import tools
        from agent.models import AgentTask
        return tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))

    def call(self, tool, ok=True, **args):
        from agent import tools
        ctx = self.ctx()
        out, err = tools.run(ctx, tool, args)
        self.assertEqual(bool(err), not ok, out)
        return out, ctx

    def proposal(self, ctx):
        from agent.models import AgentProposal
        p = AgentProposal.objects.get(task=ctx.task)
        self.assertEqual(p.kind, AgentProposal.JLC)
        return p

    def test_tools_listed_by_rights(self):
        from agent import mcp, toolsets
        want = {"jlc_search_parts", "jlc_check_bom", "find_jlc_drafts", "get_jlc_draft", "propose_jlc_draft",
                "propose_jlc_part", "propose_jlc_sources", "propose_jlc_compare", "propose_jlc_to_mouser"}
        self.assertTrue(want <= {t["name"] for t in toolsets.tools_for(self.user)})
        self.assertTrue(want <= set(mcp.names(self.user)))
        ro = User.objects.create_user("ro", "ro@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        ro = User.objects.get(pk=ro.pk)
        names = {t["name"] for t in toolsets.tools_for(ro)}
        self.assertFalse({n for n in want if n.startswith("propose_")} & names)

    def test_search_parts(self):
        out, _ = self.call("jlc_search_parts", query="10k 0402", qty=25)
        self.assertIn("C25804", out)
        self.assertIn("на 25 шт", out)
        out, _ = self.call("jlc_search_parts", codes=["C99999", "C1"])
        self.assertIn("APM32F103C8T6", out)
        self.assertIn("Немає в JLCPCB: C1", out)
        out, _ = self.call("jlc_search_parts", query="100nF 0402", where="buy")
        self.assertIn("C77777", out)
        self.call("jlc_search_parts", ok=False)

    def test_check_bom_without_saving(self):
        out, _ = self.call("jlc_check_bom", boards=10, lines=[
            {"value": "10k", "footprint": "0402", "refs": "R1, R2"},
            {"mpn": "GRM155R71C104KA88D", "value": "100nF", "footprint": "0402", "refs": "C1"},
            {"mpn": "STM32F103C8T6", "footprint": "LQFP-48", "refs": "U1"}])
        self.assertIn("C25804", out)
        self.assertIn("Усе з JLCPCB", out)
        self.assertIn("Найвигідніше", out)
        self.assertIn("511-STM32F103C8T6", out)
        self.assertFalse(JLCDraft.objects.exists())                       # нічого не збережено

    def test_check_saved_draft_keeps_it(self):
        d = self.draft()
        out, _ = self.call("jlc_check_bom", draft=d.pk)
        self.assertIn(f"Чернетка #{d.pk}", out)
        self.assertFalse(d.lines.exclude(match=L.PENDING).exists())       # перевірка не зберегла підбір
        self.assertFalse(d.lines.exclude(external={}).exists())

    def test_find_and_get(self):
        d = self.matched()
        compare.lookup(d)
        out, _ = self.call("find_jlc_drafts", query="LNA")
        self.assertIn(f"#{d.pk}", out)
        out, _ = self.call("get_jlc_draft", draft=d.pk)
        self.assertIn("Збережене порівняння з Mouser", out)
        self.assertIn("C25804", out)

    def test_propose_draft_from_lines_and_file(self):
        from agent import decide, files
        _, ctx = self.call("propose_jlc_draft", name="From agent", boards=10, evidence="BOM from customer",
                           lines=[{"mpn": "STM32F103C8T6", "refs": "U1", "footprint": "LQFP-48"}])
        p = self.proposal(ctx)
        self.assertEqual(decide.apply_one(p, self.user), "")
        d = JLCDraft.objects.get(name="From agent")
        self.assertEqual((d.assembly, d.assembly_qty), (True, 10))
        u = d.lines.get()
        self.assertEqual(u.part_code, "C8734")                            # підбір пройшов (без фону в тестах)
        self.assertEqual(u.external["mouser_pn"], "511-STM32F103C8T6")    # і порівняння з Mouser
        up = files.save(self.user, "bom.csv", BOM, "text/csv")
        _, ctx = self.call("propose_jlc_draft", name="From file", boards=10, bom_file=up.ref, mouser=False,
                           evidence="file")
        self.assertEqual(decide.apply_one(self.proposal(ctx), self.user), "")
        self.assertEqual(JLCDraft.objects.get(name="From file").lines.count(), 4)
        self.call("propose_jlc_draft", ok=False, bom_file="upload:999999", evidence="x")

    def test_propose_part_sources_compare_and_mouser(self):
        from agent import decide
        d = self.matched()
        _, ctx = self.call("propose_jlc_part", draft=d.pk, position=self.line(d, "U1").position, code="C99999",
                           evidence="JLCPCB advises")
        self.assertEqual(decide.apply_one(self.proposal(ctx), self.user), "")
        self.assertEqual(self.line(d, "U1").part_code, "C99999")
        self.assertTrue(JLCPartChoice.objects.filter(part_code="C99999").exists())
        _, ctx = self.call("propose_jlc_sources", draft=d.pk, evidence="no LED",
                           changes=[{"position": self.line(d, "D1").position, "source": "none"}])
        self.assertEqual(decide.apply_one(self.proposal(ctx), self.user), "")
        self.assertEqual(self.line(d, "D1").source, L.SRC_NONE)
        _, ctx = self.call("propose_jlc_compare", draft=d.pk, apply_mix=True, evidence="cheaper")
        self.assertEqual(decide.apply_one(self.proposal(ctx), self.user), "")
        self.assertEqual(self.line(d, "C1").source, L.SRC_OWN)
        self.assertTrue(self.line(d, "R1,R2").external.get("found"))
        _, ctx = self.call("propose_jlc_to_mouser", draft=d.pk, evidence="cart")
        self.assertEqual(decide.apply_one(self.proposal(ctx), self.user), "")
        est = BomEstimate.objects.get()
        self.assertTrue(est.lines.filter(mpn="GRM155R71C104KA88D").exists())

    def test_ordered_draft_is_not_changed(self):
        d = self.matched()
        JLCDraft.objects.filter(pk=d.pk).update(status=JLCDraft.ORDERED)
        out, _ = self.call("propose_jlc_part", ok=False, draft=d.pk, position=1, code="C25804", evidence="x")
        self.assertIn("замовлено", out)
        self.call("propose_jlc_part", ok=False, draft=d.pk, position=1, code="nope", evidence="x")

    def test_bad_lines(self):
        self.call("jlc_check_bom", ok=False, lines=[{"refs": "R1"}])
        self.call("jlc_check_bom", ok=False, lines=[{"mpn": "X"}] * (61))


del SimpleUploadedFile, wizard
