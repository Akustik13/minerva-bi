"""Забрати нові зашифровані файли підтверджень оплат із сайту (пароль не потрібен — файли лишаються зашифрованими).

    python manage.py fetch_confirmations --if-due   # з cron: за інтервалом із налаштувань, лише коли увімкнено
    python manage.py fetch_confirmations            # зараз
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

from accounting.confirmations import fetch
from accounting.models import PaymentVault


class Command(BaseCommand):
    help = "Забрати нові зашифровані файли підтверджень оплат із сайту"

    def add_arguments(self, parser):
        parser.add_argument("--if-due", action="store_true", help="лише коли настав час (налаштування)")

    def handle(self, *args, **opts):
        PaymentVault.get()
        PaymentVault.objects.filter(pk=1).update(cron_seen_at=timezone.now())
        result = fetch.run(force=not opts["if_due"])
        if result is None:
            return
        if result.get("error"):
            self.stdout.write(f"fetch_confirmations: {result['error']}")
        elif result.get("new") or opts["verbosity"] > 1:
            self.stdout.write(f"fetch_confirmations: нових файлів {result['new']} (на сайті {result['site']})")
