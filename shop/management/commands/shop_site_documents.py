"""Документи з сайту (cron щохвилини з --if-due — раз на 30 хв на магазин): Bestellbestätigung і Rechnung, які сайт
надіслав покупцю, → тека замовлення Minerva (shop/site_documents.py). Без --if-due — усі магазини зараз."""
from django.core.management.base import BaseCommand

from shop import site_documents


class Command(BaseCommand):
    help = "Документи, які сайт надіслав покупцю, → тека замовлення (shop/site_documents.py)"

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true", help="Лише магазини, яким настав час (раз на 30 хв)")

    def handle(self, *args, **options):
        for shop, r in site_documents.run(force=not options["if_due"]):
            if r.get("new") or r.get("saved") or r.get("site_errors") or not options["if_due"]:
                self.stdout.write(f"shop_site_documents {shop.slug}: нових {r.get('new', 0)}, збережено "
                                  f"{r.get('saved', 0)}, чекають замовлення {r.get('waiting', 0)}, помилок "
                                  f"{r.get('errors', 0)}, сайтів з помилкою {r.get('site_errors', 0)}")
