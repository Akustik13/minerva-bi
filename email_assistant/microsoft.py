"""🔑 Скринька Microsoft 365 / Outlook.com — вхід через Microsoft (OAuth 2.0), IMAP і SMTP через XOAUTH2.

Microsoft не приймає пароль для IMAP (Exchange Online — з кінця 2022, Outlook.com — з осені 2024), а пароль для
SMTP вимикає за замовчуванням з кінця 2026. Тому скринька з `EmailAccount.auth_method = microsoft`:

- «🔑 Увійти через Microsoft» у картці скриньки (`start` → сторінка входу Microsoft → `finish`): токени —
  у полях `oauth_*` скриньки, лише на сервері; хто увійшов — `oauth_account` (з id_token);
- `access_token` — дійсний токен, коли закінчується — новий за refresh-токеном (рядок скриньки під
  `select_for_update`: два процеси не оновлюють одночасно); Microsoft відмовив (`invalid_grant`: пароль змінено,
  доступ відкликано, 90 днів без роботи) → `oauth_error` + одне повідомлення власнику («увійдіть знову»);
- `imap_login` / `smtp_login` — для будь-якої скриньки: пароль (core/smtp_utf8.py) або XOAUTH2;
  ними користуються `IMAPClient.connect`, `SMTPClient.send`, перевірка в картці, пошта магазину.

Ключі застосунку — ті самі, що для Outlook-календаря (`calendar_app.CalendarSyncSettings`: Application (client) ID,
Client Secret, tenant): один застосунок у Microsoft Entra, ще дві дозволи (IMAP.AccessAsUser.All, SMTP.Send)
і ще одна адреса повернення (`redirect_uri`).
"""
from __future__ import annotations

import base64
import datetime
import hmac
import json
import logging
import secrets
import time
from urllib.parse import urlencode

import requests
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger('email_assistant')

SCOPES = ('openid email offline_access '
          'https://outlook.office.com/IMAP.AccessAsUser.All https://outlook.office.com/SMTP.Send')
PERMISSIONS = ('IMAP.AccessAsUser.All', 'SMTP.Send', 'offline_access', 'openid', 'email')
SERVER = {'imap_host': 'outlook.office365.com', 'imap_port': 993, 'imap_use_ssl': True,
          'smtp_host': 'smtp.office365.com', 'smtp_port': 587, 'smtp_use_tls': True, 'smtp_use_ssl': False}
MICROSOFT_HOSTS = ('office365.com', 'outlook.com', 'office.com', 'outlook.cloud.microsoft')
SENT_FOLDERS = ('Sent Items', 'Gesendete Elemente', 'Надіслані', 'Отправленные', 'Éléments envoyés')

STATE_KEY = 'mail_ms_oauth'
STATE_TTL = 15 * 60          # секунд: стільки чекаємо повернення зі сторінки входу Microsoft
REFRESH_BEFORE = 120         # секунд до кінця дії — уже брати новий токен
TIMEOUT = 20

RELOGIN = ('Вхід Microsoft для цієї скриньки закінчився — відкрийте картку скриньки (Email → Акаунти) '
           'і натисніть «🔑 Увійти через Microsoft» ще раз.')
NOT_CONNECTED = 'Скринька ще не підключена до Microsoft — «🔑 Увійти через Microsoft» у картці скриньки.'
NO_KEYS = ('Ключі застосунку Microsoft ще не вписано (Application ID і Client Secret) — їх вписує адміністратор '
           'у картці скриньки або в «🔗 Календарі → 🔄 Повне → Ключі».')
IMAP_HINT = ('Microsoft не пустив по IMAP. Перевірте: для скриньки увімкнено IMAP (Microsoft 365 admin center → '
             'Users → Active users → користувач → Mail → Manage email apps → IMAP); у застосунку Microsoft Entra '
             'є дозвіл IMAP.AccessAsUser.All; ви увійшли тим акаунтом Microsoft, який має доступ до цієї скриньки '
             '(логін IMAP — її адреса).')
SMTP_HINT = ('Microsoft не пустив по SMTP. Для скриньки має бути увімкнено Authenticated SMTP (Microsoft 365 admin '
             'center → Users → Active users → користувач → Mail → Manage email apps → Authenticated SMTP), '
             'а в застосунку Microsoft Entra — дозвіл SMTP.Send.')
SMTP_DISABLED_HINT = ('У Microsoft 365 вимкнено Authenticated SMTP для {where}: адміністратор Microsoft 365 → Users → '
                      'Active users → користувач → Mail → Manage email apps → ✓ Authenticated SMTP '
                      '(для всієї фірми — Exchange admin center → Settings → Mail flow → зняти «Turn off SMTP AUTH»).')


class MicrosoftError(Exception):
    """Зрозуміла людині причина, чому вхід Microsoft не вдався."""


# ── ключі застосунку ────────────────────────────────────────────────────────
def settings():
    from calendar_app.models import CalendarSyncSettings
    return CalendarSyncSettings.get()


def configured() -> bool:
    s = settings()
    return bool(s.ms_client_id and s.ms_client_secret)


def _base(s) -> str:
    return f"https://login.microsoftonline.com/{(s.ms_tenant or 'common').strip() or 'common'}/oauth2/v2.0"


def redirect_uri(request) -> str:
    return request.build_absolute_uri(reverse('admin:emailaccount_ms_callback'))


def is_microsoft(account) -> bool:
    return getattr(account, 'auth_method', '') == 'microsoft'


def is_microsoft_host(host) -> bool:
    host = (host or '').strip().lower()
    return any(host == h or host.endswith('.' + h) for h in MICROSOFT_HOSTS)


def login_name(account, smtp=False) -> str:
    """Чия скринька: логін IMAP / SMTP, інакше адреса (спільна скринька — її адреса, токен — людини з доступом)."""
    first = account.smtp_username if smtp else account.imap_username
    return (first or account.imap_username or account.email_address or '').strip()


# ── вхід через Microsoft ────────────────────────────────────────────────────
def start(request, account, *, server=True, move=False) -> str:
    """Адреса сторінки входу Microsoft. server — підставити сервери Microsoft 365; move — скринька переїхала
    (листи з попереднього сервера — історією, email_assistant/server_move.py). Рішення — у сесії до повернення."""
    if not configured():
        raise MicrosoftError(NO_KEYS)
    s = settings()
    state = secrets.token_urlsafe(24)
    request.session[STATE_KEY] = {'state': state, 'account': account.pk, 'user': request.user.pk,
                                  'server': bool(server), 'move': bool(move), 'at': int(time.time())}
    params = {'client_id': s.ms_client_id.strip(), 'redirect_uri': redirect_uri(request), 'response_type': 'code',
              'response_mode': 'query', 'scope': SCOPES, 'state': state, 'prompt': 'select_account'}
    hint = login_name(account)
    if hint and '@' in hint:
        params['login_hint'] = hint
    return _base(s) + '/authorize?' + urlencode(params)


def take_state(request, state: str):
    """Збережений `start` для цього браузера й людини (одноразово), інакше None."""
    saved = request.session.pop(STATE_KEY, None)
    if not isinstance(saved, dict) or not state:
        return None
    if not hmac.compare_digest(str(saved.get('state') or ''), str(state)):
        return None
    if saved.get('user') != request.user.pk or time.time() - int(saved.get('at') or 0) > STATE_TTL:
        return None
    return saved


def finish(request, code: str, saved: dict) -> dict:
    """Обмін коду на токени → скринька. → {account, who, moved, server_set, other_account}."""
    from email_assistant.models import EmailAccount
    from email_assistant import server_move
    body = _token({'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri(request)})
    who = _who(body.get('id_token'))
    moved, server_set = 0, False
    with transaction.atomic():
        acc = EmailAccount.objects.select_for_update().get(pk=saved['account'])
        if saved.get('server') and not is_microsoft_host(acc.imap_host):
            if saved.get('move'):
                moved = server_move.move(acc, acc.imap_host)
            for field, value in SERVER.items():
                setattr(acc, field, value)
            if (acc.imap_folder_sent or '').strip().lower() in ('gesendete objekte', 'sent', ''):
                acc.imap_folder_sent = 'Sent Items'
            server_set = True
        if not acc.imap_username:
            acc.imap_username = acc.email_address
        if not acc.smtp_username:
            acc.smtp_username = acc.imap_username or acc.email_address
        acc.auth_method = EmailAccount.AUTH_MICROSOFT
        _store(acc, body)
        acc.oauth_account = who[:254]
        acc.oauth_connected_at = timezone.now()
        acc.oauth_error = ''
        acc.save()
    other = bool(who) and who.lower() != login_name(acc).lower()
    logger.info('Mailbox %s connected to Microsoft as %s (moved %s)', acc.pk, who, moved)
    return {'account': acc, 'who': who, 'moved': moved, 'server_set': server_set, 'other_account': other}


def after_connect(account) -> dict:
    """Одразу після входу: увійти по IMAP, знайти «Надіслані» (\\Sent; у німецькій скриньці — «Gesendete Elemente»).
    → {ok, folders, sent} або {ok: False, error}."""
    from email_assistant.imap_client import IMAPClient
    from email_assistant.models import EmailAccount
    try:
        with IMAPClient(account) as imap:
            folders = imap.list_folders()
    except Exception as e:  # noqa: BLE001 — показати людині, а не впасти
        return {'ok': False, 'error': _text(e)[:600]}
    sent = next((f['name'] for f in folders if f.get('special') == '\\Sent'), '')
    if not sent:
        wanted = {n.lower() for n in SENT_FOLDERS}
        sent = next((f['name'] for f in folders if (f.get('path') or f['name']).lower() in wanted), '')
    if sent and sent != account.imap_folder_sent:
        EmailAccount.objects.filter(pk=account.pk).update(imap_folder_sent=sent)
        account.imap_folder_sent = sent
    return {'ok': True, 'folders': len(folders), 'sent': sent}


def disconnect(account) -> None:
    """«Від'єднати Microsoft»: токени геть, вхід — знову паролем."""
    from email_assistant.models import EmailAccount
    EmailAccount.objects.filter(pk=account.pk).update(
        auth_method=EmailAccount.AUTH_PASSWORD, oauth_access_token='', oauth_refresh_token='',
        oauth_expires_at=None, oauth_error='')
    account.auth_method = EmailAccount.AUTH_PASSWORD
    account.oauth_access_token = account.oauth_refresh_token = account.oauth_error = ''
    account.oauth_expires_at = None


def _token(data: dict) -> dict:
    s = settings()
    if not (s.ms_client_id and s.ms_client_secret):
        raise MicrosoftError(NO_KEYS)
    payload = {**data, 'client_id': s.ms_client_id.strip(), 'client_secret': s.ms_client_secret.strip(),
               'scope': SCOPES}
    try:
        r = requests.post(_base(s) + '/token', data=payload, timeout=TIMEOUT)
    except requests.RequestException:
        raise MicrosoftError("Немає зв'язку з сервером входу Microsoft (login.microsoftonline.com).")
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code == 200 and body.get('access_token'):
        return body
    raise MicrosoftError(explain(body.get('error', ''), body.get('error_description', ''), r.status_code))


def explain(error: str, description: str = '', status=None) -> str:
    """Відмова Microsoft людською мовою (код AADSTS… лишається в кінці — його шукати в документації Microsoft)."""
    text = (description or '').strip().splitlines()[0][:300] if description else ''
    code = text.split(':', 1)[0] if text.startswith('AADSTS') else ''
    known = {
        'AADSTS7000215': 'Client Secret застосунку не підходить — вставте значення секрету (Value), а не його ID.',
        'AADSTS7000222': 'Client Secret застосунку прострочений — створіть новий у Microsoft Entra '
                         '(Certificates & secrets) і вставте в ключі Microsoft.',
        'AADSTS700016': 'Застосунок з цим Application (client) ID не знайдено в цій організації — перевірте ID '
                        'і «Microsoft tenant» (common або ID / домен вашої організації).',
        'AADSTS65001': 'Потрібна згода адміністратора Microsoft 365 на дозволи застосунку (Microsoft Entra → '
                       'App registrations → застосунок → API permissions → Grant admin consent).',
        'AADSTS65004': 'Вхід скасовано: дозволи застосунку не підтверджено.',
        'AADSTS50011': 'Адреса повернення не збігається — додайте в застосунку Microsoft Entra (Authentication → '
                       'Web → Redirect URIs) адресу, показану в картці скриньки.',
        'AADSTS50020': 'Цей акаунт Microsoft не з організації застосунку — увійдіть робочим акаунтом або '
                       'поставте tenant «common» і дозвольте акаунти інших організацій.',
        'AADSTS70008': RELOGIN, 'AADSTS700082': RELOGIN, 'AADSTS50173': RELOGIN, 'AADSTS50076': RELOGIN,
        'AADSTS50079': RELOGIN,
    }
    if code in known:
        return f'{known[code]} ({code})'
    if error == 'invalid_grant':
        return RELOGIN
    if error == 'invalid_client':
        return 'Ключі застосунку Microsoft не підходять (Application ID або Client Secret).' + (f' {text}' if text else '')
    if error == 'access_denied':
        return 'Вхід через Microsoft скасовано.' + (f' {text}' if text else '')
    return f'Microsoft відмовив: {text or error or f"HTTP {status}"}'


def _store(acc, body: dict) -> None:
    acc.oauth_access_token = body['access_token']
    if body.get('refresh_token'):
        acc.oauth_refresh_token = body['refresh_token']
    acc.oauth_expires_at = timezone.now() + datetime.timedelta(seconds=max(60, int(body.get('expires_in') or 3600)))


def _who(id_token) -> str:
    """Хто увійшов — з id_token (отримано напряму від Microsoft по HTTPS разом із секретом застосунку)."""
    try:
        part = (id_token or '').split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except (IndexError, ValueError, TypeError):
        return ''
    return str(claims.get('preferred_username') or claims.get('email') or claims.get('upn') or '')


# ── дійсний токен ───────────────────────────────────────────────────────────
def _fresh(acc, now) -> bool:
    return bool(acc.oauth_access_token and acc.oauth_expires_at
                and acc.oauth_expires_at > now + datetime.timedelta(seconds=REFRESH_BEFORE))


def access_token(account) -> str:
    """Дійсний токен доступу скриньки; закінчується — новий за refresh-токеном. MicrosoftError — не вдалося."""
    from email_assistant.models import EmailAccount
    now = timezone.now()
    if _fresh(account, now):
        return account.oauth_access_token
    if not account.pk:
        raise MicrosoftError(NOT_CONNECTED)
    failure = None
    with transaction.atomic():
        row = EmailAccount.objects.select_for_update().get(pk=account.pk)
        if _fresh(row, now):          # інший процес щойно оновив
            body = None
        elif not row.oauth_refresh_token:
            failure = row.oauth_error or (RELOGIN if row.oauth_connected_at else NOT_CONNECTED)
            body = None
        else:
            try:
                body = _token({'grant_type': 'refresh_token', 'refresh_token': row.oauth_refresh_token})
            except MicrosoftError as e:
                failure, body = str(e), None
            if body is not None:
                _store(row, body)
                row.oauth_error = ''
                row.save(update_fields=['oauth_access_token', 'oauth_refresh_token', 'oauth_expires_at',
                                        'oauth_error'])
    if failure:
        _record_failure(account, failure)
        raise MicrosoftError(failure)
    for f in ('oauth_access_token', 'oauth_refresh_token', 'oauth_expires_at', 'oauth_error'):
        setattr(account, f, getattr(row, f))
    return row.oauth_access_token


def _record_failure(account, text: str) -> None:
    """Вхід скінчився (RELOGIN) — refresh-токен більше не підходить: не питати Microsoft щохвилини й один раз
    повідомити власника скриньки. Мережа / ключі — лише текст помилки в картці."""
    from email_assistant.models import EmailAccount
    fields = {'oauth_error': text[:500]}
    relogin = text == RELOGIN or text.startswith(RELOGIN[:40])
    if relogin:
        fields.update(oauth_refresh_token='', oauth_access_token='')
    first = EmailAccount.objects.filter(pk=account.pk).exclude(oauth_error=text[:500]).update(**fields)
    for k, v in fields.items():
        setattr(account, k, v)
    if relogin and first:
        _notify_relogin(account)


def _notify_relogin(account) -> None:
    try:
        from agent.notify import deliver
        from email_assistant.followups import _absolute
        link = _absolute(reverse('admin:email_assistant_emailaccount_change', args=[account.pk]))
        deliver(account.user, {
            'subject': f'⚠️ Пошта {account.email_address}: увійдіть через Microsoft ще раз',
            'head': f'⚠️ Minerva більше не може читати й надсилати пошту {account.email_address}',
            'lines': ['Microsoft завершив вхід (змінено пароль, відкликано доступ або довго не було роботи).',
                      'Відкрийте картку скриньки й натисніть «🔑 Увійти через Microsoft».'],
            'summary': '', 'link': link}, 'Відкрити скриньку')
    except Exception as e:  # noqa: BLE001 — повідомлення не має ламати синхронізацію
        logger.warning('mail relogin notice %s: %s', account.pk, e)


# ── IMAP / SMTP ─────────────────────────────────────────────────────────────
def sasl(user: str, token: str) -> str:
    """XOAUTH2 (Google / Microsoft): user=<адреса>^Aauth=Bearer <токен>^A^A."""
    return f'user={user}\x01auth=Bearer {token}\x01\x01'


def imap_xoauth(conn, account) -> None:
    import imaplib
    auth = sasl(login_name(account), access_token(account))
    try:
        conn.authenticate('XOAUTH2', lambda _challenge: auth.encode('utf-8'))
    except imaplib.IMAP4.error as e:
        raise imaplib.IMAP4.error(f'{_text(e)} — {IMAP_HINT}') from None


def smtp_xoauth(conn, account) -> None:
    import smtplib
    auth = base64.b64encode(sasl(login_name(account, smtp=True), access_token(account)).encode('utf-8')).decode()
    conn.ehlo_or_helo_if_needed()
    code, resp = conn.docmd('AUTH', 'XOAUTH2 ' + auth)
    if code == 334:                 # сервер віддав опис помилки (base64 JSON) і чекає порожній рядок
        code, resp = conn.docmd('')
    if code in (235, 503):
        return
    raise smtplib.SMTPAuthenticationError(code, resp)


def imap_login(conn, account) -> None:
    """Вхід IMAP скриньки: Microsoft — XOAUTH2, інакше пароль (UTF-8, core/smtp_utf8.py)."""
    if is_microsoft(account):
        return imap_xoauth(conn, account)
    from core.smtp_utf8 import imap_login as password_login
    return password_login(conn, account.imap_username, account.imap_password)


def smtp_login(conn, account) -> None:
    if is_microsoft(account):
        return smtp_xoauth(conn, account)
    from core.smtp_utf8 import smtp_login as password_login
    return password_login(conn, account.smtp_username, account.smtp_password)


def smtp_hint(error) -> str:
    """Підказка до відмови SMTP Microsoft (535 5.7.139 …)."""
    text = _text(getattr(error, 'smtp_error', error))
    if 'SmtpClientAuthentication is disabled' in text:
        return SMTP_DISABLED_HINT.format(where='цієї скриньки' if 'Mailbox' in text else 'всієї організації')
    return SMTP_HINT


def _text(value) -> str:
    if isinstance(value, Exception) and value.args:
        value = value.args[0]
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    return str(value or '')


# ── пошта магазину (Django EmailMessage) ────────────────────────────────────
from core.smtp_utf8 import EmailBackend as _PasswordBackend  # noqa: E402


class EmailBackend(_PasswordBackend):
    """Django SMTP-бекенд для скриньки Microsoft: з'єднання як звичайно, вхід — XOAUTH2 (shop/mail.py)."""

    def __init__(self, *args, oauth_account=None, **kwargs):
        self.oauth_account = oauth_account
        kwargs['username'], kwargs['password'] = '', ''   # без паролю: Django не викличе login()
        super().__init__(*args, **kwargs)

    def open(self):
        opened = super().open()
        if opened and self.connection is not None and self.oauth_account is not None:
            try:
                smtp_xoauth(self.connection, self.oauth_account)
            except Exception:
                self.close()
                if not self.fail_silently:
                    raise
                return False
        return opened
