"""⚖️ Порівняння двох оцінок BOM (suppliers/services/bom_compare.py, admin compare_view, дія списку, агент / MCP)
і 🖼 фото деталей у таблиці оцінки."""
from decimal import Decimal

from django.contrib.messages import get_messages
from django.urls import reverse

from suppliers.admin_mouser import picture
from suppliers.models import BomEstimate
from suppliers.services import bom, bom_compare
from suppliers.tests_mouser import _Base

A_LINES = [
    {"mpn": "CRCW060310K0FKEA", "manufacturer": "Vishay", "refs": "R1, R2", "qty_per": 2},
    {"mpn": "LM358DR", "manufacturer": "Texas Instruments", "refs": "U1", "qty_per": 1},
    {"mpn": "06033C104KAT2A", "manufacturer": "KYOCERA AVX", "refs": "C1-C6", "qty_per": 6},
    {"mpn": "TPS7A2033PDBVR", "manufacturer": "Texas Instruments", "refs": "U2", "qty_per": 1},
    {"mpn": "", "description": "Jumper", "refs": "JP1", "qty_per": 1},
]
B_LINES = [
    {"mpn": "CRCW060310K0FKEA", "manufacturer": "Vishay", "refs": "R1-R3", "qty_per": 3},
    {"mpn": "LM358DR", "manufacturer": "Texas Instruments", "refs": "U1", "qty_per": 1},
    {"mpn": "06033C104KAT2A", "manufacturer": "KYOCERA AVX", "refs": "C1, C2, C3, C4, C5, C6", "qty_per": 6},
    {"mpn": "LM358DT", "manufacturer": "STMicroelectronics", "refs": "U2", "qty_per": 1},
    {"mpn": "XYZ-NOT-ON-MOUSER", "manufacturer": "Nobody", "refs": "J1", "qty_per": 1},
]


class CompareTests(_Base):
    def pair(self):
        a = self.estimate(A_LINES)
        b = self.estimate(B_LINES)
        BomEstimate.objects.filter(pk=a.pk).update(name="BG22 rev A")
        BomEstimate.objects.filter(pk=b.pk).update(name="BG24 rev B")
        lm = b.lines.get(mpn="LM358DR")
        bom.choose(lm, "863-LM358DR2G", self.user)          # той самий MPN — інша деталь Mouser
        a.refresh_from_db()
        b.refresh_from_db()
        return a, b

    def test_refs_set(self):
        self.assertEqual(bom_compare.refs_set("R1-R3, c5;C7 R10-12"), {"R1", "R2", "R3", "C5", "C7", "R10", "R11", "R12"})
        self.assertEqual(bom_compare.refs_set(""), set())

    def test_kinds_and_totals(self):
        a, b = self.pair()
        res = bom_compare.compare(a, b)
        self.assertEqual(res["boards"], [1, 10, 100])
        kinds = {((r["a"] or {}).get("mpn") or (r["a"] or {}).get("description"),
                  (r["b"] or {}).get("mpn")): r["kind"] for r in res["rows"]}
        self.assertEqual(kinds[("CRCW060310K0FKEA", "CRCW060310K0FKEA")], "qty")
        self.assertEqual(kinds[("LM358DR", "LM358DR")], "part")
        self.assertEqual(kinds[("06033C104KAT2A", "06033C104KAT2A")], "same")
        self.assertEqual(kinds[("TPS7A2033PDBVR", "LM358DT")], "replaced")      # той самий U2
        self.assertEqual(kinds[("Jumper", None)], "removed")
        self.assertEqual(kinds[(None, "XYZ-NOT-ON-MOUSER")], "added")
        self.assertEqual(res["matched_by_refs"], 1)
        qty = next(r for r in res["rows"] if r["kind"] == "qty")
        self.assertIn("на 1 плату 2 → 3", qty["flags"])
        self.assertIn("позначення + R3", qty["flags"])
        part = next(r for r in res["rows"] if r["kind"] == "part")
        self.assertIn("Mouser 595-LM358DR → 863-LM358DR2G", part["flags"])
        plan_a = {v["boards"]: v["total"] for v in bom.plan(a, save=False)["variants"]}
        plan_b = {v["boards"]: v["total"] for v in bom.plan(b, save=False)["variants"]}
        for t in res["totals"]:
            self.assertEqual(t["a"], plan_a[t["boards"]])
            self.assertEqual(t["b"], plan_b[t["boards"]])
            self.assertEqual(t["diff"], t["b"] - t["a"])
            self.assertEqual(sum((v for _k, v in t["by_kind"]), Decimal(0)), t["diff"])
        self.assertEqual(res["totals"][0]["b_missing"], 1)                     # XYZ немає на Mouser
        text = bom_compare.text(res)
        self.assertIn("🔁 Замінено", text)
        self.assertIn("1 шт: A", text)

    def test_own_runs_and_same_estimate(self):
        a, b = self.pair()
        res = bom_compare.compare(a, b, [5, 50])
        self.assertEqual([t["boards"] for t in res["totals"]], [5, 50])
        with self.assertRaises(bom_compare.CompareError):
            bom_compare.compare(a, a)

    def test_page_action_and_excel(self):
        a, b = self.pair()
        self.client.force_login(self.user)
        url = reverse("admin:suppliers_bomestimate_compare")
        r = self.client.get(url, {"a": b.pk, "b": a.pk})                     # старіша — завжди «було»
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["a"].pk, a.pk)
        self.assertContains(r, "⚖️ Порівняння оцінок BOM")
        self.assertContains(r, "🔁 Замінено 1")
        self.assertContains(r, "➕ Додано 1")
        self.assertContains(r, "Відмінності 5")
        r = self.client.get(url, {"a": b.pk, "b": a.pk, "keep": 1})
        self.assertEqual(r.context["a"].pk, b.pk)
        r = self.client.get(url, {"a": a.pk, "b": b.pk, "export": "xlsx"})
        self.assertEqual(r["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertIn("Compare_BG22_rev_A_vs_BG24_rev_B.xlsx", r["Content-Disposition"])
        from io import BytesIO

        from openpyxl import load_workbook
        ws = load_workbook(BytesIO(r.content)).active
        labels = [row[0] for row in ws.iter_rows(min_row=4, values_only=True) if row and row[0]]
        self.assertIn("🔁 Замінено", labels)
        # дія списку: дві на одній платформі → «було → стало», одна — попередження
        changelist = reverse("admin:suppliers_bomestimate_changelist")
        r = self.client.post(changelist, {"action": "compare_selected", "_selected_action": [b.pk, a.pk]})
        self.assertRedirects(r, f"{url}?a={a.pk}&b={b.pk}", fetch_redirect_response=False)
        r = self.client.post(changelist, {"action": "compare_selected", "_selected_action": [a.pk]})
        self.assertEqual(r.status_code, 302)
        self.assertIn("Виберіть дві оцінки", " ".join(str(m) for m in get_messages(r.wsgi_request)))
        # кнопка на сторінці оцінки
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[a.pk]))
        self.assertContains(r, "⚖️ Порівняти</button>")

    def test_viewer_only_and_missing(self):
        from django.contrib.auth.models import User
        a, b = self.pair()
        ro = User.objects.create_user("ro2", "ro2@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        self.client.force_login(ro)
        r = self.client.get(reverse("admin:suppliers_bomestimate_compare"), {"a": a.pk, "b": b.pk})
        self.assertIn(r.status_code, (403, 404, 302))
        self.client.force_login(self.user)
        r = self.client.get(reverse("admin:suppliers_bomestimate_compare"), {"a": a.pk, "b": 999999})
        self.assertEqual(r.status_code, 404)
        r = self.client.get(reverse("admin:suppliers_bomestimate_compare"), {"a": a.pk, "b": a.pk})
        self.assertRedirects(r, reverse("admin:suppliers_bomestimate_work", args=[a.pk]), fetch_redirect_response=False)


class PictureTests(_Base):
    def test_image_url_is_https_only(self):
        self.assertEqual(bom.image_url({"image": "http://www.mouser.com/images/x.jpg"}),
                         "https://www.mouser.com/images/x.jpg")
        self.assertEqual(bom.image_url({"image": "//www.mouser.com/images/x.jpg"}), "https://www.mouser.com/images/x.jpg")
        for bad in ("javascript:alert(1)", "data:image/png;base64,AAA", 'https://x.y/a".jpg', "ftp://x.y/a.jpg", ""):
            self.assertEqual(bom.image_url({"image": bad}), "", bad)

    def test_work_page_shows_pictures(self):
        est = self.estimate([{"mpn": "LM358DR", "refs": "U1", "qty_per": 1}, {"mpn": "NOPE", "refs": "J1", "qty_per": 1}])
        ln = est.lines.get(mpn="LM358DR")
        ln.part = {**ln.part, "image": "https://www.mouser.com/images/texasinstruments/images/SOIC_8_t.jpg"}
        ln.save(update_fields=["part"])
        self.assertEqual(picture(ln, ln.part)["src"], "https://www.mouser.com/images/texasinstruments/images/SOIC_8_t.jpg")
        self.assertEqual(picture(est.lines.get(mpn="NOPE"), {}), {})
        self.client.force_login(self.user)
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[est.pk]))
        self.assertContains(r, 'class="bw-im" src="https://www.mouser.com/images/texasinstruments/images/SOIC_8_t.jpg"')
        self.assertContains(r, 'referrerpolicy="no-referrer"')
        self.assertContains(r, 'class="bw-pic-none"')

    def test_minerva_product_photo(self):
        from inventory.models import Product
        p = Product.objects.create(sku="AN-TEST-1", name="Antenna", image_url="https://example.com/a.jpg")
        est = self.estimate([{"mpn": "NOPE", "refs": "A1", "qty_per": 1}])
        ln = est.lines.get()
        ln.product = p
        ln.save(update_fields=["product"])
        pic = picture(ln, {})
        self.assertIn(f"/product/{p.pk}/thumb/", pic["src"])
        self.assertFalse(pic["ext"])

    def test_candidates_keep_image(self):
        compact = bom._compact({"mouser_pn": "1", "mpn": "2", "manufacturer": "3", "breaks": [],
                                "image": "https://www.mouser.com/images/a.jpg"})
        self.assertEqual(compact["image"], "https://www.mouser.com/images/a.jpg")


class CompareToolTests(_Base):
    def ctx(self):
        from agent import tools
        from agent.models import AgentTask
        return tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))

    def call(self, tool, **args):
        from agent import tools
        out, err = tools.run(self.ctx(), tool, args)
        self.assertFalse(err, out)
        return out, None

    def test_compare_tool(self):
        from agent import mcp, toolsets
        a = self.estimate(A_LINES)
        b = self.estimate(B_LINES)
        self.assertIn("compare_bom_estimates", {t["name"] for t in toolsets.tools_for(self.user)})
        self.assertIn("compare_bom_estimates", set(mcp.names(self.user)))
        out, _ = self.call("compare_bom_estimates", a=a.pk, b=b.pk, boards=[10])
        self.assertIn("10 шт: A", out)
        self.assertIn("🔁 Замінено", out)
        self.assertIn(f"?a={a.pk}&b={b.pk}&keep=1&boards=10", out)
        from agent import tools
        out, err = tools.run(self.ctx(), "compare_bom_estimates", {"a": a.pk, "b": a.pk})
        self.assertTrue(err)
