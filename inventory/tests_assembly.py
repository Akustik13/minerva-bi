"""🏭 Вироби «Збирається заздалегідь» (inventory/services/assembly.py): продаж списує лише готовий виріб, «🔧 Зібрати
N» — +N виробу і −N компонентів, у черзі на товар нестача, яку можна зібрати, — «зібрати», а не «дозамовити».

    python manage.py test inventory.tests_assembly --settings=tabele.settings_test

Випадок користувача (12.2026): LNA LA220102-01A — зібраних 3, компонентів (плата 28, чіп 8, корпус 5) — ще на 5;
замовлення на 4 показувало «бракує 1 · дозамовити 1», а компоненти бронювались і списувались на кожен продаж.
"""
import uuid
from decimal import Decimal as D

from django.contrib.auth.models import User

from inventory.models import InventoryTransaction, Location, Product, ProductComponent
from inventory.services import assembly, stock
from inventory.tests_stock import StockBase
from sales.models import SalesOrder

TX = InventoryTransaction.TxType


class AsmBase(StockBase):
    def setUp(self):
        super().setUp()
        self.mode("shipped")                         # не відправлене — бронь, відправка — списання
        self.comp = Location.objects.create(code="COMPONENTS", location_type=Location.LocationType.COMPONENTS)
        self.pcb = Product.objects.create(sku="LA-PCB", kind=Product.Kind.COMPONENT)
        self.chip = Product.objects.create(sku="CHIP", kind=Product.Kind.COMPONENT)
        self.case = Product.objects.create(sku="CASE", kind=Product.Kind.COMPONENT)
        self.lna = Product.objects.create(sku="LA220102-01A", bom_type=Product.BomType.ASSEMBLED)
        for c in (self.pcb, self.chip, self.case):
            ProductComponent.objects.create(parent=self.lna, component=c, qty_per=1)
        self.put(self.pcb, 28)
        self.put(self.chip, 8)
        self.put(self.case, 5)
        self.receive(self.lna, 3)

    def put(self, product, qty, loc=None):
        InventoryTransaction.objects.create(tx_type=TX.INCOMING, qty=qty, product=product, location=loc or self.comp,
                                            external_key=f"test:in:{uuid.uuid4()}")

    def where(self, product):
        return {r["location"]: r["on_hand"] for r in stock.location_breakdown(product) if r["on_hand"]}


class CapacityAndQueueTests(AsmBase):
    def test_capacity_is_bottleneck(self):
        self.assertEqual(assembly.capacity([self.lna.pk]), {self.lna.pk: 5})
        self.assertEqual(assembly.capacity([self.p.pk]), {})               # без BOM — немає

    def test_order_books_only_finished_product(self):
        self.order((self.lna, 4))
        self.assertEqual(self.nums(self.lna), (3, 4, -1))
        self.assertEqual(self.nums(self.pcb), (28, 0, 28))                 # компоненти не бронюються
        self.assertEqual(stock.bom_open_lines([self.pcb.pk]), [])

    def test_shipping_deducts_only_finished_product(self):
        o = self.order((self.lna, 2))
        self.set_status(o, "shipped")
        self.assertEqual(self.nums(self.lna)[0], 1)
        self.assertEqual(self.nums(self.pcb)[0], 28)
        self.assertFalse(InventoryTransaction.objects.filter(external_key__startswith="so-bom:").exists())

    def test_queue_says_build_not_reorder(self):
        o1 = self.order((self.lna, 4))
        o2 = self.order((self.lna, 6))
        cover1 = stock.order_lines_cover(SalesOrder.objects.get(pk=o1.pk))
        q1 = next(iter(cover1.values()))["queue"]
        self.assertEqual((q1["give"], q1["short"], q1["build"], q1["can"], q1["wait"]), (3, 1, 1, 5, 0))
        q2 = next(iter(stock.order_lines_cover(SalesOrder.objects.get(pk=o2.pk)).values()))["queue"]
        self.assertEqual((q2["give"], q2["short"], q2["build"], q2["can"], q2["wait"]), (0, 6, 4, 4, 2))
        self.assertIn("зібрати", assembly.order_bar(q1))

    def test_key_bom_keeps_old_behaviour(self):
        Product.objects.filter(pk=self.lna.pk).update(bom_type=Product.BomType.KEY)
        self.order((self.lna, 4))
        self.assertEqual(self.nums(self.pcb), (28, 4, 24))                 # комплект: компоненти бронюються
        self.assertEqual(assembly.capacity([self.lna.pk]), {})

    def test_reserved_components_are_not_counted(self):
        self.order((self.case, 4))                                         # корпуси продали окремо
        self.assertEqual(assembly.capacity([self.lna.pk]), {self.lna.pk: 1})

    def test_product_state_and_bar(self):
        self.order((self.lna, 4))
        st = assembly.state(self.lna)
        self.assertEqual((st["on_hand"], st["demand"], st["can"], st["build"], st["missing"]), (3, 4, 5, 1, 0))
        html = assembly.product_bar(self.lna, st)
        for text in ("Готові 3", "Можна зібрати 5", "Потрібно замовленням 4", "Зібрати 1 для замовлень"):
            self.assertIn(text, html)


class AssembleTests(AsmBase):
    def test_assemble_moves_product_and_components(self):
        res = assembly.assemble(self.lna, 2)
        self.assertEqual(res["location"].code, "MAIN")
        self.assertEqual(self.nums(self.lna)[0], 5)
        self.assertEqual((self.nums(self.pcb)[0], self.nums(self.chip)[0], self.nums(self.case)[0]), (26, 6, 3))
        self.assertEqual(self.where(self.case), {"COMPONENTS": 3})        # компонент — звідти, де лежить
        self.assertEqual(assembly.capacity([self.lna.pk])[self.lna.pk], 3)
        h = assembly.history(self.lna)
        self.assertEqual((len(h), h[0]["qty"], dict(h[0]["comps"])), (1, 2, {"LA-PCB": 2, "CHIP": 2, "CASE": 2}))

    def test_component_from_several_locations(self):
        self.put(self.case, 2, loc=self.loc)                                # ще 2 корпуси на MAIN
        assembly.assemble(self.lna, 7)
        self.assertEqual(self.nums(self.case)[0], 0)
        self.assertEqual(self.where(self.case), {})

    def test_not_enough_writes_nothing(self):
        before = InventoryTransaction.objects.count()
        with self.assertRaises(assembly.AssemblyError) as e:
            assembly.assemble(self.lna, 6)
        self.assertIn("CASE", str(e.exception))
        self.assertEqual(InventoryTransaction.objects.count(), before)

    def test_bad_input(self):
        for qty in ("0", "-1", "1.5", "abc"):
            with self.assertRaises(assembly.AssemblyError):
                assembly.assemble(self.lna, qty)
        Product.objects.filter(pk=self.lna.pk).update(bom_type=Product.BomType.KEY)
        with self.assertRaises(assembly.AssemblyError):
            assembly.assemble(Product.objects.get(pk=self.lna.pk), 1)

    def test_alternatives_first_then_second(self):
        alt = Product.objects.create(sku="CASE-ALT", kind=Product.Kind.COMPONENT)
        ProductComponent.objects.filter(parent=self.lna, component=self.case).update(alt_group="Корпус", alt_order=1)
        ProductComponent.objects.create(parent=self.lna, component=alt, qty_per=1, alt_group="Корпус", alt_order=2)
        self.put(alt, 3)
        self.assertEqual(assembly.capacity([self.lna.pk])[self.lna.pk], 8)
        assembly.assemble(self.lna, 7)
        self.assertEqual((self.nums(self.case)[0], self.nums(alt)[0]), (0, 1))

    def test_undo(self):
        res = assembly.assemble(self.lna, 2)
        assembly.undo(self.lna, res["key"])
        self.assertEqual((self.nums(self.lna)[0], self.nums(self.pcb)[0]), (3, 28))
        self.assertEqual(assembly.history(self.lna), [])

    def test_undo_after_sold_is_refused(self):
        res = assembly.assemble(self.lna, 2)
        o = self.order((self.lna, 5))
        self.set_status(o, "shipped")                                      # усі 5 пішли
        with self.assertRaises(assembly.AssemblyError):
            assembly.undo(self.lna, res["key"])
        self.assertEqual(self.nums(self.pcb)[0], 26)


class SoldMovesTests(AsmBase):
    def test_return_double_deduction(self):
        Product.objects.filter(pk=self.lna.pk).update(bom_type=Product.BomType.KEY)
        o = self.order((self.lna, 2))
        self.set_status(o, "shipped")                                      # комплект: −2 кожного компонента
        self.assertEqual(self.nums(self.pcb)[0], 26)
        lna = Product.objects.get(pk=self.lna.pk)
        with self.assertRaises(assembly.AssemblyError):                     # для комплекту — правильно, не повертаємо
            assembly.return_moves(lna, [m["tx"].pk for m in assembly.sold_moves(lna)])
        Product.objects.filter(pk=self.lna.pk).update(bom_type=Product.BomType.ASSEMBLED)
        lna.refresh_from_db()
        moves = assembly.sold_moves(lna)
        self.assertEqual(sorted(m["component"].sku for m in moves), ["CASE", "CHIP", "LA-PCB"])
        done = assembly.return_moves(lna, [m["tx"].pk for m in moves if m["component"].sku != "CHIP"])
        self.assertEqual(len(done), 1)
        self.assertEqual((self.nums(self.pcb)[0], self.nums(self.chip)[0], self.nums(self.case)[0]), (28, 6, 5))
        self.assertIn("↩ БОМ LA220102-01A", SalesOrder.objects.get(pk=o.pk).internal_note)
        self.assertEqual([m["component"].sku for m in assembly.sold_moves(lna)], ["CHIP"])
        o = SalesOrder.objects.get(pk=o.pk)
        o.save()                                                           # наступна подія замовлення
        self.assertEqual(stock.sync_order(o), [])                          # нічого не списує знову
        self.assertEqual(self.nums(self.pcb)[0], 28)

    def test_cancelled_order_is_not_listed(self):
        Product.objects.filter(pk=self.lna.pk).update(bom_type=Product.BomType.KEY)
        self.mode("creation")
        o = self.order((self.lna, 2))
        self.set_status(o, "cancelled")                                    # скасування вже повернуло
        Product.objects.filter(pk=self.lna.pk).update(bom_type=Product.BomType.ASSEMBLED)
        self.assertEqual(assembly.sold_moves(Product.objects.get(pk=self.lna.pk)), [])


class PageTests(AsmBase):
    def test_page_assemble_and_return(self):
        c = self.admin_client()
        url = f"/admin/inventory/product/{self.lna.pk}/assemble/"
        self.order((self.lna, 4))
        r = c.get(url)
        self.assertContains(r, "Можна зібрати 5")
        self.assertContains(r, "🔧 Зібрати 1 шт.")                          # за замовчуванням — скільки бракує
        r = c.post(url, {"action": "assemble", "qty": "1", "location": self.loc.pk,
                         "next": "/admin/sales/salesorder/"})
        self.assertRedirects(r, "/admin/sales/salesorder/", fetch_redirect_response=False)
        self.assertEqual(self.nums(self.lna)[0], 4)
        r = c.post(url, {"action": "assemble", "qty": "1", "next": "https://evil.example/"})
        self.assertEqual(r["Location"], url)                               # чужа адреса — ні
        card = c.get(f"/admin/inventory/product/{self.lna.pk}/change/")
        self.assertContains(card, "🔧 Зібрати…")
        self.assertContains(card, "Готові 5")

    def test_order_card_shows_build(self):
        o = self.order((self.lna, 4))
        c = self.admin_client()
        r = c.get(f"/admin/sales/salesorder/{o.pk}/change/")
        self.assertContains(r, "🔧 зібрати 1")
        self.assertContains(r, f"/admin/inventory/product/{self.lna.pk}/assemble/?qty=1")
        self.assertNotContains(r, "дозамовити 1")
        self.assertContains(r, "Частину треба зібрати — компонентів вистачає")
        self.assertNotContains(r, "Є проблеми з наявністю")
        card = c.get(f"/admin/inventory/product/{self.lna.pk}/change/")
        self.assertContains(card, "Можна зібрати з компонентів")

    def test_viewer_cannot_assemble(self):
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
        r = self.client.post(f"/admin/inventory/product/{self.lna.pk}/assemble/", {"action": "assemble", "qty": "1"})
        self.assertIn(r.status_code, (302, 403))
        self.assertEqual(self.nums(self.lna)[0], 3)
