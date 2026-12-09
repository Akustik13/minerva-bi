"""✉️ Надіслати листом — BOM і розрахунок Mouser з оцінки BOM (suppliers/services/bom_mail.py)."""
import io
from unittest import mock

from django.urls import reverse
from openpyxl import load_workbook

from suppliers.services import bom_columns, bom_mail
from suppliers.tests_mouser import _Base

ME = "slava@sevskiy.de"


def _sheet(content):
    return list(load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True))


class BomMailTests(_Base):
    def setUp(self):
        super().setUp()
        from email_assistant.models import EmailAccount
        self.est = self.estimate([
            {"mpn": "LM358DR", "manufacturer": "Texas Instruments", "description": "Dual OpAmp", "refs": "U1",
             "qty_per": 1},
            {"mpn": "NOT-ON-MOUSER-1", "manufacturer": "Nobody", "description": "Odd part", "refs": "X1",
             "qty_per": 2},
        ], boards="1, 10")
        self.est.name = "AoA Anchor Produkt BOM 2026-12-08"
        self.est.save(update_fields=["name"])
        self.account = EmailAccount.objects.create(
            user=self.user, email_address=ME, display_name="Slava", smtp_host="smtp.x", smtp_port=587,
            smtp_username=ME, smtp_password="p", imap_username=ME, imap_password="p", is_primary=True,
            signature="<p>Viacheslav<br>Sevskiy GmbH</p>")
        self.client.force_login(self.user)
        self.url = reverse("admin:suppliers_bomestimate_mail", args=[self.est.pk])

    def test_text_in_letter_language(self):
        subject, body = bom_mail.default_text(self.est, "de", ["bom", "estimate"])
        self.assertEqual(subject, "BOM „AoA Anchor Produkt BOM 2026-12-08“ – Kalkulation mit Mouser-Preisen")
        self.assertIn("Guten Tag,", body)
        self.assertIn("• 10 Stk:", body)
        self.assertIn("ohne Preis: 1 Pos.", body)
        self.assertIn("Positionen ohne Preis sind in den Summen nicht enthalten.", body)
        self.assertIn("– BOM – Positionen", body)
        self.assertTrue(body.endswith("Mit freundlichen Grüßen"))
        _s, body = bom_mail.default_text(self.est, "en", [])
        self.assertIn("found on Mouser: 1 · not found: 1", body)
        self.assertNotIn("Attached:", body)
        self.assertEqual(bom_mail.money(1234.5, "de"), "1.234,50")
        self.assertEqual(bom_mail.money(1234.5, "en"), "1,234.50")

    def test_preview(self):
        r = self.client.get(self.url, {"lang": "de", "att": ["bom", "estimate", "upload"], "boards": "10"})
        j = r.json()
        self.assertTrue(j["has_account"])
        self.assertEqual(j["from"], f"Slava <{ME}>")
        self.assertEqual(j["signature"], "Viacheslav\nSevskiy GmbH")
        self.assertEqual([f["name"] for f in j["files"]], [
            "AoA_Anchor_Produkt_BOM_2026-12-08.xlsx", "AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_prices.xlsx",
            "AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_10pcs.xlsx"])
        self.assertTrue(all(f["size"] > 0 for f in j["files"]))

    def test_files_follow_language_and_columns(self):
        bom_columns.save(self.user, estimate=["mpn", "v_total"])
        files = {f["key"]: f for f in bom_mail.files(self.est, self.user, ["bom", "estimate"], "de")}
        rows = _sheet(files["estimate"]["content"])
        self.assertEqual(rows[0][:3], ("MPN", "1 Stk: Summe", "10 Stk: Summe"))
        self.assertIn(("Auflage", "Gesamt", "Währung", "Pro Stück", "Verfügbarkeit"), rows)
        rows = _sheet(files["bom"]["content"])
        self.assertEqual(rows[0], ("Pos.", "Bezeichner", "Menge pro Platine", "MPN", "Hersteller", "Beschreibung",
                                   "Mouser-Nr.", "Hinweis"))
        self.assertEqual({r[3] for r in rows[1:]}, {"LM358DR", "NOT-ON-MOUSER-1"})
        r = self.client.get(reverse("admin:suppliers_bomestimate_bom_xlsx", args=[self.est.pk]), {"lang": "en"})
        self.assertEqual(_sheet(r.content)[0][0], "No.")

    def test_draft_opens_in_compose(self):
        from email_assistant.models import EmailDraft
        r = self.client.post(self.url, {"mode": "draft", "to": "dev@firma.de", "cc": "", "subject": "BOM",
                                        "body": "Hallo", "lang": "de", "att": ["bom", "estimate"], "boards": "10"})
        j = r.json()
        d = EmailDraft.objects.get(account=self.account)
        self.assertEqual(j, {"ok": True, "url": f"/email/compose/?draft={d.pk}"})
        self.assertEqual((d.to_emails, d.subject, d.body), (["dev@firma.de"], "BOM", "Hallo"))
        self.assertEqual([a["name"] for a in d.attachments], [
            "AoA_Anchor_Produkt_BOM_2026-12-08.xlsx", "AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_prices.xlsx"])
        from email_assistant import attachments
        self.addCleanup(attachments.remove_stored, d.attachments)
        self.assertEqual(self.client.get(j["url"]).status_code, 200)

    def test_send_now_and_copy_in_sent(self):
        from email_assistant.models import EmailMessage
        sent = []

        def fake_send(client, to_emails, subject, body_text, **kw):
            sent.append((to_emails, subject, body_text, kw.get("cc_emails"), [a["name"] for a in kw["attachments"]]))
            return {"ok": True, "message_id": "<bom1@sevskiy.de>"}
        with mock.patch("email_assistant.smtp_client.SMTPClient.send", fake_send):
            r = self.client.post(self.url, {"mode": "send", "to": "dev@firma.de; boss@firma.de", "cc": "me@x.de",
                                            "subject": "BOM AoA", "body": "Hallo", "lang": "de",
                                            "att": ["upload"], "boards": "10"})
        self.assertTrue(r.json()["ok"], r.json())
        self.assertEqual(sent, [(["dev@firma.de", "boss@firma.de"], "BOM AoA", "Hallo", ["me@x.de"],
                                 ["AoA_Anchor_Produkt_BOM_2026-12-08_Mouser_10pcs.xlsx"])])
        copy = EmailMessage.objects.get(account=self.account, folder="sent")
        self.assertEqual((copy.subject, copy.message_id), ("BOM AoA", "<bom1@sevskiy.de>"))

    def test_refusals(self):
        with mock.patch("email_assistant.smtp_client.SMTPClient.send") as smtp:
            r = self.client.post(self.url, {"mode": "send", "to": "", "subject": "x", "lang": "de"})
            self.assertEqual((r.status_code, r.json()["error"]), (400, "Кому надіслати? Впишіть адресу."))
            r = self.client.post(self.url, {"mode": "send", "to": "not-an-address", "subject": "x", "lang": "de"})
            self.assertIn("не адреса email", r.json()["error"])
            smtp.assert_not_called()
        with mock.patch("email_assistant.smtp_client.SMTPClient.send", return_value={"ok": False, "error": "535 auth"}):
            r = self.client.post(self.url, {"mode": "send", "to": "a@b.de", "subject": "x", "lang": "de"})
        self.assertEqual(r.json()["error"], "Не надіслано: 535 auth")
        self.account.delete()
        self.assertFalse(self.client.get(self.url, {"lang": "uk"}).json()["has_account"])
        r = self.client.post(self.url, {"mode": "draft", "to": "a@b.de", "subject": "x", "lang": "uk"})
        self.assertIn("немає скриньки", r.json()["error"])

    def test_work_page_has_button(self):
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        self.assertContains(r, "✉️ Надіслати листом")
        self.assertContains(r, 'id="bw-mail"')
