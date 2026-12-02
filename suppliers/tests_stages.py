"""🚦 Етапи постачальників: один етап, причина, історія переходів, автоматично з запитів (RFQ), перенесення старих
«Потенційний», чипи над списком з вибором людини, «🚦 Змінити етап…», етап на візитках.

python manage.py test suppliers.tests_stages --settings=tabele.settings_test
"""
import importlib

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from inventory.models import Supplier
from suppliers.models import SupplierEvent, SupplierMedia, SupplierRequest, SupplierRequestRecipient as R
from suppliers.services import stages
from suppliers.tests import Base, png

S = Supplier


class StageTests(Base):
    def stage_events(self, s):
        return list(SupplierEvent.objects.filter(supplier=s, kind=SupplierEvent.STAGE).values_list("text", flat=True))

    def test_manual_change_with_reason_and_history(self):
        s = Supplier.objects.create(name="Ring PCB", status=S.STATUS_POTENTIAL)
        with self.assertRaises(ValueError):
            stages.set_stage(s, S.STATUS_REJECTED, user=self.user)              # без причини — ні
        self.assertTrue(stages.set_stage(s, S.STATUS_REJECTED, user=self.user, reason="MOQ 10 000"))
        s.refresh_from_db()
        self.assertEqual((s.status, s.stage_reason), (S.STATUS_REJECTED, "MOQ 10 000"))
        self.assertIsNotNone(s.stage_at)
        ev = SupplierEvent.objects.get(supplier=s, kind=SupplierEvent.STAGE)
        self.assertEqual((ev.text, ev.user), ("🌱 Нові → ✖ Не підходить: MOQ 10 000", self.user))
        s.stage_reason = ""
        with self.assertRaises(ValidationError):
            s.clean()                                                             # картка: «✖» без причини — ні
        s.refresh_from_db()
        info = stages.info(s)
        self.assertEqual((info["label"], info["reason"], info["days"]), ("✖ Не підходить", "MOQ 10 000", 0))
        self.assertEqual(len(info["history"]), 1)

    def test_rfq_moves_stage_but_not_human_decisions(self):
        new = Supplier.objects.create(name="HongRong", status=S.STATUS_POTENTIAL)
        ours = Supplier.objects.create(name="JY", status=S.STATUS_ACTIVE)
        req = SupplierRequest.objects.create(title="PCB", owner=self.user, account=self.account)
        r1 = R.objects.create(request=req, supplier=new, email="a@hr.com", state=R.SENT)
        R.objects.create(request=req, supplier=ours, email="c@jy.com", state=R.SENT)
        new.refresh_from_db()
        self.assertEqual(new.status, S.STATUS_WAITING)
        self.assertEqual(Supplier.objects.get(pk=ours.pk).status, S.STATUS_ACTIVE)     # «Працюємо» — не чіпаємо
        r1.state = R.QUOTED
        r1.save()
        new.refresh_from_db()
        self.assertEqual(new.status, S.STATUS_REPLIED)
        self.assertEqual(self.stage_events(new), [f"⏳ Чекаємо відповідь → 💬 Відповіли · Minerva: відповіли на запит "
                                                  f"{req.code}", f"🌱 Нові → ⏳ Чекаємо відповідь · Minerva: "
                                                                  f"надіслали запит {req.code}"])
        stages.set_stage(new, S.STATUS_PAUSED, user=self.user, reason="зараз не треба")
        r1.save()                                                                  # ще раз — етап людини лишається
        self.assertEqual(Supplier.objects.get(pk=new.pk).status, S.STATUS_PAUSED)

    def test_migration_moves_old_potential_by_rfq(self):
        mig = importlib.import_module("suppliers.migrations.0022_supplier_stages")
        a = Supplier.objects.create(name="A", status=S.STATUS_POTENTIAL)
        b = Supplier.objects.create(name="B", status=S.STATUS_POTENTIAL)
        c = Supplier.objects.create(name="C", status=S.STATUS_POTENTIAL)
        req = SupplierRequest.objects.create(title="PCB", owner=self.user, account=self.account)
        R.objects.filter(pk__in=[R.objects.create(request=req, supplier=a, email="a@a.com").pk,
                                 R.objects.create(request=req, supplier=b, email="b@b.com").pk])   # без сигналу
        R.objects.filter(supplier=a).update(state=R.SENT)
        R.objects.filter(supplier=b).update(state=R.QUOTED)
        S.objects.filter(pk__in=[a.pk, b.pk]).update(status=S.STATUS_POTENTIAL)
        mig.forwards(apps, None)
        self.assertEqual(dict(S.objects.filter(pk__in=[a.pk, b.pk, c.pk]).values_list("name", "status")),
                         {"A": "waiting", "B": "replied", "C": "potential"})
        self.assertIn(req.code, self.stage_events(a)[0])

    def test_list_chips_remembered_and_stage_column(self):
        url = reverse("admin:inventory_supplier_changelist")
        Supplier.objects.create(name="Fresh", status=S.STATUS_POTENTIAL)
        s = Supplier.objects.create(name="Writing", status=S.STATUS_CONTACT, next_step="надіслати RFQ")
        stages.set_stage(Supplier.objects.create(name="Nope", status=S.STATUS_REVIEW), S.STATUS_REJECTED,
                         user=self.user, reason="лише кабелі")
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)                                   # уперше — «Усі»
        chips = {c["key"]: c["count"] for row in page.context["cl"].sup_chips for c in row["items"]}
        self.assertEqual((chips["new"], chips["search"], chips["contact"], chips["rejected"]), (1, 1, 1, 1))
        page = self.client.get(url + "?view=search").content.decode()
        self.assertIn("Writing", page)
        self.assertNotIn("Fresh", page)
        self.assertIn("→ <span translate=\"no\">надіслати RFQ</span>", page)
        again = self.client.get(url)                                              # без параметрів — останній вибір
        self.assertEqual(again.status_code, 302)
        self.assertTrue(again["Location"].endswith("?view=search"))
        page = self.client.get(url + "?status__exact=rejected").content.decode()  # старе посилання — той самий чип
        self.assertIn("лише кабелі", page)
        self.assertNotIn(">Writing<", page)
        self.assertEqual(s.pk, Supplier.objects.get(name="Writing").pk)

    def test_stage_page_for_selected(self):
        a = Supplier.objects.create(name="A", status=S.STATUS_POTENTIAL)
        b = Supplier.objects.create(name="B", status=S.STATUS_REVIEW)
        url = reverse("admin:inventory_supplier_stage") + f"?ids={a.pk},{b.pk}"
        self.assertContains(self.client.get(url), "🚦 Новий етап")
        page = self.client.post(url, {"ids": f"{a.pk},{b.pk}", "status": "rejected", "reason": ""})
        self.assertContains(page, "чому не підходить")
        self.assertEqual(Supplier.objects.get(pk=a.pk).status, S.STATUS_POTENTIAL)
        resp = self.client.post(url, {"ids": f"{a.pk},{b.pk}", "status": "contact", "next_step": "RFQ на плати",
                                      "next_date": "2026-12-10"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(set(Supplier.objects.filter(pk__in=[a.pk, b.pk]).values_list("status", "next_step")),
                         {("contact", "RFQ на плати")})
        self.assertEqual(SupplierEvent.objects.filter(kind=SupplierEvent.STAGE, user=self.user).count(), 2)

    def test_cards_show_stage_reason_history_and_filter(self):
        s = Supplier.objects.create(name="Merchant Corp", status=S.STATUS_REVIEW)
        stages.set_stage(s, S.STATUS_REJECTED, user=self.user, reason="лише великі партії")
        m = SupplierMedia.objects.create(created_by=self.user, supplier=s, state=SupplierMedia.APPLIED,
                                         extracted={"name": "Merchant Corp"})
        m.image.save("c.png", SimpleUploadedFile("c.png", png()), save=True)
        other = SupplierMedia.objects.create(created_by=self.user, supplier=self.supplier, state=SupplierMedia.APPLIED)
        other.image.save("d.png", SimpleUploadedFile("d.png", png()), save=True)
        cards = reverse("admin:inventory_supplier_cards")
        page = self.client.get(cards).content.decode()
        self.assertIn("✖ Не підходить", page)
        self.assertIn("лише великі партії", page)
        self.assertIn("Як рухався (1)", page)
        page = self.client.get(cards + "?stage=rejected").content.decode()
        self.assertIn("Merchant Corp", page)
        self.assertNotIn(self.supplier.name, page)
        review = self.client.get(reverse("admin:inventory_supplier_card_review", args=[m.pk])).content.decode()
        self.assertIn("лише великі партії", review)

    def test_mcp_rejected_needs_reason(self):
        from agent.tools import ToolError
        from agent.tools_suppliers import clean_fields
        with self.assertRaises(ToolError):
            clean_fields({"status": "rejected"})
        self.assertEqual(clean_fields({"status": "rejected", "stage_reason": "дорого"})["status"], "rejected")
