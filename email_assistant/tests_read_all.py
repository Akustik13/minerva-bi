"""«● Тільки непрочитані» → «✓ Позначити всі прочитаними» (views.read_all_view): усі непрочитані папки й фільтра,
а не лише рядки сторінки; листи старої скриньки після переїзду (`old:<pk>`) — теж, лише в Minerva.

python manage.py test email_assistant.tests_read_all --settings=tabele.settings_test
"""
import datetime
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from email_assistant.models import EmailAccount, EmailMessage, EmailSettings, EmailThread


class ReadAllTests(TestCase):
    def setUp(self):
        from config.models import SystemSettings
        SystemSettings.objects.update_or_create(pk=1, defaults={'is_onboarding_complete': True})
        self.user = User.objects.create_superuser('slava', 's@x.y', 'p')
        self.account = self.mailbox(self.user, 'viacheslav.pryimak@sevskiy.de')
        self.uid = 100
        self.client.force_login(self.user)

    def mailbox(self, user, address):
        return EmailAccount.objects.create(
            user=user, email_address=address, imap_username=address, imap_password='x',
            smtp_username=address, smtp_password='x', imap_folder_inbox='INBOX', imap_folder_sent='Gesendete Objekte')

    def mail(self, subject='Rechnung 4711', *, account=None, folder=EmailMessage.FOLDER_INBOX, imap_folder='INBOX',
             uid=None, read=False, spam=False, days=0):
        account = account or self.account
        self.uid += 1
        when = timezone.now() - datetime.timedelta(days=days)
        thread = EmailThread.objects.create(account=account, subject=subject, last_message_at=when)
        return EmailMessage.objects.create(
            account=account, thread=thread, **({} if spam else {'folder': folder}), imap_folder_name=imap_folder,
            imap_uid=self.uid if uid is None else uid, subject=subject, from_email='anna@kunde.de',
            to_emails=[account.email_address], cc_emails=[], body_text='Hallo', sent_at=when,
            is_read=read, is_spam=spam, **({'folder': EmailMessage.FOLDER_SPAM} if spam else {}))

    def unread(self, **kw):
        return EmailMessage.objects.filter(account=self.account, is_read=False, **kw).count()

    def test_marks_whole_folder_not_only_the_page(self):
        for i in range(35):
            self.mail(f'Newsletter {i}', days=i)
        sent = self.mail('Unser Angebot', folder=EmailMessage.FOLDER_SENT, imap_folder='Gesendete Objekte')
        self.mail('Werbung', spam=True)
        other = self.mailbox(User.objects.create_superuser('kolega', 'k@x.y', 'p'), 'k@sevskiy.de')
        foreign = self.mail('Fremd', account=other)
        r = self.client.post('/email/read-all/?folder=inbox&unread=1')
        self.assertEqual(r.json(), {'ok': True, 'marked': 35})
        self.assertEqual(self.unread(folder=EmailMessage.FOLDER_INBOX, is_spam=False), 0)
        sent.refresh_from_db()
        foreign.refresh_from_db()
        self.assertFalse(sent.is_read)                 # інша папка
        self.assertEqual(self.unread(is_spam=True), 1)  # спам — окремо
        self.assertFalse(foreign.is_read)              # чужа скринька

    def test_same_filter_as_the_list(self):
        self.mail('Rechnung 1')
        self.mail('Rechnung 2', folder=EmailMessage.FOLDER_SENT, imap_folder='Gesendete Objekte')   # пошук — усі папки
        keep = self.mail('Lieferschein')
        r = self.client.post('/email/read-all/?folder=inbox&unread=1&q=Rechnung')
        self.assertEqual(r.json()['marked'], 2)
        keep.refresh_from_db()
        self.assertFalse(keep.is_read)

    def test_spam_folder(self):
        self.mail('Werbung 1', spam=True)
        self.mail('Werbung 2', spam=True)
        self.mail('Rechnung')
        self.assertEqual(self.client.post('/email/read-all/?folder=spam').json()['marked'], 2)
        self.assertEqual(self.unread(), 1)

    def test_old_server_letters_only_in_minerva(self):
        old = self.mail('Synology', imap_folder='old:5', uid=0, days=200)
        new = self.mail('Rechnung')
        EmailSettings.objects.update_or_create(user=self.user, defaults={'mark_read_on_server': True})
        with mock.patch('email_assistant.sync.push_seen') as push:
            self.assertEqual(self.client.post('/email/read-all/?unread=1').json()['marked'], 2)
        old.refresh_from_db()
        self.assertTrue(old.is_read)
        by_folder = push.call_args[0][1]
        self.assertEqual(dict(by_folder), {'INBOX': [new.imap_uid]})   # лист без UID на сервер не йде

    def test_banner_counts_messages_and_old_ones(self):
        self.mail('Synology', imap_folder='old:5', uid=0, days=200)
        self.mail('Rechnung')
        self.mail('Gelesen', read=True)
        r = self.client.get('/email/?folder=inbox&unread=1')
        self.assertEqual(r.context['read_all'], {'n': 2, 'old': 1})
        html = r.content.decode()
        self.assertIn('id="em-readall"', html)
        self.assertIn('Позначити всі прочитаними', html)
        self.assertIn('до переїзду на новий сервер', html)
        self.assertIsNone(self.client.get('/email/?folder=inbox').context['read_all'])   # без ● — немає

    def test_no_banner_without_unread(self):
        self.mail('Gelesen', read=True)
        r = self.client.get('/email/?folder=inbox&unread=1')
        self.assertEqual(r.context['read_all'], {'n': 0, 'old': 0})
        self.assertNotIn('id="em-readall"', r.content.decode())

    def test_post_only(self):
        self.mail()
        self.assertEqual(self.client.get('/email/read-all/').status_code, 405)
        self.assertEqual(self.unread(), 1)

    def test_drafts_folder_does_nothing(self):
        self.mail()
        self.assertEqual(self.client.post('/email/read-all/?folder=drafts').json()['marked'], 0)
        self.assertEqual(self.unread(), 1)
