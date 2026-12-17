"""Етикетки UPS з кількома коробками: кожна коробка — своя сторінка A4 (раніше всі на одній сторінці поруч).

    python manage.py test shipping.tests_ups_labels --settings=tabele.settings_test
"""
import base64
import io

from PIL import Image, ImageDraw
from pypdf import PdfReader

from shipping.models import Shipment
from shipping.tests_booking import BookingBase
from shipping.ups_client import _gif_label_to_a4_pdf, repair_label, split_stacked


def label(text, w=1400, h=800):
    img = Image.new('RGB', (w, h), 'white')
    ImageDraw.Draw(img).text((50, 50), text, fill='black')
    return img


def stacked(n):
    img = Image.new('RGB', (1400, 800 * n), 'white')
    for i in range(n):
        img.paste(label(f'BOX {i + 1}'), (0, 800 * i))
    buf = io.BytesIO()
    img.save(buf, format='GIF')
    return buf.getvalue()


def pages(pdf_b64):
    return len(PdfReader(io.BytesIO(base64.b64decode(pdf_b64))).pages)


class UPSLabelPagesTests(BookingBase):
    def test_split_stacked(self):
        img = Image.open(io.BytesIO(stacked(3)))
        self.assertEqual([p.size for p in split_stacked(img)], [(1400, 800)] * 3)   # за пропорціями
        self.assertEqual(len(split_stacked(img, 3)), 3)
        self.assertEqual(len(split_stacked(label('one'))), 1)
        self.assertEqual(len(split_stacked(Image.new('RGB', (1218, 812 * 3)))), 3)   # інший розмір GIF UPS
        self.assertEqual(len(split_stacked(Image.new('RGB', (1218, 812)))), 1)

    def test_one_page_per_box(self):
        gif = base64.b64encode(stacked(2)).decode()
        self.assertEqual(pages(_gif_label_to_a4_pdf(gif, parts=2)), 2)
        self.assertEqual(pages(_gif_label_to_a4_pdf(base64.b64encode(stacked(1)).decode())), 1)

    def test_repair_old_label_once(self):
        d = self.media / 'shipping' / 'labels'
        d.mkdir(parents=True)
        (d / 'ups_1_1Z1.gif').write_bytes(stacked(2))
        (d / 'ups_1_1Z1.pdf').write_bytes(base64.b64decode(_gif_label_to_a4_pdf(
            base64.b64encode(stacked(2)).decode())))                                # стара: одна сторінка
        Shipment.objects.filter(pk=self.shipment.pk).update(
            label_url='/media/shipping/labels/ups_1_1Z1.pdf', package_tracking=['1Z1', '1Z2'])
        self.shipment.refresh_from_db()
        self.assertEqual(len(PdfReader(str(d / 'ups_1_1Z1.pdf')).pages), 1)
        self.client.get(f'/admin/shipping/shipment/{self.shipment.pk}/detail/')     # сторінка лагодить сама
        self.assertEqual(len(PdfReader(str(d / 'ups_1_1Z1.pdf')).pages), 2)
        self.assertFalse(repair_label(self.shipment))                              # уже по сторінці на коробку
