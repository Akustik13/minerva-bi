"""Синхронізація бере найновіші листи за датою, а не за UID.

Microsoft 365 переносить архів старої скриньки вже тоді, коли нова пошта приходить на новий сервер: старі листи
отримують більші UID, ніж нові. «Останні 200 за UID» давали лише старі листи (уже є в Minerva) — нові
не завантажувались. Дати шукає сам сервер (SEARCH SENTSINCE / SINCE), а не Minerva в кожному листі: Exchange
віддає заголовки тисяч листів хвилинами, і сторінка «Синхронізувати все» обривалась («network error»).
Тут: IMAPClient.newest_uids / search_uids, sync_folder, «Остання синхронізація» в sync_email.
"""
import imaplib
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from email_assistant.imap_client import IMAPClient, imap_date
from email_assistant.models import EmailAccount, EmailMessage, EmailSettings
from email_assistant.sync import sync_folder
from email_assistant.tests import FakeIMAP

TODAY = datetime.now().date()
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')

# UID → (отримано днів тому — INTERNALDATE, надіслано днів тому — заголовок Date).
# 4–6 — архів старого сервера, перенесений два дні тому (більші UID), 1–3 — нова пошта.
MAILS = {
    1: (4, 4),
    2: (3, 3),
    3: (1, 1),
    4: (2, 27),      # сервер поставив час перенесення, справжня дата — у заголовку
    5: (6, 6),
    6: (5, 5),
}


def _parse(text):
    day, mon, year = text.split('-')
    return datetime(int(year), MONTHS.index(mon) + 1, int(day)).date()


class DatedConn:
    """imaplib-з'єднання в пам'яті: SELECT і UID SEARCH з SINCE / SENTSINCE, як відповідає сервер."""

    def __init__(self, mails, refuse=()):
        self.mails, self.refuse, self.searches = mails, set(refuse), []

    def select(self, folder, readonly=False):
        return 'OK', [str(len(self.mails)).encode()]

    def uid(self, command, *args):
        if command != 'search':
            raise AssertionError(command)
        criteria = args[1]
        self.searches.append(criteria)
        key, value = criteria.split(' ', 1)
        if key in self.refuse:
            raise imaplib.IMAP4.error(f'{key} BAD')
        since = _parse(value)
        column = 1 if key == 'SENTSINCE' else 0
        found = [u for u, days in sorted(self.mails.items()) if TODAY - timedelta(days=days[column]) >= since]
        return 'OK', [b' '.join(str(u).encode() for u in found)]


def client_for(conn):
    client = IMAPClient(account=None)
    client.conn = conn
    return client


def ints(uids):
    return [int(u) for u in uids]


class NewestUidsTests(TestCase):
    def test_imap_date(self):
        self.assertEqual(imap_date(datetime(2026, 12, 5).date()), '05-Dec-2026')

    def test_search_takes_newest_by_date_not_by_uid(self):
        client = client_for(DatedConn(MAILS))
        self.assertEqual(ints(client.search_uids('INBOX', days_back=3650, limit=3)), [1, 2, 3])
        self.assertTrue(client.last_search_ok)
        self.assertEqual(client.last_search_cut, 6)      # архів поза вибором — не «нові» наступного разу

    def test_few_server_searches(self):
        conn = DatedConn(MAILS)
        client_for(conn).search_uids('INBOX', days_back=3650, limit=3)
        self.assertLessEqual(len(conn.searches), 15)    # не по листу, а ~log2(3650) пошуків

    def test_within_the_limit_no_date_searches(self):
        conn = DatedConn(MAILS)
        client = client_for(conn)
        self.assertEqual(len(client.search_uids('INBOX', days_back=3650, limit=200)), 6)
        self.assertEqual(len(conn.searches), 1)
        self.assertEqual(client.last_search_cut, 0)

    def test_since_uid_still_applies(self):
        client = client_for(DatedConn(MAILS))
        self.assertEqual(ints(client.search_uids('INBOX', since_uid=4, limit=1)), [6])

    def test_sent_date_refused_received_date_used(self):
        client = client_for(DatedConn(MAILS, refuse={'SENTSINCE'}))
        self.assertEqual(ints(client.newest_uids([str(u).encode() for u in MAILS], 3)), [2, 3, 4])

    def test_no_date_search_last_by_uid(self):
        client = client_for(DatedConn(MAILS, refuse={'SENTSINCE', 'SINCE'}))
        self.assertEqual(ints(client.newest_uids([str(u).encode() for u in MAILS], 2)), [5, 6])

    def test_one_busy_day_filled_by_uid(self):
        client = client_for(DatedConn({7: (0, 0), 8: (0, 0), 9: (0, 0), 1: (40, 40)}))
        self.assertEqual(ints(client.newest_uids([b'1', b'7', b'8', b'9'], 2)), [8, 9])

    def test_folder_not_selected(self):
        conn = DatedConn(MAILS)
        conn.select = lambda *a, **k: ('NO', [b''])
        client = client_for(conn)
        self.assertEqual(client.search_uids('Nope', limit=2), [])
        self.assertFalse(client.last_search_ok)


class AccountTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('slava', 's@x.y', 'p')
        self.account = EmailAccount.objects.create(
            user=self.user, email_address='viacheslav.pryimak@sevskiy.de',
            imap_username='viacheslav.pryimak@sevskiy.de', imap_password='x',
            smtp_username='viacheslav.pryimak@sevskiy.de', smtp_password='x',
            imap_folder_inbox='INBOX', imap_folder_sent='Gesendete Elemente')
        es = EmailSettings.get_for_user(self.user)
        es.deadline_detection = False
        es.telegram_notify_new = False
        es.mark_read_on_server = False
        es.save()


class SyncFolderByDateTests(AccountTestBase):
    def test_limited_folder_sync_asks_for_newest_by_date(self):
        class Server(FakeIMAP):
            def newest_uids(self, uids, limit):
                self.asked = (len(uids), limit)
                return uids[:limit]            # «найновіші» тут — найменші UID, як після переїзду

        server = Server({'RFQ': {1: False, 2: False, 3: False, 4: False}})
        sync_folder(server, self.account, 'RFQ', limit=2)
        self.assertEqual(server.asked, (4, 2))
        self.assertEqual(sorted(EmailMessage.objects.values_list('imap_uid', flat=True)), [1, 2])


class LastSyncTests(AccountTestBase):
    def _sync(self, server):
        with patch('email_assistant.imap_client.IMAPClient', server):
            call_command('sync_email', account=self.account.pk, stdout=StringIO())
        self.account.refresh_from_db()

    def test_uid_left_out_by_the_limit_is_remembered(self):
        server = FakeIMAP({'INBOX': {1: False, 2: False}, 'Gesendete Elemente': {}})
        server.last_search_cut = 9
        self._sync(server)
        self.assertEqual(self.account.last_seen_uid, 9)
        self.assertIsNotNone(self.account.last_sync_at)
        self.assertEqual(EmailMessage.objects.filter(imap_folder_name='INBOX').count(), 2)

    def test_sync_time_without_new_mail(self):
        EmailAccount.objects.filter(pk=self.account.pk).update(last_seen_uid=5)
        self._sync(FakeIMAP({'INBOX': {3: False}, 'Gesendete Elemente': {}}))
        self.assertIsNotNone(self.account.last_sync_at)   # раніше — лише коли прийшов новий лист
        self.assertEqual(self.account.last_seen_uid, 5)

    def test_no_sync_time_when_the_folder_did_not_open(self):
        server = FakeIMAP({'INBOX': {1: False}, 'Gesendete Elemente': {}})
        server.last_search_ok = False
        self._sync(server)
        self.assertIsNone(self.account.last_sync_at)
