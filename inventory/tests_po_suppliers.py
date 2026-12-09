"""🏭 Фільтр «Постачальник» у списку закупівель (inventory/po_suppliers.py): лише постачальники із закупівлями в
поточному виборі, з кількістю, пошук назви й меню правого кліку (static/admin/js/po_suppliers.js).

python manage.py test inventory.tests_po_suppliers --settings=tabele.settings_test
"""
import datetime
import os
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from inventory import po_suppliers
from inventory.models import Product, PurchaseOrder, PurchaseOrderLine, Supplier

URL = reverse("admin:inventory_purchaseorder_changelist")


class Base(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.user = User.objects.create_superuser("slava", "s@x.y", "p")
        self.client.force_login(self.user)
        self.hong = Supplier.objects.create(name="HongRong（shenzhen）Electronics Co.,Ltd")
        self.jlc = Supplier.objects.create(name="Jlcpcb")
        self.idle = Supplier.objects.create(name="Kontron")              # без жодної закупівлі
        self.only_active = Supplier.objects.create(name="Pcbway")        # лише закупівля в роботі
        d = datetime.date
        for code, status, sup, when in (("PO-1", "received", self.jlc, d(2026, 3, 1)),
                                        ("PO-2", "received", self.jlc, d(2026, 4, 1)),
                                        ("PO-3", "received", self.jlc, d(2025, 4, 1)),
                                        ("PO-4", "received", self.hong, d(2026, 5, 1)),
                                        ("PO-5", "ordered", self.only_active, d(2026, 6, 1)),
                                        ("PO-6", "received", None, d(2026, 6, 2))):
            PurchaseOrder.objects.create(code=code, status=status, supplier=sup, order_date=when)

    def get(self, params):
        r = self.client.get(URL, params)
        self.assertEqual(r.status_code, 200)
        return r

    def spec(self, r):
        return next(s for s in r.context["cl"].filter_specs if isinstance(s, po_suppliers.SupplierFilter))

    def choices(self, r):
        cl = r.context["cl"]
        return list(self.spec(r).choices(cl))


class FilterTests(Base):
    def test_only_suppliers_with_orders_in_the_selection_with_counts(self):
        r = self.get({"view": "received"})
        ch = self.choices(r)
        self.assertEqual(ch[0]["display"], "Всі")
        self.assertEqual(ch[0]["count"], 5)
        listed = [(c["display"], c["count"]) for c in ch[1:]]
        # більше закупівель — вище; без закупівель і без отриманих — немає; «без постачальника» — у кінці
        self.assertEqual(listed, [("Jlcpcb", 3), ("HongRong（shenzhen）Electronics Co.,Ltd", 1),
                                  ("— Без постачальника", 1)])
        html = r.content.decode()
        self.assertNotIn("Kontron", html)
        self.assertNotIn(">Pcbway<", html)

    def test_counts_follow_year_and_search(self):
        ch = self.choices(self.get({"view": "received", "order_date__year": "2026"}))
        self.assertEqual([(c.get("pk"), c["count"]) for c in ch],
                         [(None, 4), (str(self.jlc.pk), 2), (str(self.hong.pk), 1), ("none", 1)])
        ch = self.choices(self.get({"view": "all", "q": "hongrong"}))
        self.assertEqual([(c.get("pk"), c["count"]) for c in ch], [(None, 1), (str(self.hong.pk), 1)])

    def test_search_over_lines_counts_each_order_once(self):
        p = Product.objects.create(sku="TR-1", name="PCB")
        po = PurchaseOrder.objects.get(code="PO-1")
        for qty in (1, 2, 3):
            PurchaseOrderLine.objects.create(purchase_order=po, product=p, qty_ordered=qty)
        ch = self.choices(self.get({"view": "all", "q": "TR-1"}))
        self.assertEqual([(c.get("pk"), c["count"]) for c in ch], [(None, 1), (str(self.jlc.pk), 1)])

    def test_pick_one_supplier_keeps_other_filters(self):
        r = self.get({"view": "received", "supplier__id__exact": self.hong.pk})
        self.assertEqual([po.code for po in r.context["cl"].result_list], ["PO-4"])
        ch = self.choices(r)
        selected = [c for c in ch if c["selected"]]
        self.assertEqual([c.get("pk") for c in selected], [str(self.hong.pk)])
        # інший постачальник — той самий вигляд; «Всі» — лише без постачальника
        jlc = next(c for c in ch if c.get("pk") == str(self.jlc.pk))
        self.assertEqual(jlc["query_string"], f"?supplier__id__exact={self.jlc.pk}&view=received")
        self.assertEqual(ch[0]["query_string"], "?view=received")
        # чипи виглядів лишають постачальника
        chips = {c["key"]: c for c in r.context["cl"].po_chips}
        self.assertEqual(chips["received"]["count"], 1)

    def test_selected_supplier_stays_listed_with_zero(self):
        r = self.get({"view": "received", "supplier__id__exact": self.only_active.pk})
        self.assertEqual(list(r.context["cl"].result_list), [])
        ch = self.choices(r)
        row = next(c for c in ch if c.get("pk") == str(self.only_active.pk))
        self.assertEqual((row["display"], row["count"], row["selected"]), ("Pcbway", 0, True))
        # постачальник без жодної закупівлі (посилання з картки) — теж
        ch = self.choices(self.get({"supplier__id__exact": self.idle.pk}))
        self.assertTrue(any(c.get("pk") == str(self.idle.pk) and c["selected"] for c in ch))

    def test_without_supplier_option(self):
        r = self.get({"view": "all", "supplier__id__exact": "none"})
        self.assertEqual([po.code for po in r.context["cl"].result_list], ["PO-6"])

    def test_bad_value_is_an_error_not_a_crash(self):
        r = self.client.get(URL, {"supplier__id__exact": "abc"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("e=1", r["Location"])

    def test_facets_on_still_one_count_query(self):
        r = self.get({"view": "received", "_facets": "1"})
        ch = self.choices(r)
        self.assertEqual(ch[1]["display"], "Jlcpcb")                   # без «(3)» у назві: кількість — окремо
        self.assertEqual(ch[1]["count"], 3)


class PageTests(Base):
    def test_search_box_appears_for_a_long_list(self):
        html = self.get({"view": "all"}).content.decode()
        self.assertNotIn('class="po-sup-q"', html)                     # 3 постачальники — пошук не потрібен
        for i in range(po_suppliers.SEARCH_FROM):
            PurchaseOrder.objects.create(code=f"PO-X{i}", status="received",
                                         supplier=Supplier.objects.create(name=f"Supplier {i}"))
        html = self.get({"view": "all"}).content.decode()
        self.assertIn('class="po-sup-q"', html)
        self.assertIn('data-po-sup-sort="name"', html)
        self.assertIn(f'data-po-sup="{self.hong.pk}" data-po-sup-n="1"', html)

    def test_row_supplier_cell_and_assets(self):
        html = self.get({"view": "received"}).content.decode()
        self.assertIn(f'<span class="po-sup" data-po-sup="{self.hong.pk}" data-own-menu', html)
        self.assertIn('translate="no">HongRong（shenzhen）Electronics Co.,Ltd</span>', html)
        self.assertIn("admin/js/po_suppliers.js?v=1", html)
        self.assertIn('data-po-sup-card="/admin/inventory/supplier/{pk}/change/"', html)

    def test_supplier_column_sorts_by_name(self):
        r = self.get({"view": "received", "o": "2"})
        names = [po.supplier.name if po.supplier else "" for po in r.context["cl"].result_list]
        self.assertEqual(names, sorted(names))

    def test_card_url_needs_view_right(self):
        self.assertEqual(po_suppliers.card_url(SimpleNamespace(has_perm=lambda perm: False)), "")
        self.assertEqual(po_suppliers.card_url(SimpleNamespace(has_perm=lambda perm: perm == "inventory.view_supplier")),
                         "/admin/inventory/supplier/{pk}/change/")

    def test_script_uses_shared_menu(self):
        path = os.path.join(settings.BASE_DIR, "static", "admin", "js", "po_suppliers.js")
        with open(path, encoding="utf-8") as f:
            js = f.read()
        self.assertIn("window.MVMenu.open", js)
        self.assertIn("e.shiftKey", js)
        self.assertIn("'supplier__id__exact'", js)
