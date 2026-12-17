"""🖼 Мініатюра фото товару в картках списку замовлень ({% product_thumb %}, inventory/templatetags/product_thumbs.py).

    python manage.py test sales.tests_card_thumbs --settings=tabele.settings_test
"""
from django.template import Context, Template

from inventory.models import Product
from inventory.tests_stock import StockBase


class CardThumbTests(StockBase):
    def test_tag_html(self):
        self.p.image_url = "https://docs.example.com/pictures/FT220407.jpg"
        self.p.save()
        html = Template("{% load product_thumbs %}{% product_thumb p %}").render(Context({"p": self.p}))
        self.assertIn('class="sv-thumb"', html)
        self.assertIn(f"/admin/inventory/product/{self.p.pk}/thumb/?v=", html)       # маленьке — кеш мініатюр
        self.assertIn('data-big="https://docs.example.com/pictures/FT220407.jpg"', html)  # більше — повне фото
        self.assertIn('target="_blank"', html)

    def test_tag_empty_without_photo_or_product(self):
        t = Template("{% load product_thumbs %}[{% product_thumb p %}]")
        self.assertEqual(t.render(Context({"p": self.q})), "[]")
        self.assertEqual(t.render(Context({"p": None})), "[]")

    def test_tag_escapes_url(self):
        self.p.image_url = 'https://x.example/a.jpg" onmouseover="alert(1)'
        self.p.save()
        html = Template("{% load product_thumbs %}{% product_thumb p %}").render(Context({"p": self.p}))
        self.assertNotIn('" onmouseover="alert(1)', html)

    def test_order_cards_show_thumbnail(self):
        self.p.image_url = "https://docs.example.com/pictures/FT220407.jpg"
        self.p.save()
        self.order((self.p, 2), (self.q, 1))
        c = self.admin_client()
        r = c.get("/admin/sales/salesorder/")
        self.assertContains(r, f"/admin/inventory/product/{self.p.pk}/thumb/?v=")
        self.assertContains(r, 'class="sv-thumb"', count=1)                 # у Antenna фото немає — без картинки
        self.assertContains(r, "sv-thumb-big")                              # більше фото при наведенні
        Product.objects.filter(pk=self.p.pk).update(image_url="")
        r = c.get("/admin/sales/salesorder/")
        self.assertNotContains(r, 'class="sv-thumb"')
