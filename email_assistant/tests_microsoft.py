"""🔑 Скринька Microsoft 365 / Outlook: вхід через Microsoft (OAuth), IMAP і SMTP через XOAUTH2, переїзд сервера.
python manage.py test email_assistant.tests_microsoft --settings=tabele.settings_test — мережі немає (Microsoft імітується)."""
import base64
import datetime
import imaplib
import json
import smtplib
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from . import microsoft, server_move
from .models import EmailAccount, EmailMessage

ADDR = 'viacheslav.pryimak@sevskiy.de'


def id_token(**claims):
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return f'xx.{part}.yy'


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def ok_token(access='AT-1', refresh='RT-1', who=ADDR, expires=3600):
    return FakeResponse(200, {'access_token': access, 'refresh_token': refresh, 'expires_in': expires,
                              'id_token': id_token(preferred_username=who)})


class Base(TestCase):
    def setUp(self):
        from calendar_app.models import CalendarSyncSettings
        from config.models import SystemSettings
        s = SystemSettings.objects.get_or_create(pk=1)[0]
        s.is_onboarding_complete = True
        s.save()
        keys = CalendarSyncSettings.get()
        keys.ms_client_id, keys.ms_client_secret, keys.ms_tenant = 'client-123', 'secret-xyz', 'common'
        keys.save()
        self.user = User.objects.create_superuser('slava', 'slava@example.com', 'p')
        self.acc = EmailAccount.objects.create(
            user=self.user, email_address=ADDR, imap_host='imap.ionos.de', imap_username=ADDR, imap_password='old',
            imap_folder_sent='Gesendete Objekte', smtp_host='smtp.ionos.de', smtp_username=ADDR, smtp_password='old')

    def connect(self, access='AT-1', minutes=60):
        EmailAccount.objects.filter(pk=self.acc.pk).update(
            auth_method='microsoft', oauth_access_token=access, oauth_refresh_token='RT-1',
            oauth_expires_at=timezone.now() + datetime.timedelta(minutes=minutes), oauth_connected_at=timezone.now(),
            imap_host='outlook.office365.com', smtp_host='smtp.office365.com')
        self.acc.refresh_from_db()

    def message(self, uid, folder='INBOX', mid=None, ftype='inbox', **kw):
        return EmailMessage.objects.create(
            account=self.acc, imap_uid=uid, imap_folder_name=folder, folder=ftype, subject=f'Лист {uid}',
            message_id=mid or f'<m{uid}@x>', from_email='kunde@example.com', sent_at=timezone.now(), **kw)


class SaslTests(Base):
    def test_imap_uses_xoauth2_with_token(self):
        self.connect()
        conn = mock.Mock()
        microsoft.imap_login(conn, self.acc)
        method, fn = conn.authenticate.call_args.args
        self.assertEqual(method, 'XOAUTH2')
        self.assertEqual(fn(b''), f'user={ADDR}\x01auth=Bearer AT-1\x01\x01'.encode())
        conn.login.assert_not_called()

    def test_password_mailbox_still_logs_in_with_password(self):
        conn = mock.Mock()
        microsoft.imap_login(conn, self.acc)
        conn.login.assert_called_once_with(ADDR, 'old')

    def test_smtp_ok_and_refused(self):
        self.connect()
        conn = mock.Mock()
        conn.docmd.return_value = (235, b'2.7.0 Authentication successful')
        microsoft.smtp_login(conn, self.acc)
        verb, arg = conn.docmd.call_args.args
        self.assertEqual(verb, 'AUTH')
        self.assertEqual(base64.b64decode(arg.split()[1]).decode(), f'user={ADDR}\x01auth=Bearer AT-1\x01\x01')

        conn = mock.Mock()
        conn.docmd.side_effect = [(334, b'eyJzdGF0dXMiOiI0MDEifQ=='),
                                  (535, b'5.7.139 Authentication unsuccessful, SmtpClientAuthentication is disabled '
                                        b'for the Mailbox.')]
        with self.assertRaises(smtplib.SMTPAuthenticationError) as e:
            microsoft.smtp_login(conn, self.acc)
        self.assertEqual(conn.docmd.call_args_list[1].args, ('',))   # на 334 — порожній рядок, як вимагає XOAUTH2
        self.assertIn('Authenticated SMTP', microsoft.smtp_hint(e.exception))
        self.assertIn('цієї скриньки', microsoft.smtp_hint(e.exception))


class TokenTests(Base):
    def test_fresh_token_without_network(self):
        self.connect()
        with mock.patch('requests.post') as post:
            self.assertEqual(microsoft.access_token(self.acc), 'AT-1')
        post.assert_not_called()

    def test_expired_token_is_refreshed_and_saved(self):
        self.connect(minutes=1)        # менше REFRESH_BEFORE — уже беремо новий
        with mock.patch('requests.post', return_value=ok_token('AT-2', 'RT-2')) as post:
            self.assertEqual(microsoft.access_token(self.acc), 'AT-2')
        data = post.call_args.kwargs['data']
        self.assertEqual((data['grant_type'], data['refresh_token'], data['client_id']), ('refresh_token', 'RT-1', 'client-123'))
        self.assertIn('IMAP.AccessAsUser.All', data['scope'])
        self.acc.refresh_from_db()
        self.assertEqual((self.acc.oauth_access_token, self.acc.oauth_refresh_token), ('AT-2', 'RT-2'))

    def test_revoked_login_asks_once_to_sign_in_again(self):
        self.connect(minutes=-5)
        refused = FakeResponse(400, {'error': 'invalid_grant',
                                     'error_description': 'AADSTS700082: The refresh token has expired.\r\nTrace ID: 1'})
        with mock.patch('requests.post', return_value=refused), mock.patch('agent.notify.deliver') as deliver:
            for _ in range(2):
                with self.assertRaises(microsoft.MicrosoftError) as e:
                    microsoft.access_token(EmailAccount.objects.get(pk=self.acc.pk))
                self.assertIn('Увійти через Microsoft', str(e.exception))
        deliver.assert_called_once()                      # повідомлення власнику — один раз
        self.acc.refresh_from_db()
        self.assertEqual(self.acc.oauth_refresh_token, '')   # не питати Microsoft щохвилини
        self.assertIn('Увійти через Microsoft', self.acc.oauth_error)

    def test_explain(self):
        self.assertIn('прострочений', microsoft.explain('invalid_client', 'AADSTS7000222: secret expired'))
        self.assertIn('Grant admin consent', microsoft.explain('invalid_grant', 'AADSTS65001: consent'))
        self.assertIn('Redirect URIs', microsoft.explain('invalid_request', 'AADSTS50011: redirect mismatch'))


class SignInTests(Base):
    def request(self):
        r = RequestFactory().get('/', HTTP_HOST='sevskiy.minerva-bi.com', secure=True)
        r.user, r.session = self.user, {}
        return r

    def test_start_url_and_state(self):
        r = self.request()
        url = microsoft.start(r, self.acc, server=True, move=True)
        q = parse_qs(urlparse(url).query)
        self.assertTrue(url.startswith('https://login.microsoftonline.com/common/oauth2/v2.0/authorize?'))
        self.assertEqual(q['client_id'], ['client-123'])
        self.assertEqual(q['login_hint'], [ADDR])
        self.assertEqual(q['redirect_uri'],
                         ['https://sevskiy.minerva-bi.com/admin/email_assistant/emailaccount/microsoft/callback/'])
        self.assertIn('offline_access', q['scope'][0])
        self.assertIsNone(microsoft.take_state(r, 'wrong'))             # чужий state — ні (і одноразово)
        url = microsoft.start(r, self.acc)
        state = parse_qs(urlparse(url).query)['state'][0]
        self.assertEqual(microsoft.take_state(r, state)['account'], self.acc.pk)
        self.assertIsNone(microsoft.take_state(r, state))

    def test_finish_moves_mailbox_to_microsoft(self):
        self.message(7)
        self.message(8, folder='Gesendete Objekte', ftype='sent')
        r = self.request()
        saved = {'account': self.acc.pk, 'server': True, 'move': True}
        with mock.patch('requests.post', return_value=ok_token()):
            res = microsoft.finish(r, 'CODE', saved)
        acc = EmailAccount.objects.get(pk=self.acc.pk)
        self.assertEqual((res['who'], res['moved'], res['server_set']), (ADDR, 2, True))
        self.assertEqual((acc.auth_method, acc.imap_host, acc.smtp_host, acc.smtp_port, acc.smtp_use_tls),
                         ('microsoft', 'outlook.office365.com', 'smtp.office365.com', 587, True))
        self.assertEqual(acc.imap_folder_sent, 'Sent Items')
        self.assertEqual((acc.oauth_access_token, acc.oauth_refresh_token, acc.oauth_account), ('AT-1', 'RT-1', ADDR))
        self.assertFalse(EmailMessage.objects.filter(account=acc, imap_uid__gt=0).exists())

    def test_imap_client_connects_with_microsoft(self):
        self.connect()
        conn = mock.Mock()
        with mock.patch('imaplib.IMAP4_SSL', return_value=conn) as cls:
            from .imap_client import IMAPClient
            with IMAPClient(self.acc):
                pass
        cls.assert_called_once_with('outlook.office365.com', 993, timeout=90)
        self.assertEqual(conn.authenticate.call_args.args[0], 'XOAUTH2')

    def test_imap_refusal_has_a_hint_and_closes_the_connection(self):
        self.connect()
        conn = mock.Mock()
        conn.authenticate.side_effect = imaplib.IMAP4.error(b'AUTHENTICATE failed.')
        with mock.patch('imaplib.IMAP4_SSL', return_value=conn):
            from .imap_client import IMAPClient
            with self.assertRaises(imaplib.IMAP4.error) as e:
                IMAPClient(self.acc).connect()
        self.assertIn('Manage email apps', str(e.exception))
        conn.logout.assert_called_once()

    def test_smtp_client_sends_with_microsoft(self):
        self.connect()
        conn = mock.Mock()
        conn.docmd.return_value = (235, b'ok')
        with mock.patch('smtplib.SMTP', return_value=conn), \
                mock.patch('email_assistant.imap_client.IMAPClient') as imap:
            from .smtp_client import SMTPClient
            r = SMTPClient(self.acc).send(['kunde@example.com'], 'Test', 'Hallo')
        self.assertTrue(r['ok'], r)
        conn.starttls.assert_called_once()
        conn.login.assert_not_called()
        conn.sendmail.assert_called_once()
        # Exchange сам кладе лист у «Sent Items» — Minerva другої копії не дописує
        imap.assert_not_called()

    def test_smtp_client_explains_disabled_smtp_auth(self):
        self.connect()
        conn = mock.Mock()
        conn.docmd.return_value = (535, b'5.7.139 Authentication unsuccessful, SmtpClientAuthentication is disabled '
                                        b'for the Tenant.')
        with mock.patch('smtplib.SMTP', return_value=conn):
            from .smtp_client import SMTPClient
            r = SMTPClient(self.acc).send(['kunde@example.com'], 'Test', 'Hallo')
        self.assertFalse(r['ok'])
        self.assertIn('всієї організації', r['error'])


class ServerMoveTests(Base):
    def test_old_messages_stay_in_inbox_and_new_server_uids_are_not_skipped(self):
        from .sync import save_message
        from .views import _build_qs
        old = self.message(5)
        server_move.move(self.acc, 'imap.ionos.de')
        old.refresh_from_db()
        self.assertEqual((old.imap_uid, old.imap_folder_name), (0, f'old:{old.pk}'))
        self.assertIn(old, _build_qs(self.acc, 'inbox'))           # історія — у тих самих Вхідних

        data = {'uid': 5, 'message_id': '<new@x>', 'in_reply_to': '', 'subject': 'Новий', 'from_email': 'a@b.de',
                'from_name': '', 'to_emails': [ADDR], 'cc_emails': [], 'body_text': 'x', 'body_html': '',
                'attachments': [], 'is_read': False, 'sent_at': timezone.now()}
        new = save_message(self.acc, data, 'INBOX', 'inbox')        # той самий UID 5 на новому сервері — новий лист
        self.assertIsNotNone(new)

        moved = dict(data, uid=1, message_id='<m5@x>')               # старий лист, перенесений на новий сервер
        self.assertIsNone(save_message(self.acc, moved, 'INBOX', 'inbox'))
        old.refresh_from_db()
        self.assertEqual((old.imap_uid, old.imap_folder_name), (1, 'INBOX'))
        self.assertEqual(EmailMessage.objects.filter(account=self.acc, message_id='<m5@x>').count(), 1)

    def test_server_actions_skip_history(self):
        from .originals import on_server
        old = self.message(9)
        server_move.move(self.acc)
        old.refresh_from_db()
        self.assertFalse(on_server(old))


class AdminTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.url = f'/admin/email_assistant/emailaccount/{self.acc.pk}/change/'

    def form_data(self, **over):
        data = {'user': self.user.pk, 'email_address': ADDR, 'display_name': '', 'is_active': 'on', 'is_primary': 'on',
                'auth_method': 'password', 'imap_host': 'imap.ionos.de', 'imap_port': 993, 'imap_use_ssl': 'on',
                'imap_username': ADDR, 'imap_password': '', 'imap_folder_inbox': 'INBOX',
                'imap_folder_sent': 'Gesendete Objekte', 'sync_days_back': 30, 'sync_interval_minutes': 2,
                'sync_limit': 200, 'smtp_host': 'smtp.ionos.de', 'smtp_port': 587, 'smtp_use_tls': 'on',
                'smtp_username': ADDR, 'smtp_password': '', 'signature': '', 'signature_position': 'after_reply'}
        data.update(over)
        return data

    def test_card_shows_the_microsoft_block(self):
        page = self.client.get(self.url)
        for text in ('🔑 Вхід у скриньку', 'Увійти через Microsoft', 'IMAP.AccessAsUser.All',
                     '/admin/email_assistant/emailaccount/microsoft/callback/', 'Підставити сервери Microsoft 365'):
            self.assertContains(page, text)
        self.assertNotContains(page, 'secret-xyz')

    def test_new_microsoft_mailbox_needs_no_password(self):
        r = self.client.post('/admin/email_assistant/emailaccount/add/', self.form_data(
            auth_method='microsoft', email_address='team@sevskiy.de', imap_username='', smtp_username=''))
        self.assertEqual(r.status_code, 302, getattr(r, 'context', None) and r.context['adminform'].form.errors)
        acc = EmailAccount.objects.get(email_address='team@sevskiy.de')
        self.assertEqual((acc.imap_username, acc.smtp_username), ('team@sevskiy.de', 'team@sevskiy.de'))
        r = self.client.post('/admin/email_assistant/emailaccount/add/', self.form_data(email_address='x@sevskiy.de'))
        self.assertContains(r, 'Вкажіть пароль')

    def test_changing_the_server_keeps_old_messages_as_history(self):
        self.message(3)
        r = self.client.post(self.url, self.form_data(imap_host='imap.gmx.net'))
        self.assertEqual(r.status_code, 302)
        self.assertFalse(EmailMessage.objects.filter(account=self.acc, imap_uid__gt=0).exists())
        self.acc.refresh_from_db()
        self.assertEqual(self.acc.imap_password, 'old')               # порожнє поле — збережений пароль

    def test_full_sign_in_flow(self):
        self.message(4)
        r = self.client.post(f'/admin/email_assistant/emailaccount/{self.acc.pk}/microsoft/start/',
                             {'server': '1', 'move': '1'})
        self.assertTrue(r['Location'].startswith('https://login.microsoftonline.com/'))
        state = parse_qs(urlparse(r['Location']).query)['state'][0]
        listing = mock.MagicMock()
        listing.__enter__.return_value.list_folders.return_value = [
            {'name': 'Gesendete Elemente', 'path': 'Gesendete Elemente', 'special': '\\Sent'}]
        with mock.patch('requests.post', return_value=ok_token()), \
                mock.patch('email_assistant.imap_client.IMAPClient', return_value=listing):
            r = self.client.get('/admin/email_assistant/emailaccount/microsoft/callback/',
                                {'code': 'C', 'state': state}, follow=True)
        self.assertContains(r, 'підключена через Microsoft')
        self.assertContains(r, 'IMAP працює')
        acc = EmailAccount.objects.get(pk=self.acc.pk)
        self.assertEqual((acc.auth_method, acc.imap_folder_sent), ('microsoft', 'Gesendete Elemente'))
        self.assertFalse(EmailMessage.objects.filter(account=acc, imap_uid__gt=0).exists())

    def test_callback_without_own_state_changes_nothing(self):
        with mock.patch('requests.post') as post:
            r = self.client.get('/admin/email_assistant/emailaccount/microsoft/callback/',
                                {'code': 'C', 'state': 'forged'}, follow=True)
        post.assert_not_called()
        self.assertContains(r, 'почніть ще раз')
        self.assertEqual(EmailAccount.objects.get(pk=self.acc.pk).auth_method, 'password')

    def test_start_needs_post_and_own_mailbox(self):
        self.assertEqual(self.client.get(f'/admin/email_assistant/emailaccount/{self.acc.pk}/microsoft/start/')
                         .status_code, 403)
        other = User.objects.create_user('kolega', 'k@example.com', 'p', is_staff=True)
        self.client.force_login(other)
        r = self.client.post(f'/admin/email_assistant/emailaccount/{self.acc.pk}/microsoft/start/', {})
        self.assertEqual(r.status_code, 403)

    def test_keys_only_for_admin(self):
        from calendar_app.models import CalendarSyncSettings
        url = '/admin/email_assistant/emailaccount/microsoft/keys/'
        r = self.client.post(url, json.dumps({'client_id': 'new-id', 'secret': '', 'tenant': ''}),
                             content_type='application/json')
        self.assertTrue(r.json()['ok'])
        s = CalendarSyncSettings.get()
        self.assertEqual((s.ms_client_id, s.ms_client_secret, s.ms_tenant), ('new-id', 'secret-xyz', 'common'))
        other = User.objects.create_user('kolega', 'k@example.com', 'p', is_staff=True)
        self.client.force_login(other)
        r = self.client.post(url, json.dumps({'client_id': 'evil'}), content_type='application/json')
        self.assertEqual(r.status_code, 403)

    def test_check_uses_microsoft_sign_in(self):
        self.connect()
        ok = {'ok': True, 'steps': [(True, 'x')], 'hint': ''}
        with mock.patch('core.smtp_utf8.check_imap', return_value=ok) as imap, \
                mock.patch('core.smtp_utf8.check_smtp', return_value=ok) as smtp:
            r = self.client.post(f'/admin/email_assistant/emailaccount/{self.acc.pk}/check/', json.dumps({
                'auth_method': 'microsoft', 'imap_host': 'outlook.office365.com', 'imap_port': 993,
                'imap_use_ssl': True, 'smtp_host': 'smtp.office365.com', 'smtp_port': 587, 'smtp_use_tls': True}),
                content_type='application/json')
        self.assertTrue(r.json()['ok'])
        self.assertEqual(imap.call_args.kwargs['auth_label'], 'Microsoft')
        self.assertTrue(callable(smtp.call_args.kwargs['auth']))

    def test_disconnect(self):
        self.connect()
        r = self.client.post(f'/admin/email_assistant/emailaccount/{self.acc.pk}/microsoft/disconnect/')
        self.assertEqual(r.status_code, 302)
        acc = EmailAccount.objects.get(pk=self.acc.pk)
        self.assertEqual((acc.auth_method, acc.oauth_refresh_token), ('password', ''))


class ShopMailTests(Base):
    def test_shop_mail_from_microsoft_mailbox(self):
        from shop import mail, site_mail
        from shop.models import Shop
        self.connect()
        shop = Shop.objects.create(name='Sevskiy', slug='sevskiy', mail_sender=self.acc, site_mail_managed=True)
        cfg = mail.smtp_settings(shop)
        self.assertEqual(cfg['oauth_account'].pk, self.acc.pk)
        with override_settings(SHOP_MAIL_BACKEND=''):
            backend = mail._connection(cfg)
        self.assertIsInstance(backend, microsoft.EmailBackend)
        self.assertEqual((backend.username, backend.password), ('', ''))
        self.assertIn('Microsoft', site_mail.problem(shop))
        with mock.patch('shop.site_mail.key_is_bound', return_value=True):
            self.assertFalse(site_mail.public_config(shop)['managed'])  # пароля сайту не віддаємо — його немає
            EmailAccount.objects.filter(pk=self.acc.pk).update(auth_method='password')
            shop = Shop.objects.get(pk=shop.pk)
            self.assertTrue(site_mail.public_config(shop)['managed'])   # скринька з паролем — як раніше
