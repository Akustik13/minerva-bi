"""Microsoft 365 / Exchange ставить UID і FLAGS у відповіді FETCH після тексту листа.

(b'1 (RFC822 {n}', лист), b' UID 77 FLAGS (\\Seen))' — Minerva шукала UID лише перед текстом: кожен лист
скриньки Microsoft мав UID 0, перший ставав «UID 0» в папці, решта вважались «уже є» («+0 нових
(200 перевірено)»), «Останній UID» лишався 0, «прочитано» губилось. Тут: IMAPClient.fetch_by_uids_iter
і звіт «🔄 Синхронізувати все» (нові / прив'язані до наявних / уже були / отримано N з M).
"""
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from email_assistant.imap_client import IMAPClient
from email_assistant.models import EmailAccount, EmailMessage, EmailSettings
from email_assistant.tests import _msg


def raw(n):
    return (f'Message-ID: <x{n}@example.org>\r\nSubject: Hello {n}\r\nFrom: Partner <partner@example.org>\r\n'
            f'To: viacheslav.pryimak@sevskiy.de\r\nDate: Mon, 14 Dec 2026 10:00:00 +0000\r\n\r\nText {n}\r\n').encode()


class FetchConn:
    def __init__(self, data):
        self.data = data

    def uid(self, command, *args):
        assert command == 'fetch', command
        return 'OK', self.data


def fetched(data):
    client = IMAPClient(account=None)
    client.conn = FetchConn(data)
    return list(client.fetch_by_uids_iter([b'1', b'2', b'3']))


class ExchangeFetchTests(TestCase):
    def test_uid_and_flags_after_the_message(self):
        got = fetched([(b'1 (RFC822 {%d}' % len(raw(1)), raw(1)), b' UID 77 FLAGS (\\Seen))',
                       (b'2 (RFC822 {%d}' % len(raw(2)), raw(2)), b' UID 78 FLAGS ())'])
        self.assertEqual([(m['uid'], m['is_read'], m['message_id']) for m in got],
                         [(77, True, '<x1@example.org>'), (78, False, '<x2@example.org>')])

    def test_uid_before_the_message_as_before(self):
        got = fetched([(b'1 (UID 5 FLAGS (\\Seen) RFC822 {%d}' % len(raw(1)), raw(1)), b')'])
        self.assertEqual([(m['uid'], m['is_read']) for m in got], [(5, True)])

    def test_next_fetch_response_is_not_a_tail(self):
        got = fetched([(b'1 (UID 5 RFC822 {%d}' % len(raw(1)), raw(1)), b'9 (FLAGS (\\Seen) UID 99)'])
        self.assertEqual([(m['uid'], m['is_read']) for m in got], [(5, False)])

    def test_message_without_uid_is_skipped(self):
        with self.assertLogs('email_assistant', level='WARNING'):
            got = fetched([(b'1 (RFC822 {%d}' % len(raw(1)), raw(1)), b' FLAGS ())'])
        self.assertEqual(got, [])


class SyncAllServer:
    """IMAPClient у пам'яті для «Синхронізувати все»: Вхідні з UID 1–3."""

    def __init__(self, uids):
        self.uids = uids

    def __call__(self, account):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def search_uids(self, folder, days_back=30, since_uid=0, limit=None):
        return [str(u).encode() for u in self.uids] if folder == 'INBOX' else []

    def fetch_by_uids_iter(self, uids, chunk_size=50):
        for u in uids:
            yield _msg(int(u))

    def list_folders(self):
        return []


class SyncAllReportTests(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        s = SystemSettings.objects.get_or_create(pk=1)[0]
        s.is_onboarding_complete = True
        s.save()
        self.user = User.objects.create_superuser('slava', 's@x.y', 'p')
        self.account = EmailAccount.objects.create(
            user=self.user, email_address='viacheslav.pryimak@sevskiy.de',
            imap_username='viacheslav.pryimak@sevskiy.de', imap_password='x',
            smtp_username='viacheslav.pryimak@sevskiy.de', smtp_password='x',
            imap_folder_inbox='INBOX', imap_folder_sent='')
        es = EmailSettings.get_for_user(self.user)
        es.deadline_detection = False
        es.telegram_notify_new = False
        es.mark_read_on_server = False
        es.save()
        self.client.force_login(self.user)

    def _em(self, **kw):
        data = dict(account=self.account, folder='inbox', to_emails=[], cc_emails=[], body_text='x',
                    subject='Hello')
        data.update(kw)
        return EmailMessage.objects.create(**data)

    def test_report_counts_new_adopted_and_had(self):
        self._em(imap_uid=0, imap_folder_name=f'old:{1}', message_id='<m2@example.org>')   # історія IONOS
        self._em(imap_uid=3, imap_folder_name='INBOX', message_id='<m3@example.org>')
        with patch('email_assistant.imap_client.IMAPClient', SyncAllServer([1, 2, 3])):
            r = self.client.post(f'/admin/email_assistant/emailaccount/{self.account.pk}/sync-all/')
            events = [json.loads(line) for line in b''.join(r.streaming_content).decode().splitlines() if line]
        done = next(e for e in events if e['type'] == 'inbox_folder_done')
        self.assertEqual((done['created'], done['adopted'], done['had'], done['errors'], done['scanned'], done['total']),
                         (1, 1, 1, 0, 3, 3))
        self.assertEqual(EmailMessage.objects.get(message_id='<m2@example.org>').imap_uid, 2)
        self.account.refresh_from_db()
        self.assertIsNotNone(self.account.last_sync_at)
