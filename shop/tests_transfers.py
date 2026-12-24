"""💶 Перекази за замовленнями сайту (shop/transfers.py):
python manage.py test shop.tests_transfers --settings=tabele.settings_test"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from api.models import APIKey, Webhook
from sales.models import SalesOrder

from . import transfers
from .models import ShopTransfer
from .tests_payments import StripeTestCase

HOOK_URL = "https://www.example.com/api/shop/webhook.php"


def bid(n: int) -> str:
    return f"{n:064x}"


class FakeSite:
    def __init__(self):
        self.bookings, self.status, self.reader = [], 200, {"state": "ok", "checked": "", "success": ""}
        self.flags = {"workflow_enabled": True, "sync_enabled": True, "reader_enabled": True}
        self.calls = []

    def __call__(self, url, data=None, headers=None, **kw):
        self.calls.append((url, headers))
        r = mock.Mock()
        r.status_code = self.status
        body = {"ok": self.status == 200, "version": 1, "flags": self.flags, "reader": self.reader,
                "sync": {"state": "ok"}, "bookings_at": timezone.now().isoformat(), "bookings": self.bookings}
        r.json.return_value = body
        r.text = "x"
        return r


@override_settings(WEBHOOK_RESOLVE_DNS=False)
class TransferCase(StripeTestCase):
    def setUp(self):
        super().setUp()
        key = APIKey.objects.get(name="site")
        self.hook = Webhook.objects.create(name="site", url=HOOK_URL, api_key=key, events=["order.created"])
        self.site = FakeSite()
        self.site.reader = {"state": "ok", "checked": timezone.now().isoformat(),
                            "success": timezone.now().isoformat()}
        p = mock.patch("shop.transfers.requests.post", side_effect=self.site)
        p.start()
        self.addCleanup(p.stop)
        self.notify = mock.patch("shop.mail.notify_team", return_value=["team"]).start()
        self.addCleanup(mock.patch.stopall)

    def vorkasse(self, number="WS-V1", method="prepayment"):
        r = self.c.post("/api/v1/orders/", {
            "order_number": number, "client": "Firma", "email": "einkauf@firma.de", "addr_country": "DE", "shop": True,
            "payment_method": method, "payment_status": "unpaid", "shipping_cost": "6.90",
            "lines": [{"sku": "AN-1", "qty": 2}], "vat_rate": "19"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return SalesOrder.objects.get(shop_info__site_ref=number)

    def book(self, order_number, cents, n=1, day=None):
        self.site.bookings.append({"order": order_number, "date": (day or timezone.localdate()).isoformat(),
                                   "cents": cents, "currency": "EUR", "id": bid(n)})

    def check(self):
        with self.captureOnCommitCallbacks(execute=True):
            return transfers.check_shop(self.shop)

    def kinds(self):
        return [c.args[1] for c in self.notify.call_args_list]


@override_settings(WEBHOOK_RESOLVE_DNS=False)
class TransferTests(TransferCase):
    # 2 × 20,00 + 6,90 доставка = 46,90 нетто; ПДВ 19 % = 8,91 → 55,81 брутто
    def test_exact_amount_marks_paid_and_processing(self):
        o = self.vorkasse()
        self.book(o.order_number, 5581)
        r = self.check()
        o.refresh_from_db()
        self.assertEqual((o.payment_status, o.status), ("paid", "processing"))
        self.assertEqual(o.payment_reference, "FINTS-" + bid(1)[:40])
        t = ShopTransfer.objects.get()
        self.assertEqual((t.state, t.order, t.expected), (ShopTransfer.PAID_AUTO, o, Decimal("55.81")))
        self.assertEqual(r["paid"], 1)
        self.assertEqual(self.kinds(), ["team_transfer"])
        self.assertEqual(self.site.calls[0][0], "https://www.example.com/api/shop/payment-check.php")
        self.assertIn("X-Minerva-Signature", self.site.calls[0][1])
        self.check()     # повтор нічого не дублює
        self.assertEqual(ShopTransfer.objects.count(), 1)
        self.assertEqual(self.kinds(), ["team_transfer"])

    def test_two_transfers_together(self):
        o = self.vorkasse()
        self.book(o.order_number, 3000, 1)
        self.book(o.order_number, 2581, 2)
        self.check()
        o.refresh_from_db()
        self.assertEqual(o.payment_status, "paid")
        self.assertEqual(set(ShopTransfer.objects.values_list("state", flat=True)), {ShopTransfer.PAID_AUTO})

    def test_less_then_rest_arrives(self):
        o = self.vorkasse()
        self.book(o.order_number, 3000, 1)
        self.check()
        o.refresh_from_db()
        self.assertNotEqual(o.payment_status, "paid")
        t = ShopTransfer.objects.get()
        self.assertEqual(t.state, ShopTransfer.REVIEW)
        self.assertIn("менше", t.note)
        self.assertEqual(self.kinds(), ["team_transfer_check"])
        self.check()     # без нового — без повторного сповіщення
        self.assertEqual(self.kinds(), ["team_transfer_check"])
        self.book(o.order_number, 2581, 2)
        self.check()
        o.refresh_from_db()
        self.assertEqual(o.payment_status, "paid")
        self.assertEqual(set(ShopTransfer.objects.values_list("state", flat=True)), {ShopTransfer.PAID_AUTO})
        self.assertEqual(self.kinds(), ["team_transfer_check", "team_transfer"])

    def test_more_than_order(self):
        o = self.vorkasse()
        self.book(o.order_number, 6000)
        self.check()
        o.refresh_from_db()
        self.assertNotEqual(o.payment_status, "paid")
        self.assertEqual(ShopTransfer.objects.get().state, ShopTransfer.REVIEW)

    def test_cancelled_order(self):
        o = self.vorkasse()
        SalesOrder.objects.filter(pk=o.pk).update(status="cancelled")
        self.book(o.order_number, 5581)
        self.check()
        t = ShopTransfer.objects.get()
        self.assertEqual(t.state, ShopTransfer.REVIEW)
        self.assertIn("скасоване", t.note)

    def test_unknown_number(self):
        self.vorkasse()
        self.book("PO-99999-001", 5581)
        self.check()
        t = ShopTransfer.objects.get()
        self.assertEqual((t.state, t.order), (ShopTransfer.UNKNOWN, None))
        self.assertEqual(self.kinds(), ["team_transfer_check"])

    def test_transfer_before_order(self):
        o = self.vorkasse()
        self.book(o.order_number, 5581, day=o.order_date - timedelta(days=3))
        self.check()
        self.assertEqual(ShopTransfer.objects.get().state, ShopTransfer.REVIEW)
        o.refresh_from_db()
        self.assertNotEqual(o.payment_status, "paid")

    def test_other_payment_method(self):
        o = self.vorkasse(method="stripe")
        self.book(o.order_number, 5581)
        self.check()
        self.assertEqual(ShopTransfer.objects.get().state, ShopTransfer.REVIEW)

    def test_invoice_order_paid(self):
        o = self.vorkasse(method="invoice")
        self.book(o.order_number, 5581)
        self.check()
        o.refresh_from_db()
        self.assertEqual(o.payment_status, "paid")

    def test_already_paid_by_site_first_run_quiet(self):
        o = self.vorkasse()
        SalesOrder.objects.filter(pk=o.pk).update(payment_status="paid", payment_reference="FINTS-" + bid(1)[:40])
        self.book(o.order_number, 5581)
        self.check()
        t = ShopTransfer.objects.get()
        self.assertEqual(t.state, ShopTransfer.PAID_BEFORE)
        self.assertIn("Сайт", t.note)
        self.assertEqual(self.kinds(), [])

    def test_already_paid_later_run_notifies(self):
        first = self.vorkasse("WS-V0")
        self.book(first.order_number, 5581, 9)
        self.check()
        o = self.vorkasse()
        SalesOrder.objects.filter(pk=o.pk).update(payment_status="paid", payment_reference="FINTS-" + bid(1)[:40])
        self.book(o.order_number, 5581, 1)
        self.check()
        self.assertEqual(ShopTransfer.objects.get(booking_id=bid(1)).state, ShopTransfer.PAID_BEFORE)
        self.assertEqual(self.kinds(), ["team_transfer", "team_transfer"])

    def test_bad_entries_dropped(self):
        o = self.vorkasse()
        self.site.bookings = [
            {"order": "WS-1", "date": "2026-12-08", "cents": 100, "currency": "EUR", "id": bid(1)},
            {"order": o.order_number, "date": "2026-12-08", "cents": "5581", "currency": "EUR", "id": bid(2)},
            {"order": o.order_number, "date": "08.12.2026", "cents": 5581, "currency": "EUR", "id": bid(3)},
            {"order": o.order_number, "date": "2026-12-08", "cents": 5581, "currency": "EUR", "id": "short"},
            {"order": o.order_number, "date": "2026-12-08", "cents": -5, "currency": "EUR", "id": bid(4)},
            {"order": o.order_number, "date": "2026-12-08", "cents": True, "currency": "EUR", "id": bid(5)},
        ]
        self.check()
        self.assertEqual(ShopTransfer.objects.count(), 0)

    def test_site_errors(self):
        self.site.status = 404
        self.check()
        line = transfers.site_lines(self.shop)[0]
        self.assertFalse(line["ok"])
        self.assertIn("payment-check.php", line["error"])
        self.assertEqual(self.kinds(), [])   # ще ніколи не відповідав — не тривожимо

    def test_reader_problem_alert_once(self):
        self.site.reader = {"state": "authorization_required", "checked": timezone.now().isoformat()}
        self.check()
        self.check()
        self.assertEqual(self.kinds(), ["team_transfer_check"])
        self.assertIn("BestSign", transfers.site_lines(self.shop)[0]["reader"])
        self.site.reader = {"state": "ok", "success": timezone.now().isoformat()}
        self.check()
        self.assertEqual(self.shop.transfer_check["alerts"], {})

    def test_no_second_alert_after_the_site_was_unreachable(self):
        old = (timezone.now() - timedelta(hours=10)).isoformat()
        self.site.reader = {"state": "configuration_error", "checked": old, "success": old}
        self.check()
        self.assertEqual(self.kinds(), ["team_transfer_check"])
        self.site.status = 502   # сайт раз не відповів — проблема читання нікуди не поділась
        self.check()
        self.site.status = 200
        self.check()
        self.assertEqual(self.kinds(), ["team_transfer_check"])

    def test_short_reading_failure_is_not_reported(self):
        for state in ("configuration_error", "error"):
            self.site.reader = {"state": state, "success": (timezone.now() - timedelta(hours=1)).isoformat()}
            self.check()
        self.assertEqual(self.kinds(), [])
        self.assertFalse(transfers.site_lines(self.shop)[0]["reader_ok"])   # у картці магазину видно одразу
        self.site.reader = {"state": "bank_rejected", "success": timezone.now().isoformat()}
        self.check()
        self.assertEqual(self.kinds(), ["team_transfer_check"])   # потрібна людина — одразу

    def test_reader_stale(self):
        old = (timezone.now() - timedelta(hours=10)).isoformat()
        self.site.reader = {"state": "ok", "checked": old, "success": old}
        self.check()
        self.assertEqual(self.kinds(), ["team_transfer_check"])
        self.assertFalse(transfers.site_lines(self.shop)[0]["reader_ok"])

    def test_due_and_run(self):
        self.assertTrue(transfers.due(self.shop))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(len(transfers.run()), 1)
        self.shop.refresh_from_db()
        self.assertFalse(transfers.due(self.shop))
        self.assertEqual(transfers.run(), [])

    def test_other_shop_hook_ignored(self):
        self.hook.delete()
        Webhook.objects.create(name="admin", url=HOOK_URL, events=["order.created"])   # без ключа й пари
        self.assertEqual(transfers.site_hooks(self.shop), [])


@override_settings(WEBHOOK_RESOLVE_DNS=False)
class TransferViewTests(TransferCase):
    """Кнопки людини: картка замовлення, список переказів, картка магазину."""

    def setUp(self):
        super().setUp()
        from config.models import SystemSettings
        st = SystemSettings.get()
        st.is_onboarding_complete = True
        st.save()
        self.admin = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.web = self.client_class()
        self.web.force_login(self.admin)

    def review_row(self):
        o = self.vorkasse()
        self.book(o.order_number, 3000)
        self.check()
        return o, ShopTransfer.objects.get()

    def test_order_card_shows_transfer_and_accept(self):
        o, t = self.review_row()
        page = self.web.get(reverse("admin:sales_salesorder_change", args=[o.pk])).content.decode()
        self.assertIn("shop-transfers", page)
        self.assertIn("✓ Прийняти як оплачено", page)
        back = reverse("admin:sales_salesorder_change", args=[o.pk])
        with self.captureOnCommitCallbacks(execute=True):
            r = self.web.post(reverse("admin:shop_shoptransfer_accept", args=[t.pk]), {"next": back})
        self.assertRedirects(r, back, fetch_redirect_response=False)
        o.refresh_from_db()
        t.refresh_from_db()
        self.assertEqual((o.payment_status, o.status, t.state, t.decided_by), ("paid", "processing",
                                                                                ShopTransfer.ACCEPTED, self.admin))

    def test_dismiss(self):
        o, t = self.review_row()
        r = self.web.post(reverse("admin:shop_shoptransfer_dismiss", args=[t.pk]), {"next": "https://evil.example/"})
        self.assertRedirects(r, reverse("admin:shop_shoptransfer_changelist"), fetch_redirect_response=False)
        t.refresh_from_db()
        o.refresh_from_db()
        self.assertEqual(t.state, ShopTransfer.DISMISSED)
        self.assertNotEqual(o.payment_status, "paid")

    def test_get_not_allowed(self):
        _o, t = self.review_row()
        self.assertEqual(self.web.get(reverse("admin:shop_shoptransfer_accept", args=[t.pk])).status_code, 403)

    def test_without_right(self):
        _o, t = self.review_row()
        u = User.objects.create_user("viewer", "v@example.com", "x", is_staff=True)
        c = self.client_class()
        c.force_login(u)
        with mock.patch.object(User, "has_perm", lambda self, perm, obj=None: perm != "sales.change_salesorder"):
            r = c.post(reverse("admin:shop_shoptransfer_accept", args=[t.pk]))
        self.assertIn(r.status_code, (302, 403))
        t.refresh_from_db()
        self.assertEqual(t.state, ShopTransfer.REVIEW)

    def test_list_and_shop_card(self):
        self.review_row()
        page = self.web.get(reverse("admin:shop_shoptransfer_changelist")).content.decode()
        self.assertIn("Треба розібрати", page)
        self.assertIn("www.example.com", page)
        page = self.web.get(reverse("admin:shop_shoptransfer_changelist") + "?todo=1").content.decode()
        self.assertIn("✕", page)
        page = self.web.get(reverse("admin:shop_shop_change", args=[self.shop.pk])).content.decode()
        self.assertIn("Перевірити зараз", page)
        self.assertIn("перевірити: 1", page)

    def test_check_now_button(self):
        o = self.vorkasse()
        self.book(o.order_number, 5581)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.web.post(reverse("admin:shop_shoptransfer_check") + f"?shop={self.shop.pk}")
        self.assertEqual(r.status_code, 302)
        o.refresh_from_db()
        self.assertEqual(o.payment_status, "paid")
