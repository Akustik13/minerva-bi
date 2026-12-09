"""Навантаження web синхронізацією пошти (12.2026).

Журнал контейнера web: кожна синхронізація скриньки тривала ~40 с навіть уночі без нових листів — «Надіслані»
щоразу завантажувались і розбирались заново за весь період «Синхронізувати за N днів». Програма «Пошта Minerva»
і вкладка пошти в браузері просили синхронізацію щохвилини кожна — дві йшли поруч і займали обидва процеси web.

python manage.py test email_assistant.tests_sync_load --settings=tabele.settings_test
"""
from email.mime.text import MIMEText
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from core.shared_cache import cache
from email_assistant.imap_client import IMAPClient as RealIMAPClient
from email_assistant.models import EmailAccount, EmailMessage

OWN = 'viacheslav.pryimak@sevskiy.de'


def raw_mail(uid, sender, to, subject) -> bytes:
    msg = MIMEText(f'Text {uid}', 'plain', 'utf-8')
    msg['From'], msg['To'], msg['Subject'] = sender, to, subject
    msg['Message-ID'] = f'<m{uid}-{sender}>'
    msg['Date'] = 'Tue, 08 Dec 2026 10:00:00 +0100'
    return msg.as_bytes()


class FolderConn:
    """IMAP-з'єднання в пам'яті з папками {папка: {uid: лист}}; пише, які UID якої папки завантажено."""

    def __init__(self, folders):
        self.folders, self.current, self.fetched = folders, None, []

    def select(self, folder, readonly=True):
        if folder not in self.folders:
            return 'NO', [b'']
        self.current = folder
        return 'OK', [str(len(self.folders[folder])).encode()]

    def uid(self, cmd, *args):
        mails = self.folders[self.current]
        if cmd == 'search':
            if 'UNSEEN' in args:
                return 'OK', [b'']
            return 'OK', [b' '.join(str(u).encode() for u in sorted(mails))]
        if cmd == 'fetch':
            out = []
            for u in args[0].split(b','):
                self.fetched.append((self.current, int(u)))
                raw = mails[int(u)]
                out += [(f'{int(u)} (UID {int(u)} FLAGS (\\Seen) BODY[] {{{len(raw)}}}'.encode(), raw), b')']
            return 'OK', out
        return 'OK', [b'']

    def list(self):
        return 'OK', []

    def logout(self):
        pass


def fake_client(conn):
    def make(account):
        client = RealIMAPClient(account)
        client.conn = conn
        client.connect = lambda: client
        client.disconnect = lambda: None
        return client
    return make


class SentFolderIncrementalTests(TestCase):
    """«Надіслані» — лише листи, новіші за останній уже збережений (як «Вхідні»)."""

    def setUp(self):
        self.user = User.objects.create_superuser('slava', 's@x.y', 'p')
        self.account = EmailAccount.objects.create(
            user=self.user, email_address=OWN, imap_username=OWN, imap_password='x',
            smtp_username=OWN, smtp_password='x', imap_folder_inbox='INBOX', imap_folder_sent='Sent')
        self.conn = FolderConn({
            'INBOX': {10: raw_mail(10, 'kunde@example.com', OWN, 'Anfrage')},
            'Sent': {1: raw_mail(1, OWN, 'kunde@example.com', 'Angebot'),
                     2: raw_mail(2, OWN, 'lieferant@example.org', 'Bestellung')},
        })

    def sync(self):
        self.conn.fetched = []
        with patch('email_assistant.imap_client.IMAPClient', fake_client(self.conn)):
            call_command('sync_email', stdout=StringIO())
        return [f for f in self.conn.fetched if f[0] == 'Sent']

    def test_first_sync_takes_the_window(self):
        self.assertEqual(self.sync(), [('Sent', 1), ('Sent', 2)])
        self.assertEqual(EmailMessage.objects.filter(imap_folder_name='Sent').count(), 2)

    def test_nothing_new_nothing_downloaded(self):
        self.sync()
        self.assertEqual(self.sync(), [])      # раніше — знову обидва листи, щоразу

    def test_only_the_new_sent_mail(self):
        self.sync()
        self.conn.folders['Sent'][3] = raw_mail(3, OWN, 'kunde@example.com', 'Rechnung')
        self.assertEqual(self.sync(), [('Sent', 3)])
        self.assertEqual(EmailMessage.objects.filter(imap_folder_name='Sent').count(), 3)

    def test_copy_of_a_mail_sent_from_minerva_gets_its_uid(self):
        """Лист, надісланий з Minerva, уже є локально (UID 0) — його копія з «Надісланих» дописує UID, без дубля."""
        self.sync()
        raw = raw_mail(4, OWN, 'kunde@example.com', 'Aus Minerva')
        EmailMessage.objects.create(
            account=self.account, folder=EmailMessage.FOLDER_SENT, imap_uid=0,
            imap_folder_name='minerva:<m4-%s>' % OWN, message_id='<m4-%s>' % OWN, subject='Aus Minerva',
            from_email=OWN, to_emails=['kunde@example.com'], cc_emails=[], body_text='x', attachments=[])
        self.conn.folders['Sent'][4] = raw
        self.assertEqual(self.sync(), [('Sent', 4)])
        local = EmailMessage.objects.get(message_id='<m4-%s>' % OWN)
        self.assertEqual((local.imap_uid, local.imap_folder_name), (4, 'Sent'))
        self.assertEqual(self.sync(), [])

    def test_full_sync_still_reads_everything(self):
        self.sync()
        self.conn.fetched = []
        with patch('email_assistant.imap_client.IMAPClient', fake_client(self.conn)):
            call_command('sync_email', stdout=StringIO(), all=True)
        self.assertEqual([f for f in self.conn.fetched if f[0] == 'Sent'], [('Sent', 1), ('Sent', 2)])

    def test_categories_context_only_when_needed(self):
        """Довідники для категорій (усі адреси клієнтів CRM) — лише коли є листи без категорії."""
        self.sync()
        with patch('email_assistant.categorize.CategoryContext') as ctx:
            self.sync()
        ctx.assert_not_called()


class SyncNowThrottleTests(TestCase):
    """Кілька вкладок / програма «Пошта Minerva»: одна синхронізація скриньки, не кілька поруч."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_superuser('slava', 's@x.y', 'p')
        self.account = EmailAccount.objects.create(
            user=self.user, email_address=OWN, imap_username=OWN, imap_password='x',
            smtp_username=OWN, smtp_password='x', imap_folder_inbox='INBOX', imap_folder_sent='Sent')
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={'is_onboarding_complete': True})
        self.client.force_login(self.user)
        runs = self.runs = []
        patcher = patch('django.core.management.call_command', lambda *a, **kw: runs.append(kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **data):
        return self.client.post('/email/sync/', data).json()

    def test_auto_sync_from_a_second_tab_is_skipped(self):
        self.assertTrue(self.post(auto='1')['ok'])
        second = self.post(auto='1')
        self.assertEqual((second['ok'], second['skipped']), (True, 'recent'))
        self.assertEqual(len(self.runs), 1)

    def test_auto_sync_runs_again_after_the_pause(self):
        from email_assistant import sync
        self.post(auto='1')
        cache.delete(sync._SYNC_RECENT % self.account.pk)      # минуло SYNC_RECENT_SECONDS
        self.assertNotIn('skipped', self.post(auto='1'))
        self.assertEqual(len(self.runs), 2)

    def test_never_beside_a_running_sync(self):
        from email_assistant.sync import claim_sync, release_sync
        self.assertEqual(claim_sync(self.account.pk), '')         # синхронізує інший процес
        self.assertEqual(self.post()['skipped'], 'running')          # кнопка «🔄 Синхронізувати» теж не поруч
        cache.delete('email-sync-recent:%s' % self.account.pk)
        self.assertEqual(self.post(auto='1')['skipped'], 'running')
        release_sync(self.account.pk)
        self.assertNotIn('skipped', self.post())
        self.assertEqual(len(self.runs), 1)

    def test_button_is_not_held_back_by_a_recent_auto_sync(self):
        self.post(auto='1')
        self.assertNotIn('skipped', self.post())                    # людина натиснула — синхронізуємо
        self.assertEqual(self.post(auto='1')['skipped'], 'recent')  # а автооновлення одразу після — ні
        self.assertEqual(len(self.runs), 2)

    def test_lock_released_after_an_error(self):
        def boom(*a, **kw):
            raise RuntimeError('IMAP down')
        with patch('django.core.management.call_command', boom):
            self.assertFalse(self.post()['ok'])
        self.assertNotIn('skipped', self.post())

    def test_full_sync_holds_auto_syncs(self):
        """«Повна синхронізація» йде й поруч з іншою, а автооновлення, поки вона йде, — ні."""
        from email_assistant.sync import claim_sync
        during = []

        def full(*a, **kw):
            during.append(claim_sync(self.account.pk, auto=True))
            self.runs.append(kw)
        claim_sync(self.account.pk)
        with patch('django.core.management.call_command', full):
            self.assertNotIn('skipped', self.post(full='1'))
        self.assertEqual(self.runs[-1].get('all'), True)
        self.assertTrue(during[0])                                   # автооновлення пропущено
