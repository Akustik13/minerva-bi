"""Статус замовлення JLCPCB з усіх позицій і трек-номер із закупівлі (jlcpcb/services/api.py, purchase.py).

W2026113013274473: прототип 5 шт JLC скасував (немає файлу свердління), партія 7000 шт — у виробництві. Статус брався
з першої позиції → усе замовлення «Скасовано» → закупівлі немає. Трек-номер, вписаний у PO-…, не доходив до
замовлення JLC.

    python manage.py test jlcpcb.tests_order_status --settings=tabele.settings_test
"""
from decimal import Decimal

from django.test import TestCase

from inventory.models import PurchaseOrder
from jlcpcb.models import JLCOrder, JLCOrderLine
from jlcpcb.services import api, purchase

RAW = {"orderItem": [
    {"orderType": 1, "pcbItem": {"fileName": "AN110206-01_2L_FR4_1.6x55x22.5_Y449", "orderStatus": 0, "count": 5,
                                 "price": "1.83"}},
    {"orderType": 0, "pcbItem": {"fileName": "AN110206-01_2L_FR4_1.6x55x22.5(Reorder)_P17", "orderStatus": 4,
                                 "count": 7000, "price": "787.68"}},
]}


def _order(status="cancelled"):
    order = JLCOrder.objects.create(
        jlc_order_id="W2026113013274473", jlc_order_number="W2026113013274473", quantity=5, local_status=status,
        description="AN110206-01_2L_FR4_1.6x55x22.5_Y449", currency="USD", tracking_carrier="CAUPS")
    JLCOrderLine.objects.create(order=order, file_name=RAW["orderItem"][0]["pcbItem"]["fileName"], quantity=5,
                                price=Decimal("1.83"), status_key="cancelled")
    JLCOrderLine.objects.create(order=order, file_name=RAW["orderItem"][1]["pcbItem"]["fileName"], quantity=7000,
                                price=Decimal("787.68"), status_key="in_production")
    return order


class StatusTests(TestCase):
    def test_combine(self):
        self.assertEqual(api.combine_statuses(["cancelled", "in_production"]), "in_production")
        self.assertEqual(api.combine_statuses(["cancelled", "cancelled"]), "cancelled")
        self.assertEqual(api.combine_statuses(["shipped", "in_production"]), "in_production")
        self.assertEqual(api.combine_statuses(["", None]), "")

    def test_raw_status_and_live_item_first(self):
        self.assertEqual(api.raw_status(RAW), "in_production")
        self.assertEqual(api.extract_pcb_item(RAW)["count"], 7000)          # не скасований прототип
        dead = {"orderItem": [RAW["orderItem"][0]]}
        self.assertEqual(api.raw_status(dead), "cancelled")
        self.assertEqual(api.extract_pcb_item(dead)["count"], 5)

    def test_moves(self):
        self.assertTrue(api.status_moves("cancelled", "in_production"))     # виправлення
        self.assertTrue(api.status_moves("reviewed", "in_production"))
        self.assertFalse(api.status_moves("in_production", "reviewed"))
        self.assertFalse(api.status_moves("cancelled", "cancelled"))

    def test_revive_and_purchase_without_cancelled_line(self):
        order = _order()
        revived = api.revive_cancelled()
        self.assertEqual([(o.pk, s) for o, s in revived], [(order.pk, "in_production")])
        order.refresh_from_db()
        self.assertEqual(order.local_status, "in_production")
        st = purchase.sync_all()
        self.assertEqual(st["created"], 1)
        order.refresh_from_db()
        po = order.purchase_order
        self.assertEqual(po.status, PurchaseOrder.Status.ORDERED)
        lines = list(po.lines.values_list("qty_ordered", flat=True))
        self.assertEqual(lines, [Decimal("7000")])                          # скасований прототип — не в закупівлі
        self.assertEqual(po.total_price, Decimal("787.68"))

    def test_really_cancelled_stays_without_purchase(self):
        order = _order()
        JLCOrderLine.objects.filter(order=order).update(status_key="cancelled")
        self.assertEqual(api.revive_cancelled(), [])
        purchase.sync_all()
        order.refresh_from_db()
        self.assertEqual((order.local_status, order.purchase_order_id), ("cancelled", None))


class TrackingFromPurchaseTests(TestCase):
    def test_tracking_typed_in_purchase_goes_to_jlc_order(self):
        order = _order(status="in_production")
        po = purchase.sync(order)
        order.refresh_from_db()
        self.assertEqual(order.tracking_number, "")
        po.tracking_number = "1ZF1F5420410259015"
        with self.captureOnCommitCallbacks(execute=True):
            po.save()                                                        # як «Зберегти» в картці PO
        order.refresh_from_db()
        self.assertEqual((order.tracking_number, order.local_status), ("1ZF1F5420410259015", "shipped"))
        self.assertIn(f"закупівля {po.code}", order.notes)

    def test_existing_purchase_tracking_catches_up_in_sync(self):
        order = _order(status="in_production")
        po = purchase.sync(order)
        PurchaseOrder.objects.filter(pk=po.pk).update(tracking_number="1ZF1F5420410259015")   # без сигналу
        purchase.sync_all()
        order.refresh_from_db()
        self.assertEqual(order.tracking_number, "1ZF1F5420410259015")

    def test_own_tracking_is_not_overwritten(self):
        order = _order(status="shipped")
        JLCOrder.objects.filter(pk=order.pk).update(tracking_number="1ZAAA")
        po = purchase.sync(order)
        po.tracking_number = "1ZBBB"
        with self.captureOnCommitCallbacks(execute=True):
            po.save()
        order.refresh_from_db()
        self.assertEqual(order.tracking_number, "1ZAAA")
