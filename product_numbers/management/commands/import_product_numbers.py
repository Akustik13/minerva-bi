"""Імпорт таблиці номерів (Online_Product_Catalogue.xlsx) з консолі — те саме, що «📥 Імпорт таблиці» на сторінці.

    python manage.py import_product_numbers шлях/до/таблиці.xlsx [--update] [--dry-run]
"""
from django.core.management.base import BaseCommand, CommandError

from product_numbers import excel


class Command(BaseCommand):
    help = "Імпорт таблиці номерів продукції (Excel): довідники й номери; за замовчуванням лише додає нове"

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--update", action="store_true", help="оновити наявні номери даними з таблиці")
        parser.add_argument("--dry-run", action="store_true", help="лише порахувати, нічого не записувати")

    def handle(self, *args, **opts):
        try:
            with open(opts["path"], "rb") as f:
                parsed = excel.read(f)
        except (OSError, ValueError) as e:
            raise CommandError(str(e))
        r = excel.apply(parsed, update=opts["update"], dry_run=opts["dry_run"])
        self.stdout.write(
            f"{'Перевірка (нічого не записано)' if r['dry_run'] else 'Імпорт'}: рядків {r['rows']}, нових номерів "
            f"{r['created']}, оновлено {r['updated']}, без змін {r['unchanged']}; нових типів {r['types']}, частот "
            f"{r['apps']}, розробників {r['creators']}, клієнтів {r['customers']}")
        if r["duplicates"]:
            self.stdout.write("⚠️ Той самий номер у різних рядках: " + ", ".join(r["duplicates"]))
        for e in r["errors"][:20]:
            self.stdout.write(f"Пропущено рядок {e['row']}: {e['number']} — {e['reason']}")
