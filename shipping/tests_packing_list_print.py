"""«🖨️ Пакувальний лист» на сторінці відправлення (ShipmentAdmin.packing_list_print_view).

    python manage.py test shipping.tests_packing_list_print --settings=tabele.settings_test
"""
from unittest import mock

from django.core.files.base import ContentFile

from shipping.models import PackingList
from shipping.tests_booking import BookingBase


def fake_generate(pl):
    pl.pdf_file.save(f"Packing List_{pl.number}.pdf", ContentFile(b"%PDF-1.4 test"), save=False)
    pl.save()


class PackingListPrintTests(BookingBase):
    def setUp(self):
        super().setUp()
        self.url = f"/admin/shipping/shipment/{self.shipment.pk}/packing-list/"
        self.detail = f"/admin/shipping/shipment/{self.shipment.pk}/detail/"

    def test_button_creates_once_and_prints(self):
        self.assertContains(self.client.get(self.detail), "Створити й друкувати пакувальний лист")
        self.assertEqual(self.client.get(self.url).status_code, 302)        # GET нічого не створює
        self.assertFalse(PackingList.objects.exists())
        with mock.patch("shipping.services.packing_list_service.generate_files", side_effect=fake_generate) as gen:
            page = self.client.post(self.url)
            self.assertContains(page, "?file=1")
            self.client.post(self.url)                                       # повтор — той самий лист
        self.assertEqual(gen.call_count, 1)
        pl = PackingList.objects.get()
        self.assertEqual((pl.shipment, pl.sales_order, pl.number), (self.shipment, self.order, "300002"))
        pdf = self.client.get(self.url + "?file=1")
        self.assertEqual((pdf["Content-Type"], pdf["X-Frame-Options"]), ("application/pdf", "SAMEORIGIN"))
        page = self.client.get(self.detail)
        self.assertContains(page, "Друкувати пакувальний лист")
        self.assertContains(page, f"/packing-lists/{pl.pk}/edit/")

    def test_viewer_cannot_create(self):
        with mock.patch("shipping.admin.ShipmentAdmin.has_change_permission", return_value=False), \
                mock.patch("shipping.services.packing_list_service.generate_files") as gen:
            self.client.post(self.url)
            page = self.client.get(self.detail)
        gen.assert_not_called()
        self.assertFalse(PackingList.objects.exists())
        self.assertNotContains(page, "Створити й друкувати пакувальний лист")
