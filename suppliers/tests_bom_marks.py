"""Фільтри за значками на сторінці оцінки BOM: ⚠️ мало на складі Mouser, ✋ вибрано вручну, 💡 ступінь ціни,
📦 з нашого складу (admin_mouser.row_marks) і пояснення значків."""
from django.urls import reverse

from suppliers.admin_mouser import row_marks
from suppliers.models import BomLine
from suppliers.services import bom
from suppliers.tests_mouser import _Base


class MarksTests(_Base):
    def test_marks_and_chips(self):
        est = self.estimate([
            {"mpn": "LM358DR", "manufacturer": "Texas Instruments", "refs": "U1", "qty_per": 1},
            {"mpn": "TPS7A2033PDBVR", "manufacturer": "Texas Instruments", "refs": "U2", "qty_per": 1},
            {"mpn": "06033C104KAT2A", "manufacturer": "KYOCERA AVX", "refs": "C1-C6", "qty_per": 6},
        ], boards="1, 10")
        lines = {ln.mpn: ln for ln in est.lines.all()}
        bom.choose(lines["LM358DR"], "595-LM358DR", self.user)
        data = bom.plan(est, save=False)
        marks = {r["line"].mpn: row_marks(r["line"], r["cells"]) for r in data["rows"]}
        self.assertEqual(marks["LM358DR"], ["chosen"])
        self.assertIn("short", marks["TPS7A2033PDBVR"])          # 3 на складі Mouser, на 10 шт треба 10
        self.assertIn("break", marks["06033C104KAT2A"])          # 60 шт по 0,05 дорожче за 100 по 0,02
        self.client.force_login(self.user)
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[est.pk]))
        self.assertContains(r, 'data-f="short"')
        self.assertContains(r, "⚠️ Мало на складі Mouser 1")
        self.assertContains(r, "✋ Вибрано вручну 1")
        self.assertContains(r, "💡 Ступінь ціни 1")
        self.assertNotContains(r, 'data-f="stock"')             # з нашого складу нічого
        self.assertContains(r, "ℹ️ Що означають значки")
        tps = lines["TPS7A2033PDBVR"]
        self.assertRegex(r.content.decode(), rf'id="l{tps.pk}"[^>]*data-f="[^"]*\bshort\b')

    def test_stock_mark(self):
        line = BomLine(match=BomLine.EXACT)
        self.assertEqual(row_marks(line, [{"state": "stock", "from_stock": 5}]), ["stock"])
        self.assertEqual(row_marks(line, [{"state": "ok", "from_stock": 2, "note": ""}]), ["stock"])
        self.assertEqual(row_marks(line, [{"state": "no_price", "note": "без ціни на Mouser"}]), [])
