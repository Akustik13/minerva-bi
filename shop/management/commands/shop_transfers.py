"""Перекази за замовленнями сайту (cron щохвилини з --if-due — раз на 30 хв на магазин): забрати з сайту перекази,
які він розпізнав за номером замовлення, і позначити оплату (shop/transfers.py). Без --if-due — усі магазини зараз."""
from django.core.management.base import BaseCommand

from shop import transfers


class Command(BaseCommand):
    help = "Перекази за замовленнями сайту → «Оплачено» (shop/transfers.py)"

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true", help="Лише магазини, яким настав час (раз на 30 хв)")

    def handle(self, *args, **options):
        for shop, r in transfers.run(force=not options["if_due"]):
            if r.get("new") or r.get("paid") or r.get("review") or r.get("errors") or not options["if_due"]:
                self.stdout.write(f"shop_transfers {shop.slug}: нових {r.get('new', 0)}, оплачено {r.get('paid', 0)}, "
                                  f"перевірити {r.get('review', 0)}, сайтів з помилкою {r.get('errors', 0)}")
