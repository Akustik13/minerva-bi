"""Давні замовлення сайту: номер замовлення клієнта («Bestell-Nr. Kunde: …») є лише в нотатці — показати пропозиції.

Нічого не записує в поле «Номер замовлення клієнта»: без --mark — лише список; з --mark — пункт «на перевірку» в
замовленні (панель «🔁 Сайт магазину» картки), а вписує номер людина. Kompatibilitätsmodus той самий, що для нових
замовлень (shop/bridge.ref_from_note): лише один розділ у структурованому заголовку, жодного вгадування.
"""
from django.core.management.base import BaseCommand

from shop import bridge


class Command(BaseCommand):
    help = "Пропозиції номера замовлення клієнта з нотаток давніх замовлень сайту (без запису в поле)"

    def add_arguments(self, parser):
        parser.add_argument("--shop", help="Код магазину (за замовчуванням — усі магазини)")
        parser.add_argument("--mark", action="store_true",
                            help="Додати пропозицію в «на перевірку» замовлення (поле не змінюється)")
        parser.add_argument("--limit", type=int, default=500)

    def handle(self, *args, **opts):
        from sales.models import SalesOrder
        from shop.models import Shop, ShopOrder
        shops = Shop.objects.all()
        if opts.get("shop"):
            shops = shops.filter(slug=opts["shop"])
        qs = (SalesOrder.objects.filter(source__in=list(shops.values_list("slug", flat=True)), customer_ref="",
                                        internal_note__contains=bridge.NOTE_MARK)
              .order_by("-pk")[:max(1, opts["limit"])])
        found = skipped = marked = 0
        for order in qs:
            value, problem = bridge.ref_from_note(order.internal_note)
            if problem or not value:
                skipped += 1
                self.stdout.write(f"  {order.order_number}: — {problem or 'порожньо'}")
                continue
            found += 1
            self.stdout.write(f"  {order.order_number}: «{value}»")
            if opts["mark"]:
                info = ShopOrder.objects.filter(order=order).first()
                if info is not None:
                    bridge.add_review(info, bridge.note_item(
                        "customer_ref_proposal", f"У нотатці — номер замовлення клієнта «{value}». Перевірте й "
                                                 "впишіть у поле «Номер замовлення клієнта», якщо так."))
                    marked += 1
        self.stdout.write(f"Пропозицій: {found}, без пропозиції: {skipped}"
                          + (f", позначено на перевірку: {marked}" if opts["mark"] else " (нічого не записано)"))
