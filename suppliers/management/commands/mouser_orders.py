"""📜 Замовлення Mouser → закупівлі: `manage.py mouser_orders [--if-due] [--days N]` (cron — --if-due)."""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Забрати історію замовлень Mouser і створити / оновити закупівлі (PO)."

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true",
                            help="Лише якщо увімкнено «автоматично» і минув інтервал (MouserSettings).")
        parser.add_argument("--days", type=int, default=None, help="Історія за N днів (без --if-due).")

    def handle(self, *args, **opts):
        from suppliers.services import mouser_orders
        from suppliers.services.mouser import MouserError
        if opts["if_due"]:
            out = mouser_orders.auto()
            if out is not None and opts["verbosity"] > 1:
                self.stdout.write(str(out))
            return
        try:
            out = mouser_orders.sync(days=opts["days"])
        except MouserError as e:
            self.stderr.write(f"⚠️ {e}")
            return
        self.stdout.write(out["text"])
        for m in out["messages"]:
            self.stdout.write(f"  {m}")
