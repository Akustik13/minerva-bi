"""📷 Сторінка закупівлі: перетягнути фото й файли → документи закупівлі (PurchaseOrderAdmin.docs_upload_view,
inventory/services/po_documents.py, static/admin/js/po_drop.js) і «× скільки замовили» в колонці «Що замовляли».

python manage.py test inventory.tests_po_drop --settings=tabele.settings_test
"""
import io
import os
import shutil
import tempfile
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import UserProfile
from inventory.models import Product, PurchaseOrder, PurchaseOrderDocument as D, PurchaseOrderLine, Supplier
from inventory.services import po_documents


def png(color=(200, 30, 30)):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (300, 200), color).save(out, "PNG")
    return out.getvalue()


class Base(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        over = override_settings(MEDIA_ROOT=self.media)
        over.enable()
        self.addCleanup(over.disable)
        self.user = User.objects.create_superuser("slava", "s@x.y", "p")
        self.client.force_login(self.user)
        self.supplier = Supplier.objects.create(name="HongRong")
        self.po = PurchaseOrder.objects.create(supplier=self.supplier, status="ordered", code="PO-16")
        self.upload = reverse("admin:inventory_purchaseorder_docs_upload", args=[self.po.pk])

    def send(self, name, data, category=None):
        body = {"file": SimpleUploadedFile(name, data)}
        if category:
            body["category"] = category
        return self.client.post(self.upload, body)

    def reader(self):
        u = User.objects.create_user("vera", "v@x.y", "p", is_staff=True)
        UserProfile.objects.filter(user=u).update(role="readonly", allowed_modules=["inventory"])
        return User.objects.get(pk=u.pk)


class CategoryTests(TestCase):
    def test_photos_go_to_photo_unless_named_as_a_document(self):
        self.assertEqual(po_documents.upload_category("IMG_20261209_101500.jpg"), D.PHOTO)
        self.assertEqual(po_documents.upload_category("box label.HEIC"), D.PHOTO)
        self.assertEqual(po_documents.upload_category("order-box.png"), D.PHOTO)     # «order» на фото — не PO
        self.assertEqual(po_documents.upload_category("Zahlung Screenshot.png"), D.PAYMENT)
        self.assertEqual(po_documents.upload_category("Invoice PI-HR-031.jpg"), D.INVOICE)
        self.assertEqual(po_documents.upload_category("PI-HR-031 Proforma.pdf"), D.INVOICE)
        self.assertEqual(po_documents.upload_category("notes.txt"), D.OTHER)
        self.assertEqual(po_documents.upload_category("IMG_1.jpg", D.QUALITY), D.QUALITY)
        with self.assertRaises(ValueError):
            po_documents.upload_category("IMG_1.jpg", "nope")


class UploadTests(Base):
    def test_photo_is_added_at_once_with_thumbnail(self):
        r = self.send("IMG_0001.png", png())
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()
        self.assertTrue(d["ok"] and d["created"])
        doc = D.objects.get(pk=d["doc"]["pk"])
        self.assertEqual((doc.purchase_order_id, doc.category, doc.source, doc.uploaded_by_id),
                         (self.po.pk, D.PHOTO, D.UPLOAD, self.user.pk))
        self.assertTrue(doc.file.name.startswith(f"purchase_orders/{self.po.pk}/photo/"))
        self.assertEqual(d["doc"]["category_label"], "📷 Фото (плати, товар, коробки, упаковка)")
        self.assertTrue(d["doc"]["image"])
        t = self.client.get(d["doc"]["thumb"])
        self.assertEqual((t.status_code, t["Content-Type"]), (200, "image/jpeg"))
        self.assertTrue(t.content.startswith(b"\xff\xd8"))
        # той самий вміст удруге — наявний документ
        again = self.send("copy.png", png()).json()
        self.assertEqual((again["created"], again["doc"]["pk"]), (False, doc.pk))
        self.assertEqual(self.po.documents.count(), 1)

    def test_chosen_category_and_documents(self):
        d = self.send("scan.png", png((0, 0, 255)), D.SHIPPING).json()
        self.assertEqual(d["doc"]["category"], D.SHIPPING)
        d = self.send("Invoice PI-HR-031.pdf", b"%PDF-1.4 test").json()
        self.assertEqual((d["doc"]["category"], d["doc"]["image"], d["doc"]["thumb"]), (D.INVOICE, False, ""))

    def test_refusals(self):
        self.assertEqual(self.client.get(self.upload).status_code, 405)
        self.assertEqual(self.client.post(self.upload).status_code, 400)                      # без файлу
        self.assertEqual(self.send("x.png", png(), "nope").status_code, 400)
        r = self.send("virus.exe", b"MZ")
        self.assertEqual(r.status_code, 400)
        self.assertIn("не приймаємо", r.json()["error"])
        missing = reverse("admin:inventory_purchaseorder_docs_upload", args=[self.po.pk + 99])
        self.assertEqual(self.client.post(missing, {"file": SimpleUploadedFile("a.png", png())}).status_code, 404)
        self.assertFalse(self.po.documents.exists())

    def test_reader_cannot_upload_or_delete(self):
        doc = D.objects.get(pk=self.send("IMG_1.png", png()).json()["doc"]["pk"])
        self.client.force_login(self.reader())
        r = self.client.post(self.upload, {"file": SimpleUploadedFile("IMG_2.png", png((1, 2, 3)))})
        self.assertEqual(r.status_code, 403)
        url = reverse("admin:inventory_purchaseorder_docs_delete", args=[self.po.pk, doc.pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(D.objects.filter(pk=doc.pk).exists())
        # мініатюру бачить і переглядач
        self.assertEqual(self.client.get(reverse("admin:inventory_purchaseorder_docs_thumb",
                                                 args=[self.po.pk, doc.pk])).status_code, 200)

    def test_remove_just_added(self):
        doc = D.objects.get(pk=self.send("IMG_1.png", png()).json()["doc"]["pk"])
        path = doc.file.path
        url = reverse("admin:inventory_purchaseorder_docs_delete", args=[self.po.pk, doc.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        other = PurchaseOrder.objects.create(supplier=self.supplier, code="PO-17")
        wrong = reverse("admin:inventory_purchaseorder_docs_delete", args=[other.pk, doc.pk])
        self.assertEqual(self.client.post(wrong).status_code, 404)                         # чужа закупівля
        self.assertEqual(self.client.post(url).json(), {"ok": True})
        self.assertFalse(D.objects.filter(pk=doc.pk).exists())
        self.assertFalse(os.path.exists(path))


class PageTests(Base):
    def change(self):
        r = self.client.get(reverse("admin:inventory_purchaseorder_change", args=[self.po.pk]))
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def test_drop_zone_config_only_with_change_right(self):
        html = self.change()
        self.assertIn('id="po-drop-cfg"', html)
        self.assertIn("admin/js/po_drop.js?v=1", html)
        self.assertIn(self.upload, html)
        self.client.force_login(self.reader())
        html = self.change()
        self.assertNotIn('id="po-drop-cfg"', html)
        self.assertNotIn("po_drop.js", html)

    def test_photos_shown_as_thumbnails(self):
        photo = D.objects.get(pk=self.send("IMG_1.png", png()).json()["doc"]["pk"])
        self.send("PI-1.pdf", b"%PDF-1.4 x")
        html = self.change()
        thumb = reverse("admin:inventory_purchaseorder_docs_thumb", args=[self.po.pk, photo.pk])
        self.assertIn('class="po-pics"', html)
        self.assertIn(f'src="{thumb}"', html)
        self.assertIn(">PI-1.pdf</a>", html)                                   # документ — рядком, як раніше

    def test_add_page_has_no_zone(self):
        r = self.client.get(reverse("admin:inventory_purchaseorder_add"))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('id="po-drop-cfg"', r.content.decode())

    def test_script_asset(self):
        with open(os.path.join(settings.BASE_DIR, "static", "admin", "js", "po_drop.js"), encoding="utf-8") as f:
            js = f.read()
        self.assertIn("'X-CSRFToken'", js)
        self.assertIn("input[type=\"file\"]:not([data-po-drop])", js)          # поле файлу таблиці — як завжди
        self.assertIn("addEventListener('paste'", js)


class OrderedQtyTests(Base):
    def row(self):
        r = self.client.get(reverse("admin:inventory_purchaseorder_changelist"), {"view": "all"})
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def test_each_item_shows_how_many_were_ordered(self):
        a = Product.objects.create(sku="TM270402-04H", name="A")
        b = Product.objects.create(sku="TM270402-03H", name="B")
        PurchaseOrderLine.objects.create(purchase_order=self.po, product=a, qty_ordered=Decimal("2000"))
        PurchaseOrderLine.objects.create(purchase_order=self.po, product=a, qty_ordered=Decimal("500"))
        PurchaseOrderLine.objects.create(purchase_order=self.po, product=b, qty_ordered=Decimal("2500"),
                                         qty_received=Decimal("1300"))
        PurchaseOrderLine.objects.create(purchase_order=self.po, description="SMA Female R/A PCB", qty_ordered=10)
        html = self.row()
        self.assertIn('TM270402-04H</a><span class="po-qty" title="Замовлено, шт."> × 2500</span>', html)
        self.assertIn("1300/2500</span> <a", html)                               # отримано частково — як раніше
        self.assertIn('TM270402-03H</a><span class="po-qty" title="Замовлено, шт."> × 2500</span>', html)
        self.assertIn('<span translate="no">SMA Female R/A PCB</span><span class="po-qty" title="Замовлено, шт."> × 10'
                      '</span>', html)

    def test_codes_without_lines_have_no_quantity(self):
        self.po.ordered_skus = "TR240401-01"
        self.po.save(update_fields=["ordered_skus"])
        html = self.row()
        self.assertIn('<span translate="no">TR240401-01</span>', html)
        self.assertNotIn("po-qty", html.split("TR240401-01", 1)[1][:80])
