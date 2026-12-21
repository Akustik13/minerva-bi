"""🔁 Обмін даними з сайтом магазину (shop/bridge.py, shop/doc_versions.py, api/views.py, api/webhooks.py):
номер замовлення клієнта, повтори без дублів, суми, оплата переказом, повна відправка з часом передачі
перевізнику, митні дані позицій, версії документів, квитанції сайту, події, відповідальність за документи.
Усі дані — вигадані; нічого не надсилається (пошта — locmem, вебхуки — фейк).
python manage.py test shop.tests_bridge --settings=tabele.settings_test"""
import base64
import hashlib
import shutil
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone

from api.models import APIKey, Webhook
from sales.models import SalesOrder
from shipping.models import Carrier, Shipment, ShipmentLine

from . import bridge, doc_versions
from .models import OrderDocumentSend, OrderDocumentVersion, Shop, ShopOrder, ShopTransfer
from .tests_accounts import AccountTestCase

PDF_A = b"%PDF-1.4\n% Rechnung A\n"
PDF_B = b"%PDF-1.4\n% Rechnung B (korrigiert)\n"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BridgeCase(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.key.scopes = list(self.key.scopes) + ["shop:read"]
        self.key.save()
        self.p.hs_code, self.p.country_of_origin, self.p.net_weight_g = "8529.10.39", "de", Decimal("42.5")
        self.p.save()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)

    def on(self, **flags):
        flags = flags or {"bridge_fields": True, "bridge_documents": True, "bridge_backchannel": True,
                          "bridge_events": True}
        Shop.objects.filter(pk=self.shop.pk).update(**flags)
        self.shop.refresh_from_db()

    def body(self, site_ref="WS-261217-AAAA", **extra):
        body = {"order_number": site_ref, "client": "Firma GmbH", "contact_name": "Anna", "email": "anna@firma.de",
                "addr_country": "DE", "shop": True, "lines": [{"sku": "AN-1", "qty": 2}], "vat_rate": "19",
                "payment_method": "prepayment"}
        body.update(extra)
        return body

    def order(self, site_ref="WS-261217-AAAA", **extra):
        return self.c.post("/api/v1/orders/", self.body(site_ref, **extra), format="json")

    def created(self, **extra):
        r = self.order(**extra)
        self.assertEqual(r.status_code, 201, r.content)
        return SalesOrder.objects.get(pk=r.json()["id"])


class CustomerRefTests(BridgeCase):
    def test_explicit_ref_keeps_leading_zeros_and_strips_spaces(self):
        self.on()
        r = self.order(customer_ref="  0045001234  ")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["customer_ref"], "0045001234")
        self.assertEqual(SalesOrder.objects.get().customer_ref, "0045001234")

    def test_empty_ref_is_null(self):
        self.on()
        self.assertIsNone(self.order(customer_ref="   ").json()["customer_ref"])

    def test_invalid_refs_rejected(self):
        self.on()
        self.assertEqual(self.order(customer_ref="A\x07B").status_code, 400)
        self.assertEqual(self.order(site_ref="WS-2", customer_ref="X" * 61).status_code, 400)
        self.assertFalse(SalesOrder.objects.exists())

    def test_ref_from_note_compatibility(self):
        self.on()
        note = "Bestell-Nr. Kunde: 4711-0815 | Kunde: Firma GmbH | Hinweis: bitte schnell"
        r = self.order(note=note)
        self.assertEqual(r.json()["customer_ref"], "4711-0815")

    def test_explicit_wins_and_conflict_goes_to_review(self):
        self.on()
        r = self.order(customer_ref="A-1", note="Bestell-Nr. Kunde: B-2 | Kunde: Firma GmbH")
        self.assertEqual(r.json()["customer_ref"], "A-1")
        self.assertIn("customer_ref_conflict", r.json()["review"])

    def test_truncated_or_double_note_is_not_guessed(self):
        tail = " | Bestell-Nr. Kunde: 4711"          # die Website kürzt note auf 500 Zeichen — mitten im Wert
        cut = ("Webshop | " + "x" * (bridge.NOTE_MAX - 10 - len(tail) + 2) + tail)[:bridge.NOTE_MAX]
        self.assertEqual(bridge.ref_from_note(cut)[0], "")
        self.assertTrue(bridge.ref_from_note(cut)[1])
        double = "Bestell-Nr. Kunde: 1 | Bestell-Nr. Kunde: 2 | Kunde: X"
        self.assertEqual(bridge.ref_from_note(double)[0], "")
        self.assertEqual(bridge.ref_from_note("Kunde: Bitte Bestell-Nr. Kunde: 9 beachten")[0], "")

    def test_site_note_without_customer_comment(self):
        # so schreibt die Website den Kopf, wenn der Käufer keine Nachricht hinterlässt (kein « | Kunde: »)
        self.on()
        note = ("Webshop | Zahlung: Vorkasse (Überweisung) | Bestell-Nr. Kunde: 0045001234 | USt 19% | "
                "Brutto: 37.96 EUR")
        r = self.order(note=note, customer_ref="0045001234")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["customer_ref"], r.json()["review"]), ("0045001234", []))
        self.assertEqual(bridge.ref_from_note(note), ("0045001234", ""))

    def test_switch_off_keeps_old_answer(self):
        r = self.order(customer_ref="0045")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertNotIn("customer_ref", r.json())
        self.assertNotIn("totals", r.json())
        self.assertEqual(SalesOrder.objects.get().customer_ref, "0045")   # записано, але не показано


class RepeatTests(BridgeCase):
    def test_same_content_same_order(self):
        self.on()
        first = self.order()
        again = self.order()
        self.assertEqual((first.status_code, first.json()["created"]), (201, True))
        self.assertEqual((again.status_code, again.json()["created"]), (200, False))
        self.assertEqual(first.json()["id"], again.json()["id"])
        self.assertEqual(first.json()["order_number"], again.json()["order_number"])
        self.assertEqual(SalesOrder.objects.count(), 1)

    def test_session_and_date_do_not_change_identity(self):
        self.on()
        self.order()
        again = self.order(customer_session="tok-123", order_date="2026-12-18", lang="en")
        self.assertEqual((again.status_code, again.json()["created"]), (200, False))

    def test_other_content_conflict(self):
        self.on()
        first = self.order()
        other = self.order(lines=[{"sku": "AN-1", "qty": 3}])
        self.assertEqual(other.status_code, 409, other.content)
        self.assertEqual(other.json()["code"], "site_ref_conflict")
        self.assertEqual(other.json()["id"], first.json()["id"])
        self.assertEqual(SalesOrder.objects.count(), 1)

    def test_conflict_only_with_switch(self):
        self.order()
        other = self.order(lines=[{"sku": "AN-1", "qty": 3}])
        self.assertEqual(other.status_code, 200)   # як раніше: те саме замовлення


class OrderViewTests(BridgeCase):
    def test_totals_lines_and_customs(self):
        self.on()
        r = self.order(shipping_cost="5.90")
        d = r.json()
        t = d["totals"]
        self.assertEqual(Decimal(t["gross"]), Decimal(t["net"]) + Decimal(t["shipping"]) + Decimal(t["vat"]))
        self.assertEqual(t["currency"], "EUR")
        line = d["lines"][0]
        self.assertEqual((line["product_sku"], line["hs_code"], line["origin"], line["net_weight_g"]),
                         ("AN-1", "85291039", "DE", 42.5))
        self.assertIn("id", line)

    def test_customs_snapshot_does_not_follow_product(self):
        self.on()
        order = self.created()
        self.p.hs_code = "9999999999"
        self.p.save()
        d = self.c.get(f"/api/v1/orders/{order.pk}/").json()
        self.assertEqual(d["lines"][0]["hs_code"], "85291039")

    def test_no_customs_defaults(self):
        self.on()
        self.p.hs_code, self.p.country_of_origin, self.p.net_weight_g = "", "", None
        self.p.save()
        line = self.order().json()["lines"][0]
        self.assertEqual((line["hs_code"], line["origin"], line["net_weight_g"]), (None, None, None))

    def test_list_filters_by_site_ref_and_number(self):
        self.on()
        a = self.created()
        self.created(site_ref="WS-261217-BBBB")
        rows = self.c.get("/api/v1/orders/?site_ref=WS-261217-AAAA").json()["results"]
        self.assertEqual([o["id"] for o in rows], [a.pk])
        self.assertEqual(rows[0]["site_ref"], "WS-261217-AAAA")
        rows = self.c.get(f"/api/v1/orders/?order_number={a.order_number}").json()["results"]
        self.assertEqual([o["id"] for o in rows], [a.pk])

    def test_shop_card_has_line_ids_and_next(self):
        self.on()
        a = self.created()
        self.created(site_ref="WS-261217-BBBB")
        page = self.c.get("/api/v1/shop/orders/?limit=1").json()
        self.assertEqual(len(page["results"]), 1)
        self.assertTrue(page.get("next"))
        card = self.c.get(f"/api/v1/shop/orders/{a.order_number}/").json()
        line = card["lines"][0]
        self.assertEqual((line["id"], line["hs_code"], line["origin"], line["shipped_qty"]),
                         (a.lines.get().pk, "85291039", "DE", 0))
        self.assertEqual(card["customer_ref"], None)


class PaymentTests(BridgeCase):
    def patch(self, order, **data):
        return self.c.patch(f"/api/v1/orders/{order.pk}/", data, format="json")

    def test_vorkasse_paid_with_day_once(self):
        self.on()
        order = self.created()
        r = self.patch(order, payment_status="paid", payment_reference="FINTS-abc123", payment_date="2026-12-18")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["payment_date"], "2026-12-18")
        again = self.patch(order, payment_status="paid", payment_reference="FINTS-abc123", payment_date="2026-12-18")
        self.assertEqual(again.status_code, 200, again.content)

    def test_other_booking_conflict(self):
        self.on()
        order = self.created()
        self.patch(order, payment_status="paid", payment_reference="FINTS-abc123", payment_date="2026-12-18")
        r = self.patch(order, payment_status="paid", payment_reference="FINTS-zzz999")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "payment_conflict"))

    def test_same_booking_on_other_order(self):
        self.on()
        a = self.created()
        b = self.created(site_ref="WS-261217-BBBB")
        self.patch(a, payment_status="paid", payment_reference="FINTS-abc123")
        r = self.patch(b, payment_status="paid", payment_reference="FINTS-abc123")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "reference_used"))

    def test_cancelled_and_future_day(self):
        self.on()
        order = self.created()
        future = (timezone.localdate() + timedelta(days=3)).isoformat()
        self.assertEqual(self.patch(order, payment_status="paid", payment_reference="FINTS-1",
                                    payment_date=future).status_code, 400)
        SalesOrder.objects.filter(pk=order.pk).update(status="cancelled")
        r = self.patch(order, payment_status="paid", payment_reference="FINTS-1")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "order_cancelled"))

    def test_paid_without_proof_has_no_dates(self):
        self.on()
        order = self.created()
        SalesOrder.objects.filter(pk=order.pk).update(payment_status="paid")
        d = self.c.get(f"/api/v1/orders/{order.pk}/").json()
        self.assertEqual((d["paid_at"], d["payment_date"]), (None, None))
        self.assertIn("no_payment_proof", d["review"])

    def test_transfer_sets_payment_day(self):
        self.on()
        order = self.created()
        rows = [ShopTransfer(shop=self.shop, booking_id="b1", order_number=order.order_number,
                             booked_on=date(2026, 12, 18), amount=Decimal("1"), state=ShopTransfer.PAID_AUTO)]
        bridge.transfer_paid(order, rows)
        self.assertEqual(ShopOrder.objects.get(order=order).payment_date, date(2026, 12, 18))
        bridge.transfer_paid(order, rows + rows)      # уже записано — не змінюється
        self.assertEqual(ShopOrder.objects.get(order=order).payment_date_source, "transfer")


class ShippingTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.carrier = Carrier.objects.create(name="UPS", carrier_type="ups")

    def test_label_is_not_shipment(self):
        self.on()
        order = self.created()
        Shipment.objects.create(order=order, carrier=self.carrier, status="label_ready")
        d = self.c.get(f"/api/v1/orders/{order.pk}/").json()
        self.assertFalse(d["shipment_complete"])
        self.assertEqual(d["lines"][0]["shipped_qty"], 0)

    def test_complete_only_with_handover_time(self):
        self.on()
        order = self.created()
        s = Shipment.objects.create(order=order, carrier=self.carrier, status="in_transit")
        d = self.c.get(f"/api/v1/orders/{order.pk}/").json()
        self.assertIsNone(d["shipment_complete"])            # усе в дорозі, але час передачі невідомий
        when = timezone.make_aware(timezone.datetime(2026, 12, 18, 14, 5))
        Shipment.objects.filter(pk=s.pk).update(handed_over_at=when, handed_over_source="manual")
        d = self.c.get(f"/api/v1/orders/{order.pk}/").json()
        self.assertTrue(d["shipment_complete"])
        self.assertEqual(d["shipments"][0]["shipped_at"], d["shipped_at"])
        self.assertEqual(d["lines"][0]["shipped_qty"], 2)

    def test_partial_parcel(self):
        self.on()
        order = self.created()
        s = Shipment.objects.create(order=order, carrier=self.carrier, status="in_transit",
                                    handed_over_at=timezone.now())
        ShipmentLine.objects.create(shipment=s, order_line=order.lines.get(), qty=1)
        d = self.c.get(f"/api/v1/orders/{order.pk}/").json()
        self.assertFalse(d["shipment_complete"])
        self.assertEqual(d["lines"][0]["shipped_qty"], 1)
        self.assertEqual(d["shipments"][0]["items"], [{"line_id": order.lines.get().pk, "qty": 1}])

    def test_handover_from_tracking(self):
        from shipping.services.tracking_engine import handover_from
        ups = {"events": [{"date": "2026-12-18", "time": "17:30", "status_type": "I"},
                          {"date": "2026-12-18", "time": "15:02", "status_type": "P"},
                          {"date": "2026-12-17", "time": "09:00", "status_type": "M"}]}
        when, src = handover_from("ups", ups)
        self.assertEqual((src, timezone.localtime(when).strftime("%Y-%m-%d %H:%M")), ("ups", "2026-12-18 15:02"))
        dhl = {"events": [{"ts": "2026-12-18T10:00:00+01:00", "status_code": "pre-transit"}]}
        self.assertEqual(handover_from("dhl_track", dhl), (None, ""))
        self.assertEqual(handover_from("fedex", {"events": [{"date": "2026-12-18", "time": "10:00"}]}), (None, ""))


class DocumentTests(BridgeCase):
    def folder(self, order):
        f = Path(self.media) / "orders" / order.source / order.order_number
        f.mkdir(parents=True, exist_ok=True)
        return f

    def test_versions_and_download(self):
        self.on()
        order = self.created()
        (self.folder(order) / "Invoice_CI-31728-001.pdf").write_bytes(PDF_A)
        card = self.c.get(f"/api/v1/shop/orders/{order.order_number}/").json()
        docs = card["documents"]
        self.assertEqual(len(docs), 1)
        d = docs[0]
        self.assertEqual((d["sha256"], d["source"], d["state"], d["customer_visible"]), (sha(PDF_A), "minerva",
                                                                                         "issued", True))
        r = self.c.get(f"/api/v1/shop/orders/{order.order_number}/documents/versions/{d['version_id']}/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b"".join(r.streaming_content), PDF_A)
        self.assertEqual(r["X-Content-SHA256"], sha(PDF_A))
        r.close()

    def test_two_versions_need_choice(self):
        self.on()
        order = self.created()
        f = self.folder(order)
        (f / "Invoice_CI-31728-001.pdf").write_bytes(PDF_A)
        doc_versions.sync(order)
        (f / "Invoice_CI-31728-001 (2).pdf").write_bytes(PDF_B)
        docs = doc_versions.sync(order)
        doc = docs[0]
        self.assertIsNone(doc_versions.visible(doc))        # дві чинні — без вибору за датою файлу
        self.assertEqual(doc_versions.customer_documents(order), [])
        v = OrderDocumentVersion.objects.get(sha256=sha(PDF_B))
        doc_versions.release(doc, v, None)
        doc.refresh_from_db()
        self.assertEqual(doc_versions.visible(doc).pk, v.pk)
        self.assertEqual(len(doc_versions.customer_documents(order)), 1)

    def test_switch_off_documents_as_before(self):
        self.on(bridge_fields=True)
        order = self.created()
        (self.folder(order) / "Invoice_CI-31728-001.pdf").write_bytes(PDF_A)
        card = self.c.get(f"/api/v1/shop/orders/{order.order_number}/").json()
        self.assertNotIn("version_id", card["documents"][0] if card.get("documents") else {})
        self.assertFalse(OrderDocumentVersion.objects.exists())


class BackchannelTests(BridgeCase):
    def send(self, order, **data):
        body = {"receipt_id": "rcpt-0001-abcd", "order_number": order.order_number, "kind": "invoice",
                "document_number": "CI-31728-001", "sha256": sha(PDF_A), "filename": "CI-31728-001.pdf",
                "sent_at": "2026-12-18T15:00:00+01:00", "source": "webshop", "recipient_role": "customer",
                "pdf_base64": base64.b64encode(PDF_A).decode()}
        body.update(data)
        body = {k: v for k, v in body.items() if v is not None}
        return self.c.post(f"/api/v1/orders/{order.pk}/shop-documents/", body, format="json")

    def test_off_by_default(self):
        order = self.created()
        self.assertEqual(self.send(order).status_code, 403)

    def test_pdf_mode_once(self):
        self.on()
        order = self.created()
        first = self.send(order)
        self.assertEqual(first.status_code, 201, first.content)
        again = self.send(order)
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual((first.json()["receipt_id"], first.json()["sha256"]),
                         (again.json()["receipt_id"], again.json()["sha256"]))
        self.assertEqual(first.json()["version_id"], again.json()["version_id"])
        self.assertEqual(OrderDocumentSend.objects.count(), 1)
        v = OrderDocumentVersion.objects.get(sha256=sha(PDF_A))
        self.assertEqual(v.source, "webshop")
        self.assertEqual(Path(doc_versions.store_path(v.sha256)).read_bytes(), PDF_A)

    def test_same_receipt_other_data(self):
        self.on()
        order = self.created()
        self.send(order)
        r = self.send(order, filename="anders.pdf")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "receipt_conflict"))

    def test_bad_pdf(self):
        self.on()
        order = self.created()
        self.assertEqual(self.send(order, pdf_base64="@@@").status_code, 422)
        self.assertEqual(self.send(order, receipt_id="rcpt-0002-abcd",
                                   pdf_base64=base64.b64encode(PDF_B).decode()).status_code, 422)   # хеш інший

    def test_minerva_source_without_pdf(self):
        self.on()
        order = self.created()
        r = self.send(order, source="minerva")
        self.assertEqual((r.status_code, r.json()["code"]), (422, "pdf_not_allowed"))

    def test_minerva_version_by_id(self):
        self.on()
        order = self.created()
        f = Path(self.media) / "orders" / order.source / order.order_number
        f.mkdir(parents=True)
        (f / "Invoice_CI-31728-001.pdf").write_bytes(PDF_A)
        v = doc_versions.sync(order)[0].versions.get()
        r = self.send(order, receipt_id="rcpt-0003-abcd", source="minerva", pdf_base64=None,
                      version_id=str(v.uid))
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["version_id"], str(v.uid))

    def test_wrong_order_number(self):
        self.on()
        order = self.created()
        r = self.send(order, order_number="PO-99999-001")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "order_mismatch"))


class EventTests(BridgeCase):
    def setUp(self):
        super().setUp()
        from api.webhooks import _payload_for
        self.payload_for = _payload_for
        self.site_hook = Webhook.objects.create(name="site", url="https://web.example.com/api/shop/webhook.php",
                                                api_key=self.key, events=[])
        self.admin_hook = Webhook.objects.create(name="crm", url="https://crm.example.com/hook", events=[])

    def test_events_only_with_switch(self):
        data = {"id": 1, "order_number": "PO-31728-001"}
        self.assertIsNone(self.payload_for(self.site_hook, "order.payment_changed", data, "webshop"))
        self.on(bridge_events=True)
        self.site_hook.refresh_from_db()
        self.assertEqual(self.payload_for(self.site_hook, "order.payment_changed", data, "webshop"), data)
        self.assertIsNone(self.payload_for(self.site_hook, "order.payment_changed", data, "other-shop"))
        self.assertIsNone(self.payload_for(self.admin_hook, "order.documents_changed", data, "webshop"))
        self.admin_hook.events = ["order.documents_changed"]
        self.assertEqual(self.payload_for(self.admin_hook, "order.documents_changed", data, "webshop"), data)

    def test_shipment_events_for_own_orders_without_global_scope(self):
        data = {"id": 7, "order": 1, "order_number": "PO-31728-001", "status": "in_transit"}
        self.assertNotIn("shipments:read", self.key.scopes)
        self.assertIsNone(self.payload_for(self.site_hook, "shipment.updated", data, "webshop"))   # wie bisher
        self.on(bridge_events=True)
        self.site_hook.refresh_from_db()
        self.assertEqual(self.payload_for(self.site_hook, "shipment.updated", data, "webshop"), data)
        self.assertIsNone(self.payload_for(self.site_hook, "shipment.updated", data, "other-shop"))

    def test_payment_change_emits_once_without_secrets(self):
        self.on()
        order = self.created()
        with mock.patch("api.webhooks.emit") as emit, self.captureOnCommitCallbacks(execute=True):
            self.c.patch(f"/api/v1/orders/{order.pk}/", {"payment_status": "paid", "payment_reference": "FINTS-1",
                                                         "payment_date": "2026-12-18"}, format="json")
        sent = [c for c in emit.call_args_list if c.args[0] == "order.payment_changed"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].args[1], {"id": order.pk, "order_number": order.order_number})


class DutyTests(BridgeCase):
    def test_snapshot_and_invoice_guard(self):
        self.shop.doc_duty = {"CI": "webshop", "OC": "webshop"}
        self.shop.save()
        order = self.created()
        self.assertEqual(ShopOrder.objects.get(order=order).duty, {"CI": "webshop", "OC": "webshop"})
        from sales.invoice_service import auto_send
        from sales.models_invoice import InvoiceSettings
        InvoiceSettings.get()
        InvoiceSettings.objects.filter(pk=1).update(auto_send=True)
        self.assertEqual(auto_send(order.pk), "shop_duty")
        self.assertFalse(order.sales_invoices.exists())
        self.shop.doc_duty = {}
        self.shop.save()
        self.assertTrue(bridge.webshop_duty(order, "CI"))    # знімок замовлення, не теперішній магазин

    def test_change_is_logged(self):
        from core.models import AuditLog
        order = self.created()
        info = ShopOrder.objects.get(order=order)
        user = User.objects.create_user("chef")
        bridge.set_duty(info, "CI", "webshop", user)
        self.assertTrue(bridge.webshop_duty(order, "CI"))
        log = AuditLog.objects.filter(object_id=str(info.pk)).latest("timestamp")
        self.assertEqual(log.extra["duty"], {"before": {}, "after": {"CI": "webshop"}})

    def test_old_orders_as_before(self):
        order = self.created()
        ShopOrder.objects.filter(order=order).update(duty={})
        self.shop.doc_duty = {"CI": "webshop"}
        self.shop.save()
        self.assertFalse(bridge.webshop_duty(order, "CI"))


class BackorderTests(BridgeCase):
    def test_allow_backorder_only_with_switch(self):
        from inventory.models import Product
        self.assertNotIn("allow_backorder", self.c.get("/api/v1/shop/products/AN-1/").json())
        self.on(bridge_fields=True)
        self.assertTrue(self.c.get("/api/v1/shop/products/AN-1/").json()["allow_backorder"])
        Product.objects.filter(pk=self.p.pk).update(lifecycle_status=Product.Lifecycle.DISCONTINUED)
        self.assertFalse(self.c.get("/api/v1/shop/products/AN-1/").json()["allow_backorder"])


class CardShippedTests(BridgeCase):
    def test_card_day_is_last_handover(self):
        self.on()
        order = self.created()
        self.carrier = Carrier.objects.create(name="DHL", carrier_type="dhl")
        when = timezone.make_aware(timezone.datetime(2026, 12, 18, 23, 30))   # Europe/Berlin — той самий день
        Shipment.objects.create(order=order, carrier=self.carrier, status="in_transit", handed_over_at=when)
        card = self.c.get(f"/api/v1/shop/orders/{order.order_number}/").json()
        self.assertEqual((card["shipment_complete"], card["shipped_at"]), (True, "2026-12-18"))
        self.assertTrue(card["shipped_handover_at"].startswith("2026-12-18T23:30:00+01:00"))
