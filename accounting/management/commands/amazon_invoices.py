"""🛒 Покупки Amazon Business → PDF рахунків → чеки до витрат Pleo.

    python manage.py amazon_invoices --if-due   # з cron: нові покупки за інтервалом, рахунки — поки є що робити
    python manage.py amazon_invoices            # зараз
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounting.amazon import sync
from accounting.models import AmazonPleoSettings


class Command(BaseCommand):
    help = "Забрати покупки й рахунки Amazon Business і прикріпити рахунки до витрат у Pleo"

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true", help="лише коли настав час (налаштування)")

    def handle(self, *args, **opts):
        AmazonPleoSettings.get()
        AmazonPleoSettings.objects.filter(pk=1).update(cron_seen_at=timezone.now())
        result = sync.run(force=not opts["if_due"])
        if result is None:
            return
        if not result.get("ok") or opts["verbosity"] > 1 or not opts["if_due"]:
            self.stdout.write(f"amazon_invoices: {result.get('note', '')}")
