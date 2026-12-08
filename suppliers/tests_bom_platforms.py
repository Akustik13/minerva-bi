"""⚖️ Той самий BOM на 2–3 платформах разом (suppliers/services/bom_compare_many.py), курс у порівнянні
(bom_compare.fx_rate: «Курси валют» → курс DigiKey → онлайн ЄЦБ), 🌍 регіон і валюта цін DigiKey (platforms.REGIONS,
BomEstimate.price_region / price_currency), ✉️ звіт порівняння листом (bom_compare_mail).

python manage.py test suppliers.tests_bom_platforms --settings=tabele.settings_test
"""
import io
from unittest import mock

from django.urls import reverse
from openpyxl import load_workbook

from suppliers.models import BomEstimate
from suppliers.services import bom, bom_compare, bom_compare_mail, bom_compare_many, digikey_parts, platforms
from suppliers.tests_bom_digikey import _DK
from suppliers.tests_bom_jlcpcb import _JL

ME = "slava@sevskiy.de"
LINES = [{"mpn": "LM358DR", "qty_per": 1, "refs": "U1"},
         {"mpn": "0402WGF1002TCE", "qty_per": 2, "refs": "R1, R2"},
         {"mpn": "CRCW060310K0FKEA", "qty_per": 1, "refs": "R3"}]


def _rates(value):
    from shop.models import ShopSettings
    s = ShopSettings.get()
    s.fx_rates = value
    s.save()


class _All(_DK, _JL):
    """Mouser (EUR), DigiKey (EUR) і JLCPCB (USD) — імітації всіх трьох."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(bom_compare, "ONLINE", False)
        p.start()
        self.addCleanup(p.stop)
        _rates({"USD": "0.9"})

    def three(self, boards="10, 100"):
        ests = bom.create_many(self.user, "AoA Anchor", [dict(x) for x in LINES], ["mouser", "digikey", "jlcpcb"],
                               boards=boards)
        for e in ests:
            bom.match(e)
            e.refresh_from_db()
        return ests


class RegionTests(_DK):
    def test_digikey_region_and_currency_in_request(self):
        est = bom.create(self.user, "X", [{"mpn": "LM358DR", "qty_per": 1}], platform="digikey", region="us",
                         price_currency="usd")
        self.assertEqual((est.price_region, est.price_currency, est.currency), ("US", "USD", "USD"))
        bom.match(est)
        h = self.dk.calls[-1]["headers"]
        self.assertEqual((h["X-DIGIKEY-Locale-Site"], h["X-DIGIKEY-Locale-Currency"]), ("US", "USD"))
        de = bom.create(self.user, "Y", [{"mpn": "LM358DR", "qty_per": 1}], platform="digikey")
        bom.match(de)                                                            # інший регіон — свій запит, не кеш
        self.assertEqual(self.dk.calls[-1]["headers"]["X-DIGIKEY-Locale-Site"], "DE")
        self.assertEqual(len(self.dk.calls), 2)
        self.assertEqual(platforms.site("digikey", "US"), "www.digikey.com")
        self.assertEqual(platforms.site("digikey", "UK"), "www.digikey.co.uk")
        self.assertEqual(platforms.site("digikey", "AT"), "www.digikey.at")

    def test_other_platforms_and_bad_values_ignored(self):
        m = bom.create(self.user, "M", [{"mpn": "LM358DR", "qty_per": 1}], region="US", price_currency="USD")
        self.assertEqual((m.price_region, m.price_currency), ("", ""))            # Mouser — регіон акаунта
        d = bom.create(self.user, "D", [{"mpn": "LM358DR", "qty_per": 1}], platform="digikey", region="XX",
                       price_currency="ZZZ")
        self.assertEqual((d.price_region, d.price_currency), ("", ""))
        self.assertEqual(platforms.locale("digikey"), {"region": "DE", "currency": "EUR"})
        self.assertFalse(platforms.regional("mouser"))
        self.assertIn("акаунта", platforms.region_note("mouser"))
        self.assertIn("USD", platforms.region_note("jlcpcb"))

    def test_copy_keeps_region(self):
        d = bom.create(self.user, "D", [{"mpn": "LM358DR", "qty_per": 1}], platform="digikey", region="CH",
                       price_currency="CHF")
        m, _ = bom.copy_to(d, "mouser", self.user)
        self.assertEqual((m.price_region, m.price_currency), ("", ""))
        m.batch = ""
        m.save()
        d2, _ = bom.copy_to(m, "digikey", self.user, region="AT", price_currency="EUR")
        self.assertEqual((d2.price_region, d2.price_currency), ("AT", "EUR"))

    def test_new_page_and_settings(self):
        self.client.force_login(self.user)
        url = reverse("admin:suppliers_bomestimate_new")
        r = self.client.get(url)
        self.assertContains(r, "🌍 Регіон і валюта цін")
        self.assertContains(r, 'name="dk_region"')
        self.assertContains(r, "Search API іншої не приймає")
        r = self.client.post(url, {"text": "MPN\tQty\nLM358DR\t1\n", "boards": "10", "platforms": ["digikey"],
                                   "dk_region": "PL", "dk_currency": "PLN"})
        token = r.context["table"]["token"]
        r = self.client.post(url, {"stage": "create", "token": token, "col_0": "mpn", "col_1": "qty_per",
                                   "platforms": ["digikey"], "dk_region": "PL", "dk_currency": "PLN"})
        est = BomEstimate.objects.get(platform="digikey")
        self.assertEqual((est.price_region, est.price_currency), ("PL", "PLN"))
        self.assertEqual(self.dk.calls[-1]["headers"]["X-DIGIKEY-Locale-Currency"], "PLN")
        work = reverse("admin:suppliers_bomestimate_work", args=[est.pk])
        r = self.client.get(work)
        self.assertContains(r, "PL · PLN")
        self.assertContains(r, 'name="price_region"')
        calls = len(self.dk.calls)
        r = self.client.post(reverse("admin:suppliers_bomestimate_action", args=[est.pk]),
                             {"do": "settings", "boards": "10", "spare_pct": "0", "price_region": "US",
                              "price_currency": "USD"})
        self.assertIn("?job=", r["Location"])                                   # інший регіон — пошук заново
        est.refresh_from_db()
        self.assertEqual((est.price_region, est.price_currency), ("US", "USD"))
        self.assertGreater(len(self.dk.calls), calls)
        self.assertEqual(self.dk.calls[-1]["headers"]["X-DIGIKEY-Locale-Site"], "US")


class RateTests(_All):
    def test_rate_sources(self):
        r, src = bom_compare.fx_rate("USD", "EUR")
        self.assertEqual((r, src), (bom_compare.Decimal("0.9"), "«Курси валют» Minerva"))
        _rates({})
        self.assertEqual(bom_compare.fx_rate("USD", "EUR"), (None, ""))
        ecb = {"date": "2026-12-07", "rates": {"EUR": "1", "USD": "1.25"}, "source": "ЄЦБ"}
        with mock.patch.object(bom_compare, "ONLINE", True), mock.patch("core.fx_online.latest", return_value=ecb):
            r, src = bom_compare.fx_rate("USD", "EUR")
        self.assertEqual(r, bom_compare.Decimal("0.8"))
        self.assertIn("ЄЦБ від 2026-12-07", src)
        from bots.models import DigiKeyPriceSettings
        s = DigiKeyPriceSettings.get()
        s.fx_source, s.fx_manual_rate = s.FX_MANUAL, bom_compare.Decimal("1.10")
        s.currency = "USD"
        s.save()
        r, src = bom_compare.fx_rate("EUR", "USD")                               # свій курс DigiKey
        self.assertEqual((r, src), (bom_compare.Decimal("1.10"), "«Курс для цін DigiKey»"))

    def test_two_way_compare_uses_online_rate(self):
        m, d, j = self.three()
        _rates({})
        ecb = {"date": "2026-12-07", "rates": {"EUR": "1", "USD": "1.25"}}
        with mock.patch.object(bom_compare, "ONLINE", True), mock.patch("core.fx_online.latest", return_value=ecb):
            res = bom_compare.compare(m, j, [10])
        self.assertEqual(res["rate"], bom_compare.Decimal("0.8"))
        self.assertIn("ЄЦБ", res["rate_note"])
        self.assertIsNotNone(res["totals"][0]["mix"])


class ManyTests(_All):
    def test_three_platforms(self):
        m, d, j = self.three()
        res = bom_compare_many.compare(bom_compare_many.order([j, m, d]), [10])
        self.assertEqual([c["platform"] for c in res["cols"]], ["mouser", "digikey", "jlcpcb"])
        self.assertEqual(res["currency"], "EUR")
        self.assertEqual(len(res["rows"]), 3)                                  # той самий MPN — один рядок
        rows = {r["mpn"]: r for r in res["rows"]}
        jlc_only = rows["0402WGF1002TCE"]["cells"][0]
        self.assertEqual(jlc_only["best"], 2)                                  # лише JLCPCB має ціну
        self.assertIn(rows["LM358DR"]["cells"][0]["best"], (0, 1))
        t = res["totals"][0]
        self.assertEqual(sum(t["mix"]["picks"]), 3)
        self.assertEqual(t["mix"]["total"], sum((r["cells"][0]["vals"][r["cells"][0]["best"]]["total"]
                                                 for r in res["rows"]), bom_compare.Decimal(0)))
        jcol = res["cols"][2]
        self.assertEqual((jcol["currency"], jcol["rate"]), ("USD", bom_compare.Decimal("0.9")))
        jl = j.lines.get(mpn="0402WGF1002TCE")
        self.assertEqual(bom_compare_many.pick_lines(res, 2, 10), [jl.pk])
        with self.assertRaises(bom_compare.CompareError):
            bom_compare_many.pick_lines(res, 2, 7)
        out = bom_compare_many.text(res)
        self.assertIn("кожну там, де дешевше", out)
        self.assertIn("JLCPCB: USD → EUR за курсом 0.9000", out)
        ws = load_workbook(io.BytesIO(bom_compare_many.xlsx(res, "de"))).active
        self.assertEqual(ws.title, "Vergleich")
        self.assertIn("Jede Position beim günstigsten Anbieter, EUR", [c.value for c in ws[3] if c.value]
                      + [c.value for c in ws[4] if c.value])
        usd = bom_compare_many.compare([m, d, j], [10], "USD")                  # інша валюта порівняння
        self.assertEqual(usd["currency"], "USD")
        self.assertEqual(usd["cols"][2]["rate"], bom_compare.Decimal(1))

    def test_no_rate_column_left_out(self):
        m, d, j = self.three()
        _rates({})
        res = bom_compare_many.compare([m, j], [10])
        self.assertIsNone(res["cols"][1]["rate"])
        self.assertIsNone(res["totals"][0]["sums"][1])
        self.assertIn("курсу USD → EUR немає", " ".join(res["notes"]))
        self.assertTrue(all(c["best"] != 1 for r in res["rows"] for c in r["cells"]))

    def test_partial_total_is_not_cheapest(self):
        m = bom.create_many(self.user, "Full", [dict(x) for x in LINES], ["mouser"], boards="10")[0]
        j = bom.create_many(self.user, "Part", [dict(LINES[0])], ["jlcpcb"], boards="10")[0]
        for e in (m, j):
            bom.match(e)
            e.refresh_from_db()
        res = bom_compare_many.compare([m, j], [10])
        t = res["totals"][0]
        self.assertGreater(t["gaps"][1], 0)          # у JLCPCB немає позицій, які мають ціну на Mouser
        self.assertNotEqual(t["cheapest"], 1)
        self.assertIsNone(t["mix"]["save"][1])
        self.assertIn("неповна", bom_compare_many.text(res))
        _s, body = bom_compare_mail.default_text(res, "de", [], 10)
        self.assertNotIn("Ersparnis —", body)

    def test_errors(self):
        m, d, j = self.three()
        with self.assertRaises(bom_compare.CompareError):
            bom_compare_many.compare([m], [10])
        with self.assertRaises(bom_compare.CompareError):
            bom_compare_many.compare([m, m], [10])
        self.assertEqual(bom_compare_many.clean_ids("2, #5 x 5;9 11"), [2, 5, 9])


class PageTests(_All):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_page_files_and_links(self):
        m, d, j = self.three()
        url = reverse("admin:suppliers_bomestimate_platforms")
        r = self.client.get(url, {"ids": f"{j.pk},{m.pk},{d.pk}", "boards": "10"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Порівняння платформ")
        self.assertContains(r, "🏆 Кожну позицію там, де дешевше")
        self.assertContains(r, f'name="ids" value="{d.pk}" checked')
        self.assertContains(r, "✉️ Надіслати звіт")
        r = self.client.get(url, {"ids": [str(m.pk), str(j.pk)], "boards": "10", "export": "pick", "col": "1",
                                  "n": "10"})
        self.assertIn("JLCPCB_10pcs_cheaper", r["Content-Disposition"])
        r = self.client.get(url, {"ids": f"{m.pk},{d.pk}", "boards": "10", "export": "xlsx", "lang": "en"})
        self.assertEqual(load_workbook(io.BytesIO(r.content)).active.title, "Comparison")
        r = self.client.get(url, {"ids": f"{m.pk}"})
        self.assertEqual(r.status_code, 302)
        work = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[d.pk]))
        self.assertContains(work, "⚖️ Порівняти платформи (3)")
        self.assertContains(work, f"ids={m.pk}%2C{d.pk}%2C{j.pk}")
        changelist = reverse("admin:suppliers_bomestimate_changelist")
        r = self.client.post(changelist, {"action": "compare_selected", "_selected_action": [m.pk, d.pk, j.pk]})
        self.assertIn(url, r["Location"])

    def test_mail_preview_draft_send(self):
        from email_assistant.models import EmailAccount, EmailDraft
        m, d, j = self.three()
        mail = reverse("admin:suppliers_bomestimate_platforms_mail")
        q = {"ids": f"{m.pk},{d.pk},{j.pk}", "boards": "10", "lang": "de", "att": ["report", "picks"], "n": "10"}
        r = self.client.get(mail, q)
        data = r.json()
        self.assertFalse(data["has_account"])
        self.assertIn("Preisvergleich", data["subject"])
        self.assertIn("jede Position beim günstigsten Anbieter", data["body"])
        names = [f["name"] for f in data["files"]]
        self.assertTrue(any(n.startswith("Compare_") for n in names))
        self.assertTrue(any("JLCPCB_10pcs_cheaper" in n for n in names))
        r = self.client.post(mail, {**q, "mode": "draft", "to": "a@b.de", "subject": "S", "body": "B"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("немає скриньки", r.json()["error"])
        EmailAccount.objects.create(user=self.user, email_address=ME, display_name="Slava", smtp_host="smtp.x",
                                    smtp_port=587, smtp_username=ME, smtp_password="p", imap_username=ME,
                                    imap_password="p", is_primary=True)
        r = self.client.post(mail, {**q, "mode": "draft", "to": "olga@sevskiy.de", "subject": "S", "body": "B"})
        self.assertTrue(r.json()["ok"])
        dr = EmailDraft.objects.get()
        self.assertEqual(dr.to_emails, ["olga@sevskiy.de"])
        self.assertGreaterEqual(len(dr.attachments), 2)
        with mock.patch("email_assistant.smtp_client.SMTPClient.send", return_value={"ok": True}) as smtp, \
                mock.patch("suppliers.services.rfq.store_sent"):
            r = self.client.post(mail, {**q, "mode": "send", "to": "olga@sevskiy.de", "subject": "S", "body": "B"})
        self.assertTrue(r.json()["ok"], r.json())
        self.assertEqual(smtp.call_args.kwargs["to_emails"], ["olga@sevskiy.de"])
        r = self.client.post(mail, {**q, "mode": "send", "to": "", "subject": "S", "body": "B"})
        self.assertIn("Кому надіслати", r.json()["error"])

    def test_mail_text_languages(self):
        m, d, j = self.three()
        res = bom_compare_many.compare([m, d, j], [10])
        subject, body = bom_compare_mail.default_text(res, "en", ["report"], 10)
        self.assertEqual(subject, "BOM “AoA Anchor” – price comparison: Mouser / DigiKey / JLCPCB")
        self.assertIn("Rate: 1 USD = 0.9000 EUR.", body)
        self.assertIn("Attached:", body)
        _s, body = bom_compare_mail.default_text(res, "uk", [], 10)
        self.assertIn("Курс: 1 USD = 0,9000 EUR.", body)

    def test_viewer_cannot_mail(self):
        from django.contrib.auth.models import User
        m, d, j = self.three()
        ro = User.objects.create_user("ro9", "ro9@x.y", "p", is_staff=True)
        ro.profile.role = "readonly"
        ro.profile.save()
        self.client.force_login(ro)
        r = self.client.get(reverse("admin:suppliers_bomestimate_platforms_mail"), {"ids": f"{m.pk},{d.pk}"})
        self.assertIn(r.status_code, (302, 403, 404))


class AgentTests(_All):
    def test_compare_tool_three(self):
        from agent import tools
        from agent.models import AgentTask
        m, d, j = self.three()
        ctx = tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))
        out, err = tools.run(ctx, "compare_bom_estimates", {"estimates": [j.pk, m.pk, d.pk], "boards": [10]})
        self.assertFalse(err, out)
        self.assertIn("кожну там, де дешевше", out)
        self.assertIn("/compare/platforms/?ids=", out)
        out, err = tools.run(ctx, "compare_bom_estimates", {"a": m.pk})
        self.assertTrue(err)

    def test_estimate_tool_region(self):
        from agent import tools
        from agent.models import AgentTask
        ctx = tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction="t"))
        out, err = tools.run(ctx, "estimate_bom", {"lines": [{"mpn": "LM358DR", "qty_per": 1}], "boards": [10],
                                                   "platforms": ["mouser", "digikey"], "region": "US",
                                                   "currency": "USD"})
        self.assertFalse(err, out)
        self.assertEqual(self.dk.calls[-1]["headers"]["X-DIGIKEY-Locale-Site"], "US")
        self.assertIn("Де дешевше: Mouser ↔ DigiKey", out)
        self.assertEqual(BomEstimate.objects.count(), 0)
        self.assertEqual(digikey_parts.Client(site="AT").site, "AT")


class AgentMoreTests(_All):
    """MCP: файли bom: / bomcmp:, ✉️ propose_bom_mail, ⚙️ propose_bom_settings, 🌍 регіон у пошуку."""

    def _ctx(self, text="t"):
        from agent import tools
        from agent.models import AgentTask
        return tools.Context(AgentTask.objects.create(owner=self.user, title="t", instruction=text))

    def test_file_refs(self):
        from django.contrib.auth.models import User

        from agent import files
        m, d, j = self.three()
        _what, rows = files.list_files(self.user, bom=str(d.pk))
        refs = [r["ref"] for r in rows]
        self.assertIn(f"bom:{d.pk}:upload:de:100", refs)
        _n, data, _c = files.open_file(self.user, f"bom:{d.pk}:estimate:en")
        self.assertTrue(data.startswith(b"PK"))
        name, data, _c = files.open_file(self.user, f"bomcmp:{m.pk}.{d.pk}.{j.pk}:report:de:10:EUR")
        self.assertTrue(name.startswith("Compare_"))
        self.assertEqual(load_workbook(io.BytesIO(data)).active.title, "Vergleich")
        name, _d, _c = files.open_file(self.user, f"bomcmp:{m.pk}.{j.pk}:pick1@10:de:10:EUR")
        self.assertIn("JLCPCB_10pcs_cheaper", name)
        for bad in (f"bom:{d.pk}:upload:de", f"bom:{d.pk}:nope:de", f"bomcmp:{m.pk}:report:de:10:EUR",
                    f"bomcmp:{m.pk}.{j.pk}:pick7@10:de:10:EUR"):
            with self.assertRaises(files.FileError, msg=bad):
                files.open_file(self.user, bad)
        stranger = User.objects.create_user("nobody9", "n9@x.y", "p")
        with self.assertRaises(files.FileError):
            files.open_file(stranger, f"bom:{d.pk}:bom:de")

    def test_get_and_compare_show_files_and_region(self):
        from agent import tools
        m, d, j = self.three()
        ctx = self._ctx()
        out, err = tools.run(ctx, "get_bom_estimate", {"estimate": d.pk})
        self.assertFalse(err, out)
        self.assertIn("🌍 DE · EUR", out)
        self.assertIn(f"bom:{d.pk}:upload:de:10", out)
        out, err = tools.run(ctx, "compare_bom_estimates", {"estimates": [m.pk, d.pk, j.pk], "boards": [10]})
        self.assertFalse(err, out)
        self.assertIn(f"bomcmp:{m.pk}.{d.pk}.{j.pk}:report:de:10:", out)
        out, err = tools.run(ctx, "mouser_search", {"part_numbers": ["LM358DR"], "platform": "digikey",
                                                    "region": "CH", "currency": "CHF"})
        self.assertFalse(err, out)
        self.assertEqual(self.dk.calls[-1]["headers"]["X-DIGIKEY-Locale-Site"], "CH")
        self.assertIn("🌍 CH · CHF", out)

    def test_propose_mail(self):
        from agent import decide, tools
        from agent.models import AgentProposal
        from email_assistant.models import EmailAccount, EmailDraft
        m, d, j = self.three()
        ctx = self._ctx("Надішли оцінку на olga@sevskiy.de")
        out, err = tools.run(ctx, "propose_bom_mail", {"estimate": d.pk, "to": ["olga@sevskiy.de"], "lang": "en",
                                                       "attach": ["estimate", "upload"], "boards": 100,
                                                       "important": True})
        self.assertFalse(err, out)
        p = AgentProposal.objects.get(kind=AgentProposal.MAIL)
        self.assertEqual([a["ref"] for a in p.data["attachments"]],
                         [f"bom:{d.pk}:estimate:en", f"bom:{d.pk}:upload:en:100"])
        self.assertTrue(p.data.get("send_options"))
        out, err = tools.run(ctx, "propose_bom_mail", {"estimate": d.pk, "to": ["evil@example.com"]})
        self.assertTrue(err)
        out, err = tools.run(ctx, "propose_bom_mail", {"estimate": d.pk, "to": ["olga@sevskiy.de"],
                                                       "attach": ["upload"]})
        self.assertTrue(err)
        out, err = tools.run(ctx, "propose_bom_mail", {"estimates": [m.pk, d.pk, j.pk], "to": ["olga@sevskiy.de"],
                                                       "attach": ["report", "picks"], "boards": 10,
                                                       "compare_boards": [10]})
        self.assertFalse(err, out)
        p2 = AgentProposal.objects.filter(kind=AgentProposal.MAIL).latest("pk")
        refs = [a["ref"] for a in p2.data["attachments"]]
        self.assertTrue(refs[0].startswith(f"bomcmp:{m.pk}.{d.pk}.{j.pk}:report:de:10:"), refs)
        self.assertTrue(any("@10" in r for r in refs), refs)
        self.assertIn("Preisvergleich", p2.mail_subject)
        EmailAccount.objects.create(user=self.user, email_address=ME, display_name="Slava", smtp_host="smtp.x",
                                    smtp_port=587, smtp_username=ME, smtp_password="p", imap_username=ME,
                                    imap_password="p", is_primary=True)
        self.assertEqual(decide.mail(p2, self.user), "")
        dr = EmailDraft.objects.get()
        self.assertEqual(len(dr.attachments), len(refs))

    def test_propose_settings(self):
        from agent import tools, tools_mouser
        from agent.models import AgentProposal
        m, d, j = self.three()
        ctx = self._ctx()
        out, err = tools.run(ctx, "propose_bom_settings", {"estimate": m.pk, "region": "US", "evidence": "x"})
        self.assertTrue(err)
        out, err = tools.run(ctx, "propose_bom_settings", {"estimate": d.pk, "evidence": "x"})
        self.assertTrue(err)
        out, err = tools.run(ctx, "propose_bom_settings", {"estimate": d.pk, "region": "US", "currency": "USD",
                                                           "boards": [5, 50], "evidence": "клієнт у США"})
        self.assertFalse(err, out)
        p = AgentProposal.objects.get(kind=AgentProposal.MOUSER)
        self.assertIn("заново", p.new_value)
        with mock.patch.object(bom, "start") as start:
            self.assertEqual(tools_mouser.apply(p, self.user), "")
        d.refresh_from_db()
        self.assertEqual((d.price_region, d.price_currency, d.boards), ("US", "USD", "5, 50"))
        start.assert_called_once()
        out, err = tools.run(ctx, "propose_bom_settings", {"estimate": m.pk, "spare_pct": 25, "evidence": "x"})
        self.assertFalse(err, out)
        p = AgentProposal.objects.filter(kind=AgentProposal.MOUSER).latest("pk")
        with mock.patch.object(bom, "start") as start:
            self.assertEqual(tools_mouser.apply(p, self.user), "")
        start.assert_not_called()
        m.refresh_from_db()
        self.assertEqual(m.spare_pct, 25)
