"""🛒 Amazon Business → рахунки → Pleo. Amazon і Pleo імітуються (FakeHTTP), мережі немає."""
from __future__ import annotations

import base64
import gzip
import io
import json
import shutil
import tempfile
import zipfile
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlparse

import requests
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounting.amazon import client as amz
from accounting.amazon import pleo as pl
from accounting.amazon import sync
from accounting.models import AmazonInvoiceFile, AmazonPleoSettings, AmazonPurchase
from core.shared_cache import cache

PDF = b"%PDF-1.4\n% test invoice\n%%EOF\n"
TMP_MEDIA = tempfile.mkdtemp(prefix="minerva-amazon-test-")


def zipped(files: dict, gz=True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(name, body)
    data = buf.getvalue()
    return gzip.compress(data) if gz else data


def transaction(tid="T-1", amount="49.90", kind="CHARGE", last4="4821", order="302-1111111-2222222",
                shipment="S1", when=None, payment="Visa"):
    when = when or timezone.now() - timedelta(days=1)
    return {
        "transactionId": tid, "transactionType": kind, "transactionDate": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "amount": {"currencyCode": "EUR", "amount": amount}, "paymentInstrumentType": payment,
        "paymentInstrumentLast4Digits": last4, "invoiceNumber": "DE-INV-1",
        "buyer": {"name": "Max Muster", "email": "max@example.com"},
        "transactionLineItems": [{"orderId": order, "shipmentId": shipment, "orderLineItemId": "L1",
                                  "productTitle": "USB-C Kabel", "itemQuantity": 2,
                                  "merchantLegalName": "Muster Handel GmbH"}],
    }


class Resp:
    def __init__(self, status=200, data=None, content=None):
        self.status_code = status
        self._data = data
        self.content = content if content is not None else (json.dumps(data).encode() if data is not None else b"")

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeHTTP:
    """Amazon (LWA, Reconciliation, Document API, підписане посилання) + Pleo (installations, search, enrich)."""

    def __init__(self):
        self.transactions = [transaction()]
        self.reports = {}            # reportId → processingStatus
        self.document = zipped({"invoice_302.pdf": PDF})
        self.pleo_entries = []
        self.enrich_status = (201, {"data": {"accountingEntryId": "E-1", "receiptStatus": "UPLOADED"}})
        self.enrich_raise = None
        self.calls = []

    # LWA
    def post(self, url, data=None, timeout=None):
        self.calls.append(("token", url))
        return Resp(200, {"access_token": "AT", "expires_in": 3600, "token_type": "bearer"})

    # підписане посилання на файл
    def get(self, url, timeout=None):
        self.calls.append(("file", url))
        return Resp(200, content=self.document)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None, auth=None):
        path = urlparse(url).path
        self.calls.append((method, path, params, json))
        if path == "/reconciliation/2021-01-08/transactions":
            assert headers["x-amz-access-token"] == "AT"
            return Resp(200, {"transactions": self.transactions, "nextPageToken": None})
        if path == "/reports/2021-09-30/reports" and method == "POST":
            rid = f"R{len(self.reports) + 1}"
            self.reports[rid] = "DONE"            # готово до першої перевірки
            return Resp(202, {"reportId": rid})
        if path.startswith("/reports/2021-09-30/reports/"):
            rid = path.rsplit("/", 1)[-1]
            st = self.reports.get(rid, "FATAL")
            data = {"reportId": rid, "processingStatus": st}
            if st == "DONE":
                data["reportDocumentId"] = "D-" + rid
            return Resp(200, data)
        if path.startswith("/reports/2021-09-30/documents/"):
            return Resp(200, {"reportDocumentId": "D", "url": "https://s3.example.com/doc?sig=1",
                              "compressionAlgorithm": "GZIP"})
        if path == "/v1/installations/me":
            assert auth == ("pleo-key", "")
            return Resp(200, {"id": "inst", "resource": "urn:pleo:company:11111111-2222-3333-4444-555555555555"})
        if path == "/v1/accounting-entries:search":
            return Resp(200, {"data": self.pleo_entries, "pagination": {"hasNextPage": False, "endCursor": None}})
        if path == "/v2/accounting-entries:enrich":
            if self.enrich_raise:
                raise self.enrich_raise
            status, data = self.enrich_status
            return Resp(status, data)
        return Resp(404, {"errors": [{"message": "unknown " + path}]})

    def count(self, path):
        return sum(1 for c in self.calls if len(c) > 1 and c[1] == path)

    def last(self, path):
        return [c for c in self.calls if len(c) > 1 and c[1] == path][-1]


def pleo_entry(eid="E-1", minors=4990, when=None, merchant="AMZN Mktp DE*AB12C", receipts=()):
    when = when or timezone.now() - timedelta(days=1)
    return {"id": eid, "transactionValue": {"currency": "EUR", "minors": minors},
            "performedAt": when.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "merchant": {"name": merchant},
            "receiptIds": list(receipts), "status": "COMPLETED", "family": "CARD_PURCHASE"}


@override_settings(MEDIA_ROOT=TMP_MEDIA)
class _Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP_MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        sync.BACKGROUND = False
        self.http = FakeHTTP()
        AmazonPleoSettings.objects.update_or_create(pk=1, defaults=dict(
            amazon_enabled=True, amazon_client_id="amzn1.application-oa2-client.x", amazon_client_secret="sec",
            amazon_refresh_token="Atzr|x", pleo_enabled=True, pleo_api_key="pleo-key"))

    def run_once(self):
        return sync.run(force=True, session=self.http)


class UnpackTests(TestCase):
    def test_gzip_zip_pdf(self):
        files = amz.unpack(zipped({"a.pdf": PDF, "b.pdf": PDF + b"2"}), "GZIP")
        self.assertEqual([n for n, _ in files], ["a.pdf", "b.pdf"])
        self.assertTrue(files[0][1].startswith(b"%PDF"))

    def test_plain_pdf_and_zip_without_gzip(self):
        self.assertEqual(amz.unpack(PDF), [("invoice.pdf", PDF)])
        self.assertEqual(len(amz.unpack(zipped({"x.pdf": PDF}, gz=False), None)), 1)

    def test_error_inside_zip(self):
        blob = zipped({"error.json": json.dumps({"errorMessage": "Invoice not available", "errorCode": "CLIENT_ERROR"})})
        with self.assertRaisesMessage(amz.AmazonError, "Invoice not available"):
            amz.unpack(blob, "GZIP")

    def test_garbage(self):
        with self.assertRaises(amz.AmazonError):
            amz.unpack(b"hello")


class ParseTests(TestCase):
    def test_fields(self):
        p = amz.parse(transaction(amount="12.5"))
        self.assertEqual(p["amount"], Decimal("12.50"))
        self.assertEqual(p["card_last4"], "4821")
        self.assertEqual(p["order_ids"], "302-1111111-2222222")
        self.assertEqual(p["pairs"], [("302-1111111-2222222", "S1")])
        self.assertIn("2 × USB-C Kabel", p["title"])
        self.assertEqual(p["seller"], "Muster Handel GmbH")

    def test_without_id(self):
        self.assertIsNone(amz.parse({"transactionType": "CHARGE"}))


class MatchTests(TestCase):
    def purchase(self, amount="49.90", days_ago=1):
        return AmazonPurchase(amount=Decimal(amount), currency="EUR", date=timezone.now() - timedelta(days=days_ago))

    def entries(self, *raw):
        return [pl.entry_view(e) for e in raw]

    def test_same_amount_amazon_close_date(self):
        e, why = pl.match(self.purchase(), self.entries(pleo_entry(), pleo_entry("E-2", minors=4991)),
                          days=3, used=set())
        self.assertEqual(e["id"], "E-1")
        self.assertEqual(why, "")

    def test_other_merchant_or_far_date(self):
        far = timezone.now() - timedelta(days=20)
        e, _ = pl.match(self.purchase(), self.entries(pleo_entry(merchant="Conrad"), pleo_entry(when=far)),
                        days=3, used=set())
        self.assertIsNone(e)

    def test_receipt_already_there(self):
        e, why = pl.match(self.purchase(), self.entries(pleo_entry(receipts=["r1"])), days=3, used=set())
        self.assertIsNone(e)
        self.assertIn("вже має чек", why)

    def test_two_identical_not_guessed(self):
        when = timezone.now() - timedelta(days=1)
        e, why = pl.match(self.purchase(), self.entries(pleo_entry(when=when), pleo_entry("E-2", when=when)),
                          days=3, used=set())
        self.assertIsNone(e)
        self.assertIn("дві однакові", why)

    def test_used_entry_skipped(self):
        e, _ = pl.match(self.purchase(), self.entries(pleo_entry()), days=3, used={"E-1"})
        self.assertIsNone(e)


class FlowTests(_Base):
    def test_full_flow_purchase_pdf_pleo(self):
        self.http.pleo_entries = [pleo_entry()]
        self.run_once()                               # покупка + запит рахунку
        p = AmazonPurchase.objects.get()
        self.assertEqual(p.invoice_state, "wait")
        self.assertEqual(p.docs[0]["state"], sync.REQUESTED)
        body = self.http.last("/reports/2021-09-30/reports")[3]
        self.assertEqual(body["reportType"], "GET_AB_INVOICE_PDF")
        self.assertEqual(body["reportOptions"], {"orderId": "302-1111111-2222222", "shipmentId": "S1",
                                                 "documentType": "Invoice"})
        self.assertEqual(self.http.count("/v2/accounting-entries:enrich"), 0)

        self.run_once()                               # PDF готовий → Pleo
        p.refresh_from_db()
        self.assertEqual(p.invoice_state, "done")
        f = AmazonInvoiceFile.objects.get(purchase=p)
        with f.file.open("rb") as fh:
            self.assertEqual(fh.read(), PDF)
        self.assertTrue(f.file.name.startswith("accounting/amazon/"))
        self.assertEqual(p.pleo_state, AmazonPurchase.P_SENT)
        self.assertEqual(p.pleo_entry_id, "E-1")
        _, _, params, body = self.http.last("/v2/accounting-entries:enrich")
        self.assertEqual(params["amount"], 4990)
        self.assertEqual(params["currency"], "EUR")
        self.assertEqual(params["card_last_four_digits"], "4821")
        self.assertEqual(params["merchant_name"], "AMZN Mktp DE*AB12C")
        self.assertEqual(base64.b64decode(body["receipts"][0]), PDF)
        self.assertEqual(AmazonPleoSettings.get().pleo_company_id, "11111111-2222-3333-4444-555555555555")

        self.run_once()                               # повтор — нічого вдруге
        self.assertEqual(self.http.count("/v2/accounting-entries:enrich"), 1)
        self.assertEqual(AmazonPurchase.objects.count(), 1)

    def test_unknown_answer_not_retried(self):
        self.http.pleo_entries = [pleo_entry()]
        self.http.enrich_raise = requests.Timeout()
        self.run_once()
        self.run_once()
        p = AmazonPurchase.objects.get()
        self.assertEqual(p.pleo_state, AmazonPurchase.P_ERROR)
        self.assertIn("Невідомо", p.pleo_note)
        self.http.enrich_raise = None
        self.run_once()
        self.assertEqual(self.http.count("/v2/accounting-entries:enrich"), 1)

    def test_receipt_inbox_and_accepted_states(self):
        self.http.pleo_entries = [pleo_entry()]
        self.http.enrich_status = (200, {"data": {"receiptStatus": "ADDED_TO_RECEIPT_INBOX"}})
        self.run_once()
        self.run_once()
        self.assertEqual(AmazonPurchase.objects.get().pleo_state, AmazonPurchase.P_INBOX)

    def test_no_pleo_entry_waits_then_not_found(self):
        self.run_once()
        self.run_once()
        p = AmazonPurchase.objects.get()
        self.assertEqual(p.pleo_state, AmazonPurchase.P_WAIT)
        AmazonPurchase.objects.filter(pk=p.pk).update(pleo_since=timezone.now() - timedelta(days=30))
        self.run_once()
        p.refresh_from_db()
        self.assertEqual(p.pleo_state, AmazonPurchase.P_NOT_FOUND)
        sync.pleo_again(AmazonPurchase.objects.all())
        p.refresh_from_db()
        self.assertEqual(p.pleo_state, AmazonPurchase.P_WAIT)

    def test_refund_and_other_card_not_for_pleo(self):
        s = AmazonPleoSettings.get()
        s.pleo_cards = "1111"
        s.save()
        self.http.transactions = [transaction("T-1"), transaction("T-2", amount="-10.00", kind="REFUND"),
                                  transaction("T-3", payment="Pay by Invoice", last4="")]
        self.run_once()
        states = dict(AmazonPurchase.objects.values_list("transaction_id", "pleo_state"))
        self.assertEqual(states, {"T-1": "na", "T-2": "na", "T-3": "na"})
        refund_body = [c[3] for c in self.http.calls if len(c) > 3 and c[1] == "/reports/2021-09-30/reports"
                       and c[3] and c[3]["reportOptions"]["documentType"] == "Credits"]
        self.assertEqual(len(refund_body), 1)

    def test_fatal_report_retries_later_then_gives_up(self):
        self.run_once()
        p = AmazonPurchase.objects.get()
        orig = self.http.request

        def fatal(method, url, **kw):
            if "/reports/2021-09-30/reports/" in url:
                self.http.calls.append((method, urlparse(url).path, None, None))
                return Resp(200, {"processingStatus": "FATAL"})
            return orig(method, url, **kw)

        self.http.request = fatal
        self.run_once()
        p.refresh_from_db()
        self.assertEqual(p.docs[0]["state"], sync.RETRY)
        self.assertFalse(sync.invoice_work())              # повтор — лише через RETRY_HOURS
        for _ in range(sync.MAX_TRIES):
            docs = p.docs
            docs[0]["at"] = (timezone.now() - timedelta(hours=sync.RETRY_HOURS + 1)).isoformat()
            AmazonPurchase.objects.filter(pk=p.pk).update(docs=docs)
            self.run_once()
            self.run_once()
            p.refresh_from_db()
        self.assertEqual(p.invoice_state, "none")
        self.assertTrue(p.invoice_note)

    def test_no_duplicate_purchases_and_since_reset(self):
        self.run_once()
        self.run_once()
        self.assertEqual(AmazonPurchase.objects.count(), 1)
        self.assertIsNotNone(AmazonPleoSettings.get().synced_until)

    def test_cron_if_due_respects_disabled(self):
        AmazonPleoSettings.objects.filter(pk=1).update(amazon_enabled=False)
        self.assertFalse(sync.due(AmazonPleoSettings.get()))
        call_command("amazon_invoices", "--if-due")
        self.assertIsNotNone(AmazonPleoSettings.get().cron_seen_at)
        self.assertEqual(AmazonPurchase.objects.count(), 0)

    def test_bad_keys_message(self):
        def bad_post(url, data=None, timeout=None):
            return Resp(400, {"error": "invalid_grant", "error_description": "The request has an invalid grant"})
        self.http.post = bad_post
        res = self.run_once()
        self.assertFalse(res["ok"])
        self.assertIn("invalid grant", AmazonPleoSettings.get().last_note)


def person(username, role="manager", superuser=False):
    if superuser:
        return User.objects.create_superuser(username, f"{username}@x.y", "p")
    user = User.objects.create_user(username, f"{username}@x.y", "p", is_staff=True)
    user.profile.role = role
    user.profile.save()
    return User.objects.get(pk=user.pk)


class AdminTests(_Base):
    def setUp(self):
        super().setUp()
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.admin = person("boss", superuser=True)
        self.client.force_login(self.admin)

    def test_settings_page_hides_keys(self):
        r = self.client.get("/admin/accounting/amazonpleosettings/1/change/")
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Atzr|x")
        self.assertNotContains(r, "pleo-key")
        self.assertContains(r, "🔌 Перевірити зв’язок")

    def test_check_and_run_need_post(self):
        self.assertEqual(self.client.get("/admin/accounting/amazonpleosettings/check/").status_code, 405)
        self.assertEqual(self.client.get("/admin/accounting/amazonpleosettings/run/").status_code, 405)

    def test_purchase_list_and_actions(self):
        self.http.pleo_entries = []
        sync.run(force=True, session=self.http)
        p = AmazonPurchase.objects.get()
        r = self.client.get("/admin/accounting/amazonpurchase/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "USB-C Kabel")
        self.assertContains(r, "order-details?orderID=302-1111111-2222222")
        r = self.client.post("/admin/accounting/amazonpurchase/", {
            "action": "action_pleo_skip", "_selected_action": [p.pk]})
        self.assertEqual(r.status_code, 302)
        p.refresh_from_db()
        self.assertEqual(p.pleo_state, AmazonPurchase.P_SKIP)
        self.assertEqual(self.client.get(f"/admin/accounting/amazonpurchase/{p.pk}/change/").status_code, 200)

    def test_manager_cannot_open_settings(self):
        self.client.force_login(person("mgr", role="manager"))
        r = self.client.get("/admin/accounting/amazonpleosettings/1/change/")
        self.assertIn(r.status_code, (302, 403))
        r = self.client.post("/admin/accounting/amazonpleosettings/run/")
        self.assertIn(r.status_code, (302, 403))


class OAuthTests(_Base):
    def setUp(self):
        super().setUp()
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        AmazonPleoSettings.objects.filter(pk=1).update(amazon_app_id="amzn1.sp.solution.abc", amazon_refresh_token="")
        self.client.force_login(person("boss", superuser=True))

    def start(self):
        r = self.client.get("/accounting/amazon/oauth/start/")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r["Location"].startswith("https://www.amazon.de/b2b/abws/oauth?"))
        self.assertIn("applicationId=amzn1.sp.solution.abc", r["Location"])
        return self.client.session["amazon_business_oauth"]["state"]

    def test_good_state_saves_refresh_token(self):
        from unittest import mock
        state = self.start()
        with mock.patch("accounting.amazon.client.exchange_code", return_value="Atzr|new") as ex:
            r = self.client.get(f"/accounting/amazon/oauth/?code=ANcode&state={state}")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(ex.call_args.kwargs["code"], "ANcode")
        self.assertTrue(ex.call_args.kwargs["redirect_uri"].endswith("/accounting/amazon/oauth/"))
        self.assertEqual(AmazonPleoSettings.get().amazon_refresh_token, "Atzr|new")
        r = self.client.get(f"/accounting/amazon/oauth/?code=ANcode&state={state}")   # вдруге — уже не діє
        self.assertEqual(AmazonPleoSettings.get().amazon_refresh_token, "Atzr|new")

    def test_wrong_state_changes_nothing(self):
        from unittest import mock
        self.start()
        with mock.patch("accounting.amazon.client.exchange_code") as ex:
            self.client.get("/accounting/amazon/oauth/?code=ANcode&state=forged")
        ex.assert_not_called()
        self.assertEqual(AmazonPleoSettings.get().amazon_refresh_token, "")

    def test_manager_refused(self):
        self.client.force_login(person("mgr", role="manager"))
        self.assertIn(self.client.get("/accounting/amazon/oauth/start/").status_code, (302, 403))
        self.assertEqual(AmazonPleoSettings.get().amazon_refresh_token, "")
