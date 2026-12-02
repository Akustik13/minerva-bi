"""📍 Компонент для BOM з вибраного складу (inventory/admin_bom_pick.py, stock.at_location).

    python manage.py test inventory.tests_bom_pick --settings=tabele.settings_test
"""
from inventory.models import Location, Product
from inventory.services import stock
from inventory.tests_stock import StockBase

URL = "/admin/inventory/product/bom-components/"
FIELD = {"app_label": "inventory", "model_name": "productcomponent", "field_name": "component"}


class BomPickTests(StockBase):
    def setUp(self):
        super().setUp()
        self.comp_loc = Location.objects.create(code="COMPONENTS", name="Компоненти",
                                                location_type=Location.LocationType.COMPONENTS)
        self.cable = Product.objects.create(sku="CA-1000", kind=Product.Kind.COMPONENT)
        self.ready = Product.objects.create(sku="CA-0500", kind=Product.Kind.COMPONENT)
        self.antenna = Product.objects.create(sku="AN-1")
        self.empty = Product.objects.create(sku="CA-ZERO", kind=Product.Kind.COMPONENT)
        for p in (self.cable, self.ready, self.antenna):
            self.receive(p, 5)                                       # усе на MAIN
        stock.move_stock(product=self.cable, source=self.loc, target=self.comp_loc, qty=3)
        stock.move_stock(product=self.ready, source=self.loc, target=self.comp_loc, qty=5)
        self.c = self.admin_client()

    def get(self, **params):
        r = self.c.get(URL, {**FIELD, **params})
        self.assertEqual(r.status_code, 200)
        return r.json()["results"]

    def test_without_location_like_autocomplete_plus_where(self):
        res = {x["text"]: x for x in self.get()}
        self.assertEqual(set(res), {"CA-1000", "CA-0500", "AN-1", "CA-ZERO", "FT220407", "AN220213"})
        self.assertEqual(res["CA-1000"]["where"], "🔧 COMPONENTS 3 · 🏭 MAIN 2")
        self.assertEqual(res["CA-ZERO"]["where"], "")
        self.assertNotIn("here", res["CA-1000"])

    def test_location_without_search_shows_only_what_lies_there(self):
        res = self.get(loc=self.comp_loc.pk)
        self.assertEqual([x["text"] for x in res], ["CA-0500", "CA-1000"])
        self.assertTrue(all(x["here"] for x in res))

    def test_search_goes_through_all_locations_chosen_first(self):
        res = self.get(loc=self.comp_loc.pk, term="CA")
        self.assertEqual([x["text"] for x in res], ["CA-0500", "CA-1000", "CA-ZERO"])
        self.assertEqual([x["here"] for x in res], [True, True, False])
        res = self.get(loc=self.comp_loc.pk, term="AN-1")       # лежить лише на MAIN — однаково знаходиться
        self.assertEqual([(x["text"], x["here"]) for x in res], [("AN-1", False)])

    def test_unknown_or_inactive_location_is_ignored(self):
        self.comp_loc.is_active = False
        self.comp_loc.save()
        self.assertEqual(len(self.get(loc=self.comp_loc.pk)), 6)                 # як без складу
        self.assertEqual(len(self.get(loc="abc")), 6)

    def test_only_the_bom_component_field(self):
        r = self.c.get(URL, {"app_label": "inventory", "model_name": "product", "field_name": "successor"})
        self.assertEqual(r.status_code, 403)

    def test_location_counts_and_card_config(self):
        counts = stock.location_counts()
        self.assertEqual((counts[self.comp_loc.pk], counts[self.loc.pk]), (2, 4))  # MAIN: кабель, антена й два товари StockBase
        r = self.c.get(f"/admin/inventory/product/{self.antenna.pk}/change/")
        self.assertContains(r, 'id="bom-pick"')
        self.assertContains(r, URL)
        self.assertContains(r, "bomPickInit(group)")
