"""🔁 Що взято замість оригіналу з BOM (mouser_alt.substitute): колонка на сторінці оцінки, фільтр, Excel, лист,
порівняння, MCP; 🧠 AI для замін під платформу оцінки (Mouser / DigiKey / JLCPCB) і одразу після пошуку JLCPCB.
Mouser і AI імітуються.

python manage.py test suppliers.tests_bom_swaps --settings=tabele.settings_test
"""
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from django.urls import reverse

from suppliers.models import BomLine
from suppliers.services import bom, bom_columns, bom_compare, bom_mail, mouser_alt
from suppliers.tests_mouser import _Base

RES_PART = {"mouser_pn": "603-RC0402JR-074K7L", "mpn": "RC0402JR-074K7L", "manufacturer": "YAGEO",
            "description": "Thick Film Resistors - SMD 1/16W 4.7K ohm 5% 0402",
            "category": "Thick Film Resistors - SMD"}


def line(mpn="", part=None, match="exact", description="", **kw):
    return SimpleNamespace(mpn=mpn, part=part or {}, match=match, skip=kw.get("skip", False), description=description,
                           value="", refs=kw.get("refs", ""), manufacturer="", mouser_hint=kw.get("mouser_hint", ""),
                           dk_hint="", jlc_hint="")


class SubstituteTests(SimpleTestCase):
    def test_same_part_is_not_a_swap(self):
        p = {"mouser_pn": "595-LM358DR", "mpn": "LM358DR", "manufacturer": "TI"}
        self.assertIsNone(mouser_alt.substitute(line("LM358DR", p)))
        self.assertIsNone(mouser_alt.substitute(line("LM358DR")))                    # нічого не знайдено
        self.assertIsNone(mouser_alt.substitute(line("XYZ", p, skip=True)))          # не купуємо

    def test_variant_alt_and_picked(self):
        p = {"mouser_pn": "595-LM358DR", "mpn": "LM358DR", "manufacturer": "Texas Instruments"}
        sw = mouser_alt.substitute(line("LM358D", p))
        self.assertEqual((sw["kind"], sw["verdict"], sw["by"]), ("variant", "", "search"))
        alt = mouser_alt.substitute(line("NE5532", {**p, "mpn": "LM358DT", "manufacturer": "STMicroelectronics"},
                                         match="chosen"))
        self.assertEqual((alt["kind"], alt["by"], alt["orig"]), ("alt", "chosen", "NE5532"))
        self.assertEqual(mouser_alt.swap_text(alt), "LM358DT (STMicroelectronics) — аналог")
        picked = mouser_alt.substitute(line("", RES_PART, description="Resistor 4,7k 5% 0402", match="several"))
        self.assertEqual((picked["kind"], picked["by"]), ("picked", "proposed"))
        self.assertEqual(picked["verdict"], "same")

    def test_alt_verdict_shows_what_differs(self):
        sw = mouser_alt.substitute(line("MCWR04X4701FTL", RES_PART, description="Resistor 4,7k 1%, 0402"))
        self.assertEqual((sw["kind"], sw["verdict"]), ("alt", "differs"))
        self.assertEqual([c["key"] for c in sw["checks"] if c["state"] == "bad"], ["tol"])
        self.assertIn("відрізняється: ± 1 % → ± 5 %", mouser_alt.swap_text(sw))
        self.assertEqual(mouser_alt.swap_text(sw, "en"), "RC0402JR-074K7L (YAGEO) — alternative, differs")
        self.assertEqual(mouser_alt.swap_text(sw, "de"), "RC0402JR-074K7L (YAGEO) — Alternative, weicht ab")

    def test_platform_number_from_bom_is_not_a_swap(self):
        p = {"mouser_pn": "595-LM358DR", "mpn": "LM358DR"}
        self.assertIsNone(mouser_alt.substitute(line("LM358", p, mouser_hint="595-LM358DR")))


class AIPlatformTests(SimpleTestCase):
    def test_prompt_follows_platform(self):
        self.assertIn("mouser.com", mouser_alt.AI_SYSTEM)
        dk = mouser_alt.ai_system("digikey")
        self.assertIn("digikey.com", dk)
        self.assertIn("RES 4.7K OHM", dk)
        self.assertNotIn("mouser.com", dk)
        jlc = mouser_alt.ai_system("jlcpcb")
        self.assertIn("LCSC", jlc)
        self.assertIn("Basic", jlc)
        self.assertTrue(jlc.endswith(mouser_alt.AI_JSON))

    def test_ai_hints_asks_for_the_estimate_platform(self):
        ln = line("MCWR04X4701FTL")
        ln.estimate = SimpleNamespace(platform="digikey")
        reply = {"lines": [{"n": 1, "kind": "resistor", "params": {"ohm": 4700}, "equivalents": [], "queries": []}]}
        with mock.patch("suppliers.services.ai.call", return_value=(json.dumps(reply), Decimal("0.001"))) as call:
            hints, spent = mouser_alt.ai_hints([ln])
        self.assertIn("digikey.com", call.call_args[0][0])
        self.assertEqual(hints[0]["params"]["ohm"], 4700)
        with mock.patch("suppliers.services.ai.call", return_value=(json.dumps(reply), Decimal("0.001"))) as call:
            mouser_alt.ai_hints([ln], platform="jlcpcb")
        self.assertIn("LCSC", call.call_args[0][0])


class SwapPageTests(_Base):
    def setUp(self):
        super().setUp()
        self.est = self.estimate([{"mpn": "LM358DR", "refs": "U1", "qty_per": 1},
                                  {"mpn": "NE5532-OLD", "refs": "U2", "description": "Op amp", "qty_per": 1}])
        self.u1, self.u2 = self.est.lines.order_by("position")
        self.client.force_login(self.user)

    def swap_u2(self):
        bom.choose(self.u2, "511-LM358DT", self.user)
        self.u2.refresh_from_db()

    def test_no_column_without_swaps(self):
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        self.assertNotContains(r, 'class="bw-swap"')
        self.assertNotContains(r, 'data-f="alt"')

    def test_page_column_chip_and_filter(self):
        self.swap_u2()
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        self.assertContains(r, "Оригінал з BOM (MPN · виробник · опис)")
        self.assertContains(r, "🔁 Взято інше 1")
        self.assertContains(r, 'class="bw-swap"')
        self.assertContains(r, "= як у BOM")                                  # U1 — саме та деталь
        self.assertContains(r, " alt\"")                                       # рядок U2 — у фільтрі «alt»
        self.assertContains(r, "✋ вибрали ви")

    def test_excel_mail_compare_and_mcp(self):
        from agent.tools_mouser import _plan_text
        self.swap_u2()
        rows = list(self._sheet(bom_columns.estimate_xlsx(self.est)))
        alt = rows[0].index("Взято замість оригіналу")
        self.assertIsNone(rows[1][alt])
        self.assertEqual(rows[2][alt], "LM358DT (STMicroelectronics) — аналог, схожа — перевірте")
        en = list(self._sheet(bom_columns.estimate_xlsx(self.est, lang="en")))
        self.assertEqual(en[2][en[0].index("Used instead of the original")], "LM358DT (STMicroelectronics) — alternative, similar - check")
        _subject, text = bom_mail.default_text(self.est, "en", [])
        self.assertIn("Used instead of the original in the BOM (1):", text)
        self.assertIn("– 2. U2 NE5532-OLD → LM358DT (STMicroelectronics) — alternative", text)
        self.assertEqual(bom_compare._swap([{"line": self.u2, "part": self.u2.part}])["kind"], "alt")
        self.assertIsNone(bom_compare._swap([{"line": self.u1, "part": self.u1.part}]))
        plan = _plan_text(self.est, bom.plan(self.est, save=False), with_before=False)
        self.assertIn("🔁 замість оригіналу з BOM: LM358DT (STMicroelectronics) — аналог, схожа — перевірте · ✋ вибрали ви", plan)

    @staticmethod
    def _sheet(data):
        import io
        from openpyxl import load_workbook
        return load_workbook(io.BytesIO(data)).active.iter_rows(values_only=True)

    def test_new_column_is_on_for_people_with_saved_choice(self):
        p = self.user.profile
        p.ui_prefs = {**(p.ui_prefs or {}), bom_columns.PREF_KEY: {"estimate": ["mpn", "url"]}}
        p.save(update_fields=["ui_prefs"])
        self.assertEqual(bom_columns.prefs(self.user)["estimate"], ["mpn", "alt", "url"])
        bom_columns.save(self.user, estimate=["mpn"])
        self.assertEqual(bom_columns.prefs(self.user)["estimate"], ["mpn"])        # вимкнули — не повертається


class AltAIStartTests(_Base):
    def test_jlc_auto_alternatives_with_ai(self):
        est = bom.create(self.user, "JLC", [{"mpn": "X1", "qty_per": 1}], boards="10")
        est.platform = "jlcpcb"
        est.save(update_fields=["platform"])
        out = {"found": 0, "several": 0, "none": 1, "errors": 0}
        with mock.patch.object(bom, "match", return_value=out), \
                mock.patch.object(mouser_alt, "targets", return_value=[1]), \
                mock.patch.object(mouser_alt, "ai_ready", return_value=True), \
                mock.patch.object(mouser_alt, "summary_text", return_value="ok"), \
                mock.patch.object(mouser_alt, "find_many", return_value={}) as many:
            bom.start(est, self.user, alt_ai=True)
            self.assertTrue(many.call_args.kwargs["ai"])
            bom.start(est, self.user)
            self.assertFalse(many.call_args.kwargs["ai"])
        with mock.patch.object(bom, "match", return_value=out), \
                mock.patch.object(mouser_alt, "targets", return_value=[1]), \
                mock.patch.object(mouser_alt, "ai_ready", return_value=False), \
                mock.patch.object(mouser_alt, "summary_text", return_value="ok"), \
                mock.patch.object(mouser_alt, "find_many", return_value={}) as many:
            bom.start(est, self.user, alt_ai=True)                       # AI не налаштовано — без нього
            self.assertFalse(many.call_args.kwargs["ai"])

    def test_recalc_and_new_page_pass_the_checkbox(self):
        est = self.estimate([{"mpn": "LM358DR", "qty_per": 1}])
        self.client.force_login(self.user)
        url = reverse("admin:suppliers_bomestimate_action", args=[est.pk])
        with mock.patch.object(mouser_alt, "ai_ready", return_value=True), \
                mock.patch("suppliers.admin_mouser.bom.start", return_value="j1") as start:
            self.client.post(url, {"do": "price", "alt_ai": "on"})
            self.assertTrue(start.call_args.kwargs["alt_ai"])
            self.client.post(url, {"do": "price"})
            self.assertFalse(start.call_args.kwargs["alt_ai"])
            r = self.client.get(reverse("admin:suppliers_bomestimate_new"))
        self.assertContains(r, 'name="alt_ai"')
        self.assertContains(r, "🧠 AI-помічник для замін")
        with mock.patch.object(mouser_alt, "ai_ready", return_value=False):
            r = self.client.get(reverse("admin:suppliers_bomestimate_new"))
        self.assertNotContains(r, 'name="alt_ai"')
        self.assertEqual(BomLine.objects.filter(estimate=est).count(), 1)
