"""🟩 Плати JLCPCB: товар для плати, якої ще немає на складі, і «Склад для плат» (jlcpcb/services/boards.py).

W2026113013274473: позиції «AN110206-01_2L_FR4_1.6x55x22.5_Y449» (прототип, скасовано) і «…(Reorder)_P17» (7000 шт)
не мають товару — Minerva пропонує один товар AN110206-01 і приймає плати на склад «Плати (PCB)».

    python manage.py test jlcpcb.tests_boards --settings=tabele.settings_test
"""
from decimal import Decimal

from django.contrib.auth.models import Permission, User
from django.test import TestCase

from inventory.models import InventorySettings, InventoryTransaction, Location, Product, PurchaseOrderLine
from jlcpcb.models import JLCConfig, JLCOrder, JLCOrderLine
from jlcpcb.services import boards, purchase

PROTO = "AN110206-01_2L_FR4_1.6x55x22.5_Y449"
BATCH = "AN110206-01_2L_FR4_1.6x55x22.5(Reorder)_P17"


def _order(status="in_production", oid="W2026113013274473"):
    order = JLCOrder.objects.create(jlc_order_id=oid, jlc_order_number=oid, quantity=5, local_status=status,
                                    description=PROTO, currency="USD")
    JLCOrderLine.objects.create(order=order, file_name=PROTO, quantity=5, price=Decimal("1.83"),
                                status_key="cancelled")
    JLCOrderLine.objects.create(order=order, file_name=BATCH, quantity=7000, price=Decimal("787.68"),
                                status_key="in_production" if status != "delivered" else "delivered")
    return order


class GroupsTests(TestCase):
    def test_one_group_with_hints(self):
        Product.objects.create(sku="AN110201-01", kind=Product.Kind.COMPONENT, category="pcb-antenna")
        order = _order()
        gs = boards.groups(order)
        self.assertEqual(len(gs), 1)
        g = gs[0]
        self.assertEqual((g["sku"], g["qty"], len(g["lines"])), ("AN110206-01", 7000, 2))
        self.assertEqual(g["name"], "PCB AN110206-01 2L FR4 1.6x55x22.5")
        self.assertEqual((g["kind"], g["category"]), ("component", "pcb-antenna"))   # як у AN11…
        self.assertIsNone(g["existing"])
        self.assertTrue(g["checked"])
        self.assertFalse(boards.groups(order, only_line=-1)[0]["checked"])

    def test_spec_text(self):
        self.assertEqual(boards.spec_text(BATCH, "AN110206-01"), "2L FR4 1.6x55x22.5")
        self.assertEqual(boards.spec_text("FT220407-02A_4L_FR4_1x40x20_part_2_Y437", "FT220407-02A"),
                         "4L FR4 1x40x20 part 2")


class LocationTests(TestCase):
    def test_auto_explicit_and_kind(self):
        self.assertIsNone(boards.location())                                 # немає складу для плат
        pcb = Location.objects.create(code="PCB", location_type=Location.LocationType.PCB)
        self.assertEqual(boards.location(), pcb)                             # автоматично — тип «Плати»
        comp = Location.objects.create(code="COMP", location_type=Location.LocationType.COMPONENTS)
        JLCConfig.objects.update_or_create(pk=1, defaults={"default_location": "COMP"})
        self.assertEqual(boards.location(), comp)                            # вибрано в налаштуваннях
        fin = Product.objects.create(sku="F1", kind=Product.Kind.FINISHED)
        self.assertIsNone(boards.location_for(fin))                          # готовий — не на склад компонентів
        self.assertEqual(boards.location_for(Product.objects.create(sku="C1", kind=Product.Kind.COMPONENT)), comp)


class CreateAndReceiveTests(TestCase):
    def setUp(self):
        self.pcb = Location.objects.create(code="PCB", name="Плати", location_type=Location.LocationType.PCB)

    def test_create_binds_lines_purchase_and_other_orders(self):
        order = _order()
        other = JLCOrder.objects.create(jlc_order_id="W1", jlc_order_number="W1", quantity=50,
                                        local_status="in_production", currency="USD")
        JLCOrderLine.objects.create(order=other, file_name="AN110206-01_2L_FR4_1.6x55x22.5_Y100", quantity=50,
                                    price=Decimal("10"), status_key="in_production")
        purchase.sync(order)
        g = boards.groups(order)[0]
        self.assertEqual(g["other_orders"], ["W1"])
        res = boards.create(order, [{"key": g["key"], "sku": "AN110206-01", "name": "PCB AN110206-01",
                                     "kind": "component", "category": "other", "others": True}])
        self.assertEqual(res["created"], ["AN110206-01"])
        self.assertEqual(res["lines"], 3)
        p = Product.objects.get(sku="AN110206-01")
        self.assertEqual(p.kind, "component")
        self.assertIn("W2026113013274473", p.notes)
        self.assertFalse(JLCOrderLine.objects.filter(product__isnull=True).exists())
        order.refresh_from_db()
        self.assertEqual(order.product_id, p.pk)
        po_line = PurchaseOrderLine.objects.get(purchase_order=order.purchase_order)   # прототип — не в закупівлі
        self.assertEqual((po_line.product_id, po_line.qty_ordered), (p.pk, Decimal("7000")))
        self.assertEqual(boards.groups(order), [])

    def test_existing_sku_is_bound_not_created(self):
        p = Product.objects.create(sku="AN110206-01")
        order = _order()
        g = boards.groups(order)[0]
        self.assertEqual(g["existing"], p)
        res = boards.create(order, [{"key": g["key"], "sku": "an110206-01"}], can_add=False)
        self.assertEqual((res["created"], res["bound"]), ([], ["AN110206-01"]))
        self.assertEqual(Product.objects.count(), 1)

    def test_no_add_right_no_new_product(self):
        order = _order()
        g = boards.groups(order)[0]
        res = boards.create(order, [{"key": g["key"], "sku": "AN110206-01"}], can_add=False)
        self.assertEqual(res["created"], [])
        self.assertTrue(res["errors"])
        self.assertFalse(Product.objects.exists())

    def _received_to_pcb(self, signal_mode):
        InventorySettings.objects.update_or_create(pk=1, defaults={"add_on_po_receive": signal_mode})
        order = _order()
        g = boards.groups(order)[0]
        boards.create(order, [{"key": g["key"], "sku": "AN110206-01", "kind": "finished"}])
        JLCOrder.objects.filter(pk=order.pk).update(local_status="delivered")
        order.refresh_from_db()
        got = purchase.receive(order)
        self.assertEqual(got, [("AN110206-01", Decimal("7000"))])
        tx = InventoryTransaction.objects.get(tx_type="Incoming")
        self.assertEqual((tx.location.code, tx.qty), ("PCB", Decimal("7000")))

    def test_receive_goes_to_boards_location_signal(self):
        self._received_to_pcb(True)

    def test_receive_goes_to_boards_location_direct(self):
        self._received_to_pcb(False)

    def test_delivered_before_product_received_now(self):
        order = _order(status="delivered")
        purchase.sync(order)
        order.refresh_from_db()
        self.assertEqual(purchase.receive(order), [])                        # без товару — лише «прибуло»
        self.assertEqual([q for _ln, q in boards.closed_without_stock(order)], [Decimal("7000")])
        g = boards.groups(order)[0]
        res = boards.create(order, [{"key": g["key"], "sku": "AN110206-01"}], receive_now=True)
        self.assertEqual(res["received"], [("AN110206-01", Decimal("7000"), "PCB")])
        self.assertEqual(InventoryTransaction.objects.filter(tx_type="Incoming").count(), 1)
        boards.receive_closed(order, {ln.pk: None for ln in order.lines.all()})
        self.assertEqual(InventoryTransaction.objects.filter(tx_type="Incoming").count(), 1)   # повтор — нічого


class PageTests(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={"is_onboarding_complete": True})
        self.order = _order()
        self.url = f"/admin/jlcpcb/jlcorder/{self.order.pk}/boards/"

    def test_card_links_and_page(self):
        self.client.force_login(User.objects.create_superuser("adm", "a@x.y", "p"))
        html = self.client.get(f"/admin/jlcpcb/jlcorder/{self.order.pk}/change/").content.decode()
        self.assertIn(self.url, html)
        self.assertIn("Створити товари для плат", html)
        html = self.client.get(self.url).content.decode()
        self.assertIn('value="AN110206-01"', html)
        self.assertIn("Створити склад «Плати»", html)                       # складу для плат ще немає
        g = boards.groups(self.order)[0]
        r = self.client.post(self.url, {"count": 1, "g-0-on": "1", "g-0-key": g["key"], "g-0-sku": "AN110206-01",
                                        "g-0-name": "PCB AN110206-01", "g-0-kind": "finished",
                                        "g-0-category": "other"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Product.objects.filter(sku="AN110206-01").exists())

    def test_view_only_user_cannot_post(self):
        u = User.objects.create_user("viewer", "v@x.y", "p", is_staff=True)
        u.user_permissions.add(Permission.objects.get(codename="view_jlcorder"))
        self.client.force_login(u)
        g = boards.groups(self.order)[0]
        r = self.client.post(self.url, {"count": 1, "g-0-on": "1", "g-0-key": g["key"], "g-0-sku": "X1"})
        self.assertIn(r.status_code, (302, 403))
        self.assertFalse(Product.objects.filter(sku="X1").exists())
