"""📄 Документи з сайту → тека замовлення (shop/site_documents.py), перекази в порталі й строк прийняття після
переказу: python manage.py test shop.tests_site_documents --settings=tabele.settings_test"""
import hashlib
import json
import os
import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from api.models import APIKey, Webhook

from . import accounts, customer_data, intake, site_documents
from .models import ShopSiteDocument as D, ShopTransfer
from .tests_payments import StripeTestCase

HOOK_URL = "https://www.example.com/api/shop/webhook.php"


def pdf(text: str) -> bytes:
    return f"%PDF-1.4\n% {text}\n%%EOF\n".encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeDocSite:
    """api/shop/order-documents.php: list і file."""

    def __init__(self):
        self.docs, self.files, self.status, self.calls = [], {}, 200, []

    def add(self, order, kind, data, n, latest=True, day=None, filename=None, minerva_id=""):
        number = {"confirmation": "OC-", "invoice": "CI-"}[kind] + order[3:]
        name = filename or {"confirmation": "Bestellbestaetigung_", "invoice": "Rechnung_"}[kind] + number + ".pdf"
        self.files[sha(data)] = data
        self.docs.append({"order": order, "minerva_id": minerva_id, "kind": kind, "number": number, "filename": name,
                          "title": "x", "receipt": f"{n:032x}",
                          "sent_at": (day or timezone.now()).isoformat(), "sha256": sha(data), "size": len(data),
                          "latest": latest})

    def __call__(self, url, data=None, headers=None, **kw):
        body = json.loads(data)
        self.calls.append((url, body.get("action")))
        r = mock.Mock()
        r.status_code = self.status
        if body.get("action") == "file":
            content = self.files.get(body["sha256"])
            r.status_code = 200 if content is not None and self.status == 200 else 422
            r.iter_content.return_value = [content or b""]
        else:
            r.json.return_value = {"ok": self.status == 200, "version": 1, "documents": self.docs}
        return r


@override_settings(WEBHOOK_RESOLVE_DNS=False)
class SiteDocsCase(StripeTestCase):
    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        over = override_settings(MEDIA_ROOT=self.media)
        over.enable()
        self.addCleanup(over.disable)
        key = APIKey.objects.get(name="site")
        Webhook.objects.create(name="site", url=HOOK_URL, api_key=key, events=["order.created"])
        self.site = FakeDocSite()
        p = mock.patch("shop.transfers.requests.post", side_effect=self.site)
        p.start()
        self.addCleanup(p.stop)

    def order(self, number="WS-D1", method="prepayment"):
        from sales.models import SalesOrder
        r = self.c.post("/api/v1/orders/", {
            "order_number": number, "client": "Firma", "email": "einkauf@firma.de", "addr_country": "DE", "shop": True,
            "payment_method": method, "payment_status": "unpaid", "shipping_cost": "6.90",
            "lines": [{"sku": "AN-1", "qty": 2}], "vat_rate": "19"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return SalesOrder.objects.get(shop_info__site_ref=number)

    def folder(self, o) -> Path:
        return Path(self.media) / "orders" / o.source / o.order_number

    def files(self, o) -> list:
        f = self.folder(o)
        return sorted(os.listdir(f)) if f.is_dir() else []


class SiteDocumentTests(SiteDocsCase):
    def test_sent_documents_go_to_order_folder(self):
        o = self.order()
        sent = timezone.now() - timedelta(days=2)
        self.site.add(o.order_number, "confirmation", pdf("oc"), 1, day=sent)
        self.site.add(o.order_number, "invoice", pdf("ci v1"), 2, latest=False, day=sent)
        self.site.add(o.order_number, "invoice", pdf("ci v2"), 3, day=timezone.now())
        r = site_documents.check_shop(self.shop)
        self.assertEqual((r["new"], r["saved"], r["errors"]), (3, 3, 0))
        day = timezone.localtime(sent).date().isoformat()
        oc, ci = f"Bestellbestaetigung_OC-{o.order_number[3:]}.pdf", f"Rechnung_CI-{o.order_number[3:]}.pdf"
        self.assertEqual(self.files(o), sorted([oc, ci, f"Ersetzt_{day}_{ci}"]))
        self.assertEqual((self.folder(o) / ci).read_bytes(), pdf("ci v2"))
        self.assertAlmostEqual((self.folder(o) / oc).stat().st_mtime, sent.timestamp(), delta=2)
        self.assertEqual(self.site.calls[0], ("https://www.example.com/api/shop/order-documents.php", "list"))
        # портал і кабінет бачать Bestellbestätigung і Rechnung (стара версія — ні)
        names = [(d["kind"], d["name"]) for d in accounts.order_documents(o.shop_info)]
        self.assertEqual(names, [("OC", oc), ("CI", ci)])
        calls = len(self.site.calls)
        r = site_documents.check_shop(self.shop)         # повтор: нічого не завантажує й не дублює
        self.assertEqual((r["new"], r["saved"]), (0, 0))
        self.assertEqual(len(self.site.calls), calls + 1)
        self.assertEqual(D.objects.filter(state=D.SAVED).count(), 3)

    def test_newer_version_later_renames_previous(self):
        o = self.order()
        first = timezone.now() - timedelta(days=3)
        self.site.add(o.order_number, "invoice", pdf("v1"), 1, day=first)
        site_documents.check_shop(self.shop)
        self.site.docs[0]["latest"] = False
        self.site.add(o.order_number, "invoice", pdf("v2"), 2)
        site_documents.check_shop(self.shop)
        ci = f"Rechnung_CI-{o.order_number[3:]}.pdf"
        old = f"Ersetzt_{timezone.localtime(first).date().isoformat()}_{ci}"
        self.assertEqual(self.files(o), sorted([ci, old]))
        self.assertEqual((self.folder(o) / ci).read_bytes(), pdf("v2"))
        self.assertEqual(D.objects.get(receipt_id=f"{1:032x}").saved_as, old)

    def test_same_content_already_in_folder(self):
        o = self.order()
        self.folder(o).mkdir(parents=True)
        (self.folder(o) / "Auftrag.pdf").write_bytes(pdf("oc"))
        self.site.add(o.order_number, "confirmation", pdf("oc"), 1)
        site_documents.check_shop(self.shop)
        self.assertEqual(self.files(o), ["Auftrag.pdf"])
        self.assertEqual(D.objects.get().saved_as, "Auftrag.pdf")
        self.assertNotIn("file", [c[1] for c in self.site.calls])

    def test_name_taken_by_other_file(self):
        o = self.order()
        ci = f"Rechnung_CI-{o.order_number[3:]}.pdf"
        self.folder(o).mkdir(parents=True)
        (self.folder(o) / ci).write_bytes(pdf("from minerva"))
        self.site.add(o.order_number, "invoice", pdf("from site"), 1)
        site_documents.check_shop(self.shop)
        self.assertEqual((self.folder(o) / ci).read_bytes(), pdf("from minerva"))
        self.assertEqual((self.folder(o) / f"Rechnung_CI-{o.order_number[3:]} (2).pdf").read_bytes(), pdf("from site"))

    def test_waiting_until_order_exists(self):
        self.site.add("PO-99999-001", "confirmation", pdf("x"), 1)
        r = site_documents.check_shop(self.shop)
        self.assertEqual(r["waiting"], 1)
        self.assertEqual(D.objects.get().state, D.WAITING)
        o = self.order()
        self.site.docs[0]["order"] = o.order_number
        D.objects.update(order_number=o.order_number)
        site_documents.check_shop(self.shop)
        self.assertEqual(D.objects.get().state, D.SAVED)

    def test_other_minerva_id_not_saved(self):
        o = self.order()
        self.site.add(o.order_number, "confirmation", pdf("x"), 1, minerva_id=str(o.pk + 1000))
        r = site_documents.check_shop(self.shop)
        self.assertEqual(r["errors"], 1)
        self.assertEqual(self.files(o), [])
        self.assertNotIn("file", [c[1] for c in self.site.calls])

    def test_wrong_bytes_from_site(self):
        o = self.order()
        self.site.add(o.order_number, "confirmation", pdf("x"), 1)
        self.site.files[self.site.docs[0]["sha256"]] = pdf("something else")
        r = site_documents.check_shop(self.shop)
        self.assertEqual(r["errors"], 1)
        self.assertEqual(self.files(o), [])
        self.assertEqual(D.objects.get().state, D.ERROR)
        self.assertIn("відбитком", D.objects.get().note)

    def test_deleted_by_person_not_restored(self):
        o = self.order()
        self.site.add(o.order_number, "confirmation", pdf("x"), 1)
        site_documents.check_shop(self.shop)
        for f in self.folder(o).iterdir():
            f.unlink()
        site_documents.check_shop(self.shop)
        self.assertEqual(self.files(o), [])

    def test_clean_drops_bad_entries(self):
        good = {"order": "PO-1-001", "kind": "invoice", "receipt": "a" * 32, "sha256": "b" * 64,
                "filename": "Rechnung_CI-1-001.pdf", "size": 10, "latest": True, "sent_at": "2026-12-08T10:00:00+00:00"}
        bad = [dict(good, kind="agb"), dict(good, filename="../x.pdf"), dict(good, filename="a\\b.pdf"),
               dict(good, size=True), dict(good, size=site_documents.MAX_PDF + 1), dict(good, sha256="z"),
               dict(good, order="PO 1"), good, "x"]
        out = site_documents.clean({"documents": [good] + bad})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["minerva_id"], "")

    def test_site_without_file(self):
        self.site.status = 404
        r = site_documents.check_shop(self.shop)
        self.assertEqual(r["site_errors"], 1)
        self.assertIn("order-documents.php", site_documents.site_lines(self.shop)[0]["error"])

    def test_due_and_run(self):
        self.assertTrue(site_documents.due(self.shop))
        self.assertEqual(len(site_documents.run()), 1)
        self.shop.refresh_from_db()
        self.assertFalse(site_documents.due(self.shop))
        self.assertEqual(site_documents.run(), [])


class PortalPaymentTests(SiteDocsCase):
    def transfer(self, o, state=ShopTransfer.PAID_AUTO):
        return ShopTransfer.objects.create(shop=self.shop, booking_id=f"{o.pk:064x}", order_number=o.order_number,
                                           order=o, booked_on=timezone.localdate(), amount=Decimal("55.81"),
                                           currency="EUR", expected=Decimal("55.81"), state=state)

    def test_portal_shows_transfers(self):
        o = self.order()
        self.transfer(o)
        o = customer_data.order(o.order_number, self.shop)
        data = customer_data.order_detail(o)
        self.assertEqual(len(data["transfers"]), 1)
        t = data["transfers"][0]
        self.assertEqual((t["state"], t["tone"], t["amount"], t["state_label"]),
                         ("paid_auto", "ok", Decimal("55.81"), "Оплачено автоматично"))
        self.assertIsNone(customer_data.order_detail(o, money=False)["transfers"][0]["amount"])
        ShopTransfer.objects.update(state=ShopTransfer.DISMISSED)
        o = customer_data.order(o.order_number, self.shop)
        self.assertEqual(customer_data.order_detail(o)["transfers"], [])

    def test_acceptance_deadline_counts_from_transfer(self):
        from sales.models import SalesOrder
        o = self.order()
        SalesOrder.objects.filter(pk=o.pk).update(payment_status="paid", status="received")
        self.shop.intake_hours = 24
        self.shop.intake_mode = self.shop.INTAKE_PORTAL
        self.shop.save()
        o.shop_info.__class__.objects.filter(pk=o.shop_info.pk).update(created_at=timezone.now() - timedelta(days=5))
        o = SalesOrder.objects.get(pk=o.pk)
        self.assertTrue(intake.waiting(o, self.shop)["overdue"])        # без переказу — від надходження
        self.transfer(o)
        o = SalesOrder.objects.get(pk=o.pk)
        self.assertFalse(intake.waiting(o, self.shop)["overdue"])       # з переказом — від оплати
        self.assertEqual(SalesOrder.objects.filter(intake.overdue_q(self.shop)).count(), 0)


class SiteDocumentAdminTests(SiteDocsCase):
    def setUp(self):
        super().setUp()
        from config.models import SystemSettings
        st = SystemSettings.get()
        st.is_onboarding_complete = True
        st.save()
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.client.force_login(self.admin)

    def test_list_card_and_check_now(self):
        o = self.order()
        self.site.add(o.order_number, "confirmation", pdf("x"), 1)
        url = reverse("admin:shop_shopsitedocument_check")
        self.assertEqual(self.client.get(url).status_code, 403)
        r = self.client.post(url + f"?shop={self.shop.pk}")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(D.objects.get().state, D.SAVED)
        r = self.client.get(reverse("admin:shop_shopsitedocument_changelist"))
        self.assertContains(r, "Документи з сайту")
        self.assertContains(r, o.order_number)
        r = self.client.get(reverse("admin:shop_shop_change", args=[self.shop.pk]))
        self.assertContains(r, 'id="site-documents"')
        self.assertContains(r, "Забрати зараз")

    def test_check_needs_right(self):
        u = User.objects.create_user("viewer", "v@example.com", "x", is_staff=True)
        self.client.force_login(u)
        r = self.client.post(reverse("admin:shop_shopsitedocument_check"))
        self.assertIn(r.status_code, (302, 403))
        self.assertFalse(D.objects.exists())
