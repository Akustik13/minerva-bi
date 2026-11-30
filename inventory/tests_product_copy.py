"""📋 Копіювати товар (inventory/services/product_copy.py, inventory/admin_copy.py).

    python manage.py test inventory.tests_product_copy --settings=tabele.settings_test
"""
import shutil
import tempfile
from decimal import Decimal as D

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings

from inventory.models import Product, ProductAlias, ProductComponent, ProductPriceHistory
from inventory.services import product_copy
from inventory.tests_stock import StockBase


class CopyBase(StockBase):
    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.cable = Product.objects.create(sku="CA-1", kind=Product.Kind.COMPONENT)
        self.src = Product.objects.create(
            sku="AN-SMA", name="Antenna SMA", category="antenna", bom_type=Product.BomType.KEY,
            manufacturer="Sevskiy", purchase_price=D("10"), sale_price=D("20"), reorder_point=5,
            tech_attributes={"Connector": "SMA"}, hs_code="851770", country_of_origin="DE", net_weight_g=D("12.5"),
            image_url="https://example.com/a.jpg", image_key="AN-SMA", shop_min_qty=10, lifecycle_status="eol",
            is_active=False, sku_short="AS")
        self.src.image.save("an.jpg", SimpleUploadedFile("an.jpg", b"\xff\xd8\xff fake jpeg"), save=True)
        ProductComponent.objects.create(parent=self.src, component=self.cable, qty_per=D("0.5"),
                                        alt_group="Кабель", alt_order=2, note="50cm")
        from inventory.services.base_prices import set_base_prices
        set_base_prices(self.src, [{"qty": 1, "price": "20"}, {"qty": 10, "price": "18"}])
        self.receive(self.src, 7)
        ProductAlias.objects.create(alias="AN-SMA-OLD", product=self.src)


class CopyServiceTests(CopyBase):
    def test_copy_everything(self):
        new, done = product_copy.copy_product(self.src, "AN-RPSMA", name="Antenna RP-SMA")
        self.assertEqual((new.name, new.category, new.manufacturer, new.bom_type), ("Antenna RP-SMA", "antenna",
                                                                                    "Sevskiy", "key"))
        self.assertEqual((new.purchase_price, new.sale_price, new.shop_min_qty), (D("10"), D("20"), 10))
        self.assertEqual(new.tech_attributes, {"Connector": "SMA"})
        self.assertEqual((new.hs_code, new.net_weight_g, new.image_key), ("851770", D("12.5"), "AN-SMA"))
        self.assertEqual(new.base_prices, self.src.base_prices)
        self.assertTrue(ProductPriceHistory.objects.filter(product=new, note__contains="Скопійовано з AN-SMA").exists())
        # нова копія — активна, без статусу життєвого циклу, без короткого артикула
        self.assertEqual((new.is_active, new.lifecycle_status, new.sku_short), (True, "active", ""))
        # BOM — з групою заміни
        pc = ProductComponent.objects.get(parent=new)
        self.assertEqual((pc.component_id, pc.qty_per, pc.alt_group, pc.alt_order, pc.note),
                         (self.cable.pk, D("0.5"), "Кабель", 2, "50cm"))
        # фото — окремий файл з тим самим вмістом
        self.assertTrue(new.image)
        self.assertNotEqual(new.image.name, self.src.image.name)
        with new.image.open("rb") as f:
            self.assertEqual(f.read(), b"\xff\xd8\xff fake jpeg")
        self.assertIn("файл фото скопійовано", done)
        # не копіюється: залишок, аліаси
        self.assertEqual(self.nums(new), (0, 0, 0))
        self.assertFalse(ProductAlias.objects.filter(product=new).exists())

    def test_only_selected_groups(self):
        new, _ = product_copy.copy_product(self.src, "AN-X", groups=["params"])
        self.assertEqual(new.tech_attributes, {"Connector": "SMA"})
        self.assertIsNone(new.purchase_price)
        self.assertEqual(new.base_prices, [])
        self.assertFalse(ProductComponent.objects.filter(parent=new).exists())
        self.assertFalse(new.image)
        self.assertEqual(new.name, "Antenna SMA")                  # назва — як в оригіналу, якщо не задано

    def test_packaging_copied(self):
        from shipping.models import PackagingMaterial, ProductPackaging
        box = PackagingMaterial.objects.create(name="Box S", length_cm=10, width_cm=10, height_cm=5)
        ProductPackaging.objects.create(product=self.src, packaging=box, qty_per_box=20, estimated_weight_g=300)
        new, done = product_copy.copy_product(self.src, "AN-PK")
        pp = ProductPackaging.objects.get(product=new)
        self.assertEqual((pp.packaging_id, pp.qty_per_box, pp.estimated_weight_g), (box.pk, 20, 300))

    def test_sku_checks(self):
        for sku in ("", "  ", "an-sma", "AN-SMA-OLD"):
            with self.subTest(sku=sku), self.assertRaises(product_copy.ProductCopyError):
                product_copy.copy_product(self.src, sku)
        self.assertEqual(Product.objects.filter(sku__icontains="AN-SMA").count(), 1)


class CopyPagesTests(CopyBase):
    def test_page_creates_and_opens_the_new_card(self):
        c = self.admin_client()
        url = f"/admin/inventory/product/{self.src.pk}/copy/"
        r = c.get(url)
        self.assertContains(r, 'name="sku"')
        self.assertContains(r, "Не копіюється")
        r = c.post(url, {"sku": "AN-N", "name": "Antenna N", "groups": ["main", "params", "bom"]})
        new = Product.objects.get(sku="AN-N")
        self.assertRedirects(r, f"/admin/inventory/product/{new.pk}/change/", fetch_redirect_response=False)
        self.assertIsNone(new.purchase_price)                       # ціни не вибрали
        self.assertTrue(ProductComponent.objects.filter(parent=new).exists())
        self.assertTrue(LogEntry.objects.filter(object_id=str(new.pk), change_message__contains="Скопійовано з AN-SMA")
                        .exists())

    def test_taken_sku_keeps_the_form(self):
        c = self.admin_client()
        r = c.post(f"/admin/inventory/product/{self.src.pk}/copy/", {"sku": "AN-SMA", "groups": ["main"]})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "уже є")

    def test_list_action_and_card_button(self):
        c = self.admin_client()
        r = c.post("/admin/inventory/product/", {"action": "action_copy_product", "_selected_action": [self.src.pk]})
        self.assertEqual(r["Location"], f"/admin/inventory/product/{self.src.pk}/copy/")
        r = c.post("/admin/inventory/product/", {"action": "action_copy_product",
                                                 "_selected_action": [self.src.pk, self.cable.pk]}, follow=True)
        self.assertContains(r, "Виберіть один товар")
        r = c.get(f"/admin/inventory/product/{self.src.pk}/change/")
        self.assertContains(r, f"/admin/inventory/product/{self.src.pk}/copy/")

    def test_viewer_cannot_copy(self):
        from config.models import SystemSettings
        from core.models import UserProfile
        s = SystemSettings.objects.get_or_create(pk=1)[0]
        s.is_onboarding_complete = True
        s.save()
        u = User.objects.create_user("viewer", "v@example.com", "p", is_staff=True)
        prof, _ = UserProfile.objects.get_or_create(user=u)
        prof.role = "readonly"
        prof.save()
        self.client.force_login(u)
        r = self.client.post(f"/admin/inventory/product/{self.src.pk}/copy/", {"sku": "AN-V", "groups": ["main"]})
        self.assertIn(r.status_code, (302, 403))
        self.assertFalse(Product.objects.filter(sku="AN-V").exists())
