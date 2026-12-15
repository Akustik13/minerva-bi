"""Папки Exchange, де не листи (календар, контакти, завдання, нотатки), для скриньок Microsoft.

Exchange показує їх по IMAP, а замість записів віддає «Retrieval using the IMAP4 protocol failed…»: свята
з «Kalender/Feiertage in Deutschland» ставали «листами» від microsoft. Тепер такі папки не синхронізуються й не
показуються, а те, що вже потрапило, прибирається з Minerva (на сервері нічого не змінюється).
"""
from django.contrib.auth.models import User
from django.test import TestCase

from email_assistant.models import EmailAccount, EmailMessage, EmailThread
from email_assistant.sync import folders_to_sync, forget_nonmail, is_nonmail_folder

FOLDERS = [{'name': n, 'label': n, 'path': n, 'selectable': True, 'level': n.count('/'), 'special': ''}
           for n in ('INBOX', 'Archiv', 'RFQ', 'Kalender', 'Kalender/Feiertage in Deutschland', 'Kontakte',
                     'Aufgaben', 'Notizen', 'Journal', 'Verlauf der Unterhaltung', 'Calendar/Birthdays')]


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser('slava', 's@x.y', 'p')
        self.ms = EmailAccount.objects.create(
            user=self.user, email_address='viacheslav.pryimak@sevskiy.de', auth_method='microsoft',
            imap_host='outlook.office365.com', imap_folder_inbox='INBOX', imap_folder_sent='Gesendete Elemente')
        self.ionos = EmailAccount.objects.create(
            user=self.user, email_address='shop@sevskiy.de', imap_host='imap.ionos.de',
            imap_password='x', smtp_password='x', imap_folder_inbox='INBOX', imap_folder_sent='Gesendete Objekte')

    def _em(self, account, folder, uid, thread=None):
        return EmailMessage.objects.create(
            account=account, thread=thread, imap_uid=uid, imap_folder_name=folder, folder='inbox',
            subject='Retrieval using the IMAP4 protocol failed for the following message: 3', from_email='',
            to_emails=[], cc_emails=[], body_text='x', message_id=f'<{folder}-{uid}@x>')


class NonMailFolderTests(Base):
    def test_only_for_microsoft_mailboxes(self):
        self.assertTrue(is_nonmail_folder('Kalender/Feiertage in Deutschland', self.ms))
        self.assertTrue(is_nonmail_folder('Calendar/Birthdays', self.ms))
        self.assertFalse(is_nonmail_folder('RFQ', self.ms))
        self.assertFalse(is_nonmail_folder('Kalender', self.ionos))    # на IONOS «Kalender» — звичайна папка
        self.assertFalse(is_nonmail_folder('Kalender', None))

    def test_folders_to_sync(self):
        self.assertEqual([f['name'] for f in folders_to_sync(FOLDERS, self.ms)], ['Archiv', 'RFQ'])
        self.assertIn('Kalender', [f['name'] for f in folders_to_sync(FOLDERS, self.ionos)])

    def test_forget_removes_only_non_mail_folders_of_microsoft(self):
        thread = EmailThread.objects.create(account=self.ms, thread_id='t', subject='Feiertage')
        for uid in (1, 2):
            self._em(self.ms, 'Kalender/Feiertage in Deutschland', uid, thread)
        kept = self._em(self.ms, 'RFQ', 3)
        other = self._em(self.ionos, 'Kalender', 4)
        self.assertEqual(forget_nonmail(self.ms, FOLDERS), 2)
        self.assertEqual(set(EmailMessage.objects.values_list('pk', flat=True)), {kept.pk, other.pk})
        self.assertFalse(EmailThread.objects.filter(pk=thread.pk).exists())
        self.assertEqual(forget_nonmail(self.ionos, FOLDERS), 0)
        self.assertEqual(forget_nonmail(self.ms, FOLDERS), 0)


class InboxViewsTests(Base):
    def setUp(self):
        super().setUp()
        from config.models import SystemSettings
        s = SystemSettings.objects.get_or_create(pk=1)[0]
        s.is_onboarding_complete = True
        s.save()
        self.client.force_login(self.user)
        session = self.client.session
        session['email_account_id'] = self.ms.pk
        session.save()

    def _account_patch(self):
        from unittest.mock import patch
        return patch('email_assistant.views._get_account', return_value=self.ms)

    def test_folder_list_hides_non_mail(self):
        from unittest.mock import patch
        with self._account_patch(), patch('email_assistant.views._fetch_imap_folders', return_value=FOLDERS):
            r = self.client.get('/email/imap-folders/')
        names = [f['name'] for f in r.json()['folders']]
        self.assertIn('RFQ', names)
        self.assertNotIn('Kalender/Feiertage in Deutschland', names)
        self.assertNotIn('Kontakte', names)

    def test_non_mail_folder_is_not_synced(self):
        from unittest.mock import patch
        with self._account_patch(), patch('email_assistant.imap_client.IMAPClient') as imap:
            r = self.client.post('/email/sync-imap-folder/', {'imap_folder': 'Kalender/Feiertage in Deutschland'})
        self.assertEqual(r.json(), {'ok': True, 'created': 0, 'total': 0})
        imap.assert_not_called()
