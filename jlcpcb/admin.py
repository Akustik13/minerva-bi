"""jlcpcb/admin.py — JLCPCB order tracking + product matching admin."""
import json
import logging
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.urls import path, reverse
from django.shortcuts import redirect, get_object_or_404
from django.contrib import messages
from django.utils.html import format_html
from django.forms import PasswordInput
from django.http import JsonResponse
from django.utils import timezone

logger = logging.getLogger(__name__)

from . import contents
from .models import JLCConfig, JLCOrder, JLCOrderLine, JLCProductMapping
from .admin_gerber import GerberOrderMixin

# ── Badge helpers ─────────────────────────────────────────────────────────────

_STATUS_COLORS = {
    'ordered':       ('#607d8b', '#fff'),
    'reviewed':      ('#1565c0', '#fff'),
    'in_production': ('#e65100', '#fff'),
    'manufactured':  ('#2e7d32', '#fff'),
    'shipped':       ('#6a1b9a', '#fff'),
    'delivered':     ('#1b5e20', '#fff'),
    'cancelled':     ('#555',    '#fff'),
}
_STATUS_ICONS = {
    'ordered':       '📋',
    'reviewed':      '🔍',
    'in_production': '🏭',
    'manufactured':  '✅',
    'shipped':       '📦',
    'delivered':     '🎉',
    'cancelled':     '❌',
}
_MAPPING_COLORS = {
    'unmatched':  ('#c62828', '#fff'),
    'matched':    ('#2e7d32', '#fff'),
    'track_only': ('#1565c0', '#fff'),
    'ignored':    ('#555',    '#fff'),
}


def _badge(text, bg, fg='#fff'):
    return format_html(
        '<span style="background:{};color:{};padding:2px 8px;border-radius:10px;'
        'font-size:11px;font-weight:600;white-space:nowrap">{}</span>',
        bg, fg, text,
    )


# ── JLCConfig admin ───────────────────────────────────────────────────────────

@admin.register(JLCConfig)
class JLCConfigAdmin(admin.ModelAdmin):
    change_form_template = 'admin/jlcpcb/jlcconfig/change_form.html'

    fieldsets = (
        ('🔑 JLCPCB API Credentials', {
            'fields': ('app_id', 'access_key', 'secret_key', 'use_sandbox'),
            'description': (
                'Ключі знаходяться на '
                '<a href="https://open.jlcpcb.com/console/setting" target="_blank">'
                'open.jlcpcb.com/console/setting</a>.<br>'
                '<b>App ID</b> — числовий ідентифікатор застосунку.<br>'
                '<b>Access Key</b> — публічний ключ доступу.<br>'
                '<b>Secret Key / Tokenization Key</b> — секретний ключ для підпису запитів.<br>'
                '<b>Увага:</b> перед тестом переконайтесь що у розділі '
                '<b>Requestable APIs</b> подано заявки та отримано підтвердження (Authorized APIs &gt; 0).'
            ),
        }),
        ('🔄 Синхронізація', {
            'fields': ('sync_enabled', 'sync_interval_hours', 'sync_days_back', 'last_synced_at'),
        }),
        ('📦 Склад', {
            'fields': ('auto_receive_on_delivered', 'default_location'),
        }),
        ('🧭 Нове замовлення по кроках: деталі й монтаж', {
            'fields': ('parts_site_search', 'pcba_setup_fee', 'pcba_stencil_fee', 'pcba_extended_fee',
                       'pcba_joint_price'),
            'description': (
                'Деталі за C-номером і «My Parts» — офіційний Open API (розділ <b>Components</b> треба дозволити '
                'для застосунку на open.jlcpcb.com). Пошуку за словом, ціни монтажу й замовлення монтажу в Open API '
                'немає: пошук — як на jlcpcb.com/parts, ціна монтажу — орієнтовно за цими тарифами, монтаж '
                'замовляється на сайті з файлами від Minerva.'
            ),
        }),
        ('🔔 Сповіщення', {
            'fields': (
                'notify_on_shipped', 'notify_on_status_change', 'notify_on_delivered',
                'notify_telegram', 'telegram_personal_chat_id',
                'notify_email', 'notify_email_to', 'notify_email_cc',
            ),
            'description': (
                '💡 <b>Telegram Personal Chat ID</b>: відкрийте <b>@userinfobot</b> у Telegram '
                'і надішліть йому будь-яке повідомлення — він поверне ваш Chat ID. '
                'Якщо поле порожнє — сповіщення йдуть в канал із загальних налаштувань.<br>'
                '✉️ <b>Кому / Копія</b>: введіть адресу й натисніть Enter або виберіть у «＋ З акаунтів» — '
                'користувачі Minerva, скриньки пошти, «Кому» загальних сповіщень.'
            ),
        }),
        ('📋 Лог підключення', {
            'fields': ('connection_log',),
            'classes': ('collapse',),
        }),
    )
    readonly_fields = ('last_synced_at', 'connection_log')

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # авто-прийом щойно увімкнули — доставлене, але ще не оприбутковане (за 14 днів) — на склад одразу
        if obj.auto_receive_on_delivered and 'auto_receive_on_delivered' in form.changed_data:
            from .services import purchase
            for order, got in purchase.catch_up():
                messages.success(request, '📦 {} — на склад: {}'.format(
                    order.jlc_order_number or order.jlc_order_id,
                    ', '.join(f'{sku} × {q.normalize():f}' for sku, q in got)))

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name in ('notify_email_to', 'notify_email_cc'):
            from core import email_list      # адреси чипами + «＋ З акаунтів»
            return email_list.formfield(db_field, request)
        if db_field.name == 'default_location':
            return self._boards_location_field(db_field)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    @staticmethod
    def _boards_location_field(db_field):
        """«📍 Склад для плат»: «Автоматично» + активні склади зі значками (збережений неактивний / невідомий — теж)."""
        from django import forms
        from inventory.location_look import label
        from inventory.models import Location
        cur = (JLCConfig.objects.filter(pk=1).values_list('default_location', flat=True).first() or '').strip()
        choices = [('', '🟩 Автоматично — склад типу «Плати (PCB)», без нього — як звичайна закупівля')]
        seen = set()
        for loc in Location.objects.filter(is_active=True).order_by('location_type', 'code'):
            choices.append((loc.code, label(loc) + f' — {loc.get_location_type_display()}'))
            seen.add(loc.code)
        if cur and cur not in seen:
            choices.append((cur, f'{cur} — склад неактивний або його немає'))
        return forms.ChoiceField(choices=choices, required=False, label=db_field.verbose_name,
                                 help_text=db_field.help_text)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        for field in ('access_key', 'secret_key', 'app_id'):
            if field in form.base_fields:
                form.base_fields[field].widget = PasswordInput(render_value=True)
        return form

    def has_add_permission(self, request):
        return not JLCConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj, _ = JLCConfig.objects.get_or_create(pk=1)
        return redirect('admin:jlcpcb_jlcconfig_change', obj.pk)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('test-connection/',
                 self.admin_site.admin_view(self.test_connection_view),
                 name='jlcpcb_config_test'),
            path('sync-orders/',
                 self.admin_site.admin_view(self.sync_orders_view),
                 name='jlcpcb_config_sync'),
            path('status-report/',
                 self.admin_site.admin_view(self.status_report_view),
                 name='jlcpcb_config_status_report'),
            path('pcb-selftest/',
                 self.admin_site.admin_view(self.pcb_selftest_view),
                 name='jlcpcb_config_selftest'),
        ]
        return custom + urls

    def _action_refused(self, request):
        """«🔌 Тест з'єднання», «🔄 Синхронізувати замовлення», «📊 Звіт статусів» пишуть журнал підключення,
        створюють і оновлюють замовлення, надсилають звіт у Telegram / на пошту — лише POST з CSRF (кнопки сторінки
        налаштувань — форми) і з правом змінювати налаштування JLCPCB. Без права — 403 для будь-якого методу;
        GET (старе посилання, закладка) — назад на сторінку налаштувань, нічого не запускається."""
        if not self.has_change_permission(request):
            raise PermissionDenied
        if request.method != 'POST':
            messages.info(request, 'ℹ️ Цю дію запускає кнопка на сторінці налаштувань JLCPCB.')
            return redirect('admin:jlcpcb_jlcconfig_changelist')
        return None

    def test_connection_view(self, request):
        refused = self._action_refused(request)
        if refused:
            return refused
        from .services.api import JLCAPIClient
        cfg = JLCConfig.get()
        client = JLCAPIClient.from_config()
        result = client.test_connection()

        ts  = timezone.now().strftime('%d.%m.%Y %H:%M:%S')
        log = f'[{ts}] Тест з\'єднання\n{result["message"]}\n'
        if result.get('raw'):
            log += f'Відповідь: {json.dumps(result["raw"], ensure_ascii=False)[:400]}\n'

        cfg.connection_log = log + cfg.connection_log[:1000]
        cfg.save(update_fields=['connection_log'])

        if result['ok']:
            messages.success(request, result['message'])
        else:
            messages.error(request, result['message'])

        return redirect('admin:jlcpcb_jlcconfig_change', cfg.pk)

    def sync_orders_view(self, request):
        refused = self._action_refused(request)
        if refused:
            return refused
        from django.core.management import call_command
        from io import StringIO
        buf = StringIO()
        try:
            call_command('sync_jlc_orders', '--force', stdout=buf)
            out = buf.getvalue() or 'Синхронізацію завершено.'
            messages.success(request, f'✅ {out[:400]}')

            cfg = JLCConfig.get()
            ts  = timezone.now().strftime('%d.%m.%Y %H:%M:%S')
            cfg.connection_log = f'[{ts}] Sync\n{out[:600]}\n' + cfg.connection_log[:800]
            cfg.save(update_fields=['connection_log'])
        except Exception as e:
            messages.error(request, f'❌ Помилка синхронізації: {e}')
        return redirect('admin:jlcpcb_jlcconfig_change', JLCConfig.get().pk)

    def pcb_selftest_view(self, request):
        """«🧪 Перевірка замовлення плати»: маленька плата → uploadGerber → audit → calculate → матеріали.
        Нічого не замовляє (services/selftest.py). Результат — повідомлення й журнал підключення."""
        refused = self._action_refused(request)
        if refused:
            return refused
        from .services import selftest, wizard
        cfg = JLCConfig.get()
        try:
            steps = selftest.run(country=(wizard.default_address().get('country') or 'DE'))
        except Exception as e:  # noqa: BLE001 — мережа, відповідь не того вигляду
            logger.warning('JLC selftest failed', exc_info=True)
            steps = [{'name': 'Перевірка', 'ok': False, 'detail': str(e)[:300]}]
        lines = [f"{'✅' if s['ok'] else '❌'} {s['name']}: {s['detail']}" for s in steps]
        ok = all(s['ok'] for s in steps)
        (messages.success if ok else messages.error)(
            request, ('🧪 Замовлення плати через API працює (нічого не замовлено). ' if ok else
                      '🧪 Перевірка зупинилась: ') + ' · '.join(lines[-1:] if not ok else lines[2:4]))
        ts = timezone.now().strftime('%d.%m.%Y %H:%M:%S')
        cfg.connection_log = (f'[{ts}] 🧪 Перевірка замовлення плати\n' + '\n'.join(lines) + '\n'
                              + cfg.connection_log[:1200])
        cfg.save(update_fields=['connection_log'])
        return redirect('admin:jlcpcb_jlcconfig_change', cfg.pk)

    def status_report_view(self, request):
        refused = self._action_refused(request)
        if refused:
            return refused
        from .notifications import notify_jlc_active_orders_summary
        result = notify_jlc_active_orders_summary()
        if result['count'] == 0:
            messages.info(request, 'ℹ️ Активних замовлень немає.')
        else:
            channels = [ch for ch, ok in [('Telegram', result['telegram']), ('Email', result['email'])] if ok]
            if channels:
                messages.success(request, f'✅ Звіт надіслано: {", ".join(channels)} ({result["count"]} замовлень)')
            else:
                messages.warning(request, f'⚠️ {result["count"]} активних замовлень — канали сповіщень не налаштовано.')
        return redirect('admin:jlcpcb_jlcconfig_change', JLCConfig.get().pk)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra = extra_context or {}
        extra['test_url']           = reverse('admin:jlcpcb_config_test')
        extra['sync_url']           = reverse('admin:jlcpcb_config_sync')
        extra['status_report_url']  = reverse('admin:jlcpcb_config_status_report')
        extra['selftest_url']       = reverse('admin:jlcpcb_config_selftest')
        extra['orders_url']         = reverse('admin:jlcpcb_jlcorder_changelist')
        extra['add_order_url']      = reverse('admin:jlcpcb_jlcorder_add')
        extra['orders_count']       = JLCOrder.objects.count()
        extra['active_orders']      = JLCOrder.objects.exclude(
            local_status__in=['delivered', 'cancelled']
        ).count()
        extra['unmatched_count']    = JLCOrder.objects.filter(
            mapping_status=JLCOrder.MappingStatus.UNMATCHED
        ).count()
        cfg = JLCConfig.get()
        extra['jlc_last_synced'] = cfg.last_synced_at
        return super().change_view(request, object_id, form_url, extra_context=extra)


# ── JLCOrder admin ────────────────────────────────────────────────────────────

@admin.register(JLCOrder)
class JLCOrderAdmin(GerberOrderMixin, admin.ModelAdmin):
    change_list_template = 'admin/jlcpcb/jlcorder/change_list.html'
    change_form_template = 'admin/jlcpcb/jlcorder/change_form.html'

    list_display = (
        'gerber_thumb', 'jlc_order_id_link', 'order_type', 'description_short',
        'quantity_col', 'status_badge',
        'files_summary_col', 'tracking_display',
        'order_date', 'shipped_date',
    )
    list_filter   = ('local_status', 'mapping_status', 'order_type')
    search_fields = ('jlc_order_id', 'jlc_order_number', 'description', 'file_names',
                     'tracking_number', 'product__sku')
    ordering      = ('-order_date', '-created_at')
    date_hierarchy = 'order_date'
    readonly_fields = (
        'jlc_status', 'auto_matched_sku', 'last_notified_status',
        'received_qty', 'raw_data', 'created_at', 'updated_at',
        'invoices_display', 'shipment_display',
    )

    fieldsets = (
        ('📋 Замовлення JLCPCB', {
            'fields': (
                'jlc_order_id', 'jlc_order_number', 'order_type',
                'description', 'quantity',
            ),
        }),
        ('🔄 Статус', {
            'fields': ('local_status', 'jlc_status'),
        }),
        ('📦 Доставка', {
            'fields': ('tracking_number', 'tracking_carrier', 'tracking_url'),
        }),
        ('📅 Дати', {
            'fields': ('order_date', 'shipped_date', 'delivered_date', 'expected_date'),
        }),
        ('💰 Вартість', {
            'fields': ('unit_price', 'total_price', 'currency'),
            'classes': ('collapse',),
        }),
        ('🚚 Відстеження посилки', {
            'fields': ('shipment_display',),
        }),
        ('📄 Рахунки (scraper)', {
            'fields': ('invoices_display',),
        }),
        ("🏭 Прив'язка до складу", {
            'fields': ('product', 'mapping_status', 'auto_matched_sku',
                       'purchase_order', 'received_qty'),
        }),
        ('🔔 Сповіщення', {
            'fields': ('last_notified_status',),
            'classes': ('collapse',),
        }),
        ('📝 Нотатки та дані API', {
            'fields': ('notes', 'raw_data', 'created_at', 'updated_at'),
            'classes': ('collapse',),
        }),
    )

    # ── Custom URLs ───────────────────────────────────────────────────────────
    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('<int:pk>/receive/',
                 self.admin_site.admin_view(self.receive_view),
                 name='jlcpcb_jlcorder_receive'),
            path('<int:pk>/match/',
                 self.admin_site.admin_view(self.match_view),
                 name='jlcpcb_jlcorder_match'),
            path('<int:pk>/set-track-only/',
                 self.admin_site.admin_view(self.set_track_only_view),
                 name='jlcpcb_jlcorder_set_track_only'),
            path('<int:pk>/set-ignored/',
                 self.admin_site.admin_view(self.set_ignored_view),
                 name='jlcpcb_jlcorder_set_ignored'),
            path('<int:pk>/refresh/',
                 self.admin_site.admin_view(self.refresh_order_view),
                 name='jlcpcb_jlcorder_refresh'),
            path('<int:pk>/wip-refresh/',
                 self.admin_site.admin_view(self.wip_refresh_view),
                 name='jlcpcb_jlcorder_wip_refresh'),
            path('<int:pk>/gerber-url/',
                 self.admin_site.admin_view(self.gerber_url_refresh_view),
                 name='jlcpcb_jlcorder_gerber_url'),
            path('<int:pk>/order-files/',
                 self.admin_site.admin_view(self.order_files_view),
                 name='jlcpcb_jlcorder_order_files'),
            path('<int:pk>/download-file/',
                 self.admin_site.admin_view(self.download_file_proxy_view),
                 name='jlcpcb_jlcorder_download_file'),
            path('run-sync/',
                 self.admin_site.admin_view(self.run_sync_view),
                 name='jlcpcb_jlcorder_run_sync'),
            path('run-sync-period/',
                 self.admin_site.admin_view(self.run_sync_period_view),
                 name='jlcpcb_jlcorder_run_sync_period'),
            path('run-match/',
                 self.admin_site.admin_view(self.run_match_view),
                 name='jlcpcb_jlcorder_run_match'),
            path('<int:pk>/send-notification/',
                 self.admin_site.admin_view(self.send_notification_view),
                 name='jlcpcb_jlcorder_send_notification'),
            path('<int:pk>/mark-delivered/',
                 self.admin_site.admin_view(self.mark_delivered_view),
                 name='jlcpcb_jlcorder_mark_delivered'),
            # Per-line operations
            path('<int:pk>/line/<int:line_pk>/bind/',
                 self.admin_site.admin_view(self.line_bind_view),
                 name='jlcpcb_jlcorder_line_bind'),
            path('<int:pk>/line/<int:line_pk>/receive/',
                 self.admin_site.admin_view(self.line_receive_view),
                 name='jlcpcb_jlcorder_line_receive'),
            path('<int:pk>/boards/',
                 self.admin_site.admin_view(self.boards_view),
                 name='jlcpcb_jlcorder_boards'),
            # 🔁 повторне замовлення (repeatOrder), ✏️ зі змінами, ✖ скасування — services/reorder.py
            path('<int:pk>/reorder/',
                 self.admin_site.admin_view(self.reorder_view),
                 name='jlcpcb_jlcorder_reorder'),
            path('<int:pk>/previews/',
                 self.admin_site.admin_view(self.previews_view),
                 name='jlcpcb_jlcorder_previews'),
            # 🖼 картинки плати для всіх замовлень без них — черга у фоні (services/previews.start)
            path('previews/fill/',
                 self.admin_site.admin_view(self.previews_fill_view),
                 name='jlcpcb_jlcorder_previews_fill'),
            path('previews/stop/',
                 self.admin_site.admin_view(self.previews_stop_view),
                 name='jlcpcb_jlcorder_previews_stop'),
            path('previews/status/',
                 self.admin_site.admin_view(self.previews_status_view),
                 name='jlcpcb_jlcorder_previews_status'),
            # 📤 свій Gerber з jlcpcb.com (Open API файлів замовлень не віддає) — services/own_gerber.py
            path('<int:pk>/own-gerber/',
                 self.admin_site.admin_view(self.own_gerber_view),
                 name='jlcpcb_jlcorder_own_gerber'),
            path('own-gerber/match/',
                 self.admin_site.admin_view(self.own_gerber_match_view),
                 name='jlcpcb_jlcorder_own_gerber_match'),
            path('own-gerber/assign/',
                 self.admin_site.admin_view(self.own_gerber_assign_view),
                 name='jlcpcb_jlcorder_own_gerber_assign'),
            # 🟩 «Нове PCB замовлення» — форма як на jlcpcb.com (admin_gerber.GerberOrderMixin)
            *self.gerber_urls(),
            path('gerber/<int:pk>/reorder/',
                 self.admin_site.admin_view(self.gerber_reorder_view),
                 name='jlcpcb_gerber_reorder'),
            path('gerber/<int:pk>/raw-quote/',
                 self.admin_site.admin_view(self.gerber_raw_quote_view),
                 name='jlcpcb_gerber_raw_quote'),
            path('<int:pk>/track-refresh/',
                 self.admin_site.admin_view(self.track_refresh_view),
                 name='jlcpcb_jlcorder_track_refresh'),
        ]
        return custom + urls

    def receive_view(self, request, pk):
        order = get_object_or_404(JLCOrder, pk=pk)
        if order.local_status != JLCOrder.LocalStatus.DELIVERED:
            messages.error(request, '❌ Прийом тільки для доставлених замовлень.')
            return redirect('admin:jlcpcb_jlcorder_change', pk)
        from .services import purchase
        got = purchase.receive(order, user=request.user)     # через закупівлю — один шлях на склад
        if got:
            messages.success(request, '✅ На склад: ' + ', '.join(f'{sku} × {q.normalize():f}' for sku, q in got))
        elif not purchase.has_open_stock_lines(JLCOrder.objects.get(pk=pk)):
            messages.warning(request, "⚠️ Нічого оприбутковувати: усе вже на складі або позиції без товару — прив'яжіть товар.")
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    def match_view(self, request, pk):
        order = get_object_or_404(JLCOrder, pk=pk)
        from .services.api import find_product_for_jlc_name
        product, match_type = find_product_for_jlc_name(order.description or order.jlc_order_id)
        if product:
            order.product          = product
            order.mapping_status   = JLCOrder.MappingStatus.MATCHED
            order.auto_matched_sku = product.sku
            order.save(update_fields=['product', 'mapping_status', 'auto_matched_sku', 'updated_at'])
            messages.success(request, f"✅ Прив'язано до {product.sku} ({match_type})")
        else:
            messages.warning(request, "⚠️ Товар не знайдено. Вкажіть вручну у полі «Товар на складі».")
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    def set_track_only_view(self, request, pk):
        JLCOrder.objects.filter(pk=pk).update(mapping_status=JLCOrder.MappingStatus.TRACK_ONLY)
        from .services import purchase
        purchase.sync(JLCOrder.objects.get(pk=pk))            # власна закупівля без отриманого — скасовується
        messages.success(request, '👁 Встановлено: Тільки трекінг')
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    def set_ignored_view(self, request, pk):
        JLCOrder.objects.filter(pk=pk).update(mapping_status=JLCOrder.MappingStatus.IGNORED)
        from .services import purchase
        purchase.sync(JLCOrder.objects.get(pk=pk))
        messages.success(request, '🚫 Замовлення позначено як ігнорувати')
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    def refresh_order_view(self, request, pk):
        """Refresh a single order status from JLCPCB API by batch number."""
        order = get_object_or_404(JLCOrder, pk=pk)
        from .services.api import JLCAPIClient, JLCAPIError, raw_status, status_moves
        from .notifications import notify_jlc_status_change
        if not self.has_change_permission(request, order):
            messages.error(request, '⛔ Немає права змінювати замовлення JLCPCB.')
            return redirect('admin:jlcpcb_jlcorder_change', pk)
        cfg = JLCConfig.get()
        if not cfg.access_key:
            messages.warning(request, '⚠️ API ключі не налаштовано в JLCConfig.')
            return redirect('admin:jlcpcb_jlcorder_change', pk)
        batch = order.jlc_order_number or order.jlc_order_id
        if not batch:
            messages.error(request, '❌ Вкажіть номер замовлення (Batch Number) у полі «Номер замовлення».')
            return redirect('admin:jlcpcb_jlcorder_change', pk)
        try:
            from .services.api import extract_pcb_item, _extract_gerber_images, fetch_order_raw
            from .services import tracking
            client = JLCAPIClient.from_config()
            # V1 + V2 (трек-номер, orderAccessId); картинки Gerber і вибір параметрів Minerva лишаються
            raw    = fetch_order_raw(client, batch, order.raw_data)
            pcb    = extract_pcb_item(raw)
            _extract_gerber_images(pcb, raw)
            old_st = order.local_status

            status_int = pcb.get('orderStatus')
            new_st     = raw_status(raw)       # з усіх позицій: «Скасовано» — лише коли скасовано все
            order.raw_data   = raw
            order.jlc_status = str(status_int) if status_int is not None else ''

            # Fill description from Gerber file name if blank
            if not order.description and pcb.get('fileName'):
                order.description = pcb['fileName']

            if old_st != JLCOrder.LocalStatus.DELIVERED and status_moves(old_st, new_st):
                order.local_status = new_st
                if new_st == 'shipped' and not order.shipped_date:
                    order.shipped_date = timezone.now().date()
                if new_st == 'delivered' and not order.delivered_date:
                    order.delivered_date = timezone.now().date()

            order.save()
            # позиції (статус кожної) і закупівля — так само, як у синхронізації cron
            from .management.commands.sync_jlc_orders import _sync_order_lines
            from .services import purchase
            from .services.api import find_product_for_jlc_name, map_jlc_status
            _sync_order_lines(order, raw, find_product_for_jlc_name, map_jlc_status)
            try:
                purchase.sync(order)
            except Exception:  # noqa: BLE001 — статус уже записано; закупівлю добере cron
                logger.warning('JLC %s: purchase sync after refresh failed', order.jlc_order_id, exc_info=True)
            found = tracking.find(raw) if not order.tracking_number else None
            if found and tracking.apply(order, found[0], found[1], 'JLCPCB API'):
                messages.success(request, f'📦 Трек-номер з JLCPCB: {found[0]}' + (f' ({found[1]})' if found[1] else ''))
            if raw.get('v2_error'):
                messages.warning(request, '⚠️ Деталі V2 (трек-номер) JLCPCB не віддав: ' + raw['v2_error'][:200])
            messages.success(request, f'✅ Статус оновлено: {order.get_local_status_display()}')
            if old_st != order.local_status and order.local_status != order.last_notified_status:
                notify_jlc_status_change(order, old_st, order.local_status)
        except JLCAPIError as e:
            messages.error(request, f'❌ Помилка API: {e}')
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    def _get_wip_candidates(self, order) -> list:
        """
        Return ordered list of (uuid_candidate, source_label) to try for WIP.
        Tries each until one returns non-empty stages.
        """
        from .services.api import access_ids
        raw = order.raw_data if isinstance(order.raw_data, dict) else {}
        candidates = [(a, 'orderAccessId') for a in access_ids(raw)]   # ID замовлення плати з V2

        if raw.get('order_uuid') and raw['order_uuid'] not in [c[0] for c in candidates]:
            candidates.append((raw['order_uuid'], 'order_uuid'))
        if raw.get('orderId') and raw['orderId'] != raw.get('order_uuid'):
            candidates.append((raw['orderId'], 'orderId'))
        if (order.jlc_order_id
                and order.jlc_order_id != order.jlc_order_number
                and order.jlc_order_id not in [c[0] for c in candidates]):
            candidates.append((order.jlc_order_id, 'jlc_order_id'))

        # For website-placed orders: try produceCode (e.g. Y424-2862719A)
        produce_code = next(
            (item.get('pcbItem', {}).get('produceCode', '')
             for item in raw.get('orderItem', [])
             if item.get('pcbItem', {}).get('produceCode')),
            '',
        )
        if produce_code:
            candidates.append((produce_code, 'produceCode'))

        # Last resort: batchNum (jlc_order_number) — website orders may use this
        batch = order.jlc_order_number or order.jlc_order_id
        if batch and batch not in [c[0] for c in candidates]:
            candidates.append((batch, 'batchNum'))

        return candidates

    def wip_refresh_view(self, request, pk):
        """Return WIP production progress via AJAX. Tries multiple UUID candidates."""
        order = get_object_or_404(JLCOrder, pk=pk)
        raw_order = order.raw_data if isinstance(order.raw_data, dict) else {}

        # Parse JSON body (may contain manual_uuid or save_uuid)
        manual_uuid = ''
        try:
            body = json.loads(request.body or '{}')
            manual_uuid = (body.get('manual_uuid') or body.get('save_uuid') or '').strip()
        except (json.JSONDecodeError, AttributeError):
            pass

        # If save_uuid only — persist and return without calling API
        if manual_uuid and not request.body or (manual_uuid and 'save_uuid' in (request.body or b'').decode(errors='replace')):
            pass  # fall through to also call WIP with it

        # If manual UUID given, prepend it to the candidate list
        candidates = self._get_wip_candidates(order)
        if manual_uuid and manual_uuid not in [c[0] for c in candidates]:
            candidates.insert(0, (manual_uuid, 'manual'))

        if not candidates:
            return JsonResponse({
                'ok': False,
                'error': 'Немає жодного ідентифікатора для WIP-запиту.',
            })

        from .services.api import JLCAPIClient, JLCAPIError
        client = JLCAPIClient.from_config()
        debug_tries = []

        for order_uuid, uuid_source in candidates:
            try:
                logger.info('WIP try: orderUUID=%s (source=%s)', order_uuid, uuid_source)
                stages, raw_wip = client.get_pcb_wip(order_uuid)
                debug_tries.append({
                    'uuid': order_uuid, 'source': uuid_source,
                    'stages_count': len(stages),
                    'raw_type': type(raw_wip).__name__,
                    'raw_preview': str(raw_wip)[:300],
                })
                if stages:
                    raw_order['production_steps'] = stages
                    raw_order['order_uuid'] = order_uuid  # save winning UUID
                    order.raw_data = raw_order
                    order.save(update_fields=['raw_data'])
                    return JsonResponse({'ok': True, 'stages': stages,
                                         'uuid_source': uuid_source,
                                         'debug_tries': debug_tries})
                # Save manual UUID even if no stages returned
                if uuid_source == 'manual' and manual_uuid:
                    raw_order['order_uuid'] = manual_uuid
                    order.raw_data = raw_order
                    order.save(update_fields=['raw_data'])
            except JLCAPIError as e:
                debug_tries.append({'uuid': order_uuid, 'source': uuid_source,
                                    'error': str(e)})
                logger.warning('WIP %s failed: %s', uuid_source, e)
            except Exception as e:
                debug_tries.append({'uuid': order_uuid, 'source': uuid_source,
                                    'error': str(e)})

        return JsonResponse({
            'ok': False,
            'no_data': True,
            'error': (
                'JLCPCB WIP API не повернув даних. '
                'Знайдіть orderId: сайт JLCPCB → замовлення → "view progress" → '
                'скопіюйте URL → вставте у поле вище.'
            ),
            'debug_tries': debug_tries,
        })

    def gerber_url_refresh_view(self, request, pk):
        """Re-fetch a fresh Gerber file download URL (pre-signed URLs expire in ~1-4h)."""
        from django.http import JsonResponse
        order = get_object_or_404(JLCOrder, pk=pk)
        batch = order.jlc_order_number or order.jlc_order_id
        if not batch:
            return JsonResponse({'ok': False, 'error': 'Немає номера замовлення'})

        from .services.api import JLCAPIClient, JLCAPIError, extract_pcb_item
        try:
            client  = JLCAPIClient.from_config()
            raw_new = client.get_pcb_order(batch)
            pcb     = extract_pcb_item(raw_new)
            file_url = (pcb or {}).get('orderFileUrl', '')
            if not file_url:
                # Also check top-level
                file_url = raw_new.get('orderFileUrl', '')
            if not file_url:
                return JsonResponse({'ok': False,
                                     'error': 'URL файлу відсутній у відповіді JLCPCB API'})
            # Persist fresh URL in stored raw_data
            raw = order.raw_data if isinstance(order.raw_data, dict) else {}
            for item in raw.get('orderItem', []):
                pb = item.get('pcbItem')
                if pb:
                    pb['orderFileUrl'] = file_url
            order.raw_data = raw
            order.save(update_fields=['raw_data'])
            return JsonResponse({'ok': True, 'url': file_url})
        except JLCAPIError as e:
            return JsonResponse({'ok': False, 'error': str(e)})
        except Exception as e:
            return JsonResponse({'ok': False, 'error': f'Помилка: {e}'})

    def order_files_view(self, request, pk):
        """Fetch fresh order files list from JLCPCB API and return as JSON."""
        from django.http import JsonResponse
        order = get_object_or_404(JLCOrder, pk=pk)
        batch = order.jlc_order_number or order.jlc_order_id
        if not batch:
            return JsonResponse({'ok': False, 'error': 'Немає номера замовлення'})
        from .services.api import JLCAPIClient, JLCAPIError
        try:
            client = JLCAPIClient.from_config()
            files  = client.get_order_files(batch)
            # For files that need auth proxy — replace relative URL with Django proxy URL
            proxy_base = reverse('admin:jlcpcb_jlcorder_download_file', args=[pk])
            for f in files:
                if f.get('needs_proxy'):
                    import urllib.parse
                    f['url'] = proxy_base + '?rel=' + urllib.parse.quote(f['url'], safe='')
            return JsonResponse({'ok': True, 'files': files, 'count': len(files)})
        except JLCAPIError as e:
            return JsonResponse({'ok': False, 'error': str(e)})
        except Exception as e:
            logger.error('order_files_view pk=%s: %s', pk, e, exc_info=True)
            return JsonResponse({'ok': False, 'error': f'Помилка: {e}'})

    def download_file_proxy_view(self, request, pk):
        """Proxy file download from JLCPCB API — adds authentication headers."""
        from django.http import HttpResponse, HttpResponseBadRequest
        get_object_or_404(JLCOrder, pk=pk)
        rel_url = request.GET.get('rel', '')
        if not rel_url or not rel_url.startswith('/'):
            return HttpResponseBadRequest('Invalid rel URL')
        from .services.api import JLCAPIClient, JLCAPIError
        try:
            client = JLCAPIClient.from_config()
            content, content_type, filename = client.download_file(rel_url)
            resp = HttpResponse(content, content_type=content_type)
            safe_name = filename.encode('ascii', 'ignore').decode()
            resp['Content-Disposition'] = f'attachment; filename="{safe_name}"'
            resp['Content-Length'] = len(content)
            return resp
        except JLCAPIError as e:
            return HttpResponse(f'❌ {e}', status=502, content_type='text/plain; charset=utf-8')
        except Exception as e:
            logger.error('download_file_proxy pk=%s: %s', pk, e, exc_info=True)
            return HttpResponse(f'❌ Помилка: {e}', status=500,
                                content_type='text/plain; charset=utf-8')

    def run_sync_view(self, request):
        from django.core.management import call_command
        from io import StringIO
        buf = StringIO()
        try:
            call_command('sync_jlc_orders', '--force', stdout=buf)
            messages.success(request, f'✅ {buf.getvalue()[:300] or "Синхронізацію завершено."}')
        except Exception as e:
            import traceback
            logger.error('Sync failed: %s', traceback.format_exc())
            messages.error(request, f'❌ {e}')
        return redirect('admin:jlcpcb_jlcorder_changelist')

    def run_sync_period_view(self, request):
        """Sync with specific period from GET params: ?days=30 or ?date_from=&date_to="""
        from django.core.management import call_command
        from io import StringIO
        buf  = StringIO()
        days = None
        date_from = request.GET.get('date_from', '').strip()
        date_to   = request.GET.get('date_to',   '').strip()
        try:
            if date_from and date_to:
                # Custom range — convert to days from today
                from datetime import date
                d_from = date.fromisoformat(date_from)
                d_to   = date.fromisoformat(date_to)
                days   = (date.today() - d_from).days + 1
                label  = f'{date_from} → {date_to}'
            else:
                days  = int(request.GET.get('days', 90))
                label = f'{days} днів'
            call_command('sync_jlc_orders', '--force', f'--days={days}', stdout=buf)
            out = buf.getvalue() or 'Синхронізацію завершено.'
            messages.success(request, f'✅ Синхронізація ({label}): {out[:300]}')
            cfg = JLCConfig.get()
            ts  = timezone.now().strftime('%d.%m.%Y %H:%M:%S')
            cfg.connection_log = f'[{ts}] Sync ({label})\n{out[:500]}\n' + cfg.connection_log[:700]
            cfg.save(update_fields=['connection_log'])
        except Exception as e:
            messages.error(request, f'❌ Помилка синхронізації: {e}')
        return redirect('admin:jlcpcb_jlcorder_changelist')

    def run_match_view(self, request):
        from django.core.management import call_command
        from io import StringIO
        buf = StringIO()
        try:
            call_command('sync_jlc_orders', '--match-only', stdout=buf)
            messages.success(request, f'✅ {buf.getvalue()[:300] or "Авто-матч виконано."}')
        except Exception as e:
            messages.error(request, f'❌ {e}')
        return redirect('admin:jlcpcb_jlcorder_changelist')

    def mark_delivered_view(self, request, pk):
        """Manually mark a shipped order as delivered."""
        order = get_object_or_404(JLCOrder, pk=pk)
        if order.local_status not in (JLCOrder.LocalStatus.SHIPPED, JLCOrder.LocalStatus.MANUFACTURED):
            messages.warning(request, '⚠️ Позначити доставленим можна лише для відправлених замовлень.')
            return redirect('admin:jlcpcb_jlcorder_change', pk)
        from .services import purchase
        got = purchase.deliver(order, source='вручну', user=request.user)
        messages.success(request, f'✅ {order.jlc_order_id} позначено як доставлено.')
        if got:
            messages.success(request, '📦 Авто-прийом: ' + ', '.join(f'{sku} × {q.normalize():f}' for sku, q in got))
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    def send_notification_view(self, request, pk):
        """Send current order status to Telegram/email immediately (test/manual)."""
        order = get_object_or_404(JLCOrder, pk=pk)
        from .notifications import notify_jlc_status_change
        cfg = JLCConfig.get()
        if not cfg.notify_telegram and not cfg.notify_email:
            messages.warning(request, '⚠️ Сповіщення вимкнено в налаштуваннях JLCConfig.')
        else:
            notify_jlc_status_change(order, order.local_status, order.local_status, force=True)
            channels = []
            if cfg.notify_telegram:
                channels.append('Telegram')
            if cfg.notify_email:
                channels.append('Email')
            messages.success(request, f'🔔 Сповіщення надіслано: {", ".join(channels)} — {order.jlc_order_id}')
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    # ── Per-line bind / receive ───────────────────────────────────────────────

    def line_bind_view(self, request, pk, line_pk):
        """Bind a product to a specific JLCOrderLine."""
        from django.template.response import TemplateResponse
        from inventory.models import Product

        from django.core.exceptions import PermissionDenied
        from .services import boards
        order = get_object_or_404(JLCOrder, pk=pk)
        line  = get_object_or_404(JLCOrderLine.objects.select_related('product', 'order'), pk=line_pk, order=order)
        if not self.has_view_or_change_permission(request, order):
            raise PermissionDenied
        can_change = self.has_change_permission(request, order)

        if request.method == 'POST':
            if not can_change:                                # змінює позицію й закупівлю — лише з правом
                raise PermissionDenied
            if request.POST.get('action') == 'unlink':        # 🔓 позиція без товару (закупівля — теж)
                try:
                    old = line.product.sku if line.product_id else ''
                    boards.unlink(line)
                    messages.success(request, f"🔓 {line.file_name[:40]} — відв'язано від {old}")
                except boards.BoardsError as e:
                    messages.error(request, f'❌ {e}')
                return redirect('admin:jlcpcb_jlcorder_change', pk)
            sku = request.POST.get('sku', '').strip()
            if sku:
                product = Product.objects.filter(sku__iexact=sku).first()
                if product:
                    try:
                        boards.bind(line, product)            # 🛒 і позиція закупівлі, і товар замовлення
                        messages.success(request, f"✅ {line.file_name[:40]} → {product.sku}")
                    except boards.BoardsError as e:
                        messages.error(request, f'❌ {e}')
                    return redirect('admin:jlcpcb_jlcorder_change', pk)
                else:
                    messages.error(request, f'❌ SKU «{sku}» не знайдено в каталозі.')
            else:
                messages.error(request, '❌ Введіть SKU товару.')

        # Suggest best match
        from .services.api import find_product_for_jlc_name
        suggested, _ = find_product_for_jlc_name(line.file_name)
        products = list(Product.objects.filter(
            sku__icontains=line.file_name.split('_')[0]
        ).values('sku', 'name')[:20]) if line.file_name else []

        return TemplateResponse(request, 'admin/jlcpcb/jlcorder/line_bind.html', {
            **self.admin_site.each_context(request),
            'boards_url': reverse('admin:jlcpcb_jlcorder_boards', args=[pk]) + f'?line={line.pk}',
            'is_received': boards.received(line) if line.product_id else False,
            'can_change': can_change,
            'title':     f"Прив'язати товар: {line.file_name[:50]}",
            'order':     order,
            'line':      line,
            'suggested': suggested,
            'products':  products,
            'back_url':  reverse('admin:jlcpcb_jlcorder_change', args=[pk]),
            'opts':      JLCOrder._meta,
        })

    def boards_view(self, request, pk):
        """🟩 Товари для плат: позиції без товару → створити товар (або взяти наявний) і прив'язати
        (jlcpcb/services/boards.py). GET — сторінка, POST — з правом змінювати замовлення JLC (створити товар —
        ще й inventory.add_product)."""
        from decimal import Decimal
        from django.core.exceptions import PermissionDenied
        from django.template.response import TemplateResponse
        from inventory import category_badges
        from inventory.location_look import badge
        from inventory.models import Location, Product
        from .services import boards
        order = get_object_or_404(JLCOrder, pk=pk)
        if not self.has_view_or_change_permission(request, order):
            raise PermissionDenied
        can_change = self.has_change_permission(request, order)
        can_add = request.user.has_perm('inventory.add_product')
        back = reverse('admin:jlcpcb_jlcorder_change', args=[pk])
        if request.method == 'POST':
            if not can_change:
                raise PermissionDenied
            rows = []
            try:
                count = min(int(request.POST.get('count') or 0), 200)
            except ValueError:
                count = 0
            for i in range(count):
                if request.POST.get(f'g-{i}-on'):
                    row = {f: request.POST.get(f'g-{i}-{f}', '') for f in ('key', 'sku', 'name', 'kind', 'category')}
                    row['others'] = bool(request.POST.get(f'g-{i}-others'))
                    row['remember'] = bool(request.POST.get(f'g-{i}-remember'))
                    rows.append(row)
            if not rows:
                messages.warning(request, '⚠️ Нічого не вибрано.')
                return redirect(request.get_full_path())
            res = boards.create(order, rows, user=request.user, receive_now=bool(request.POST.get('receive_now')),
                                can_add=can_add)
            for sku in res['created']:
                product = Product.objects.filter(sku=sku).first()
                if product is not None:
                    self.log_addition(request, product,
                                      f'🟩 з замовлення JLCPCB {order.jlc_order_number or order.jlc_order_id}')
            if res['created']:
                messages.success(request, '🟩 Створено товари: ' + ', '.join(res['created']))
            if res['bound']:
                messages.success(request, "🔗 Прив'язано до наявних: " + ', '.join(res['bound']))
            if res['lines']:
                messages.info(request, f"Позицій прив'язано: {res['lines']} · замовлення: " + ', '.join(res['orders']))
            for head in res['remembered']:
                messages.info(request, f"🧷 Наступні файли «{head}_…» з JLCPCB — теж цей товар (Прив'язки JLC → товар)")
            for sku, qty, code in res['received']:
                messages.success(request, f'📥 На склад {code}: {sku} × {qty.normalize():f}')
            for err in res['errors']:
                messages.error(request, '❌ ' + err)
            return redirect(back)

        only = request.GET.get('line')
        only = int(only) if only and only.isdigit() else None
        groups = boards.groups(order, only_line=only)
        bound = order.lines.filter(pk=only, product__isnull=False).select_related('product').first() if only else None
        if bound is not None and not any(g.get('rebind') is not None for g in groups):
            messages.warning(request, f"⚠️ {bound.file_name[:50]} уже прийнято на склад як {bound.product.sku} — "
                                      f"товар позиції не змінюється. Плати на складі можна перенести «🔀 Перемістити» "
                                      f"або коригуванням.")
        loc = boards.location()
        closed = boards.closed_without_stock(order)
        for g in groups:
            g['closed_qty'] = sum((q for ln, q in closed if ln in g['lines']), Decimal('0'))
        cfg = JLCConfig.get()
        return TemplateResponse(request, 'admin/jlcpcb/jlcorder/boards.html', {
            **self.admin_site.each_context(request),
            'title': f'🟩 Товари для плат · {order.jlc_order_number or order.jlc_order_id}',
            'order': order, 'groups': groups, 'opts': JLCOrder._meta, 'original': order,
            'kinds': Product.Kind.choices, 'categories': category_badges.choices(),
            'location': loc, 'location_badge': badge(loc, name=True) if loc else '',
            'location_set': bool((cfg.default_location or '').strip()),
            'settings_url': reverse('admin:jlcpcb_jlcconfig_change', args=[cfg.pk]),
            'new_location_url': reverse('admin:inventory_location_add') + '?location_type=pcb&name=%D0%9F%D0%BB%D0%B0%D1%82%D0%B8',
            'closed': bool(closed), 'delivered': order.local_status == JLCOrder.LocalStatus.DELIVERED,
            'can_change': can_change, 'can_add': can_add, 'back_url': back,
            'pcb_type': Location.LocationType.PCB.label,
        })

    def line_receive_view(self, request, pk, line_pk):
        """Receive a specific JLCOrderLine into inventory."""
        order = get_object_or_404(JLCOrder, pk=pk)
        line  = get_object_or_404(JLCOrderLine, pk=line_pk, order=order)

        if order.local_status != JLCOrder.LocalStatus.DELIVERED:
            messages.error(request, '❌ Прийом тільки для доставлених замовлень.')
            return redirect('admin:jlcpcb_jlcorder_change', pk)
        if not line.product_id:
            messages.error(request, "❌ Спочатку прив'яжіть товар до цієї позиції.")
            return redirect('admin:jlcpcb_jlcorder_change', pk)

        from .services import purchase
        got = purchase.receive(order, user=request.user, line=line)     # через позицію закупівлі
        if got:
            messages.success(request, '✅ На склад: ' + ', '.join(f'{sku} × {q.normalize():f}' for sku, q in got))
        else:
            messages.warning(request, '⚠️ Прийом вже виконано або кількість = 0.')
        return redirect('admin:jlcpcb_jlcorder_change', pk)

    # ── Gerber ordering workflow ──────────────────────────────────────────────

    def gerber_raw_quote_view(self, request, pk):
        """Debug: return raw_data of an order as pretty JSON — helps diagnose image URL issues."""
        order = get_object_or_404(JLCOrder, pk=pk)
        raw = order.raw_data if isinstance(order.raw_data, dict) else {}
        # Highlight image-relevant keys
        summary = {
            'gerber_top':    raw.get('gerber_top', '⚠️ not stored'),
            'gerber_bottom': raw.get('gerber_bottom', '⚠️ not stored'),
            'pcb_param':     raw.get('pcb_param', '⚠️ not stored'),
            'all_top_level_keys': list(raw.keys()),
        }
        from django.http import HttpResponse
        return HttpResponse(
            json.dumps(summary, ensure_ascii=False, indent=2),
            content_type='application/json; charset=utf-8',
        )

    def gerber_reorder_view(self, request, pk):
        """Стара адреса «повторного замовлення» — тепер сторінка 🔁 (repeatOrder)."""
        return redirect('admin:jlcpcb_jlcorder_reorder', pk)

    def previews_view(self, request, pk):
        """«🖼 Отримати картинки плати» (POST, право змінювати): Gerber замовлення → перевірка JLCPCB → копія
        картинок у MEDIA (services/previews.from_gerber). Для замовлень з сайту JLCPCB і старих, де посилання
        JLCPCB вже не діють."""
        order = get_object_or_404(JLCOrder, pk=pk)
        back = redirect('admin:jlcpcb_jlcorder_change', pk)
        if request.method != 'POST':
            return back
        if not self.has_change_permission(request, order):
            raise PermissionDenied
        from .services import previews, wizard
        client = wizard.client_or_none()
        if client is None:
            messages.error(request, 'Немає ключів JLCPCB API — впишіть їх у «⚙️ Налаштування JLCPCB».')
            return back
        try:
            previews.fill_one(order, client)
        except Exception as e:  # noqa: BLE001 — відмова JLCPCB, мережа, диск
            logger.info('JLC order %s: previews failed', pk, exc_info=True)
            messages.error(request, f'🖼 Не вдалося отримати картинки: {previews.why(e)}')
        else:
            messages.success(request, '🖼 Картинки плати збережено в Minerva.')
        return back

    def _list_back(self, request):
        """Назад до списку замовлень з тими самими фільтрами (qs — рядок запиту списку)."""
        from django.http import QueryDict
        url = reverse('admin:jlcpcb_jlcorder_changelist')
        qs = QueryDict(request.POST.get('qs', '')).urlencode()
        return redirect(f'{url}?{qs}' if qs else url)

    def _previews_queue(self, request, ids=None):
        """Запустити чергу «🖼 Картинки плат» (усі без картинок або вибрані) з повідомленням людині."""
        from .services import previews, wizard
        if wizard.client_or_none() is None:
            messages.error(request, 'Немає ключів JLCPCB API — впишіть їх у «⚙️ Налаштування JLCPCB».')
        elif previews.state().get('running'):
            messages.info(request, '🖼 Картинки плат уже отримуються — хід видно над списком.')
        elif ids is not None and not ids:
            messages.info(request, '🖼 Серед вибраних немає замовлень плат (PCB / PCBA).')
        elif ids is None and not previews.missing().exists():
            messages.info(request, '🖼 Усі замовлення плат уже мають картинки.')
        elif previews.start(request.user, ids):
            messages.success(request, '🖼 Minerva по черзі бере картинки плат з JLCPCB — хід видно над списком. '
                                      'Нічого не замовляється.')
        else:
            messages.error(request, '🖼 Не вдалося запустити — спробуйте ще раз за хвилину.')

    def previews_fill_view(self, request):
        """«🖼 Картинки плат» над списком (POST, право змінювати): усі замовлення плат без картинок — у фоні."""
        back = self._list_back(request)
        if request.method != 'POST':
            return back
        if not self.has_change_permission(request):
            raise PermissionDenied
        self._previews_queue(request)
        return back

    def previews_stop_view(self, request):
        """«⏹ Зупинити» чергу картинок (POST, право змінювати): поточне замовлення закінчиться, решта — ні."""
        back = self._list_back(request)
        if request.method != 'POST':
            return back
        if not self.has_change_permission(request):
            raise PermissionDenied
        from .services import previews
        if previews.stop():
            messages.info(request, '⏹ Отримання картинок зупиниться після поточного замовлення.')
        return back

    def previews_status_view(self, request):
        """Хід черги «🖼 Картинки плат» для смуги над списком (JSON, право переглядати замовлення)."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        from django.http import JsonResponse
        from .services import previews
        st = previews.state()
        out = {k: st.get(k) for k in ('running', 'stalled', 'stopped', 'total', 'done', 'ok', 'failed', 'current',
                                      'by', 'started', 'finished', 'error')}
        out['errors'] = [{'number': e.get('number') or '', 'error': e.get('error') or '',
                          'url': reverse('admin:jlcpcb_jlcorder_change', args=[e['pk']])}
                         for e in (st.get('errors') or []) if isinstance(e, dict) and e.get('pk')]
        out['missing'] = previews.missing().count()
        return JsonResponse(out)

    # ── 📤 Свій Gerber з jlcpcb.com ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _upload(request):
        """(байти, назва) файлу з форми; завеликий — OwnGerberError ще до читання."""
        from .services import own_gerber
        f = request.FILES.get('file')
        if f is None:
            raise own_gerber.OwnGerberError('Виберіть файл Gerber (.zip / .rar).')
        if f.size > own_gerber.MAX_BYTES:
            raise own_gerber.OwnGerberError('Файл більший за 50 МБ.')
        return f.read(), f.name

    def own_gerber_view(self, request, pk):
        """«📤 Свій Gerber» у картці (POST, право змінювати): файл з jlcpcb.com → при замовленні → картинки плати
        (перевірка JLCPCB); «✏️ Зі змінами» далі бере цей файл."""
        order = get_object_or_404(JLCOrder, pk=pk)
        back = redirect('admin:jlcpcb_jlcorder_change', pk)
        if request.method != 'POST':
            return back
        if not self.has_change_permission(request, order):
            raise PermissionDenied
        from .services import own_gerber, previews, wizard
        try:
            data, name = self._upload(request)
            codes = [b['code'] for b in own_gerber.boards(order) if b['code']]
            code = (request.POST.get('code') or '').strip().upper()
            if code not in {c.upper() for c in codes}:
                hits = [c for c in own_gerber.codes_in(name) if c in {x.upper() for x in codes}]
                code = hits[0] if hits else (codes[0].upper() if len(codes) == 1 else '')
            entry = own_gerber.store(order, data, name, code, request.user)
        except own_gerber.OwnGerberError as e:
            messages.error(request, f'📤 {e}')
            return back
        except OSError as e:
            logger.exception('JLC order %s: own Gerber not saved', pk)
            messages.error(request, f'📤 Не вдалося зберегти файл: {e}')
            return back
        client = wizard.client_or_none()
        if client is None:
            messages.warning(request, f'📤 Файл «{entry["name"]}» збережено. Картинки — коли будуть ключі JLCPCB API.')
            return back
        try:
            previews.fill_one(order, client)
        except Exception as e:  # noqa: BLE001 — відмова JLCPCB, мережа: файл уже збережено
            logger.info('JLC order %s: previews from own Gerber failed', pk, exc_info=True)
            messages.warning(request, f'📤 Файл «{entry["name"]}» збережено, але картинки не вийшли: {previews.why(e)}')
        else:
            messages.success(request, f'📤 Файл «{entry["name"]}» збережено, 🖼 картинки плати — теж.')
        return back

    def own_gerber_match_view(self, request):
        """Файл, кинутий на список (POST, по одному): перевірити й покласти у «вхідні» → до яких замовлень підходить
        (за кодом плати в назві або за назвою Gerber). JSON {ok, ref, name, size, candidates, error}."""
        if request.method != 'POST':
            return JsonResponse({'ok': False, 'error': 'POST'}, status=405)
        if not self.has_change_permission(request):
            return JsonResponse({'ok': False, 'error': 'Немає права змінювати замовлення JLCPCB.'}, status=403)
        from .services import own_gerber, previews
        try:
            data, name = self._upload(request)
            name = own_gerber.check(data, name)
            ref = own_gerber.inbox_put(data, name)
        except own_gerber.OwnGerberError as e:
            return JsonResponse({'ok': False, 'name': getattr(request.FILES.get('file'), 'name', ''),
                                 'error': str(e)})
        with_pictures = previews.saved_pks()
        cands = [dict(c, pictures=c['pk'] in with_pictures,
                      url=reverse('admin:jlcpcb_jlcorder_change', args=[c['pk']]))
                 for c in own_gerber.match(name)]
        return JsonResponse({'ok': True, 'ref': ref, 'name': name, 'size': len(data), 'candidates': cands})

    def own_gerber_assign_view(self, request):
        """«✓ Прив'язати» (POST JSON {items: [{ref, pks}]}): кожен файл — до вибраних замовлень (код плати — заново
        на сервері), потім черга «🖼 Картинки плат» для них."""
        if request.method != 'POST':
            return JsonResponse({'ok': False, 'error': 'POST'}, status=405)
        if not self.has_change_permission(request):
            return JsonResponse({'ok': False, 'error': 'Немає права змінювати замовлення JLCPCB.'}, status=403)
        from .services import own_gerber, previews, wizard
        try:
            body = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'ok': False, 'error': 'Незрозумілий запит.'}, status=400)
        items = body.get('items') if isinstance(body, dict) else None
        if not isinstance(items, list):
            return JsonResponse({'ok': False, 'error': 'Незрозумілий запит.'}, status=400)
        kinds = (JLCOrder.OrderType.PCB, JLCOrder.OrderType.PCBA)
        saved, failed, pks = 0, [], []
        for it in items[:200]:
            if not isinstance(it, dict):
                continue
            ref = str(it.get('ref') or '')
            got = own_gerber.inbox_take(ref)
            if got is None:
                failed.append('Файл уже не чекає — киньте його ще раз.')
                continue
            data, name = got
            want = {int(x) for x in (it.get('pks') or []) if str(x).isdigit()}
            orders = list(JLCOrder.objects.filter(pk__in=want, order_type__in=kinds))
            codes = {c['pk']: c['code'] for c in own_gerber.match(name, orders)}
            for order in orders:
                try:
                    own_gerber.store(order, data, name, codes.get(order.pk, ''), request.user)
                except (own_gerber.OwnGerberError, OSError) as e:
                    failed.append(f'{order.jlc_order_number or order.pk}: {e}')
                    continue
                saved += 1
                pks.append(order.pk)
            own_gerber.inbox_drop(ref)
        queued, pks = False, list(dict.fromkeys(pks))         # замовлення з кількома файлами — у черзі раз
        if pks and wizard.client_or_none() is not None and not previews.state().get('running'):
            queued = previews.start(request.user, pks)
        return JsonResponse({'ok': True, 'saved': saved, 'failed': failed, 'queued': bool(queued),
                             'running': bool(previews.state().get('running'))})

    def reorder_view(self, request, pk):
        """🔁 Повторне замовлення JLCPCB: GET — що можна замовити знову (V2), POST action=place — repeatOrder,
        action=changes — чернетка «по кроках» з Gerber цього замовлення, action=cancel — скасувати партію."""
        from django.template.response import TemplateResponse
        from .services import reorder, wizard
        order = get_object_or_404(JLCOrder, pk=pk)
        if not self.has_view_permission(request, order):
            raise PermissionDenied
        can = self.has_change_permission(request, order) and self.has_add_permission(request)
        can_draft = can and request.user.has_perm('jlcpcb.add_jlcdraft') and request.user.has_perm('jlcpcb.change_jlcdraft')
        back = reverse('admin:jlcpcb_jlcorder_change', args=[pk])
        posted = {}
        if request.method == 'POST':
            action = request.POST.get('action')
            if not can or (action == 'changes' and not can_draft):
                messages.error(request, '⛔ Немає права замовляти в JLCPCB.')
                return redirect(request.path)
            try:
                if action == 'changes':
                    d = reorder.draft_with_changes(order, request.user, code=request.POST.get('code', ''))
                    messages.success(request, '✏️ Чернетку створено з Gerber і параметрами замовлення — змініть, '
                                              'що потрібно, і замовте як нове.')
                    if order.order_type == JLCOrder.OrderType.PCBA:      # монтаж — лише «по кроках»
                        return redirect('admin:jlcpcb_jlcdraft_change', d.pk)
                    return redirect(reverse('admin:jlcpcb_gerber_page') + f'?draft={d.pk}')
                if action == 'cancel':
                    messages.success(request, reorder.cancel(order, request.user,
                                                             confirm=request.POST.get('confirm') == '1'))
                    return redirect(back)
                picks = {aid: request.POST.get(f'qty_{aid}') for aid in request.POST.getlist('pick')}
                address = {k: request.POST.get(f'addr_{k}', '') for k in wizard.ADDRESS_FIELDS}
                res = reorder.place(order, request.user, picks, address, request.POST.get('shipping_method', ''),
                                    vat=request.POST.get('vat', ''), confirm=request.POST.get('confirm') == '1')
                messages.success(request, res['message'])
                return redirect('admin:jlcpcb_jlcorder_change', res['order'].pk)
            except (reorder.ReorderError, wizard.WizardError) as e:
                messages.error(request, f'❌ {e}')
                posted = {'address': {k: request.POST.get(f'addr_{k}', '') for k in wizard.ADDRESS_FIELDS},
                          'shipping_method': request.POST.get('shipping_method', ''),
                          'vat': request.POST.get('vat', '')}
            except Exception as e:  # noqa: BLE001 — незвична відповідь JLCPCB: причина на сторінці, а не 500
                logger.exception('JLC reorder page %s: %s failed', pk, action)
                messages.error(request, f'❌ Не вдалося: {e}'[:400] + {
                    'changes': '',
                    'cancel': ' — перевірте стан замовлення на jlcpcb.com (My Orders).',
                }.get(action, ' — перш ніж натискати ще раз, перевірте My Orders на jlcpcb.com: замовлення могло '
                              'створитися.'))
                posted = {'address': {k: request.POST.get(f'addr_{k}', '') for k in wizard.ADDRESS_FIELDS},
                          'shipping_method': request.POST.get('shipping_method', ''),
                          'vat': request.POST.get('vat', '')}
        p = reorder.plan(order)
        address = posted.get('address') or p['address']
        return TemplateResponse(request, 'admin/jlcpcb/jlcorder/reorder.html', {
            **self.admin_site.each_context(request), 'title': 'Повторне замовлення', 'opts': JLCOrder._meta,
            'order': order, 'batch': order.jlc_order_number or order.jlc_order_id, 'back_url': back, 'p': p,
            'can': can, 'can_draft': can_draft,
            'address_fields': [{**f, 'value': address.get(f['key'], '')} for f in p['address_fields']],
            'shipping_method': posted.get('shipping_method') or p['shipping_method'],
            'vat': posted.get('vat', p['vat']),
        })

    # ── List display ──────────────────────────────────────────────────────────

    @admin.display(description='Замовлення', ordering='jlc_order_id')
    def jlc_order_id_link(self, obj):
        return format_html(
            '<a href="{}" style="font-family:monospace;font-weight:600">{}</a>',
            f'/admin/jlcpcb/jlcorder/{obj.pk}/change/',
            obj.jlc_order_id,
        )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('lines__product')

    def _items(self, obj):
        """Позиції замовлення раз на рядок списку (колонки «Опис» і «Кількість» беруть ті самі)."""
        cached = getattr(obj, '_jlc_items', None)
        if cached is None:
            cached = obj._jlc_items = contents.items(obj)
        return cached

    @admin.display(description='Опис')
    def description_short(self, obj):
        found = self._items(obj)
        if len(found) > 1:
            # Кілька файлів — що саме в замовленні, а не назва першого файлу
            from django.utils.html import format_html_join
            files = '\n'.join(f'{it.file_name} × {it.qty}' for it in found)
            gs = contents.groups(found)
            rows = format_html_join(
                '', '<span style="display:block;white-space:nowrap">{}{} <b>×{}</b></span>',
                (('' if g.linked else '⬜ ', g.name, g.qty_text) for g in gs[:contents.COMPACT_GROUPS + 1]),
            )
            more = len(gs) - (contents.COMPACT_GROUPS + 1)
            return format_html(
                '<span title="{}" translate="no">{}</span>{}', files, rows,
                format_html('<span style="display:block;font-size:10px;color:var(--text-dim)">… +{}</span>', more)
                if more > 0 else '',
            )
        txt = obj.description or ''
        if len(txt) > 45:
            return format_html('<span title="{}">{}&hellip;</span>', txt, txt[:45])
        return txt or '—'

    @admin.display(description='Кількість (шт)')
    def quantity_col(self, obj):
        found = self._items(obj)
        if len(found) > 1:
            return format_html(
                '<b>{}</b><span style="display:block;font-size:10px;color:var(--text-dim)" '
                'title="Разом усіх позицій замовлення">{}</span>',
                contents.total_qty(found), f'{len(found)} поз.',
            )
        return found[0].qty if found else obj.quantity

    _STATUS_UK_SHORT = {
        'ordered': 'Замовлено', 'reviewed': 'Перевірено', 'in_production': 'Виробництво',
        'manufactured': 'Виготовлено', 'shipped': 'Відправлено',
        'delivered': 'Доставлено', 'cancelled': 'Скасовано',
    }

    @admin.display(description='📄 Рахунки (scraper)')
    def invoices_display(self, obj):
        docs = list(obj.scraper_documents.select_related('expense').all())
        if not docs:
            return format_html('<span style="color:var(--text-dim)">Рахунків немає — scraper не завантажував</span>')
        rows = []
        for d in docs:
            amount_str = f'{d.amount} {d.currency}' if d.amount else '—'
            pdf_link = (
                format_html('<a href="/media/{}" target="_blank">📄 PDF</a>', d.file)
                if d.file else '—'
            )
            exp_link = (
                format_html(
                    '<a href="/admin/accounting/expense/{}/change/" style="color:var(--link-fg)">💰 Витрата #{}</a>',
                    d.expense_id, d.expense_id,
                )
                if d.expense_id else '—'
            )
            rows.append(format_html(
                '<tr>'
                '<td style="padding:3px 10px;font-family:monospace">{}</td>'
                '<td style="padding:3px 10px">{}</td>'
                '<td style="padding:3px 10px">{}</td>'
                '<td style="padding:3px 10px">{}</td>'
                '</tr>',
                d.batch_num, amount_str, pdf_link, exp_link,
            ))
        rows_html = format_html('{}' * len(rows), *rows)
        return format_html(
            '<table style="border-collapse:collapse;font-size:13px">'
            '<tr style="color:var(--text-dim);font-size:11px">'
            '<th style="padding:3px 10px;text-align:left">Batch #</th>'
            '<th style="padding:3px 10px;text-align:left">Сума</th>'
            '<th style="padding:3px 10px;text-align:left">PDF</th>'
            '<th style="padding:3px 10px;text-align:left">Бухгалтерія</th>'
            '</tr>{}</table>',
            rows_html,
        )

    @admin.display(description='🚚 Відстеження посилки')
    def shipment_display(self, obj):
        shipment = obj.shipments.select_related('carrier').first()
        refresh_url = reverse('admin:jlcpcb_jlcorder_track_refresh', args=[obj.pk])

        if not obj.tracking_number:
            return format_html(
                '<span style="color:var(--text-dim)">Трекінг-номер не вказаний</span>'
            )

        if not shipment:
            return format_html(
                '<span style="color:var(--text-dim)">Відправлення не створено — '
                'збережіть замовлення з трекінг-номером</span>'
            )

        _SHIP_COLORS = {
            'draft':       ('#607d8b', '📝'),
            'submitted':   ('#1976d2', '📤'),
            'label_ready': ('#0288d1', '🏷️'),
            'in_transit':  ('#f57c00', '🚚'),
            'delivered':   ('#388e3c', '✅'),
            'error':       ('#d32f2f', '❌'),
            'cancelled':   ('#757575', '🚫'),
        }
        color, icon = _SHIP_COLORS.get(shipment.status, ('#607d8b', ''))
        status_label = f'{icon} {shipment.get_status_display()}'
        if shipment.carrier_status_label:
            status_label += f' — {shipment.carrier_status_label}'

        eta_str = ''
        if shipment.eta_to:
            eta_str = f' · ETA {shipment.eta_to:%d.%m.%Y}'
        elif shipment.carrier_eta:
            eta_str = f' · ETA {shipment.carrier_eta:%d.%m.%Y}'

        shipment_link = format_html(
            '<a href="{}" style="color:var(--link-fg)">Відправлення #{}</a>',
            reverse('admin:shipping_shipment_change', args=[shipment.pk]),
            shipment.pk,
        )

        return format_html(
            '<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">'
            '<span style="color:{};font-weight:600">{}{}</span>'
            '{}'
            '<a class="button" href="{}" style="font-size:12px;padding:3px 10px">'
            '🔄 Оновити трекінг</a>'
            '</div>',
            color, status_label, eta_str, shipment_link, refresh_url,
        )

    def track_refresh_view(self, request, pk):
        from django.http import HttpResponseRedirect
        order = get_object_or_404(JLCOrder, pk=pk)
        change_url = reverse('admin:jlcpcb_jlcorder_change', args=[pk])

        if not order.tracking_number:
            messages.error(request, '❌ Трекінг-номер не вказаний.')
            return HttpResponseRedirect(change_url)

        # Ensure Shipment exists
        try:
            from shipping.services.import_tracking import ensure_shipment_for_jlc_order
            shipment, created = ensure_shipment_for_jlc_order(
                jlc_order=order,
                tracking_number=order.tracking_number,
                carrier_name=order.tracking_carrier,
            )
        except Exception as e:
            messages.error(request, f'❌ Помилка створення відправлення: {e}')
            return HttpResponseRedirect(change_url)

        # Run tracking engine — returns (changed: bool, log_entries: list)
        try:
            from shipping.services.tracking_engine import track_with_fallback
            changed, log_entries = track_with_fallback(shipment)
            errors = [e['error'] for e in log_entries if e.get('error')]
            if errors and not changed:
                messages.warning(request, f'⚠️ Трекінг: {errors[0]}')
            else:
                shipment.refresh_from_db()
                # Push ETA back to JLCOrder immediately (signal may miss update_fields)
                eta = shipment.eta_to or shipment.carrier_eta
                if eta and order.expected_date != eta:
                    order.expected_date = eta
                    order.save(update_fields=['expected_date'])
                if (shipment.status == 'delivered'
                        and shipment.delivered_at and not order.delivered_date):
                    order.delivered_date = shipment.delivered_at.date()
                    order.save(update_fields=['delivered_date'])
                messages.success(request, f'✅ Трекінг оновлено: {shipment.get_status_display()}')
        except Exception as e:
            messages.warning(request, f'⚠️ Помилка трекінгу: {e}')

        return HttpResponseRedirect(change_url)

    @admin.display(description='Файли / Товари')
    def files_summary_col(self, obj):
        from django.utils.html import escape, mark_safe
        lines = list(obj.lines.all())  # prefetched
        if not lines:
            # Fallback to old product_link logic
            if obj.product_id:
                return format_html(
                    '<a href="/admin/inventory/product/{}/change/" style="color:var(--link-fg)">{}</a>',
                    obj.product_id, obj.product.sku if obj.product else '—',
                )
            return mark_safe('<span style="color:var(--text-dim);font-size:11px">—</span>')

        if len(lines) == 1:
            ln = lines[0]
            st = self._STATUS_UK_SHORT.get(ln.status_key, ln.status_key)
            icon = _STATUS_ICONS.get(ln.status_key, '')
            if ln.product_id:
                recv = ' 📦' if ln.is_received else ''
                return format_html(
                    '<a href="/admin/inventory/product/{}/change/" style="color:var(--link-fg);font-weight:600">{}</a>'
                    '<span style="color:var(--text-dim);font-size:10px;display:block">{} {}{}</span>',
                    ln.product_id, ln.product.sku, icon, st, recv,
                )
            return format_html(
                '<span style="color:var(--text-dim);font-size:11px">⬜ {} {}</span>',
                icon, st,
            )

        # Multiple files — use <details> for expand/collapse
        bound    = sum(1 for l in lines if l.product_id)
        received = sum(1 for l in lines if l.is_received)
        rows = []
        for ln in lines:
            icon = _STATUS_ICONS.get(ln.status_key, '')
            if ln.product_id:
                recv_icon = '📦 ' if ln.is_received else ''
                rows.append(
                    f'<div style="padding:1px 0;font-size:11px;white-space:nowrap">'
                    f'✅ {recv_icon}<a href="/admin/inventory/product/{ln.product_id}/change/" '
                    f'style="color:var(--link-fg)">{escape(ln.product.sku)}</a>'
                    f' <span style="color:var(--text-dim)">{icon}</span>'
                    f'</div>'
                )
            else:
                short = ln.file_name[:30] + ('…' if len(ln.file_name) > 30 else '')
                rows.append(
                    f'<div style="padding:1px 0;font-size:11px;white-space:nowrap;color:var(--text-dim)">'
                    f'⬜ {escape(short)} {icon}'
                    f'</div>'
                )
        summary = f'{len(lines)} файлів · {bound} прив\'язано'
        if received:
            summary += f' · {received} прийнято'
        return mark_safe(
            f'<details><summary style="cursor:pointer;font-size:11px;list-style:none">'
            f'▶ {summary}</summary>'
            f'<div style="padding:4px 0">{"".join(rows)}</div>'
            f'</details>'
        )

    @admin.display(description='Статус', ordering='local_status')
    def status_badge(self, obj):
        bg, fg = _STATUS_COLORS.get(obj.local_status, ('#607d8b', '#fff'))
        icon   = _STATUS_ICONS.get(obj.local_status, '')
        return _badge(f'{icon} {obj.get_local_status_display()}', bg, fg)

    @admin.display(description="Прив'язка", ordering='mapping_status')
    def mapping_badge(self, obj):
        bg, fg = _MAPPING_COLORS.get(obj.mapping_status, ('#607d8b', '#fff'))
        return _badge(obj.get_mapping_status_display(), bg, fg)

    @admin.display(description='Товар', ordering='product__sku')
    def product_link(self, obj):
        if obj.product_id:
            return format_html(
                '<a href="/admin/inventory/product/{}/change/" '
                'style="color:var(--link-fg);font-weight:600">{}</a>',
                obj.product_id, obj.product.sku,
            )
        if obj.mapping_status == JLCOrder.MappingStatus.UNMATCHED:
            return format_html('<span style="color:var(--err);font-size:11px">⚠️ не знайдено</span>')
        return '—'

    @admin.display(description='Трекінг')
    def tracking_display(self, obj):
        if not obj.tracking_number:
            return '—'
        carrier = f' {obj.tracking_carrier}' if obj.tracking_carrier else ''
        if obj.tracking_url:
            return format_html(
                '<a href="{}" target="_blank" style="font-family:monospace">{}</a>{}',
                obj.tracking_url, obj.tracking_number, carrier,
            )
        return format_html('<span style="font-family:monospace">{}</span>{}',
                           obj.tracking_number, carrier)

    @admin.display(description='PCB')
    def gerber_thumb(self, obj):
        """Картинка плати (копія в Minerva); старе посилання JLCPCB, що вже не діє, або без картинки — плашка
        з шарами й розміром."""
        from .services import previews as _previews
        raw = obj.raw_data if isinstance(obj.raw_data, dict) else {}
        pv = _previews.for_order(obj)
        src = pv['top'] or pv['bottom']
        tile = self._pcb_tile(raw)
        if src and not pv.get('remote'):
            return format_html(
                '<img src="{}" width="52" height="52" loading="lazy" '
                'style="object-fit:contain;border-radius:4px;'
                'background:#0a1420;border:1px solid #243347;display:block" alt="PCB">',
                src,
            )
        if src:
            return format_html(
                '<span style="position:relative;display:block;width:52px;height:52px">{}'
                '<img src="{}" width="52" height="52" loading="lazy" alt="PCB" onerror="this.remove()" '
                'style="position:absolute;inset:0;object-fit:contain;border-radius:4px;background:#0a1420"></span>',
                tile, src,
            )
        return tile

    @staticmethod
    def _pcb_tile(raw):
        """Плашка без картинки: колір маски, шари, розмір."""
        pcb_item = {}
        for item in raw.get('orderItem', []):
            pcb_item = item.get('pcbItem') or {}
            if pcb_item:
                break
        color_raw = (pcb_item.get('pcbColor') or '').lower()
        _COLOR_MAP = {
            'green': '#1a7a1a', 'blue': '#0d47a1', 'red': '#b71c1c',
            'black': '#1a1a1a', 'white': '#e0e0e0', 'yellow': '#f9a825',
            'purple': '#6a1b9a', 'matte black': '#1a1a1a',
        }
        bg_color = _COLOR_MAP.get(color_raw, '#1e3a2f')
        txt_color = '#fff' if color_raw not in ('white', 'yellow') else '#333'
        layers = pcb_item.get('layer', '')
        label  = f'{layers}L' if layers else 'PCB'
        size   = ''
        if pcb_item.get('width') and pcb_item.get('length'):
            size = f"{pcb_item['width']}×{pcb_item['length']}"
        return format_html(
            '<span style="display:flex;flex-direction:column;align-items:center;'
            'justify-content:center;width:52px;height:52px;border-radius:4px;'
            'background:{};color:{};font-size:11px;font-weight:700;gap:2px;'
            'text-align:center;line-height:1.2">'
            '<span>{}</span>'
            '<span style="font-size:9px;font-weight:400;opacity:.8">{}</span>'
            '</span>',
            bg_color, txt_color, label, size,
        )

    # ── changelist with toolbar ───────────────────────────────────────────────

    def changelist_view(self, request, extra_context=None):
        extra = extra_context or {}
        cfg   = JLCConfig.get()
        from datetime import timedelta, date as _date
        extra['jlc_sync_url']        = reverse('admin:jlcpcb_jlcorder_run_sync')
        extra['jlc_sync_period_url'] = reverse('admin:jlcpcb_jlcorder_run_sync_period')
        extra['jlc_match_url']       = reverse('admin:jlcpcb_jlcorder_run_match')
        extra['gerber_url']          = reverse('admin:jlcpcb_gerber_page')
        extra['today']               = _date.today().isoformat()
        extra['today_minus_90']      = (_date.today() - timedelta(days=90)).isoformat()
        extra['jlc_config_url']     = reverse('admin:jlcpcb_jlcconfig_change', args=[1])
        extra['jlc_sync_enabled']   = cfg.sync_enabled
        extra['jlc_last_synced']    = cfg.last_synced_at
        extra['jlc_unmatched_count'] = JLCOrder.objects.filter(
            mapping_status=JLCOrder.MappingStatus.UNMATCHED
        ).count()
        # Status summary for toolbar
        from django.db.models import Count
        summary = {
            row['local_status']: row['cnt']
            for row in JLCOrder.objects.values('local_status').annotate(cnt=Count('id'))
        }
        extra['jlc_status_summary'] = summary
        # 🖼 картинки плат: скільки замовлень без них, хід черги (смуга над списком опитує status)
        from .services import previews as _previews
        extra['jlc_can_change']          = self.has_change_permission(request)
        extra['jlc_previews_missing']    = _previews.missing().count()
        extra['jlc_previews_running']    = bool(_previews.state().get('running'))
        extra['jlc_previews_fill_url']   = reverse('admin:jlcpcb_jlcorder_previews_fill')
        extra['jlc_previews_stop_url']   = reverse('admin:jlcpcb_jlcorder_previews_stop')
        extra['jlc_previews_status_url'] = reverse('admin:jlcpcb_jlcorder_previews_status')
        extra['jlc_own_match_url']       = reverse('admin:jlcpcb_jlcorder_own_gerber_match')
        extra['jlc_own_assign_url']      = reverse('admin:jlcpcb_jlcorder_own_gerber_assign')
        return super().changelist_view(request, extra_context=extra)

    # ── change_view: inject action buttons ────────────────────────────────────

    def change_view(self, request, object_id, form_url='', extra_context=None):
        extra = extra_context or {}
        obj   = JLCOrder.objects.filter(pk=object_id).select_related('product').first()
        if obj:
            extra['jlc_order'] = obj
            from .services import boards, purchase
            if obj.purchase_order_id is None and obj.mapping_status not in (
                    JLCOrder.MappingStatus.TRACK_ONLY, JLCOrder.MappingStatus.IGNORED):
                try:
                    purchase.sync(obj)                        # 🛒 закупівлі ще немає — створити зараз
                    obj.refresh_from_db()
                except Exception:  # noqa: BLE001
                    pass
            try:
                purchase.mirror_received(obj)                 # прийняли повз JLC (огляд складу, закупівля) — видно тут
            except Exception:  # noqa: BLE001
                pass
            extra['jlc_po'] = obj.purchase_order
            extra['can_receive'] = (
                obj.local_status == JLCOrder.LocalStatus.DELIVERED and purchase.has_open_stock_lines(obj)
            )
            extra['is_unmatched'] = obj.mapping_status == JLCOrder.MappingStatus.UNMATCHED
            # Що в замовленні — усі позиції (чипи вгорі картки), а не лише перша
            found = contents.items(obj)
            extra['jlc_multi']     = len(found) > 1
            extra['jlc_groups']    = contents.groups(found)
            extra['jlc_total_qty'] = contents.total_qty(found)
            extra['jlc_items_n']   = len(found)
            extra['refresh_url']          = reverse('admin:jlcpcb_jlcorder_refresh', args=[obj.pk])
            extra['receive_url']           = reverse('admin:jlcpcb_jlcorder_receive', args=[obj.pk])
            extra['match_url']             = reverse('admin:jlcpcb_jlcorder_match', args=[obj.pk])
            extra['set_track_only_url']    = reverse('admin:jlcpcb_jlcorder_set_track_only', args=[obj.pk])
            extra['set_ignored_url']       = reverse('admin:jlcpcb_jlcorder_set_ignored', args=[obj.pk])
            extra['send_notification_url'] = reverse('admin:jlcpcb_jlcorder_send_notification', args=[obj.pk])
            extra['mark_delivered_url']    = reverse('admin:jlcpcb_jlcorder_mark_delivered', args=[obj.pk])
            cfg = JLCConfig.get()
            extra['has_api_keys']      = bool(cfg.access_key and cfg.secret_key)
            extra['notify_configured'] = bool(cfg.notify_telegram or cfg.notify_email)
            extra['is_overdue_shipped'] = (
                obj.local_status in (JLCOrder.LocalStatus.SHIPPED, JLCOrder.LocalStatus.MANUFACTURED)
                and obj.expected_date is not None
                and obj.expected_date < timezone.now().date()
            )

            # Reorder button
            raw_check = obj.raw_data if isinstance(obj.raw_data, dict) else {}
            extra['reorder_url']  = reverse('admin:jlcpcb_jlcorder_reorder', args=[obj.pk])
            extra['has_pcb_param'] = bool(
                (obj.jlc_order_number or '').startswith('W') or raw_check.get('pcb_param') or
                any(item.get('pcbItem') for item in raw_check.get('orderItem', []))
            )

            # Parse raw_data for rich display
            raw = obj.raw_data if isinstance(obj.raw_data, dict) else {}
            extra['jlc_raw']           = raw
            from .services import previews as _previews
            pv = _previews.for_order(obj)            # копія в MEDIA; старі замовлення — посилання JLCPCB
            extra['gerber_top']    = pv['top']
            extra['gerber_bottom'] = pv['bottom']
            extra['gerber_viewer'] = pv.get('viewer', '')
            extra['gerber_remote'] = pv.get('remote', False)
            extra['previews_url']  = reverse('admin:jlcpcb_jlcorder_previews', args=[obj.pk])
            extra['can_get_previews'] = (
                extra['has_api_keys'] and self.has_change_permission(request, obj)
                and obj.order_type in (JLCOrder.OrderType.PCB, JLCOrder.OrderType.PCBA)
            )
            # 📤 свій Gerber з jlcpcb.com (services/own_gerber.py)
            from django.conf import settings as _settings
            from .services import own_gerber as _own
            extra['can_own_gerber'] = (self.has_change_permission(request, obj)
                                       and obj.order_type in (JLCOrder.OrderType.PCB, JLCOrder.OrderType.PCBA))
            extra['own_gerber_url'] = reverse('admin:jlcpcb_jlcorder_own_gerber', args=[obj.pk])
            extra['own_gerbers']    = [dict(g, url=_settings.MEDIA_URL + g['file']) for g in _own.own_list(obj)]
            extra['own_boards']     = [b for b in _own.boards(obj) if b['code']]
            extra['jlc_shipping_method'] = raw.get('shippingMethod', '')
            extra['jlc_total_money']   = raw.get('totalDummyMoney')  # merchandise cost
            extra['jlc_paid_money']    = raw.get('totalMoney')       # actually charged (after credits)
            extra['jlc_carriage']      = raw.get('totalCarriageMoney')
            extra['jlc_payment']       = raw.get('paymentMethod', '')
            addr = raw.get('orderAddress') or {}
            extra['jlc_address'] = ', '.join(
                p for p in [addr.get('linkAddress'), addr.get('city'),
                             addr.get('province'), addr.get('country')] if p
            )

            from .services.api import map_jlc_status
            import re as _re
            _STATUS_UK = {
                'ordered': 'Замовлено', 'reviewed': 'Перевірено',
                'in_production': 'У виробництві', 'manufactured': 'Виготовлено',
                'shipped': 'Відправлено', 'delivered': 'Доставлено', 'cancelled': 'Скасовано',
            }
            _STATUS_ICON = {
                'ordered': '📋', 'reviewed': '🔍', 'in_production': '🏭',
                'manufactured': '✅', 'shipped': '📦', 'delivered': '🎉', 'cancelled': '❌',
            }

            # Build pcb spec dict from raw_data (keyed by fileName) for rich display
            pcb_specs = {}
            for item in raw.get('orderItem', []):
                pcb = item.get('pcbItem') or {}
                fname = pcb.get('fileName', '')
                if fname:
                    cancel = _re.sub(r'<[^>]+>', '', pcb.get('cancelReason') or '').strip()
                    pcb_specs[fname] = {
                        'produce_code':  pcb.get('produceCode', ''),
                        'status_key':    map_jlc_status(pcb.get('orderStatus')),
                        'order_date':    (pcb.get('orderDate') or '')[:10],
                        'delivery_time': (pcb.get('deliveryTime') or '')[:16].replace('T', ' '),
                        'price':         pcb.get('price'),
                        'size':          f"{pcb.get('width')}×{pcb.get('length')} мм" if pcb.get('width') else '',
                        'layers':        pcb.get('layer', ''),
                        'thickness':     pcb.get('thickness', ''),
                        'color':         pcb.get('pcbColor', ''),
                        'surface':       pcb.get('surfaceFinish', ''),
                        'material':      pcb.get('materialDetails', ''),
                        'copper':        pcb.get('copperWeight', ''),
                        'half_hole':     pcb.get('halfHole', ''),
                        'build_time':    pcb.get('buildTime', ''),
                        'cancel':        cancel,
                    }

            # Build sub_orders from JLCOrderLine (with per-line action URLs)
            db_lines = list(obj.lines.select_related('product').all())
            is_delivered = obj.local_status == JLCOrder.LocalStatus.DELIVERED

            sub_orders = []
            for line in db_lines:
                spec = pcb_specs.get(line.file_name, {})
                st_key = spec.get('status_key') or line.status_key or 'ordered'
                sub_orders.append({
                    'line_pk':       line.pk,
                    'file_name':     line.file_name,
                    'produce_code':  spec.get('produce_code', line.produce_code),
                    'count':         line.quantity,
                    'status_key':    st_key,
                    'status_label':  _STATUS_UK.get(st_key, st_key),
                    'status_icon':   _STATUS_ICON.get(st_key, ''),
                    'order_date':    spec.get('order_date', ''),
                    'delivery_time': spec.get('delivery_time', ''),
                    'price':         spec.get('price') or line.price,
                    'size':          spec.get('size', ''),
                    'layers':        spec.get('layers', ''),
                    'thickness':     spec.get('thickness', ''),
                    'color':         spec.get('color', ''),
                    'surface':       spec.get('surface', ''),
                    'material':      spec.get('material', ''),
                    'copper':        spec.get('copper', ''),
                    'half_hole':     spec.get('half_hole', ''),
                    'build_time':    spec.get('build_time', ''),
                    'cancel':        spec.get('cancel', ''),
                    # Product binding
                    'product':       line.product,
                    'received_qty':  line.received_qty,
                    'is_received':   line.is_received,
                    # Action URLs
                    'bind_url':    reverse('admin:jlcpcb_jlcorder_line_bind', args=[obj.pk, line.pk]),
                    'receive_url': reverse('admin:jlcpcb_jlcorder_line_receive', args=[obj.pk, line.pk])
                                   if is_delivered and line.product_id and not line.is_received else '',
                    # 🟩 плата прив'язана до виробу з тим самим артикулом — окремий товар (jlcpcb/services/boards)
                    'pcb_url':     reverse('admin:jlcpcb_jlcorder_boards', args=[obj.pk]) + f'?line={line.pk}'
                                   if not line.is_received and boards.same_sku(line) else '',
                })

            # Fallback: if no lines in DB yet, show raw pcb_specs
            if not sub_orders and pcb_specs:
                for fname, spec in pcb_specs.items():
                    st_key = spec.get('status_key', 'ordered')
                    sub_orders.append({
                        'line_pk': None, 'file_name': fname,
                        'produce_code': spec.get('produce_code', ''), 'count': 0,
                        'status_key': st_key, 'status_label': _STATUS_UK.get(st_key, st_key),
                        'status_icon': _STATUS_ICON.get(st_key, ''),
                        'order_date': spec.get('order_date', ''), 'delivery_time': spec.get('delivery_time', ''),
                        'price': spec.get('price'), 'size': spec.get('size', ''),
                        'layers': spec.get('layers', ''), 'thickness': spec.get('thickness', ''),
                        'color': spec.get('color', ''), 'surface': spec.get('surface', ''),
                        'material': spec.get('material', ''), 'copper': spec.get('copper', ''),
                        'half_hole': spec.get('half_hole', ''), 'build_time': spec.get('build_time', ''),
                        'cancel': spec.get('cancel', ''),
                        'product': None, 'received_qty': 0, 'is_received': False,
                        'bind_url': '', 'receive_url': '',
                    })

            extra['jlc_sub_orders'] = sub_orders
            # 🟩 плати без товару → «Створити товари для плат» (jlcpcb/services/boards.py)
            from .contents import _guess_sku          # плати з тим самим артикулом — один товар
            unbound = len({(_guess_sku(sub['file_name']) or sub['file_name']).upper()
                           for sub in sub_orders if sub['line_pk'] and not sub['product']})
            extra['jlc_boards'] = ({'count': unbound, 'url': reverse('admin:jlcpcb_jlcorder_boards', args=[obj.pk])}
                                   if unbound else None)

            # Gerber file download URL (from pcbItem.orderFileUrl — may expire after ~24h)
            _raw_gerber_url = next(
                (item.get('pcbItem', {}).get('orderFileUrl') or ''
                 for item in raw.get('orderItem', [])
                 if (item.get('pcbItem', {}).get('orderFileUrl') or '').startswith('http')),
                raw.get('orderFileUrl') or '',
            )
            extra['gerber_file_url'] = _raw_gerber_url if _raw_gerber_url.startswith('http') else ''

            # DHL tracking events
            extra['dhl_events']      = raw.get('dhl_events') or []
            extra['dhl_status']      = raw.get('dhl_status', '')
            extra['dhl_status_desc'] = raw.get('dhl_status_desc', '')
            extra['dhl_origin']      = raw.get('dhl_origin', '')
            extra['dhl_dest']        = raw.get('dhl_dest', '')
            extra['dhl_updated_at']  = raw.get('dhl_updated_at', '')

            # Production progress (WIP)
            production_steps = raw.get('production_steps') or []
            extra['production_steps'] = production_steps
            _TOTAL_STEPS = 16
            extra['wip_percent'] = min(
                round(len(production_steps) / _TOTAL_STEPS * 100), 99
            ) if production_steps else 0

            # WIP refresh button — always show; server handles UUID resolution
            _wip_candidates = self._get_wip_candidates(obj)
            _wip_src = _wip_candidates[0][1] if _wip_candidates else ''
            extra['has_wip_uuid'] = True
            extra['wip_uuid_source'] = _wip_src
            extra['wip_url'] = reverse('admin:jlcpcb_jlcorder_wip_refresh', args=[obj.pk])

            # Gerber file download URL refresh
            extra['gerber_url_refresh'] = reverse('admin:jlcpcb_jlcorder_gerber_url', args=[obj.pk])

            # Order files list (AJAX — fetches fresh pre-signed URLs)
            extra['order_files_url'] = reverse('admin:jlcpcb_jlcorder_order_files', args=[obj.pk])

        return super().change_view(request, object_id, form_url, extra_context=extra)

    # ── Bulk actions ──────────────────────────────────────────────────────────
    actions = ['action_previews', 'action_run_automatch', 'action_mark_track_only', 'action_mark_ignored']

    @admin.action(description='🖼 Отримати картинки плати (у фоні)', permissions=['change'])
    def action_previews(self, request, queryset):
        from .services import previews
        ids = list(queryset.filter(order_type__in=previews.WITH_PICTURES)
                   .order_by('-order_date', '-pk').values_list('pk', flat=True)[:1000])
        self._previews_queue(request, ids)

    @admin.action(description="🔍 Авто-прив'язати до товарів на складі", permissions=['change'])
    def action_run_automatch(self, request, queryset):
        from .services.api import find_product_for_jlc_name
        matched = 0
        for order in queryset.filter(mapping_status=JLCOrder.MappingStatus.UNMATCHED):
            product, match_type = find_product_for_jlc_name(order.description or order.jlc_order_id)
            if product:
                order.product          = product
                order.mapping_status   = JLCOrder.MappingStatus.MATCHED
                order.auto_matched_sku = product.sku
                order.save(update_fields=['product', 'mapping_status', 'auto_matched_sku', 'updated_at'])
                matched += 1
        self.message_user(request, f"✅ Прив'язано {matched} замовлень")

    @admin.action(description='👁 Позначити як "Тільки трекінг"', permissions=['change'])
    def action_mark_track_only(self, request, queryset):
        n = queryset.update(mapping_status=JLCOrder.MappingStatus.TRACK_ONLY)
        self.message_user(request, f'👁 Оновлено {n} замовлень')

    @admin.action(description='🚫 Позначити як "Ігнорувати"', permissions=['change'])
    def action_mark_ignored(self, request, queryset):
        n = queryset.update(mapping_status=JLCOrder.MappingStatus.IGNORED)
        self.message_user(request, f'🚫 Оновлено {n} замовлень')

    # ── On save: status-change side effects ───────────────────────────────────

    def save_model(self, request, obj, form, change):
        if change:
            old = JLCOrder.objects.filter(pk=obj.pk).values_list('local_status', flat=True).first()
            new = obj.local_status
            super().save_model(request, obj, form, change)
            if old and new and old != new:
                from .notifications import notify_jlc_status_change
                from .services.api import status_can_advance
                if status_can_advance(old, new) and new != obj.last_notified_status:
                    notify_jlc_status_change(obj, old, new)
                if new == 'delivered':
                    from .services import purchase
                    got = purchase.on_delivered(obj, user=request.user)
                    if got:
                        messages.success(request, '📦 Авто-прийом: ' + ', '.join(f'{sku} × {q.normalize():f}' for sku, q in got))
            from .services import purchase
            purchase.sync(obj)                                # 🛒 закупівля — як замовлення JLC
        else:
            super().save_model(request, obj, form, change)
            # Auto-match on create
            if not obj.product_id and obj.description:
                from .services.api import find_product_for_jlc_name
                product, match_type = find_product_for_jlc_name(obj.description)
                if product:
                    obj.product          = product
                    obj.mapping_status   = JLCOrder.MappingStatus.MATCHED
                    obj.auto_matched_sku = product.sku
                    obj.save(update_fields=['product', 'mapping_status', 'auto_matched_sku', 'updated_at'])
                    messages.success(request, f"✅ Авто-прив'язано до {product.sku}")


# ── JLCProductMapping admin ────────────────────────────────────────────────────

@admin.register(JLCProductMapping)
class JLCProductMappingAdmin(admin.ModelAdmin):
    list_display  = ('jlc_reference', 'product_link', 'match_type', 'created_at')
    list_filter   = ('match_type',)
    search_fields = ('jlc_reference', 'product__sku')
    raw_id_fields = ('product',)

    @admin.display(description='Товар', ordering='product__sku')
    def product_link(self, obj):
        return format_html(
            '<a href="/admin/inventory/product/{}/change/" style="color:var(--link-fg)">{}</a>',
            obj.product_id, obj.product.sku,
        )
from .admin_wizard import JLCDraftAdmin  # noqa: E402,F401 — 🧭 нове замовлення по кроках
