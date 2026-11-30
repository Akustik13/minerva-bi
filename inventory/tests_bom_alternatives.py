"""🔁 Заміни в BOM: компоненти з однаковою групою замінюють один одного (stock.kit_slots, _fill, _alt_demand).

    python manage.py test inventory.tests_bom_alternatives --settings=tabele.settings_test

Випадок користувача (11.2026): антену можна зібрати з готового кабелю 0,5 м (1 на антену) або з кабелю 1 м,
розрізаного навпіл (0,5 на антену). Спершу — готовий, чого бракує — з метрового.
"""
import uuid
from decimal import Decimal as D

from inventory.models import InventoryTransaction, Product, ProductComponent
from inventory.services import stock
from inventory.tests_stock import StockBase
from inventory.utils import get_assembly_status, get_bom_analysis, get_buildable_qty
from sales.models import SalesOrder

TX = InventoryTransaction.TxType


class AltBase(StockBase):
    def setUp(self):
        super().setUp()
        self.ready = Product.objects.create(sku="CA-0500", kind=Product.Kind.COMPONENT)     # готовий 0,5 м
        self.meter = Product.objects.create(sku="CA-1000", kind=Product.Kind.COMPONENT)     # 1 м — різати навпіл
        self.antenna = Product.objects.create(sku="AN-1", bom_type=Product.BomType.KEY)
        ProductComponent.objects.create(parent=self.antenna, component=self.ready, qty_per=1,
                                        alt_group="Кабель", alt_order=1)
        ProductComponent.objects.create(parent=self.antenna, component=self.meter, qty_per=D("0.5"),
                                        alt_group=" кабель ", alt_order=2)          # та сама група (регістр, пробіли)
        self.receive(self.antenna, 100)
        self.receive(self.ready, 5)
        self.receive(self.meter, 14)

    def on_hand(self, p):
        return self.nums(p)[0]

    def bom_moves(self, p):
        return list(InventoryTransaction.objects.filter(product=p, external_key__startswith="so-bom:")
                    .values_list("qty", flat=True))


class BuildableTests(AltBase):
    def test_alternatives_add_up(self):
        a = get_bom_analysis(self.antenna)
        self.assertEqual(a["buildable_qty"], 33)                    # 5 готових + 14 × 2
        self.assertEqual(a["groups"], [{"name": "Кабель", "buildable": 33, "skus": ["CA-0500", "CA-1000"]}])
        self.assertEqual(get_buildable_qty(self.antenna), 33)

    def test_other_component_still_limits(self):
        housing = Product.objects.create(sku="HOUSING", kind=Product.Kind.COMPONENT)
        ProductComponent.objects.create(parent=self.antenna, component=housing, qty_per=1)
        self.receive(housing, 7)
        self.assertEqual(get_bom_analysis(self.antenna)["buildable_qty"], 7)

    def test_assembly_status_uses_ready_first(self):
        st = get_assembly_status(self.antenna, 8)
        self.assertTrue(st["can_assemble"])
        self.assertEqual(st["after_assembly"]["CA-0500"]["used"], 5)
        self.assertEqual(st["after_assembly"]["CA-1000"]["used"], 1.5)


class DeductionTests(AltBase):
    def test_ready_first_rest_from_meter(self):
        o = self.order((self.antenna, 8))                            # «при створенні» — одразу
        self.assertEqual(self.on_hand(self.ready), 0)
        self.assertEqual(self.on_hand(self.meter), D("12.5"))
        self.assertIn("✅ БОМ", SalesOrder.objects.get(pk=o.pk).internal_note)

    def test_enough_ready_meter_untouched(self):
        self.order((self.antenna, 3))
        self.assertEqual((self.on_hand(self.ready), self.on_hand(self.meter)), (2, 14))

    def test_not_enough_even_together_takes_nothing(self):
        InventoryTransaction.objects.create(tx_type=TX.ADJUSTMENT, qty=-13, product=self.meter, location=self.loc,
                                            external_key=f"t:{uuid.uuid4()}")     # 1 м лишилось 1 — на 2 антени
        o = self.order((self.antenna, 8))
        self.assertEqual((self.on_hand(self.ready), self.on_hand(self.meter)), (5, 1))
        note = SalesOrder.objects.get(pk=o.pk).internal_note
        self.assertIn("вистачає на 7 з 8", note)
        self.assertIn("Кабель", note)

    def test_quantity_change_replans_the_group(self):
        o = self.order((self.antenna, 3))
        line = o.lines.get()
        line.qty = 8
        line.save()
        stock.sync_order(SalesOrder.objects.get(pk=o.pk))
        self.assertEqual((self.on_hand(self.ready), self.on_hand(self.meter)), (0, D("12.5")))
        self.assertEqual(stock.order_stock_issues(SalesOrder.objects.get(pk=o.pk)), [])
        line.qty = 2
        line.save()
        stock.sync_order(SalesOrder.objects.get(pk=o.pk))
        self.assertEqual((self.on_hand(self.ready), self.on_hand(self.meter)), (3, 14))

    def test_cancel_returns_everything(self):
        o = self.order((self.antenna, 8))
        self.set_status(o, "cancelled")
        self.assertEqual((self.on_hand(self.ready), self.on_hand(self.meter)), (5, 14))

    def test_sync_twice_moves_nothing_more(self):
        o = self.order((self.antenna, 8))
        before = (self.bom_moves(self.ready), self.bom_moves(self.meter))
        self.assertEqual(stock.sync_order(SalesOrder.objects.get(pk=o.pk)), [])
        self.assertEqual((self.bom_moves(self.ready), self.bom_moves(self.meter)), before)


class ReserveTests(AltBase):
    def setUp(self):
        super().setUp()
        self.mode("shipped")                                         # антени чекають відправки — бронь

    def test_reserved_in_order_of_priority(self):
        self.order((self.antenna, 8))
        self.assertEqual(self.nums(self.ready), (5, 5, 0))
        self.assertEqual(self.nums(self.meter), (14, D("1.5"), D("12.5")))   # не 4 і не обидва повністю

    def test_direct_sale_of_ready_cable_goes_first(self):
        self.order((self.ready, 2))                                  # прямий продаж готового кабелю
        self.order((self.antenna, 8))
        self.assertEqual(self.nums(self.ready), (5, 5, 0))           # 2 продаж + 3 на антени
        self.assertEqual(self.nums(self.meter)[1], D("2.5"))          # решта 5 антен — з метрового

    def test_not_covered_lands_on_first(self):
        InventoryTransaction.objects.create(tx_type=TX.ADJUSTMENT, qty=-13, product=self.meter, location=self.loc,
                                            external_key=f"t:{uuid.uuid4()}")
        InventoryTransaction.objects.create(tx_type=TX.ADJUSTMENT, qty=-5, product=self.ready, location=self.loc,
                                            external_key=f"t:{uuid.uuid4()}")
        self.order((self.antenna, 8))                                # 1 м — на 2 антени, решта 6 — бракує
        self.assertEqual(self.nums(self.meter), (1, 1, 0))
        self.assertEqual(self.nums(self.ready), (0, 6, -6))          # дозамовити — перший варіант

    def test_sql_and_python_agree(self):
        self.order((self.antenna, 3))
        self.order((self.antenna, 5))
        for p in (self.ready, self.meter):
            need = sum(e["need"] for e in stock.bom_open_lines([p.pk]))
            self.assertEqual(self.nums(p)[1], need)
        self.assertEqual({e["group"] for e in stock.bom_open_lines([self.ready.pk])}, {"Кабель"})

    def test_shipping_writes_off_what_was_reserved(self):
        o = self.order((self.antenna, 8))
        self.set_status(o, "shipped")
        self.assertEqual(self.nums(self.ready), (0, 0, 0))
        self.assertEqual(self.nums(self.meter), (D("12.5"), 0, D("12.5")))

    def test_location_breakdown(self):
        self.order((self.antenna, 8))
        rows = {r["location"]: r for r in stock.location_breakdown(self.meter)}
        self.assertEqual(rows["MAIN"]["reserved"], D("1.5"))


class PagesTests(AltBase):
    def test_card_shows_group(self):
        c = self.admin_client()
        r = c.get(f"/admin/inventory/product/{self.antenna.pk}/change/")
        self.assertContains(r, 'name="components-0-alt_group"')
        self.assertContains(r, "🔁 Кабель")
        self.assertContains(r, "разом на 33 шт.")
        # позначки й меню правого кліку (JS у change_form.html): основний / заміна, «Заміна для…»
        self.assertContains(r, "bomAlternatives(group)")
        self.assertContains(r, "⭐ основний")
        self.assertContains(r, "🔁 Заміна для…")

    def test_order_decides_which_goes_first(self):
        ProductComponent.objects.filter(component=self.meter).update(alt_order=1)
        ProductComponent.objects.filter(component=self.ready).update(alt_order=2)
        slots = stock.kit_slots([self.antenna.pk])[self.antenna.pk]
        self.assertEqual([a[2] for a in slots[0]["alts"]], ["CA-1000", "CA-0500"])
        self.order((self.antenna, 8))                                # тепер спершу метровий
        self.assertEqual((self.on_hand(self.ready), self.on_hand(self.meter)), (5, 10))
