"""↕ Сортування таблиці оцінки BOM (клік по заголовку колонки й «↕ Сортувати») і фільтр, що лишається після змін
позицій: admin_mouser.sort_values + bom_work.html. Mouser імітується.

python manage.py test suppliers.tests_bom_sort --settings=tabele.settings_test
"""
import html
import json
import re

from django.urls import reverse

from suppliers.admin_mouser import sort_values
from suppliers.services import bom
from suppliers.tests_mouser import _Base


class SortTests(_Base):
    def setUp(self):
        super().setUp()
        self.est = self.estimate([{"mpn": "LM358DR", "refs": "U1", "qty_per": 1},
                                  {"mpn": "CRCW060310K0FKEA", "refs": "R1, R2", "qty_per": 2},
                                  {"mpn": "NOPE-0000", "refs": "X1", "qty_per": 1}], boards="10, 100")
        self.client.force_login(self.user)

    def rows(self):
        return {r["line"].refs: r for r in bom.plan(self.est, save=False)["rows"]}

    def test_values_for_each_row(self):
        rows = self.rows()
        u1 = sort_values(rows["U1"]["line"], rows["U1"]["part"], rows["U1"])
        self.assertEqual((u1["pos"], u1["refs"], u1["mpn"]), (rows["U1"]["line"].position, "U1", "LM358DR"))
        self.assertEqual(u1["stock"], 5000)
        self.assertIn("unit", u1)
        self.assertEqual({"t0", "t1"} <= set(u1), True)
        self.assertGreater(float(u1["t1"]), float(u1["t0"]))              # 100 плат дорожче за 10
        none = sort_values(rows["X1"]["line"], rows["X1"]["part"], rows["X1"])
        self.assertFalse({"stock", "unit", "t0", "t1"} & set(none))       # не знайдено — у кінці за будь-якого напрямку
        ln = rows["U1"]["line"]
        ln.skip = True
        ln.save(update_fields=["skip"])
        skipped = self.rows()["U1"]
        self.assertFalse({"stock", "t0"} & set(sort_values(skipped["line"], skipped["part"], skipped)))

    def test_page_headers_select_and_row_data(self):
        r = self.client.get(reverse("admin:suppliers_bomestimate_work", args=[self.est.pk]))
        self.assertContains(r, 'id="bw-sort"')
        for key in ("pos", "refs", "mpn", "qty", "stock", "have", "t0", "t1"):
            self.assertContains(r, f'data-sort="{key}"')
        self.assertContains(r, 'value="t1:-1"')
        self.assertContains(r, "Найдорожчі — сума на 100 шт")
        self.assertContains(r, f"bw-view-{self.est.pk}")                   # фільтр і порядок — на оцінку
        body = r.content.decode()
        found = [json.loads(html.unescape(m)) for m in re.findall(r'data-sv="([^"]*)"', body)]
        self.assertEqual(len(found), 3)
        self.assertEqual(sorted(v["refs"] for v in found), ["R1, R2", "U1", "X1"])
