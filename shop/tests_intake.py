"""📥 Прийом замовлень у порталі магазину (/marketplace/, крок 2): прийняти / відхилити / відправлено / оплачено /
нотатка від імені людини (shop/intake.py, api/shop_portal.py), налаштування «хто приймає, кому передає», нове
замовлення з сайту (прийом «само», повідомлення).

python manage.py test shop.tests_intake --settings=tabele.settings_test
"""
import datetime
from decimal import Decimal
from unittest import mock

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from api.models import APIKey
from config.models import SystemSettings
from inventory.models import Product
from sales.models import SalesOrder, SalesOrderLine

from . import intake
from .models import Shop, ShopOrder, ShopPortalAction, ShopSiteEvent, ShopStaff

LOGIN = "/api/v1/shop/staff/login/"
PORTAL = "/api/v1/shop/portal/"


class IntakeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        intake.BACKGROUND = False
        self.addCleanup(setattr, intake, "BACKGROUND", True)
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.today = timezone.localdate()
        self.shop = Shop.objects.create(name="Web", slug="webshop", url="https://www.example.com")
        self.key = APIKey.objects.create(name="site", shop=self.shop, scopes=["products:read", "orders:read"])
        self.boss = User.objects.create_superuser("slava", "s@x.y", "geheim-123", first_name="Slava")
        self.staff = ShopStaff.objects.create(shop=self.shop, user=self.boss, role=ShopStaff.ROLE_MANAGER)
        self.ant = Product.objects.create(sku="AN220213-01C", name="Antenna", sale_price=Decimal("12"))
        self.new = self.order("PO-1", method="prepayment", payment="unpaid")

    def order(self, number, status="received", payment="", method="", doc="SALE", days=0):
        o = SalesOrder.objects.create(source="webshop", order_number=number, client="Firma GmbH", email="e@f.de",
                                      currency="EUR", total_price=Decimal("10"), status=status, document_type=doc,
                                      order_date=self.today - datetime.timedelta(days=days), payment_status=payment,
                                      payment_method=method, affects_stock=False)
        SalesOrderLine.objects.create(order=o, product=self.ant, sku_raw=self.ant.sku, qty=Decimal(2),
                                      unit_price=Decimal("5"), total_price=Decimal("10"), currency="EUR")
        return o

    def site(self):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Token {self.key.key}")
        return c

    def token(self, login="slava"):
        r = self.site().post(LOGIN, {"login": login, "password": "geheim-123", "portal": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["portal_token"]

    def post(self, path, body, token=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.site().post(PORTAL + path, body, format="json", HTTP_X_STAFF_TOKEN=token or self.token())

    def get(self, path, token=None, **params):
        return self.site().get(PORTAL + path, params, HTTP_X_STAFF_TOKEN=token or self.token())

    # ── швидка зміна стану оплати в Minerva («🧾 Замовлення з сайту: оплата», shop/admin_payments.py) ──

    def test_quick_payment_status_in_minerva(self):
        from django.contrib.messages import get_messages
        from django.test import Client
        from django.urls import reverse
        page = reverse("admin:shop_shoppayment_changelist")
        url = reverse("admin:shop_shoppayment_order_pay", args=[self.new.pk])
        c = Client()
        c.force_login(self.boss)
        html = c.get(page).content.decode()
        self.assertIn(url, html)
        self.assertIn("💶 Оплачено", html)
        self.assertEqual(c.get(url).status_code, 403)                                  # лише POST
        with self.captureOnCommitCallbacks(execute=True):
            r = c.post(url, {"payment_status": "paid", "state": "unpaid", "expect": "unpaid",
                             "back": "?orders=all"})
        self.assertRedirects(r, page + "?orders=all", fetch_redirect_response=False)
        self.assertIn("«Не оплачено» → «Оплачено»", " ".join(str(m) for m in get_messages(r.wsgi_request)))
        self.new.refresh_from_db()
        self.assertEqual(self.new.payment_status, "paid")
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.new.pk)).exists())    # як картка замовлення
        a = ShopPortalAction.objects.get(order=self.new)                                 # портал бачить, хто й коли
        self.assertEqual((a.action, a.details), ("paid", {"via": "minerva"}))
        # людина бачила старий стан — не перезаписуємо
        r = c.post(url, {"state": "refunded", "expect": "unpaid", "back": "https://evil.example/"})
        self.assertRedirects(r, page, fetch_redirect_response=False)                    # лише вкладка блоку
        self.new.refresh_from_db()
        self.assertEqual(self.new.payment_status, "paid")
        # інший стан зі списку; невідомий — ні
        c.post(url, {"state": "unpaid", "expect": "paid"})
        c.post(url, {"state": "bogus", "expect": "unpaid"})
        self.new.refresh_from_db()
        self.assertEqual(self.new.payment_status, "unpaid")
        self.assertEqual(ShopPortalAction.objects.filter(order=self.new).count(), 1)
        # не замовлення магазину — не змінюємо
        other = SalesOrder.objects.create(source="other", order_number="X-1", status="received", payment_status="unpaid")
        c.post(reverse("admin:shop_shoppayment_order_pay", args=[other.pk]), {"payment_status": "paid", "expect": "unpaid"})
        other.refresh_from_db()
        self.assertEqual(other.payment_status, "unpaid")
        # без права змінювати замовлення — ні кнопок, ні зміни
        deny = lambda user, perm, obj=None: perm != "sales.change_salesorder"  # noqa: E731
        with mock.patch.object(User, "has_perm", deny):
            self.assertNotIn(url, c.get(page).content.decode())
            self.assertEqual(c.post(url, {"payment_status": "paid", "expect": "unpaid"}).status_code, 403)
        self.new.refresh_from_db()
        self.assertEqual(self.new.payment_status, "unpaid")

    # ── прийняти / відхилити ──

    def test_accept_moves_to_processing_like_the_card(self):
        day = (self.today + datetime.timedelta(days=3)).isoformat()
        r = self.post("orders/PO-1/accept/", {"ship_by": day, "expect": "received"})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["order"]["status"], "processing")
        self.new.refresh_from_db()
        self.assertEqual((self.new.status, self.new.shipping_deadline.isoformat()), ("processing", day))
        self.assertTrue(self.new.status_source.startswith("Портал сайту · Slava"))
        self.assertTrue(LogEntry.objects.filter(object_id=str(self.new.pk)).exists())     # історія картки
        a = ShopPortalAction.objects.get(order=self.new)
        self.assertEqual((a.action, a.user, a.text), ("accept", self.boss, day))
        self.assertEqual(d["order"]["history"][0]["action"], "accept")
        again = self.post("orders/PO-1/accept/", {})
        self.assertEqual((again.status_code, again.json()["code"]), (409, "not_allowed"))

    def test_stale_expect_and_past_deadline(self):
        r = self.post("orders/PO-1/accept/", {"expect": "processing"})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "stale"))
        past = (self.today - datetime.timedelta(days=1)).isoformat()
        self.assertEqual(self.post("orders/PO-1/accept/", {"ship_by": past}).status_code, 400)
        self.assertEqual(self.post("orders/PO-1/fly/", {}).status_code, 400)
        self.assertEqual(self.post("orders/NOPE/accept/", {}).status_code, 404)
        self.new.refresh_from_db()
        self.assertEqual(self.new.status, "received")
        # давній строк, що вже стоїть у замовленні, — не помилка (портал підставляє його у форму)
        SalesOrder.objects.filter(pk=self.new.pk).update(shipping_deadline=past)
        self.assertEqual(self.post("orders/PO-1/accept/", {"ship_by": past}).status_code, 200)
        self.new.refresh_from_db()
        self.assertEqual((self.new.status, self.new.shipping_deadline.isoformat()), ("processing", past))

    def test_reject_needs_reason_and_keeps_note(self):
        SalesOrder.objects.filter(pk=self.new.pk).update(internal_note="Kunde ruft an")
        self.assertEqual(self.post("orders/PO-1/reject/", {"reason": ""}).json()["code"], "reason")
        r = self.post("orders/PO-1/reject/", {"reason": "Artikel nicht lieferbar"})
        self.assertEqual(r.status_code, 200, r.content)
        self.new.refresh_from_db()
        self.assertEqual(self.new.status, "cancelled")
        self.assertIn("Artikel nicht lieferbar", self.new.internal_note.splitlines()[0])
        self.assertTrue(self.new.internal_note.endswith("Kunde ruft an"))
        self.assertEqual(ShopPortalAction.objects.get(order=self.new).action, "reject")

    def test_note_with_long_old_note(self):
        self.assertEqual(intake._note_with("x" * 495, "✕ причина"), "x" * 495)
        self.assertTrue(intake._note_with("", "✕ " + "a" * 600).endswith("…"))
        self.assertLessEqual(len(intake._note_with("old", "✕ " + "a" * 600)), intake.NOTE_MAX)

    # ── відправлено / оплачено / нотатка ──

    def test_ship_sets_tracking_status_and_mails_buyer(self):
        from config.models import NotificationSettings
        ns = NotificationSettings.get()
        ns.customer_notify_enabled = True
        ns.save()
        self.assertEqual(self.post("orders/PO-1/ship/", {"carrier": "UPS"}).json()["code"], "tracking")
        with mock.patch("dashboard.notifications.send_ship_notification", return_value=True) as sent:
            r = self.post("orders/PO-1/ship/", {"carrier": "UPS", "tracking": "1Z 999 AA1 0123 4567 84"})
        self.assertEqual(r.status_code, 200, r.content)
        self.new.refresh_from_db()
        self.assertEqual((self.new.status, self.new.tracking_number, self.new.shipped_at),
                         ("shipped", "1Z999AA10123456784", self.today))
        self.assertTrue(self.new.shipments.filter(tracking_number="1Z999AA10123456784").exists())  # для трекінгу
        sent.assert_called_once()
        self.assertTrue(ShopPortalAction.objects.get(order=self.new).details["mail"])

    def test_ship_without_mail(self):
        with mock.patch("dashboard.notifications.send_ship_notification") as sent:
            r = self.post("orders/PO-1/ship/", {"carrier": "DHL", "tracking": "JD0123456789", "notify": False})
        self.assertEqual(r.status_code, 200, r.content)
        sent.assert_not_called()

    def test_paid_then_paid_rule_and_note(self):
        ShopOrder.objects.create(order=self.new, shop=self.shop)        # правило «Після оплати» — для замовлень сайту
        r = self.post("orders/PO-1/paid/", {})
        self.assertEqual(r.status_code, 200, r.content)
        self.new.refresh_from_db()
        self.assertEqual((self.new.payment_status, self.new.status), ("paid", "processing"))  # shop/paid_status.py
        self.assertFalse(self.post("orders/PO-1/paid/", {}).json()["ok"])
        stripe = self.order("PO-2", method="stripe", payment="unpaid")
        d = self.get("orders/PO-2/").json()
        self.assertFalse(d["actions"]["paid"]["ok"])
        self.assertIn("Stripe", d["actions"]["paid"]["why"])
        self.assertEqual(self.post("orders/PO-2/note/", {"text": "Ruft morgen an"}).status_code, 200)
        stripe.refresh_from_db()
        self.assertEqual(stripe.internal_note, "Ruft morgen an")
        self.assertEqual(self.post("orders/PO-2/note/", {"text": "x" * 501}).status_code, 400)

    # ── хто може ──

    def test_viewer_role_and_minerva_rights(self):
        self.staff.role = ShopStaff.ROLE_VIEWER
        self.staff.save()
        t = self.token()
        d = self.get("orders/PO-1/", t).json()
        self.assertFalse(any(a["ok"] for a in d["actions"].values()))
        self.assertEqual(d["actions"]["accept"]["why"], intake.READ_ONLY)
        self.assertEqual(self.post("orders/PO-1/accept/", {}, t).status_code, 403)
        clerk = User.objects.create_user("clerk", "c@x.y", "geheim-123", is_staff=True)
        clerk.profile.role = "accountant"                  # бачить продажі, але не змінює
        clerk.profile.save()
        ShopStaff.objects.create(shop=self.shop, user=clerk, role=ShopStaff.ROLE_MANAGER)
        t = self.token("clerk")
        self.assertEqual(self.get("orders/PO-1/", t).status_code, 200)
        self.assertEqual(self.post("orders/PO-1/accept/", {}, t).status_code, 403)
        self.new.refresh_from_db()
        self.assertEqual(self.new.status, "received")

    def test_shop_settings_switch_actions_off(self):
        self.shop.intake_mode = Shop.INTAKE_MINERVA
        self.shop.intake_ship = Shop.INTAKE_SHIP_MINERVA
        self.shop.save()
        d = self.get("orders/PO-1/").json()
        self.assertFalse(d["actions"]["accept"]["ok"])
        self.assertFalse(d["actions"]["ship"]["ok"])
        self.assertTrue(d["actions"]["note"]["ok"])
        r = self.post("orders/PO-1/accept/", {})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_allowed"))
        quote = self.order("Q-1", doc="QUOTE")
        self.shop.intake_mode = Shop.INTAKE_PORTAL
        self.shop.save()
        self.assertFalse(self.get("orders/Q-1/").json()["actions"]["accept"]["ok"])
        self.assertEqual(quote.portal_actions.count(), 0)

    # ── чекають прийняття ──

    def test_overdue_group_and_summary(self):
        info = ShopOrder.objects.create(order=self.new, shop=self.shop)
        ShopOrder.objects.filter(pk=info.pk).update(created_at=timezone.now() - datetime.timedelta(hours=30))
        fresh = self.order("PO-9")
        ShopOrder.objects.create(order=fresh, shop=self.shop)
        t = self.token()
        # Vorkasse ще не оплачено — не обробляють, тож і не прострочено
        self.assertEqual(self.get("orders/", t, group="overdue").json()["count"], 0)
        row = self.get("orders/PO-1/", t).json()["waiting"]
        self.assertEqual((row["awaiting_payment"], row["overdue"]), (True, False))
        # оплатили годину тому — строк рахується від оплати
        SalesOrder.objects.filter(pk=self.new.pk).update(payment_status="paid")
        ShopPortalAction.objects.create(shop=self.shop, order=self.new, action="paid")
        ShopPortalAction.objects.filter(order=self.new).update(at=timezone.now() - datetime.timedelta(hours=1))
        self.assertEqual(self.get("orders/", t, group="overdue").json()["count"], 0)
        self.assertEqual(self.get("orders/PO-1/", t).json()["waiting"]["hours"], 1)
        ShopPortalAction.objects.filter(order=self.new).update(at=timezone.now() - datetime.timedelta(hours=25))
        rows = self.get("orders/", t, group="overdue").json()["results"]
        self.assertEqual([o["order_number"] for o in rows], ["PO-1"])
        self.assertTrue(rows[0]["waiting"]["overdue"])
        s = self.get("", t).json()
        self.assertEqual(s["intake"]["overdue"], 1)
        self.assertTrue(s["intake"]["can_act"])
        self.shop.intake_hours = 0
        self.shop.save()
        self.assertEqual(self.get("orders/", t, group="overdue").json()["count"], 0)

    # ── нове замовлення з сайту ──

    def test_new_site_order_auto_and_notify(self):
        helper = User.objects.create_user("lager", "l@x.y", "pw-geheim-1", is_staff=True)
        self.shop.intake_mode = Shop.INTAKE_AUTO
        self.shop.save()
        self.shop.intake_notify.set([self.boss])
        self.shop.intake_handover.set([helper])
        o = self.order("PO-7")
        with mock.patch("agent.notify.deliver", return_value="🔔") as deliver, \
                self.captureOnCommitCallbacks(execute=True):
            ShopOrder.objects.create(order=o, shop=self.shop)
        o.refresh_from_db()
        self.assertEqual(o.status, "processing")
        self.assertEqual(ShopPortalAction.objects.get(order=o).action, "auto")
        subjects = {c.args[0].username: c.args[1]["subject"] for c in deliver.call_args_list}
        self.assertTrue(subjects["slava"].startswith("🆕 Нове замовлення PO-7"))
        self.assertTrue(subjects["lager"].startswith("✅ Прийнято: PO-7"))
        self.assertIn("https://www.example.com/marketplace/#order/PO-7",
                      [c.args[1]["link"] for c in deliver.call_args_list])

    def test_old_order_attached_to_account_is_not_new(self):
        self.shop.intake_mode = Shop.INTAKE_AUTO
        self.shop.save()
        old = self.order("PO-8", days=10)
        with self.captureOnCommitCallbacks(execute=True):
            ShopOrder.objects.create(order=old, shop=self.shop)
        old.refresh_from_db()
        self.assertEqual(old.status, "received")

    def test_accept_hands_over(self):
        helper = User.objects.create_user("lager", "l@x.y", "pw-geheim-1", is_staff=True)
        self.shop.intake_handover.set([helper])
        self.shop.intake_ship = Shop.INTAKE_SHIP_MINERVA
        self.shop.save()
        with mock.patch("agent.notify.deliver", return_value="🔔") as deliver:
            self.post("orders/PO-1/accept/", {})
        (user, m, link_text), _kw = deliver.call_args
        self.assertEqual((user, link_text), (helper, "Відкрити в Minerva"))
        self.assertIn("Прийняв: Slava", m["lines"])
        self.assertTrue(m["link"].endswith(f"/admin/sales/salesorder/{self.new.pk}/change/"))

    # ── налаштування в порталі ──

    def test_settings_in_portal(self):
        outsider = User.objects.create_user("nina", "n@x.y", "geheim-123", is_staff=True)
        t = self.token()
        s = self.get("intake/", t).json()
        self.assertTrue(s["can_edit"])
        self.assertEqual([p["id"] for p in s["people"]], [self.boss.pk])
        r = self.post("intake/", {"mode": "auto", "hours": 12, "ship": "minerva", "ship_mail": False,
                                  "notify": [self.boss.pk]}, t)
        self.assertEqual(r.status_code, 200, r.content)
        self.shop.refresh_from_db()
        self.assertEqual((self.shop.intake_mode, self.shop.intake_hours, self.shop.intake_ship,
                          self.shop.intake_ship_mail), ("auto", 12, "minerva", False))
        self.assertEqual(list(self.shop.intake_notify.all()), [self.boss])
        ev = ShopSiteEvent.objects.get(action="portal_intake")
        self.assertIn("intake_mode", ev.details["fields"])
        self.assertEqual(self.post("intake/", {"notify": [outsider.pk]}, t).status_code, 400)
        self.assertEqual(self.post("intake/", {"mode": "wild"}, t).status_code, 400)
        self.assertEqual(self.post("intake/", {"hours": 9999}, t).status_code, 400)
        self.staff.role = ShopStaff.ROLE_VIEWER
        self.staff.save()
        t = self.token()
        self.assertFalse(self.get("intake/", t).json()["can_edit"])
        self.assertEqual(self.post("intake/", {"hours": 5}, t).status_code, 403)

    def test_no_token_no_action(self):
        r = self.site().post(PORTAL + "orders/PO-1/accept/", {}, format="json")
        self.assertEqual(r.status_code, 401)
        self.new.refresh_from_db()
        self.assertEqual(self.new.status, "received")
