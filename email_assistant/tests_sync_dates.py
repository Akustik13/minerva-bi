"""Синхронізація бере найновіші листи за датою, а не за UID.

Microsoft 365 переносить архів старої скриньки вже тоді, коли нова пошта приходить на новий сервер: старі листи
отримують більші UID, ніж нові. «Останні 200 за UID» давали лише старі листи (уже є в Minerva) — нові
не завантажувались. Тут: IMAPClient.newest_uids / search_uids, sync_folder, «Остання синхронізація» в sync_email.
"""
import imaplib
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from email_assistant.imap_client import IMAPClient, message_time
from email_assistant.models import EmailAccount, EmailMessage, EmailSettings
from email_assistant.sync import sync_folder
from email_assistant.tests import FakeIMAP

# UID → (INTERNALDATE, заголовок Date). 4–6 — архів IONOS, перенесений 13.12 (більші UID), 1–3 — нова пошта.
MAILS = {
    1: ('11-Dec-2026 08:00:00 +0000', 'Fri, 11 Dec 2026 08:00:00 +0000'),
    2: ('12-Dec-2026 09:30:00 +0000', 'Sat, 12 Dec 2026 09:30:00 +0000'),
    3: ('14-Dec-2026 15:00:00 +0000', 'Mon, 14 Dec 2026 15:00:00 +0000'),
    4: ('13-Dec-2026 07:00:00 +0000', 'Wed, 18 Nov 2026 10:00:00 +0000'),   # сервер поставив час перенесення
    5: ('09-Dec-2026 12:00:00 +0000', 'Wed, 09 Dec 2026 12:00:00 +0000'),
    6: ('10-Dec-2026 09:15:00 +0000', 'Thu, 10 Dec 2026 09:15:00 +0000'),
}


class DatedConn:
    """imaplib-з'єднання в пам'яті: SELECT, UID SEARCH і UID FETCH дат, як відповідає Exchange."""

    def __init__(self, mails, fail_fetch=False):
        self.mails, self.fail_fetch, self.fetches = mails, fail_fetch, []

    def select(self, folder, readonly=False):
        return 'OK', [str(len(self.mails)).encode()]

    def uid(self, command, *args):
        if command == 'search':
            return 'OK', [b' '.join(str(u).encode() for u in sorted(self.mails))]
        if command == 'fetch':
            if self.fail_fetch:
                raise imaplib.IMAP4.error('FETCH BAD')
            uid_set = args[0]
            self.fetches.append(uid_set)
            out = []
            for i, u in enumerate(uid_set.split(b','), 1):
                internal, date = self.mails[int(u)]
                block = f'Date: {date}\r\n\r\n'.encode()
                out.append((f'{i} (UID {int(u)} INTERNALDATE "{internal}" '
                            f'BODY[HEADER.FIELDS (DATE)] {{{len(block)}}}'.encode(), block))
                out.append(b')')
            return 'OK', out
        raise AssertionError(command)


def client_for(conn):
    client = IMAPClient(account=None)
    client.conn = conn
    return client


class MessageTimeTests(TestCase):
    def _t(self, internal, date):
        return message_time(f'1 (UID 9 INTERNALDATE "{internal}"'.encode(), f'Date: {date}\r\n\r\n'.encode())

    def test_earlier_of_the_two_dates(self):
        moved = self._t('13-Dec-2026 07:00:00 +0000', 'Wed, 18 Nov 2026 10:00:00 +0000')
        fresh = self._t('11-Dec-2026 08:00:00 +0000', 'Fri, 11 Dec 2026 08:00:00 +0000')
        self.assertLess(moved, fresh)            # перенесений лист — за датою надсилання

    def test_date_from_the_future_does_not_win(self):
        spam = self._t('14-Dec-2026 10:00:00 +0000', 'Sat, 01 Jan 2033 00:00:00 +0000')
        self.assertEqual(spam, self._t('14-Dec-2026 10:00:00 +0000', ''))

    def test_no_dates(self):
        self.assertIsNone(message_time(b'1 (UID 9)', b''))
        self.assertIsNotNone(message_time(b'1 (UID 9)', b'Date: Fri, 11 Dec 2026 08:00:00 +0000\r\n\r\n'))


class NewestUidsTests(TestCase):
    def test_search_takes_newest_by_date_not_by_uid(self):
        client = client_for(DatedConn(MAILS))
        uids = client.search_uids('INBOX', days_back=3650, limit=3)
        self.assertEqual([int(u) for u in uids], [1, 2, 3])
        self.assertTrue(client.last_search_ok)
        self.assertEqual(client.last_search_cut, 6)      # архів поза вибором — не «нові» наступного разу

    def test_within_the_limit_dates_are_not_read(self):
        conn = DatedConn(MAILS)
        client = client_for(conn)
        self.assertEqual(len(client.search_uids('INBOX', days_back=3650, limit=200)), 6)
        self.assertEqual(conn.fetches, [])
        self.assertEqual(client.last_search_cut, 0)

    def test_since_uid_still_applies(self):
        client = client_for(DatedConn(MAILS))
        self.assertEqual([int(u) for u in client.search_uids('INBOX', since_uid=4, limit=1)], [6])

    def test_dates_in_chunks(self):
        conn = DatedConn(MAILS)
        client = client_for(conn)
        client.DATE_CHUNK = 2
        self.assertEqual([int(u) for u in client.newest_uids([str(u).encode() for u in MAILS], 2)], [2, 3])
        self.assertEqual(len(conn.fetches), 3)

    def test_dates_unreadable_last_by_uid(self):
        client = client_for(DatedConn(MAILS, fail_fetch=True))
        self.assertEqual([int(u) for u in client.search_uids('INBOX', limit=2)], [5, 6])
        self.assertEqual(client.last_search_cut, 6)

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
