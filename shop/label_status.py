"""🏷 Етикетку створено → замовлення інтернет-магазину «Відправлено» (`Shop.shipped_on` = label).

За замовчуванням (`pickup`) як було: «Відправлено» — коли посилка «В дорозі» (трекінг перевізника або «✅ Відправлено»
вручну), етикетка лише переводить «Отримано» → «В обробці». З `label` — щойно посилка має етикетку (UPS / DHL /
FedEx / Jumingo оформили, трек-номер вписали вручну, трекінг повідомив «label created»), замовлення з «Отримано» чи
«В обробці» стає «Відправлено»: дата відправлення — сьогодні, «Джерело статусу» — «Етикетка».

Два шляхи, щоб жоден не перезаписав інший:
  after_label(order, fields) — у коді оформлення, де замовлення й так зберігається (shipping/admin.py: UPS, FedEx,
                               «🔧 Статус вручну»): замість «Отримано → В обробці» ставить, що треба за правилом;
  apply(shipment_pk)         — сигнал `shop/signals.py` (посилка стала «Етикетка готова»), після commit: решта шляхів
                               (DHL, Jumingo, трек-номер вручну, трекінг). Читає замовлення з бази під блокуванням.
Частинами (shipping/services/parcels.py): pre_save замовлення сам лишає «В обробці», поки не все в посилках.
Не магазин / тестове замовлення поза SALE / скасоване — нічого.
"""
import logging

from django.utils import timezone

logger = logging.getLogger(__name__)

SOURCE = "Етикетка"
OPEN = ("received", "processing")


def rule(order) -> str:
    """'label' — магазин замовлення хоче «Відправлено» одразу після етикетки; '' — ні (або не магазин)."""
    from .models import Shop, ShopOrder
    if order is None or not order.pk:
        return ""
    shop_id = ShopOrder.objects.filter(order_id=order.pk).values_list("shop_id", flat=True).first()
    if shop_id is None:
        return ""
    return Shop.SHIPPED_LABEL if Shop.objects.filter(pk=shop_id, shipped_on=Shop.SHIPPED_LABEL).exists() else ""


def after_label(order, fields) -> None:
    """Замовлення в пам'яті, щойно його посилку оформлено: «Відправлено» за правилом магазину, інакше «Отримано» →
    «В обробці» (як було). Додає змінені поля до fields (їх зберігає код оформлення)."""
    if order is None or order.status not in OPEN:
        return
    if rule(order) and (order.document_type or "SALE") == "SALE":
        order.status, order.status_source = "shipped", SOURCE
        fields += [f for f in ("status", "status_source") if f not in fields]
        if not order.shipped_at:
            order.shipped_at = timezone.localdate()
            if "shipped_at" not in fields:
                fields.append("shipped_at")
    elif order.status == "received":
        order.status = "processing"
        if "status" not in fields:
            fields.append("status")


def apply(shipment_pk) -> str:
    """Після commit: посилка «Етикетка готова» → замовлення «Відправлено», якщо так хоче магазин.
    → not_shop / off / skip / done."""
    from django.db import transaction

    from sales.models import SalesOrder
    from shipping.models import Shipment
    s = Shipment.objects.filter(pk=shipment_pk).values("order_id", "status", "direction").first()
    if not s or not s["order_id"] or s["direction"] == "in" or s["status"] != Shipment.Status.LABEL_READY:
        return "skip"
    with transaction.atomic():
        order = SalesOrder.objects.select_for_update().filter(pk=s["order_id"]).first()
        if order is None:
            return "skip"
        if not rule(order):
            return "off"
        fields = []
        after_label(order, fields)                 # правило є — змінюється лише на «Відправлено»
        if not fields:
            return "skip"
        order.save(update_fields=fields)
    logger.info("Shop order %s: label created → %s", order.order_number, order.status)
    return "done"


def safe_apply(shipment_pk) -> None:
    try:
        apply(shipment_pk)
    except Exception as e:  # noqa: BLE001 — етикетка вже є; статус людина змінить сама
        logger.warning("Label → order status for shipment %s failed: %s", shipment_pk, e)
