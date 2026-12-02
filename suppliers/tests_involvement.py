"""🧾 Де вже працювали з постачальником — на картці візитки: закупівлі, запити (RFQ), проєкти, посилання за правами.

python manage.py test suppliers.tests_involvement --settings=tabele.settings_test
"""
import datetime
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from inventory.models import Product, PurchaseOrder, PurchaseOrderLine, Supplier
from suppliers.models import SupplierMedia, SupplierRequest, SupplierRequestRecipient as R
from suppliers.services import involvement
from suppliers.tests import Base, png


class InvolvementTests(Base):
    def setUp(self):
        super().setUp()
        from projects.models import Project, ProjectLink
        self.po = PurchaseOrder.objects.create(supplier=self.supplier, status=PurchaseOrder.Status.RECEIVED,
                                               order_date=datetime.date(2026, 10, 2), currency="USD")
        prod = Product.objects.create(sku="AN120202-01H", name="Antenna")
        PurchaseOrderLine.objects.create(purchase_order=self.po, product=prod, qty_ordered=30,
                                         unit_price=Decimal("36.31"))
        PurchaseOrder.objects.create(supplier=self.supplier, status=PurchaseOrder.Status.CANCELLED)
        self.project = Project.objects.create(name="Antenna 5G")
        ProjectLink.objects.create(project=self.project, purchase_order=self.po)
        self.req = SupplierRequest.objects.create(title="PCB 2L 160×77", owner=self.user, account=self.account,
                                                  status=SupplierRequest.ANSWERED)
        R.objects.create(request=self.req, supplier=self.supplier, email="anna@pcbway.com", state=R.QUOTED,
                         chosen=True)
        self.card = SupplierMedia.objects.create(created_by=self.user, supplier=self.supplier,
                                                 state=SupplierMedia.APPLIED,
                                                 extracted={"name": "Shenzhen PCBWay", "email": "anna@pcbway.com"})
        self.card.image.save("c.png", SimpleUploadedFile("c.png", png()), save=True)

    def test_summary(self):
        inv = involvement.summary(self.supplier, self.user)
        self.assertEqual(inv["pos_total"], 1)                                 # скасовану — ні
        po = inv["pos"][0]
        self.assertEqual((po["state"], po["what"], po["sum"]), ("отримано", "AN120202-01H", "1 089,30 USD".replace(" ", "\xa0", 1)))
        self.assertEqual(po["url"], reverse("admin:inventory_purchaseorder_change", args=[self.po.pk]))
        self.assertEqual((inv["rfqs"][0]["code"], inv["rfqs"][0]["chosen"]), (self.req.code, True))
        self.assertEqual([p["code"] for p in inv["projects"]], [self.project.code])
        self.assertFalse(inv["empty"])
        other = Supplier.objects.create(name="Nobody")
        self.assertTrue(involvement.summary(other, self.user)["empty"])

    def test_card_page_shows_links_for_linked_and_similar(self):
        page = self.client.get(reverse("admin:inventory_supplier_card_review", args=[self.card.pk])).content.decode()
        self.assertIn("🛒 Закупівлі", page)
        self.assertIn(reverse("admin:inventory_purchaseorder_change", args=[self.po.pk]), page)
        self.assertIn(reverse("admin:suppliers_supplierrequest_work", args=[self.req.pk]), page)
        self.assertIn(reverse("admin:projects_project_change", args=[self.project.pk]), page)
        self.assertGreaterEqual(page.count('class="cr-inv"'), 2)              # прив'язаний + «схоже, вже є»

    def test_links_only_where_the_viewer_may_go(self):
        class Viewer:                       # бачить постачальників, але не закупівлі, запити й проєкти
            def has_perm(self, perm):
                return perm == "inventory.view_supplier"
        inv = involvement.summary(self.supplier, Viewer())
        self.assertEqual((inv["pos"][0]["url"], inv["rfqs"][0]["url"], inv["projects"][0]["url"]), ("", "", ""))
        self.assertEqual(inv["pos"][0]["code"], self.po.code or f"#{self.po.pk}")
