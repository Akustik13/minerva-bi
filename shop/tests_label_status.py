"""🏷 Етикетку створено → замовлення магазину «Відправлено» (Shop.shipped_on, shop/label_status.py): як було («В
обробці», «Відправлено» — коли посилка «В дорозі»), одразу після етикетки (сигнал і шлях оформлення), частинами —
лише коли все в посилках, не магазин — як було.

python manage.py test shop.tests_label_status --settings=tabele.settings_test
"""
from django.utils import timezone

from sales.models import SalesOrder
from shipping.models import Carrier, Shipment

from . import label_status
from .models import Shop
from .tests_payments import StripeTestCase


class LabelStatusTests(StripeTestCase):
    def setUp(self):
        super().setUp()
        self.carrier = Carrier.objects.create(name="UPS", carrier_type="ups")

    def label(self, order, status="label_ready"):
        s = Shipment.objects.create(order=order, carrier=self.carrier)
        with self.captureOnCommitCallbacks(execute=True):
            s.status = status
            s.save()
        order.refresh_from_db()
        return s

    def test_default_keeps_processing(self):
        self.assertEqual(self.shop.shipped_on, Shop.SHIPPED_PICKUP)
        o = self.order()
        self.label(o)
        self.assertEqual(o.status, "received")                    # як було: етикетка статус не рухає (сигнал)
        fields = []
        label_status.after_label(o, fields)                      # шлях оформлення UPS / FedEx: «Отримано» → «В обробці»
        self.assertEqual((o.status, fields), ("processing", ["status"]))

    def test_label_rule_ships_order(self):
        Shop.objects.filter(pk=self.shop.pk).update(shipped_on=Shop.SHIPPED_LABEL)
        o = self.order()
        SalesOrder.objects.filter(pk=o.pk).update(status="processing")
        o.refresh_from_db()
        self.label(o)
        self.assertEqual((o.status, o.status_source, o.shipped_at), ("shipped", label_status.SOURCE,
                                                                       timezone.localdate()))
        # оформлення UPS з «застарілим» замовленням у пам'яті — теж «Відправлено», не «В обробці»
        o2 = self.order("WS-2")
        stale = SalesOrder.objects.get(pk=o2.pk)
        self.label(o2)
        fields = []
        label_status.after_label(stale, fields)
        stale.save(update_fields=fields)
        o2.refresh_from_db()
        self.assertEqual(o2.status, "shipped")

    def test_closed_and_foreign_orders_untouched(self):
        Shop.objects.filter(pk=self.shop.pk).update(shipped_on=Shop.SHIPPED_LABEL)
        o = self.order()
        SalesOrder.objects.filter(pk=o.pk).update(status="cancelled")
        o.refresh_from_db()
        self.label(o)
        self.assertEqual(o.status, "cancelled")
        other = SalesOrder.objects.create(source="digikey", order_number="102497269", order_date=timezone.localdate())
        self.label(other)
        self.assertEqual(other.status, "received")                # не інтернет-магазин — правило не діє
        self.assertEqual(label_status.rule(other), "")

    def test_flow_block_follows_setting(self):
        from .order_flow import steps
        row = next(r for r in steps(self.shop) if r["status"] == "🚚 Відправлено")
        self.assertIn("«✅ Відправлено»", " ".join(t for _i, t in row["who"]))
        self.shop.shipped_on = Shop.SHIPPED_LABEL
        row = next(r for r in steps(self.shop) if r["status"] == "🚚 Відправлено")
        self.assertIn("щойно створено етикетку", " ".join(t for _i, t in row["who"]))
        self.assertIn(("shipped_on", "Коли «Відправлено»"), row["links"])
