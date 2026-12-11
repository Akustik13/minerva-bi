"""🔑 Картка скриньки: вхід через Microsoft 365 / Outlook (email_assistant/microsoft.py).

Блок «🔑 Вхід у скриньку» — стан підключення, ключі застосунку (адміністратор), як підготувати застосунок
у Microsoft Entra, «🔑 Увійти через Microsoft» (галочки «Підставити сервери Microsoft 365» і «🚚 Скринька
переїхала») і «Від'єднати». Дії — POST окремою формою в <body> (картка — сама форма адмінки).
"""
from __future__ import annotations

import json
import threading

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from . import microsoft
from .models import EmailAccount

_local = threading.local()      # запит картки — щоб readonly-поле знало людину й адресу сайту


def remember(request) -> None:
    _local.request = request


def _request():
    return getattr(_local, 'request', None)


def change_url(account) -> str:
    return reverse('admin:email_assistant_emailaccount_change', args=[account.pk])


# ── блок у картці ───────────────────────────────────────────────────────────
def panel(model_admin, obj) -> str:
    request = _request()
    can_change = bool(request and obj and obj.pk and model_admin.has_change_permission(request, obj))
    from core.utils import is_minerva_admin
    admin = bool(request and is_minerva_admin(request.user))
    ready = microsoft.configured()
    redirect = microsoft.redirect_uri(request) if request else ''
    return format_html(
        '{}<div id="ms-box" data-start="{}" data-disconnect="{}" data-keys="{}">{}{}{}{}</div>{}',
        mark_safe(_CSS),
        reverse('admin:emailaccount_ms_start', args=[obj.pk]) if obj and obj.pk else '',
        reverse('admin:emailaccount_ms_disconnect', args=[obj.pk]) if obj and obj.pk else '',
        reverse('admin:emailaccount_ms_keys'),
        _state(obj),
        _keys_block(ready, admin),
        _actions(obj, ready, can_change),
        _guide(redirect),
        mark_safe('<script>' + _JS + '</script>'),   # сталий текст, без даних
    )


def _state(obj) -> str:
    if obj is None or not obj.pk:
        return format_html('<p class="help">{}</p>',
                           'Спершу збережіть скриньку (адреса пошти), потім тут з’явиться «🔑 Увійти через Microsoft».')
    if not microsoft.is_microsoft(obj) and not obj.oauth_refresh_token:
        return format_html('<p>{}</p>', 'Вхід паролем. Скринька Microsoft 365 / Outlook.com — «🔑 Увійти через Microsoft» нижче.')
    if obj.oauth_error:
        return format_html('<p style="color:var(--err,#e53935)">⚠️ {}</p>', obj.oauth_error)
    if obj.oauth_refresh_token:
        when = date_format(timezone.localtime(obj.oauth_connected_at), 'd.m.Y H:i') if obj.oauth_connected_at else ''
        mine = microsoft.login_name(obj)
        other = obj.oauth_account and obj.oauth_account.lower() != mine.lower()
        return format_html(
            '<p>✅ Підключено через Microsoft{}{}.{}</p>',
            format_html(' — увійшли як <b translate="no">{}</b>', obj.oauth_account) if obj.oauth_account else '',
            f' · з {when}' if when else '',
            format_html(' <span class="help">Скринька <span translate="no">{}</span> — інша адреса: '
                        'Microsoft дасть доступ, лише якщо цей акаунт має права на неї (спільна скринька).</span>',
                        mine) if other else '')
    return format_html('<p>{}</p>', microsoft.NOT_CONNECTED)


def _keys_block(ready: bool, admin: bool) -> str:
    if ready and not admin:
        return ''
    s = microsoft.settings()
    from core.secrets import placeholder
    head = ('✓ Ключі застосунку Microsoft вписано (ті самі, що для Outlook-календаря).' if ready
            else '⚠️ Ключі застосунку Microsoft ще не вписано.')
    if not admin:
        return format_html('<p class="help">{} {}</p>', head, 'Їх вписує адміністратор Minerva.')
    return format_html(
        '<details{} style="margin:6px 0"><summary>🔐 {}</summary>'
        '<div class="ms-keys">'
        '<label for="ms-cid">Application (client) ID</label>'
        '<input id="ms-cid" size="44" autocomplete="off" translate="no" value="{}">'
        '<label for="ms-secret">Client Secret (Value)</label>'
        '<input id="ms-secret" type="password" size="44" autocomplete="new-password" placeholder="{}">'
        '<label for="ms-tenant">Microsoft tenant</label>'
        '<input id="ms-tenant" size="44" translate="no" value="{}">'
        '</div>'
        '<p class="help">{}</p>'
        '<button type="button" class="button" id="ms-keys-btn">💾 Зберегти ключі</button> '
        '<span id="ms-keys-out" class="help"></span></details>',
        '' if ready else ' open', head, s.ms_client_id, placeholder(s.ms_client_secret, empty='значення секрету'),
        s.ms_tenant or 'common',
        'Tenant: common — і робочі акаунти Microsoft 365, і особисті Outlook.com; або ID / домен вашої організації, '
        'якщо застосунок лише для неї. Ключі спільні з «🔗 Календарі → 🔄 Повне».')


def _actions(obj, ready: bool, can_change: bool) -> str:
    if not (obj and obj.pk and can_change):
        return ''
    if not ready:
        return format_html('<p class="help">{}</p>', '«🔑 Увійти через Microsoft» — після того, як вписано ключі застосунку.')
    on_ms = microsoft.is_microsoft_host(obj.imap_host)
    from .server_move import on_server
    count = 0 if on_ms else on_server(obj)
    opts = []
    if not on_ms:
        opts.append(format_html(
            '<label class="ms-opt"><input type="checkbox" id="ms-server" checked> {}</label>',
            'Підставити сервери Microsoft 365 (outlook.office365.com:993 SSL, smtp.office365.com:587 TLS)'))
    if count:
        opts.append(format_html(
            '<label class="ms-opt"><input type="checkbox" id="ms-move" checked> 🚚 {}</label>'
            '<div class="help" style="margin:0 0 4px 22px">{}</div>',
            f'Скринька переїхала з {obj.imap_host}: {count} листів, що вже є в Minerva, лишаються як історія',
            'Нові листи — з Microsoft; лист, перенесений туди разом зі скринькою, не задвоїться. Без цієї галочки '
            'нові листи можуть не завантажитись (номери листів на новому сервері починаються знову).'))
    connected = bool(obj.oauth_refresh_token)
    return format_html(
        '<div style="margin:8px 0">{}<button type="button" class="button default" id="ms-start-btn">🔑 {}</button>{}</div>',
        format_html_join('', '{}', ((o,) for o in opts)),
        'Увійти через Microsoft ще раз' if connected or obj.oauth_error else 'Увійти через Microsoft',
        format_html(' <button type="button" class="button" id="ms-off-btn">{}</button>', 'Від’єднати Microsoft')
        if microsoft.is_microsoft(obj) else '')


def _guide(redirect: str) -> str:
    perms = ', '.join(microsoft.PERMISSIONS)
    return format_html(
        '<details style="margin-top:6px"><summary>{}</summary><ol style="margin:6px 0 0 18px;line-height:1.6">'
        '<li>{}</li>'
        '<li>{} <code translate="no" id="ms-redirect">{}</code> <button type="button" class="button" id="ms-copy">📋</button></li>'
        '<li>{} <span translate="no">{}</span> {}</li>'
        '<li>{}</li><li>{}</li><li>{}</li></ol></details>',
        'Як підготувати Microsoft 365 (один раз, робить адміністратор)',
        'entra.microsoft.com → App registrations → застосунок Outlook-календаря Minerva (або New registration, '
        '«Accounts in any organizational directory and personal Microsoft accounts»).',
        'Authentication → Web → Redirect URIs → додати:', redirect,
        'API permissions → Add a permission → Microsoft Graph → Delegated permissions:', perms,
        '→ Grant admin consent.',
        'Certificates & secrets → New client secret → скопіювати Value у «Client Secret» вище.',
        'Microsoft 365 admin center → Users → Active users → користувач → Mail → Manage email apps → '
        '✓ IMAP і ✓ Authenticated SMTP.',
        'Тут: «🔑 Увійти через Microsoft» і вхід тим акаунтом, чия це скринька; потім «🔌 Перевірити підключення».')


# Мітки адмінки Django (.aligned label) — 160 px і float: у блоці — звичайні рядки на всю ширину
_CSS = ('<style>#ms-box{max-width:780px}#ms-box label{width:auto;float:none;min-width:0;padding:0;'
        'display:inline;font-weight:normal}#ms-box .ms-opt{display:block;margin:2px 0}'
        '#ms-box .ms-keys{display:grid;grid-template-columns:max-content 1fr;gap:6px 10px;align-items:center;'
        'margin-top:8px}</style>')

_JS = r"""(function () {
  var box = document.getElementById('ms-box'); if (!box) return;
  function csrf() { return (document.querySelector('[name=csrfmiddlewaretoken]') || {}).value || ''; }
  function post(url, fields) {
    var f = document.createElement('form'); f.method = 'post'; f.action = url; f.style.display = 'none';
    fields.csrfmiddlewaretoken = csrf();
    Object.keys(fields).forEach(function (k) {
      var i = document.createElement('input'); i.type = 'hidden'; i.name = k; i.value = fields[k]; f.appendChild(i); });
    document.body.appendChild(f); f.submit();
  }
  function checked(id) { var el = document.getElementById(id); return el && el.checked ? '1' : ''; }
  var start = document.getElementById('ms-start-btn');
  if (start) start.addEventListener('click', function () {
    post(box.dataset.start, {server: checked('ms-server'), move: checked('ms-move')}); });
  var off = document.getElementById('ms-off-btn');
  if (off) off.addEventListener('click', function () {
    if (confirm('Від’єднати Microsoft? Minerva перестане читати й надсилати пошту цієї скриньки, доки не ввійти знову.'))
      post(box.dataset.disconnect, {}); });
  var copy = document.getElementById('ms-copy');
  if (copy) copy.addEventListener('click', function () {
    var t = (document.getElementById('ms-redirect') || {}).textContent || '';
    if (navigator.clipboard) navigator.clipboard.writeText(t); copy.textContent = '✓'; });
  var keys = document.getElementById('ms-keys-btn');
  if (keys) keys.addEventListener('click', async function () {
    var out = document.getElementById('ms-keys-out'); keys.disabled = true; out.textContent = '⏳';
    try {
      var r = await fetch(box.dataset.keys, {method: 'POST', credentials: 'same-origin',
        headers: {'X-CSRFToken': csrf(), 'Content-Type': 'application/json'},
        body: JSON.stringify({client_id: document.getElementById('ms-cid').value,
          secret: document.getElementById('ms-secret').value, tenant: document.getElementById('ms-tenant').value})});
      var d = await r.json();
      if (d.ok) { location.reload(); return; }
      out.textContent = '❌ ' + (d.error || r.status);
    } catch (e) { out.textContent = '❌ ' + e; } finally { keys.disabled = false; }
  });
  // Вхід через Microsoft — пароль не потрібен: поля паролів ховаються
  var how = document.getElementById('id_auth_method');
  function sync() {
    var ms = how && how.value === 'microsoft';
    ['imap_password', 'smtp_password'].forEach(function (n) {
      var row = document.querySelector('.form-row.field-' + n) || document.querySelector('.field-' + n);
      if (row) row.style.display = ms ? 'none' : ''; });
  }
  if (how) { how.addEventListener('change', sync); sync(); }
})();"""


# ── дії ─────────────────────────────────────────────────────────────────────
def _own(model_admin, request, pk):
    obj = EmailAccount.objects.filter(pk=pk).first()
    if obj is None or not model_admin.has_change_permission(request, obj):
        raise PermissionDenied
    return obj


def start_view(model_admin, request, pk):
    """POST {server, move} → сторінка входу Microsoft."""
    if request.method != 'POST':
        raise PermissionDenied
    obj = _own(model_admin, request, pk)
    try:
        url = microsoft.start(request, obj, server=bool(request.POST.get('server')),
                              move=bool(request.POST.get('move')))
    except microsoft.MicrosoftError as e:
        messages.error(request, str(e))
        return HttpResponseRedirect(change_url(obj))
    return HttpResponseRedirect(url)


def callback_view(model_admin, request):
    """Повернення зі сторінки входу Microsoft (GET ?code=…&state=… або ?error=…)."""
    saved = microsoft.take_state(request, request.GET.get('state', ''))
    if saved is None:
        messages.error(request, 'Вхід через Microsoft не завершено: посилання застаріло або відкрите в іншому браузері — '
                                'почніть ще раз з картки скриньки.')
        return HttpResponseRedirect(reverse('admin:email_assistant_emailaccount_changelist'))
    obj = _own(model_admin, request, saved['account'])
    back = HttpResponseRedirect(change_url(obj))
    if request.GET.get('error'):
        messages.error(request, microsoft.explain(request.GET.get('error', ''), request.GET.get('error_description', '')))
        return back
    try:
        result = microsoft.finish(request, request.GET.get('code', ''), saved)
    except microsoft.MicrosoftError as e:
        messages.error(request, str(e))
        return back
    acc = result['account']
    text = f'✅ Скринька {acc.email_address} підключена через Microsoft'
    if result['who']:
        text += f' (увійшли як {result["who"]})'
    if result['server_set']:
        text += '; сервери — Microsoft 365'
    if result['moved']:
        text += f'; {result["moved"]} листів попереднього сервера лишаються в Minerva як історія'
    messages.success(request, text + '.')
    check = microsoft.after_connect(acc)
    if check['ok']:
        messages.info(request, f'📥 IMAP працює: папок {check["folders"]}'
                               + (f', «Надіслані» — {check["sent"]}' if check.get('sent') else '')
                               + '. Нові листи з’являться в пошті за хвилину-дві; «🔌 Перевірити підключення» — '
                                 'перевірка й SMTP.')
    else:
        messages.warning(request, f'⚠️ Вхід є, але IMAP не відповів: {check["error"]}')
    if result['other_account']:
        messages.warning(request, f'Увійшли як {result["who"]}, а скринька — {microsoft.login_name(acc)}: '
                                  'працюватиме, лише якщо цей акаунт має доступ до скриньки (спільна скринька).')
    return back


def disconnect_view(model_admin, request, pk):
    if request.method != 'POST':
        raise PermissionDenied
    obj = _own(model_admin, request, pk)
    microsoft.disconnect(obj)
    messages.info(request, 'Microsoft від’єднано: вхід у скриньку — знову паролем (впишіть пароль IMAP і SMTP).')
    return HttpResponseRedirect(change_url(obj))


def keys_view(model_admin, request):
    """POST {client_id, secret, tenant} — ключі застосунку Microsoft (спільні з календарем). Лише адміністратор."""
    from core.utils import is_minerva_admin
    if request.method != 'POST' or not is_minerva_admin(request.user):
        raise PermissionDenied
    try:
        d = json.loads(request.body or b'{}')
    except ValueError:
        d = {}
    client_id = str(d.get('client_id') or '').strip()
    if not client_id:
        return JsonResponse({'ok': False, 'error': 'Вкажіть Application (client) ID.'})
    s = microsoft.settings()
    s.ms_client_id = client_id[:300]
    s.ms_tenant = (str(d.get('tenant') or '').strip() or 'common')[:100]
    secret = str(d.get('secret') or '').strip()
    if secret:
        s.ms_client_secret = secret[:300]
    if not s.ms_client_secret:
        return JsonResponse({'ok': False, 'error': 'Вкажіть Client Secret (значення Value).'})
    s.save()
    return JsonResponse({'ok': True})
