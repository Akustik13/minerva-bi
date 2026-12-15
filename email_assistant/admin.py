import json
import logging
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect, JsonResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from .models import (EmailAccount, EmailCategoryRule, EmailMessage, EmailThread, EmailDraft, EmailSettings,
                     ScheduledEmail, EmailRule)

NOT_OWN_MAILBOX = 'Лише зі своєї скриньки: ця скринька належить іншому користувачу.'


class OwnMailboxAdminMixin:
    """Заплановані листи й правила — лише власних скриньок (EmailAccount.user = request.user), і для суперкористувача
    теж: вибір скриньки, список, зміна й видалення. Інакше колега міг би надіслати лист з чужої скриньки або
    поставити правило на чужу пошту."""

    def get_queryset(self, request):
        return super().get_queryset(request).filter(account__user=request.user)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'account':
            kwargs['queryset'] = EmailAccount.objects.filter(user=request.user)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.account.user_id != request.user.pk:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.account.user_id != request.user.pk:
            return False
        return super().has_delete_permission(request, obj)

    @staticmethod
    def _check_account(request, obj):
        """Перевірка ще й під час запису (не лише вибором у формі)."""
        if obj.account_id is None or obj.account.user_id != request.user.pk:
            raise PermissionDenied(NOT_OWN_MAILBOX)


@admin.register(EmailCategoryRule)
class EmailCategoryRuleAdmin(OwnMailboxAdminMixin, admin.ModelAdmin):
    """Категорії, задані правим кліком по листу; видалення повертає автовизначення."""
    list_display  = ('key', 'category', 'account', 'created_at')
    list_filter   = ('category', ('account', admin.RelatedOnlyFieldListFilter))
    search_fields = ('key',)

    def save_model(self, request, obj, form, change):
        self._check_account(request, obj)
        obj.key = obj.key.strip().lower()
        super().save_model(request, obj, form, change)
        from .categorize import recategorize_contact
        recategorize_contact(obj.account, obj.key)

    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        from .categorize import recategorize_contact
        recategorize_contact(obj.account, obj.key)

    def delete_queryset(self, request, queryset):
        rules = [(r.account, r.key) for r in queryset.select_related('account')]
        super().delete_queryset(request, queryset)
        from .categorize import recategorize_contact
        for account, key in rules:
            recategorize_contact(account, key)


class ScheduledEmailComposeForm(forms.ModelForm):
    to_raw = forms.CharField(
        required=True, label='Кому',
        widget=forms.TextInput(attrs={'autocomplete': 'off', 'id': 'se-to', 'data-mv-addr': '', 'translate': 'no'}))
    cc_raw = forms.CharField(
        required=False, label='CC',
        widget=forms.TextInput(attrs={'autocomplete': 'off', 'id': 'se-cc', 'data-mv-addr': '', 'data-mv-addr-to': '#se-to',
                                      'translate': 'no'}))
    # Явне поле: інакше адмінка підставляє розділене «дата + час», а шаблон шле одне значення datetime-local
    scheduled_at = forms.DateTimeField(
        label='Час відправки',
        input_formats=['%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S',
                       '%d.%m.%Y %H:%M'],
        widget=forms.DateTimeInput(format='%Y-%m-%dT%H:%M',
                                   attrs={'type': 'datetime-local', 'id': 'se-scheduled-at'}))

    class Meta:
        model = ScheduledEmail
        fields = ('account', 'subject', 'to_raw', 'cc_raw',
                  'body', 'body_html', 'scheduled_at', 'status', 'trigger')
        widgets = {
            'body':      forms.HiddenInput(attrs={'id': 'se-body'}),
            'body_html': forms.HiddenInput(attrs={'id': 'se-body-html'}),
            'status':    forms.HiddenInput(),
            'trigger':   forms.HiddenInput(),
            'scheduled_at': forms.DateTimeInput(
                format='%Y-%m-%dT%H:%M',
                attrs={'type': 'datetime-local', 'id': 'se-scheduled-at'}),
        }

    request_user = None   # ставить ScheduledEmailAdmin.get_form

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        inst = self.instance
        if inst and inst.pk:
            self.initial['to_raw'] = ', '.join(inst.to_emails or [])
            self.initial['cc_raw'] = ', '.join(inst.cc_emails or [])
        if not (inst and inst.pk):
            self.initial.setdefault('status', ScheduledEmail.STATUS_PENDING)
            self.initial.setdefault('trigger', 'manual')

    def clean(self):
        data = super().clean()
        account = data.get('account')
        if account is not None and self.request_user is not None and account.user_id != self.request_user.pk:
            self.add_error('account', NOT_OWN_MAILBOX)
        if self.instance and self.instance.pk:   # стан — з бази, не з прихованого поля сторінки
            current = ScheduledEmail.objects.filter(pk=self.instance.pk).values('status', 'sent_at').first()
            if current and scheduled_locked(current['status'], current['sent_at']):
                raise forms.ValidationError(SCHEDULED_LOCKED)
        return data


SCHEDULED_LOCKED = ('Лист уже надіслано (або саме надсилається) — зміни не збережено, щоб він не пішов удруге. '
                    'Новий лист — «✏️ Написати».')
# Який статус людина може поставити у формі (з поточного в базі). «Надіслано» / «Помилка» ставить лише відправка.
SCHEDULED_STATUS_TO = {
    ScheduledEmail.STATUS_PENDING:   (ScheduledEmail.STATUS_PENDING, ScheduledEmail.STATUS_CANCELLED),
    ScheduledEmail.STATUS_FAILED:    (ScheduledEmail.STATUS_FAILED, ScheduledEmail.STATUS_PENDING,
                                      ScheduledEmail.STATUS_CANCELLED),
    ScheduledEmail.STATUS_CANCELLED: (ScheduledEmail.STATUS_CANCELLED, ScheduledEmail.STATUS_PENDING),
}


def scheduled_locked(status, sent_at) -> bool:
    """Надіслано або саме надсилається (бронь send_scheduled: «Очікує» + sent_at) — не змінювати."""
    return status == ScheduledEmail.STATUS_SENT or (status == ScheduledEmail.STATUS_PENDING and sent_at is not None)


logger = logging.getLogger('email_assistant')

PASSWORD_NEEDED = 'Вкажіть пароль — або виберіть «Вхід у скриньку» = Microsoft 365 / Outlook.'


class EmailAccountForm(forms.ModelForm):
    """Логіни можна не вписувати (беруться з адреси); паролі — лише для входу паролем (🔑 Microsoft — без них)."""

    class Meta:
        model = EmailAccount
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ('imap_username', 'smtp_username', 'imap_password', 'smtp_password'):
            if name in self.fields:
                self.fields[name].required = False

    def clean(self):
        data = super().clean()
        address = (data.get('email_address') or '').strip()
        if 'imap_username' in self.fields and not (data.get('imap_username') or '').strip():
            data['imap_username'] = address
        if 'smtp_username' in self.fields and not (data.get('smtp_username') or '').strip():
            data['smtp_username'] = data.get('imap_username') or address
        if data.get('auth_method', EmailAccount.AUTH_PASSWORD) == EmailAccount.AUTH_PASSWORD:
            saved = self.instance if self.instance and self.instance.pk else None
            for name in ('imap_password', 'smtp_password'):
                if name in self.fields and not data.get(name) and not (saved and getattr(saved, name)):
                    self.add_error(name, PASSWORD_NEEDED)
        return data


@admin.register(EmailAccount)
class EmailAccountAdmin(admin.ModelAdmin):
    form = EmailAccountForm
    list_display  = ('email_address', 'user', 'display_name', 'auth_col', 'is_primary', 'is_active', 'last_sync_col')
    list_filter   = ('is_active', 'is_primary', 'auth_method')
    search_fields = ('email_address', 'user__username', 'display_name')
    readonly_fields = ('last_sync_at', 'last_seen_uid', 'sync_all_widget', 'export_import_widget', 'test_panel',
                       'microsoft_panel')

    fieldsets = (
        ("👤 Акаунт", {
            'fields': ('user', 'email_address', 'display_name', 'is_primary', 'is_active'),
        }),
        ("🔑 Вхід у скриньку", {
            'fields': ('auth_method', 'microsoft_panel'),
            'description': 'Логін і пароль — IONOS, Gmail (пароль застосунку) та інші. Microsoft 365 і Outlook.com '
                           'пароля для IMAP не приймають — лише вхід через Microsoft.',
        }),
        ("✍️ Підпис", {
            'fields': ('signature', 'signature_position'),
            'description': "HTML підпис. {name} = повне ім'я. Замінює підпис у профілі.",
        }),
        ("📥 IMAP (читання)", {
            'fields': ('imap_host', 'imap_port', 'imap_use_ssl',
                       'imap_username', 'imap_password',
                       'imap_folder_inbox', 'imap_folder_sent',
                       'sync_days_back', 'sync_interval_minutes',
                       'sync_limit', 'sync_no_limit',
                       'sync_all_widget'),
            'description': 'IONOS: host=imap.ionos.de, port=993, SSL=✓ · Microsoft 365: outlook.office365.com, 993, '
                           'SSL=✓ (вхід — 🔑 Microsoft). Логін порожній — адреса пошти.',
        }),
        ("📤 SMTP (відправка)", {
            'fields': ('smtp_host', 'smtp_port', 'smtp_use_tls', 'smtp_use_ssl',
                       'smtp_username', 'smtp_password'),
            'description': 'IONOS: host=smtp.ionos.de, port=587, TLS=✓ · Microsoft 365: smtp.office365.com, 587, TLS=✓',
        }),
        ("🔌 Перевірка скриньки", {
            'fields': ('test_panel',),
            'description': 'Чи підключається скринька до IMAP і SMTP і чи доходить лист.',
        }),
        ("📊 Статус", {
            'fields': ('last_sync_at', 'last_seen_uid'),
            'classes': ('collapse',),
        }),
        ("💾 Експорт / Імпорт", {
            'fields': ('export_import_widget',),
            'description': 'Зберегти листи на ПК або завантажити листи з файлу.',
            'classes': ('collapse',),
        }),
    )

    def sync_all_widget(self, obj):
        if not obj or not obj.pk:
            return '—'
        return format_html(
            '<button type="button" id="sync-all-btn" '
            'style="padding:7px 18px;border-radius:6px;font-size:12px;font-weight:600;'
            'background:linear-gradient(135deg,#1565c0,#1a73e8);color:#fff;'
            'border:none;cursor:pointer;transition:opacity .15s" '
            'onclick="doSyncAll({})">🔄 Синхронізувати все (всі папки, вся історія)</button>'
            '<span id="sync-all-status" style="font-size:12px;margin-left:10px;color:var(--text-muted)"></span>'
            '<pre id="sync-all-log" style="display:none;margin-top:8px;padding:8px;'
            'background:var(--bg-input);border-radius:6px;font-size:11px;'
            'color:var(--text-muted);max-height:200px;overflow-y:auto;white-space:pre-wrap"></pre>',
            obj.pk,
        )
    sync_all_widget.short_description = _('Синхронізувати все')

    def export_import_widget(self, obj):
        if not obj or not obj.pk:
            return '—'
        export_url = f'/email/export/'
        return format_html(
            '<div style="display:flex;flex-wrap:wrap;gap:10px;align-items:flex-start">'
            '<a href="{}" target="_blank" '
            'style="padding:7px 14px;border-radius:6px;font-size:12px;font-weight:600;'
            'background:linear-gradient(135deg,#2e7d32,#388e3c);color:#fff;'
            'text-decoration:none;display:inline-block">📥 Завантажити листи (.zip)</a>'
            '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--text-muted)">'
            '<span>📤 Завантажити з ПК (.eml або .zip):</span>'
            '<input type="file" id="eml-import-file" accept=".eml,.zip" '
            'style="font-size:12px">'
            '<button type="button" onclick="doImportEmails()"'
            'style="padding:5px 12px;border-radius:6px;font-size:12px;font-weight:600;'
            'background:var(--bg-card);color:var(--text);border:1px solid var(--border-strong);cursor:pointer;width:fit-content">'
            '📤 Імпортувати</button>'
            '</label>'
            '<span id="import-status" style="font-size:12px;color:var(--text-muted);align-self:center"></span>'
            '</div>',
            export_url,
        )
    export_import_widget.short_description = _('Листи')

    def test_panel(self, obj):
        """🔌 Перевірити підключення (IMAP + SMTP значеннями з форми, ще не збереженими теж; пароль порожній —
        збережений) і ✉️ тестовий лист (зі збережених налаштувань, копія — у «Надіслані»)."""
        check = reverse('admin:emailaccount_check', args=[obj.pk if obj and obj.pk else 0])
        mail = reverse('admin:emailaccount_test_mail', args=[obj.pk]) if obj and obj.pk else ''
        return format_html(
            '<div id="ea-test" data-check="{}" data-mail="{}">'
            '<button type="button" class="button" id="ea-check-btn">🔌 Перевірити підключення</button> '
            '<span class="help">IMAP і SMTP значеннями з форми (ще не збереженими теж), лист не надсилається</span>'
            '<div id="ea-check-out" style="margin-top:6px"></div>'
            '{}</div>'
            '<script>(function () {{'
            '  var box = document.getElementById("ea-test"); if (!box) return;'
            '  var csrf = function () {{ return (document.querySelector("[name=csrfmiddlewaretoken]") || {{}}).value || ""; }};'
            '  function v(id) {{ var el = document.getElementById(id); return el ? (el.type === "checkbox" ? el.checked : el.value) : ""; }}'
            '  function show(out, d) {{ out.textContent = "";'
            '    (d.sections || [[null, d]]).forEach(function (sec) {{'
            '      if (sec[0]) {{ var h = document.createElement("div"); h.style.fontWeight = "600"; h.style.marginTop = "4px"; h.textContent = sec[0]; out.appendChild(h); }}'
            '      var r = sec[1] || {{}};'
            '      (r.steps || []).forEach(function (s) {{ var div = document.createElement("div");'
            '        div.textContent = (s[0] ? "✓ " : "✗ ") + s[1]; if (!s[0]) div.style.color = "var(--err, #e53935)"; out.appendChild(div); }});'
            '      if (r.error) {{ var e = document.createElement("div"); e.style.color = "var(--err, #e53935)"; e.textContent = "❌ " + r.error; out.appendChild(e); }}'
            '      if (r.message) {{ var m = document.createElement("div"); m.textContent = "✓ " + r.message; out.appendChild(m); }}'
            '      if (r.hint) {{ var h2 = document.createElement("div"); h2.style.opacity = ".8"; h2.textContent = "💡 " + r.hint; out.appendChild(h2); }}'
            '    }}); }}'
            '  async function post(url, body, btn, out) {{ btn.disabled = true; out.textContent = "⏳ …";'
            '    try {{ var r = await fetch(url, {{method: "POST", credentials: "same-origin",'
            '        headers: {{"X-CSRFToken": csrf(), "Content-Type": "application/json"}}, body: JSON.stringify(body)}});'
            '      show(out, await r.json()); }} catch (e) {{ out.textContent = "❌ " + e; }} finally {{ btn.disabled = false; }} }}'
            '  document.getElementById("ea-check-btn").addEventListener("click", function () {{'
            '    post(box.dataset.check, {{auth_method: v("id_auth_method"),'
            '      imap_host: v("id_imap_host"), imap_port: v("id_imap_port"), imap_use_ssl: v("id_imap_use_ssl"),'
            '      imap_username: v("id_imap_username"), imap_password: v("id_imap_password"),'
            '      smtp_host: v("id_smtp_host"), smtp_port: v("id_smtp_port"), smtp_use_tls: v("id_smtp_use_tls"),'
            '      smtp_use_ssl: v("id_smtp_use_ssl"), smtp_username: v("id_smtp_username"), smtp_password: v("id_smtp_password")}},'
            '      this, document.getElementById("ea-check-out")); }});'
            '  var mb = document.getElementById("ea-mail-btn");'
            '  if (mb) mb.addEventListener("click", function () {{'
            '    post(box.dataset.mail, {{to: v("ea-mail-to")}}, this, document.getElementById("ea-mail-out")); }});'
            '}})();</script>',
            check, mail,
            format_html(
                '<div style="margin-top:10px"><input type="email" id="ea-mail-to" style="width:260px" '
                'placeholder="{}"> <button type="button" class="button" id="ea-mail-btn">✉️ Надіслати тестовий лист</button> '
                '<span class="help">зі збережених налаштувань (спершу «Зберегти»); копія — у «Надіслані» скриньки</span>'
                '<div id="ea-mail-out" style="margin-top:6px"></div></div>', 'кому (порожньо — ваш email)')
            if mail else format_html('<div class="help" style="margin-top:6px">{}</div>',
                                     'Тестовий лист — після збереження скриньки.'))
    test_panel.short_description = _('Перевірка')

    def _account_or_none(self, request, pk):
        from django.core.exceptions import PermissionDenied
        obj = EmailAccount.objects.filter(pk=pk).first() if pk else None
        allowed = (self.has_change_permission(request, obj) if obj is not None else self.has_add_permission(request))
        if request.method != 'POST' or not allowed or (pk and obj is None):
            raise PermissionDenied
        return obj

    def _check_view(self, request, pk):
        """POST {imap_*, smtp_*} → {sections: [[IMAP, {ok, steps, hint}], [SMTP, …]]}; пароль порожній — збережений."""
        import json as _json
        from django.http import JsonResponse
        from core.smtp_utf8 import check_imap, check_smtp
        obj = self._account_or_none(request, pk)
        try:
            d = _json.loads(request.body or b'{}')
        except ValueError:
            d = {}

        def num(key, default):
            try:
                return int(d.get(key) or default)
            except (TypeError, ValueError):
                return default
        saved = obj if obj is not None else EmailAccount()
        imap_user = str(d.get('imap_username') or '').strip() or str(saved.email_address or '')
        smtp_user = str(d.get('smtp_username') or '').strip() or imap_user
        oauth = {}
        if str(d.get('auth_method') or saved.auth_method) == EmailAccount.AUTH_MICROSOFT:
            from email_assistant import microsoft
            if obj is None:
                return JsonResponse({'ok': False, 'error': 'Спершу збережіть скриньку й «🔑 Увійдіть через Microsoft».'})
            try:
                microsoft.access_token(obj)
            except microsoft.MicrosoftError as e:
                return JsonResponse({'ok': False, 'error': str(e)})
            label = 'Microsoft'
            oauth = {'imap': {'auth': lambda conn: microsoft.imap_xoauth(conn, obj), 'auth_label': label},
                     'smtp': {'auth': lambda conn: microsoft.smtp_xoauth(conn, obj), 'auth_label': label,
                              'auth_hint': microsoft.smtp_hint}}
        imap = check_imap(str(d.get('imap_host') or ''), num('imap_port', 993), use_ssl=bool(d.get('imap_use_ssl')),
                          user=imap_user,
                          password=str(d.get('imap_password') or '') or (saved.imap_password or ''),
                          **oauth.get('imap', {}))
        smtp = check_smtp(str(d.get('smtp_host') or ''), num('smtp_port', 587), use_ssl=bool(d.get('smtp_use_ssl')),
                          use_tls=bool(d.get('smtp_use_tls')), user=smtp_user,
                          password=str(d.get('smtp_password') or '') or (saved.smtp_password or ''),
                          **oauth.get('smtp', {}))
        return JsonResponse({'ok': imap['ok'] and smtp['ok'],
                             'sections': [['📥 IMAP (читання)', imap], ['📤 SMTP (відправка)', smtp]]})

    def _test_mail_view(self, request, pk):
        """POST {to} → тестовий лист зі збережених налаштувань скриньки (SMTPClient — як звичайні листи)."""
        import json as _json
        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError
        from django.http import JsonResponse
        from django.utils import timezone
        from email_assistant.smtp_client import SMTPClient
        obj = self._account_or_none(request, pk)
        try:
            to = str((_json.loads(request.body or b'{}') or {}).get('to') or '').strip()
        except ValueError:
            to = ''
        to = to or (request.user.email or '').strip()
        try:
            validate_email(to)
        except ValidationError:
            return JsonResponse({'ok': False, 'error': 'Вкажіть, на яку адресу надіслати.'})
        when = timezone.localtime().strftime('%d.%m.%Y %H:%M')
        result = SMTPClient(obj).send(
            [to], f'Testnachricht / Тестовий лист — {obj.email_address}',
            f'Dies ist eine Testnachricht aus Minerva, gesendet {when} über das Postfach {obj.email_address}.\n'
            f'Це тестовий лист з Minerva, надіслано {when} через скриньку {obj.email_address}.')
        if result.get('ok'):
            return JsonResponse({'ok': True, 'message': f'Лист надіслано на {to} · {result.get("via", "")}'})
        return JsonResponse({'ok': False, 'error': result.get('error') or 'Лист не надіслано.'})

    def microsoft_panel(self, obj):
        from email_assistant.admin_microsoft import panel
        return panel(self, obj)
    microsoft_panel.short_description = _('Microsoft 365 / Outlook')

    def auth_col(self, obj):
        if obj.auth_method != EmailAccount.AUTH_MICROSOFT:
            return '🔒 пароль'
        return '⚠️ Microsoft — увійти знову' if obj.oauth_error else '🔑 Microsoft'
    auth_col.short_description = _('Вхід')

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        from email_assistant.admin_microsoft import remember
        remember(request)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        from email_assistant import admin_microsoft as ms
        urls = super().get_urls()
        view = self.admin_site.admin_view
        custom = [
            path('microsoft/callback/', view(lambda r: ms.callback_view(self, r)), name='emailaccount_ms_callback'),
            path('microsoft/keys/', view(lambda r: ms.keys_view(self, r)), name='emailaccount_ms_keys'),
            path('<int:pk>/microsoft/start/', view(lambda r, pk: ms.start_view(self, r, pk)),
                 name='emailaccount_ms_start'),
            path('<int:pk>/microsoft/disconnect/', view(lambda r, pk: ms.disconnect_view(self, r, pk)),
                 name='emailaccount_ms_disconnect'),
            path('<int:pk>/check/', self.admin_site.admin_view(self._check_view), name='emailaccount_check'),
            path('<int:pk>/test-mail/', self.admin_site.admin_view(self._test_mail_view), name='emailaccount_test_mail'),
            path('<int:pk>/sync-all/',
                 self.admin_site.admin_view(self._sync_all_view),
                 name='emailaccount_sync_all'),
        ]
        return custom + urls

    def _sync_all_view(self, request, pk):
        """Admin AJAX: full historical sync — streams NDJSON progress lines."""
        import json as _json
        from django.http import StreamingHttpResponse
        from email_assistant.imap_client import IMAPClient
        from email_assistant.models import EmailThread

        def _ev(d):
            return _json.dumps(d, ensure_ascii=False) + '\n'

        def _imap_err(e):
            """Strip b'...' bytes notation from imaplib error messages."""
            msg = str(e)
            if (msg.startswith("b'") and msg.endswith("'")) or \
               (msg.startswith('b"') and msg.endswith('"')):
                msg = msg[2:-1]
            return msg

        def _save_msg(account, msg_data, folder_name, folder_type):
            """Save one message to DB. Returns True if created, False if duplicate."""
            # єдиний шлях збереження: гілки за ланцюжком Message-ID, без дублів надісланого з Minerva
            from email_assistant.sync import save_message
            return save_message(account, msg_data, folder_name, folder_type, persist_files=True) is not None

        def _save_counted(account, msg_data, folder_name, folder_type, n):
            """Зберегти лист і порахувати, що з ним сталося: new — новий, adopted — уже був у Minerva без номера
            (історія попереднього сервера, надіслане з Minerva) і отримав номер, had — уже є з цим номером, errors."""
            had = EmailMessage.objects.filter(account=account, imap_uid=msg_data['uid'],
                                              imap_folder_name=folder_name).exists()
            try:
                saved = _save_msg(account, msg_data, folder_name, folder_type)
            except Exception as e:  # noqa: BLE001
                n['errors'] += 1
                logger.warning('sync-all %s uid=%s: %s', folder_name, msg_data.get('uid'), e)
                return
            n['created' if saved else 'had' if had else 'adopted'] += 1

        def _counts():
            return {'created': 0, 'adopted': 0, 'had': 0, 'errors': 0, 'scanned': 0}

        def generate(account):
            import time as _time
            _T0 = _time.time()

            def _budget_ok():
                return _time.time() - _T0 < 820  # 820s, ~80s buffer before 900s gunicorn limit

            inbox_new  = 0
            total_extra = 0
            try:
                yield _ev({'type': 'step', 'msg': '🔄 Перевіряю підключення до IMAP…'})

                try:
                    with IMAPClient(account) as _chk:
                        pass
                except Exception as e:
                    yield _ev({'type': 'error',
                               'msg': f'Помилка автентифікації IMAP: {_imap_err(e)}. '
                                      'Перевірте логін/пароль та налаштування сервера.'})
                    return

                _lim = None if account.sync_no_limit else account.sync_limit

                # 1. Sync inbox + sent — one open connection per folder, 50-msg chunks
                yield _ev({'type': 'step', 'msg': '📥 Синхронізую Вхідні та Надіслані…'})
                for _fname, _ftype in [
                    (account.imap_folder_inbox, EmailMessage.FOLDER_INBOX),
                    (account.imap_folder_sent,  EmailMessage.FOLDER_SENT),
                ]:
                    if not _fname:
                        continue
                    if not _budget_ok():
                        yield _ev({'type': 'folder_error', 'folder': _fname,
                                   'error': 'Ліміт часу вичерпано — пропущено'})
                        continue
                    yield _ev({'type': 'inbox_folder_start', 'folder': _fname})
                    try:
                        with IMAPClient(account) as _imap:
                            _uids = _imap.search_uids(_fname, days_back=3650, limit=_lim)
                            _total = len(_uids)
                            yield _ev({'type': 'inbox_folder_info', 'folder': _fname, 'total': _total})
                            _n = _counts()
                            for _m in _imap.fetch_by_uids_iter(_uids, chunk_size=50):
                                if not _budget_ok():
                                    yield _ev({'type': 'inbox_progress', 'folder': _fname, 'total': _total, **_n})
                                    yield _ev({'type': 'folder_error', 'folder': _fname,
                                               'error': f'Ліміт часу. Синхронізовано {_n["scanned"]}/{_total}. Повторіть ще раз.'})
                                    break
                                _n['scanned'] += 1
                                _save_counted(account, _m, _fname, _ftype, _n)
                                if _n['scanned'] % 50 == 0:
                                    yield _ev({'type': 'inbox_progress', 'folder': _fname, 'total': _total, **_n})
                        inbox_new += _n['created']
                        if _ftype == EmailMessage.FOLDER_INBOX:
                            from django.utils import timezone as _tz
                            EmailAccount.objects.filter(pk=account.pk).update(last_sync_at=_tz.now())
                        yield _ev({'type': 'inbox_folder_done', 'folder': _fname, 'total': _total, **_n})
                    except BaseException as _e:
                        if isinstance(_e, (GeneratorExit, KeyboardInterrupt)):
                            raise
                        _emsg = ('Таймаут gunicorn — папка велика.' if isinstance(_e, SystemExit)
                                 else _imap_err(_e) or type(_e).__name__)
                        yield _ev({'type': 'folder_error', 'folder': _fname,
                                   'error': _emsg, 'traceback': ''})

                # 2. List all IMAP folders
                yield _ev({'type': 'step', 'msg': '📂 Отримую список папок…'})
                try:
                    with IMAPClient(account) as imap:
                        imap_folders = imap.list_folders()
                except Exception as e:
                    yield _ev({'type': 'error', 'msg': f'list_folders: {_imap_err(e)}'})
                    return

                from email_assistant.sync import forget_nonmail, is_nonmail_folder
                _gone = forget_nonmail(account, imap_folders)
                if _gone:
                    yield _ev({'type': 'step', 'msg': f'🧹 Прибрано з Minerva записів календаря / контактів Exchange '
                                                      f'(це не листи; на сервері нічого не змінено): {_gone}'})
                standard = {account.imap_folder_inbox.lower(), account.imap_folder_sent.lower()}
                extra = [f for f in imap_folders
                         if f.get('selectable') and f['name'].lower() not in standard
                         and not is_nonmail_folder(f['name'], account)]   # календар / контакти Exchange — не листи
                yield _ev({'type': 'folders_found', 'count': len(extra),
                           'names': [f['name'] for f in extra]})

                # 3. Sync each extra folder in chunks
                for f in extra:
                    name = f['name']
                    if not _budget_ok():
                        yield _ev({'type': 'folder_error', 'folder': name,
                                   'error': 'Ліміт часу вичерпано — пропущено'})
                        continue
                    yield _ev({'type': 'folder_start', 'folder': name})
                    try:
                        with IMAPClient(account) as imap:
                            _uids = imap.search_uids(name, days_back=account.sync_days_back,
                                                     limit=_lim)
                            total_f = len(_uids)
                            yield _ev({'type': 'folder_info', 'folder': name, 'total': total_f})
                            n = _counts()
                            for msg_data in imap.fetch_by_uids_iter(_uids, chunk_size=50):
                                if not _budget_ok():
                                    yield _ev({'type': 'folder_error', 'folder': name,
                                               'error': f'Ліміт часу. Синхронізовано {n["scanned"]}/{total_f}.'})
                                    break
                                n['scanned'] += 1
                                _save_counted(account, msg_data, name, EmailMessage.FOLDER_INBOX, n)
                                if n['scanned'] % 50 == 0:
                                    yield _ev({'type': 'folder_progress', 'folder': name, 'total': total_f, **n})
                        total_extra += n['created']
                        yield _ev({'type': 'folder_done', 'folder': name, 'total': total_f, **n})
                    except BaseException as e:
                        if isinstance(e, (GeneratorExit, KeyboardInterrupt)):
                            raise
                        import traceback as _tb
                        tb = _tb.format_exc()
                        logger.error('sync-all folder %s failed:\n%s', name, tb)
                        err = ('Ліміт gunicorn.' if isinstance(e, SystemExit)
                               else _imap_err(e) or type(e).__name__)
                        yield _ev({'type': 'folder_error', 'folder': name,
                                   'error': err, 'traceback': tb[-400:]})

            except (GeneratorExit, KeyboardInterrupt):
                return  # stream closed or process interrupted — do NOT yield
            except BaseException as _top_e:
                logger.error('generate() top-level crash: %s', _top_e, exc_info=True)

            try:
                yield _ev({'type': 'done', 'inbox_new': inbox_new, 'extra_new': total_extra})
            except Exception:
                pass

        try:
            account = EmailAccount.objects.get(pk=pk)
        except EmailAccount.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'Акаунт не знайдено'})

        resp = StreamingHttpResponse(generate(account), content_type='application/x-ndjson')
        resp['X-Accel-Buffering'] = 'no'   # disable nginx proxy buffering
        resp['Cache-Control'] = 'no-cache'
        return resp

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        return qs.filter(user=request.user)

    def has_change_permission(self, request, obj=None):
        if obj is not None and not request.user.is_superuser:
            return obj.user_id == request.user.pk
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and not request.user.is_superuser:
            return obj.user_id == request.user.pk
        return super().has_delete_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser and 'user' not in ro:
            ro.append('user')
        return ro

    def save_model(self, request, obj, form, change):
        if not request.user.is_superuser and not change:
            obj.user = request.user
        old_host = ''
        if change and 'imap_host' in form.changed_data:
            old_host = EmailAccount.objects.filter(pk=obj.pk).values_list('imap_host', flat=True).first() or ''
        if obj.auth_method == EmailAccount.AUTH_PASSWORD and obj.oauth_refresh_token:
            obj.oauth_access_token = obj.oauth_refresh_token = obj.oauth_error = ''   # вхід знову паролем
            obj.oauth_expires_at = None
        super().save_model(request, obj, form, change)
        from email_assistant import server_move
        if old_host and not server_move.same_server(old_host, obj.imap_host):
            moved = server_move.move(obj, old_host)   # нові UID — інший сервер: старі листи — історія
            if moved:
                messages.info(request, f'🚚 Сервер скриньки змінено ({old_host} → {obj.imap_host}): {moved} листів, '
                                       'що вже є в Minerva, лишаються як історія; нові завантажуються з нового '
                                       'сервера, лист, перенесений туди разом зі скринькою, не задвоїться.')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        for f in ('imap_password', 'smtp_password'):      # пароль не показується; порожнє — лишити (tabele/admin.py)
            if f in form.base_fields:
                form.base_fields[f].widget = forms.PasswordInput(render_value=True)
        return form

    def last_sync_col(self, obj):
        if not obj.last_sync_at:
            return format_html('<span style="color:var(--text-dim)">—</span>')
        from django.utils.formats import date_format
        return date_format(obj.last_sync_at, 'd.m.Y H:i')
    last_sync_col.short_description = _('Остання синхронізація')


@admin.register(EmailSettings)
class EmailSettingsAdmin(admin.ModelAdmin):
    list_display = ('user', 'ai_auto_suggest_reply', 'sync_to_crm_timeline', 'mark_read_on_server', 'telegram_notify_new')
    fieldsets = (
        ("🤖 AI функції", {
            'fields': ('ai_model', 'ai_auto_suggest_reply', 'ai_auto_translate', 'ai_translate_to',
                       'deadline_detection'),
        }),
        ("🔄 Автовідповідь", {
            'fields': ('auto_reply_enabled', 'auto_reply_mode', 'auto_reply_prompt'),
            'description': 'Minerva AI генерує відповідь автоматично при отриманні нового листа.',
        }),
        ("🛒 Тригер: нове замовлення", {
            'fields': ('order_trigger_enabled',),
            'description': 'При створенні нового замовлення AI генерує чернетку листа клієнту.',
        }),
        ("✍️ Підпис (застарілий — використовуй підпис акаунту)", {
            'fields': ('auto_signature', 'signature_position', 'signature'),
            'classes': ('collapse',),
        }),
        ("🖥️ Інтерфейс", {
            'fields': ('show_admin_sidebar',),
        }),
        ("📬 Читання та синхронізація", {
            'fields': ('mark_read_on_server', 'spam_folder'),
        }),
        ("📎 Вкладення листів → документи", {
            'fields': ('attachments_to_docs',),
            'description': 'Те саме — у пошті «⋯ Ще» (там же «📥 Зберегти вкладення за 30 днів» для листів, '
                           'уже прив’язаних до замовлень і проєктів).',
        }),
        ("🔗 CRM синхронізація", {
            'fields': ('sync_to_crm_timeline',),
        }),
        ("📱 Telegram сповіщення", {
            'fields': ('telegram_notify_new', 'telegram_quiet_from', 'telegram_quiet_to'),
            'description': 'Тихий режим: якщо quiet_from < quiet_to — блокує в цьому проміжку. Якщо quiet_from > quiet_to — блокує через північ.',
        }),
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        return qs.filter(user=request.user)

    def has_change_permission(self, request, obj=None):
        if obj is not None and not request.user.is_superuser:
            return obj.user_id == request.user.pk
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and not request.user.is_superuser:
            return obj.user_id == request.user.pk
        return super().has_delete_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser and 'user' not in ro:
            ro.append('user')
        return ro

    def save_model(self, request, obj, form, change):
        if not request.user.is_superuser and not change:
            obj.user = request.user
        super().save_model(request, obj, form, change)


def refetch_body_from_imap(modeladmin, request, queryset):
    """Re-download full body from IMAP for selected messages."""
    import email as email_lib
    from .imap_client import IMAPClient, _get_body

    updated = skipped = errors = 0
    by_account: dict = {}
    for m in queryset.select_related('account'):
        by_account.setdefault(m.account_id, (m.account, []))[1].append(m)

    for account, msgs in by_account.values():
        try:
            client = IMAPClient(account)
            client.connect()
        except Exception as e:
            errors += len(msgs)
            modeladmin.message_user(request, f"IMAP connect error ({account}): {e}", level='error')
            continue
        try:
            for m in msgs:
                if not m.imap_uid:
                    skipped += 1
                    continue
                folder = m.imap_folder_name or account.imap_folder_inbox or 'INBOX'
                try:
                    client.conn.select(f'"{folder}"', readonly=True)
                    _, data = client.conn.uid('fetch', str(m.imap_uid), '(RFC822)')
                    raw = data[0][1] if data and data[0] and isinstance(data[0], tuple) else None
                    if not raw:
                        skipped += 1
                        continue
                    parsed = email_lib.message_from_bytes(raw)
                    text_body, html_body = _get_body(parsed)
                    m.body_text = text_body
                    m.body_html = html_body
                    m.save(update_fields=['body_text', 'body_html'])
                    updated += 1
                except Exception:
                    skipped += 1
        finally:
            client.disconnect()

    modeladmin.message_user(
        request,
        f"Оновлено: {updated}, пропущено: {skipped}, помилок: {errors}",
        level='success' if not errors else 'warning',
    )

refetch_body_from_imap.short_description = "🔄 Перезавантажити вміст з IMAP"


@admin.register(EmailMessage)
class EmailMessageAdmin(admin.ModelAdmin):
    list_display  = ('subject_col', 'from_email', 'folder', 'is_read', 'attach_col', 'sent_at')
    list_filter   = ('folder', 'is_read', 'account')
    search_fields = ('subject', 'from_email', 'body_text')
    readonly_fields = ('account', 'thread', 'imap_uid', 'message_id', 'from_email',
                       'to_emails', 'cc_emails', 'body_text', 'body_html',
                       'sent_at', 'created_at', 'ai_summary', 'ai_reply_draft', 'ai_translated')
    actions = [refetch_body_from_imap]

    def subject_col(self, obj):
        return obj.subject[:70] or '(без теми)'
    subject_col.short_description = _('Тема')

    def attach_col(self, obj):
        if obj.has_attachments:
            return format_html('<span title="{} вкладень">📎</span>', len(obj.attachments))
        return ''
    attach_col.short_description = _('📎')

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        return qs.filter(account__user=request.user)


@admin.register(EmailThread)
class EmailThreadAdmin(admin.ModelAdmin):
    list_display  = ('subject_col', 'account', 'message_count', 'has_unread',
                     'crm_customer', 'last_message_at')
    list_filter   = ('has_unread', 'is_archived')
    search_fields = ('subject',)
    readonly_fields = ('account', 'thread_id', 'participants', 'message_count',
                       'last_message_at', 'crm_customer')

    def subject_col(self, obj):
        return obj.subject[:70]
    subject_col.short_description = _('Тема')

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        return qs.filter(account__user=request.user)


@admin.register(ScheduledEmail)
class ScheduledEmailAdmin(OwnMailboxAdminMixin, admin.ModelAdmin):
    form                = ScheduledEmailComposeForm
    change_form_template = 'admin/email_assistant/scheduledemail/change_form.html'

    list_display    = ('subject_col', 'account', 'to_col', 'att_col', 'status', 'scheduled_at', 'sent_at')
    list_filter     = ('status', 'trigger', ('account', admin.RelatedOnlyFieldListFilter))
    search_fields   = ('subject',)
    readonly_fields = ('sent_at', 'error_msg', 'created_at')
    actions         = ('send_now',)
    SEND_NOW_MAX    = 20      # за одне натискання — SMTP відправляє по одному, сторінка чекає

    @admin.action(description='📤 Надіслати зараз', permissions=['change'])
    def send_now(self, request, queryset):
        """Вибрані листи, що чекають у черзі, — зараз, не чекаючи свого часу й cron: той самий шлях, що cron
        (`scheduled_send.send_one` — бронь, кожен лист один раз). Надіслані, скасовані, з помилкою і ті, що саме
        відправляються, пропускаються."""
        from email_assistant import scheduled_send
        chosen = list(queryset.filter(account__user=request.user)
                      .select_related('account', 'account__user', 'reply_to').order_by('scheduled_at', 'pk'))
        waiting = [s for s in chosen if s.status == ScheduledEmail.STATUS_PENDING and s.sent_at is None]
        later = waiting[self.SEND_NOW_MAX:]
        sent = busy = 0
        for scheduled in waiting[:self.SEND_NOW_MAX]:
            result = scheduled_send.send_one(scheduled)
            if result['ok'] is None:
                busy += 1
            elif result['ok']:
                sent += 1
            else:
                messages.error(request, f'✗ Не надіслано «{scheduled.subject[:80]}»: {result["error"]}')
        if sent:
            messages.success(request, f'📤 Надіслано зараз: {sent}.')
        skipped = len(chosen) - len(waiting) + busy
        if skipped:
            messages.warning(request, f'Пропущено: {skipped} — уже не в черзі (надіслані, скасовані, з помилкою '
                                      f'або саме відправляються). Лист з помилкою — спершу поставте статус «Очікує».')
        if later:
            messages.info(request, f'За раз — до {self.SEND_NOW_MAX} листів; ще {len(later)} надішліть наступним '
                                   f'натисканням або вони підуть у свій час.')

    def subject_col(self, obj):
        return obj.subject[:60]
    subject_col.short_description = _('Тема')

    def att_col(self, obj):
        """Вкладення листа (з «✏️ Написати» → «⏰ Пізніше»): назви файлів у підказці."""
        names = [i.get('name') or '' for i in obj.attachments or [] if isinstance(i, dict)]
        if not names:
            return '—'
        return format_html('<span title="{}">📎 {}</span>', ', '.join(names), len(names))
    att_col.short_description = '📎'

    def to_col(self, obj):
        return ', '.join(obj.to_emails[:2])
    to_col.short_description = _('Кому')

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        form.request_user = request.user   # clean(): скринька — лише своя
        return form

    def save_model(self, request, obj, form, change):
        """Новий лист — у чергу. Наявний — лише поки його не надіслано: стан читається з бази (не з прихованого
        поля сторінки, відкритої ще до відправки), запис — умовним UPDATE, тож лист, який cron саме надіслав,
        повторно в чергу не стане."""
        self._check_account(request, obj)
        to_raw = form.cleaned_data.get('to_raw', '')
        cc_raw = form.cleaned_data.get('cc_raw', '')
        obj.to_emails = [e.strip() for e in to_raw.split(',') if e.strip()]
        obj.cc_emails = [e.strip() for e in cc_raw.split(',') if e.strip()]
        if not change:
            obj.status, obj.trigger, obj.sent_at = ScheduledEmail.STATUS_PENDING, 'manual', None
            super().save_model(request, obj, form, change)
            return
        current = ScheduledEmail.objects.filter(pk=obj.pk).values('status', 'sent_at', 'trigger').first()
        if current is None or scheduled_locked(current['status'], current['sent_at']):
            self._refuse(request, obj)
            return
        if obj.status not in SCHEDULED_STATUS_TO.get(current['status'], ()):
            obj.status = current['status']
        obj.trigger = current['trigger']
        if obj.status == ScheduledEmail.STATUS_PENDING:
            obj.sent_at = None   # знову в черзі (людина перевірила «Надіслані» після «невідомо, чи пішов»)
        else:
            obj.sent_at = current['sent_at']
        fields = {f: getattr(obj, f) for f in ('account_id', 'subject', 'to_emails', 'cc_emails', 'body', 'body_html',
                                               'scheduled_at', 'status', 'sent_at')}
        updated = ScheduledEmail.objects.filter(pk=obj.pk, status=current['status'],
                                                sent_at=current['sent_at']).update(**fields)
        if not updated:   # тим часом відправка забронювала / надіслала лист
            self._refuse(request, obj)

    def _refuse(self, request, obj):
        obj._not_saved = True
        messages.error(request, SCHEDULED_LOCKED)

    def response_change(self, request, obj):
        if getattr(obj, '_not_saved', False):
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        from email_assistant.html_clean import clean_html
        extra_context = extra_context or {}

        accounts = EmailAccount.objects.filter(is_active=True, user=request.user)   # лише свої — як вибір у формі

        # Python-об'єкти: у шаблоні — json_script (ім'я з CRM чи текст листа не «вийдуть» зі <script>)
        extra_context['account_sigs'] = {
            str(a.pk): {
                'signature':    a.signature or '',
                'display_name': a.display_name or a.email_address,
                'email':        a.email_address,
            }
            for a in accounts
        }
        if object_id:
            obj = self.get_queryset(request).filter(pk=object_id).first()
            if obj is not None:   # HTML листа — у редактор сторінки Minerva, тож лише дозволені теги
                extra_context['existing_body_html'] = clean_html(obj.body_html or '')
                extra_context['existing_body_text'] = obj.body or ''
        return super().changeform_view(request, object_id, form_url, extra_context)


@admin.register(EmailRule)
class EmailRuleAdmin(OwnMailboxAdminMixin, admin.ModelAdmin):
    list_display  = ('name', 'account', 'condition_field', 'condition_op',
                     'condition_value', 'action', 'is_active', 'created_at')
    list_filter   = ('is_active', 'condition_field', 'action', ('account', admin.RelatedOnlyFieldListFilter))
    search_fields = ('name', 'condition_value')
    list_editable = ('is_active',)

    fieldsets = (
        (None, {
            'fields': ('account', 'name', 'is_active'),
        }),
        ('Умова', {
            'fields': ('condition_field', 'condition_op', 'condition_value'),
        }),
        ('Дія', {
            'fields': ('action', 'action_value'),
        }),
    )

    def save_model(self, request, obj, form, change):
        self._check_account(request, obj)
        super().save_model(request, obj, form, change)


from . import admin_categories  # noqa: E402,F401 — «🏷 Свої категорії листів»
