"""🚚 Скринька переїхала на інший сервер (IONOS → Microsoft 365, Gmail → …).

Minerva розпізнає листи папки за UID — номером, який дає сервер. Новий сервер нумерує заново, тож старі UID
збігалися б з новими: нові листи вважались би вже завантаженими (`sync_folder` бере лише UID, більші за
збережені, а `save_message` пропускає той самий UID у тій самій папці), а «прочитано», «видалити» й «перемістити»
зачепили б на новому сервері інший лист.

`move` робить листи, що вже є в Minerva, історією: `imap_uid` = 0 і папка `old:<pk>` (як локальні копії
`minerva:` / `eml:` — без дій на сервері). Вони лишаються в тих самих Вхідних / Надісланих / категоріях / CRM;
синхронізація починає з нуля, а лист, який перенесли на новий сервер разом зі скринькою, не дублюється —
`save_message` прив'язує його до старого запису за Message-ID (той самий лист один раз, з новим UID).
Листи власних папок сервера після переїзду видно в пошуку, категоріях і клієнтах, а в папці — коли та сама
папка з'явиться на новому сервері.
"""
from __future__ import annotations

import logging

from django.db.models import CharField, Value
from django.db.models.functions import Cast, Concat

logger = logging.getLogger('email_assistant')


def same_server(a, b) -> bool:
    return (a or '').strip().lower().rstrip('.') == (b or '').strip().lower().rstrip('.')


def on_server(account) -> int:
    """Скільки листів скриньки прив'язано до UID поточного сервера."""
    from email_assistant.models import EmailMessage
    return EmailMessage.objects.filter(account=account, imap_uid__gt=0).count()


def move(account, old_host='') -> int:
    """Листи з UID попереднього сервера → історія (див. вище). → скільки листів."""
    from email_assistant.models import EmailAccount, EmailMessage
    from email_assistant.sync import OLD_PREFIX
    count = EmailMessage.objects.filter(account=account, imap_uid__gt=0).update(
        imap_uid=0, imap_folder_name=Concat(Value(OLD_PREFIX), Cast('pk', output_field=CharField())))
    EmailAccount.objects.filter(pk=account.pk).update(last_seen_uid=0)
    account.last_seen_uid = 0
    logger.info('Mailbox %s moved from %s: %s messages kept as history', account.pk, old_host or '?', count)
    return count
