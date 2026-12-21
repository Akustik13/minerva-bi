"""
shipping/admin.py — Адмін-панель модуля доставки
"""
import logging
from django.utils.translation import gettext_lazy as _

from django import forms
from django.contrib import admin, messages
from django.db import models, transaction
from django.db.models import F, Q
from core.mixins import AuditableMixin
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join, escape, mark_safe
from django.utils import timezone

logger = logging.getLogger(__name__)


def _each_box(packages_raw, weight, length, width, height) -> list:
    """Коробки з форми ([{weight_kg, length_cm, width_cm, height_cm, quantity}]) → кожна окремо для UPS / FedEx
    (раніше йшла одна коробка з усією вагою: 58 коробок по 13–22 кг ставали однією на 1032 кг — тарифів не було).
    Без коробок — одна з загальних ваги й розмірів."""
    out = []
    for p in packages_raw or []:
        try:
            box = {'weight_kg': max(0.1, float(p.get('weight_kg') or 1)),
                   'length_cm': float(p.get('length_cm') or 20), 'width_cm': float(p.get('width_cm') or 15),
                   'height_cm': float(p.get('height_cm') or 10)}
        except (TypeError, ValueError):
            continue
        out += [dict(box) for _ in range(max(1, int(p.get('quantity') or 1)))]
    return out or [{'weight_kg': weight, 'length_cm': length, 'width_cm': width, 'height_cm': height}]


def _copy_shipment_file_to_order_docs(abs_path: str, shipment) -> None:
    """Copies shipment label/customs file into media/orders/{source}/{order_number}/
    if SalesSettings.auto_save_labels_to_server is True."""
    try:
        from sales.models import SalesSettings
        cfg = SalesSettings.get()
        if not cfg.auto_save_labels_to_server:
            return
        import os, shutil
        from django.conf import settings as _s
        order = shipment.order
        if not order:
            return
        dest_dir = _s.MEDIA_ROOT / 'orders' / (order.source or 'manual') / order.order_number
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(abs_path, str(dest_dir / os.path.basename(abs_path)))
    except Exception:
        pass


def _copy_shipment_file_local(abs_path: str, shipment) -> None:
    """Копіює файл до локальної папки якщо SalesSettings.local_save_enabled."""
    try:
        from sales.models import SalesSettings
        cfg = SalesSettings.get()
        if not cfg.local_save_enabled or not cfg.local_docs_path:
            return
        import os, re, shutil, sys
        from pathlib import Path as _Path
        raw = cfg.local_docs_path.strip()
        # Windows-шлях на Linux-сервері — пропускаємо
        if re.match(r'^[A-Za-z]:[/\\]', raw) and sys.platform != 'win32':
            return
        order = shipment.order
        order_num = order.order_number if order else f'shipment_{shipment.pk}'
        base = _Path(raw.replace('\\', os.sep))
        local_dir = base if base.name == order_num else base / order_num
        local_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(abs_path, str(local_dir / os.path.basename(abs_path)))
    except Exception:
        pass

from .models import (
    Carrier, Shipment, ShipmentPackage, PackagingMaterial, PackagingMovement, OrderPackaging,
    ProductPackaging, ShippingSettings, TrackingRule, TrackingAttemptLog,
    AddressBook,
)
from .services.registry import get_service


# ── PackagingMaterial Admin ───────────────────────────────────────────────────

class PackagingStockFilter(admin.SimpleListFilter):
    title = _('Запас на складі')
    parameter_name = 'stock'

    def lookups(self, request, model_admin):
        return (('missing', _('⛔ Немає (0 шт)')), ('low', _('⚠️ Мало — треба купити')), ('tracked', _('З обліком')),
                ('untracked', _('Без обліку')))

    def queryset(self, request, queryset):
        if self.value() == 'missing':
            return queryset.filter(track_stock=True, stock_qty__lte=0)
        if self.value() == 'low':
            low = Q(min_stock__isnull=False, stock_qty__lte=F('min_stock'))
            default = ShippingSettings.get().packaging_default_min
            if default is not None:                  # без свого мінімуму — «Мінімальний запас за замовчуванням»
                low |= Q(min_stock__isnull=True, stock_qty__lte=default)
            return queryset.filter(low, track_stock=True)
        if self.value() == 'tracked':
            return queryset.filter(track_stock=True)
        if self.value() == 'untracked':
            return queryset.filter(track_stock=False)
        return queryset


class PackagingArchiveFilter(admin.SimpleListFilter):
    """Архів = «Активна» знято. За замовчуванням список показує лише ті, що використовуємо."""
    title = _('Архів')
    parameter_name = 'archive'
    ARCHIVE, ALL = 'yes', 'all'

    def lookups(self, request, model_admin):
        n = PackagingMaterial.objects.filter(is_active=False).count()
        return ((self.ARCHIVE, _('🗄 В архіві · {}').format(n)), (self.ALL, _('Усі разом')))

    def choices(self, changelist):
        yield {'selected': self.value() is None,
               'query_string': changelist.get_query_string(remove=[self.parameter_name]),
               'display': _('✓ Використовуємо')}
        for value, title in self.lookup_choices:
            yield {'selected': self.value() == value,
                   'query_string': changelist.get_query_string({self.parameter_name: value}),
                   'display': title}

    def queryset(self, request, queryset):
        if self.value() == self.ARCHIVE:
            return queryset.filter(is_active=False)
        if self.value() == self.ALL:
            return queryset
        return queryset.filter(is_active=True)


class PackagingBulkForm(forms.Form):
    """«⚙️ Мінімальний запас і облік для вибраних…» — порожнє поле не змінює нічого."""
    min_stock = forms.IntegerField(label=_('Мінімальний запас, шт'), required=False, min_value=0,
                                   help_text=_('Порожньо — не змінювати.'))
    min_clear = forms.BooleanField(label=_('Прибрати свій мінімум — діятиме загальний з «Налаштувань доставки»'),
                                   required=False)
    reorder_qty = forms.IntegerField(label=_('Скільки докуповувати, шт'), required=False, min_value=1,
                                     help_text=_('Порожньо — не змінювати.'))
    reorder_clear = forms.BooleanField(label=_('Прибрати «Скільки докуповувати»'), required=False)
    track = forms.ChoiceField(label=_('Вести облік на складі'), required=False, choices=(
        ('', _('не змінювати')), ('on', _('увімкнути')), ('off', _('вимкнути'))))
    buy_url = forms.URLField(label=_('Де купувати'), required=False, max_length=500,
                             help_text=_('Порожньо — не змінювати.'))
    buy_clear = forms.BooleanField(label=_('Прибрати «Де купувати»'), required=False)

    def clean(self):
        data = super().clean()
        for field, clear in (('min_stock', 'min_clear'), ('reorder_qty', 'reorder_clear'), ('buy_url', 'buy_clear')):
            if data.get(clear) and data.get(field) not in (None, ''):
                raise forms.ValidationError(_('Або вписати значення, або прибрати — не те й інше разом.'))
        return data

    def changes(self) -> dict:
        """{поле моделі: нове значення} — лише те, що людина вибрала змінити."""
        d, out = self.cleaned_data, {}
        if d.get('min_clear'):
            out['min_stock'] = None
        elif d.get('min_stock') is not None:
            out['min_stock'] = d['min_stock']
        if d.get('reorder_clear'):
            out['reorder_qty'] = None
        elif d.get('reorder_qty') is not None:
            out['reorder_qty'] = d['reorder_qty']
        if d.get('track'):
            out['track_stock'] = d['track'] == 'on'
        if d.get('buy_clear'):
            out['buy_url'] = ''
        elif d.get('buy_url'):
            out['buy_url'] = d['buy_url']
        return out


class FoldHeightsWidget(forms.TextInput):
    """«Можна скласти до висоти»: кожна висота — своє поле, «＋ Ще висота», ✕ (значення — у тексті «22, 16»;
    без JS лишається звичайне текстове поле)."""

    SCRIPT = """<script>(function(){
var inp=document.getElementById(%s); if(!inp||inp.dataset.fh)return; inp.dataset.fh='1';
inp.type='hidden';
var box=document.createElement('div');
box.style.cssText='display:flex;flex-wrap:wrap;gap:8px;align-items:center';
inp.parentNode.insertBefore(box,inp.nextSibling);
function sync(){inp.value=[].slice.call(box.querySelectorAll('input.fh-h')).map(function(i){return i.value.trim().replace(',','.');}).filter(Boolean).join(', ');}
var add=document.createElement('button'); add.type='button'; add.className='button'; add.textContent=%s;
function row(v){
 var r=document.createElement('span'); r.style.cssText='display:inline-flex;gap:4px;align-items:center';
 var i=document.createElement('input'); i.type='number'; i.step='0.1'; i.min='1'; i.className='fh-h vTextField';
 i.style.width='6em'; i.value=v||''; i.addEventListener('input',sync);
 var u=document.createElement('span'); u.textContent=%s;
 var x=document.createElement('button'); x.type='button'; x.textContent='\\u2715'; x.title=%s;
 x.style.cssText='background:none;border:none;cursor:pointer;color:var(--err,#f85149);font-size:14px';
 x.addEventListener('click',function(){r.parentNode.removeChild(r);sync();});
 r.appendChild(i); r.appendChild(u); r.appendChild(x); box.insertBefore(r,add); return i;
}
box.appendChild(add);
add.addEventListener('click',function(){row('').focus();});
var vals=inp.value.split(/[,;\\s\\/]+/).filter(Boolean);
vals.forEach(function(v){row(v);}); if(!vals.length)row('');
})();</script>"""

    def render(self, name, value, attrs=None, renderer=None):
        import json
        html = super().render(name, value, attrs, renderer)
        input_id = (attrs or {}).get('id') or self.attrs.get('id') or f'id_{name}'
        return mark_safe(html + self.SCRIPT % (
            json.dumps(input_id), json.dumps(str(_('＋ Ще висота'))), json.dumps(str(_('см'))),
            json.dumps(str(_('Прибрати цю висоту')))))


class PackagingMaterialForm(forms.ModelForm):
    """Прихід і інвентаризація — не поля моделі: кожна зміна запасу йде рухом (shipping/services/packaging_stock)."""
    receive_qty = forms.IntegerField(
        label=_('📥 Прийшло (купили), шт'), required=False, min_value=1,
        help_text=_('Додати до запасу після «Зберегти».'))
    count_qty = forms.IntegerField(
        label=_('🧮 Фактично є зараз, шт'), required=False, min_value=0,
        help_text=_('Інвентаризація: запас стане рівно стільки (різниця — окремим рухом).'))
    move_note = forms.CharField(label=_('Примітка до руху'), required=False, max_length=200,
                                help_text=_('Напр. номер рахунку постачальника.'))

    class Meta:
        model = PackagingMaterial
        exclude = ('stock_qty', 'stock_since', 'low_notified_at')
        widgets = {'fold_heights': FoldHeightsWidget}
        help_texts = {'fold_heights': _('Кожна нижча висота — окремим полем, «＋ Ще висота» додає ще одну. Довжина й '
                                        'ширина ті самі; це та сама коробка — один запас на складі, посилка 30×30×16 '
                                        'її теж списує, а рекомендація складає коробку до найменшої висоти, у яку '
                                        'вміщується товар.'),
                      'is_active': _('Знято — коробка в архіві: не пропонується в упаковці відправлень, нові '
                                     'відправлення її не списують, «мало коробок» про неї не надсилається. '
                                     'Список показує її лише з фільтром «🗄 В архіві».')}

    def clean(self):
        data = super().clean()
        moving = data.get('receive_qty') or data.get('count_qty') is not None
        if moving and not data.get('track_stock'):
            raise forms.ValidationError(_('Щоб змінити запас, увімкніть «Вести облік на складі».'))
        return data


@admin.register(PackagingMaterial)
class PackagingMaterialAdmin(admin.ModelAdmin):
    form = PackagingMaterialForm
    list_display  = ('type_badge', 'name', 'code_col', 'dimensions_col', 'stock_col', 'usage_col', 'tare_weight_kg',
                     'max_weight_kg', 'volume_col', 'cost', 'label_btn', 'is_active')
    list_filter   = (PackagingArchiveFilter, PackagingStockFilter, 'box_type', 'size_class')
    list_editable = ('is_active',)
    search_fields = ('name', 'code')
    readonly_fields = ('stock_panel', 'movements_panel', 'fold_panel', 'label_panel', 'merged_info', 'packed_panel')

    def changelist_view(self, request, extra_context=None):
        from labels_app.views import label_context
        extra_context = {**(extra_context or {}), 'label_ctx': label_context()}   # кнопки 🖨️ наклейок
        return super().changelist_view(request, extra_context)

    @admin.display(description=_('Код · клас'), ordering='code')
    def code_col(self, obj):
        from .services.box_names import class_of
        cls = class_of(obj)
        auto = '' if obj.size_class else format_html(' <span style="color:var(--text-muted,#607d8b)" title="{}">≈</span>',
                                                      _('клас за об’ємом'))
        return format_html('<span translate="no" style="font-family:monospace">{}</span><br>'
                           '<b style="font-size:11px">{}</b>{}', obj.code or '—', cls, auto)

    def _label_button(self, obj, text):
        from .services.box_names import barcode_value
        return format_html(
            '<button type="button" data-svl="box" data-order="{}" data-sku="{}" data-svl-act="print" title="{}" '
            'style="background:#1976d2;color:#fff;border:none;cursor:pointer;padding:3px 10px;border-radius:6px;'
            'font-size:11px;white-space:nowrap">{}</button>',
            obj.pk, barcode_value(obj), _('Наклейка коробки DYMO: назва, штрихкод, розмір, вміст · правий клік — меню'),
            text)

    @admin.display(description=_('🏷️ Наклейка'))
    def label_btn(self, obj):
        return self._label_button(obj, '🖨️ ' + str(_('Друк')))

    @admin.display(description=_('Наклейка DYMO'))
    def label_panel(self, obj):
        if not obj or not obj.pk:
            return _('Збережіть коробку — потім можна друкувати наклейку.')
        from django.template.loader import render_to_string
        from labels_app.views import label_context
        from labels_app.box_label import build
        data = build(obj)
        info = format_html('<span style="color:var(--text-muted,#607d8b);font-size:12px">{} · <span translate="no">'
                           '{}</span> · {}</span>', _('штрихкод'), data['code'],
                           _('перелік товарів («Fits:») — правий клік → «🧾 Друкувати з переліком товарів»'))
        script = mark_safe(render_to_string('labels/_label_actions.html', label_context()))
        return format_html('{} &nbsp;{}{}', self._label_button(obj, '🖨️ ' + str(_('Друкувати наклейку'))), info, script)
    actions = ('bulk_settings_selected', 'classify_selected', 'archive_selected', 'restore_selected',
               'stock_report_selected')

    @admin.action(description=_('🏷 Класифікація, назви й коди…'), permissions=['change'])
    def classify_selected(self, request, queryset):
        """Сторінка: клас розміру, назва «M 31×22×15» і код BX-M-02 для кожної вибраної коробки
        (services.box_names) — людина правит і вибирає, що записати."""
        from django.template.response import TemplateResponse
        from .services import box_names
        boxes = list(queryset)
        rows, error = box_names.plan(boxes), ''
        if request.POST.get('apply'):
            changes = []
            for r in rows:
                pk = r['material'].pk
                if request.POST.get(f'on_{pk}') != '1':
                    continue
                changes.append({'material': r['material'], 'cls': request.POST.get(f'cls_{pk}', ''),
                                'name': request.POST.get(f'name_{pk}', ''),
                                'code': request.POST.get(f'code_{pk}', ''), 'new_code': r['new_code']})
            if not changes:
                self.message_user(request, _('Нічого не вибрано змінити.'), messages.INFO)
                return None
            try:
                done = box_names.apply(changes)
            except box_names.NamingError as e:
                error = str(e)
                for r in rows:                  # показати те, що людина вписала
                    pk = r['material'].pk
                    r.update(sel=request.POST.get(f'cls_{pk}', ''), name=request.POST.get(f'name_{pk}', r['name']),
                             code=request.POST.get(f'code_{pk}', r['code']), on=request.POST.get(f'on_{pk}') == '1')
            else:
                labels = {'size_class': 'Клас розміру', 'name': 'Назва', 'code': 'Код'}
                for m, fields in done:
                    self.log_change(request, m, [{'changed': {'fields': [labels[f] for f in fields]}}])
                self.message_user(request, _('🏷 Змінено коробок: {}.').format(len(done)), messages.SUCCESS)
                return None
        for r in rows:
            r.setdefault('on', True)
            r.setdefault('sel', r['material'].size_class or '')      # '' — клас за об'ємом
        return TemplateResponse(request, 'admin/shipping/packagingmaterial/classify.html', {
            **self.admin_site.each_context(request), 'opts': self.model._meta,
            'title': _('🏷 Класифікація, назви й коди'), 'rows': rows, 'error': error,
            'classes': box_names.CLASSES, 'action_name': 'classify_selected',
        })

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == 'min_stock' and field is not None:
            default = ShippingSettings.get().packaging_default_min
            if default is not None:              # порожньо — діє загальний мінімум, видно в полі
                field.widget.attrs['placeholder'] = _('{} (загальний)').format(default)
            field.widget.attrs.setdefault('style', 'width:7em')
        return field

    def get_changelist_formset(self, request, **kwargs):
        """«Активна», змінена прямо в рядку списку, — одразу перевірка «мало коробок»."""
        FormSet = super().get_changelist_formset(request, **kwargs)
        from .services import packaging_stock

        class Checked(FormSet):
            def save(self, commit=True):
                objs = super().save(commit)
                pks = [f.instance.pk for f in self.forms if f.has_changed() and f.instance.pk]
                transaction.on_commit(lambda: [packaging_stock.check_low(pk) for pk in pks])
                return objs
        return Checked

    @admin.action(description=_('⚙️ Мінімальний запас і облік для вибраних…'), permissions=['change'])
    def bulk_settings_selected(self, request, queryset):
        """Сторінка з полями (порожнє — не змінювати) → «Застосувати» змінює всі вибрані коробки."""
        from django.template.response import TemplateResponse
        from .services import packaging_stock
        form = PackagingBulkForm(request.POST if request.POST.get('apply') else None)
        if request.POST.get('apply') and form.is_valid():
            changes = form.changes()
            if not changes:
                self.message_user(request, _('Нічого не вибрано змінити.'), messages.INFO)
                return None
            names = [str(PackagingMaterial._meta.get_field(f).verbose_name) for f in changes]
            done = []
            for obj in queryset:
                for field, value in changes.items():
                    setattr(obj, field, value)
                obj.save()
                self.log_change(request, obj, [{'changed': {'fields': names}}])
                done.append(obj)
            pks = [o.pk for o in done if o.track_stock]
            transaction.on_commit(lambda: [packaging_stock.check_low(pk) for pk in pks])
            self.message_user(request, _('⚙️ Змінено для {} коробок: {}.').format(len(done), ', '.join(names)),
                              messages.SUCCESS)
            return None
        boxes = packaging_stock._with_default(list(queryset.order_by('name')))
        return TemplateResponse(request, 'admin/shipping/packagingmaterial/bulk_settings.html', {
            **self.admin_site.each_context(request), 'opts': self.model._meta,
            'title': _('⚙️ Мінімальний запас і облік для вибраних'), 'form': form, 'boxes': boxes,
            'default_min': ShippingSettings.get().packaging_default_min,
            'action_name': 'bulk_settings_selected',
            'settings_url': reverse('admin:shipping_shippingsettings_changelist'),
        })

    @admin.display(description=_('Складена коробка'))
    def fold_panel(self, obj):
        """Висоти, до яких складається коробка, і окремі коробки тих самих розмірів (дублі — їх в архів)."""
        if not obj or not obj.pk:
            return '—'
        if len(obj.heights) < 2:
            return _('Не складається — посилки впізнаються лише за повними розмірами.')
        from types import SimpleNamespace
        from .services.packaging import fold_height
        sizes = ' · '.join(f'{obj.length_cm.normalize():f}×{obj.width_cm.normalize():f}×{h.normalize():f}'
                           for h in obj.heights)
        dups = [m for m in PackagingMaterial.objects.filter(is_active=True).exclude(pk=obj.pk)
                if any(fold_height(m, SimpleNamespace(length_cm=obj.length_cm, width_cm=obj.width_cm, height_cm=h))
                       is not None for h in obj.heights[1:])]
        out = format_html('📐 {} {}', _('Ця сама коробка:'), format_html('<span translate="no">{} см</span>', sizes))
        if dups:
            links = format_html_join(', ', '<a href="{}" translate="no">{}</a>', (
                (reverse('admin:shipping_packagingmaterial_change', args=[m.pk]), str(m)) for m in dups))
            out = format_html(
                '{}<br><span style="color:var(--warn,#d29922)">⚠️ {} {} — {}</span>', out,
                _('Є окремі коробки тих самих розмірів:'), links,
                _('якщо це ця сама складена коробка, відправте їх в архів (дія «🗄 В архів»), щоб запас вівся '
                  'в одній картці.'))
        return out

    def get_urls(self):
        from django.urls import path
        return [path('stock-report/', self.admin_site.admin_view(self.stock_report_view),
                     name='shipping_packagingmaterial_stock_report'),
                path('usage/', self.admin_site.admin_view(self.usage_view),
                     name='shipping_packagingmaterial_usage'),
                path('<int:object_id>/packed/', self.admin_site.admin_view(self.packed_view),
                     name='shipping_packagingmaterial_packed')] + super().get_urls()

    # ── 📦 Що пакували в цю коробку ──────────────────────────────────────────

    PACKED_PRESETS = ((30, '30 дн.'), (90, '90 дн.'), (365, 'рік'), (730, '2 роки'), (3650, 'усе'))

    @staticmethod
    def _chart(months, link):
        """Стовпчики по місяцях (_packed_chart.html): висота — від найбільшого місяця, підпис «MM.YY»."""
        top = max([1] + [max(m['boxes'], m['packed']) for m in months])
        sparse = len(months) > 24                          # багато місяців — підпис лише січня й першого

        def h(v):
            return max(2, round(100 * v / top)) if v else 0
        rows = [{**m, 'key': f"{m['year']}-{m['month']:02d}", 'label': f"{m['month']:02d}.{m['year'] % 100:02d}",
                 'h_boxes': h(m['boxes']), 'h_packed': h(m['packed']),
                 'show_label': not sparse or m['month'] == 1 or i == 0} for i, m in enumerate(months)]
        return {'months': rows, 'link': link}

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            obj._viewer = request.user                     # для packed_panel: що показувати цій людині
        return obj

    def packed_view(self, request, object_id):
        """📦 Що пакували в цю коробку: відправлення (за розмірами, як «📊 Використання»), записи «упаковано»
        замовлень і стовпчики по місяцях. Замовлення — лише з правом їх бачити."""
        from django.core.exceptions import PermissionDenied
        from django.http import Http404
        from django.template.response import TemplateResponse
        from .services import packaging_usage as pu
        box = PackagingMaterial.objects.filter(pk=object_id).first()
        if box is None:
            raise Http404
        if not self.has_view_permission(request, box):
            raise PermissionDenied
        try:
            days = max(1, min(int(request.GET.get('days') or 365), pu.DAYS_MAX))
        except ValueError:
            days = 365
        data = pu.packed(box, days)
        return TemplateResponse(request, 'admin/shipping/packagingmaterial/packed.html', {
            **self.admin_site.each_context(request), 'opts': self.model._meta,
            'title': _('📦 Що пакували в цю коробку'), 'box': box, 'dims': pu.dims_text(box), 'data': data,
            'chart': self._chart(data['months'], f'?days={days}'), 'presets': self.PACKED_PRESETS,
            'can_ship': request.user.has_perm('shipping.view_shipment'),
            'can_order': request.user.has_perm('sales.view_salesorder'),
            'card_url': reverse('admin:shipping_packagingmaterial_change', args=[box.pk]),
            'usage_url': reverse('admin:shipping_packagingmaterial_usage'),
            'back_url': reverse('admin:shipping_packagingmaterial_changelist'),
        })

    @admin.display(description=_('За рік'))
    def packed_panel(self, obj):
        """Картка коробки: стовпчики за 12 місяців, останні відправлення й «упаковано», «Усі →» — packed_view."""
        if not obj or not obj.pk:
            return '—'
        from django.template.loader import render_to_string
        from .services import packaging_usage as pu
        data = pu.packed(obj, 365)
        page = reverse('admin:shipping_packagingmaterial_packed', args=[obj.pk])
        if data['target'] is not None:
            return format_html('🔀 {} <a href="{}" translate="no">{}</a> — {} <a href="{}?days=365">{} →</a>',
                               _('Злито в'), reverse('admin:shipping_packagingmaterial_change',
                                                     args=[data['target'].pk]), data['target'],
                               _('її відправлення рахуються там.'),
                               reverse('admin:shipping_packagingmaterial_packed', args=[data['target'].pk]),
                               _('Що пакували в ціль'))
        t = data['totals']
        if not t['boxes'] and not t['packed']:
            return format_html('{} <a href="{}?days=3650">{} →</a>', _('За рік — жодного відправлення й запису '
                                                                       '«упаковано».'), page, _('За весь час'))
        viewer = getattr(obj, '_viewer', None)
        can_order = bool(viewer and viewer.has_perm('sales.view_salesorder'))
        chart = mark_safe(render_to_string('admin/shipping/packagingmaterial/_packed_chart.html',
                                           {'chart': self._chart(data['months'], f'{page}?days=365')}))
        last = format_html_join('', '<div>{} · {} · <b>{}</b> {}</div>', (
            (timezone.localtime(r['when']).strftime('%d.%m.%Y'),
             format_html('<span translate="no">{}</span>', r['s'].order.order_number)
             if (r['s'].order_id and can_order) else f"#{r['s'].pk}",
             r['qty'], _('шт')) for r in data['shipments'][:5]))
        return format_html(
            '<div style="margin-bottom:6px">{} <b>{} {}</b> {} <b>{}</b> {} · «{}» <b>{} {}</b></div>{}'
            '<div style="font-size:12px;margin-top:8px">{}{}</div><a href="{}?days=365" style="display:inline-block;'
            'margin-top:6px">📦 {} →</a>',
            _('За рік:'), t['boxes'], _('шт'), _('у'), t['shipments'], _('відправленнях'), _('Упаковано'),
            t['packed'], _('шт'), chart, format_html('<b>{}</b>', _('Останні відправлення:')) if last else '', last,
            page, _('Усі відправлення й «упаковано»'))

    @admin.display(description=_('🔀 Злиття'))
    def merged_info(self, obj):
        """Куди злили цю коробку (її відправлення рахуються й списуються як ціль) і які злили в неї — з історії
        (shipping/services/packaging_usage.history); «↩ Відкотити» — на сторінці «📊 Використання й схожі»."""
        from django.utils.html import format_html_join
        from .services import packaging_usage as pu
        if not obj or not obj.pk:
            return '—'
        parts = []
        target = getattr(obj, 'merged_into', None) if not obj.is_active else None
        if target is not None:
            parts.append(format_html('→ {} <a href="{}">{}</a> <span style="opacity:.7">({})</span>', _('злито в'),
                                     reverse('admin:shipping_packagingmaterial_change', args=[target.pk]), target,
                                     _('відправлення з розмірами цієї коробки рахуються й списуються як ціль')))
        page = reverse('admin:shipping_packagingmaterial_usage')
        rows = pu.history(target=obj, limit=10)
        if rows:
            parts.append(format_html_join('', '<div style="margin-top:4px">{} · {} {} — {} {} {} · <a href="{}#merge-{}">{}</a></div>', (
                (timezone.localtime(h['at']).strftime('%d.%m.%Y'), _('злито'),
                 ', '.join(f"{b.get('code') or '—'} {b.get('dims', '')}" for b in h['before'][1:]),
                 _('до злиття разом'), h['total'].get('boxes', 0), str(_('шт')) + (' · ↩ ' + str(_('відкочено')) if h['undone'] else ''),
                 page, h['merge'].pk, _('історія →')) for h in rows)))
        return format_html_join('', '{}', ((p,) for p in parts)) if parts else '—'

    @admin.display(description=_('Використано за рік'))
    def usage_col(self, obj):
        """Скільки коробок цього виду пішло за 365 днів (shipping/services/packaging_usage.py, кеш 10 хв)."""
        from .services.packaging_usage import usage_cached
        st = usage_cached(365)['materials'].get(obj.pk) or {}
        if not st.get('boxes'):
            return format_html('<span style="opacity:.5">{}</span>', '—')
        return format_html('<a href="{}?days=365" title="{}"><b>{}</b> {}<br><span style="font-size:11px;opacity:.75">'
                           '{} {}</span></a>', reverse('admin:shipping_packagingmaterial_packed', args=[obj.pk]),
                           _('Що пакували в цю коробку — відправлення по місяцях'), st['boxes'], _('шт'),
                           st['shipments'], _('відправл.'))

    def usage_view(self, request):
        """📊 Використання й схожі коробки: GET — статистика за період, розміри без коробки, групи схожих (±см);
        POST action=merge — злити вибрані в ціль (право змінювати коробки)."""
        from decimal import Decimal, InvalidOperation
        from django.core.exceptions import PermissionDenied
        from django.template.response import TemplateResponse
        from .services import packaging_usage as pu
        if not self.has_view_permission(request):
            raise PermissionDenied
        back = reverse('admin:shipping_packagingmaterial_usage')
        if request.method == 'POST':
            if not self.has_change_permission(request):
                raise PermissionDenied
            if request.POST.get('action') == 'undo':
                from .models import PackagingMerge
                m = PackagingMerge.objects.filter(pk=request.POST.get('merge') or 0).first()
                if m is None:
                    messages.error(request, _('Такого злиття немає.'))
                else:
                    try:
                        out = pu.undo(m, user=request.user)
                        messages.success(request, _('↩ Злиття #{} відкочено: коробок повернуто {}, рекомендацій товарів '
                                                    '{} (+ відновлено {}), «упаковано» {}, запас {}.').format(
                            m.pk, out['boxes'], out['recs'], out['dropped'], out['orders'], out['stock']))
                    except pu.MergeError as e:
                        messages.error(request, str(e))
                return redirect(back + '#merges')
            target = PackagingMaterial.objects.filter(pk=request.POST.get('target') or 0).first()
            ids = [int(x) for x in request.POST.getlist('merge') if str(x).isdigit()]
            others = list(PackagingMaterial.objects.filter(pk__in=ids).exclude(      # архівні теж
                pk=getattr(target, 'pk', 0)))
            if target is None or not others:
                messages.error(request, _('Виберіть коробку-ціль і хоча б одну, яку злити в неї.'))
            else:
                try:
                    out = pu.merge(target, others, user=request.user, via='admin')
                    messages.success(request, _('Злито в «{}»: {} коробки в архів, рекомендацій товарів перенесено {}, '
                                                '«упаковано» {}, запас +{}.').format(
                        target, len(out['archived']), out['moved_recs'], out['moved_orders'], out['stock']))
                except pu.MergeError as e:
                    messages.error(request, str(e))
            return redirect(back + '?' + request.GET.urlencode() if request.GET else back)
        try:
            days = max(1, min(int(request.GET.get('days') or 365), pu.DAYS_MAX))
        except ValueError:
            days = 365
        try:
            tol = Decimal(str(request.GET.get('tol') or '1').replace(',', '.'))
        except InvalidOperation:
            tol = Decimal('1')
        inactive = request.GET.get('inactive') == '1'
        data = pu.usage(days)
        stats = data['materials']
        boxes = list(PackagingMaterial.objects.all())
        rows = sorted(({'m': m, 'st': stats.get(m.pk) or {}, 'dims': pu.dims_text(m)} for m in boxes
                       if m.is_active or (stats.get(m.pk) or {}).get('boxes')),
                      key=lambda r: (-(r['st'].get('boxes') or 0), not r['m'].is_active, r['m'].pk))
        groups = pu.similar(tol, inactive, stats)
        for g in groups:
            g['rows'] = [{'m': m, 'st': stats.get(m.pk) or {}, 'dims': pu.dims_text(m)} for m in g['members']]
        context = {**self.admin_site.each_context(request), 'opts': self.model._meta,
                   'title': _('Використання й схожі коробки'), 'rows': rows, 'data': data, 'groups': groups,
                   'days': days, 'tol': f'{tol.normalize():f}', 'inactive': inactive,
                   'can_merge': self.has_change_permission(request),
                   'history': pu.history(limit=200 if request.GET.get('merges') == 'all' else 20),
                   'all_merges': request.GET.get('merges') == 'all',
                   'back_url': reverse('admin:shipping_packagingmaterial_changelist')}
        return TemplateResponse(request, 'admin/shipping/packagingmaterial/usage.html', context)

    @admin.action(description=_('✉️ Звіт про залишки вибраних…'), permissions=['view'])
    def stock_report_selected(self, request, queryset):
        ids = ','.join(str(pk) for pk in queryset.values_list('pk', flat=True))
        return redirect(reverse('admin:shipping_packagingmaterial_stock_report') + f'?ids={ids}&untracked=1')

    def stock_report_view(self, request):
        """✉️ Звіт про залишки упаковки: GET — перегляд і «Кому» (адреси виду «📦 Мало коробок»), POST — надіслати
        лише вибраним (право змінювати пакувальні матеріали)."""
        from django.core.exceptions import PermissionDenied
        from django.template.response import TemplateResponse
        from config.models import NotificationSettings
        from dashboard.notifications import (MAX_RECIPIENTS, PACKAGING_STATES, configured_recipients,
                                             parse_recipients)
        from dashboard.notify_routes import default_chat, route_chats, route_to
        from .services import packaging_stock
        if not self.has_view_permission(request):
            raise PermissionDenied
        src = request.POST if request.method == 'POST' else request.GET
        ids = [int(x) for x in (src.get('ids') or '').split(',') if x.strip().isdigit()][:500]
        untracked = src.get('untracked') == '1'
        rep = packaging_stock.report(ids=ids or None, untracked=untracked)
        ns = NotificationSettings.get()
        configured = route_to(ns, 'packaging') or configured_recipients(ns)
        tg_ready = bool(ns.telegram_bot_token and (route_chats(ns, 'packaging') or default_chat(ns)))
        can_send = self.has_change_permission(request)
        text, telegram, error = ', '.join(configured), False, ''
        changelist = reverse('admin:shipping_packagingmaterial_changelist')
        if request.method == 'POST':
            if not can_send:
                raise PermissionDenied
            text = request.POST.get('to', '')
            telegram = tg_ready and request.POST.get('telegram') == '1'
            emails, bad = parse_recipients(text)
            if not rep['rows']:
                error = _('Немає коробок для звіту.')
            elif bad:
                error = _('Неправильні адреси: {}').format(', '.join(bad))
            elif len(emails) > MAX_RECIPIENTS:
                error = _('Забагато адрес — не більше {}.').format(MAX_RECIPIENTS)
            elif emails and not ns.email_host:
                error = _('Пошту (SMTP) не налаштовано — «Налаштування → Сповіщення» → «Email (SMTP)».')
            elif not emails and not telegram:
                error = _('Кому надсилати? Впишіть адресу або виберіть Telegram.')
            else:
                sent = packaging_stock.send_report(rep, emails, telegram)
                if sent:
                    where = [', '.join(emails)] if 'лист' in sent else []
                    where += ['Telegram'] if 'Telegram' in sent else []
                    self.message_user(request, _('✅ Звіт про залишки надіслано: {}.').format('; '.join(where)),
                                      messages.SUCCESS)
                    return redirect(changelist)
                error = _('Не вдалося надіслати — перевірте пошту (SMTP) і Telegram у «Налаштування → Сповіщення».')
        rows = [{**r, 'mark': PACKAGING_STATES[r['state']]} for r in rep['rows']]
        query = (f'ids={",".join(map(str, ids))}&' if ids else '')
        return TemplateResponse(request, 'admin/shipping/packagingmaterial/stock_report.html', {
            **self.admin_site.each_context(request), 'opts': self.model._meta,
            'title': _('✉️ Звіт про залишки упаковки'), 'rows': rows, 'counts': rep['counts'],
            'ids': ','.join(map(str, ids)), 'selected': bool(ids), 'untracked': untracked,
            'toggle_url': '?' + query + ('' if untracked else 'untracked=1'),
            'to': text, 'configured': ', '.join(configured), 'my_email': request.user.email or '',
            'telegram': telegram, 'tg_ready': tg_ready, 'error': error, 'can_send': can_send,
            'back_url': changelist, 'routes_url': reverse('admin:config_notificationsettings_changelist'),
        })

    fieldsets = (
        ('📦 Упаковка', {
            'fields': ('box_type', 'name', ('code', 'size_class'), 'is_active', 'merged_info', 'notes',
                       'label_panel'),
        }),
        ('📐 Розміри', {
            'fields': (('length_cm', 'width_cm', 'height_cm'), 'fold_heights', 'fold_panel'),
            'description': 'Внутрішні розміри коробки в сантиметрах. Коробку з насічками, яку можна зробити '
                           'нижчою, заводьте один раз — на повну висоту, а нижчі висоти впишіть у «Можна скласти '
                           'до висоти».',
        }),
        ('⚖️ Вага', {
            'fields': (('tare_weight_kg', 'max_weight_kg'),),
        }),
        ('💰 Вартість', {
            'fields': ('cost',),
        }),
        ('🏬 Запас на складі', {
            'fields': ('track_stock', 'stock_panel', ('receive_qty', 'count_qty'), 'move_note',
                       ('min_stock', 'reorder_qty'), 'buy_url', 'movements_panel'),
            'description': 'Оформлене відправлення з коробкою цих розмірів (±1 см) списує її, скасоване — '
                           'повертає. Коли залишиться «Мінімальний запас» або менше — повідомлення; кому й куди — '
                           '«Налаштування доставки» → «📦 Запас коробок».',
        }),
        ('📦 Що пакували', {
            'fields': ('packed_panel',),
            'description': 'Відправлення з цією коробкою (за розмірами посилки) і записи «упаковано» в замовленнях — '
                           'по місяцях. Клік на місяць — його відправлення.',
        }),
    )

    def save_model(self, request, obj, form, change):
        from .services import packaging_stock
        super().save_model(request, obj, form, change)
        note = form.cleaned_data.get('move_note') or ''
        if form.cleaned_data.get('count_qty') is not None:
            packaging_stock.count(obj, form.cleaned_data['count_qty'], user=request.user, note=note)
        if form.cleaned_data.get('receive_qty'):
            packaging_stock.receive(obj, form.cleaned_data['receive_qty'], user=request.user, note=note)
        if change and ('min_stock' in form.changed_data or 'is_active' in form.changed_data):
            transaction.on_commit(lambda: packaging_stock.check_low(obj.pk))

    def _set_archived(self, request, queryset, archived):
        """«Активна» = not archived для вибраних, що ще не в цьому стані; кожна — запис в історії. → [змінені]."""
        changed = []
        for obj in queryset.filter(is_active=archived):
            obj.is_active = not archived
            obj.save(update_fields=['is_active'])
            self.log_change(request, obj, [{'changed': {'fields': ['Активна']}}])
            changed.append(obj)
        return changed

    @admin.action(description=_('🗄 В архів — не використовуємо'), permissions=['change'])
    def archive_selected(self, request, queryset):
        changed = self._set_archived(request, queryset, True)
        if not changed:
            self.message_user(request, _('Вибрані вже в архіві.'), messages.INFO)
            return
        url = reverse('admin:shipping_packagingmaterial_changelist') + f'?{PackagingArchiveFilter.parameter_name}=' \
            + PackagingArchiveFilter.ARCHIVE
        self.message_user(request, format_html(
            '{} <a href="{}">{} →</a>',
            _('🗄 В архіві: {} — більше не пропонуються в упаковці й не списуються новими відправленнями.').format(
                ', '.join(str(o) for o in changed)), url, _('Архів')), messages.SUCCESS)

    @admin.action(description=_('↩ Повернути з архіву'), permissions=['change'])
    def restore_selected(self, request, queryset):
        from .services import packaging_stock
        changed = self._set_archived(request, queryset, False)
        if not changed:
            self.message_user(request, _('Вибрані вже використовуються — в архіві їх немає.'), messages.INFO)
            return
        pks = [o.pk for o in changed if o.track_stock]
        transaction.on_commit(lambda: [packaging_stock.check_low(pk) for pk in pks])
        self.message_user(request, _('↩ Знову використовуємо: {}.').format(', '.join(str(o) for o in changed)),
                          messages.SUCCESS)

    @admin.display(description=_('На складі'), ordering='stock_qty')
    def stock_col(self, obj):
        if not obj.track_stock:
            return format_html('<span style="color:var(--text-muted,#607d8b)">{}</span>', '—')
        if obj.stock_qty <= 0:
            return format_html('<b style="color:var(--err,#f85149)" title="{}">⛔ {} шт</b>', _('Немає — треба купити'),
                               obj.stock_qty)
        if obj.is_low:
            return format_html('<b style="color:var(--err,#f85149)" title="{}">⚠️ {} шт</b>',
                               _('Мінімум: {}').format(obj.effective_min), obj.stock_qty)
        return format_html('{} шт', obj.stock_qty)

    def get_changelist_instance(self, request):
        cl = super().get_changelist_instance(request)
        from .services.packaging_stock import _with_default
        _with_default(cl.result_list)                # «Мінімальний запас за замовчуванням» одним запитом
        return cl

    @admin.display(description=_('Зараз на складі'))
    def stock_panel(self, obj):
        if not obj or not obj.pk:
            return _('Збережіть коробку — потім можна вписати, скільки їх є.')
        if not obj.track_stock:
            return _('Облік не ведеться — увімкніть «Вести облік на складі» і впишіть «Фактично є зараз».')
        state = (format_html('<b style="color:var(--err,#f85149)">⚠️ {}</b>', _('мало — треба купити'))
                 if obj.is_low else format_html('<span style="color:var(--ok,#3fb950)">✓ {}</span>', _('вистачає'))
                 if obj.effective_min is not None else _('мінімум не задано — без повідомлень'))
        if obj.min_stock is None and obj.effective_min is not None:
            state = format_html('{} · <span style="color:var(--text-muted,#607d8b)">{}</span>', state,
                                _('мінімум за замовчуванням: {} шт («Налаштування доставки»)').format(obj.effective_min))
        since = timezone.localtime(obj.stock_since).strftime('%d.%m.%Y %H:%M') if obj.stock_since else '—'
        return format_html('<b style="font-size:16px">{} шт</b> · {} · <span style="color:var(--text-muted,#607d8b)">'
                           '{} {}</span>', obj.stock_qty, state, _('облік з'), since)

    @admin.display(description=_('Останні рухи'))
    def movements_panel(self, obj):
        if not obj or not obj.pk:
            return '—'
        moves = list(obj.movements.select_related('shipment', 'user')[:15])
        if not moves:
            return _('Рухів ще немає.')
        rows = format_html_join('', '<tr><td>{}</td><td>{}</td><td style="text-align:right">{}</td>'
                                    '<td style="text-align:right">{}</td><td>{}</td></tr>', (
            (timezone.localtime(m.created_at).strftime('%d.%m.%Y %H:%M'), m.get_kind_display(), f'{m.qty:+d}',
             m.balance,
             format_html('<a href="{}">{}</a>', reverse('admin:shipping_shipment_detail', args=[m.shipment_id]),
                         m.note) if m.shipment_id else (m.note + (f' · {m.user}' if m.user_id else '')))
            for m in moves))
        more = reverse('admin:shipping_packagingmovement_changelist') + f'?material__id__exact={obj.pk}'
        return format_html('<table style="font-size:12px;width:100%"><tr><th>{}</th><th>{}</th><th>{}</th>'
                           '<th>{}</th><th>{}</th></tr>{}</table><a href="{}">{} →</a>',
                           _('Коли'), _('Що'), _('Шт'), _('Залишок'), _('Деталі'), rows, more, _('Усі рухи'))

    def type_badge(self, obj):
        colors = {
            'box':      '#1565c0', 'envelope': '#6a1b9a',
            'tube':     '#4e342e', 'bag':      '#2e7d32', 'custom': '#455a64',
        }
        bg = colors.get(obj.box_type, '#455a64')
        return format_html(
            '<span style="background:{};color:#fff;padding:2px 8px;'
            'border-radius:10px;font-size:11px">{}</span>',
            bg, obj.get_box_type_display(),
        )
    type_badge.short_description = _('Тип')

    def dimensions_col(self, obj):
        dims = format_html(
            '<span style="font-family:monospace;color:#80cbc4">'
            '{}×{}×{} см</span>',
            obj.length_cm, obj.width_cm, obj.height_cm,
        )
        folds = obj.heights[1:]
        if not folds:
            return dims
        return format_html('{}<br><span style="font-size:11px;color:var(--text-muted,#607d8b)" title="{}">↧ {} см</span>',
                           dims, _('Можна скласти до висоти'), ' · '.join(f'{h.normalize():f}' for h in folds))
    dimensions_col.short_description = _('Розміри (Д×Ш×В)')

    def volume_col(self, obj):
        return format_html('<span style="color:#607d8b">{} см³</span>', obj.volume_cm3)
    volume_col.short_description = _('Об\'єм')


@admin.register(PackagingMovement)
class PackagingMovementAdmin(admin.ModelAdmin):
    """Журнал запасу коробок — лише перегляд: рухи пишуть відправлення й картка коробки."""
    list_display = ('created_at', 'material', 'kind', 'qty', 'balance', 'shipment_link', 'note', 'user')
    list_filter = ('kind', 'material')
    search_fields = ('note', 'material__name', 'shipment__tracking_number')
    list_select_related = ('material', 'shipment', 'user')
    date_hierarchy = 'created_at'

    @admin.display(description=_('Відправлення'))
    def shipment_link(self, obj):
        if not obj.shipment_id:
            return '—'
        return format_html('<a href="{}">{}</a>', reverse('admin:shipping_shipment_detail', args=[obj.shipment_id]),
                           obj.shipment.tracking_number or f'#{obj.shipment_id}')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# ── Carrier Admin ─────────────────────────────────────────────────────────────

@admin.register(Carrier)
class CarrierAdmin(admin.ModelAdmin):
    change_form_template = 'admin/shipping/carrier_change_form.html'
    search_fields = ("name", "carrier_type")
    list_display  = ("name", "carrier_type_badge", "is_active", "is_default",
                     "sender_name", "sender_country", "has_credentials")
    list_filter   = ("carrier_type", "is_active", "is_default")
    list_editable = ("is_active", "is_default")

    fieldsets = (
        ("🚚 Перевізник", {
            "fields": ("name", "carrier_type", "is_active", "is_default", "notes")
        }),
        ("🔑 API налаштування", {
            "fields": ("api_key", "api_secret", "api_url", "connection_uuid", "import_account", "track_api_key"),
            "description": (
                "<b>Jumingo:</b> api_key = X-AUTH-TOKEN, connection_uuid = UUID інтеграції.<br>"
                "<b>DHL:</b> api_key = API Key, api_secret = API Secret, connection_uuid = Account Number експорту й "
                "Innerdeutsch, «акаунт імпорту / третьої країни» — для посилок, де відправник за кордоном "
                "(Minerva вибирає сама), api_url = <code>test</code> для sandbox.<br>"
                "<b>UPS:</b> api_key = Client ID, api_secret = Client Secret, connection_uuid = Account Number, "
                "api_url = <code>sandbox</code> для тестів (порожньо = production).<br>"
                "<b>DHL Tracking:</b> track_api_key = окремий Tracking API ключ."
            ),
        }),
        ("📤 Дані відправника", {
            "fields": (
                ("sender_name", "sender_company"),
                "sender_street",
                ("sender_city", "sender_zip", "sender_country"),
                ("sender_state", "sender_phone", "sender_email"),
            ),
            "description": "Ці дані підставляються автоматично при кожному відправленні."
        }),
    )

    def get_form(self, request, obj=None, **kwargs):
        from django.forms import PasswordInput
        form = super().get_form(request, obj, **kwargs)
        for field_name in ('api_key', 'api_secret', 'track_api_key'):
            if field_name in form.base_fields:
                form.base_fields[field_name].widget = PasswordInput(render_value=True)
        return form

    def carrier_type_badge(self, obj):
        colors = {
            "jumingo": "#e91e63", "dhl": "#ffcc00",
            "ups": "#351c75", "fedex": "#4d148c", "other": "#607d8b",
        }
        color = colors.get(obj.carrier_type, "#607d8b")
        text_color = "#000" if obj.carrier_type == "dhl" else "#fff"
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;'
            'border-radius:10px;font-size:11px;font-weight:700">{}</span>',
            color, text_color, obj.get_carrier_type_display()
        )
    carrier_type_badge.short_description = _("Тип")

    def has_credentials(self, obj):
        if obj.api_key:
            return format_html('<span style="color:#4caf50;font-weight:bold">✅ Так</span>')
        return format_html('<span style="color:#f44336">❌ Немає</span>')
    has_credentials.short_description = _("API ключ")

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        extra_context = extra_context or {}
        if object_id:
            try:
                carrier = Carrier.objects.get(pk=object_id)
                if carrier.carrier_type == 'ups' and carrier.api_key:
                    extra_context['ups_carrier_pk'] = object_id
                elif carrier.carrier_type in ('dhl', 'fedex', 'jumingo') and carrier.api_key:
                    extra_context['api_log_carrier_pk'] = object_id
                    extra_context['api_log_carrier_type'] = carrier.carrier_type.upper()
            except Carrier.DoesNotExist:
                pass
        return super().changeform_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path('<int:pk>/test-ups-token/',
                 self.admin_site.admin_view(self.test_ups_token_view),
                 name='carrier_test_ups_token'),
            path('<int:pk>/test-ups-rates/',
                 self.admin_site.admin_view(self.test_ups_rates_view),
                 name='carrier_test_ups_rates'),
            path('<int:pk>/ups-debug/',
                 self.admin_site.admin_view(self.ups_debug_view),
                 name='carrier_ups_debug'),
            path('<int:pk>/ups-log/',
                 self.admin_site.admin_view(self.ups_log_view),
                 name='carrier_ups_log'),
            path('<int:pk>/ups-log/clear/',
                 self.admin_site.admin_view(self.ups_log_clear_view),
                 name='carrier_ups_log_clear'),
            path('<int:pk>/ups-log/download/',
                 self.admin_site.admin_view(self.ups_log_download_view),
                 name='carrier_ups_log_download'),
            path('<int:pk>/api-log/',
                 self.admin_site.admin_view(self.carrier_api_log_view),
                 name='carrier_api_log'),
            path('<int:pk>/api-log/clear/',
                 self.admin_site.admin_view(self.carrier_api_log_clear_view),
                 name='carrier_api_log_clear'),
            path('<int:pk>/api-log/download/',
                 self.admin_site.admin_view(self.carrier_api_log_download_view),
                 name='carrier_api_log_download'),
            path('<int:pk>/test-fedex-token/',
                 self.admin_site.admin_view(self.test_fedex_token_view),
                 name='carrier_test_fedex_token'),
            path('<int:pk>/test-fedex-rates/',
                 self.admin_site.admin_view(self.test_fedex_rates_view),
                 name='carrier_test_fedex_rates'),
            path('<int:pk>/test-dhl-rates/',
                 self.admin_site.admin_view(self.test_dhl_rates_view),
                 name='carrier_test_dhl_rates'),
            path('<int:pk>/test-jumingo-rates/',
                 self.admin_site.admin_view(self.test_jumingo_rates_view),
                 name='carrier_test_jumingo_rates'),
            path('<int:pk>/ups-billing/',
                 self.admin_site.admin_view(self.ups_billing_view),
                 name='carrier_ups_billing'),
        ]
        return custom + urls

    def test_ups_token_view(self, request, pk):
        from .ups_client import UPSClient, UPSError
        carrier = get_object_or_404(Carrier, pk=pk)
        try:
            client = UPSClient(carrier=carrier)
            token = client.get_token()
            return JsonResponse({
                'ok': True,
                'message': f'Токен отримано ({len(token)} симв.)',
                'mode': 'Sandbox' if (carrier.api_url or '').lower() == 'sandbox' else 'Production',
            })
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)})

    def test_ups_rates_view(self, request, pk):
        from .ups_client import UPSClient, UPSError
        carrier = get_object_or_404(Carrier, pk=pk)
        # Use sender country to pick a domestic/nearby test destination
        origin = (carrier.sender_country or 'DE').upper()
        _test_dest = {
            'DE': {'name': 'Test', 'address_line': 'Marienplatz 1',   'city': 'Munich',   'postal': '80331',   'country': 'DE'},
            'AT': {'name': 'Test', 'address_line': 'Stephansplatz 1', 'city': 'Vienna',   'postal': '1010',    'country': 'AT'},
            'CH': {'name': 'Test', 'address_line': 'Bahnhofstr. 1',   'city': 'Zurich',   'postal': '8001',    'country': 'CH'},
            'PL': {'name': 'Test', 'address_line': 'Rynek 1',         'city': 'Warsaw',   'postal': '00-272',  'country': 'PL'},
            'GB': {'name': 'Test', 'address_line': '1 The Strand',    'city': 'London',   'postal': 'WC2N 5HR','country': 'GB'},
            'US': {'name': 'Test', 'address_line': '100 Main St',     'city': 'New York', 'postal': '10001',   'country': 'US', 'state': 'NY'},
        }
        to_addr = _test_dest.get(origin, {
            'name': 'Test', 'address_line': 'Test Street 1',
            'city': carrier.sender_city or 'Berlin',
            'postal': carrier.sender_zip or '10115',
            'country': origin,
        })
        try:
            client = UPSClient(carrier=carrier)
            rates = client.get_rates(
                to_address=to_addr,
                packages=[{'weight_kg': 1.0, 'length_cm': 20, 'width_cm': 15, 'height_cm': 10}],
            )
            return JsonResponse({
                'ok': True,
                'route': f"{origin} → {to_addr['country']} ({to_addr['city']})",
                'rates': [
                    {'name': r['name'], 'price': str(r['price']), 'currency': r['currency'],
                     'transit_days': r.get('transit_days'), 'delivery_date': r.get('delivery_date', '')}
                    for r in rates[:8]
                ],
            })
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)})

    def test_fedex_token_view(self, request, pk):
        from .fedex_client import FedExClient, FedExError
        carrier = get_object_or_404(Carrier, pk=pk)
        try:
            client = FedExClient(carrier=carrier)
            token = client.get_token()
            return JsonResponse({
                'ok': True,
                'message': f'Токен отримано ({len(token)} симв.)',
                'mode': 'Sandbox' if (carrier.api_url or '').lower() == 'sandbox' else 'Production',
            })
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)})

    def test_fedex_rates_view(self, request, pk):
        from .fedex_client import FedExClient, FedExError
        carrier = get_object_or_404(Carrier, pk=pk)
        origin = (carrier.sender_country or 'DE').upper()
        _test_dest = {
            'DE': {'name': 'Test', 'address_line': 'Marienplatz 1',   'city': 'Munich',   'postal': '80331',    'country': 'DE'},
            'AT': {'name': 'Test', 'address_line': 'Stephansplatz 1', 'city': 'Vienna',   'postal': '1010',     'country': 'AT'},
            'CH': {'name': 'Test', 'address_line': 'Bahnhofstr. 1',   'city': 'Zurich',   'postal': '8001',     'country': 'CH'},
            'PL': {'name': 'Test', 'address_line': 'Rynek 1',         'city': 'Warsaw',   'postal': '00-272',   'country': 'PL'},
            'GB': {'name': 'Test', 'address_line': '1 The Strand',    'city': 'London',   'postal': 'WC2N 5HR', 'country': 'GB'},
            'US': {'name': 'Test', 'address_line': '100 Main St',     'city': 'New York', 'postal': '10001',    'country': 'US', 'state': 'NY'},
        }
        to_addr = _test_dest.get(origin, {
            'name': 'Test', 'address_line': 'Test Street 1',
            'city': carrier.sender_city or 'Berlin',
            'postal': carrier.sender_zip or '10115',
            'country': origin,
        })
        try:
            client = FedExClient(carrier=carrier)
            rates = client.get_rates(
                to_address=to_addr,
                packages=[{'weight_kg': 1.0, 'length_cm': 20, 'width_cm': 15, 'height_cm': 10}],
            )
            return JsonResponse({
                'ok': True,
                'route': f"{origin} → {to_addr['country']} ({to_addr['city']})",
                'rates': [
                    {'name': r['name'], 'price': str(r['price']), 'currency': r['currency'],
                     'transit_days': r.get('transit_days'), 'delivery_date': r.get('delivery_date', '')}
                    for r in rates[:8]
                ],
            })
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)})

    def test_dhl_rates_view(self, request, pk):
        from .services.dhl import get_rates as _dhl_rates
        carrier = get_object_or_404(Carrier, pk=pk)
        origin = (carrier.sender_country or 'DE').upper()
        _test_dest = {
            'DE': {'city': 'Munich',   'postal': '80331',    'country': 'DE'},
            'AT': {'city': 'Vienna',   'postal': '1010',     'country': 'AT'},
            'CH': {'city': 'Zurich',   'postal': '8001',     'country': 'CH'},
            'PL': {'city': 'Warsaw',   'postal': '00-272',   'country': 'PL'},
            'GB': {'city': 'London',   'postal': 'WC2N 5HR', 'country': 'GB'},
            'US': {'city': 'New York', 'postal': '10001',    'country': 'US'},
        }
        to = _test_dest.get(origin, {'city': carrier.sender_city or 'Berlin',
                                      'postal': carrier.sender_zip or '10115', 'country': origin})
        try:
            r = _dhl_rates(carrier, to['country'], to['postal'], to['city'], 1.0, 20, 15, 10)
            if r.get('error'):
                return JsonResponse({'ok': False, 'error': r['error']})
            return JsonResponse({
                'ok': True,
                'route': f"{origin} → {to['country']} ({to['city']})",
                'rates': [
                    {'name': p.get('name', ''), 'price': str(p.get('price', '0')),
                     'currency': p.get('currency', 'EUR'),
                     'transit_days': p.get('transit_days'), 'delivery_date': p.get('delivery_date', '')}
                    for p in (r.get('products') or [])[:8]
                ],
            })
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)})

    def test_jumingo_rates_view(self, request, pk):
        from .services.jumingo import get_service
        carrier = get_object_or_404(Carrier, pk=pk)
        origin = (carrier.sender_country or 'DE').upper()
        _test_dest = {
            'DE': {'city': 'Munich', 'postal': '80331', 'country': 'DE'},
            'AT': {'city': 'Vienna', 'postal': '1010',  'country': 'AT'},
            'PL': {'city': 'Warsaw', 'postal': '00-272','country': 'PL'},
            'GB': {'city': 'London', 'postal': 'WC2N 5HR','country': 'GB'},
        }
        to = _test_dest.get(origin, {'city': 'Berlin', 'postal': '10115', 'country': 'DE'})
        try:
            service = get_service(carrier)
            r = service.get_rates_preview(to['country'], to['postal'], to['city'], 1.0, 20, 15, 10)
            preview_id = r.get('preview_id')
            if preview_id:
                try:
                    service.delete_shipment(preview_id)
                except Exception:
                    pass
            if r.get('error'):
                return JsonResponse({'ok': False, 'error': r['error']})
            tariffs = r.get('tariffs') or []
            return JsonResponse({
                'ok': True,
                'route': f"{origin} → {to['country']} ({to['city']})",
                'rates': [
                    {'name': f"{(t.get('shipper') or {}).get('name','')} {t.get('name','')}".strip(),
                     'price': str(t.get('price_brutto', 0)), 'currency': t.get('currency', 'EUR'),
                     'transit_days': ((t.get('dates') or {}).get('transit_time_range') or {}).get('days'),
                     'delivery_date': ''}
                    for t in tariffs[:8]
                ],
            })
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)})

    def ups_debug_view(self, request, pk):
        """Покроковий debug UPS API — показує точний запит і відповідь кожного кроку."""
        import base64, uuid, time
        import requests as req_lib
        from django.core.cache import cache

        carrier = get_object_or_404(Carrier, pk=pk)
        steps = []

        def _mask(s):
            s = str(s or '')
            return s[:4] + '****' + s[-4:] if len(s) > 8 else '****'

        def _step(name, method, url, headers, body=None, params=None):
            t0 = time.time()
            display_headers = {k: (_mask(v) if k.lower() in ('authorization', 'x-merchant-id') else v)
                               for k, v in headers.items()}
            step = {
                'step': name, 'method': method, 'url': url,
                'request_headers': display_headers,
                'request_body': body,
                'request_params': params,
            }
            try:
                if method == 'POST':
                    r = req_lib.post(url, headers=headers, json=body, timeout=30)
                else:
                    r = req_lib.get(url, headers=headers, params=params, timeout=30)
                step['status'] = r.status_code
                step['ok'] = r.ok
                try:
                    step['response'] = r.json()
                except Exception:
                    step['response'] = r.text[:1000]
                step['ms'] = int((time.time() - t0) * 1000)
            except Exception as e:
                step['status'] = None
                step['ok'] = False
                step['response'] = str(e)
                step['ms'] = int((time.time() - t0) * 1000)
            return step

        # ── Step 1: OAuth Token ──────────────────────────────────────────────
        is_sandbox = (carrier.api_url or '').lower() in ('sandbox', 'test', 'staging')
        base_url = 'https://wwwcie.ups.com' if is_sandbox else 'https://onlinetools.ups.com'
        creds_b64 = base64.b64encode(f'{carrier.api_key}:{carrier.api_secret}'.encode()).decode()

        s1 = _step(
            '1. OAuth Token',
            'POST',
            f'{base_url}/security/v1/oauth/token',
            headers={
                'Authorization': f'Basic {creds_b64}',
                'Content-Type': 'application/x-www-form-urlencoded',
                'x-merchant-id': carrier.connection_uuid,
            },
            body='grant_type=client_credentials',
        )
        # Override: POST with data= not json=
        t0 = time.time()
        try:
            r1 = req_lib.post(
                f'{base_url}/security/v1/oauth/token',
                headers={
                    'Authorization': f'Basic {creds_b64}',
                    'Content-Type': 'application/x-www-form-urlencoded',
                    'x-merchant-id': carrier.connection_uuid,
                },
                data='grant_type=client_credentials',
                timeout=30,
            )
            s1['status'] = r1.status_code
            s1['ok'] = r1.ok
            try:
                rj = r1.json()
                token = rj.get('access_token', '')
                s1['response'] = {**rj, 'access_token': _mask(token)} if token else rj
                s1['token_len'] = len(token)
                s1['expires_in'] = rj.get('expires_in')
            except Exception:
                s1['response'] = r1.text[:500]
                token = ''
        except Exception as e:
            s1['ok'] = False
            s1['response'] = str(e)
            token = ''
        s1['ms'] = int((time.time() - t0) * 1000)
        steps.append(s1)

        if not token:
            return JsonResponse({'steps': steps, 'summary': '❌ Зупинено: токен не отримано'})

        auth_headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'transId': str(uuid.uuid4())[:32],
            'transactionSrc': 'minerva-bi-debug',
        }

        origin = (carrier.sender_country or 'DE').upper()

        shipper_addr = {
            'name': carrier.sender_name or carrier.sender_company or 'Sender',
            'address_line': carrier.sender_street or '', 'city': carrier.sender_city or '',
            'postal': carrier.sender_zip or '', 'country': origin,
        }

        # International test destinations (probe all 3 to find which routes are enabled)
        INTL_DESTS = [
            {'label': f'{origin}→NL', 'name': 'Test NL',
             'address_line': 'Dam 1', 'city': 'Amsterdam', 'postal': '1012 JS', 'country': 'NL'},
            {'label': f'{origin}→CN', 'name': 'Test CN',
             'address_line': 'Shilong Industry Zone', 'city': 'Dongguan', 'postal': '523000', 'country': 'CN'},
            {'label': f'{origin}→US', 'name': 'Test US',
             'address_line': '100 Main St', 'city': 'Los Angeles', 'postal': '90001', 'country': 'US', 'state': 'CA'},
        ]

        rate_url        = f'{base_url}/api/rating/v2409/Shop'
        rate_url_single = f'{base_url}/api/rating/v2409/Rate'

        def fmt_addr(a):
            r = {'AddressLine': [a.get('address_line', '')], 'City': a.get('city', ''),
                 'PostalCode': a.get('postal', ''), 'CountryCode': (a.get('country') or 'DE').upper()}
            if a.get('state'):
                r['StateProvinceCode'] = a['state'].upper()
            return r

        def pkg(code, weight='1'):
            return {'PackagingType': {'Code': code},
                    'Dimensions': {'UnitOfMeasurement': {'Code': 'CM'},
                                   'Length': '20', 'Width': '15', 'Height': '10'},
                    'PackageWeight': {'UnitOfMeasurement': {'Code': 'KGS'}, 'Weight': weight}}

        def shipment_obj(dest, pkg_obj, svc=None):
            s = {
                'Shipper':  {'Name': shipper_addr['name'], 'ShipperNumber': carrier.connection_uuid,
                             'Address': fmt_addr(shipper_addr)},
                'ShipTo':   {'Name': dest['name'], 'Address': fmt_addr(dest)},
                'ShipFrom': {'Name': shipper_addr['name'], 'Address': fmt_addr(shipper_addr)},
                'PaymentDetails': {
                    'ShipmentCharge': {
                        'Type': '01',
                        'BillShipper': {'AccountNumber': carrier.connection_uuid},
                    },
                },
                'ShipmentRatingOptions': {'NegotiatedRatesIndicator': ''},
                'Package':  [pkg_obj],
            }
            if svc:
                s['Service'] = {'Code': svc}
            return s

        def rate_payload(option, dest, pkg_obj, svc=None):
            return {'RateRequest': {
                'Request': {'RequestOption': option, 'TransactionReference': {'CustomerContext': 'debug'}},
                'Shipment': shipment_obj(dest, pkg_obj, svc),
            }}

        def _err_msg(s):
            resp = s.get('response') or {}
            errs = resp.get('response', {}).get('errors') or []
            return errs[0].get('message', '?') if errs else str(resp)[:120]

        # ── Step 2: Shop each international destination with pkg=00 ─────────
        first_ok_dest = None
        for i, dest in enumerate(INTL_DESTS, start=2):
            s = _step(f'{i}. Shop {dest["label"]} pkg=00',
                      'POST', rate_url, auth_headers,
                      rate_payload('Shop', dest, pkg('00')))
            steps.append(s)
            if s.get('ok') and first_ok_dest is None:
                first_ok_dest = dest

        if first_ok_dest is None:
            fail_steps = [f"{s['step']}: {_err_msg(s)}" for s in steps[1:] if not s.get('ok')]
            return JsonResponse({
                'steps': steps,
                'summary': f'❌ Жоден маршрут не відповів. Можливо акаунт не активований. FAIL: {fail_steps}',
            })

        dest = first_ok_dest
        # ── Step 5: Probe all packaging codes for working destination ────────
        PKG_LABELS = {'02': 'My Packaging', '00': 'Unknown', '21': 'Express Box',
                      '2a': 'Small Exp Box', '2b': 'Med Exp Box', '2c': 'Large Exp Box'}
        first_ok_pkg = None
        step_n = len(INTL_DESTS) + 2
        for pkg_code, pkg_label in PKG_LABELS.items():
            s = _step(f'{step_n}. Shop {dest["label"]} pkg={pkg_code} ({pkg_label})',
                      'POST', rate_url, auth_headers,
                      rate_payload('Shop', dest, pkg(pkg_code)))
            steps.append(s)
            step_n += 1
            if s.get('ok') and first_ok_pkg is None:
                first_ok_pkg = pkg_code

        # ── Final steps: Rate individual services ────────────────────────────
        test_pkg = first_ok_pkg or '00'
        for svc_code, svc_label in [('07', 'Worldwide Express'), ('65', 'Worldwide Saver'), ('11', 'Standard')]:
            s = _step(f'{step_n}. Rate svc={svc_code} ({svc_label}) {dest["label"]} pkg={test_pkg}',
                      'POST', rate_url_single, auth_headers,
                      rate_payload('Rate', dest, pkg(test_pkg), svc=svc_code))
            steps.append(s)
            step_n += 1

        ok_steps   = [s['step'] for s in steps if s.get('ok')]
        fail_steps = [f"{s['step']}: {_err_msg(s)}" for s in steps if not s.get('ok')]
        working_pkg = f'✅ Working pkg: {first_ok_pkg}' if first_ok_pkg else '⚠️ pkg=00 used as fallback'
        return JsonResponse({
            'steps': steps,
            'working_route': dest['label'],
            'working_packaging_code': first_ok_pkg,
            'summary': f'{working_pkg} | Route: {dest["label"]} | OK: {ok_steps} | FAIL: {fail_steps}',
        })

    def ups_log_view(self, request, pk):
        """Перегляд лог-файлу UPS API запитів/відповідей. POST — зберегти налаштування."""
        import json as _json
        from .ups_logger import get_log, LOG_FILE
        from .models import ShippingSettings

        carrier = get_object_or_404(Carrier, pk=pk)

        if request.method == 'POST':
            try:
                val = int(request.POST.get('max_entries', 20))
                val = max(1, min(val, 500))
                s = ShippingSettings.get()
                s.ups_log_max_entries = val
                s.save(update_fields=['ups_log_max_entries'])
                messages.success(request, f'✅ Ліміт логу збережено: {val} записів')
            except (ValueError, TypeError):
                messages.error(request, '❌ Невірне значення ліміту')
            except Exception as e:
                messages.error(request, f'❌ Помилка збереження: {e}')
            return redirect(reverse('admin:carrier_ups_log', args=[pk]))

        # Read max_entries with fallback (migration may not be applied yet)
        try:
            settings_obj = ShippingSettings.get()
            max_entries = settings_obj.ups_log_max_entries
        except Exception:
            max_entries = 20
        raw_entries = get_log()
        entries = []
        for e in raw_entries:
            entries.append({
                'ts':          e.get('ts', ''),
                'action':      e.get('action', ''),
                'method':      e.get('method', ''),
                'url':         e.get('url', ''),
                'carrier_id':  e.get('carrier_id'),
                'duration_ms': e.get('duration_ms'),
                'error':       e.get('error'),
                'req_headers': _json.dumps(e.get('request', {}).get('headers') or {}, ensure_ascii=False, indent=2),
                'req_body':    _json.dumps(e.get('request', {}).get('body'),    ensure_ascii=False, indent=2),
                'resp_status': e.get('response', {}).get('status'),
                'resp_body':   _json.dumps(e.get('response', {}).get('body'),   ensure_ascii=False, indent=2),
            })
        return render(request, 'admin/shipping/ups_api_log.html', {
            **self.admin_site.each_context(request),
            'carrier':     carrier,
            'entries':     entries,
            'log_file':    LOG_FILE,
            'max_entries': max_entries,
            'log_data':    raw_entries,   # Python list → json_script in template
            'title':       f'UPS API Лог — {carrier.name}',
        })

    def ups_log_clear_view(self, request, pk):
        """POST — очистити лог-файл UPS API."""
        from .ups_logger import LOG_FILE
        import os as _os
        carrier = get_object_or_404(Carrier, pk=pk)
        if request.method == 'POST':
            try:
                if _os.path.exists(LOG_FILE):
                    with open(LOG_FILE, 'w', encoding='utf-8') as f:
                        f.write('[]')
                messages.success(request, '🗑️ UPS API лог очищено')
            except OSError as e:
                messages.error(request, f'❌ Не вдалося очистити лог: {e}')
        return redirect(reverse('admin:carrier_ups_log', args=[pk]))

    def ups_log_download_view(self, request, pk):
        """GET — завантажити лог-файл UPS API як JSON."""
        import json as _json
        from .ups_logger import get_log
        from django.http import HttpResponse
        from datetime import date as _date
        carrier = get_object_or_404(Carrier, pk=pk)
        data = get_log()
        filename = f'ups_api_log_{_date.today().isoformat()}.json'
        response = HttpResponse(
            _json.dumps(data, ensure_ascii=False, indent=2),
            content_type='application/json; charset=utf-8',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    # ── Generic API log (DHL / FedEx / Jumingo) ───────────────────────────────

    _CARRIER_SERVICE_MAP = {
        'dhl':     'dhl',
        'fedex':   'fedex',
        'jumingo': 'jumingo',
    }

    def carrier_api_log_view(self, request, pk):
        """GET/POST — перегляд та налаштування API логу для DHL/FedEx/Jumingo."""
        import json as _json
        from tabele.api_logger import get_log, clear_log
        from .models import ShippingSettings

        carrier = get_object_or_404(Carrier, pk=pk)
        service = self._CARRIER_SERVICE_MAP.get(carrier.carrier_type, carrier.carrier_type)

        if request.method == 'POST':
            try:
                val = int(request.POST.get('max_entries', 20))
                val = max(1, min(val, 500))
                s = ShippingSettings.get()
                s.api_log_max_entries = val
                s.save(update_fields=['api_log_max_entries'])
                messages.success(request, f'✅ Ліміт логу збережено: {val} записів')
            except (ValueError, TypeError):
                messages.error(request, '❌ Невірне значення ліміту')
            except Exception as e:
                messages.error(request, f'❌ Помилка збереження: {e}')
            return redirect(reverse('admin:carrier_api_log', args=[pk]))

        try:
            settings_obj = ShippingSettings.get()
            max_entries = settings_obj.api_log_max_entries
        except Exception:
            max_entries = 20

        raw_entries = get_log(service)
        entries = []
        for e in raw_entries:
            entries.append({
                'ts':          e.get('ts', ''),
                'action':      e.get('action', ''),
                'method':      e.get('method', ''),
                'url':         e.get('url', ''),
                'duration_ms': e.get('duration_ms'),
                'error':       e.get('error'),
                'req_headers': _json.dumps(e.get('request', {}).get('headers') or {}, ensure_ascii=False, indent=2),
                'req_body':    _json.dumps(e.get('request', {}).get('body'),    ensure_ascii=False, indent=2),
                'resp_status': e.get('response', {}).get('status'),
                'resp_body':   _json.dumps(e.get('response', {}).get('body'),   ensure_ascii=False, indent=2),
            })
        return render(request, 'admin/shipping/api_log.html', {
            **self.admin_site.each_context(request),
            'carrier':     carrier,
            'service':     service,
            'entries':     entries,
            'max_entries': max_entries,
            'log_data':    raw_entries,
            'title':       f'{carrier.get_carrier_type_display()} API Лог — {carrier.name}',
        })

    def carrier_api_log_clear_view(self, request, pk):
        """POST — очистити API лог для DHL/FedEx/Jumingo."""
        from tabele.api_logger import clear_log
        carrier = get_object_or_404(Carrier, pk=pk)
        service = self._CARRIER_SERVICE_MAP.get(carrier.carrier_type, carrier.carrier_type)
        if request.method == 'POST':
            try:
                clear_log(service)
                messages.success(request, f'🗑️ {carrier.get_carrier_type_display()} API лог очищено')
            except Exception as e:
                messages.error(request, f'❌ Не вдалося очистити лог: {e}')
        return redirect(reverse('admin:carrier_api_log', args=[pk]))

    def carrier_api_log_download_view(self, request, pk):
        """GET — завантажити API лог як JSON."""
        import json as _json
        from tabele.api_logger import get_log
        from django.http import HttpResponse
        from datetime import date as _date
        carrier = get_object_or_404(Carrier, pk=pk)
        service = self._CARRIER_SERVICE_MAP.get(carrier.carrier_type, carrier.carrier_type)
        data = get_log(service)
        filename = f'{service}_api_log_{_date.today().isoformat()}.json'
        response = HttpResponse(
            _json.dumps(data, ensure_ascii=False, indent=2),
            content_type='application/json; charset=utf-8',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    def ups_billing_view(self, request, pk):
        """
        GET  — показує форму імпорту UPS рахунків (API або CSV).
        POST action=api  — завантажує з UPS Invoice Management API.
        POST action=csv  — парсить завантажений CSV-файл.
        POST action=import — підтверджує dry_run preview та записує в БД.
        """
        import json as _json
        from django.utils.dateformat import format as _fmt
        from shipping.services.ups_billing import (
            parse_ups_csv, fetch_from_api, import_billing_records,
        )
        from shipping.ups_client import UPSError
        from datetime import date as _date, timedelta as _td

        carrier = get_object_or_404(Carrier, pk=pk)
        context = {
            'carrier': carrier,
            'title': f'UPS Billing — {carrier.name}',
            'opts': self.model._meta,
            'back_url': reverse('admin:shipping_carrier_change', args=[pk]),
        }

        if request.method == 'POST':
            action = request.POST.get('action', '')

            # ── CSV-імпорт ────────────────────────────────────────────────────
            if action == 'csv':
                f = request.FILES.get('csv_file')
                if not f:
                    context['error'] = 'Файл не вибрано.'
                else:
                    try:
                        records = parse_ups_csv(f)
                        if not records:
                            context['error'] = 'CSV не містить розпізнаних даних. Перевірте формат файлу.'
                        else:
                            result = import_billing_records(records, dry_run=True)
                            context.update({
                                'preview':      result['preview'],
                                'would_create': result['created'],
                                'would_skip':   result['skipped'],
                                'records_json': _json.dumps(records, default=str),
                                'mode':         'csv',
                            })
                    except Exception as e:
                        context['error'] = f'Помилка парсингу: {e}'

            # ── API-імпорт ────────────────────────────────────────────────────
            elif action == 'api':
                start = request.POST.get('start_date', '')
                end   = request.POST.get('end_date', '')
                if not start or not end:
                    context['error'] = 'Вкажіть дати початку і кінця.'
                else:
                    try:
                        records = fetch_from_api(carrier, start, end)
                        if not records:
                            context['info'] = 'UPS API не повернув рахунків за вказаний період.'
                        else:
                            result = import_billing_records(records, dry_run=True)
                            context.update({
                                'preview':      result['preview'],
                                'would_create': result['created'],
                                'would_skip':   result['skipped'],
                                'records_json': _json.dumps(records, default=str),
                                'mode':         'api',
                                'start_date':   start,
                                'end_date':     end,
                            })
                    except UPSError as e:
                        context['error'] = f'UPS API помилка: {e}'
                    except Exception as e:
                        context['error'] = f'Помилка: {e}'

            # ── Підтвердження імпорту ─────────────────────────────────────────
            elif action == 'import':
                raw = request.POST.get('records_json', '[]')
                try:
                    records = _json.loads(raw)
                    # Відновлюємо date-об'єкти
                    from datetime import date as _date2
                    from decimal import Decimal as D
                    for r in records:
                        if isinstance(r.get('invoice_date'), str):
                            r['invoice_date'] = _date2.fromisoformat(r['invoice_date'])
                        if isinstance(r.get('amount'), str):
                            r['amount'] = D(r['amount'])
                    result = import_billing_records(records, dry_run=False)
                    if result['errors']:
                        messages.error(request, f"❌ Помилки: {'; '.join(result['errors'][:3])}")
                    else:
                        messages.success(
                            request,
                            f"✅ Імпортовано {result['created']} рахунків UPS, "
                            f"пропущено {result['skipped']} дублікатів."
                        )
                    return redirect(reverse('admin:shipping_carrier_ups_billing', args=[pk]))
                except Exception as e:
                    context['error'] = f'Помилка імпорту: {e}'

        # Дефолтні дати для форми (поточний місяць)
        today = _date.today()
        context.setdefault('start_date', today.replace(day=1).isoformat())
        context.setdefault('end_date', today.isoformat())

        return render(request, 'admin/shipping/ups_billing.html', context)


# ── ShipmentPackage Inline ────────────────────────────────────────────────────

class ShipmentPackageInline(admin.TabularInline):
    model               = ShipmentPackage
    extra               = 0
    min_num             = 0
    can_delete          = True
    verbose_name        = "Коробка"
    verbose_name_plural = "📦 Коробки (multi-package)"
    fields              = ("weight_kg", "length_cm", "width_cm", "height_cm", "quantity")


# ── TrackingAttemptLog Inline (for Shipment change page) ─────────────────────

class TrackingAttemptLogInline(admin.TabularInline):
    model = TrackingAttemptLog
    extra = 0
    can_delete = False
    max_num = 0
    verbose_name = "Спроба трекінгу"
    verbose_name_plural = "📋 Лог трекінгу"
    fields = ("created_at", "tracker", "success_icon", "status_found",
              "error_short", "duration_ms")
    readonly_fields = ("created_at", "tracker", "success_icon", "status_found",
                       "error_short", "duration_ms")

    def get_queryset(self, request):
        return super().get_queryset(request).order_by("-created_at")[:20]

    def success_icon(self, obj):
        return "✅" if obj.success else "❌"
    success_icon.short_description = "OK"

    def error_short(self, obj):
        if not obj.error:
            return ""
        return obj.error[:80] + ("…" if len(obj.error) > 80 else "")
    error_short.short_description = _("Помилка")


# ── Shipment Admin ────────────────────────────────────────────────────────────

class ShipmentForm(forms.ModelForm):
    def clean(self):
        cd = super().clean()
        billing = cd.get('ups_billing', 'shipper')
        if billing in ('receiver', 'third_party') and not cd.get('ups_billing_account', '').strip():
            self.add_error(
                'ups_billing_account',
                'UPS API вимагає номер акаунту для BillReceiver / BillThirdParty.',
            )
        if 'export_mrn' in cd:
            from .services import mrn as _mrn
            value = _mrn.normalize(cd.get('export_mrn'))
            carrier = cd.get('carrier')
            country = cd.get('sender_country') or (carrier.sender_country if carrier else '')
            error = _mrn.problem(value, country)
            if error:
                self.add_error('export_mrn', error)
            cd['export_mrn'] = value
        return cd


@admin.register(Shipment)
class ShipmentAdmin(AuditableMixin, admin.ModelAdmin):
    form    = ShipmentForm
    inlines = [ShipmentPackageInline, TrackingAttemptLogInline]
    list_display  = (
        "id_badge", "order_link", "carrier_badge", "status_col",
        "recipient_col", "recipient_country_flag", "weight_kg",
        "price_col", "tracking_badge", "label_badge", "created_at_fmt",
    )
    list_filter   = ("direction", "status", "carrier", "carrier__carrier_type", "recipient_country")
    search_fields = ("order__order_number", "recipient_name", "tracking_number",
                     "carrier_shipment_id", "sender_company", "purchase_order__code")
    readonly_fields = (
        "carrier_shipment_id", "tracking_number", "label_url", "customs_url",
        "carrier_price", "carrier_currency", "carrier_service",
        "selected_tariff_id", "jumingo_order_number",
        "raw_request", "raw_response", "error_message",
        "submitted_at", "created_at",
        "order_detail_panel", "action_buttons",
        "customs_articles_panel",
        "ups_document_id",  # заповнюється автоматично при завантаженні
    )
    ordering = ["-created_at"]

    fieldsets = (
        ("📦 Замовлення", {
            "fields": ("order", "carrier", "status", "order_detail_panel", "action_buttons")
        }),
        ("📬 Отримувач", {
            "fields": (
                ("sender_country", "recipient_country"),
                ("recipient_company", "recipient_name"),
                "recipient_street",
                ("recipient_city", "recipient_zip", "recipient_state"),
                ("recipient_phone", "recipient_email"),
            ),
            "description": "<b>Компанія</b> — юридична назва (DRONISOS). "
                           "<b>Контактна особа</b> — ім'я людини (FABIEN SANTOS).",
        }),
        ("📐 Параметри посилки", {
            "fields": (
                "weight_kg",
                ("length_cm", "width_cm", "height_cm"),
                "description",
                "export_reason",
                ("declared_value", "declared_currency"),
                "insurance_type",
                "reference",
            )
        }),
        ("💳 UPS: платник доставки", {
            "fields": (
                "ups_billing",
                ("ups_billing_account", "ups_billing_postal", "ups_billing_country"),
                "ups_duties_billing",
                ("ups_duties_account", "ups_duties_postal", "ups_duties_country"),
                "ups_payer_addresses",
            ),
            "classes": ("collapse",),
            "description": (
                "За замовчуванням — відправник (BillShipper). "
                "Для BillReceiver / BillThirdParty вкажіть номер UPS-акаунту, "
                "поштовий індекс та країну платника."
            ),
        }),
        ("📄 Власний інвойс (Paperless)", {
            "fields": (
                "use_custom_invoice",
                "custom_invoice_pdf",
                "ups_document_id",
            ),
            "classes": ("collapse",),
            "description": (
                "Зазвичай задається на сторінці підтвердження UPS (картка «🛃 Митна декларація»). "
                "PDF завантажується в UPS Paperless при бронюванні замість інвойсу UPS."
            ),
        }),
        ("🚚 Результат від перевізника", {
            "fields": (
                "carrier_shipment_id", "tracking_number",
                "label_url", "carrier_service",
                ("carrier_price", "carrier_currency"),
                ("selected_tariff_id", "jumingo_order_number"),
                "error_message",
            )
        }),
        ("🛃 Митна декларація", {
            "fields": ("export_mrn", "customs_articles_panel"),
            "classes": ("collapse",),
            "description": "Артикули що передаються до Jumingo для позаєвропейських відправлень. "
                           "MRN з Ausfuhrbegleitdokument UPS приймає лише під час оформлення.",
        }),
        ("📋 Технічні деталі", {
            "fields": ("raw_request", "raw_response", "submitted_at", "created_at"),
            "classes": ("collapse",),
        }),
    )

    change_list_template = "admin/shipping/shipment_changelist.html"

    def changelist_view(self, request, extra_context=None):
        self._crm_cache = {}   # reset per-request CRM customer cache
        extra_context = extra_context or {}
        from django.db.models import Count
        # 📤 Від нас / 📥 До нас — перемикач над списком; лічильники статусів — у вибраному напрямку
        direction = request.GET.get('direction__exact', '')
        if direction not in (Shipment.OUT, Shipment.IN):
            direction = ''
        by_dir = dict(Shipment.objects.values_list('direction').annotate(n=Count('id')).values_list('direction', 'n'))
        extra_context['sv_dir'] = direction
        extra_context['sv_dir_items'] = [{'val': v, 'label': l, 'count': by_dir.get(v, 0)} for v, l in Shipment.DIRECTIONS]
        base = Shipment.objects.filter(direction=direction) if direction else Shipment.objects.all()
        counts = dict(
            base.values_list('status')
                .annotate(n=Count('id'))
                .values_list('status', 'n')
        )
        total = sum(counts.values())
        _status_meta = [
            ('draft',       '✏️ Чернетка',               '#9198a1'),
            ('submitted',   '📤 Передано перевізнику',    '#58a6ff'),
            ('label_ready', '🏷️ Етикетка готова',         '#a78bfa'),
            ('in_transit',  '🚚 В дорозі',                '#FFB300'),
            ('delivered',   '✅ Доставлено',              '#3fb950'),
            ('error',       '❌ Помилка',                 '#f85149'),
            ('cancelled',   '🚫 Скасовано',               '#607d8b'),
        ]
        extra_context['sv_status_items'] = [
            {'val': v, 'label': l, 'color': c, 'count': counts.get(v, 0)}
            for v, l, c in _status_meta
        ]
        extra_context['sv_status_total']  = total
        extra_context['sv_status_filter'] = request.GET.get('status__exact', '')
        return super().changelist_view(request, extra_context=extra_context)

    def _build_addr_book_json(self, request=None):
        """Build address book JSON: AddressBook entries + CRM customers, grouped by country.
        AddressBook: shared (owner=null) + personal of current user.
        CRM: all customers with any address field set (no status filter)."""
        import json as _j
        from django.db.models import Q
        from collections import defaultdict as _dd

        entries = []

        # AddressBook entries — shared + own
        ab_qs = AddressBook.objects.order_by('-use_count', 'name')
        if request and request.user.is_authenticated:
            ab_qs = ab_qs.filter(Q(owner__isnull=True) | Q(owner=request.user))
        else:
            ab_qs = ab_qs.filter(owner__isnull=True)

        for ab in ab_qs.values(
            'pk', 'name', 'company', 'email', 'phone',
            'addr_street', 'addr_city', 'addr_zip', 'addr_state', 'addr_country',
            'category', 'is_sender', 'owner_id',
        ):
            entries.append({
                'pk':       ab['pk'],
                'name':     ab['name'],
                'company':  ab['company'],
                'email':    ab['email'],
                'phone':    ab['phone'],
                'street':   ab['addr_street'],
                'city':     ab['addr_city'],
                'zip':      ab['addr_zip'],
                'state':    ab['addr_state'],
                'country':  ab['addr_country'] or 'XX',
                'cat':      ab['category'],
                'src':      'ab',
                'personal': ab['owner_id'] is not None,
                'is_sender': ab['is_sender'],
            })

        # CRM customers — all with at least a city or street (no status filter)
        ab_emails = {e['email'].lower() for e in entries if e['email']}
        try:
            from crm.models import Customer as _Cust
            for c in (_Cust.objects
                      .exclude(addr_city='', addr_street='')
                      .order_by('country', 'name')
                      .values('name', 'company', 'email', 'phone',
                              'addr_street', 'addr_city', 'addr_zip', 'addr_state', 'country')):
                if c['email'] and c['email'].lower() in ab_emails:
                    continue
                entries.append({
                    'pk':       None,
                    'name':     c['name'],
                    'company':  c['company'],
                    'email':    c['email'],
                    'phone':    c['phone'],
                    'street':   c['addr_street'],
                    'city':     c['addr_city'],
                    'zip':      c['addr_zip'],
                    'state':    c['addr_state'],
                    'country':  c['country'] or 'XX',
                    'cat':      'client',
                    'src':      'crm',
                    'personal': False,
                    'is_sender': False,
                })
        except Exception:
            pass

        # Group by country
        groups = _dd(list)
        for e in entries:
            groups[e['country']].append(e)
        return _j.dumps(dict(groups), ensure_ascii=False)

    def save_to_addr_book_view(self, request):
        """AJAX: save current sender/recipient fields as new AddressBook entry."""
        if request.method != 'POST':
            return JsonResponse({'ok': False}, status=405)
        import json as _j
        try:
            data = _j.loads(request.body)
        except Exception:
            return JsonResponse({'ok': False, 'error': 'Invalid JSON'}, status=400)
        name = (data.get('name') or '').strip()
        if not name:
            return JsonResponse({'ok': False, 'error': "Ім'я обов'язкове"})
        personal = bool(data.get('personal', False))
        cat = (data.get('cat') or 'client')
        obj = AddressBook.objects.create(
            name=name,
            company=(data.get('company') or '').strip(),
            email=(data.get('email') or '').strip(),
            phone=(data.get('phone') or '').strip(),
            addr_street=(data.get('street') or '').strip(),
            addr_city=(data.get('city') or '').strip(),
            addr_zip=(data.get('zip') or '').strip(),
            addr_state=(data.get('state') or '').strip(),
            addr_country=(data.get('country') or '').strip().upper()[:2],
            category=cat,
            is_sender=(cat == 'sender'),
            owner=request.user if personal else None,
        )
        return JsonResponse({'ok': True, 'pk': obj.pk, 'label': str(obj)})

    def add_tracking_view(self, request):
        """Minimal form to add a tracking number for a shipment created outside the system."""
        from sales.models import SalesOrder
        import decimal as _dec
        if request.method == "POST":
            carrier_id        = request.POST.get("carrier") or None
            order_id          = request.POST.get("order") or None
            tracking          = request.POST.get("tracking_number", "").strip()
            reference         = request.POST.get("reference", "").strip()
            recipient_name    = request.POST.get("recipient_name", "").strip()
            recipient_country = request.POST.get("recipient_country", "").strip().upper()[:2]
            sender_country    = request.POST.get("sender_country", "").strip().upper()[:2]
            label_url         = request.POST.get("label_url", "").strip()
            price_raw         = request.POST.get("carrier_price", "").strip().replace(",", ".")
            currency          = request.POST.get("carrier_currency", "EUR").strip().upper() or "EUR"
            notes             = request.POST.get("notes", "").strip()
            if not tracking:
                messages.error(request, "Номер трекінгу обов'язковий.")
                return redirect(reverse("admin:shipping_shipment_add_tracking"))
            from .services import incoming
            if request.POST.get("direction") == Shipment.IN:
                # 📥 До нас: посилка постачальника — лише трекінг, прив'язка до закупівлі
                from inventory.models import PurchaseOrder
                po = PurchaseOrder.objects.filter(pk=request.POST.get("purchase_order") or 0).first()
                try:
                    carrier = incoming.carrier_for(tracking, carrier_id or "")
                    s = incoming.create(tracking, carrier=carrier, purchase_order=po,
                                        sender_company=request.POST.get("sender_company", ""),
                                        sender_country=sender_country, notes=notes, reference=reference)
                except incoming.Duplicate as e:
                    messages.warning(request, f"Посилка з трек-номером {tracking} вже є — #{e.shipment.pk}.")
                    return redirect(reverse("admin:shipping_shipment_detail", args=[e.shipment.pk]))
                except incoming.NoCarrier as e:
                    messages.error(request, str(e))
                    return redirect(reverse("admin:shipping_shipment_add_tracking"))
                messages.success(request, f"📥 Вхідну посилку #{s.pk} ({tracking}) додано — статус оновлюватиметься "
                                          f"сам.")
                return redirect(reverse("admin:shipping_shipment_detail", args=[s.pk]))
            carrier = None
            if carrier_id:
                try:
                    carrier = Carrier.objects.get(pk=carrier_id)
                except Carrier.DoesNotExist:
                    pass
            if carrier is None:        # перевізник обов'язковий — за номером (1Z… → UPS), інакше за замовчуванням
                try:
                    carrier = incoming.carrier_for(tracking)
                except incoming.NoCarrier as e:
                    messages.error(request, str(e))
                    return redirect(reverse("admin:shipping_shipment_add_tracking"))
            order = None
            if order_id:
                try:
                    order = SalesOrder.objects.get(pk=order_id)
                except SalesOrder.DoesNotExist:
                    pass
            carrier_price = None
            try:
                carrier_price = _dec.Decimal(price_raw) if price_raw else None
            except _dec.InvalidOperation:
                pass
            shipment = Shipment.objects.create(
                carrier=carrier,
                order=order,
                tracking_number=tracking,
                reference=reference,
                recipient_name=recipient_name,
                recipient_country=recipient_country,
                sender_country=sender_country,
                label_url=label_url or "",
                carrier_price=carrier_price,
                carrier_currency=currency,
                notes=notes,
                status=Shipment.Status.IN_TRANSIT,
                submitted_at=timezone.now(),
            )
            messages.success(request, f"✅ Відправлення #{shipment.pk} з трекінгом {tracking} додано.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        from sales.models import SalesOrder
        carriers = Carrier.objects.filter(is_active=True).order_by("-is_default", "name")
        orders   = SalesOrder.objects.order_by("-order_date").values("pk", "order_number", "client")[:300]
        from .services.incoming import open_orders
        return render(request, "admin/shipping/add_tracking.html", {
            **self.admin_site.each_context(request),
            "title": "Додати трекінг",
            "carriers": carriers,
            "orders": orders,
            "purchase_orders": open_orders(),
            "po_selected": request.GET.get("po", ""),
            "direction": Shipment.IN if request.GET.get("direction") == Shipment.IN else Shipment.OUT,
            "cancel_url": reverse("admin:shipping_shipment_changelist"),
        })

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "compare-rates/",
                self.admin_site.admin_view(self.compare_rates_view),
                name="shipping_compare_rates",
            ),
            path(
                "create/",
                self.admin_site.admin_view(self.quick_create_view),
                name="shipping_shipment_quick_create",
            ),
            path(
                "create/blank/",
                self.admin_site.admin_view(self.create_blank_view),
                name="shipping_shipment_create_blank",
            ),
            path(
                "parse-address/",
                self.admin_site.admin_view(self.parse_address_view),
                name="shipping_shipment_parse_address",
            ),
            path(
                "create/<int:order_id>/",
                self.admin_site.admin_view(self.create_from_order_view),
                name="shipping_shipment_create",
            ),
            path(
                "today/",
                self.admin_site.admin_view(self.ship_today_view),
                name="shipping_shipment_ship_today",
            ),
            path(
                "ship-wishes/<int:order_id>/",
                self.admin_site.admin_view(self.ship_wishes_view),
                name="shipping_shipment_ship_wishes",
            ),
            path(
                "<int:shipment_id>/submit/",
                self.admin_site.admin_view(self.submit_view),
                name="shipping_shipment_submit",
            ),
            path(
                "<int:shipment_id>/rates/",
                self.admin_site.admin_view(self.rates_view),
                name="shipping_shipment_rates",
            ),
            path(
                "<int:shipment_id>/track/",
                self.admin_site.admin_view(self.track_view),
                name="shipping_shipment_track",
            ),
            path(
                "<int:shipment_id>/select-tariff/",
                self.admin_site.admin_view(self.select_tariff_view),
                name="shipping_shipment_select_tariff",
            ),
            path(
                "<int:shipment_id>/book/",
                self.admin_site.admin_view(self.book_view),
                name="shipping_shipment_book",
            ),
            path(
                "<int:shipment_id>/dhl-rates/",
                self.admin_site.admin_view(self.dhl_rates_view),
                name="shipping_shipment_dhl_rates",
            ),
            path(
                "<int:shipment_id>/notify-customer/",
                self.admin_site.admin_view(self.notify_customer_view),
                name="shipping_shipment_notify_customer",
            ),
            path(
                "<int:shipment_id>/dhl-track/",
                self.admin_site.admin_view(self.dhl_track_view),
                name="shipping_shipment_dhl_track",
            ),
            path(
                "<int:shipment_id>/dhl-confirm/",
                self.admin_site.admin_view(self.dhl_confirm_view),
                name="shipping_shipment_dhl_confirm",
            ),
            path(
                "<int:shipment_id>/dhl-book/",
                self.admin_site.admin_view(self.dhl_book_view),
                name="shipping_shipment_dhl_book",
            ),
            path(
                "<int:shipment_id>/edit-draft/",
                self.admin_site.admin_view(self.edit_draft_view),
                name="shipping_shipment_edit_draft",
            ),
            path(
                "<int:shipment_id>/detail/",
                self.admin_site.admin_view(self.shipment_detail_view),
                name="shipping_shipment_detail",
            ),
            path(
                "<int:shipment_id>/parcel/",
                self.admin_site.admin_view(self.parcel_view),
                name="shipping_shipment_parcel",
            ),
            path(
                "<int:shipment_id>/label-a4/",
                self.admin_site.admin_view(self.label_a4_view),
                name="shipping_shipment_label_a4",
            ),
            path(
                "<int:shipment_id>/print-all/",
                self.admin_site.admin_view(self.print_all_view),
                name="shipping_shipment_print_all",
            ),
            path(
                "<int:shipment_id>/packing-list/",
                self.admin_site.admin_view(self.packing_list_print_view),
                name="shipping_shipment_packing_list",
            ),
            path(
                "<int:shipment_id>/shop-confirm/",
                self.admin_site.admin_view(self.shop_confirm_view),
                name="shipping_shipment_shop_confirm",
            ),
            path(
                "<int:shipment_id>/shop-confirm/dismiss/",
                self.admin_site.admin_view(self.shop_confirm_dismiss_view),
                name="shipping_shipment_shop_confirm_dismiss",
            ),
            path(
                "<int:shipment_id>/set-status/",
                self.admin_site.admin_view(self.set_status_view),
                name="shipping_shipment_set_status",
            ),
            path(
                "<int:shipment_id>/sync-order/",
                self.admin_site.admin_view(self.sync_order_view),
                name="shipping_shipment_sync_order",
            ),
            path(
                "dhl-track-lookup/",
                self.admin_site.admin_view(self.dhl_track_lookup_view),
                name="shipping_dhl_track_lookup",
            ),
            path(
                "ups-track-lookup/",
                self.admin_site.admin_view(self.ups_track_lookup_view),
                name="shipping_ups_track_lookup",
            ),
            path(
                "fedex-track-lookup/",
                self.admin_site.admin_view(self.fedex_track_lookup_view),
                name="shipping_fedex_track_lookup",
            ),
            path(
                "<int:shipment_id>/dhl-cancel/",
                self.admin_site.admin_view(self.dhl_cancel_view),
                name="shipping_shipment_dhl_cancel",
            ),
            path(
                "<int:shipment_id>/jumingo-cancel/",
                self.admin_site.admin_view(self.jumingo_cancel_view),
                name="shipping_shipment_jumingo_cancel",
            ),
            path(
                "<int:shipment_id>/jumingo-confirm/",
                self.admin_site.admin_view(self.jumingo_confirm_view),
                name="shipping_shipment_jumingo_confirm",
            ),
            path(
                "<int:shipment_id>/set-tracking/",
                self.admin_site.admin_view(self.set_tracking_view),
                name="shipping_shipment_set_tracking",
            ),
            path(
                "<int:shipment_id>/set-jumingo-id/",
                self.admin_site.admin_view(self.set_jumingo_id_view),
                name="shipping_shipment_set_jumingo_id",
            ),
            path(
                "<int:shipment_id>/handover/",
                self.admin_site.admin_view(self.handover_view),
                name="shipping_shipment_handover",
            ),
            path(
                "<int:shipment_id>/jumingo-sync/",
                self.admin_site.admin_view(self.jumingo_sync_view),
                name="shipping_shipment_jumingo_sync",
            ),
            path(
                "<int:shipment_id>/jumingo-doc/<str:doc_type>/<str:filename>",
                self.admin_site.admin_view(self.jumingo_document_view),
                name="shipping_shipment_jumingo_doc",
            ),
            path(
                "<int:shipment_id>/clone/",
                self.admin_site.admin_view(self.clone_view),
                name="shipping_shipment_clone",
            ),
            path(
                "order-tracking/",
                self.admin_site.admin_view(self.order_tracking_view),
                name="shipping_order_tracking",
            ),
            path(
                "order-tracking/refresh/<int:order_id>/",
                self.admin_site.admin_view(self.refresh_order_tracking_view),
                name="shipping_order_tracking_refresh",
            ),
            # UPS
            path(
                "<int:shipment_id>/ups-rates/",
                self.admin_site.admin_view(self.ups_rates_view),
                name="shipping_shipment_ups_rates",
            ),
            path(
                "<int:shipment_id>/ups-book/",
                self.admin_site.admin_view(self.ups_book_view),
                name="shipping_shipment_ups_book",
            ),
            path(
                "<int:shipment_id>/ups-confirm/",
                self.admin_site.admin_view(self.ups_confirm_view),
                name="shipping_shipment_ups_confirm",
            ),
            path(
                "<int:shipment_id>/ups-dry-run/",
                self.admin_site.admin_view(self.ups_dry_run_view),
                name="shipping_shipment_ups_dry_run",
            ),
            path(
                "<int:shipment_id>/ups-track/",
                self.admin_site.admin_view(self.ups_track_view),
                name="shipping_shipment_ups_track",
            ),
            path(
                "<int:shipment_id>/ups-void/",
                self.admin_site.admin_view(self.ups_void_view),
                name="shipping_shipment_ups_void",
            ),
            path(
                "repair-tracking/",
                self.admin_site.admin_view(self.repair_tracking_view),
                name="shipping_shipment_repair_tracking",
            ),
            path(
                "<int:shipment_id>/ups-abd/",
                self.admin_site.admin_view(self.ups_abd_view),
                name="shipping_shipment_ups_abd",
            ),
            path(
                "<int:shipment_id>/ups-abd/preview/",
                self.admin_site.admin_view(self.ups_abd_preview_view),
                name="shipping_shipment_ups_abd_preview",
            ),
            path(
                "<int:shipment_id>/ups-pickup/",
                self.admin_site.admin_view(self.ups_pickup_standalone_view),
                name="shipping_shipment_ups_pickup",
            ),
            path(
                "<int:shipment_id>/ups-cancel-pickup/",
                self.admin_site.admin_view(self.ups_cancel_pickup_view),
                name="shipping_shipment_ups_cancel_pickup",
            ),
            path(
                "<int:shipment_id>/dhl-dry-run/",
                self.admin_site.admin_view(self.dhl_dry_run_view),
                name="shipping_shipment_dhl_dry_run",
            ),
            path(
                "<int:shipment_id>/fedex-dry-run/",
                self.admin_site.admin_view(self.fedex_dry_run_view),
                name="shipping_shipment_fedex_dry_run",
            ),
            path(
                "<int:shipment_id>/fedex-confirm/",
                self.admin_site.admin_view(self.fedex_confirm_view),
                name="shipping_shipment_fedex_confirm",
            ),
            path(
                "<int:shipment_id>/fedex-book/",
                self.admin_site.admin_view(self.fedex_book_view),
                name="shipping_shipment_fedex_book",
            ),
            path(
                "<int:shipment_id>/save-packaging/",
                self.admin_site.admin_view(self.save_packaging_view),
                name="shipping_shipment_save_packaging",
            ),
            path(
                "<int:shipment_id>/save-labels-to-docs/",
                self.admin_site.admin_view(self.save_labels_to_docs_view),
                name="shipping_shipment_save_labels_to_docs",
            ),
            path(
                "add-tracking/",
                self.admin_site.admin_view(self.add_tracking_view),
                name="shipping_shipment_add_tracking",
            ),
            path(
                "save-to-addr-book/",
                self.admin_site.admin_view(self.save_to_addr_book_view),
                name="shipping_shipment_save_to_addr_book",
            ),
            path(
                "<int:shipment_id>/create-order/",
                self.admin_site.admin_view(self.create_order_from_shipment_view),
                name="shipping_shipment_create_order",
            ),
        ]
        return custom + urls

    def change_view(self, request, object_id, form_url='', extra_context=None):
        """Route shipment change requests to custom views based on status."""
        if request.method == 'GET':
            try:
                shipment = Shipment.objects.get(pk=object_id)
                if shipment.status in (Shipment.Status.DRAFT, Shipment.Status.ERROR):
                    return redirect(
                        reverse("admin:shipping_shipment_edit_draft", args=[shipment.pk])
                    )
                return redirect(
                    reverse("admin:shipping_shipment_detail", args=[shipment.pk])
                )
            except Shipment.DoesNotExist:
                pass
        return super().change_view(request, object_id, form_url, extra_context)

    # ── Форма створення ───────────────────────────────────────────────────────

    def quick_create_view(self, request):
        """Search for an order by number and redirect to create_from_order_view."""
        from sales.models import SalesOrder
        q = (request.GET.get('q') or '').strip()
        matches = []
        error = None
        if q:
            matches = list(
                SalesOrder.objects
                .filter(order_number__icontains=q)
                .order_by('-order_date')[:20]
            )
            if len(matches) == 1:
                return redirect(
                    reverse('admin:shipping_shipment_create', args=[matches[0].pk])
                )
            if not matches:
                error = f'Замовлення «{q}» не знайдено'
        ctx = {
            **self.admin_site.each_context(request),
            'title': 'Нове відправлення — вибір замовлення',
            'q': q,
            'matches': matches,
            'error': error,
        }
        return render(request, 'admin/shipping/quick_create.html', ctx)

    def create_blank_view(self, request):
        """Show the shipment creation form without a linked order (manual entry)."""
        import json as _json
        from django.db.models import Case, When, IntegerField
        carriers = Carrier.objects.filter(is_active=True).order_by(
            Case(When(carrier_type="jumingo", then=0), default=1, output_field=IntegerField()),
            "-is_default", "name",
        )

        if request.method == "POST":
            return self._handle_create_post(request, order=None, carriers=carriers)

        carriers = list(carriers)
        carriers_sender = {
            str(c.pk): {
                'name':    c.sender_name or c.sender_company or '',
                'company': c.sender_company or '',
                'street':  c.sender_street or '',
                'city':    c.sender_city or '',
                'zip':     c.sender_zip or '',
                'country': c.sender_country or 'DE',
                'phone':   c.sender_phone or '',
                'email':   c.sender_email or '',
            }
            for c in carriers
        }

        addr_book_json = self._build_addr_book_json(request)

        shipment = Shipment()
        if carriers:
            shipment.carrier = carriers[0]

        return render(request, 'admin/shipping/create_shipment.html', {
            **self.admin_site.each_context(request),
            'order':                None,
            'shipment':             shipment,
            'carriers':             carriers,
            'carriers_sender_json': _json.dumps(carriers_sender),
            'packaging_hint':       None,
            'customs_articles':     [],
            'needs_customs':        False,
            'eu_countries_js':      '',
            'default_ca_weight':    None,
            'title':                'Нове відправлення',
            'pkg_rows_json':        '[]',
            'pkg_folds':            self._fold_boxes(),
            'pkg_catalog':          self._catalog_boxes(),
            'pkg_auto':             False,
            'addr_book_json':       addr_book_json,
            'cancel_url':           reverse('admin:shipping_shipment_changelist'),
        })

    def create_from_order_view(self, request, order_id):
        from sales.models import SalesOrder
        from .services.jumingo import build_customs_articles, JumingoService

        order = get_object_or_404(SalesOrder, pk=order_id)

        carrier = (
            Carrier.objects.filter(is_active=True, carrier_type="jumingo").first()
            or Carrier.objects.filter(is_active=True, is_default=True).first()
            or Carrier.objects.filter(is_active=True).first()
        )

        shipment = Shipment(order=order, carrier=carrier)
        shipment.copy_from_order()
        packaging_hint = self._fill_packaging_from_order(shipment)
        if not shipment.description:
            shipment.description = self._build_description_from_order(order)
        # Авто-заповнення задекларованої вартості з рядків замовлення
        if not shipment.declared_value:
            from decimal import Decimal, InvalidOperation
            try:
                total = order.order_total()
                if total:
                    shipment.declared_value    = Decimal(str(total)).quantize(Decimal("0.01"))
                    shipment.declared_currency = (order.currency or "EUR").upper()[:3]
            except (InvalidOperation, TypeError, ValueError):
                pass

        # Попереднє заповнення митної декларації
        sender_country = carrier.sender_country if carrier else "DE"
        default_currency = shipment.declared_currency or order.currency or "EUR"
        customs_articles = build_customs_articles(order, sender_country, default_currency)

        eu_countries = JumingoService._EU_COUNTRIES
        _rcountry = (shipment.recipient_country or '').upper()
        _scountry = (shipment.sender_country or sender_country or '').upper()
        needs_customs = bool(
            (_rcountry and _rcountry not in eu_countries)
            or (_scountry and _scountry not in eu_countries)
        )

        from django.db.models import Case, When, IntegerField
        carriers = Carrier.objects.filter(is_active=True).order_by(
            Case(When(carrier_type="jumingo", then=0), default=1, output_field=IntegerField()),
            "-is_default", "name",
        )

        if request.method == "POST":
            return self._handle_create_post(request, order, carriers)

        parcel_ctx = self._parcel_form_context(order)
        if parcel_ctx and parcel_ctx["partial"] and parcel_ctx["value"] > 0:
            shipment.declared_value = parcel_ctx["value"]

        n_articles = len(customs_articles) or 1
        default_ca_weight = round(float(shipment.weight_kg or 1) / n_articles, 5)

        import json as _json
        pkg_rows = (packaging_hint or {}).get("pkg_rows") or []
        # Авто-активувати multi-package: якщо є кілька типів коробок АБО qty > 1
        pkg_auto = len(pkg_rows) > 1 or (len(pkg_rows) == 1 and pkg_rows[0]["quantity"] > 1)

        carriers_sender = {
            str(c.pk): {
                "name":    c.sender_name or c.sender_company or "",
                "company": c.sender_company or "",
                "street":  c.sender_street or "",
                "city":    c.sender_city or "",
                "zip":     c.sender_zip or "",
                "country": c.sender_country or "DE",
                "phone":   c.sender_phone or "",
                "email":   c.sender_email or "",
            }
            for c in carriers
        } if carriers else {}

        # Адресна книга — останні унікальні отримувачі з попередніх відправлень
        recent_recipients = list(
            Shipment.objects
            .exclude(recipient_name='')
            .order_by('-created_at')
            .values(
                'recipient_name', 'recipient_company',
                'recipient_street', 'recipient_city',
                'recipient_zip', 'recipient_state', 'recipient_country',
                'recipient_phone', 'recipient_email',
            )[:60]
        )
        # Дедублікуємо за іменем + країною (зберігаємо перший/найновіший)
        seen = set()
        unique_recipients = []
        for r in recent_recipients:
            key = (r['recipient_name'].lower(), r['recipient_country'].upper())
            if key not in seen:
                seen.add(key)
                unique_recipients.append(r)
            if len(unique_recipients) >= 20:
                break

        return render(request, "admin/shipping/create_shipment.html", {
            **self.admin_site.each_context(request),
            "order":               order,
            "shipment":            shipment,
            "carriers":            carriers,
            "carriers_sender_json": _json.dumps(carriers_sender),
            "packaging_hint":      packaging_hint,
            "customs_articles":    customs_articles,
            "needs_customs":       needs_customs,
            "eu_countries_js":     ",".join(sorted(eu_countries)),
            "default_ca_weight":   default_ca_weight,
            "title":               f"Нове відправлення — {order.order_number}",
            "pkg_rows_json":       _json.dumps(pkg_rows),
            "pkg_folds":           self._fold_boxes(),
            "pkg_catalog":         self._catalog_boxes(),
            "pkg_auto":            pkg_auto,
            "recent_recipients_json": _json.dumps(unique_recipients),
            "agent_checks":        self._ship_checks(order),
            "agent_wishes":        self._ship_wishes(order, request.user),
            "addr_book_json":      self._build_addr_book_json(request),
            "parcel":              parcel_ctx,
            "weight_check":        self._weight_check(order, request),
        })

    @staticmethod
    def _fold_boxes():
        """Коробки з насічками — кнопки висоти в рядках «Коробки» форми (services.packaging.fold_boxes)."""
        try:
            from .services.packaging import fold_boxes
            return fold_boxes()
        except Exception as e:  # noqa: BLE001 — без підказки форма однаково працює
            logger.warning("fold boxes: %s", e)
            return []

    @staticmethod
    def _catalog_boxes():
        """«📦 Коробка» в рядках «Коробки» форми — вибір з «Пакувальних матеріалів» (services.packaging)."""
        try:
            from .services.packaging import catalog_boxes
            return catalog_boxes()
        except Exception as e:  # noqa: BLE001 — без списку розміри вводяться вручну, як раніше
            logger.warning("catalog boxes: %s", e)
            return []

    @staticmethod
    def _weight_check(order, request):
        """⚖️ Тара + товар для посилки й «🔎 Знайти вагу в даташиті» (shipping/services/weight_check.py)."""
        try:
            from .services import parcels, weight_check
            qty = parcels.default_contents(order) if parcels.has_parcels(order) else None
            data = weight_check.breakdown(order, qty)
        except Exception as e:  # noqa: BLE001 — підказка не обов'язкова
            logger.info("weight check for order %s: %s", getattr(order, "pk", None), e)
            return None
        if data:
            from inventory.admin_weight import SCRIPT
            data["can_change"] = request.user.has_perm("inventory.change_product")
            data["script"] = SCRIPT if data["can_change"] else ""
        return data

    def ship_today_view(self, request):
        """📦 Відправка сьогодні — черга агента відправки (`ship_advice.queue`): що оформити й що завершити."""
        from django.core.exceptions import PermissionDenied
        if not (self.has_view_permission(request) and request.user.has_perm("sales.view_salesorder")):
            raise PermissionDenied
        from .services.ship_advice import queue
        return render(request, "admin/shipping/ship_today.html", {
            **self.admin_site.each_context(request),
            "title": "📦 Відправка сьогодні",
            "opts": self.model._meta,
            "q": queue(request.user),
        })

    def ship_wishes_view(self, request, order_id):
        """📬 Побажання з пошти (`ship_wishes`): GET — що вже відомо, POST — прочитати листи з AI. Лише свої скриньки."""
        from django.http import JsonResponse
        from sales.models import SalesOrder
        if not request.user.has_perm("sales.view_salesorder"):
            return JsonResponse({"ok": False, "error": "Немає доступу до замовлень"}, status=403)
        order = get_object_or_404(SalesOrder, pk=order_id)
        from .services import ship_wishes
        if request.method == "POST":
            result = ship_wishes.read(order, request.user)
            return JsonResponse({"ok": True, "mails": result.get("mails", 0), "stale": False, "result": result})
        return JsonResponse({"ok": True, **ship_wishes.state(order, request.user)})

    def _ship_wishes(self, order, user):
        try:
            from .services import ship_wishes
            return ship_wishes.state(order, user)
        except Exception as e:  # noqa: BLE001 — без пошти сторінка однаково працює
            logger.warning("ship wishes for order %s: %s", order.pk, e)
            return None

    def _ship_checks(self, order):
        """🤖 Агент відправки — що завадить відправити це замовлення (`ship_advice.checks`)."""
        try:
            from .services import ship_advice
            return ship_advice.checks(order)
        except Exception as e:  # noqa: BLE001 — без перевірки сторінка однаково працює
            logger.warning("ship checks for order %s: %s", order.pk, e)
            return []

    def _fill_packaging_from_order(self, shipment):
        from decimal import Decimal

        MIN_WEIGHT_KG = Decimal("0.1")
        order = shipment.order

        # ── Пріоритет 1: OrderPackaging (фактична упаковка вже вказана) ─────────
        ops = list(
            OrderPackaging.objects
            .filter(order=order)
            .select_related('packaging')
            .order_by('created_at')
        )
        if ops and ops[0].packaging:
            op = ops[0]
            raw_g     = op.actual_weight_g or 0
            raw_kg    = Decimal(raw_g) / 1000 if raw_g else Decimal(0)
            clamped   = raw_kg > 0 and raw_kg < MIN_WEIGHT_KG
            weight_kg = max(MIN_WEIGHT_KG, round(raw_kg, 3)) if raw_kg > 0 else MIN_WEIGHT_KG
            shipment.weight_kg = weight_kg
            shipment.length_cm = op.packaging.length_cm
            shipment.width_cm  = op.packaging.width_cm
            shipment.height_cm = op.packaging.height_cm

            # Будуємо список рядків для multi-package
            pkg_rows = []
            for o in ops:
                if not o.packaging:
                    continue
                qty = max(1, o.qty_boxes or 1)
                # Вага на коробку: actual_weight_g / qty_boxes або tare
                if o.actual_weight_g and qty:
                    per_box_kg = max(MIN_WEIGHT_KG,
                                     Decimal(str(round(o.actual_weight_g / qty / 1000, 3))))
                else:
                    tare = Decimal(str(o.packaging.tare_weight_kg or 0))
                    per_box_kg = max(MIN_WEIGHT_KG, tare) if tare > 0 else MIN_WEIGHT_KG
                pkg_rows.append({
                    "weight_kg": float(per_box_kg),
                    "length_cm": float(o.packaging.length_cm),
                    "width_cm":  float(o.packaging.width_cm),
                    "height_cm": float(o.packaging.height_cm),
                    "quantity":  qty,
                })

            total_g = sum(o.actual_weight_g or 0 for o in ops if o.packaging)
            return {
                "box":            op.packaging,
                "total_boxes":    sum(r["quantity"] for r in pkg_rows) or 1,
                "weight_g":       total_g,
                "weight_kg":      weight_kg,
                "missing_weight": total_g == 0,
                "no_packaging":   False,
                "clamped":        clamped,
                "source":         "order_packaging",
                "pkg_rows":       pkg_rows,
            }

        # ── Пріоритет 2: 📜 так само вже відправляли / упаковки товарів ─────────
        from .services.packaging import recommend
        rec = recommend(order)
        if not rec or not (rec.boxes or rec.weight_g > 0):
            return None
        total_g   = int(rec.weight_g.to_integral_value()) if rec.weight_g else 0
        raw_kg    = Decimal(total_g) / 1000
        clamped   = 0 < raw_kg < MIN_WEIGHT_KG
        weight_kg = max(MIN_WEIGHT_KG, round(raw_kg, 3)) if raw_kg > 0 else None
        if weight_kg:
            shipment.weight_kg = weight_kg
        if rec.boxes:
            first = rec.boxes[0]
            shipment.length_cm = first.length_cm
            shipment.width_cm  = first.width_cm
            shipment.height_cm = first.height_cm
        history = rec.shipment
        return {
            "box":            rec.boxes[0].label if rec.boxes else None,
            "total_boxes":    rec.total_boxes or 1,
            "boxes":          [f"{b.label} ×{b.qty}" for b in rec.boxes],
            "weight_g":       total_g,
            "weight_kg":      weight_kg,
            "missing_weight": rec.missing_weight,
            "approx_weight":  rec.approx_weight,
            "no_packaging":   rec.no_packaging,
            "clamped":        clamped,
            "source":         rec.source,
            "history_order":  history.order.order_number if history else "",
            "history_url":    reverse("admin:shipping_shipment_detail", args=[history.pk]) if history else "",
            "pkg_rows":       rec.rows(),
        }

    def _build_description_from_order(self, order):
        from inventory.models import ProductCategory
        slugs = set()
        for line in order.lines.select_related('product').all():
            if line.product and line.product.category:
                slugs.add(line.product.category)
        if not slugs:
            return ""
        cat_map = dict(ProductCategory.objects.filter(slug__in=slugs).values_list('slug', 'name'))
        return ", ".join(cat_map.get(s, s) for s in sorted(slugs))

    def _handle_create_post(self, request, order, carriers):
        from decimal import Decimal, InvalidOperation

        MIN_WEIGHT = Decimal("0.1")

        carrier_id = request.POST.get("carrier")
        carrier = get_object_or_404(Carrier, pk=carrier_id) if carrier_id else None

        # Вага — мінімум 0.1 кг
        try:
            weight_kg = max(MIN_WEIGHT, Decimal(request.POST.get("weight_kg") or 1))
        except (InvalidOperation, TypeError):
            weight_kg = MIN_WEIGHT

        shipment = Shipment(
            order=order,
            carrier=carrier,
            status=Shipment.Status.DRAFT,
            sender_name    = request.POST.get("sender_name", ""),
            sender_company = request.POST.get("sender_company", ""),
            sender_street  = request.POST.get("sender_street", ""),
            sender_city    = request.POST.get("sender_city", ""),
            sender_zip     = request.POST.get("sender_zip", ""),
            sender_country = request.POST.get("sender_country", "").upper()[:2],
            sender_phone   = request.POST.get("sender_phone", ""),
            sender_state   = request.POST.get("sender_state", ""),
            sender_email   = request.POST.get("sender_email", ""),
            recipient_name    = request.POST.get("recipient_name", ""),
            recipient_company = request.POST.get("recipient_company", ""),
            recipient_street  = request.POST.get("recipient_street", ""),
            recipient_city    = request.POST.get("recipient_city", ""),
            recipient_zip     = request.POST.get("recipient_zip", ""),
            recipient_state   = request.POST.get("recipient_state", ""),
            recipient_country = request.POST.get("recipient_country", ""),
            recipient_phone   = request.POST.get("recipient_phone", ""),
            recipient_email   = request.POST.get("recipient_email", ""),
            weight_kg         = weight_kg,
            length_cm         = request.POST.get("length_cm") or None,
            width_cm          = request.POST.get("width_cm") or None,
            height_cm         = request.POST.get("height_cm") or None,
            description       = request.POST.get("description", ""),
            export_reason     = {'commercial':'Commercial','gift':'Gift','sample':'Personal','return':'Return','private':'Personal','claim':'Claim'}.get(request.POST.get("customs_invoice_type","commercial").lower(),'Commercial'),
            declared_value    = request.POST.get("declared_value") or None,
            declared_currency = request.POST.get("declared_currency", "EUR"),
            insurance_type    = request.POST.get("insurance_type", "none"),
            reference         = request.POST.get("reference", order.order_number if order else ''),
            created_by        = request.user,
        )
        # Парсимо митну декларацію з форми
        ca_descs  = request.POST.getlist("ca_desc")
        if ca_descs:
            ca_qtys     = request.POST.getlist("ca_qty")
            ca_hscodes  = request.POST.getlist("ca_hs")
            ca_origins  = request.POST.getlist("ca_origin")
            ca_weights      = request.POST.getlist("ca_weight")
            ca_weight_autos = request.POST.getlist("ca_weight_auto[]")
            ca_values       = request.POST.getlist("ca_value")
            ca_curs         = request.POST.getlist("ca_currency")
            ca_skus         = request.POST.getlist("ca_sku")

            customs_items = []
            for i, desc in enumerate(ca_descs):
                if not desc.strip():
                    continue
                def _get(lst, idx, default=""):
                    return lst[idx] if idx < len(lst) else default
                w_auto = _get(ca_weight_autos, i, "0") == "1"
                item = {
                    "sku":            _get(ca_skus, i, "").strip(),
                    "description":    desc.strip()[:35],
                    "quantity":       max(1, int(float(_get(ca_qtys, i, "1") or 1))),
                    "value":          round(float(_get(ca_values, i, "0") or 0), 2),
                    "currency":       (_get(ca_curs, i, "EUR") or "EUR").upper()[:3],
                    "origin_country": (_get(ca_origins, i, "DE") or "DE").upper()[:2],
                    "customs_number": _get(ca_hscodes, i, "").strip(),
                    "weight_auto":    w_auto,
                }
                if not w_auto:
                    w = _get(ca_weights, i, "")
                    if w:
                        try:
                            item["weight"] = round(float(w), 5)
                        except ValueError:
                            pass
                customs_items.append(item)

            if customs_items:
                shipment.customs_articles = {
                    "type":               request.POST.get("customs_invoice_type", "commercial"),
                    "incoterm":           request.POST.get("ca_incoterm", "DAP"),
                    "customs_line_items": customs_items,
                }

        self._apply_ups_payers_from_post(shipment, request)
        shipment.save()
        self._save_customs_weights_to_products(request, shipment)
        self._save_parcel_from_post(request, shipment)

        # ── Multi-package: зберігаємо ShipmentPackage рядки якщо є ──────────
        pkg_weights = request.POST.getlist("pkg_weight[]")
        if pkg_weights:
            from decimal import Decimal as _D, InvalidOperation as _IE
            pkg_lengths = request.POST.getlist("pkg_length[]")
            pkg_widths  = request.POST.getlist("pkg_width[]")
            pkg_heights = request.POST.getlist("pkg_height[]")
            pkg_qtys    = request.POST.getlist("pkg_qty[]")

            # Парсимо розподіл товарів по коробках (новий формат)
            pkg_items_distribution = {}  # {pkg_idx: {items: [...], weight_per_item: ...}}
            for pkg_idx in range(len(pkg_weights)):
                pkg_items_indices = request.POST.getlist(f"pkg_items_idx_{pkg_idx}")
                items_in_pkg = []
                total_qty_in_pkg = 0

                for item_idx_str in pkg_items_indices:
                    try:
                        item_idx = int(item_idx_str)
                        qty_val = request.POST.get(f"pkg_item_qty_{pkg_idx}_{item_idx}", "0")
                        qty = max(0, int(float(qty_val or 0)))
                        if qty > 0 and item_idx < len(customs_items):
                            item = customs_items[item_idx]
                            items_in_pkg.append({
                                "index": item_idx,
                                "description": item.get("description", ""),
                                "quantity": qty,
                                "customs_number": item.get("customs_number", ""),
                                "origin_country": item.get("origin_country", ""),
                                "value": item.get("value", 0),
                                "currency": item.get("currency", "EUR"),
                            })
                            total_qty_in_pkg += qty
                    except (ValueError, IndexError):
                        pass

                # Розрахувати вагу на товар для цієї коробки
                pkg_weight_kg = _D(str(pkg_weights[pkg_idx]).strip()) if pkg_idx < len(pkg_weights) else _D("1")
                weight_per_item = float(pkg_weight_kg) / total_qty_in_pkg if total_qty_in_pkg > 0 else 0

                if items_in_pkg:
                    pkg_items_distribution[pkg_idx] = {
                        "items": items_in_pkg,
                        "weight_per_item": round(weight_per_item, 5),
                    }

            def _dec(lst, i, default):
                try:
                    v = _D(str(lst[i]).strip())
                    return v if v > 0 else _D(default)
                except (IndexError, _IE, ValueError):
                    return _D(default)
            def _int(lst, i):
                try:
                    return max(1, int(lst[i]))
                except (IndexError, ValueError, TypeError):
                    return 1
            for i, w_raw in enumerate(pkg_weights):
                try:
                    w = max(_D("0.1"), _D(str(w_raw).strip()))
                except (_IE, ValueError):
                    continue

                # Визначити items_distribution для цієї коробки
                items_dist = pkg_items_distribution.get(i) if pkg_items_distribution else None

                ShipmentPackage.objects.create(
                    shipment  = shipment,
                    weight_kg = w,
                    length_cm = _dec(pkg_lengths, i, "30"),
                    width_cm  = _dec(pkg_widths,  i, "20"),
                    height_cm = _dec(pkg_heights, i, "15"),
                    quantity  = _int(pkg_qtys, i),
                    items_distribution = items_dist,
                )

            # Оновити ваги в customs_articles на основі розподілу по коробках
            if pkg_items_distribution and shipment.customs_articles:
                articles = shipment.customs_articles.get("customs_line_items") or []
                for idx, article in enumerate(articles):
                    # Шукати вагу цього товару у розподілі
                    for pkg in shipment.packages.all():
                        if pkg.items_distribution:
                            for dist_item in pkg.items_distribution.get("items", []):
                                if dist_item.get("index") == idx:
                                    # Знайшли — оновити вагу
                                    articles[idx]["weight"] = pkg.items_distribution.get("weight_per_item", 0)
                                    articles[idx]["weight_auto"] = False
                                    break
                shipment.customs_articles["customs_line_items"] = articles
                shipment.save(update_fields=["customs_articles"])

        action = request.POST.get("action_btn", "save")
        if action == "submit" and carrier:
            return redirect(reverse("admin:shipping_shipment_submit", args=[shipment.pk]))

        if action == "jumingo_tariff" and carrier:
            from urllib.parse import urlencode
            preview_id   = request.POST.get("jumingo_preview_id", "").strip()
            tariff_id    = request.POST.get("jumingo_tariff_id", "").strip()
            tariff_name  = request.POST.get("jumingo_tariff_name", "").strip()
            tariff_price = request.POST.get("jumingo_tariff_price", "0").strip()
            shipper_name = request.POST.get("jumingo_shipper", "").strip()
            if preview_id and tariff_id:
                shipment.carrier_shipment_id = preview_id
                shipment.status              = Shipment.Status.SUBMITTED
                shipment.submitted_at        = timezone.now()
                shipment.save(update_fields=[
                    "carrier_shipment_id", "status", "submitted_at"
                ])
                qs = urlencode({"tariff_id": tariff_id, "name": tariff_name,
                                "price": tariff_price, "shipper": shipper_name})
                messages.success(request,
                    f"✅ Відправлення #{shipment.pk} збережено (Jumingo ID: {preview_id[:12]}…)")
                return redirect(
                    reverse("admin:shipping_shipment_select_tariff", args=[shipment.pk])
                    + f"?{qs}"
                )

        if action == "dhl_book" and carrier:
            from urllib.parse import urlencode
            dhl_code  = request.POST.get("dhl_product_code", "").strip()
            dhl_name  = request.POST.get("dhl_product_name", dhl_code).strip()
            dhl_price = request.POST.get("dhl_price", "0").strip()
            if dhl_code:
                qs = urlencode({"product_code": dhl_code,
                                "product_name": dhl_name,
                                "price":        dhl_price,
                                "account":      request.POST.get("dhl_account", "auto")})
                messages.success(request, f"✅ Відправлення #{shipment.pk} збережено.")
                return redirect(
                    reverse("admin:shipping_shipment_dhl_confirm", args=[shipment.pk]) + f"?{qs}"
                )

        if action == "ups_book" and carrier:
            ups_code  = request.POST.get("ups_service_code", "11").strip() or "11"
            ups_price = request.POST.get("ups_price", "").strip()
            ups_name  = request.POST.get("ups_service_name", "").strip()
            if ups_price:
                from decimal import Decimal as _D, InvalidOperation as _IE
                try:
                    shipment.carrier_price    = _D(ups_price)
                    shipment.carrier_currency = "EUR"
                    if ups_name:
                        shipment.carrier_service = ups_name
                    shipment.save(update_fields=["carrier_price", "carrier_currency", "carrier_service"])
                except (_IE, ValueError):
                    pass
            messages.success(request, f"✅ Відправлення #{shipment.pk} збережено. Перевірте дані перед відправкою…")
            return redirect(
                reverse("admin:shipping_shipment_ups_confirm", args=[shipment.pk])
                + f"?service_code={ups_code}"
            )

        if action == "fedex_book" and carrier:
            fedex_code = request.POST.get("fedex_service_code", "FEDEX_PRIORITY").strip() or "FEDEX_PRIORITY"
            messages.success(request, f"✅ Відправлення #{shipment.pk} збережено. Перевірте дані перед відправкою…")
            return redirect(
                reverse("admin:shipping_shipment_fedex_confirm", args=[shipment.pk])
                + f"?service_code={fedex_code}"
            )

        messages.success(request, f"✅ Відправлення #{shipment.pk} збережено як чернетку.")
        return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

    # ── Редагування чернетки ─────────────────────────────────────────────────

    def edit_draft_view(self, request, shipment_id):
        from .services.jumingo import build_customs_articles, JumingoService

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order    = shipment.order
        carriers = Carrier.objects.filter(is_active=True)

        if request.method == "POST":
            return self._handle_edit_post(request, shipment, carriers)

        # Авто-заповнення задекларованої вартості якщо поле порожнє
        if order and not shipment.declared_value:
            from decimal import Decimal, InvalidOperation
            try:
                total = order.order_total()
                if total:
                    shipment.declared_value    = Decimal(str(total)).quantize(Decimal("0.01"))
                    shipment.declared_currency = (order.currency or shipment.declared_currency or "EUR").upper()[:3]
            except (InvalidOperation, TypeError, ValueError):
                pass

        # Митна декларація — з наявних даних або будуємо з замовлення
        existing_ca   = (shipment.customs_articles or {}).get("customs_line_items") or []
        inv_type      = (shipment.customs_articles or {}).get("type", "commercial")
        if existing_ca:
            customs_articles = existing_ca
            if order:
                from .services.packing_list_service import order_line_skus, is_placeholder_description
                if any(not it.get("sku") for it in existing_ca):
                    skus = order_line_skus(order)
                    if len(skus) == len(existing_ca):
                        for it, sku in zip(existing_ca, skus):
                            if not it.get("sku"):
                                it["sku"] = sku
                # Порожні / заглушкові поля доповнюємо з товару → категорії (введене вручну не чіпаємо)
                fresh = {a.get("sku"): a for a in build_customs_articles(
                    order,
                    shipment.carrier.sender_country if shipment.carrier else "DE",
                    shipment.declared_currency or getattr(order, "currency", None) or "EUR",
                ) if a.get("sku")}
                for it in existing_ca:
                    f = fresh.get(it.get("sku"))
                    if not f:
                        continue
                    sku = it["sku"]
                    if (is_placeholder_description(it.get("description"), sku)
                            and not is_placeholder_description(f.get("description"), sku)):
                        it["description"] = f["description"]
                    if not it.get("customs_number") and f.get("customs_number"):
                        it["customs_number"] = f["customs_number"]
                    if not it.get("origin_country") and f.get("origin_country"):
                        it["origin_country"] = f["origin_country"]
        else:
            sender_country   = shipment.carrier.sender_country if shipment.carrier else "DE"
            default_currency = shipment.declared_currency or getattr(order, "currency", None) or "EUR"
            customs_articles = build_customs_articles(order, sender_country, default_currency)

        eu_countries  = JumingoService._EU_COUNTRIES
        _rcountry = (shipment.recipient_country or '').upper()
        _scountry = (shipment.sender_country or (shipment.carrier.sender_country if shipment.carrier else '') or '').upper()
        needs_customs = bool(
            (_rcountry and _rcountry not in eu_countries)
            or (_scountry and _scountry not in eu_countries)
        )

        # Якщо митниця потрібна але рядків нема — показати 1 порожній рядок
        if needs_customs and not customs_articles:
            _cur = shipment.declared_currency or getattr(order, "currency", None) or "USD"
            _origin = _scountry or "CN"
            customs_articles = [{"description": "", "quantity": 1, "value": 0.0,
                                  "currency": _cur, "origin_country": _origin,
                                  "customs_number": "", "weight_auto": True}]

        is_error = shipment.status == Shipment.Status.ERROR

        n_articles = len(customs_articles) or 1
        default_ca_weight = round(float(shipment.weight_kg or 1) / n_articles, 5)

        import json as _json2
        carriers_sender_edit = {
            str(c.pk): {
                "name":    c.sender_name or c.sender_company or "",
                "company": c.sender_company or "",
                "street":  c.sender_street or "",
                "city":    c.sender_city or "",
                "zip":     c.sender_zip or "",
                "country": c.sender_country or "DE",
                "phone":   c.sender_phone or "",
                "email":   c.sender_email or "",
            }
            for c in carriers
        }

        existing_pkgs = list(shipment.packages.order_by("pk"))
        if existing_pkgs:
            pkg_rows_edit = [
                {
                    "weight_kg": float(p.weight_kg),
                    "length_cm": float(p.length_cm),
                    "width_cm":  float(p.width_cm),
                    "height_cm": float(p.height_cm),
                    "quantity":  p.quantity,
                }
                for p in existing_pkgs
            ]
            # Також передати items_distribution для кожного пакету при редагуванні
            # (щоб форма знала яке розподіл товарів був)
            pkg_items_dist_edit = [p.items_distribution or {} for p in existing_pkgs]
        else:
            pkg_rows_edit = []
            pkg_items_dist_edit = []

        return render(request, "admin/shipping/create_shipment.html", {
            **self.admin_site.each_context(request),
            "order":                order,
            "shipment":             shipment,
            "carriers":             carriers,
            "carriers_sender_json": _json2.dumps(carriers_sender_edit),
            "packaging_hint":       None,
            "customs_articles":     customs_articles,
            "customs_invoice_type": inv_type,
            "needs_customs":        needs_customs,
            "eu_countries_js":      ",".join(sorted(eu_countries)),
            "default_ca_weight":    default_ca_weight,
            "is_edit":              True,
            "is_error":             is_error,
            "error_message":        shipment.error_message if is_error else "",
            "form_action":          reverse("admin:shipping_shipment_edit_draft", args=[shipment.pk]),
            "cancel_url":           reverse("admin:shipping_shipment_changelist"),
            "title":                f"{'Виправити помилку' if is_error else 'Редагувати чернетку'} #{shipment.pk}",
            "pkg_rows_json":        _json2.dumps(pkg_rows_edit),
            "pkg_folds":            self._fold_boxes(),
            "pkg_catalog":          self._catalog_boxes(),
            "pkg_auto":             len(pkg_rows_edit) > 1 or (len(pkg_rows_edit) == 1 and pkg_rows_edit[0]["quantity"] > 1),
            "pkg_items_dist_json":  _json2.dumps(pkg_items_dist_edit),
            "addr_book_json":       self._build_addr_book_json(request),
            "parcel":               self._parcel_form_context(order, shipment) if order else None,
        })

    def _handle_edit_post(self, request, shipment, carriers):
        from decimal import Decimal, InvalidOperation

        MIN_WEIGHT = Decimal("0.1")

        carrier_id = request.POST.get("carrier")
        carrier    = get_object_or_404(Carrier, pk=carrier_id) if carrier_id else None

        try:
            weight_kg = max(MIN_WEIGHT, Decimal(request.POST.get("weight_kg") or 1))
        except (InvalidOperation, TypeError):
            weight_kg = MIN_WEIGHT

        # Скидаємо статус ERROR → DRAFT щоб дозволити повторне відправлення
        if shipment.status == Shipment.Status.ERROR:
            shipment.status        = Shipment.Status.DRAFT
            shipment.error_message = ""

        shipment.carrier       = carrier
        shipment.sender_name    = request.POST.get("sender_name", "")
        shipment.sender_company = request.POST.get("sender_company", "")
        shipment.sender_street  = request.POST.get("sender_street", "")
        shipment.sender_city    = request.POST.get("sender_city", "")
        shipment.sender_zip     = request.POST.get("sender_zip", "")
        shipment.sender_country = request.POST.get("sender_country", "").upper()[:2]
        shipment.sender_phone   = request.POST.get("sender_phone", "")
        shipment.sender_state   = request.POST.get("sender_state", "")
        shipment.sender_email   = request.POST.get("sender_email", "")
        shipment.recipient_name    = request.POST.get("recipient_name", "")
        shipment.recipient_company = request.POST.get("recipient_company", "")
        shipment.recipient_street  = request.POST.get("recipient_street", "")
        shipment.recipient_city    = request.POST.get("recipient_city", "")
        shipment.recipient_zip     = request.POST.get("recipient_zip", "")
        shipment.recipient_state   = request.POST.get("recipient_state", "")
        shipment.recipient_country = request.POST.get("recipient_country", "")
        shipment.recipient_phone   = request.POST.get("recipient_phone", "")
        shipment.recipient_email   = request.POST.get("recipient_email", "")
        shipment.weight_kg         = weight_kg
        shipment.length_cm         = request.POST.get("length_cm") or None
        shipment.width_cm          = request.POST.get("width_cm") or None
        shipment.height_cm         = request.POST.get("height_cm") or None
        shipment.description       = request.POST.get("description", "")
        shipment.export_reason     = {'commercial':'Commercial','gift':'Gift','sample':'Personal','return':'Return','private':'Personal','claim':'Claim'}.get(request.POST.get("customs_invoice_type","commercial").lower(),'Commercial')
        shipment.declared_value    = request.POST.get("declared_value") or None
        shipment.declared_currency = request.POST.get("declared_currency", "EUR")
        shipment.insurance_type    = request.POST.get("insurance_type", "none")
        shipment.reference         = request.POST.get("reference", shipment.order.order_number if shipment.order else '')

        ca_descs = request.POST.getlist("ca_desc")
        if ca_descs:
            ca_qtys    = request.POST.getlist("ca_qty")
            ca_hscodes = request.POST.getlist("ca_hs")
            ca_origins = request.POST.getlist("ca_origin")
            ca_weights      = request.POST.getlist("ca_weight")
            ca_weight_autos = request.POST.getlist("ca_weight_auto[]")
            ca_values       = request.POST.getlist("ca_value")
            ca_curs         = request.POST.getlist("ca_currency")
            ca_skus         = request.POST.getlist("ca_sku")

            customs_items = []
            for i, desc in enumerate(ca_descs):
                if not desc.strip():
                    continue
                def _get(lst, idx, default=""):
                    return lst[idx] if idx < len(lst) else default
                w_auto = _get(ca_weight_autos, i, "0") == "1"
                item = {
                    "sku":            _get(ca_skus, i, "").strip(),
                    "description":    desc.strip()[:35],
                    "quantity":       max(1, int(float(_get(ca_qtys, i, "1") or 1))),
                    "value":          round(float(_get(ca_values, i, "0") or 0), 2),
                    "currency":       (_get(ca_curs, i, "EUR") or "EUR").upper()[:3],
                    "origin_country": (_get(ca_origins, i, "DE") or "DE").upper()[:2],
                    "customs_number": _get(ca_hscodes, i, "").strip(),
                    "weight_auto":    w_auto,
                }
                if not w_auto:
                    w = _get(ca_weights, i, "")
                    if w:
                        try:
                            item["weight"] = round(float(w), 5)
                        except ValueError:
                            pass
                customs_items.append(item)

            if customs_items:
                shipment.customs_articles = {
                    "type":               request.POST.get("customs_invoice_type", "commercial"),
                    "incoterm":           request.POST.get("ca_incoterm", "DAP"),
                    "customs_line_items": customs_items,
                }

        self._apply_ups_payers_from_post(shipment, request)
        shipment.save()
        self._save_customs_weights_to_products(request, shipment)
        self._save_parcel_from_post(request, shipment)

        # ── Multi-package: оновлюємо ShipmentPackage рядки ─────────────────────
        pkg_weights = request.POST.getlist("pkg_weight[]")
        pkg_items_distribution_edit = {}

        if pkg_weights and customs_items:
            from decimal import Decimal as _D, InvalidOperation as _IE

            # Парсимо розподіл товарів по коробках (новий формат)
            for pkg_idx in range(len(pkg_weights)):
                pkg_items_indices = request.POST.getlist(f"pkg_items_idx_{pkg_idx}")
                items_in_pkg = []
                total_qty_in_pkg = 0

                for item_idx_str in pkg_items_indices:
                    try:
                        item_idx = int(item_idx_str)
                        qty_val = request.POST.get(f"pkg_item_qty_{pkg_idx}_{item_idx}", "0")
                        qty = max(0, int(float(qty_val or 0)))
                        if qty > 0 and item_idx < len(customs_items):
                            item = customs_items[item_idx]
                            items_in_pkg.append({
                                "index": item_idx,
                                "description": item.get("description", ""),
                                "quantity": qty,
                                "customs_number": item.get("customs_number", ""),
                                "origin_country": item.get("origin_country", ""),
                                "value": item.get("value", 0),
                                "currency": item.get("currency", "EUR"),
                            })
                            total_qty_in_pkg += qty
                    except (ValueError, IndexError):
                        pass

                # Розрахувати вагу на товар для цієї коробки
                pkg_weight_kg = _D(str(pkg_weights[pkg_idx]).strip()) if pkg_idx < len(pkg_weights) else _D("1")
                weight_per_item = float(pkg_weight_kg) / total_qty_in_pkg if total_qty_in_pkg > 0 else 0

                if items_in_pkg:
                    pkg_items_distribution_edit[pkg_idx] = {
                        "items": items_in_pkg,
                        "weight_per_item": round(weight_per_item, 5),
                    }

                    # Оновити вагу в customs_items для цих товарів
                    for dist_item in items_in_pkg:
                        item_idx = dist_item["index"]
                        if item_idx < len(customs_items):
                            customs_items[item_idx]["weight"] = round(weight_per_item, 5)
                            customs_items[item_idx]["weight_auto"] = False

        if pkg_weights:
            from decimal import Decimal as _D, InvalidOperation as _IE
            shipment.packages.all().delete()
            pkg_lengths = request.POST.getlist("pkg_length[]")
            pkg_widths  = request.POST.getlist("pkg_width[]")
            pkg_heights = request.POST.getlist("pkg_height[]")
            pkg_qtys    = request.POST.getlist("pkg_qty[]")
            def _dec2(lst, i, default):
                try:
                    v = _D(str(lst[i]).strip())
                    return v if v > 0 else _D(default)
                except (IndexError, _IE, ValueError):
                    return _D(default)
            def _int2(lst, i):
                try:
                    return max(1, int(lst[i]))
                except (IndexError, ValueError, TypeError):
                    return 1
            for i, w_raw in enumerate(pkg_weights):
                try:
                    w = max(_D("0.1"), _D(str(w_raw).strip()))
                except (_IE, ValueError):
                    continue

                items_dist = pkg_items_distribution_edit.get(i) if pkg_items_distribution_edit else None

                ShipmentPackage.objects.create(
                    shipment  = shipment,
                    weight_kg = w,
                    length_cm = _dec2(pkg_lengths, i, "30"),
                    width_cm  = _dec2(pkg_widths,  i, "20"),
                    height_cm = _dec2(pkg_heights, i, "15"),
                    quantity  = _int2(pkg_qtys, i),
                    items_distribution = items_dist,
                )

            # Оновити shipment.weight_kg як сума всех коробок
            total_weight = sum(float(p.weight_kg or 1) * (p.quantity or 1) for p in shipment.packages.all())
            if total_weight > 0:
                shipment.weight_kg = total_weight
                shipment.save(update_fields=["weight_kg"])

            # Оновити ваги в customs_articles тільки якщо вони ще не задані ручно
            if shipment.customs_articles:
                articles = shipment.customs_articles.get("customs_line_items") or []
                packages = list(shipment.packages.all())
                updated = False

                if pkg_items_distribution_edit and packages:
                    # Якщо є розподіл товарів — використати його для авто-ваг
                    for idx, article in enumerate(articles):
                        # НЕ перезаписувати ручно задані ваги (weight_auto=False)
                        if article.get("weight_auto") != False:
                            for pkg in packages:
                                if pkg.items_distribution:
                                    for dist_item in pkg.items_distribution.get("items", []):
                                        if dist_item.get("index") == idx:
                                            articles[idx]["weight"] = pkg.items_distribution.get("weight_per_item", 0)
                                            articles[idx]["weight_auto"] = False
                                            updated = True
                                            break
                elif packages:
                    # Якщо розподіл не заповнений — розраховувати для авто-ваг
                    total_pkg_weight = sum(float(p.weight_kg) * p.quantity for p in packages)
                    n_items = len(articles) or 1
                    weight_per_item = total_pkg_weight / n_items
                    for idx in range(len(articles)):
                        # НЕ перезаписувати ручно задані ваги (weight_auto=False)
                        if articles[idx].get("weight_auto") != False:
                            articles[idx]["weight"] = round(weight_per_item, 5)
                            articles[idx]["weight_auto"] = True
                            updated = True

                if updated:
                    shipment.customs_articles["customs_line_items"] = articles
                    shipment.save(update_fields=["customs_articles"])

        action = request.POST.get("action_btn", "save")

        if action == "submit" and carrier:
            return redirect(reverse("admin:shipping_shipment_submit", args=[shipment.pk]))

        if action == "jumingo_tariff" and carrier:
            from urllib.parse import urlencode
            preview_id   = request.POST.get("jumingo_preview_id", "").strip()
            tariff_id    = request.POST.get("jumingo_tariff_id", "").strip()
            tariff_name  = request.POST.get("jumingo_tariff_name", "").strip()
            tariff_price = request.POST.get("jumingo_tariff_price", "0").strip()
            shipper_name = request.POST.get("jumingo_shipper", "").strip()
            if preview_id and tariff_id:
                shipment.carrier_shipment_id = preview_id
                shipment.status              = Shipment.Status.SUBMITTED
                shipment.submitted_at        = timezone.now()
                shipment.save(update_fields=["carrier_shipment_id", "status", "submitted_at"])
                qs = urlencode({"tariff_id": tariff_id, "name": tariff_name,
                                "price": tariff_price, "shipper": shipper_name})
                messages.success(request,
                    f"✅ Відправлення #{shipment.pk} оновлено (Jumingo ID: {preview_id[:12]}…)")
                return redirect(
                    reverse("admin:shipping_shipment_select_tariff", args=[shipment.pk])
                    + f"?{qs}"
                )

        if action == "dhl_book" and carrier:
            from urllib.parse import urlencode
            dhl_code  = request.POST.get("dhl_product_code", "").strip()
            dhl_name  = request.POST.get("dhl_product_name", dhl_code).strip()
            dhl_price = request.POST.get("dhl_price", "0").strip()
            if dhl_code:
                qs = urlencode({"product_code": dhl_code,
                                "product_name": dhl_name,
                                "price":        dhl_price,
                                "account":      request.POST.get("dhl_account", "auto")})
                messages.success(request, f"✅ Відправлення #{shipment.pk} оновлено.")
                return redirect(
                    reverse("admin:shipping_shipment_dhl_confirm", args=[shipment.pk]) + f"?{qs}"
                )

        if action == "ups_book" and carrier:
            ups_code  = request.POST.get("ups_service_code", "11").strip() or "11"
            ups_price = request.POST.get("ups_price", "").strip()
            ups_name  = request.POST.get("ups_service_name", "").strip()
            if ups_price:
                from decimal import Decimal as _D, InvalidOperation as _IE
                try:
                    shipment.carrier_price    = _D(ups_price)
                    shipment.carrier_currency = "EUR"
                    if ups_name:
                        shipment.carrier_service = ups_name
                    shipment.save(update_fields=["carrier_price", "carrier_currency", "carrier_service"])
                except (_IE, ValueError):
                    pass
            messages.success(request, f"✅ Відправлення #{shipment.pk} оновлено. Перевірте дані перед відправкою…")
            return redirect(
                reverse("admin:shipping_shipment_ups_confirm", args=[shipment.pk])
                + f"?service_code={ups_code}"
            )

        if action == "fedex_book" and carrier:
            fedex_code = request.POST.get("fedex_service_code", "FEDEX_PRIORITY").strip() or "FEDEX_PRIORITY"
            messages.success(request, f"✅ Відправлення #{shipment.pk} оновлено. Перевірте дані перед відправкою…")
            return redirect(
                reverse("admin:shipping_shipment_fedex_confirm", args=[shipment.pk])
                + f"?service_code={fedex_code}"
            )

        messages.success(request, f"✅ Відправлення #{shipment.pk} збережено.")
        return redirect(
            reverse("admin:shipping_shipment_edit_draft", args=[shipment.pk])
        )

    # ── Деталі відправлення (read-only) ──────────────────────────────────────

    @staticmethod
    def _shop_confirm_context(shipment):
        """Банер «Підтвердити відправлення в магазині» або None."""
        order = shipment.order
        if not order or shipment.shop_confirm_dismissed or shipment.shop_confirmed_at:
            return None
        if not (shipment.tracking_number or shipment.label_url):
            return None
        if shipment.status in (Shipment.Status.CANCELLED, Shipment.Status.ERROR, Shipment.Status.DRAFT):
            return None
        from .services import parcels as _parcels
        if order.status == "cancelled":
            return None
        # посилки DigiKey підтверджуються разом — і тоді, коли остання вже в дорозі й замовлення «Відправлено»
        if order.status in ("shipped", "delivered") and not (order.source == "digikey" and _parcels.has_parcels(order)):
            return None
        cfg = ShippingSettings.get()
        if not cfg.shop_confirm_prompt or order.source not in (cfg.shop_confirm_sources or []):
            return None
        from sales.models import SalesSource
        from .services import parcels
        src = SalesSource.objects.filter(slug=order.source).first()
        is_dk = order.source == "digikey"
        here = parcels.contents(shipment)
        part = shipment.lines.exists()
        prog = parcels.progress(order) if part else None
        ctx = {
            "is_digikey":  is_dk,
            "source_name": src.name if src else order.source,
            "tracking":    shipment.tracking_number or order.tracking_number or "",
            "ship_date":   timezone.localdate(),
            "lines":       [{"sku": (l.product.sku if l.product else l.sku_raw) or "",
                             "name": ((l.product.name_export or l.product.name) if l.product else "") or "",
                             "qty": here.get(l.pk, 0)}
                            for l in order.lines.select_related("product").order_by("pk")
                            if here.get(l.pk, 0) > 0],
            "part":        part,
            "parcel_n":    prog.number(shipment) if prog else None,
            "parcel_of":   len(prog.parcels) if prog else None,
            "confirm_url": reverse("admin:shipping_shipment_shop_confirm", args=[shipment.pk]),
            "dismiss_url": reverse("admin:shipping_shipment_shop_confirm_dismiss", args=[shipment.pk]),
            "manual_url":  f"/bots/digikey/ship/{order.pk}/?shipment={shipment.pk}" if is_dk else "",
        }
        if is_dk:
            carrier = ShipmentAdmin._dk_carrier_for(shipment)
            ctx["carrier_label"] = (carrier.get("label") or carrier.get("name") or "") if carrier else ""
            ctx["courier"] = order.shipping_courier or (shipment.carrier.get_carrier_type_display() if shipment.carrier else "")
            ctx["invoice_text"] = ShipmentAdmin._dk_invoice_text(order)
            if parcels.has_parcels(order):
                # DigiKey приймає лише все замовлення разом: кожна посилка — своїм трек-номером, одним підтвердженням
                plan = parcels.shop_plan(order)
                ctx["dk_plan"] = plan
                ctx["dk_wait"] = not plan["ready"]
                ctx["remainder_url"] = (reverse("admin:shipping_shipment_create", args=[order.pk])
                                        if plan["unpacked"] else "")
        return ctx

    @staticmethod
    def _dk_carriers():
        """Список перевізників DigiKey Marketplace (кеш 12 год)."""
        from django.core.cache import cache
        carriers = cache.get("dk_shipping_carriers")
        if carriers is None:
            try:
                from bots.models import DigiKeyConfig
                from bots.services.digikey import get_shipping_carriers
                carriers = get_shipping_carriers(DigiKeyConfig.get())
            except Exception as e:
                logger.warning("DigiKey carriers lookup failed: %s", e)
                return []
            if carriers:
                cache.set("dk_shipping_carriers", carriers, 12 * 3600)
        return carriers or []

    @staticmethod
    def _dk_carrier_for(shipment):
        from bots.views import _match_carrier_id
        order = shipment.order
        courier = order.shipping_courier or (shipment.carrier.get_carrier_type_display() if shipment.carrier else "")
        carriers = ShipmentAdmin._dk_carriers()
        cid = _match_carrier_id(courier, carriers)
        return next((c for c in carriers if (c.get("id") or c.get("carrierId")) == cid), None) if cid else None

    @staticmethod
    def _dk_invoice_text(order):
        """Що піде в DigiKey як інвойс (лише ЄС; номер і сума — при auto_invoice_eu, PDF — при vat_attach_eu, як у
        confirm_digikey_shipment / bots/services/dk_vat.py)."""
        from bots.models import DigiKeyConfig
        from bots.services import dk_vat
        if not dk_vat.is_eu(order):
            return "не передається (відправлення за межі ЄС)"
        cfg = DigiKeyConfig.get()
        inv = dk_vat.invoice_for(order)
        pdf = ""
        if cfg.vat_attach_eu:
            name = dk_vat.pdf_name(order, inv) if inv else ""
            if name:
                pdf = f"; PDF «{name}» Minerva прикріпить до замовлення на DigiKey"
            elif inv or not cfg.auto_invoice_eu:
                pdf = "; PDF рахунку немає — прикріпіть на supplier.digikey.com"
            else:
                pdf = "; PDF Minerva прикріпить до замовлення на DigiKey"
        if not cfg.auto_invoice_eu:
            return "не передається (автоінвойс для ЄС вимкнено в налаштуваннях DigiKey)" + pdf
        if inv:
            return f"#{inv.invoice_number}, нетто {inv.subtotal:.2f}" + pdf
        return "буде згенеровано автоматично (/invoices/)" + pdf

    def shop_confirm_view(self, request, shipment_id):
        """POST — підтвердити відправлення в магазині: DigiKey через API, інші — статус «Відправлено»."""
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))
        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order = shipment.order
        back = redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))
        if not order:
            messages.error(request, "Відправлення не пов'язане із замовленням.")
            return back
        if not request.user.has_perm("sales.change_salesorder"):
            messages.error(request, "Немає права змінювати замовлення.")
            return back
        tracking = shipment.tracking_number or order.tracking_number or ""

        if order.source == "digikey":
            from bots.models import DigiKeyConfig
            from bots.views import confirm_digikey_shipment
            config = DigiKeyConfig.get()
            carrier = self._dk_carrier_for(shipment)
            carrier_id = (carrier.get("id") or carrier.get("carrierId")) if carrier else None
            if not carrier_id:
                messages.warning(request, "Перевізника не знайдено у списку DigiKey — "
                                          "якщо DigiKey відхилить, підтвердіть вручну.")
            from .services import parcels
            if not parcels.has_parcels(order):
                confirm_digikey_shipment(request, order, config, tracking, carrier=carrier_id, shipment=shipment)
                return back
            if request.POST.get("mode") == "all_here":
                # дедлайн: усе замовлення на трек-номер цієї посилки (решту — покупцю в чаті)
                if confirm_digikey_shipment(request, order, config, tracking, carrier=carrier_id, shipment=shipment):
                    parcels.mark_shop_confirmed(order)
                return back
            plan = parcels.shop_plan(order)
            if not plan["ready"]:
                messages.warning(request, f"DigiKey приймає підтвердження лише всього замовлення разом, а зараз "
                                          f"{plan['reason']}. Підтвердимо, коли все буде в посилках із трек-номерами.")
                return back
            items = []
            for p in plan["parcels"]:
                c = self._dk_carrier_for(p["shipment"])
                items.append({"shipment": p["shipment"], "tracking": p["tracking"], "parts_by_sku": p["parts"],
                              "carrier_id": (c.get("id") or c.get("carrierId")) if c else carrier_id})
            confirm_digikey_shipment(request, order, config, tracking or plan["parcels"][0]["tracking"],
                                     carrier=carrier_id, shipment=shipment, parcels=items)
            return back

        fields = ["status"]
        order.status = "shipped"
        if tracking and not order.tracking_number:
            order.tracking_number = tracking
            fields.append("tracking_number")
        if not order.shipped_at:
            order.shipped_at = timezone.localdate()
            fields.append("shipped_at")
        order.save(update_fields=fields)
        Shipment.objects.filter(pk=shipment.pk).update(shop_confirmed_at=timezone.now())
        order.refresh_from_db(fields=["status"])
        if order.status in ("shipped", "delivered"):
            messages.success(request, f"✅ Замовлення {order.order_number} позначено як «Відправлено».")
        else:
            from .services import parcels
            messages.success(request, f"✅ Посилку #{shipment.pk} підтверджено. Замовлення {order.order_number} "
                                      f"лишається «В обробці» — ще не відправлено: "
                                      f"{parcels.progress(order).left_text()}.")
        return back

    # ── 📦 Відправлення частинами (посилки) — shipping/services/parcels.py ────

    @staticmethod
    def _parcel_rows(order, shipment=None):
        from .services import parcels
        rows = parcels.view_rows(order, shipment)
        for r in rows:
            for k in ("ordered", "other", "here", "left"):
                r[k + "_txt"] = parcels.qty_text(r[k])
            r["unit_txt"] = f"{r['unit_price']:f}" if r["unit_price"] is not None else ""
        return rows

    def _parcel_form_context(self, order, shipment=None):
        """Блок «📦 Що в цій посилці» форми створення / редагування відправлення."""
        from .services import parcels
        if not order or not order.lines.exists():
            return None
        rows = self._parcel_rows(order, shipment)
        here = {r["pk"]: r["here"] for r in rows}
        partial = any(r["here"] != r["ordered"] for r in rows)
        others = parcels.whole_parcels(order, exclude=shipment.pk if shipment is not None else None)
        return {
            "rows": rows, "partial": partial, "value": parcels.parcel_value(order, here),
            "whole_others": [{"pk": s.pk, "url": reverse("admin:shipping_shipment_detail", args=[s.pk])}
                             for s in others] if all(r["here"] == 0 for r in rows) else [],
        }

    def _save_parcel_from_post(self, request, shipment):
        """Форма відправлення: поля parcel_qty_<pk позиції> → вміст посилки (parcels.set_contents)."""
        from .services import parcels
        qty = parcels.parse_post(request.POST)
        if qty is None or not shipment.order_id:
            return
        try:
            res = parcels.set_contents(shipment, qty)
        except parcels.ParcelError as e:
            messages.warning(request, f"📦 Вміст посилки не збережено: {e}")
            return
        if not res["whole"]:
            left = res["progress"].unpacked_text()
            messages.info(request, f"📦 Посилка #{shipment.pk} — частина замовлення."
                                   + (f" Ще не в жодній посилці: {left}." if left
                                      else " Тепер усе замовлення розкладено по посилках."))

    def _parcel_context(self, shipment, request):
        """Блок «📦 Що в цій посилці» на сторінці відправлення."""
        from .services import parcels
        order = shipment.order
        if not order or not order.lines.exists():
            return None
        prog = parcels.progress(order)
        others = []
        for p in prog.parcels:
            s = p["shipment"]
            if s.pk == shipment.pk:
                continue
            others.append({"pk": s.pk, "n": p["n"], "status": s.get_status_display(), "whole": p["whole"],
                           "qty": parcels.qty_text(p["qty"]),
                           "url": reverse("admin:shipping_shipment_detail", args=[s.pk])})
        return {
            "rows": self._parcel_rows(order, shipment),
            "whole": not shipment.lines.exists(),
            "active": prog.active,
            "n": prog.number(shipment),
            "of": len(prog.parcels),
            "others": others,
            "sent": parcels.qty_text(prog.out),
            "ordered": parcels.qty_text(prog.ordered),
            "remainder": prog.left_text(),
            "to_pack": prog.to_pack > 0,
            "new_url": reverse("admin:shipping_shipment_create", args=[order.pk]),
            "url": reverse("admin:shipping_shipment_parcel", args=[shipment.pk]),
            "can_edit": self.has_change_permission(request) and shipment.status != Shipment.Status.CANCELLED,
            "confirmed": shipment.shop_confirmed_at,
            "order_status": order.get_status_display(),
            "ci_url": f"{reverse('commercial_invoice_new')}?order={order.pk}&shipment={shipment.pk}",
            "pl_url": f"{reverse('packing_list_new')}?order={order.pk}&shipment={shipment.pk}",
        }

    def parcel_view(self, request, shipment_id):
        """POST — записати, що лежить у посилці (parcel_qty_<pk позиції>). Замовлення й склад — за посилками."""
        from .services import parcels
        shipment = get_object_or_404(Shipment, pk=shipment_id)
        back = redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))
        if request.method != "POST":
            return back
        if not self.has_change_permission(request, shipment):
            messages.error(request, "Немає права змінювати відправлення.")
            return back
        try:
            res = parcels.set_contents(shipment, parcels.parse_post(request.POST) or {})
        except parcels.ParcelError as e:
            messages.error(request, f"📦 {e}")
            return back
        order = shipment.order
        order.refresh_from_db(fields=["status"])
        left = res["progress"].left_text()
        if res["whole"]:
            messages.success(request, f"📦 У посилці #{shipment.pk} — усе замовлення.")
        else:
            messages.success(request, f"📦 Вміст посилки #{shipment.pk} збережено."
                                      + (f" Ще відправити: {left} — замовлення «{order.get_status_display()}»."
                                         if left else ""))
        if shipment.shop_confirmed_at:
            messages.warning(request, "Посилку вже підтверджено в магазині з попередніми кількостями — магазин "
                                      "їх не змінить; за потреби виправте там вручну.")
        return back

    def shop_confirm_dismiss_view(self, request, shipment_id):
        if request.method == "POST" and self.has_change_permission(request):
            Shipment.objects.filter(pk=shipment_id).update(shop_confirm_dismissed=True)
            messages.info(request, "Пропозицію підтвердження приховано для цього відправлення.")
        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

    def shipment_detail_view(self, request, shipment_id):
        import json as _json
        from .services.jumingo import JUMINGO_APP_URL

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order    = shipment.order
        self._repair_ups_label(shipment)

        # ── Таймлайн ──────────────────────────────────────────────────────────
        STEPS = [
            ("draft",       "Чернетка"),
            ("submitted",   "Надіслано"),
            ("label_ready", "Етикетка"),
            ("in_transit",  "В дорозі"),
            ("delivered",   "Доставлено"),
        ]
        idx_map     = {s: i for i, (s, _) in enumerate(STEPS)}
        current_idx = idx_map.get(shipment.status, -1)
        timeline    = []
        for i, (st, lbl) in enumerate(STEPS):
            if i < current_idx:
                state = "done"
            elif i == current_idx:
                state = "active"
                if shipment.carrier_delayed and st == "in_transit":
                    lbl = "! Затримка!"
            else:
                state = "pending"
            entry = {"label": lbl, "state": state, "is_last": i == len(STEPS) - 1}
            if state == "active" and shipment.carrier_status_label:
                entry["carrier_note"] = shipment.carrier_status_label
            timeline.append(entry)

        show_timeline = shipment.status not in ("error", "cancelled")

        # ── Кнопки дій залежно від статусу ────────────────────────────────────
        has_dhl   = Carrier.objects.filter(carrier_type="dhl", is_active=True).exists()
        is_jumingo = bool(shipment.carrier and shipment.carrier.carrier_type == "jumingo")
        is_ups    = bool(shipment.carrier and shipment.carrier.carrier_type == "ups")
        # «📡 DHL Трекінг» — лише для посилок DHL (раніше й для UPS / FedEx, якщо підключено хоч якийсь DHL)
        is_dhl_parcel = bool(has_dhl and shipment.carrier and (
            shipment.carrier.carrier_type == "dhl"
            or (is_jumingo and "dhl" in (shipment.carrier_service or "").lower())))
        # ✉️ Лист клієнту про відправку: трек-номер, що відправлено, етикетка у вкладенні (ship_advice.mail_state)
        ship_mail = None
        if shipment.direction != Shipment.IN and shipment.tracking_number:
            try:
                from .services.ship_advice import mail_state, parcel_mail_state
                ship_mail = (mail_state(order, request.user, shipment) if order
                             else parcel_mail_state(shipment, request.user))
            except Exception:  # noqa: BLE001 — сторінка працює й без листа
                logger.warning("mail_state failed for shipment %s", shipment.pk, exc_info=True)
        mail_action = None
        if ship_mail and ship_mail.get("url"):
            mail_action = {"label": "✉️ Лист клієнту…" if not ship_mail.get("sent") else "✉️ Лист клієнту ще раз…",
                           "mail": ship_mail["url"], "cls": "yellow",
                           "title": f"{ship_mail['to']} · трек-номер, що відправлено, етикетка у вкладенні"}
        actions = []
        st = shipment.status

        if st == "submitted":
            if shipment.carrier_shipment_id:
                actions += [
                    {"label": "💰 Тарифи Jumingo",
                     "url": reverse("admin:shipping_shipment_rates", args=[shipment.pk]),
                     "cls": "blue"},
                    {"label": "🔄 Оновити статус",
                     "url": reverse("admin:shipping_shipment_track", args=[shipment.pk]),
                     "cls": "orange"},
                    {"label": "🔗 Відкрити Jumingo",
                     "url": f"{JUMINGO_APP_URL}/de-de/shipments/",
                     "cls": "pink", "external": True},
                    {"label": "🗑️ Скасувати відправлення",
                     "url": reverse("admin:shipping_shipment_jumingo_cancel", args=[shipment.pk]),
                     "cls": "red", "confirm": "Скасувати це відправлення на Jumingo і видалити з системи?"},
                ]
            if has_dhl:
                actions.append({"label": "🟡 DHL Тарифи",
                                 "url": reverse("admin:shipping_shipment_dhl_rates", args=[shipment.pk]),
                                 "cls": "yellow"})

        elif st in ("label_ready", "in_transit"):
            if shipment.carrier_shipment_id:
                actions.append({"label": "🔄 Оновити трекінг",
                                 "url": reverse("admin:shipping_shipment_track", args=[shipment.pk]),
                                 "cls": "orange"})
            elif shipment.tracking_number:
                # UPS/FedEx/DHL — немає Jumingo ID, але є tracking number
                actions.append({"label": "🔄 Оновити трекінг",
                                 "url": reverse("admin:shipping_shipment_sync_order", args=[shipment.pk]),
                                 "cls": "orange"})
            # Окрема кнопка для Jumingo: синхронізація ціни/сервісу незалежно від UPS
            if is_jumingo and (shipment.carrier_shipment_id or shipment.jumingo_order_number):
                actions.append({"label": "📦 Jumingo: ціна та сервіс",
                                 "url": reverse("admin:shipping_shipment_jumingo_sync", args=[shipment.pk]),
                                 "cls": "pink"})
            # Якщо перевізник вже каже "Delivered" — показати кнопку синхронізації
            carrier_lbl = (shipment.carrier_status_label or "").lower()
            if "delivered" in carrier_lbl or "доставлено" in carrier_lbl:
                actions.append({"label": "✅ Позначити доставлено",
                                 "url": reverse("admin:shipping_shipment_sync_order", args=[shipment.pk]),
                                 "cls": "green"})
            if shipment.label_url:
                actions.append({"label": "📄 Етикетка PDF",
                                 "url": shipment.label_url,
                                 "cls": "teal", "external": True})
            if mail_action:
                actions.append(mail_action)
            if shipment.tracking_number and is_dhl_parcel:
                actions.append({"label": "📡 DHL Трекінг",
                                 "url": reverse("admin:shipping_shipment_dhl_track", args=[shipment.pk]),
                                 "cls": "blue"})

        elif st == "delivered":
            if order and order.status != "delivered":
                # Edge case: shipment delivered but order not synced
                actions.append({
                    "label": "🔄 Синхр. замовлення",
                    "url":   reverse("admin:shipping_shipment_sync_order", args=[shipment.pk]),
                    "cls":   "green",
                })
            # Jumingo sync for delivered — label/price may still be fetchable
            if is_jumingo and (shipment.carrier_shipment_id or shipment.jumingo_order_number):
                actions.append({"label": "📦 Jumingo: ціна та сервіс",
                                 "url": reverse("admin:shipping_shipment_jumingo_sync", args=[shipment.pk]),
                                 "cls": "pink"})
            if shipment.label_url:
                actions.append({"label": "📄 Етикетка PDF",
                                 "url": shipment.label_url,
                                 "cls": "teal", "external": True})
            if mail_action:
                actions.append(mail_action)
            if shipment.tracking_number and is_dhl_parcel:
                actions.append({"label": "📡 DHL Трекінг",
                                 "url": reverse("admin:shipping_shipment_dhl_track", args=[shipment.pk]),
                                 "cls": "blue"})

        # UPS Pickup (Abholung) — для будь-якого статусу де є трекінг
        if is_ups and shipment.tracking_number and st not in ("draft", "cancelled", "error"):
            actions.append({
                "label": "🚗 Замовити забір UPS",
                "url":   reverse("admin:shipping_shipment_ups_pickup", args=[shipment.pk]),
                "cls":   "orange",
            })

        # Скасовано / Помилка — повторна відправка (клонування в новий DRAFT)
        if st in ("cancelled", "error"):
            actions.append({
                "label":   "🔁 Повторити відправлення",
                "url":     reverse("admin:shipping_shipment_clone", args=[shipment.pk]),
                "cls":     "green",
                "confirm": (
                    f"Створити нове відправлення на основі #{shipment.pk}?\n\n"
                    "Всі дані отримувача, параметри посилки і митна декларація будуть скопійовані. "
                    "Ви зможете відредагувати їх перед відправкою."
                ),
            })

        # Назад до замовлення (якщо є)
        if order:
            actions.append({"label": "← Замовлення",
                             "url": reverse("admin:sales_salesorder_change", args=[order.pk]),
                             "cls": "ghost"})

        # ── Статус від перевізника (з raw_response) ───────────────────────────
        carrier_tracking = None
        if shipment.raw_response and isinstance(shipment.raw_response, dict):
            rv           = shipment.raw_response
            tracking_obj = rv.get("tracking") or {}
            progress     = tracking_obj.get("progress") or {}
            prog_class   = progress.get("class", "")
            prog_label   = (progress.get("label") or progress.get("text")
                            or progress.get("description") or "")
            jumingo_status = rv.get("status", "")

            PROGRESS_DISPLAY = {
                "in_system":   ("🏷️", "У системі",     "#00bcd4"),
                "in_transit":  ("🚚", "В дорозі",       "#ff9800"),
                "in_delivery": ("📦", "Доставляється",  "#ff9800"),
                "completed":   ("✅", "Доставлено",      "#4caf50"),
                "exception":   ("⚠️", "Виняток",         "#f44336"),
                "undelivered": ("❌", "Не доставлено",   "#f44336"),
            }
            if prog_class or jumingo_status:
                icon, display, color = PROGRESS_DISPLAY.get(
                    prog_class, ("📦", prog_class or jumingo_status, "#607d8b")
                )
                carrier_tracking = {
                    "class":          prog_class,
                    "icon":           icon,
                    "display":        display,
                    "color":          color,
                    "label":          prog_label,
                    "jumingo_status": jumingo_status,
                }

        # ── UPS Pickup result (parsed from notes) ─────────────────────────────
        pickup_info = None
        notes = shipment.notes or ''
        import re as _re
        _pm = _re.search(
            r'UPS_PICKUP \| PRN:([^\s|]+) \| DATE:([^\s|]+) \| TIME:([^\s|]+)-([^\s|]+) \| POINT:([^\s|]+)',
            notes
        )
        if _pm:
            _ready_raw = _pm.group(3).replace(':', '')
            _close_raw = _pm.group(4).replace(':', '')
            _rfmt = f'{_ready_raw[:2]}:{_ready_raw[2:4]}' if len(_ready_raw) >= 4 else _ready_raw
            _cfmt = f'{_close_raw[:2]}:{_close_raw[2:4]}' if len(_close_raw) >= 4 else _close_raw
            _POINT_LABELS = {
                'RECEPTION': 'Рецепшен', 'SUITE': 'Офіс / Suite',
                'MAILROOM': 'Поштовий відділ', 'FLOOR': 'Склад / Поверх',
                'LOBBY': 'Лобі', 'OTHER': 'Інше',
            }
            _pt = _pm.group(5)
            pickup_info = {
                'prn':        _pm.group(1),
                'date':       _pm.group(2),
                'ready':      _rfmt,
                'close':      _cfmt,
                'point_code': _pt,
                'point_label': _POINT_LABELS.get(_pt, _pt),
            }

        # ── Митна декларація: підготовлені дані для відображення ────────────────
        customs_display = None
        ca = shipment.customs_articles or {}
        ca_lines = ca.get('customs_line_items') or []
        if ca_lines:
            pkg_kg = float(shipment.weight_kg or 0)
            disp_lines = []
            for li in ca_lines:
                if not (li.get('description') or '').strip():
                    continue
                qty = int(li.get('quantity') or 1)
                total_val = float(li.get('value') or 0)
                unit_val  = round(total_val / max(1, qty), 4)
                is_auto   = li.get('weight_auto', not bool(li.get('weight')))
                if is_auto:
                    w_per_unit = round(pkg_kg / max(1, qty), 5) if pkg_kg else 0
                else:
                    w_per_unit = float(li.get('weight') or 0) or (round(pkg_kg / max(1, qty), 5) if pkg_kg else 0)
                disp_lines.append({
                    'description':    li.get('description', '')[:35],
                    'quantity':       qty,
                    'unit_value':     unit_val,
                    'total_value':    total_val,
                    'currency':       (li.get('currency') or ca.get('currency') or shipment.declared_currency or 'EUR').upper(),
                    'origin_country': (li.get('origin_country') or 'DE').upper(),
                    'hs_code':        (li.get('customs_number') or '').strip(),
                    'weight_per_unit': w_per_unit,
                    'weight_total':    round(w_per_unit * qty, 3),
                    'weight_auto':     is_auto,
                })
            _reason_map = {'Commercial': 'Sale', 'Gift': 'Gift', 'Personal': 'Gift', 'Return': 'Return', 'Claim': 'Other'}
            customs_display = {
                'incoterm':      ca.get('incoterm') or 'DAP',
                'currency':      (ca_lines[0].get('currency') or shipment.declared_currency or 'EUR').upper(),
                'reason':        _reason_map.get(shipment.export_reason, 'Sale'),
                'invoice_total': round(sum(l['total_value'] for l in disp_lines), 2),
                'lines':         disp_lines,
            }

        # ── Raw API data ───────────────────────────────────────────────────────
        def _to_str(val, limit=4000):
            if val is None:
                return ""
            if isinstance(val, (dict, list)):
                return _json.dumps(val, ensure_ascii=False, indent=2)[:limit]
            return str(val)[:limit]

        # Статуси для ручної зміни (виключаємо DRAFT — для нього є окрема форма)
        status_choices = [
            (v, l) for v, l in Shipment.Status.choices
            if v != Shipment.Status.DRAFT
        ]

        # ── Запропонувати запам'ятати упаковку: товари без неї або більша місткість ─
        suggest_packaging = []
        if order and request.user.has_perm("shipping.add_productpackaging"):
            from .services.packaging import learn_plan
            try:
                suggest_packaging = [
                    {"sku": c["sku"], "product_name": c["name"], "qty": c["qty_per_box"],
                     "dims": c["dims"]}
                    for c in learn_plan(shipment)
                ]
            except Exception:
                logger.warning("learn_plan failed for shipment %s", shipment.pk, exc_info=True)

        from sales.models import SalesSettings as _SS
        _sales_cfg = _SS.get()
        _save_labels_url = reverse(
            "admin:shipping_shipment_save_labels_to_docs", args=[shipment.pk]
        )

        # Sender display: for outbound (has order) fall back to carrier data;
        # for manual/inbound tracking only use explicitly stored fields.
        _c = shipment.carrier
        if order:
            _sv_sender = {
                "name":    shipment.sender_name    or (_c.sender_name    if _c else ""),
                "company": shipment.sender_company or (_c.sender_company if _c else ""),
                "street":  shipment.sender_street  or (_c.sender_street  if _c else ""),
                "city":    shipment.sender_city    or (_c.sender_city    if _c else ""),
                "zip":     shipment.sender_zip     or (_c.sender_zip     if _c else ""),
                "country": shipment.sender_country or (_c.sender_country if _c else ""),
                "phone":   shipment.sender_phone   or (_c.sender_phone   if _c else ""),
                "email":   shipment.sender_email   or (_c.sender_email   if _c else ""),
            }
        else:
            _sv_sender = {
                "name":    shipment.sender_name,
                "company": shipment.sender_company,
                "street":  shipment.sender_street,
                "city":    shipment.sender_city,
                "zip":     shipment.sender_zip,
                "country": shipment.sender_country,
                "phone":   shipment.sender_phone,
                "email":   shipment.sender_email,
            }

        ct = shipment.carrier.carrier_type if shipment.carrier else ""
        _tracking_url = self._carrier_tracking_url(ct, shipment.tracking_number or "")

        # ── Jumingo order details (parsed from raw_response if it's an orders response) ──
        jumingo_order = None
        rv = shipment.raw_response or {}
        if isinstance(rv, dict) and "documents" in rv:
            docs      = rv.get("documents") or {}
            shipm_lst = rv.get("shipments") or []
            labels    = docs.get("labels") or {}
            invoices  = docs.get("invoices") or []
            confirms  = docs.get("confirmations") or []
            pcard     = rv.get("paymentCreditcardNumber") or ""
            tax_net   = rv.get("taxNet") or rv.get("subtotal")
            tax_amt   = rv.get("tax")
            gross     = rv.get("gross")
            jumingo_order = {
                "internal_number":  rv.get("orderNumber", ""),       # B-260519V9KM
                "order_number":     docs.get("orderNumber", ""),      # 260519V9KM
                "created":          rv.get("created", ""),
                "modified":         rv.get("modified", ""),
                "payment_method":   rv.get("paymentMethod", ""),
                "payment_date":     rv.get("paymentDate", "")[:10] if rv.get("paymentDate") else "",
                "payment_card":     pcard,
                "currency":         rv.get("currency", "EUR"),
                "gross":            gross,
                "tax_net":          tax_net,
                "tax":              tax_amt,
                "labels":           list(labels.values()),
                "invoices":         invoices,
                "confirmations":    confirms,
                "shipments":        [
                    {"number": s.get("orderShipmentNumber", ""),
                     "tracking": s.get("trackingNumber", ""),
                     "content":  s.get("shipmentContent", "")}
                    for s in shipm_lst
                ],
                "account_owner":    rv.get("accountOwner", ""),
            }

        # ── UPS Void: чи можна скасувати в UPS і коли скасовано (рядок UPS_VOID у нотатках) ──
        ups_void_id = self._ups_void_id(shipment)
        ups_void_info = None
        _vm = _re.search(r'UPS_VOID \| ([^|\n]+?) \| ID:(\S+)', notes)
        if _vm:
            ups_void_info = {'at': _vm.group(1).strip(), 'id': _vm.group(2)}

        # A4 label URL (only if GIF source exists)
        import os as _os
        from django.conf import settings as django_settings
        _label_a4_url = ''
        if shipment.label_url:
            _gif_rel  = shipment.label_url.lstrip('/media/').rsplit('.', 1)[0] + '.gif'
            _gif_path = _os.path.join(django_settings.MEDIA_ROOT, _gif_rel)
            if _os.path.exists(_gif_path):
                _label_a4_url = reverse('admin:shipping_shipment_label_a4', args=[shipment.pk])

        # For Jumingo: always route label download through base64 proxy view
        _label_display_url = shipment.label_url or ""
        if is_jumingo and shipment.jumingo_order_number:
            _lbl_filename = (
                (_label_display_url.split("/")[-1] if _label_display_url else "")
                or f"label-{shipment.jumingo_order_number}.pdf"
            )
            _label_display_url = reverse(
                "admin:shipping_shipment_jumingo_doc",
                args=[shipment.pk, "label", _lbl_filename],
            )

        # 📥 Вхідна посилка: закупівля, що в ній, і чи пора оприбуткувати
        incoming_info = None
        if shipment.direction == Shipment.IN and shipment.purchase_order_id:
            po = shipment.purchase_order
            incoming_info = {
                "po": po, "url": reverse("admin:inventory_purchaseorder_change", args=[po.pk]),
                "lines": [{"sku": (l.product.sku if l.product else l.external_sku) or l.description,
                           "ordered": l.qty_ordered, "received": l.qty_received}
                          for l in po.lines.select_related("product").order_by("pk")[:30]],
                "to_receive": shipment.status == Shipment.Status.DELIVERED
                              and po.status not in ("received", "cancelled"),
            }

        # 🤖 Агент відправки: що далі після оформлення (друк, «Відправлено», лист клієнту, наступне замовлення)
        from labels_app.views import label_context
        try:
            from .services.ship_advice import after_booking
            agent_next = after_booking(shipment, request.user)
        except Exception:  # noqa: BLE001 — сторінка відправлення працює й без панелі
            logger.warning("after_booking failed for shipment %s", shipment.pk, exc_info=True)
            agent_next = None

        return render(request, "admin/shipping/shipment_detail.html", {
            **self.admin_site.each_context(request),
            "shipment":                  shipment,
            "order":                     order,
            "sv_sender":                 _sv_sender,
            "timeline":                  timeline,
            "show_timeline":             show_timeline,
            "actions":                   actions,
            "status_choices":            status_choices,
            "carrier_tracking":          carrier_tracking,
            "pickup_info":               pickup_info,
            "ups_void_id":               ups_void_id,
            "ups_void_info":             ups_void_info,
            "customs_display":           customs_display,
            "raw_request":               _to_str(shipment.raw_request),
            "raw_response":              _to_str(shipment.raw_response),
            "suggest_packaging":         suggest_packaging,
            "title":                     (f"📥 Посилка #{shipment.pk} — {shipment.sender_company}"
                                          if shipment.direction == Shipment.IN else
                                          f"Відправлення #{shipment.pk} — {shipment.recipient_name}"),
            "auto_save_labels_to_server": _sales_cfg.auto_save_labels_to_server,
            "save_labels_url":           _save_labels_url,
            "tracking_url":              _tracking_url,
            "jumingo_order":             jumingo_order,
            "label_display_url":         _label_display_url,
            "print_info":                self._print_info(shipment),
            "packing_list":              self._shipment_packing_list(shipment),
            "can_change_shipment":       self.has_change_permission(request, shipment),
            "label_a4_url":              _label_a4_url,
            "shop_confirm":              self._shop_confirm_context(shipment),
            "abd":                       self._ups_abd_context(request, shipment),
            "parcel":                    self._parcel_context(shipment, request),
            "agent_next":                agent_next,
            "ship_mail":                 ship_mail,
            # вікно листа — одне на сторінку: для кнопки в «⚡ Дії» і кроку 3 агента
            "mail_modal_url":            ((ship_mail or {}).get("url")
                                          or ((agent_next or {}).get("mail") or {}).get("url") or ""),
            "mail_modal_sent":           ((ship_mail or {}).get("sent")
                                          or ((agent_next or {}).get("mail") or {}).get("sent")),
            "incoming_info":             incoming_info,
            **(label_context() if agent_next else {}),
        })

    # ── Створення SalesOrder з відправлення ──────────────────────────────────

    def create_order_from_shipment_view(self, request, shipment_id):
        """Create a SalesOrder from a shipment that has no linked order."""
        from django.utils import timezone as _tz
        from sales.models import SalesOrder

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if shipment.order_id:
            messages.warning(request, "Відправлення вже прив'язане до замовлення.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        carrier_name = ""
        if shipment.carrier:
            ct = shipment.carrier.carrier_type.upper()
            carrier_name = ct if ct in ("DHL", "UPS", "FEDEX") else shipment.carrier.name

        order_number = f"SHIP-{shipment.pk}"
        source = "manual"

        # Ensure unique order_number within source
        suffix = 0
        while SalesOrder.objects.filter(source=source, order_number=order_number).exists():
            suffix += 1
            order_number = f"SHIP-{shipment.pk}-{suffix}"

        shipped_at = None
        if shipment.submitted_at:
            shipped_at = shipment.submitted_at.date()

        # Always create with 'processing' so status transition to 'shipped' fires
        # the inventory signal correctly (signal only fires on transitions, not creation).
        order = SalesOrder(
            source=source,
            order_number=order_number,
            order_date=_tz.now().date(),
            status="processing",
            client=shipment.recipient_company or shipment.recipient_name,
            contact_name=shipment.recipient_name,
            email=shipment.recipient_email or "",
            phone=shipment.recipient_phone or "",
            addr_street=shipment.recipient_street or "",
            addr_city=shipment.recipient_city or "",
            addr_zip=shipment.recipient_zip or "",
            addr_country=shipment.recipient_country or "",
            ship_name=shipment.recipient_name,
            ship_company=shipment.recipient_company or "",
            shipping_courier=carrier_name,
            tracking_number=shipment.tracking_number or "",
            shipped_at=shipped_at,
            shipping_cost=shipment.carrier_price or 0,
            shipping_currency=shipment.carrier_currency or "EUR",
        )
        order.save()

        shipment.order = order
        shipment.save(update_fields=["order"])

        messages.success(
            request,
            f"✅ Замовлення {order.order_number} створено і прив'язано до відправлення.",
        )
        messages.warning(
            request,
            "⚠️ Додайте рядки товарів (SKU + кількість), а потім змініть статус на "
            "«Відправлено» — тільки тоді відбудеться списання зі складу.",
        )
        return redirect(reverse("admin:sales_salesorder_change", args=[order.pk]))

    # ── Синхронізація статусу замовлення ─────────────────────────────────────

    def sync_order_view(self, request, shipment_id):
        """
        Синхронізує статус SalesOrder зі статусом відправлення.
        Якщо carrier_status_label показує доставку — форсово оновлює і Shipment.
        """
        from shipping.services.tracking_engine import track_with_fallback

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order = shipment.order

        # Якщо shipment вже delivered — просто синхронізуємо замовлення
        if shipment.status == "delivered":
            if not order:
                messages.info(request, "ℹ️ Відправлення доставлено. Замовлення не прив'язано.")
                return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))
            if order.status == "delivered":
                messages.info(request, "ℹ️ Замовлення вже має статус «Доставлено».")
                return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))
            update_fields = ["status"]
            order.status = "delivered"
            if not order.delivered_at:
                order.delivered_at = timezone.now()
                update_fields.append("delivered_at")
            order.save(update_fields=update_fields)
            messages.success(
                request,
                f"✅ Замовлення {order.order_number} оновлено до «Доставлено».",
            )
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        # Carrier показує "Delivered" але Shipment ще не оновлено — запускаємо трекінг
        carrier_label = (shipment.carrier_status_label or "").lower()
        # Також перевіряємо raw_response (на випадок якщо carrier_status_label порожній)
        raw_prog_class = ""
        if isinstance(shipment.raw_response, dict):
            raw_prog_class = (
                shipment.raw_response.get("tracking", {})
                .get("progress", {}).get("class", "")
            )
        is_carrier_delivered = (
            "delivered" in carrier_label
            or "доставлено" in carrier_label
            or raw_prog_class == "completed"
        )
        if is_carrier_delivered:
            changed, log_entries = track_with_fallback(shipment)
            shipment.refresh_from_db()
            if shipment.status == "delivered":
                order_num = order.order_number if order else f"#{shipment.pk}"
                messages.success(
                    request,
                    f"✅ Трекінг оновлено + замовлення {order_num} синхронізовано.",
                )
            else:
                # Трекінг не зміг оновити — форсово встановлюємо delivered
                shipment.status = "delivered"
                shipment.carrier_delayed = False
                shipment.save(update_fields=["status", "carrier_delayed"])
                if order:
                    update_fields = ["status"]
                    order.status = "delivered"
                    if not order.delivered_at:
                        order.delivered_at = timezone.now()
                        update_fields.append("delivered_at")
                    order.save(update_fields=update_fields)
                    messages.success(
                        request,
                        f"✅ Статус примусово оновлено: відправлення + замовлення {order.order_number} → Доставлено.",
                    )
                else:
                    messages.success(request, "✅ Відправлення оновлено → Доставлено.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        messages.warning(
            request,
            f"⚠️ Відправлення #{shipment.pk} ще не доставлено "
            f"(статус: {shipment.get_status_display()}, перевізник: '{shipment.carrier_status_label or '—'}').",
        )
        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

    # ── Зберегти упаковку з параметрів відправлення ──────────────────────────

    def parse_address_view(self, request):
        """POST JSON {text, msg?, ai?} → поля отримувача з тексту («📋 Вставити адресу» у формі, «📦 Відправлення» з
        виділеного в листі) — `services.address_paste.parse`. Нічого не зберігає. Право — створювати або змінювати
        відправлення; лист — лише з власної скриньки людини (інакше без листа)."""
        import json as _json
        from django.http import JsonResponse
        from .services import address_paste
        if request.method != "POST":
            response = JsonResponse({"ok": False, "error": "Лише POST"}, status=405)
            response["Allow"] = "POST"
            return response
        if not (self.has_add_permission(request) or self.has_change_permission(request)):
            return JsonResponse({"ok": False, "error": "Немає права створювати відправлення"}, status=403)
        try:
            data = _json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        text = str(data.get("text") or "")
        message = None
        pk = str(data.get("msg") or "").strip()
        if pk.isdigit():
            try:
                from email_assistant.models import EmailMessage
                message = EmailMessage.objects.filter(pk=int(pk), account__user=request.user).first()
            except ImportError:
                message = None
        result = address_paste.parse(text, request.user, message=message, use_ai=data.get("ai", True) is not False)
        return JsonResponse({"ok": True, **result})

    def save_packaging_view(self, request, shipment_id):
        """POST: запам'ятовує упаковку цієї посилки для товарів замовлення
        (`services.packaging.learn`): коробку й скільки одиниць у неї вмістилось."""
        from django.db import transaction
        from django.http import JsonResponse
        from .services.packaging import learn
        if request.method != "POST":
            return JsonResponse({"error": "POST required"}, status=405)
        if not request.user.has_perm("shipping.add_productpackaging"):
            return JsonResponse({"error": "Немає права додавати упаковку товарів"}, status=403)

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if not shipment.order:
            return JsonResponse({"error": "Немає замовлення"}, status=400)

        with transaction.atomic():
            created = learn(shipment)
        if not created:
            return JsonResponse({"ok": True, "created": [],
                                 "msg": "Minerva вже знає цю упаковку для всіх товарів"})
        return JsonResponse({"ok": True, "created": created,
                             "msg": f"Створено {len(created)} запис(ів) упаковки"})

    def label_a4_view(self, request, shipment_id):
        """GET — generate A4 PDF from stored UPS GIF label and return inline."""
        import os as _os
        import base64 as _b64_mod
        from django.conf import settings as django_settings
        from django.http import HttpResponse
        from shipping.ups_client import _gif_label_to_a4_pdf

        try:
            shipment = Shipment.objects.get(pk=shipment_id)
        except Shipment.DoesNotExist:
            return HttpResponse('Відправку не знайдено', status=404)

        if not shipment.label_url:
            return HttpResponse('Мітка відсутня', status=404)

        # Derive GIF path: same base name as PDF label but .gif extension
        label_media_rel = shipment.label_url.lstrip('/media/')
        gif_rel  = label_media_rel.rsplit('.', 1)[0] + '.gif'
        gif_path = _os.path.join(django_settings.MEDIA_ROOT, gif_rel)

        if not _os.path.exists(gif_path):
            return HttpResponse(
                'GIF-джерело недоступне для цієї відправки.\n'
                'Ця функція працює для відправок, створених після оновлення системи.',
                status=404,
                content_type='text/plain; charset=utf-8',
            )

        with open(gif_path, 'rb') as f:
            gif_b64 = _b64_mod.b64encode(f.read()).decode()

        # кілька коробок — кожна етикетка на своїй сторінці (0 — кількість за пропорціями GIF)
        pdf_b64  = _gif_label_to_a4_pdf(gif_b64, parts=len([t for t in shipment.package_tracking or [] if t]) or 0)
        pdf_bytes = _b64_mod.b64decode(pdf_b64)

        tracking = shipment.tracking_number or str(shipment_id)
        filename = f'label_a4_{tracking}.pdf'
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response

    def save_labels_to_docs_view(self, request, shipment_id):
        """POST — saves shipping PDFs into media/orders/{source}/{order_number}/.

        For Jumingo: downloads base64 PDF from API (label/invoice/confirmation).
        For others:  copies from local media paths (label_url / customs_url).

        POST params:
          doc_type — optional: label | invoice | orderconfirmation | confirmation
                     (if omitted for Jumingo, saves all available documents)
        """
        from django.http import JsonResponse
        if request.method != "POST":
            return JsonResponse({"error": "POST only"}, status=405)

        from sales.models import SalesSettings
        cfg = SalesSettings.get()
        if not cfg.auto_save_labels_to_server:
            return JsonResponse({"ok": False, "reason": "disabled"})

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order = shipment.order
        if not order:
            return JsonResponse({"error": "Немає замовлення"}, status=400)

        from pathlib import Path as _P
        from django.conf import settings as _s

        dest_dir = _P(str(_s.MEDIA_ROOT)) / 'orders' / (order.source or 'manual') / order.order_number
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved, errors = [], []

        # ── Jumingo: decode base64 from API ──────────────────────────────────
        if shipment.jumingo_order_number:
            import base64 as _b64
            doc_type = request.POST.get("doc_type", "").strip()
            service = get_service(shipment.carrier)
            if not service:
                return JsonResponse({"ok": False, "errors": ["Jumingo service not configured"]})
            try:
                docs_data = service.get_order_documents(shipment.jumingo_order_number)
            except Exception as e:
                return JsonResponse({"ok": False, "errors": [f"Jumingo API: {e}"]})

            def _write(b64, name):
                try:
                    (_P(str(dest_dir)) / name).write_bytes(_b64.b64decode(b64))
                    saved.append(name)
                except Exception as exc:
                    errors.append(f"{name}: {exc}")

            want_label = not doc_type or doc_type == "label"
            want_inv   = not doc_type or doc_type == "invoice"
            want_conf  = not doc_type or doc_type in ("orderconfirmation", "confirmation")

            if want_label:
                labels = docs_data.get("labels") or {}
                for v in (labels.values() if isinstance(labels, dict) else labels):
                    if isinstance(v, dict) and v.get("file"):
                        _write(v["file"], v.get("name") or f"label-{shipment.jumingo_order_number}.pdf")

            if want_inv:
                for item in (docs_data.get("invoices") or []):
                    if isinstance(item, dict) and item.get("file"):
                        _write(item["file"], item.get("name") or f"invoice-{shipment.jumingo_order_number}.pdf")

            if want_conf:
                for item in (docs_data.get("confirmations") or []):
                    if isinstance(item, dict) and item.get("file"):
                        _write(item["file"], item.get("name") or f"confirmation-{shipment.jumingo_order_number}.pdf")

            return JsonResponse({"ok": True, "saved": saved, "errors": errors,
                                 "order_number": order.order_number})

        # ── Non-Jumingo: copy from local media paths ──────────────────────────
        import shutil
        media_url = _s.MEDIA_URL.rstrip('/')
        for url_attr in ('label_url', 'customs_url'):
            url = getattr(shipment, url_attr, '') or ''
            if not url:
                continue
            if url.startswith('/media/'):
                rel = url[7:]
            elif url.startswith(media_url + '/'):
                rel = url[len(media_url) + 1:]
            else:
                errors.append(f"{url_attr}: external URL, cannot copy")
                continue
            src = _P(str(_s.MEDIA_ROOT)) / rel
            if not src.exists():
                errors.append(f"{url_attr}: file not found ({src.name})")
                continue
            dest = _P(str(dest_dir)) / src.name
            try:
                shutil.copy2(str(src), str(dest))
                saved.append(src.name)
            except Exception as exc:
                errors.append(f"{url_attr}: {exc}")

        return JsonResponse({"ok": True, "saved": saved, "errors": errors,
                             "order_number": order.order_number})

    # ── Ручна зміна статусу ───────────────────────────────────────────────────

    def set_status_view(self, request, shipment_id):
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        valid = {v for v, _ in Shipment.Status.choices if v != Shipment.Status.DRAFT}
        new_status = request.POST.get("new_status", "").strip()

        if new_status not in valid:
            messages.error(request, "❌ Невірний статус.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        old_label = shipment.get_status_display()
        shipment.status = new_status
        shipment.save(update_fields=["status"])

        # Синхронізуємо SalesOrder
        order = shipment.order
        order_fields = []
        if order:
            if new_status == "delivered" and order.status != "delivered":
                order.status = "delivered"
                order_fields.append("status")
                if not order.delivered_at:
                    order.delivered_at = timezone.now()
                    order_fields.append("delivered_at")
            elif new_status == "in_transit" and order.status in ("received", "processing"):
                order.status = "shipped"
                order_fields.append("status")
                if not order.shipped_at:
                    order.shipped_at = timezone.now().date()
                    order_fields.append("shipped_at")
            elif new_status == "label_ready":
                # label_ready = наклейка надрукована, кур'єр ще не забрав → «В обробці»; інтернет-магазин може
                # хотіти «Відправлено» одразу (shop/label_status.py)
                from shop.label_status import after_label
                after_label(order, order_fields)
            if order_fields:
                order.save(update_fields=order_fields)

        new_label = shipment.get_status_display()
        messages.success(
            request,
            f"✅ Статус змінено вручну: {old_label} → {new_label}"
            + (f" · Замовлення {order.order_number} теж оновлено." if order_fields else ""),
        )
        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

    # ── Print All Documents ───────────────────────────────────────────────────

    @staticmethod
    def _print_info(shipment) -> dict:
        """Що піде в «🖨️ Друкувати всі документи»: митниця, скільки примірників інвойсу, чи пішов він електронно."""
        from .services import carrier_docs
        try:
            return {'customs': carrier_docs.needs_customs(shipment), 'copies': carrier_docs.invoice_copies(shipment),
                    'paperless': carrier_docs.paperless(shipment)}
        except Exception:  # noqa: BLE001 — лише підказка
            return {}

    def notify_customer_view(self, request, shipment_id):
        """✉️ Лист отримувачу посилки без замовлення (ship_advice.parcel_mail_*): GET — JSON шаблону листа
        («Текст листа клієнту» налаштувань сповіщень) + етикетка, POST {to, cc, subject, body, attach_label} —
        надіслати. Лише з правом змінювати відправлення. Посилка із замовленням — лист замовлення (sales)."""
        import json as _json
        from django.http import JsonResponse
        from .services import ship_advice
        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if request.method not in ("GET", "POST"):
            r = JsonResponse({"ok": False, "error": "Method not allowed"}, status=405)
            r["Allow"] = "GET, POST"
            return r
        if not self.has_change_permission(request, shipment):
            return JsonResponse({"ok": False, "error": "Немає права змінювати відправлення"}, status=403)
        if shipment.order_id:
            return JsonResponse({"ok": False, "error": "Посилка із замовленням — лист у картці замовлення"}, status=400)
        why = ship_advice.parcel_mail_blocked(shipment)
        if why:
            return JsonResponse({"ok": False, "error": why}, status=403)
        from config.models import NotificationSettings
        from sales.admin import _mail_from, _mail_html
        ns = NotificationSettings.get()
        found = ship_advice.label_file(shipment)
        if request.method == "GET":
            ctx = ship_advice.parcel_mail_context(shipment)

            def _render(tpl):
                try:
                    return (tpl or "").format(**ctx)
                except (KeyError, IndexError, ValueError):
                    return tpl or ""
            body_eu = _render(ns.customer_notify_body)
            body_noneu = _render(getattr(ns, "customer_notify_body_noneu", "") or ns.customer_notify_body)
            country = (shipment.recipient_country or "").strip().upper()
            is_eu = country in ship_advice.eu()
            return JsonResponse({
                "ok": True, "to": shipment.recipient_email.strip(),
                "cc": (getattr(ns, "customer_notify_cc", "") or "").strip(),
                "subject": _render(ns.customer_notify_subject),
                "body": body_eu if is_eu else body_noneu, "body_eu": body_eu, "body_noneu": body_noneu,
                "is_eu": is_eu, "country": country, "auto": False,
                "label": {"name": found[1]} if found else None,
                **_mail_from(ns, "ship"),
            })
        try:
            data = _json.loads(request.body or b"{}")
        except ValueError:
            data = {}
        to = (data.get("to") or "").strip()
        subject = (data.get("subject") or "").strip()
        body = (data.get("body") or "").strip()
        if not to:
            return JsonResponse({"ok": False, "error": "Не вказано отримувача (Кому)"})
        if not subject:
            return JsonResponse({"ok": False, "error": "Не вказано тему листа"})
        attachments = []
        if data.get("attach_label"):
            if not found:
                return JsonResponse({"ok": False, "error": "Файл етикетки не знайдено — зніміть галочку «Етикетка»"})
            with open(found[0], "rb") as fh:
                attachments.append({"name": found[1], "content": fh.read(), "content_type": found[2]})
        try:
            from dashboard import customer_mail
            customer_mail.send(ns, "ship", [to], subject, body, _mail_html(body),
                               cc=customer_mail.cc_list(data.get("cc") or ""), attachments=attachments)
        except Exception as e:  # noqa: BLE001 — помилку SMTP показуємо у вікні
            return JsonResponse({"ok": False, "error": str(e)})
        Shipment.objects.filter(pk=shipment.pk).update(customer_notified_at=timezone.now())
        return JsonResponse({"ok": True})

    @staticmethod
    def _repair_ups_label(shipment):
        """Стара етикетка UPS з кількома коробками на одній сторінці → по сторінці на коробку
        (`ups_client.repair_label`) і та сама заміна в документах замовлення / локальній папці."""
        if shipment.carrier_id and getattr(shipment.carrier, 'carrier_type', '') != 'ups':
            return
        import os
        from django.conf import settings as _s
        from .ups_client import repair_label
        if repair_label(shipment):
            path = os.path.join(str(_s.MEDIA_ROOT), shipment.label_url[len('/media/'):])
            _copy_shipment_file_to_order_docs(path, shipment)
            _copy_shipment_file_local(path, shipment)

    @staticmethod
    def _shipment_packing_list(shipment):
        """Останній пакувальний лист цього відправлення з PDF (`/packing-lists/`), інакше None."""
        from .models import PackingList
        return (PackingList.objects.filter(shipment=shipment).exclude(pdf_file="")
                .exclude(pdf_file__isnull=True).order_by("-created_at").first())

    def packing_list_print_view(self, request, shipment_id):
        """«🖨️ Пакувальний лист» на сторінці відправлення.
        GET — друк останнього пакувального листа цього відправлення (?file=1 — сам PDF для фрейму);
        POST (право change) — листа ще немає: створює його з даних посилки (як форма /packing-lists/new/,
        `packing_list_service.initial_data`) і одразу відкриває друк."""
        from django.http import FileResponse, HttpResponse
        from django.utils.html import escape as _esc
        from .models import PackingList
        from .services import packing_list_service as svc

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        detail = reverse("admin:shipping_shipment_detail", args=[shipment.pk])
        order = shipment.order
        pl = self._shipment_packing_list(shipment)

        if pl is None:
            if request.method != "POST":
                messages.info(request, "ℹ️ Пакувального листа для цього відправлення ще немає — "
                                       "натисніть «🖨️ Створити й друкувати пакувальний лист».")
                return redirect(detail)
            if not self.has_change_permission(request, shipment):
                messages.error(request, "❌ Немає права змінювати відправлення.")
                return redirect(detail)
            if order is None:
                messages.error(request, "❌ Відправлення без замовлення — пакувальний лист заповніть у «Packing Lists».")
                return redirect(detail)
            form_url = f"{reverse('packing_list_new')}?order={order.pk}&shipment={shipment.pk}"
            data = svc.initial_data(order, shipment.pk)
            errors = svc.parcel_weight_errors(data["parcels"])
            if errors:
                messages.error(request, "❌ Вага нетто перевищує брутто — виправте у формі пакувального листа: "
                                        + "; ".join(errors))
                return redirect(form_url)
            pl = PackingList(sales_order=order, shipment=shipment,
                             number=data["number"] or order.order_number or f"S{shipment.pk}",
                             pl_date=data["pl_date"], ship_to=data["ship_to"], parcels=data["parcels"],
                             signer_name=data["signer_name"], signer_position=data["signer_position"],
                             created_by=request.user)
            pl.save()
            try:
                svc.generate_files(pl)
            except Exception as e:
                logger.exception("Packing list for shipment %s failed", shipment.pk)
                messages.error(request, f"❌ Не вдалося згенерувати пакувальний лист: {e}")
                return redirect(f"/packing-lists/{pl.pk}/edit/")
            if not pl.pdf_file:
                messages.warning(request, f"⚠️ Packing List #{pl.number} створено лише як DOCX "
                                          "(PDF недоступний — немає LibreOffice).")
                return redirect(detail)

        if request.GET.get("file") == "1":
            resp = FileResponse(pl.pdf_file.open("rb"), content_type="application/pdf",
                                filename=f"Packing List_{pl.number}.pdf")
            resp["Content-Disposition"] = f'inline; filename="Packing List_{pl.number}.pdf"'
            resp["X-Frame-Options"] = "SAMEORIGIN"      # сторінка друку показує PDF у своєму фреймі
            return resp
        pdf = f"{request.path}?file=1"
        return HttpResponse(
            "<!doctype html><html><head><meta charset='utf-8'><title>Packing List</title>"
            "<style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%}</style></head>"
            f"<body><iframe id='p' src='{_esc(pdf)}'></iframe><script>"
            "var f=document.getElementById('p');f.addEventListener('load',function(){"
            "setTimeout(function(){try{f.contentWindow.focus();f.contentWindow.print();}catch(e){}},400);});"
            "</script></body></html>", content_type="text/html; charset=utf-8")

    def print_all_view(self, request, shipment_id):
        """
        GET — збирає всі потрібні PDF (етикетка + пак-ліст/інвойс/митна),
        генерує відсутні, об'єднує в один PDF і повертає для друку.
        GET ?debug=1 — повертає HTML-діагностику незалежно від результату.
        """
        import io
        import logging
        from django.http import HttpResponse
        from django.conf import settings as _s
        from pathlib import Path

        _log = logging.getLogger("shipping.print_all")
        debug = request.GET.get("debug") == "1"
        log: list[str] = []  # крок-за-кроком для debug

        EU_COUNTRIES = {
            "AT","BE","BG","CY","CZ","DE","DK","EE","ES","FI",
            "FR","GR","HR","HU","IE","IT","LT","LU","LV","MT",
            "NL","PL","PT","RO","SE","SI","SK",
        }

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order    = shipment.order
        self._repair_ups_label(shipment)
        pdf_paths: list[Path] = []
        errors:    list[str]  = []

        # ?print=1 — сторінка, що одразу відкриває вікно друку для зведеного PDF
        if request.GET.get("print") == "1" and not debug:
            from django.utils.html import escape as _esc
            pdf = request.path + "?" + "&".join(f"{k}={v}" for k, v in request.GET.items() if k != "print")
            return HttpResponse(
                "<!doctype html><html><head><meta charset='utf-8'><title>Print</title>"
                "<style>html,body{margin:0;height:100%}iframe{border:0;width:100%;height:100%}</style></head>"
                f"<body><iframe id='p' src='{_esc(pdf)}'></iframe><script>"
                "var f=document.getElementById('p');f.addEventListener('load',function(){"
                # не PDF (помилки збирання — сторінка діагностики) — показати її замість вікна друку
                "try{var d=f.contentDocument;if(d&&d.contentType&&d.contentType.indexOf('pdf')<0){"
                "location.replace(f.src+(f.src.indexOf('?')<0?'?':'&')+'debug=1');return;}}catch(e){}"
                "setTimeout(function(){try{f.contentWindow.focus();f.contentWindow.print();}catch(e){}},400);});"
                "</script></body></html>", content_type="text/html; charset=utf-8")

        from .services import carrier_docs
        dest_country = (shipment.recipient_country or "").upper()
        # Митниця — коли посилка перетинає кордон ЄС (і для імпорту до нас), не лише за країною отримувача
        is_eu        = not carrier_docs.needs_customs(shipment)
        try:
            copies = max(0, min(int(request.GET.get("copies", "")), 9))
        except ValueError:
            copies = carrier_docs.invoice_copies(shipment)

        log.append(f"shipment={shipment_id} order={order} source={getattr(order,'source','—')} "
                   f"order_no={getattr(order,'order_number','—')} country={dest_country} eu={is_eu}")
        log.append(f"label_url={shipment.label_url!r}  MEDIA_ROOT={_s.MEDIA_ROOT}")
        _log.info("[print_all] %s", log[-2])
        _log.info("[print_all] %s", log[-1])

        # Збираємо кожен тип окремо, потім складаємо в порядку: Етикетка → Митна → Пак-ліст
        doc_label:   Path | None = None
        doc_customs: Path | None = None
        doc_packlist: Path | None = None

        # ── Carrier label ────────────────────────────────────────────────────
        if shipment.label_url:
            _lbl_url = shipment.label_url
            _idx = _lbl_url.find("/media/")
            _lp = Path(_s.MEDIA_ROOT) / (_lbl_url[_idx + 7:] if _idx >= 0 else _lbl_url.lstrip("/"))
            log.append(f"[LBL] url={_lbl_url!r}  path={_lp}  exists={_lp.exists()}")
            _log.info("[print_all] %s", log[-1])
            if _lp.exists():
                doc_label = _lp
                log.append(f"[LBL] found")
            else:
                errors.append(f"Етикетка не знайдена: {_lp}")
                log.append(f"[LBL] NOT FOUND")
        else:
            log.append(f"[LBL] label_url is empty — skipped")

        # ── Customs (non-EU) ─────────────────────────────────────────────────
        if not is_eu:
            _cn_found = False
            # Власний інвойс, переданий в UPS Paperless, має пріоритет (і для відправлень, заброньованих раніше)
            if shipment.use_custom_invoice and shipment.custom_invoice_pdf:
                _cip = Path(shipment.custom_invoice_pdf.path)
                log.append(f"[CN] custom invoice path={_cip}  exists={_cip.exists()}")
                if _cip.exists():
                    doc_customs = _cip
                    _cn_found = True
                    _copy_shipment_file_to_order_docs(str(_cip), shipment)
            if not _cn_found and shipment.customs_url:
                _cu = shipment.customs_url
                _ci = _cu.find("/media/")
                _cp = Path(_s.MEDIA_ROOT) / (_cu[_ci + 7:] if _ci >= 0 else _cu.lstrip("/"))
                log.append(f"[CN] customs_url path={_cp}  exists={_cp.exists()}")
                if _cp.exists():
                    doc_customs = _cp
                    log.append(f"[CN] found from shipment.customs_url")
                    _cn_found = True
            if not _cn_found and order and order.order_number:
                # fallback: DigiKey auto-generated або з папки замовлення
                _cn_name = f"CustomsDeclaration-{order.order_number}.pdf"
                _cn_path = _s.MEDIA_ROOT / "orders" / (order.source or "manual") / order.order_number / _cn_name
                log.append(f"[CN] fallback path={_cn_path}  exists={_cn_path.exists()}")
                if not _cn_path.exists() and order.source == "digikey":
                    try:
                        from sales.doc_generators import generate_customs
                        buf = generate_customs(order)
                        _cn_path.parent.mkdir(parents=True, exist_ok=True)
                        _cn_path.write_bytes(buf.getvalue())
                        log.append(f"[CN] generated OK")
                    except Exception as e:
                        log.append(f"[CN] ERROR: {e}")
                        errors.append(f"Customs: {e}")
                if _cn_path.exists():
                    doc_customs = _cn_path
                    log.append(f"[CN] found fallback")
        else:
            log.append(f"[CN] EU — митна не додається")

        # ── DigiKey Pack List ────────────────────────────────────────────────
        if order and order.source == "digikey" and order.order_number:
            _pl_name = f"DigiKey_PackList_{order.order_number}.pdf"
            _pl_path = _s.MEDIA_ROOT / "orders" / "digikey" / order.order_number / _pl_name
            log.append(f"[PL] path={_pl_path}  exists={_pl_path.exists()}")
            _log.info("[print_all] %s", log[-1])
            if not _pl_path.exists():
                try:
                    from bots.models import DigiKeyConfig
                    from bots.services.digikey import get_marketplace_token, _fetch_marketplace_order
                    from bots.services.digikey_pdf import generate_digikey_packing_list
                    from accounting.models import CompanySettings
                    config    = DigiKeyConfig.get()
                    token     = get_marketplace_token(config)
                    api_order = _fetch_marketplace_order(config, order.order_number, token)
                    cs        = CompanySettings.get()
                    city_zip  = " ".join(filter(None, [cs.addr_zip, cs.addr_city])).strip()
                    supplier  = {"name": cs.name or "", "street": cs.addr_street or "",
                                 "city_zip": city_zip, "country": cs.addr_country or ""}
                    buf = generate_digikey_packing_list(api_order, supplier)
                    _pl_path.parent.mkdir(parents=True, exist_ok=True)
                    _pl_path.write_bytes(buf.getvalue())
                    log.append(f"[PL] generated OK")
                except Exception as e:
                    log.append(f"[PL] ERROR: {e}")
                    _log.exception("[print_all] Pack List generation failed")
                    errors.append(f"Pack List: {e}")
            if _pl_path.exists():
                doc_packlist = _pl_path
                log.append(f"[PL] found")
            else:
                log.append(f"[PL] skipped — file missing")
                errors.append(f"Pack List: файл не знайдено: {_pl_path}")
        else:
            log.append(f"[PL] skipped — not DigiKey (source={getattr(order,'source','—')})")

        # ── Порядок: Етикетка → Митна (copies примірників: на папері — 3, електронно — 1) → Пак-ліст ──
        log.append(f"[CN] copies={copies} paperless={carrier_docs.paperless(shipment)}")
        for _doc in (doc_label, doc_customs, doc_packlist):
            if _doc is None:
                continue
            if _doc is doc_customs and not copies:
                continue
            pdf_paths.append(_doc)      # інвойс — один раз: примірники рахує злиття (у файлі їх може бути вже 3)

        log.append(f"pdf_paths ({len(pdf_paths)}): {[p.name for p in pdf_paths]}")
        log.append(f"errors ({len(errors)}): {errors}")
        _log.info("[print_all] %s", log[-2])
        _log.info("[print_all] %s", log[-1])

        def _debug_html(extra=""):
            rows = "".join(f"<li style='margin:3px 0'>{l}</li>" for l in log)
            resp = HttpResponse(
                f"<html><head><meta charset='utf-8'><style>"
                f"body{{font-family:monospace;font-size:13px;padding:20px;background:#0d1117;color:#c9d1d9}}"
                f"li{{margin:2px 0}}</style></head><body>"
                f"<h2 style='font-family:sans-serif'>🔍 Print-All Debug — shipment #{shipment_id}</h2>"
                f"<ul>{rows}</ul>{extra}</body></html>",
                content_type="text/html; charset=utf-8",
            )
            resp["X-Frame-Options"] = "SAMEORIGIN"     # сторінка ?print=1 показує її у своєму фреймі
            return resp

        if not pdf_paths:
            return _debug_html()

        # ── 4. Merge PDFs ─────────────────────────────────────────────────────
        merged = b""
        pypdf_ok = False
        try:
            from pypdf import PdfWriter, PdfReader
            pypdf_ok = True
            writer = PdfWriter()
            for p in pdf_paths:
                try:
                    reader = PdfReader(str(p))
                    if p is doc_customs:
                        # рівно copies примірників: перевізник віддає то один, то вже три — береться один
                        unit = carrier_docs.copy_pages(reader)
                        for _ in range(copies):
                            for page in reader.pages[:unit]:
                                writer.add_page(page)
                        log.append(f"[MERGE] ✅ {p.name} ({len(reader.pages)} стор., у файлі примірників: "
                                   f"{len(reader.pages) // unit if unit else 0}, друк: {copies} × {unit} стор.)")
                        continue
                    for page in reader.pages:
                        writer.add_page(page)
                    log.append(f"[MERGE] ✅ {p.name} ({len(reader.pages)} стор.)")
                except Exception as e:
                    log.append(f"[MERGE] ❌ {p.name}: {e}")
                    errors.append(f"Merge {p.name}: {e}")
            out_buf = io.BytesIO()
            writer.write(out_buf)
            out_buf.seek(0)
            merged = out_buf.read()
        except ImportError:
            log.append("[MERGE] pypdf not installed — returning first PDF only")
            errors.append("pypdf не встановлено — повертається лише перший PDF")
            merged = pdf_paths[0].read_bytes()

        log.append(f"merged size={len(merged)} bytes  pypdf={pypdf_ok}")
        _log.info("[print_all] %s", log[-1])

        order_no = (order.order_number if order else str(shipment_id))

        # ── 5. debug=1 → завжди показати діагностику ─────────────────────────
        if debug or errors:
            import base64 as _b64
            pdf_b64 = _b64.b64encode(merged).decode() if merged else ""
            embed = (
                f'<br><h3 style="font-family:sans-serif">Попередній перегляд PDF</h3>'
                f'<iframe src="data:application/pdf;base64,{pdf_b64}" '
                f'style="width:100%;height:70vh;border:1px solid #555"></iframe>'
                if pdf_b64 else ""
            )
            return _debug_html(embed)

        response = HttpResponse(merged, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="PrintAll_{order_no}.pdf"'
        # «🖨️ Друкувати всі документи» (?print=1) вбудовує цей PDF у фрейм своєї сторінки: без SAMEORIGIN
        # Django відповідає X-Frame-Options: DENY і браузер показує порожнє вікно друку
        response["X-Frame-Options"] = "SAMEORIGIN"
        return response

    # ── DHL Cancel ───────────────────────────────────────────────────────────

    def dhl_cancel_view(self, request, shipment_id):
        """DELETE /shipments/{trackingNumber} — скасування відправлення DHL."""
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment_id]))

        from .services.dhl import cancel_shipment as dhl_cancel

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if not shipment.tracking_number:
            messages.error(request, "❌ Трекінг-номер відсутній — нічого скасовувати в DHL.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        dhl_carrier = (
            Carrier.objects
            .filter(carrier_type="dhl", is_active=True)
            .exclude(api_key="")
            .order_by("-is_default")
            .first()
        )
        if not dhl_carrier:
            messages.error(request, "❌ Немає активного DHL перевізника з API ключем.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        result = dhl_cancel(dhl_carrier, shipment.tracking_number)

        if result["success"]:
            shipment.status        = Shipment.Status.CANCELLED
            shipment.error_message = f"Скасовано через DHL API. Трекінг: {shipment.tracking_number}"
            shipment.save(update_fields=["status", "error_message"])
            messages.success(request, f"✅ {result['message']} Відправлення #{shipment.pk} → Скасовано.")
        else:
            messages.error(request, f"❌ DHL API: {result['message']}")
            if result.get("url"):
                messages.info(request, f"URL запиту: {result['url']}")

        return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

    # ── Jumingo Cancel ────────────────────────────────────────────────────────

    def jumingo_cancel_view(self, request, shipment_id):
        """DELETE /v1/shipments/{id} — скасування відправлення Jumingo + видалення з Minerva."""
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if not shipment.carrier_shipment_id:
            messages.error(request, "❌ Jumingo Shipment ID відсутній — нічого скасовувати.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        from .services.jumingo import JumingoService
        service = JumingoService(shipment.carrier)
        ok = service.delete_shipment(shipment.carrier_shipment_id)

        order = shipment.order
        if ok:
            shipment.status = Shipment.Status.CANCELLED
            shipment.error_message = f"Скасовано вручну. Jumingo ID: {shipment.carrier_shipment_id}"
            shipment.save(update_fields=["status", "error_message"])
            messages.success(
                request,
                f"✅ Відправлення #{shipment.pk} скасовано на Jumingo і позначено як Скасоване."
            )
        else:
            messages.error(
                request,
                f"❌ Jumingo API повернуло помилку для відправлення {shipment.carrier_shipment_id}. "
                f"Оплачені відправлення не можна видалити через API — скасуй вручну на сайті Jumingo."
            )

        if order:
            return redirect(reverse("admin:sales_salesorder_change", args=[order.pk]))
        return redirect(reverse("admin:shipping_shipment_changelist"))

    # ── Set tracking number manually ─────────────────────────────────────────

    def handover_view(self, request, shipment_id):
        """POST — «🚚 Передано перевізнику» вручну (Übergabe: коли посилку справді забрав перевізник; не етикетка й
        не «передано в API»). Час — Europe/Berlin; порожньо — прибрати. Сайт магазину бачить його як shipped_at."""
        from datetime import datetime as _dt, timedelta as _td
        from zoneinfo import ZoneInfo
        from django.core.exceptions import PermissionDenied
        back = reverse("admin:shipping_shipment_detail", args=[shipment_id]) + "#handover"
        if request.method != "POST":
            return redirect(back)
        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if not self.has_change_permission(request, shipment):
            raise PermissionDenied
        raw = (request.POST.get("handed_over_at") or "").strip()
        if not raw:
            shipment.handed_over_at, shipment.handed_over_source = None, ""
            shipment.save(update_fields=["handed_over_at", "handed_over_source"])
            messages.success(request, "Час передачі перевізнику прибрано.")
            return redirect(back)
        try:
            when = _dt.fromisoformat(raw[:16]).replace(tzinfo=ZoneInfo("Europe/Berlin"))
        except ValueError:
            messages.error(request, "❌ Не вдалося прочитати дату й час.")
            return redirect(back)
        if when > timezone.now() + _td(minutes=10):
            messages.error(request, "❌ Передача перевізнику не може бути в майбутньому.")
            return redirect(back)
        shipment.handed_over_at, shipment.handed_over_source = when, "manual"
        shipment.save(update_fields=["handed_over_at", "handed_over_source"])
        messages.success(request, f"🚚 Передано перевізнику: {timezone.localtime(when):%d.%m.%Y %H:%M}.")
        return redirect(back)

    def set_tracking_view(self, request, shipment_id):
        """POST — зберігає трекінг-номер вручну і оновлює статус відправлення."""
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        import re as _re
        from django.core.exceptions import PermissionDenied
        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if not self.has_change_permission(request, shipment):
            raise PermissionDenied
        tn = (request.POST.get("tracking_number") or "").strip()

        if not tn:
            messages.error(request, "❌ Трекінг-номер не може бути порожнім.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        old_tn = (shipment.tracking_number or "").strip()
        update_fields = ["tracking_number"]
        shipment.tracking_number = tn
        if "package_tracking" in request.POST:       # номери коробок: по одному в рядку / через кому
            boxes = []
            for t in _re.split(r"[\s,;]+", request.POST.get("package_tracking") or ""):
                if t and t.upper() not in {b.upper() for b in boxes}:
                    boxes.append(t)
            shipment.package_tracking = boxes if len(boxes) > 1 else []
            update_fields.append("package_tracking")

        # Якщо статус draft/submitted — переводимо в label_ready
        if shipment.status in (Shipment.Status.DRAFT, Shipment.Status.SUBMITTED):
            shipment.status = Shipment.Status.LABEL_READY
            update_fields.append("status")

        shipment.save(update_fields=update_fields)

        # Копіюємо TN на SalesOrder (замінюємо якщо попередній від скасованого відправлення або це був номер
        # цього ж відправлення, якого більше не має жодна інша посилка)
        order = shipment.order
        if order:
            own_old = (old_tn and old_tn != tn and (order.tracking_number or "").strip() == old_tn
                       and not order.shipments.exclude(pk=shipment.pk).exclude(status=Shipment.Status.CANCELLED)
                       .filter(tracking_number=old_tn).exists())
            if own_old or _should_set_order_tn(order, tn):
                order.tracking_number = tn
                order.save(update_fields=["tracking_number"])

        messages.success(request, f"✅ Трекінг-номер збережено: {tn}")
        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

    # ── Set Jumingo shipment ID manually ─────────────────────────────────────

    def set_jumingo_id_view(self, request, shipment_id):
        """POST — зберігає carrier_shipment_id вручну для підключення до Jumingo API."""
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        jumingo_id = (request.POST.get("carrier_shipment_id") or "").strip()

        if not jumingo_id:
            messages.error(request, "❌ Jumingo Shipment ID не може бути порожнім.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        shipment.carrier_shipment_id = jumingo_id
        shipment.save(update_fields=["carrier_shipment_id"])
        messages.success(request, f"✅ Jumingo ID підключено: {jumingo_id}")
        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

    # ── Клонування відправлення (для повторної відправки після скасування) ────

    def clone_view(self, request, shipment_id):
        """POST — клонує відправлення в новий DRAFT, зберігаючи дані одержувача,
        параметри посилки і митну декларацію. Перенаправляє на редагування нового чернетки."""
        if request.method != "POST":
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment_id]))

        orig = get_object_or_404(Shipment, pk=shipment_id)

        clone = Shipment(
            order             = orig.order,
            carrier           = orig.carrier,
            status            = Shipment.Status.DRAFT,
            # Отримувач
            recipient_name    = orig.recipient_name,
            recipient_company = orig.recipient_company,
            recipient_street  = orig.recipient_street,
            recipient_city    = orig.recipient_city,
            recipient_zip     = orig.recipient_zip,
            recipient_state   = orig.recipient_state,
            recipient_country = orig.recipient_country,
            recipient_phone   = orig.recipient_phone,
            recipient_email   = orig.recipient_email,
            # Параметри посилки
            weight_kg         = orig.weight_kg,
            length_cm         = orig.length_cm,
            width_cm          = orig.width_cm,
            height_cm         = orig.height_cm,
            description       = orig.description,
            export_reason     = orig.export_reason,
            declared_value    = orig.declared_value,
            declared_currency = orig.declared_currency,
            insurance_type    = orig.insurance_type,
            reference         = orig.reference,
            ups_billing         = orig.ups_billing,
            ups_billing_account = orig.ups_billing_account,
            ups_billing_postal  = orig.ups_billing_postal,
            ups_billing_country = orig.ups_billing_country,
            ups_duties_billing  = orig.ups_duties_billing,
            ups_duties_account  = orig.ups_duties_account,
            ups_duties_postal   = orig.ups_duties_postal,
            ups_duties_country  = orig.ups_duties_country,
            ups_payer_addresses = orig.ups_payer_addresses,
            # Митна декларація
            customs_articles  = orig.customs_articles,
            # Автор
            created_by        = request.user,
        )
        clone.save()

        messages.success(
            request,
            f"✅ Створено нове відправлення #{clone.pk} на основі #{orig.pk}. "
            f"Перевірте дані та виправте митну декларацію за потреби."
        )
        return redirect(reverse("admin:shipping_shipment_edit_draft", args=[clone.pk]))

    # ── Jumingo Confirm (preview before API call) ─────────────────────────────

    def jumingo_confirm_view(self, request, shipment_id):
        """GET — показує preview даних перед відправкою на Jumingo API.
           POST — виконує create_shipment() + patch_tariff()."""
        from datetime import date, timedelta
        from .services.jumingo import JumingoService

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if not shipment.selected_tariff_id:
            messages.error(request, "❌ Спочатку оберіть тариф.")
            return redirect(reverse("admin:shipping_shipment_rates", args=[shipment.pk]))

        service = JumingoService(shipment.carrier)

        # ── POST: виконати відправку ──────────────────────────────────────────
        if request.method == "POST":
            old_preview_id = shipment.carrier_shipment_id
            full_result = service.create_shipment(shipment)

            if full_result.success and full_result.carrier_shipment_id:
                shipment.carrier_shipment_id = full_result.carrier_shipment_id
                shipment.save(update_fields=["carrier_shipment_id"])
                if old_preview_id and old_preview_id != full_result.carrier_shipment_id:
                    service.delete_shipment(old_preview_id)
                if shipment.carrier:
                    request.session.pop(f"jumingo_preview_{shipment.carrier.pk}", None)
            else:
                messages.error(
                    request,
                    f"❌ Jumingo API: {full_result.error_message or 'невідома помилка'}"
                )
                return redirect(reverse("admin:shipping_shipment_jumingo_confirm", args=[shipment.pk]))

            # PATCH тариф — дата/час з форми або наступний робочий день
            pickup_date_str = request.POST.get("pickup_date", "").strip()
            pickup_min_time = request.POST.get("pickup_min_time", "09:00:00").strip() or "09:00:00"
            pickup_max_time = request.POST.get("pickup_max_time", "18:00:00").strip() or "18:00:00"
            # Validate/fallback pickup_date
            try:
                pickup_date = date.fromisoformat(pickup_date_str)
                if pickup_date < date.today():
                    raise ValueError("past date")
            except (ValueError, TypeError):
                pickup_date = date.today() + timedelta(days=1)
                while pickup_date.weekday() >= 5:
                    pickup_date += timedelta(days=1)
            result = service.patch_tariff(
                shipment.carrier_shipment_id,
                shipment.selected_tariff_id,
                pickup_date.strftime("%Y-%m-%d"),
                pickup_min_time=pickup_min_time,
                pickup_max_time=pickup_max_time,
            )
            if not result.get("success"):
                messages.warning(
                    request,
                    f"⚠️ Тариф збережено в Minerva, але PATCH до Jumingo не вдався: "
                    f"{result.get('error', '')}. Оберіть тариф вручну на Jumingo."
                )
            else:
                messages.success(
                    request,
                    f"✅ Відправлення створено на Jumingo: {shipment.carrier_service} "
                    f"— {shipment.carrier_price} EUR"
                )
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        # ── GET: показати preview ─────────────────────────────────────────────
        payload = service._build_payload(shipment)
        customs = payload.get("customs_invoice")

        # ── Перевірка відповідності ваги (митні артикули + вага порожніх коробок, якщо відома) ──
        from .services.packaging import weight_check as _weight_check
        articles = (shipment.customs_articles or {}).get("customs_line_items") or []
        articles_weight = sum(float(a.get("weight") or 0) for a in articles)
        weight_warn = _weight_check(shipment, articles_weight)

        # ── Тип тарифу: shop (везеш сам) vs pickup (кур'єр забирає) ─────────────
        is_shop_tariff = str(shipment.selected_tariff_id or "").startswith("s-")
        default_pickup = date.today() + timedelta(days=1)
        while default_pickup.weekday() >= 5:
            default_pickup += timedelta(days=1)

        import json as _json
        payload_json = _json.dumps(payload, indent=2, ensure_ascii=False)

        return render(request, "admin/shipping/jumingo_confirm.html", {
            **self.admin_site.each_context(request),
            "title":    f"Підтвердити відправлення #{shipment.pk}",
            "shipment": shipment,
            "payload":  payload,
            "payload_json": payload_json,
            "from_address":    payload.get("from_address", {}),
            "to_address":      payload.get("to_address", {}),
            "packages":        payload.get("packages", []),
            "details":         payload.get("details", {}),
            "customs":         customs,
            "weight_warn":     weight_warn,
            "is_shop_tariff":  is_shop_tariff,
            "default_pickup":  default_pickup.strftime("%Y-%m-%d"),
            "confirm_url":     reverse("admin:shipping_shipment_jumingo_confirm", args=[shipment.pk]),
            "back_url":        reverse("admin:shipping_shipment_edit_draft", args=[shipment.pk]),
        })

    # ── UPS Views ─────────────────────────────────────────────────────────────

    def ups_rates_view(self, request, shipment_id):
        """Тарифи UPS для конкретного відправлення."""
        from .ups_client import UPSClient, UPSError

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order    = shipment.order

        import json as _json
        try:
            client   = UPSClient()
            to_addr  = self._ups_extract_address(shipment)
            packages = self._ups_extract_packages(shipment)
            rates    = client.get_rates(to_addr, packages)
        except UPSError as e:
            messages.error(request, f'❌ UPS: {e}')
            return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

        weight = float(shipment.weight_kg or 1)
        raw_req  = getattr(client, '_last_rate_payload',  None)
        raw_resp = getattr(client, '_last_rate_response', None)
        return render(request, 'admin/shipping/ups_rates.html', {
            **self.admin_site.each_context(request),
            'shipment':  shipment,
            'order':     order,
            'rates':     rates,
            'weight':    weight,
            'title':     f'UPS Тарифи — #{shipment.pk} → {shipment.recipient_name}',
            'raw_request':  _json.dumps(raw_req,  ensure_ascii=False, indent=2) if raw_req  else '',
            'raw_response': _json.dumps(raw_resp, ensure_ascii=False, indent=2) if raw_resp else '',
        })

    # ── Оформлення у перевізника (UPS / DHL / FedEx): лише POST і лише один раз ──
    # Кожне оформлення — платна етикетка. Оформлюється лише відправлення без трек-номера в цих станах;
    # на час звернення до перевізника воно атомарно стає «📤 Передано перевізнику» — другий запит
    # (подвійний клік, «Назад» і ще раз, друга вкладка) цього стану вже не застане й до перевізника не дійде.
    BOOKABLE = (Shipment.Status.DRAFT, Shipment.Status.ERROR)

    def _customs_extras_check(self, request, shipment) -> str:
        """MRN і «свій інвойс» зі сторінки перевірки DHL / FedEx (як UPS) — перевірка ДО бронювання.
        Порожньо — усе гаразд; інакше — текст помилки."""
        from .services import mrn as _mrn
        if 'export_mrn' in request.POST:
            value = _mrn.normalize(request.POST.get('export_mrn', ''))
            problem = _mrn.problem(value, self._ups_extract_shipper(shipment).get('country'))
            if problem:
                return f'MRN: {problem}'
        if request.POST.get('use_custom_invoice') == '1':
            pdf = request.FILES.get('custom_invoice_pdf')
            if pdf and not pdf.name.lower().endswith('.pdf'):
                return 'Власний інвойс має бути PDF-файлом.'
            if not pdf and not shipment.custom_invoice_pdf:
                return 'Позначено «Свій інвойс», але PDF не завантажено.'
        return ''

    def _customs_extras_save(self, request, shipment) -> None:
        """Після бронювання — записати MRN і свій інвойс у відправлення (лише поля, що були у формі)."""
        from .services import mrn as _mrn
        fields = []
        if 'export_mrn' in request.POST:
            shipment.export_mrn = _mrn.normalize(request.POST.get('export_mrn', ''))
            fields.append('export_mrn')
        if 'export_mrn' in request.POST or 'use_custom_invoice' in request.POST:
            use_custom = request.POST.get('use_custom_invoice') == '1'
            pdf = request.FILES.get('custom_invoice_pdf')
            if use_custom and pdf:
                shipment.custom_invoice_pdf = pdf
                fields.append('custom_invoice_pdf')
            shipment.use_custom_invoice = use_custom
            fields.append('use_custom_invoice')
        if fields:
            shipment.save(update_fields=fields)

    def _customs_extras_context(self, request, shipment, shipper) -> dict:
        from .services import mrn as _mrn
        found = None
        if not shipment.export_mrn:
            try:
                found = _mrn.find_in_mail(shipment.order, request.user, shipper.get('country'))
            except Exception as e:  # noqa: BLE001 — пошта не обов'язкова
                logger.info('MRN from mail for shipment %s: %s', shipment.pk, e)
        return {'mrn_value': shipment.export_mrn or (found or {}).get('mrn', ''), 'mrn_found': found,
                'mrn_country': (shipper.get('country') or '').upper()[:2]}

    @staticmethod
    def _payer_text(shipper_country, home_country, incoterm, carrier_label) -> dict:
        """Хто платить за доставку й мито — для сторінок перевірки DHL / FedEx."""
        importing = (shipper_country or home_country).upper() != (home_country or 'DE').upper()
        if importing:
            return {'shipping': f'{carrier_label} — ми як отримувач (імпорт)',
                    'duties': 'ми (отримувач, імпорт)'}
        if (incoterm or 'DAP').upper() == 'DDP':
            return {'shipping': f'{carrier_label} — ми як відправник', 'duties': 'ми (DDP)'}
        return {'shipping': f'{carrier_label} — ми як відправник', 'duties': 'отримувач'}

    @classmethod
    def _claim_booking(cls, shipment) -> bool:
        """True — це відправлення оформлює саме цей запит (UPDATE … WHERE: з двох одночасних виграє один)."""
        claimed = Shipment.objects.filter(
            pk=shipment.pk, tracking_number='', status__in=cls.BOOKABLE,
        ).update(status=Shipment.Status.SUBMITTED, error_message='')
        if claimed:
            shipment.status, shipment.error_message = Shipment.Status.SUBMITTED, ''
        return bool(claimed)

    def _booking_refused(self, request, shipment, carrier_name):
        """Відправлення вже оформлене / оформлюється — до перевізника не звертаємось, кажемо, що з ним зараз."""
        shipment.refresh_from_db()
        if shipment.tracking_number:
            messages.warning(request, (
                f'⚠️ Відправлення #{shipment.pk} уже оформлене в {carrier_name}: трекінг {shipment.tracking_number}. '
                f'Повторно не оформлюємо — друга платна етикетка не потрібна.'))
        elif shipment.status == Shipment.Status.SUBMITTED:
            messages.warning(request, (
                f'⏳ Відправлення #{shipment.pk} саме оформлюється в {carrier_name} (або оформлення перервалось). '
                f'Повторно не надсилаємо, щоб не створити другу платну етикетку. Якщо за кілька хвилин трекінгу '
                f'немає — перевірте в {carrier_name}, чи відправлення створено; не створено — у картці '
                f'«🔧 Статус вручну» → «Помилка» й оформіть знову.'))
        else:
            messages.warning(request, (
                f'⚠️ Відправлення #{shipment.pk} у стані «{shipment.get_status_display()}» — оформити в '
                f'{carrier_name} можна лише чернетку або відправлення з помилкою. Нове відправлення з тими самими '
                f'даними — «🔁 Повторити відправлення».'))
        return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

    def _booking_needs_post(self, request, confirm_name, shipment_id):
        """Адреса оформлення, відкрита посиланням (GET): нічого не оформлюємо — на сторінку перевірки."""
        messages.warning(request, '⚠️ Оформлення — лише кнопкою «Підтвердити і відправити» на сторінці '
                                  'перевірки. Перевірте дані й натисніть її.')
        query = request.GET.urlencode()
        return redirect(reverse(confirm_name, args=[shipment_id]) + (f'?{query}' if query else ''))

    @staticmethod
    def _booking_param(request, key, default=''):
        """Параметр оформлення: з форми (POST), інакше з адреси сторінки перевірки."""
        value = request.POST.get(key)
        if value is None:
            value = request.GET.get(key, default)
        return value

    def ups_confirm_view(self, request, shipment_id):
        """GET — перегляд даних перед відправкою через UPS API.
           POST — оформлення в UPS (`_ups_book`), лише один раз для відправлення (`_claim_booking`)."""
        from .ups_client import UPSClient, UPSError, UPS_SERVICES

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        service_code = (
            request.POST.get('service_code') or
            request.GET.get('service_code', '11')
        ).strip() or '11'
        service_name = UPS_SERVICES.get(service_code, f'UPS {service_code}')

        # Rate price passed from rates page (informational)
        rate_price    = request.POST.get('rate_price')    or request.GET.get('rate_price', '')
        rate_currency = request.POST.get('rate_currency') or request.GET.get('rate_currency', 'EUR')
        rate_source   = request.POST.get('rate_source')   or request.GET.get('rate_source', '')
        rate_ref      = request.POST.get('rate_ref')      or request.GET.get('rate_ref', '')
        delivery_date = request.POST.get('delivery_date') or request.GET.get('delivery_date', '')

        # POST — підтверджено: оформлюємо в UPS
        if request.method == 'POST':
            from urllib.parse import urlencode
            back = (reverse('admin:shipping_shipment_ups_confirm', args=[shipment.pk]) + '?' + urlencode({
                'service_code': service_code, 'rate_price': rate_price, 'rate_currency': rate_currency,
                'rate_source': rate_source, 'rate_ref': rate_ref, 'delivery_date': delivery_date}))
            from .services import mrn as _mrn
            export_mrn = _mrn.normalize(request.POST.get('export_mrn', ''))
            mrn_problem = _mrn.problem(export_mrn, self._ups_extract_shipper(shipment).get('country'))
            if mrn_problem:
                messages.error(request, f'❌ MRN: {mrn_problem}')
                return redirect(back)
            use_custom = request.POST.get('use_custom_invoice') == '1'
            pdf = request.FILES.get('custom_invoice_pdf')
            if use_custom:
                if pdf and not pdf.name.lower().endswith('.pdf'):
                    messages.error(request, '❌ Власний інвойс має бути PDF-файлом.')
                    return redirect(back)
                if not pdf and not shipment.custom_invoice_pdf:
                    messages.error(request, '❌ Позначено «Свій інвойс», але PDF не завантажено.')
                    return redirect(back)
            # Спершу «бронюємо» відправлення, потім пишемо інвойс: другий запит не перезапише ups_document_id
            if not self._claim_booking(shipment):
                return self._booking_refused(request, shipment, 'UPS')
            if use_custom and pdf:
                shipment.custom_invoice_pdf = pdf
            shipment.use_custom_invoice = use_custom
            shipment.ups_document_id = ''
            if 'export_mrn' in request.POST:
                shipment.export_mrn = export_mrn
            shipment.save(update_fields=['use_custom_invoice', 'custom_invoice_pdf', 'ups_document_id',
                                         'export_mrn'])
            return self._ups_book(request, shipment, {
                'service_code':       service_code,
                'pickup_type':        request.POST.get('pickup_type', 'dropoff'),
                'pickup_date':        request.POST.get('pickup_date', ''),
                'pickup_ready':       request.POST.get('pickup_ready', '0900'),
                'pickup_close':       request.POST.get('pickup_close', '1800'),
                'pickup_point':       request.POST.get('pickup_point', 'RECEPTION'),
                'terms_of_shipment':  request.POST.get('terms_of_shipment', 'DAP'),
                'package_weight_kg':  request.POST.get('package_weight_kg', ''),
                'delivery_date':      delivery_date,
            })

        # Уже оформлене / оформлюється — сторінка перевірки не потрібна
        if shipment.tracking_number or shipment.status not in self.BOOKABLE:
            return self._booking_refused(request, shipment, 'UPS')

        # GET — будуємо превью
        try:
            client  = UPSClient()
            to_addr = self._ups_extract_address(shipment)
            packages = self._ups_extract_packages(shipment)
            customs  = self._ups_extract_customs(shipment)
            shipper  = self._ups_extract_shipper(shipment)
            # Pre-compute unit values for each item (total / qty) — template can't do float div
            if customs and customs.get('items'):
                for item in customs['items']:
                    qty = max(1, int(item.get('quantity', 1)))
                    val = float(item.get('value', 0))
                    item['unit_value'] = round(val / qty, 4) if val > 0 else 0
        except UPSError as e:
            messages.error(request, f'❌ UPS налаштування: {e}')
            return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

        # Перевірка розбіжності ваги: посилка проти митних позицій + вага порожніх коробок (якщо відома)
        weight_warn = None
        if customs and customs.get('items'):
            from .services.packaging import weight_check as _weight_check
            customs_kg = sum(float(i.get('weight_kg', 0)) * int(i.get('quantity', 1)) for i in customs['items'])
            weight_warn = _weight_check(shipment, customs_kg)

        back_url = (
            reverse('admin:shipping_shipment_edit_draft', args=[shipment.pk])
            if shipment.status == 'draft'
            else reverse('admin:shipping_shipment_change', args=[shipment.pk])
        )

        from .services import mrn as _mrn
        mrn_found = None if shipment.export_mrn else _mrn.find_in_mail(
            shipment.order, request.user, shipper.get('country'))

        from datetime import date as _date, timedelta as _td
        from django.utils import timezone as _tz
        _now       = _tz.localtime()
        _today     = _date.today()
        _tomorrow  = _today + _td(days=1)
        # UPS cutoff: same-day pickup only before 15:00 local time
        _pickup_min = _today if _now.hour < 16 else _tomorrow
        # Skip to Monday if tomorrow is weekend
        if _tomorrow.weekday() == 5:   # Saturday → Monday
            _tomorrow += _td(days=2)
        elif _tomorrow.weekday() == 6:  # Sunday → Monday
            _tomorrow += _td(days=1)

        return render(request, 'admin/shipping/ups_confirm.html', {
            **self.admin_site.each_context(request),
            'title':                f'Підтвердити UPS відправлення #{shipment.pk}',
            'shipment':             shipment,
            'service_code':         service_code,
            'service_name':         service_name,
            'to_addr':              to_addr,
            'shipper':              shipper,
            'packages':             packages,
            'customs':              customs,
            'weight_warn':          weight_warn,
            'is_intl':              (to_addr.get('country', 'DE').upper() !=
                                     (shipper.get('country') or 'DE').upper()),
            'confirm_url':          reverse('admin:shipping_shipment_ups_confirm', args=[shipment.pk]),
            'back_url':             back_url,
            'pickup_min_date':      _pickup_min.strftime('%Y-%m-%d'),
            'pickup_default_date':  _tomorrow.strftime('%Y-%m-%d'),
            # Rate price from rates page (may be empty if navigated directly)
            'rate_price':           rate_price,
            'rate_currency':        rate_currency,
            'rate_source':          rate_source,
            'rate_ref':             rate_ref,
            'delivery_date':        delivery_date,
            'mrn_value':            shipment.export_mrn or (mrn_found or {}).get('mrn', ''),
            'mrn_found':            mrn_found,
            'mrn_country':          (shipper.get('country') or '').upper()[:2],
        })

    def ups_dry_run_view(self, request, shipment_id):
        """GET — build UPS shipment payload without sending. Returns JSON for debug."""
        import json as _json
        from django.http import JsonResponse
        from .services.mrn import normalize as _mrn_normalize
        from .ups_client import UPSClient, UPSError

        shipment     = get_object_or_404(Shipment, pk=shipment_id)
        service_code = request.GET.get('service_code', '11').strip() or '11'
        terms        = request.GET.get('terms_of_shipment', 'DAP').strip()

        try:
            client   = UPSClient(carrier=shipment.carrier)
            to_addr  = self._ups_extract_address(shipment)
            packages = self._ups_extract_packages(shipment)
            customs  = self._ups_extract_customs(shipment)
            shipper  = self._ups_extract_shipper(shipment)

            if customs and terms:
                customs['terms_of_shipment'] = terms

            billing, duties_billing = self._ups_payer_dicts(shipment)
            payload = client.create_shipment(
                to_address   = to_addr,
                packages     = packages,
                service_code = service_code,
                from_address = shipper,
                customs_info = customs or None,
                reference    = shipment.reference or str(shipment.pk),
                billing      = billing,
                duties_billing = duties_billing,
                custom_document_id = (
                    'DRY-RUN-DOC-ID'
                    if shipment.use_custom_invoice and shipment.custom_invoice_pdf else ''
                ),
                mrn          = (_mrn_normalize(request.GET['mrn']) if 'mrn' in request.GET
                                else shipment.export_mrn),
                dry_run      = True,
            )
            return JsonResponse({'ok': True, 'payload': payload}, json_dumps_params={'indent': 2, 'ensure_ascii': False})
        except UPSError as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=400)
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)

    def dhl_dry_run_view(self, request, shipment_id):
        """GET — build DHL shipment payload without sending. Returns JSON for debug."""
        from django.http import JsonResponse
        from .services.dhl import create_shipment as dhl_create

        shipment     = get_object_or_404(Shipment, pk=shipment_id)
        product_code = request.GET.get('product_code', '').strip() or 'P'
        request_pickup = request.GET.get('pickup', '0') == '1'

        dhl_carrier = shipment.carrier
        try:
            payload = dhl_create(
                carrier        = dhl_carrier,
                shipment       = shipment,
                product_code   = product_code,
                request_pickup = request_pickup,
                dry_run        = True,
            )
            return JsonResponse({'ok': True, 'payload': payload}, json_dumps_params={'indent': 2, 'ensure_ascii': False})
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)

    def fedex_dry_run_view(self, request, shipment_id):
        """GET — build FedEx shipment payload without sending. Returns JSON for debug."""
        from django.http import JsonResponse
        from .fedex_client import FedExClient, FedExError

        shipment     = get_object_or_404(Shipment, pk=shipment_id)
        service_code = request.GET.get('service_code', 'FEDEX_PRIORITY').strip() or 'FEDEX_PRIORITY'

        shipper  = self._ups_extract_shipper(shipment)
        to_addr  = self._ups_extract_address(shipment)
        packages = self._ups_extract_packages(shipment)
        customs  = self._ups_extract_customs(shipment)
        is_intl  = (to_addr.get('country', 'DE').upper() != (shipper.get('country') or 'DE').upper())

        try:
            client  = FedExClient(carrier=shipment.carrier)
            payload = client.create_shipment(
                to_address   = to_addr,
                packages     = packages,
                service_code = service_code,
                from_address = shipper,
                customs_info = customs if is_intl else None,
                reference    = str(shipment.reference or shipment.pk),
                dry_run      = True,
            )
            return JsonResponse({'ok': True, 'payload': payload}, json_dumps_params={'indent': 2, 'ensure_ascii': False})
        except FedExError as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=400)
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)

    def ups_book_view(self, request, shipment_id):
        """Оформити відправлення через UPS — лише POST (CSRF) з тими самими полями, що й сторінка перевірки;
        посилання (GET) нічого не оформлює."""
        if request.method != 'POST':
            return self._booking_needs_post(request, 'admin:shipping_shipment_ups_confirm', shipment_id)
        return self.ups_confirm_view(request, shipment_id)

    def _ups_book(self, request, shipment, params):
        """Виклик UPS для відправлення, яке цей запит уже «забронював» (`_claim_booking`)."""
        import base64 as _b64
        import os
        from django.conf import settings as django_settings
        from .ups_client import UPSClient, UPSError

        import json as _json
        service_code = (params.get('service_code') or '11').strip() or '11'

        terms_of_shipment  = (params.get('terms_of_shipment') or 'DAP').strip()
        package_weight_raw = (params.get('package_weight_kg') or '').strip()
        delivery_date_raw  = (params.get('delivery_date') or '').strip()

        client, packages = None, []
        try:
            client   = UPSClient(carrier=shipment.carrier)
            to_addr  = self._ups_extract_address(shipment)
            packages = self._ups_extract_packages(shipment)
            customs  = self._ups_extract_customs(shipment)
            shipper  = self._ups_extract_shipper(shipment)

            # Override package weight if provided from confirm form
            if package_weight_raw:
                try:
                    pkg_w = float(package_weight_raw)
                    if pkg_w > 0:
                        packages = [dict(p, weight_kg=pkg_w) for p in packages]
                except ValueError:
                    pass

            # Inject Incoterm into customs_info
            if customs and terms_of_shipment:
                customs['terms_of_shipment'] = terms_of_shipment

            billing, duties_billing = self._ups_payer_dicts(shipment)

            custom_doc_id = ''
            if shipment.use_custom_invoice and shipment.custom_invoice_pdf:
                with shipment.custom_invoice_pdf.open('rb') as fh:
                    pdf_bytes = fh.read()
                custom_doc_id = client.upload_paperless_document(
                    pdf_bytes, os.path.basename(shipment.custom_invoice_pdf.name),
                )
                shipment.ups_document_id = custom_doc_id
                shipment.save(update_fields=['ups_document_id'])

            result = client.create_shipment(
                to_address=to_addr,
                packages=packages,
                service_code=service_code,
                from_address=shipper,
                customs_info=customs or None,
                reference=shipment.reference or str(shipment.pk),
                billing=billing,
                duties_billing=duties_billing,
                custom_document_id=custom_doc_id,
                mrn=shipment.export_mrn,
            )
        except Exception as e:
            # UPS відмовив або не відповів — знову «❌ Помилка»: виправити й оформити ще раз
            unexpected = not isinstance(e, UPSError)
            if unexpected:
                logger.exception('UPS booking failed for shipment %s', shipment.pk)
            shipment.status        = Shipment.Status.ERROR
            shipment.error_message = f'{type(e).__name__}: {e}' if unexpected else str(e)
            # Зберігаємо payload що викликав помилку
            shipment.raw_request = getattr(client, '_last_payload', {'packages': packages})
            # Зберігаємо UPS error response як dict
            try:
                shipment.raw_response = _json.loads(getattr(e, 'response', None) or '{}')
            except (ValueError, TypeError):
                shipment.raw_response = {'raw': str(getattr(e, 'response', ''))}
            shipment.save(update_fields=['status', 'error_message', 'raw_response', 'raw_request'])
            messages.error(request, f'❌ UPS: {shipment.error_message}')
            if unexpected:
                messages.warning(request, '⚠️ Перш ніж оформлювати знову, перевірте в UPS, чи відправлення '
                                          'не створено (зв\'язок міг обірватись уже після бронювання).')
            return redirect(reverse('admin:shipping_shipment_detail', args=[shipment.pk]) + '#debug')

        # Зберегти трекінг + сервіс (і реальний UPS payload для дебагу)
        shipment.raw_request = getattr(client, '_last_payload', {'packages': packages})
        update_fields = ['raw_request']
        if result['tracking_number']:
            shipment.tracking_number = result['tracking_number']
            update_fields.append('tracking_number')
        if len(result.get('package_tracking') or []) > 1:
            shipment.package_tracking = list(result['package_tracking'])
            update_fields.append('package_tracking')
        if result['service_name']:
            shipment.carrier_service = result['service_name']
            update_fields.append('carrier_service')
        if result['total_charge']:
            shipment.carrier_price    = result['total_charge']
            shipment.carrier_currency = result['currency']
            update_fields += ['carrier_price', 'carrier_currency']
        if result.get('shipment_id'):
            shipment.carrier_shipment_id = result['shipment_id']
            update_fields.append('carrier_shipment_id')
        # Save ETA from tariff selection
        if delivery_date_raw:
            from datetime import date as _date
            try:
                shipment.carrier_eta = _date.fromisoformat(delivery_date_raw[:10])
                update_fields.append('carrier_eta')
            except ValueError:
                pass
        shipment.status = Shipment.Status.LABEL_READY
        update_fields.append('status')
        shipment.save(update_fields=update_fields)

        # Зберегти мітку
        if result.get('label_base64'):
            label_fmt = result['label_format'].lower()
            label_dir = os.path.join(django_settings.MEDIA_ROOT, 'shipping', 'labels')
            os.makedirs(label_dir, exist_ok=True)
            fname    = f'ups_{shipment.pk}_{result["tracking_number"]}.{label_fmt}'
            fpath    = os.path.join(label_dir, fname)
            with open(fpath, 'wb') as f:
                f.write(_b64.b64decode(result['label_base64']))
            rel = f'shipping/labels/{fname}'
            shipment.label_url = f'/media/{rel}'
            shipment.save(update_fields=['label_url'])
            logger.info('UPS label saved: %s', fpath)
            _copy_shipment_file_local(fpath, shipment)
            _copy_shipment_file_to_order_docs(fpath, shipment)

            # Зберегти оригінальний GIF для повторної генерації A4
            if result.get('label_gif_base64'):
                gif_fname = f'ups_{shipment.pk}_{result["tracking_number"]}.gif'
                gif_fpath = os.path.join(label_dir, gif_fname)
                with open(gif_fpath, 'wb') as f:
                    f.write(_b64.b64decode(result['label_gif_base64']))
                logger.info('UPS label GIF saved: %s', gif_fpath)

        # Зберегти митну декларацію (комерційний інвойс)
        if result.get('customs_base64'):
            customs_dir = os.path.join(django_settings.MEDIA_ROOT, 'shipping', 'customs')
            os.makedirs(customs_dir, exist_ok=True)
            cfname = f'ups_customs_{shipment.pk}_{result["tracking_number"]}.pdf'
            cfpath = os.path.join(customs_dir, cfname)
            with open(cfpath, 'wb') as f:
                f.write(_b64.b64decode(result['customs_base64']))
            shipment.customs_url = f'/media/shipping/customs/{cfname}'
            shipment.save(update_fields=['customs_url'])
            logger.info('UPS customs form saved: %s', cfpath)
            _copy_shipment_file_local(cfpath, shipment)
            _copy_shipment_file_to_order_docs(cfpath, shipment)

        # Власний інвойс (UPS Paperless): UPS свою декларацію не повертає — митним документом є наш PDF
        if custom_doc_id and shipment.custom_invoice_pdf:
            shipment.customs_url = shipment.custom_invoice_pdf.url
            shipment.save(update_fields=['customs_url'])
            _copy_shipment_file_local(shipment.custom_invoice_pdf.path, shipment)
            _copy_shipment_file_to_order_docs(shipment.custom_invoice_pdf.path, shipment)
            logger.info('Custom invoice attached as customs doc: %s', shipment.custom_invoice_pdf.path)

        # Синхронізуємо SalesOrder
        from datetime import date as _date
        order        = shipment.order
        order_fields = []
        if order:
            if _should_set_order_tn(order, result['tracking_number']):
                order.tracking_number = result['tracking_number']
                order_fields.append('tracking_number')
            if not order.shipping_courier:
                order.shipping_courier = 'UPS'
                order_fields.append('shipping_courier')
            # UPS label created ≠ package picked up → processing, shipped_at only when carrier picks up;
            # інтернет-магазин може хотіти «Відправлено» одразу після етикетки (shop/label_status.py)
            from shop.label_status import after_label
            after_label(order, order_fields)
            # Sync shipping cost from UPS API
            if result['total_charge'] and not order.shipping_cost:
                order.shipping_cost     = result['total_charge']
                order.shipping_currency = result['currency']
                order_fields += ['shipping_cost', 'shipping_currency']
            if order_fields:
                order.save(update_fields=order_fields)

        # ── Pickup scheduling (якщо обрано кур'єр) ──────────────────────────
        pickup_type  = params.get('pickup_type') or 'dropoff'
        pickup_msg   = ''
        if pickup_type == 'pickup':
            pickup_date  = params.get('pickup_date') or ''
            pickup_ready = params.get('pickup_ready') or '0900'
            pickup_close = params.get('pickup_close') or '1800'
            pickup_point = params.get('pickup_point') or 'RECEPTION'
            if pickup_date:
                try:
                    pickup_result = client.schedule_pickup(
                        shipper              = shipper,
                        pickup_date          = pickup_date,
                        ready_time           = pickup_ready,
                        close_time           = pickup_close,
                        service_code         = service_code,
                        packages             = packages,
                        destination_country  = to_addr.get('country', 'DE'),
                        pickup_point         = pickup_point,
                        tracking_number      = result.get('tracking_number', ''),
                    )
                    if pickup_result['success']:
                        prn = pickup_result.get('prn', '')
                        pickup_msg = f' | 🚐 Кур\'єр: {pickup_date}'
                        if prn:
                            pickup_msg += f' (PRN: {prn})'
                        shipment.notes = (shipment.notes or '') + (
                            f'\nUPS_PICKUP | PRN:{prn or "-"} | DATE:{pickup_date}'
                            f' | TIME:{pickup_ready}-{pickup_close} | POINT:{pickup_point}'
                        )
                        shipment.save(update_fields=['notes'])
                        messages.info(request, f'🚐 Кур\'єр UPS заплановано на {pickup_date} ({pickup_ready[:2]}:{pickup_ready[2:]}–{pickup_close[:2]}:{pickup_close[2:]}). PRN: {prn or "—"}')
                    else:
                        messages.warning(request, f'⚠️ Відправлення створено, але кур\'єра не вдалося запланувати: {pickup_result.get("error", "Невідома помилка")}')
                except Exception as _pe:
                    messages.warning(request, f'⚠️ Відправлення створено, але помилка планування кур\'єра: {_pe}')

        messages.success(
            request,
            f'✅ UPS відправлення створено! Трекінг: {result["tracking_number"]} | '
            f'{result["service_name"]} | {result["total_charge"]} {result["currency"]}{pickup_msg}',
        )

        # ── Авто-відправка email клієнту ──────────────────────────────────────
        if shipment.order:
            try:
                from config.models import NotificationSettings as _NS
                _ns = _NS.get()
                if _ns.customer_notify_enabled and _ns.customer_notify_auto and _ns.email_enabled:
                    _order = shipment.order
                    from shipping.services import parcels as _parcels
                    if _parcels.has_parcels(_order):
                        # частинами: кожна посилка — свій лист (її трек-номер, вміст і що ще буде)
                        _fresh = Shipment.objects.get(pk=shipment.pk)
                        if not _fresh.customer_notified_at and _fresh.tracking_number:
                            from dashboard.notifications import send_ship_notification
                            send_ship_notification(_order, _fresh)
                    elif not _order.ship_notify_sent_at and _order.tracking_number:
                        from dashboard.notifications import send_ship_notification
                        send_ship_notification(_order)
            except Exception as _e:
                logger.warning('Auto ship_notify failed: %s', _e)

        return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

    def ups_track_view(self, request, shipment_id):
        """Трекінг UPS для відправлення."""
        from .ups_client import UPSClient, UPSError

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        tracking = (shipment.tracking_number or '').strip()

        if not tracking:
            messages.error(request, '❌ Трекінг-номер не вказано.')
            return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

        try:
            client = UPSClient()
            result = client.track(tracking)
        except UPSError as e:
            messages.error(request, f'❌ UPS: {e}')
            return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

        # Оновити статус відправлення
        if result.get('delivered'):
            shipment.status = Shipment.Status.DELIVERED
            shipment.save(update_fields=['status'])
        elif result.get('status') not in ('', 'UNKNOWN'):
            if shipment.status not in (Shipment.Status.DELIVERED, Shipment.Status.CANCELLED):
                shipment.carrier_status_label = result.get('status_description', '')
                shipment.status = Shipment.Status.IN_TRANSIT
                shipment.save(update_fields=['status', 'carrier_status_label'])

        return render(request, 'admin/shipping/ups_tracking.html', {
            **self.admin_site.each_context(request),
            'shipment':        shipment,
            'tracking_number': tracking,
            'result':          result,
            'events':          result.get('events', []),
            'title':           f'UPS Трекінг — {tracking}',
        })

    # Void можливий, поки UPS не забрав посилку (UPS сам відмовить, якщо вже забрав)
    UPS_VOIDABLE = (Shipment.Status.SUBMITTED, Shipment.Status.LABEL_READY, Shipment.Status.IN_TRANSIT)

    @classmethod
    def _ups_void_id(cls, shipment) -> str:
        """ID для UPS Void (ShipmentIdentificationNumber, 1Z…) або '' — якщо Void для відправлення недоступний."""
        if not (shipment.carrier and shipment.carrier.carrier_type == 'ups'):
            return ''
        if shipment.status not in cls.UPS_VOIDABLE:
            return ''
        return (shipment.carrier_shipment_id or shipment.tracking_number or '').strip()

    def ups_void_view(self, request, shipment_id):
        """POST — скасувати відправлення в UPS (Void: DELETE /api/shipments/v2409/void/cancel/{1Z…}).

        Успіх — статус «Скасовано» і рядок «UPS_VOID | дата | ID:…» у нотатках (видно в картці); запит і
        відповідь UPS — у «📋 UPS Лог» перевізника. Відмова UPS — статус не змінюється, причина в повідомленні."""
        from django.core.exceptions import PermissionDenied
        from .ups_client import UPSClient, UPSError, void_result

        detail = reverse('admin:shipping_shipment_detail', args=[shipment_id])
        if request.method != 'POST':
            return redirect(detail)
        if not self.has_change_permission(request):
            raise PermissionDenied

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if not (shipment.carrier and shipment.carrier.carrier_type == 'ups'):
            messages.error(request, '❌ «Void» — лише для відправлень UPS.')
            return redirect(detail)
        if shipment.status == Shipment.Status.CANCELLED:
            messages.info(request, f'ℹ️ Відправлення #{shipment.pk} вже скасовано.')
            return redirect(detail)
        if shipment.status not in self.UPS_VOIDABLE:
            messages.error(request, f'❌ Відправлення зі статусом «{shipment.get_status_display()}» '
                                    'скасувати в UPS не можна.')
            return redirect(detail)
        ups_id = self._ups_void_id(shipment)
        if not ups_id:
            messages.error(request, '❌ Немає номера відправлення UPS (1Z…) — в UPS нічого не створено, '
                                    'скасовувати нічого. Статус у Minerva — «🔧 Статус вручну».')
            return redirect(detail)

        try:
            client = UPSClient(carrier=shipment.carrier)
            result = void_result(client.void_shipment(ups_id))
        except UPSError as e:
            messages.error(request, f'❌ UPS не скасував відправлення {ups_id}: {e}. Якщо кур\'єр уже забрав '
                                    'посилку, Void неможливий; статус у Minerva — «🔧 Статус вручну».')
            return redirect(detail)
        if not result['ok']:
            messages.error(request, f'❌ UPS не підтвердив скасування {ups_id}: {result["status"]}. '
                                    'Статус відправлення не змінено — перевірте в «📋 UPS Лог» перевізника.')
            return redirect(detail)

        stamp = timezone.localtime().strftime('%d.%m.%Y %H:%M')
        shipment.status = Shipment.Status.CANCELLED
        shipment.notes = ((shipment.notes.rstrip() + '\n') if shipment.notes else '') + \
            f'UPS_VOID | {stamp} | ID:{ups_id}'
        shipment.save(update_fields=['status', 'notes'])
        messages.success(request, f'✅ Відправлення {ups_id} скасовано в UPS (Void): {result["status"]}. '
                                  f'#{shipment.pk} → Скасовано.')
        import re as _re
        pickup = _re.search(r'UPS_PICKUP \| PRN:([^\s|]+)', shipment.notes)
        if pickup and pickup.group(1) != '-':
            messages.warning(request, f'⚠️ Забір кур\'єром UPS (PRN {pickup.group(1)}) Void не скасовує — '
                                      'якщо він уже не потрібен, натисніть «❌ Скасувати забір UPS».')
        return redirect(detail)

    # ── 🔧 Автоперевірка трек-номерів посилок (дублі в одному замовленні) ─────────
    def repair_tracking_view(self, request):
        """GET — що знайдено (`?order=<pk>` — лише це замовлення); POST — записати вибрані після підтвердження.
        Логіка — shipping/services/parcel_repair.py (та сама, що manage.py repair_parcel_tracking)."""
        from django.core.exceptions import PermissionDenied
        from django.template.response import TemplateResponse
        from sales.models import SalesOrder
        from .services import parcel_repair

        if not self.has_view_permission(request):
            raise PermissionDenied
        order = None
        if (request.GET.get("order") or request.POST.get("order") or "").isdigit():
            order = get_object_or_404(SalesOrder, pk=int(request.GET.get("order") or request.POST.get("order")))
        back = (reverse("admin:sales_salesorder_change", args=[order.pk]) if order
                else reverse("admin:shipping_shipment_changelist"))
        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            only = [int(v) for v in request.POST.getlist("pk") if v.isdigit()]
            done = parcel_repair.apply_for(order, only) if only else 0
            if done:
                messages.success(request, f"✅ Виправлено трек-номерів: {done}.")
            else:
                messages.info(request, "ℹ️ Нічого не змінено.")
            return redirect(back)
        rows = parcel_repair.plan(order)
        for row in rows:
            row["url"] = reverse("admin:shipping_shipment_detail", args=[row["pk"]])
            row["order_url"] = reverse("admin:sales_salesorder_change", args=[row["order_pk"]])
        return TemplateResponse(request, "admin/shipping/shipment/repair_tracking.html", {
            **self.admin_site.each_context(request),
            "title": "🔧 Автоперевірка трек-номерів посилок",
            "rows": rows, "order": order, "back": back,
            "can_change": self.has_change_permission(request),
            "fixable": any(r["new"] for r in rows),
        })

    # ── 📑 ABD (Ausfuhrbegleitdokument) в UPS для вже оформленого відправлення ──
    UPS_ABD_STATUSES = (Shipment.Status.SUBMITTED, Shipment.Status.LABEL_READY,
                        Shipment.Status.IN_TRANSIT, Shipment.Status.DELIVERED)

    @classmethod
    def _ups_abd_ok(cls, shipment) -> bool:
        """Оформлено через API UPS / DHL / FedEx — документи для митниці можна дослати (carrier_docs)."""
        from .services import carrier_docs
        return carrier_docs.booked_ok(shipment)

    @staticmethod
    def _ups_abd_sent(shipment) -> list:
        """Що вже надіслано в UPS до цієї посилки (ups_docs.sent)."""
        from .services import ups_docs
        return ups_docs.sent(shipment)

    def _ups_abd_context(self, request, shipment) -> dict:
        """Блок «📑 Документи для митниці в UPS» сторінки відправлення: файли з листів замовлення (свої скриньки)
        і папки документів замовлення, тип і посилка — автоматично (shipping/services/ups_docs.py)."""
        if not self._ups_abd_ok(shipment):
            return {}
        from .services import carrier_docs, ups_docs
        files = []
        try:
            files = ups_docs.candidates(shipment, request.user)
        except Exception as e:  # noqa: BLE001 — пошта / файли не обов'язкові
            logger.info('UPS docs for shipment %s: %s', shipment.pk, e)
        k = carrier_docs.kind(shipment)
        parcels = ups_docs.live_parcels(shipment.order)
        number = next((n for n, p in enumerate(parcels, 1) if p.pk == shipment.pk), None)
        return {'abd_ok': True, 'abd_files': files, 'abd_sent': ups_docs.sent(shipment),
                'abd_can': self.has_change_permission(request, shipment),
                'abd_url': reverse('admin:shipping_shipment_ups_abd', args=[shipment.pk]),
                'abd_preview_url': reverse('admin:shipping_shipment_ups_abd_preview', args=[shipment.pk]),
                'abd_types': carrier_docs.doc_types(k), 'abd_formats': ', '.join(carrier_docs.FORMATS[k]),
                'abd_accept': ','.join('.' + f for f in carrier_docs.FORMATS[k]),
                'abd_carrier': carrier_docs.NAMES[k], 'abd_how': carrier_docs.HOW[k],
                'abd_max_mb': carrier_docs.FILE_MAX[k] // (1024 * 1024),
                'abd_per_parcel': carrier_docs.PER_PARCEL[k],
                'abd_parcel_no': number, 'abd_parcels': len(parcels),
                'abd_left': max(carrier_docs.PER_PARCEL[k] - len(ups_docs.sent(shipment)), 0)}

    def ups_abd_preview_view(self, request, shipment_id):
        """GET ?ref=msg:<pk>:<i> | order:<файл> — швидкий перегляд документа перед надсиланням в UPS (лише файли
        зі списку цієї людини; відповідь — як вкладення пошти: безпечний тип, nosniff, sandbox)."""
        from django.core.exceptions import PermissionDenied
        from django.http import Http404
        from email_assistant.views import _attachment_response
        from .services import ups_docs

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if not self.has_view_permission(request, shipment):
            raise PermissionDenied
        try:
            found = ups_docs.read(shipment, request.user, (request.GET.get('ref') or '').strip())
        except Exception as e:  # noqa: BLE001 — IMAP
            logger.warning('UPS doc preview %s: %s', request.GET.get('ref'), e)
            found = None
        if not found:
            raise Http404
        name, data, ctype = found
        resp = _attachment_response(data, name, ctype or 'application/octet-stream')
        resp['X-Frame-Options'] = 'SAMEORIGIN'          # перегляд у вікні на сторінці відправлення
        return resp

    def ups_abd_view(self, request, shipment_id):
        """POST — надіслати документи для митниці в UPS до вже оформленої посилки: кожен файл — Paperless upload
        зі своїм типом (`type_<ref>`, з ПК — `pc_type`), потім один PushToImageRepository (номер відправлення,
        трек-номери, дата оформлення). Файли — вибрані `doc` (листи замовлення — лише свої скриньки, папка
        документів замовлення) і `pc_file` з ПК. Копія — у документи замовлення, «UPS_DOC | …» — у нотатки.
        Старі поля `abd_ref` / `abd_file` — тип 004."""
        import os
        import re as _re
        from django.conf import settings as django_settings
        from django.core.exceptions import PermissionDenied
        from .services import carrier_docs, ups_docs

        detail = reverse('admin:shipping_shipment_detail', args=[shipment_id])
        if request.method != 'POST':
            return redirect(detail)
        shipment = get_object_or_404(Shipment, pk=shipment_id)
        if not self.has_change_permission(request, shipment):
            raise PermissionDenied
        if not self._ups_abd_ok(shipment):
            messages.error(request, '❌ Документи для митниці — лише для відправлення UPS / DHL / FedEx, '
                                    'оформленого в Minerva (з трек-номером).')
            return redirect(detail)
        k = carrier_docs.kind(shipment)
        cname = carrier_docs.NAMES[k]

        files = []                                   # (назва, байти, тип, копіювати в документи замовлення)
        refs = request.POST.getlist('doc') or ([request.POST['abd_ref']] if request.POST.get('abd_ref') else [])
        for ref in refs:
            try:
                found = ups_docs.read(shipment, request.user, ref.strip())
            except Exception as e:  # noqa: BLE001 — IMAP
                logger.warning('UPS doc %s: %s', ref, e)
                found = None
            if not found:
                messages.error(request, '❌ Файл не знайдено (лист не у ваших скриньках або файл видалено) — '
                                        'завантажте його з ПК.')
                return redirect(detail)
            code = request.POST.get(f'type_{ref}') or ups_docs.detect(found[0])[0] or '004'
            files.append((found[0], found[1], code, not ref.startswith('order:')))
        pc_files = request.FILES.getlist('pc_file') or request.FILES.getlist('abd_file')
        for upload in pc_files:
            name = os.path.basename(upload.name or 'document.pdf')
            if upload.size > carrier_docs.FILE_MAX[k]:
                messages.error(request, f'❌ «{name}» більший за {carrier_docs.FILE_MAX[k] // (1024 * 1024)} МБ — '
                                        f'{cname} його не прийме.')
                return redirect(detail)
            code = request.POST.get('pc_type') or ups_docs.detect(name)[0] or '004'
            files.append((name, upload.read(), code, True))
        if not files:
            messages.error(request, '❌ Виберіть документи з листа, документів замовлення або з ПК.')
            return redirect(detail)

        problem = carrier_docs.check(k, [(n, d, c) for n, d, c, _copy in files], len(ups_docs.sent(shipment)))
        if problem:
            messages.error(request, f'❌ {problem}')
            return redirect(detail)

        number = (shipment.carrier_shipment_id or shipment.tracking_number).strip()
        try:
            uploaded = carrier_docs.upload(shipment, [(n, d, c) for n, d, c, _copy in files])
        except carrier_docs.CarrierDocError as e:
            manual = {'ups': 'на ups.com → «Meine Dokumente hochladen»',
                      'dhl': 'на mydhl.express.dhl → відправлення → «Dokumente hochladen»',
                      'fedex': 'на fedex.com → «FedEx Electronic Trade Documents» (Dokumente hochladen)'}[k]
            messages.error(request, f'❌ {cname} не прийняв документи: {e}. Можна завантажити вручну {manual}.')
            return redirect(detail)

        for name, data, _code, copy in files:      # копія в документи замовлення
            if not copy:
                continue
            try:
                folder = os.path.join(django_settings.MEDIA_ROOT, 'shipping', 'customs')
                os.makedirs(folder, exist_ok=True)
                safe = _re.sub(r'[^\w.\- ]+', '_', name).strip(' .') or 'document.pdf'
                fpath = os.path.join(folder, f'{k}_doc_{shipment.pk}_{safe}')
                with open(fpath, 'wb') as fh:
                    fh.write(data)
                _copy_shipment_file_to_order_docs(fpath, shipment)
            except Exception as e:  # noqa: BLE001 — копія не обов'язкова
                logger.warning('%s doc copy for shipment %s: %s', cname, shipment.pk, e)

        lines = [carrier_docs.note_line(k, code, doc_id, name) for name, code, doc_id in uploaded]
        shipment.notes = ((shipment.notes.rstrip() + '\n') if shipment.notes else '') + '\n'.join(lines)
        shipment.save(update_fields=['notes'])
        names = ', '.join(f'«{n}» ({ups_docs.TYPE_NAMES.get(c, c)})' for n, c, _d in uploaded)
        messages.success(request, f'✅ Надіслано в {cname} і прив\'язано до {number}: {names}.')
        return redirect(detail)

    # ── UPS Pickup standalone (Abholung для вже існуючого відправлення) ────────

    def ups_pickup_standalone_view(self, request, shipment_id):
        """GET — форма замовлення забору UPS; POST — викликає schedule_pickup()."""
        from datetime import date, timedelta
        from django.utils import timezone as _tz
        from .ups_client import UPSClient, UPSError

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        back_url = reverse('admin:shipping_shipment_change', args=[shipment.pk])

        # Наступний робочий день як default
        today    = date.today()
        tomorrow = today + timedelta(days=1)
        while tomorrow.weekday() >= 5:
            tomorrow += timedelta(days=1)
        # UPS cutoff: same-day pickup only before 15:00 local time
        now      = _tz.localtime()
        min_date = today if now.hour < 16 else tomorrow

        if request.method == 'POST':
            pickup_date  = request.POST.get('pickup_date', '').strip()
            ready_time   = (request.POST.get('ready_time', '0900').strip().replace(':', '') or '0900')[:4]
            close_time   = (request.POST.get('close_time', '1800').strip().replace(':', '') or '1800')[:4]
            pickup_point = request.POST.get('pickup_point', 'RECEPTION').strip() or 'RECEPTION'

            if not pickup_date:
                pickup_date = tomorrow.strftime('%Y%m%d')
            else:
                pickup_date = pickup_date.replace('-', '')

            # Enforce minimum 1-hour window (UPS rule)
            def _hm_to_min(hhmm):
                h, m = int(hhmm[:2]), int(hhmm[2:]) if len(hhmm) == 4 else (int(hhmm[:2]), 0)
                return h * 60 + m
            r_min = _hm_to_min(ready_time)
            c_min = _hm_to_min(close_time)
            if c_min - r_min < 60:
                close_time = f'{(r_min + 60) // 60:02d}{(r_min + 60) % 60:02d}'

            try:
                client  = UPSClient(carrier=shipment.carrier)
                shipper = self._ups_extract_shipper(shipment)
                to_addr = self._ups_extract_address(shipment)
                pkgs    = self._ups_extract_packages(shipment)
                result  = client.schedule_pickup(
                    shipper             = shipper,
                    pickup_date         = pickup_date,
                    ready_time          = ready_time,
                    close_time          = close_time,
                    service_code        = '11',
                    packages            = pkgs,
                    destination_country = (to_addr.get('country') or 'DE').upper(),
                    pickup_point        = pickup_point,
                    tracking_number     = shipment.tracking_number or '',
                )
                if result.get('success'):
                    prn = result.get('prn', '')
                    d_fmt = f'{pickup_date[:4]}-{pickup_date[4:6]}-{pickup_date[6:]}'
                    note_line = (
                        f'\nUPS_PICKUP | PRN:{prn or "-"} | DATE:{pickup_date}'
                        f' | TIME:{ready_time}-{close_time} | POINT:{pickup_point}'
                    )
                    shipment.notes = (shipment.notes or '') + note_line
                    shipment.save(update_fields=['notes'])
                    messages.success(
                        request,
                        f'🚗 Кур\'єр UPS заплановано на {d_fmt} '
                        f'({ready_time[:2]}:{ready_time[2:]}–{close_time[:2]}:{close_time[2:]}). '
                        f'PRN: {prn or "—"}'
                    )
                else:
                    messages.error(request, f'❌ UPS Pickup: {result.get("error", "Невідома помилка")}')
            except UPSError as e:
                messages.error(request, f'❌ UPS Pickup: {e}')
            except Exception as e:
                messages.error(request, f'❌ Помилка: {e}')

            return redirect(back_url)

        # GET — показати форму
        # Fetch UPS pickup availability (cached 4h)
        import json as _json
        avail = {'earliest_ready': '09:00', 'latest_close': '18:00',
                 'cutoff_time': '15:00', 'no_pickup_days': [], 'error': None}
        try:
            shipper_info = self._ups_extract_shipper(shipment)
            client_avail = UPSClient(carrier=shipment.carrier)
            avail = client_avail.get_pickup_availability(
                country    = shipper_info.get('country', 'DE'),
                postal     = shipper_info.get('postal', ''),
                days_ahead = 21,
            )
            # Re-check today with actual cutoff from API
            if avail.get('cutoff_time'):
                ch, cm = map(int, avail['cutoff_time'].split(':'))
                if now.hour > ch or (now.hour == ch and now.minute >= cm):
                    min_date = tomorrow
        except Exception:
            pass

        from django.template.response import TemplateResponse
        return TemplateResponse(request, 'admin/shipping/ups_pickup_standalone.html', {
            'title':           f'🚗 Замовити забір UPS — відправлення #{shipment.pk}',
            'shipment':        shipment,
            'default_date':    tomorrow.strftime('%Y-%m-%d'),
            'min_date':        min_date.strftime('%Y-%m-%d'),
            'back_url':        back_url,
            'avail':           avail,
            'avail_json':      _json.dumps(avail),
        })

    # ── UPS Cancel Pickup ─────────────────────────────────────────────────────

    def ups_cancel_pickup_view(self, request, shipment_id):
        """POST — скасувати забір UPS за PRN збереженим в notes."""
        from .ups_client import UPSClient, UPSError
        import re as _re

        if request.method != 'POST':
            return redirect(reverse('admin:shipping_shipment_change', args=[shipment_id]))

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        notes = shipment.notes or ''
        m = _re.search(r'UPS_PICKUP \| PRN:([^\s|]+)', notes)
        if not m or m.group(1) == '-':
            messages.error(request, '❌ PRN не знайдено в нотатках відправлення.')
            return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

        prn = m.group(1)
        try:
            client = UPSClient(carrier=shipment.carrier)
            client.cancel_pickup(prn)
            # Strip pickup line from notes
            shipment.notes = _re.sub(
                r'\nUPS_PICKUP \| PRN:[^\n]+', '', notes
            ).strip()
            shipment.save(update_fields=['notes'])
            messages.success(request, f'✅ Забір UPS (PRN: {prn}) скасовано.')
        except UPSError as e:
            messages.error(request, f'❌ UPS Cancel Pickup: {e}')

        return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

    # ── FedEx Confirm / Book ──────────────────────────────────────────────────

    def fedex_confirm_view(self, request, shipment_id):
        """GET — перегляд даних перед відправкою через FedEx API.
           POST — оформлення у FedEx (`_fedex_book`), лише один раз для відправлення (`_claim_booking`)."""
        from .fedex_client import FedExClient, FedExError, FEDEX_SERVICES

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        service_code = (
            request.POST.get('service_code') or request.GET.get('service_code', 'FEDEX_PRIORITY')
        ).strip() or 'FEDEX_PRIORITY'
        service_name = FEDEX_SERVICES.get(service_code, service_code)

        if request.method == 'POST':
            problem = self._customs_extras_check(request, shipment)
            if problem:
                messages.error(request, f'❌ {problem}')
                return redirect(reverse('admin:shipping_shipment_fedex_confirm', args=[shipment.pk])
                                + f'?service_code={service_code}')
            if not self._claim_booking(shipment):
                return self._booking_refused(request, shipment, 'FedEx')
            self._customs_extras_save(request, shipment)
            return self._fedex_book(request, shipment, service_code)

        # Уже оформлене / оформлюється — сторінка перевірки не потрібна
        if shipment.tracking_number or shipment.status not in self.BOOKABLE:
            return self._booking_refused(request, shipment, 'FedEx')

        shipper  = self._ups_extract_shipper(shipment)
        to_addr  = self._ups_extract_address(shipment)
        packages = self._ups_extract_packages(shipment)
        customs  = self._ups_extract_customs(shipment)
        is_intl  = (to_addr.get('country', 'DE').upper() != (shipper.get('country') or 'DE').upper())
        back_url = reverse('admin:shipping_shipment_edit_draft', args=[shipment.pk])

        price = None
        if shipment.carrier_price:
            price = shipment.carrier_price

        context = admin.site.each_context(request)
        context.update({
            'title':        f'Підтвердити FedEx #{shipment.pk}',
            'shipment':     shipment,
            'service_code': service_code,
            'service_name': service_name,
            'shipper':      shipper,
            'to_addr':      to_addr,
            'packages':     packages,
            'customs':      customs,
            'is_intl':      is_intl,
            'price':        price,
            'confirm_url':  reverse('admin:shipping_shipment_fedex_confirm', args=[shipment.pk]),
            'back_url':     back_url,
            'payer':        self._payer_text(shipper.get('country'),
                                             (shipment.carrier.sender_country if shipment.carrier else '') or 'DE',
                                             (customs or {}).get('terms_of_shipment'),
                                             f'FedEx {shipment.carrier.connection_uuid if shipment.carrier else ""}'
                                             .strip()),
            **self._customs_extras_context(request, shipment, shipper),
        })
        return render(request, 'admin/shipping/fedex_confirm.html', context)

    def fedex_book_view(self, request, shipment_id):
        """Оформлює відправлення через FedEx API — лише POST (CSRF) з полями сторінки перевірки;
        посилання (GET) нічого не оформлює."""
        if request.method != 'POST':
            return self._booking_needs_post(request, 'admin:shipping_shipment_fedex_confirm', shipment_id)
        return self.fedex_confirm_view(request, shipment_id)

    def _fedex_book(self, request, shipment, service_code):
        """Виклик FedEx для відправлення, яке цей запит уже «забронював» → трекінг і етикетка."""
        import base64 as _b64
        import os
        from django.conf import settings as django_settings
        from .fedex_client import FedExClient, FedExError, FEDEX_SERVICES

        try:
            shipper  = self._ups_extract_shipper(shipment)
            to_addr  = self._ups_extract_address(shipment)
            packages = self._ups_extract_packages(shipment)
            customs  = self._ups_extract_customs(shipment)
            is_intl  = (to_addr.get('country', 'DE').upper() != (shipper.get('country') or 'DE').upper())
            client = FedExClient(carrier=shipment.carrier)
            own_invoice = None
            if is_intl and shipment.use_custom_invoice and shipment.custom_invoice_pdf:
                with shipment.custom_invoice_pdf.open('rb') as fh:
                    own_invoice = (fh.read(), os.path.basename(shipment.custom_invoice_pdf.name))
            result = client.create_shipment(
                to_address   = to_addr,
                packages     = packages,
                service_code = service_code,
                from_address = shipper,
                customs_info = customs if is_intl else None,
                reference    = str(shipment.reference or shipment.pk),
                mrn          = shipment.export_mrn if is_intl else '',
                own_invoice  = own_invoice,
            )
        except Exception as e:
            # FedEx відмовив або не відповів — знову «❌ Помилка»: виправити й оформити ще раз
            known = isinstance(e, FedExError)
            if not known:
                logger.exception('FedEx booking failed for shipment %s', shipment.pk)
            shipment.status        = Shipment.Status.ERROR
            shipment.error_message = str(e) if known else f'{type(e).__name__}: {e}'
            shipment.save(update_fields=['status', 'error_message'])
            messages.error(request, f'❌ FedEx API: {e}' if known else f'❌ Помилка: {type(e).__name__}: {e}')
            if not known:
                messages.warning(request, '⚠️ Перш ніж оформлювати знову, перевірте у FedEx, чи відправлення '
                                          'не створено (зв\'язок міг обірватись уже після бронювання).')
            return redirect(reverse('admin:shipping_shipment_edit_draft', args=[shipment.pk]))

        # Зберігаємо результат (раніше статус LABEL_CREATED і поле label_pdf, яких немає, — збій уже після
        # бронювання: трекінг не зберігався, а повторне натискання створювало другу етикетку)
        shipment.tracking_number     = result.get('tracking_number') or result.get('master_tracking') or ''
        shipment.carrier_shipment_id = result.get('master_tracking') or result.get('tracking_number') or ''
        shipment.carrier_price       = result.get('total_charge') or shipment.carrier_price
        shipment.carrier_currency    = result.get('currency', 'EUR')
        shipment.status              = Shipment.Status.LABEL_READY
        fields = ['tracking_number', 'carrier_shipment_id', 'carrier_price', 'carrier_currency', 'status']
        boxes = [t for t in (result.get('package_tracking') or []) if t]
        if len(boxes) > 1:                     # кілька коробок — номер кожної (як UPS / DHL)
            shipment.package_tracking = boxes
            fields.append('package_tracking')
        shipment.save(update_fields=fields)

        # Зберігаємо PDF-етикетку (як UPS: media/shipping/labels/ + копії в документи замовлення)
        label_b64 = result.get('label_base64', '')
        if label_b64:
            try:
                label_dir = os.path.join(django_settings.MEDIA_ROOT, 'shipping', 'labels')
                os.makedirs(label_dir, exist_ok=True)
                fname = f'fedex_{shipment.pk}_{shipment.tracking_number or "label"}.pdf'
                fpath = os.path.join(label_dir, fname)
                with open(fpath, 'wb') as f:
                    f.write(_b64.b64decode(label_b64))
                shipment.label_url = f'{django_settings.MEDIA_URL}shipping/labels/{fname}'
                shipment.save(update_fields=['label_url'])
                _copy_shipment_file_local(fpath, shipment)
                _copy_shipment_file_to_order_docs(fpath, shipment)
            except Exception as exc:
                logger.warning('FedEx label save failed: %s', exc)
        elif result.get('label_url'):
            shipment.label_url = result['label_url'][:500]
            shipment.save(update_fields=['label_url'])

        # Митний документ відправлення: свій інвойс або інвойс FedEx (PDF) → «Друкувати всі документи»
        extra = []
        if result.get('own_invoice') and shipment.custom_invoice_pdf:
            shipment.customs_url = shipment.custom_invoice_pdf.url
            extra.append('customs_url')
            try:
                _copy_shipment_file_local(shipment.custom_invoice_pdf.path, shipment)
                _copy_shipment_file_to_order_docs(shipment.custom_invoice_pdf.path, shipment)
            except Exception as exc:  # noqa: BLE001
                logger.warning('FedEx own invoice copy failed: %s', exc)
        elif result.get('invoice_base64'):
            try:
                cdir = os.path.join(django_settings.MEDIA_ROOT, 'shipping', 'customs')
                os.makedirs(cdir, exist_ok=True)
                cname = f'fedex_invoice_{shipment.pk}_{shipment.tracking_number or "doc"}.pdf'
                cpath = os.path.join(cdir, cname)
                with open(cpath, 'wb') as fh:
                    fh.write(_b64.b64decode(result['invoice_base64']))
                shipment.customs_url = f'{django_settings.MEDIA_URL}shipping/customs/{cname}'
                extra.append('customs_url')
                _copy_shipment_file_local(cpath, shipment)
                _copy_shipment_file_to_order_docs(cpath, shipment)
            except Exception as exc:  # noqa: BLE001
                logger.warning('FedEx invoice save failed: %s', exc)
        if result.get('paperless') or shipment.export_mrn:
            bits = []
            if result.get('paperless'):
                bits.append('Electronic Trade Documents' + (' (свій інвойс)' if result.get('own_invoice') else ''))
            if shipment.export_mrn:
                bits.append(f'MRN {shipment.export_mrn}')
            shipment.notes = ((shipment.notes.rstrip() + '\n') if shipment.notes else '') + \
                ('FEDEX_ETD | ' if result.get('paperless') else 'FEDEX | ') + ' | '.join(bits)
            extra.append('notes')
        if extra:
            shipment.save(update_fields=extra)
        for note in result.get('notes') or []:
            messages.warning(request, f'⚠️ {note}')

        order = shipment.order                 # трек-номер і перевізник у замовлення — як UPS / DHL
        if order:
            order_fields = []
            if _should_set_order_tn(order, shipment.tracking_number):
                order.tracking_number = shipment.tracking_number
                order_fields.append('tracking_number')
            if not order.shipping_courier:
                order.shipping_courier = 'FedEx'
                order_fields.append('shipping_courier')
            from shop.label_status import after_label     # «Отримано» → «В обробці» або правило магазину
            after_label(order, order_fields)
            if order_fields:
                order.save(update_fields=order_fields)

        svc_name = FEDEX_SERVICES.get(service_code, service_code)
        messages.success(
            request,
            f'✅ FedEx відправлення створено! Трекінг: {shipment.tracking_number} '
            f'| Сервіс: {svc_name} | Вартість: {result.get("total_charge", "—")} {result.get("currency", "EUR")}'
        )
        return redirect(reverse('admin:shipping_shipment_change', args=[shipment.pk]))

    @staticmethod
    def _save_customs_weights_to_products(request, shipment) -> None:
        if request.POST.get("ca_save_weights") != "1":
            return
        from .services.packing_list_service import fill_missing_product_weights
        items = (shipment.customs_articles or {}).get("customs_line_items") or []
        pairs = [(it.get("sku"), it.get("weight")) for it in items
                 if it.get("sku") and it.get("weight") and not it.get("weight_auto")]
        updated = fill_missing_product_weights(pairs)
        if updated:
            messages.info(request, "💾 Вагу нетто записано в картки товарів: " +
                          ", ".join(f"{sku} — {g.normalize():f} г" for sku, g in updated))

    @staticmethod
    def _apply_ups_payers_from_post(shipment, request) -> None:
        P = request.POST
        if 'ups_billing' not in P:
            return
        valid = ('shipper', 'receiver', 'third_party')
        addr_keys = ('name', 'company', 'street', 'city', 'state')
        addresses = {}

        billing = P['ups_billing'] if P['ups_billing'] in valid else 'shipper'
        shipment.ups_billing         = billing
        shipment.ups_billing_account = P.get('ups_billing_account', '').strip()
        if billing == 'receiver':
            shipment.ups_billing_postal  = shipment.recipient_zip
            shipment.ups_billing_country = (shipment.recipient_country or '').upper()[:2]
        else:
            shipment.ups_billing_postal  = P.get('ups_billing_postal', '').strip()
            shipment.ups_billing_country = P.get('ups_billing_country', '').strip().upper()[:2]
        if billing == 'third_party':
            addresses['billing'] = {k: P.get(f'ups_billing_tp_{k}', '').strip() for k in addr_keys}

        duties = P.get('ups_duties_billing', 'receiver')
        duties = duties if duties in valid else 'receiver'
        shipment.ups_duties_billing = duties
        if duties == 'third_party':
            shipment.ups_duties_account = P.get('ups_duties_account', '').strip()
            shipment.ups_duties_postal  = P.get('ups_duties_postal', '').strip()
            shipment.ups_duties_country = P.get('ups_duties_country', '').strip().upper()[:2]
            addresses['duties'] = {k: P.get(f'ups_duties_tp_{k}', '').strip() for k in addr_keys}
        else:
            shipment.ups_duties_account = shipment.ups_duties_postal = shipment.ups_duties_country = ''
        shipment.ups_payer_addresses = addresses

    @staticmethod
    def _ups_payer_dicts(shipment):
        addrs = shipment.ups_payer_addresses or {}
        billing = None
        if shipment.ups_billing != 'shipper':
            billing = {
                'party':   shipment.ups_billing,
                'account': shipment.ups_billing_account,
                'postal':  shipment.ups_billing_postal,
                'country': shipment.ups_billing_country,
            }
            if shipment.ups_billing == 'receiver':
                billing.update(street=shipment.recipient_street, city=shipment.recipient_city,
                               state=shipment.recipient_state,
                               postal=billing['postal'] or shipment.recipient_zip,
                               country=billing['country'] or shipment.recipient_country)
            else:
                billing.update(addrs.get('billing') or {})
        duties = {
            'party':   shipment.ups_duties_billing,
            'account': shipment.ups_duties_account,
            'postal':  shipment.ups_duties_postal,
            'country': shipment.ups_duties_country,
            **(addrs.get('duties') or {}),
        }
        return billing, duties

    def _ups_extract_shipper(self, shipment) -> dict:
        """Адреса відправника: shipment.sender_* → fallback carrier.*"""
        c = shipment.carrier
        return {
            'name':         shipment.sender_name    or c.sender_name or c.sender_company or 'Sender',
            'company':      shipment.sender_company or c.sender_company or '',
            'address_line': shipment.sender_street  or c.sender_street or '',
            'city':         shipment.sender_city    or c.sender_city   or '',
            'state':        shipment.sender_state   or '',
            'postal':       shipment.sender_zip     or c.sender_zip    or '',
            'country':      shipment.sender_country or c.sender_country or 'DE',
            'phone':        shipment.sender_phone   or c.sender_phone  or '',
            'email':        shipment.sender_email   or c.sender_email  or '',
        }

    def _ups_extract_address(self, shipment) -> dict:
        return {
            'name':         shipment.recipient_name or shipment.recipient_company or 'Recipient',
            'company':      shipment.recipient_company or '',
            'address_line': shipment.recipient_street or '',
            'city':         shipment.recipient_city or '',
            'state':        shipment.recipient_state or '',
            'postal':       shipment.recipient_zip or '',
            'country':      shipment.recipient_country or 'DE',
            'phone':        shipment.recipient_phone or '',
            'email':        shipment.recipient_email or '',
        }

    def _ups_extract_packages(self, shipment) -> list:
        # Якщо є окремі ShipmentPackage — використати їх
        pkgs = list(shipment.packages.all())
        if pkgs:
            result = []
            for p in pkgs:
                for _ in range(p.quantity or 1):
                    result.append({
                        'weight_kg': float(p.weight_kg or 1),
                        'length_cm': float(p.length_cm or 20),
                        'width_cm':  float(p.width_cm or 15),
                        'height_cm': float(p.height_cm or 10),
                    })
            return result
        return [{
            'weight_kg': float(shipment.weight_kg or 1),
            'length_cm': float(shipment.length_cm or 20),
            'width_cm':  float(shipment.width_cm or 15),
            'height_cm': float(shipment.height_cm or 10),
        }]

    def _ups_extract_customs(self, shipment) -> dict:
        order = shipment.order
        order_ref = f'Order #{order.order_number}' if order else (shipment.description or f'Shipment #{shipment.pk}')
        # Пропустити якщо внутрішнє відправлення
        dest = (shipment.recipient_country or '').upper()
        shipper_country = (shipment.sender_country or '').upper()
        if not shipper_country:
            from .ups_client import UPSClient
            try:
                shipper_country = UPSClient().carrier.sender_country or 'DE'
            except Exception:
                shipper_country = 'DE'
        shipper_country = shipper_country.upper()
        from .services.jumingo import JumingoService as _JS
        _EU = _JS._EU_COUNTRIES
        if dest == shipper_country or (dest in _EU and shipper_country in _EU):
            return None

        reason_map = {
            'Commercial': 'SALE',
            'Gift':       'GIFT',
            'Sample':     'SAMPLE',
            'Return':     'RETURN',
            'Repair':     'SAMPLE',   # UPS uses SAMPLE for Repair in customs context
            'Personal':   'OTHER',
            'Other':      'OTHER',
            'Claim':      'OTHER',    # legacy compat
        }
        currency = shipment.declared_currency or 'USD'
        contents_type = reason_map.get(shipment.export_reason, 'SALE')
        saved_ca = shipment.customs_articles or {}
        terms_of_shipment = saved_ca.get('incoterm') or getattr(shipment, 'incoterm', '') or 'DAP'

        # ── Пріоритет: customs_articles збережені з форми ──────────────────
        saved = shipment.customs_articles or {}
        saved_lines = saved.get('customs_line_items') or []
        if saved_lines:
            items = []
            for li in saved_lines:
                if not li.get('description', '').strip():
                    continue
                qty = int(li.get('quantity') or 1)
                pkg_kg = float(shipment.weight_kg or 0.1)
                is_auto = li.get('weight_auto', not bool(li.get('weight')))
                if is_auto:
                    w_per_unit = round(pkg_kg / max(1, qty), 5)
                else:
                    w_per_unit = float(li.get('weight') or 0) or round(pkg_kg / max(1, qty), 5)
                items.append({
                    'description': li.get('description', '')[:35],
                    'quantity':    qty,
                    'value':       float(li.get('value') or 0),
                    'weight_kg':   w_per_unit,  # per unit
                    'weight_auto': is_auto,
                    'hs_code':     li.get('customs_number', '') or '',
                    'country':     (li.get('origin_country') or shipper_country).upper(),
                })
            if items:
                return {
                    'description':      order_ref,
                    'value_usd':        sum(i['value'] for i in items),
                    'currency':         (saved_lines[0].get('currency') or currency).upper(),
                    'contents_type':    contents_type,
                    'terms_of_shipment': terms_of_shipment,
                    'items':            items,
                }

        # ── Fallback: будуємо з рядків замовлення ──────────────────────────
        items = []
        for line in (order.lines.select_related('product').all() if order else []):
            product = getattr(line, 'product', None)
            qty = int(getattr(line, 'qty', None) or getattr(line, 'quantity', 1) or 1)
            items.append({
                'description': str(product)[:35] if product else (shipment.description or 'Goods'),
                'quantity':    qty,
                'value':       float(getattr(line, 'total_price', 0) or 0),
                'weight_kg':   float(getattr(product, 'weight', 0.1) or 0.1) if product else 0.1,
                'hs_code':     getattr(product, 'hs_code', '') or '',
                'country':     shipper_country,
            })

        if not items:
            return {
                'description':      shipment.description or order_ref,
                'value_usd':        float(shipment.declared_value or 0),
                'currency':         currency,
                'contents_type':    contents_type,
                'terms_of_shipment': terms_of_shipment,
                'items':            [],
            }

        return {
            'description':      order_ref,
            'value_usd':        sum(i['value'] for i in items),
            'currency':         currency,
            'contents_type':    contents_type,
            'terms_of_shipment': terms_of_shipment,
            'items':            items,
        }

    # ── DHL Track Lookup (standalone) ────────────────────────────────────────

    def dhl_track_lookup_view(self, request):
        from .services.dhl import get_tracking as dhl_get_tracking

        # Будь-який активний DHL carrier з api_key — той самий що й для тарифів
        dhl_carrier = (
            Carrier.objects
            .filter(carrier_type="dhl", is_active=True)
            .exclude(api_key="")
            .order_by("-is_default", "pk")
            .first()
        )

        tracking_number = request.GET.get("tn", "").strip()
        result = None
        error  = None
        no_key = not dhl_carrier

        if tracking_number and dhl_carrier:
            result = dhl_get_tracking(dhl_carrier, tracking_number)
            if result.get("error"):
                error  = result["error"]
                result = None

        return render(request, "admin/shipping/dhl_track_lookup.html", {
            **self.admin_site.each_context(request),
            "title":           "🔍 DHL Трекінг",
            "tracking_number": tracking_number,
            "result":          result,
            "error":           error,
            "no_key":          no_key,
            "dhl_carrier":     dhl_carrier,
        })

    # ── UPS Track Lookup (standalone) ────────────────────────────────────────

    def ups_track_lookup_view(self, request):
        from .ups_client import UPSClient, UPSError

        ups_carrier = (
            Carrier.objects
            .filter(carrier_type="ups", is_active=True)
            .exclude(api_key="")
            .order_by("-is_default", "pk")
            .first()
        )

        tracking_number = request.GET.get("tn", "").strip()
        result = None
        error  = None
        no_key = not ups_carrier

        if tracking_number and ups_carrier:
            try:
                client = UPSClient(ups_carrier)
                result = client.track(tracking_number)
                if result.get("status") == "UNKNOWN" and not result.get("events"):
                    error  = result.get("status_description") or "Не вдалося отримати статус"
                    result = None
            except UPSError as e:
                error = str(e)
            except Exception as e:
                error = f"{type(e).__name__}: {e}"

        return render(request, "admin/shipping/ups_track_lookup.html", {
            **self.admin_site.each_context(request),
            "title":       "🔍 UPS Трекінг",
            "tracking_number": tracking_number,
            "result":      result,
            "error":       error,
            "no_key":      no_key,
            "ups_carrier": ups_carrier,
        })

    def fedex_track_lookup_view(self, request):
        from .fedex_client import FedExClient, FedExError
        fedex_carrier = (
            Carrier.objects
            .filter(carrier_type="fedex", is_active=True)
            .exclude(api_key="")
            .order_by("-is_default", "pk")
            .first()
        )
        tracking_number = request.GET.get("tn", "").strip()
        result = None
        error  = None
        no_key = not fedex_carrier

        if tracking_number and fedex_carrier:
            try:
                client = FedExClient(fedex_carrier)
                result = client.track(tracking_number)
                if result.get("status") == "UNKNOWN" and not result.get("events"):
                    error  = result.get("status_description") or "Не вдалося отримати статус"
                    result = None
            except FedExError as e:
                error = str(e)
            except Exception as e:
                error = f"{type(e).__name__}: {e}"

        return render(request, "admin/shipping/fedex_track_lookup.html", {
            **self.admin_site.each_context(request),
            "title":           "🔍 FedEx Трекінг",
            "tracking_number": tracking_number,
            "result":          result,
            "error":           error,
            "no_key":          no_key,
            "fedex_carrier":   fedex_carrier,
        })

    # ── Compare rates (AJAX) ──────────────────────────────────────────────────

    def compare_rates_view(self, request):
        """AJAX POST — повертає тарифи усіх активних перевізників у JSON."""
        import json

        if request.method != "POST":
            return JsonResponse({"error": "POST only"}, status=405)

        try:
            body = json.loads(request.body)
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        # Multi-package: якщо є масив коробок — агрегуємо
        packages_raw = body.get("packages") or []
        if packages_raw:
            try:
                total_weight = 0.0
                first = packages_raw[0]
                length = int(float(first.get("length_cm") or 20))
                width  = int(float(first.get("width_cm")  or 15))
                height = int(float(first.get("height_cm") or 10))
                for p in packages_raw:
                    qty = max(1, int(p.get("quantity") or 1))
                    total_weight += float(p.get("weight_kg") or 1) * qty
                weight = round(max(0.1, total_weight), 3)
            except (ValueError, TypeError, IndexError):
                weight, length, width, height = 1.0, 20, 15, 10
                packages_raw = []
        else:
            try:
                weight = float(body.get("weight_kg") or 1)
                length = int(float(body.get("length_cm") or 20))
                width  = int(float(body.get("width_cm")  or 15))
                height = int(float(body.get("height_cm") or 10))
            except (ValueError, TypeError):
                weight, length, width, height = 1.0, 20, 15, 10

        dest_country   = (body.get("recipient_country") or "").upper().strip()
        dest_postal    = (body.get("recipient_zip")     or "").strip()
        dest_city      = (body.get("recipient_city")    or "").strip()
        insurance_type = (body.get("insurance_type")   or "none").strip()
        try:
            declared_value = float(body.get("declared_value") or 1)
        except (ValueError, TypeError):
            declared_value = 1.0

        # Sender override from form (user can edit sender fields)
        sender_override = {
            "name":         (body.get("sender_name")    or "").strip(),
            "address_line": (body.get("sender_street")  or "").strip(),
            "city":         (body.get("sender_city")    or "").strip(),
            "postal":       (body.get("sender_zip")     or "").strip(),
            "country":      (body.get("sender_country") or "").upper().strip(),
            "state":        (body.get("sender_state")   or "").upper().strip(),
        }
        dest_state = (body.get("recipient_state") or "").upper().strip()

        if not dest_country:
            return JsonResponse({"error": "Вкажіть країну отримувача"}, status=400)

        from .services.dhl import _EU_COUNTRIES
        is_customs = dest_country not in _EU_COUNTRIES

        carriers = Carrier.objects.filter(is_active=True).order_by("-is_default", "name")
        results  = []

        for carrier in carriers:
            entry = {
                "carrier_id":   carrier.pk,
                "carrier_name": carrier.name,
                "carrier_type": carrier.carrier_type,
                "products":     [],
                "error":        None,
                "note":         None,
            }

            if carrier.carrier_type == "dhl":
                if carrier.api_key and carrier.api_secret:
                    from .services.dhl import get_rates as _dhl_rates
                    # Кожна коробка окремо; відправник з форми (посилка до нас — справжній відправник)
                    _origin = ({"country": sender_override["country"], "postal": sender_override["postal"],
                                "city": sender_override["city"]} if sender_override["country"] else None)
                    # Акаунт: авто (за країною відправника) / експорт / імпорт — перемикач у порівнянні
                    from .services.dhl import ACCOUNT_CHOICES, account_choice
                    choice = body.get("dhl_account") if body.get("dhl_account") in ACCOUNT_CHOICES else "auto"
                    acct, acct_kind = account_choice(carrier, sender_override["country"] or carrier.sender_country,
                                                     choice)
                    entry["dhl_account"] = {
                        "choice": choice, "number": acct, "kind": acct_kind,
                        "export": (carrier.connection_uuid or "").strip(),
                        "import": (carrier.import_account or "").strip(),
                    }
                    r = _dhl_rates(carrier, dest_country, dest_postal, dest_city,
                                   weight, length, width, height,
                                   is_customs_declarable=is_customs,
                                   account_number=acct,
                                   packages=packages_raw or None, origin=_origin)
                    entry["products"] = r.get("products") or []
                    entry["error"]    = r.get("error")
                    entry["unpriced"] = r.get("unpriced") or []
                else:
                    entry["error"] = "API ключ не налаштовано"

            elif carrier.carrier_type == "jumingo":
                if carrier.api_key:
                    service = get_service(carrier)
                    # Видаляємо попередній preview щоб не накопичувались orphan-відправки
                    prev_key = f"jumingo_preview_{carrier.pk}"
                    old_preview = request.session.get(prev_key)
                    if old_preview:
                        service.delete_shipment(old_preview)
                        del request.session[prev_key]
                    r = service.get_rates_preview(
                        dest_country, dest_postal, dest_city,
                        weight, length, width, height,
                        insurance_type=insurance_type,
                        declared_value=declared_value,
                        packages=packages_raw or None,          # кожна коробка окремо
                        origin=({"country": sender_override["country"], "postal": sender_override["postal"],
                                 "city": sender_override["city"]} if sender_override["country"] else None),
                    )
                    preview_id = r.get("preview_id", "")
                    if preview_id:
                        request.session[prev_key] = preview_id
                    products = []
                    for t in (r.get("tariffs") or []):
                        shipper = (t.get("shipper") or {}).get("name", "")
                        svc     = t.get("name", "")
                        transit = None
                        try:
                            transit = ((t.get("dates") or {})
                                       .get("transit_time_range", {})
                                       .get("days"))
                        except Exception:
                            pass
                        products.append({
                            "name":         f"{shipper} {svc}".strip(),
                            "code":         str(t.get("id", "")),
                            "price":        float(t.get("price_brutto") or 0),
                            "currency":     t.get("currency", "EUR"),
                            "transit_days": transit,
                            "delivery_date": "",
                            "shipper":      shipper,
                            "tariff_id":    str(t.get("id", "")),
                        })
                    entry["products"]   = products
                    entry["preview_id"] = preview_id
                    entry["error"]      = r.get("error")
                else:
                    entry["error"] = "API ключ не налаштовано"

            elif carrier.carrier_type == "ups":
                if carrier.api_key and carrier.api_secret and carrier.connection_uuid:
                    from .ups_client import UPSClient, UPSError
                    try:
                        client = UPSClient(carrier)
                        to_addr = {
                            'name':         'Recipient',
                            'address_line': '',
                            'city':         dest_city,
                            'postal':       dest_postal,
                            'country':      dest_country,
                            'state':        dest_state,
                        }
                        from_addr_ups = {
                            'name':         sender_override.get('name') or carrier.sender_name or carrier.sender_company or '',
                            'address_line': sender_override.get('address_line') or carrier.sender_street or '',
                            'city':         sender_override.get('city') or carrier.sender_city or '',
                            'postal':       sender_override.get('postal') or carrier.sender_zip or '',
                            'country':      sender_override.get('country') or carrier.sender_country or 'DE',
                            'state':        sender_override.get('state') or carrier.sender_state or '',
                        }
                        pkgs = _each_box(packages_raw, weight, length, width, height)
                        rates = client.get_rates(to_addr, pkgs, from_address=from_addr_ups)
                        entry["products"] = [
                            {
                                "name":                   r['name'],
                                "code":                   r['code'],
                                "price":                  float(r['display_price']),
                                "currency":               r['currency'],
                                "transit_days":           r.get('transit_days'),
                                "delivery_date":          r.get('delivery_date') or '',
                                "guaranteed":             r.get('guaranteed', False),
                                "pricing_source":         r.get('pricing_source', 'reference'),
                                "negotiated_total":       float(r['negotiated_total']) if r.get('negotiated_total') else None,
                                "reference_total":        float(r['reference_total']) if r.get('reference_total') else None,
                                "savings":                float(r['savings']) if r.get('savings') else None,
                                "delivery_days":          r.get('delivery_days'),
                                "delivery_date_estimated": r.get('delivery_date_estimated') or '',
                                "delivery_label":         r.get('delivery_label'),
                            }
                            for r in rates
                        ]
                    except UPSError as e:
                        entry["error"] = str(e)
                    except Exception as e:
                        entry["error"] = f"{type(e).__name__}: {str(e)[:200]}"
                else:
                    entry["error"] = "UPS: заповніть Client ID, Client Secret і Account Number"

            elif carrier.carrier_type == "fedex":
                if carrier.api_key and carrier.api_secret and carrier.connection_uuid:
                    from .fedex_client import FedExClient, FedExError
                    try:
                        client = FedExClient(carrier)
                        to_addr = {
                            'name':         'Recipient',
                            'address_line': '',
                            'city':         dest_city,
                            'postal':       dest_postal,
                            'country':      dest_country,
                            'state':        dest_state,
                        }
                        from_addr_fedex = {
                            'name':         sender_override.get('name') or carrier.sender_name or carrier.sender_company or '',
                            'address_line': sender_override.get('address_line') or carrier.sender_street or '',
                            'city':         sender_override.get('city') or carrier.sender_city or '',
                            'postal':       sender_override.get('postal') or carrier.sender_zip or '',
                            'country':      sender_override.get('country') or carrier.sender_country or 'DE',
                            'state':        sender_override.get('state') or carrier.sender_state or '',
                        }
                        pkgs = _each_box(packages_raw, weight, length, width, height)
                        rates = client.get_rates(to_addr, pkgs, from_address=from_addr_fedex)
                        entry["products"] = [
                            {
                                "name":          r['name'],
                                "code":          r['code'],
                                "price":         float(r['price']),
                                "currency":      r['currency'],
                                "transit_days":  r.get('transit_days'),
                                "delivery_date": r.get('delivery_date') or '',
                                "guaranteed":    r.get('guaranteed', False),
                            }
                            for r in rates
                        ]
                    except FedExError as e:
                        entry["error"] = str(e)
                    except Exception as e:
                        entry["error"] = f"{type(e).__name__}: {str(e)[:200]}"
                else:
                    entry["error"] = "FedEx: заповніть Client ID, Client Secret і Account Number"

            else:
                entry["note"] = "Rate shopping не підтримується"

            results.append(entry)

        # Sender address: prefer form-submitted values, fall back to first carrier
        first_carrier = carriers.first()
        from_address = {
            "name":    sender_override.get("name")    or (first_carrier.sender_name or first_carrier.sender_company if first_carrier else ""),
            "street":  sender_override.get("address_line") or (first_carrier.sender_street if first_carrier else ""),
            "city":    sender_override.get("city")    or (first_carrier.sender_city    if first_carrier else ""),
            "zip":     sender_override.get("postal")  or (first_carrier.sender_zip     if first_carrier else ""),
            "country": sender_override.get("country") or (first_carrier.sender_country if first_carrier else ""),
        }

        # Normalize packages for display
        display_packages = []
        if packages_raw:
            for p in packages_raw:
                display_packages.append({
                    "weight_kg": round(float(p.get("weight_kg") or 1), 3),
                    "length_cm": int(float(p.get("length_cm") or 20)),
                    "width_cm":  int(float(p.get("width_cm")  or 15)),
                    "height_cm": int(float(p.get("height_cm") or 10)),
                    "quantity":  max(1, int(p.get("quantity") or 1)),
                })

        return JsonResponse({
            "results":          results,
            "weight":           weight,
            "total_weight_kg":  round(weight, 3),
            "dims":             f"{length}×{width}×{height}",
            "packages":         display_packages,
            "from_address":     from_address,
            "advice":           self._ship_advice(request, body.get("order_id"), results),
        })

    def _ship_advice(self, request, order_id, results):
        """🤖 Агент відправки: рекомендований тариф з причиною (shipping/services/ship_advice.py) — лише людині, яка
        бачить замовлення; збій — без рекомендації, тарифи показуються як були."""
        from sales.models import SalesOrder
        if not str(order_id or "").isdigit() or not request.user.has_perm("sales.view_salesorder"):
            return None
        order = SalesOrder.objects.filter(pk=int(order_id)).first()
        if order is None:
            return None
        try:
            from .services import ship_advice
            return ship_advice.recommend(order, results)
        except Exception as e:  # noqa: BLE001
            logger.warning("ship advice for order %s: %s", order_id, e)
            return None

    # ── Submit → Jumingo API ──────────────────────────────────────────────────

    def submit_view(self, request, shipment_id):
        shipment = get_object_or_404(Shipment, pk=shipment_id)

        allowed = (Shipment.Status.DRAFT, Shipment.Status.ERROR, Shipment.Status.SUBMITTED)
        if shipment.status not in allowed:
            messages.warning(request, "Неможливо перенадіслати відправлення в поточному статусі.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        # DHL — автоматично відкриваємо тарифи
        if shipment.carrier and shipment.carrier.carrier_type == "dhl":
            return redirect(reverse("admin:shipping_shipment_dhl_rates", args=[shipment.pk]))

        SUBMIT_SUPPORTED = ("jumingo",)
        if shipment.carrier and shipment.carrier.carrier_type not in SUBMIT_SUPPORTED:
            messages.error(
                request,
                f"❌ Перевізник «{shipment.carrier.name}» ({shipment.carrier.get_carrier_type_display()}) "
                f"не підтримує створення відправлень через Minerva.",
            )
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        service = get_service(shipment.carrier)
        result  = service.create_shipment(shipment)

        shipment.raw_request  = result.raw_request
        shipment.raw_response = result.raw_response

        if result.success:
            shipment.status              = Shipment.Status.SUBMITTED
            shipment.carrier_shipment_id = result.carrier_shipment_id
            shipment.submitted_at        = timezone.now()
            shipment.error_message       = ""
            shipment.save()
            messages.success(
                request,
                f"✅ Відправлення #{shipment.pk} створено в Jumingo! "
                f"ID: {result.carrier_shipment_id}. Оберіть тариф і оплатіть на Jumingo."
            )
            # Перенаправляємо на сторінку тарифів
            return redirect(reverse("admin:shipping_shipment_rates", args=[shipment.pk]))
        else:
            shipment.status        = Shipment.Status.ERROR
            shipment.error_message = result.error_message
            shipment.save()
            messages.error(request, f"❌ Помилка Jumingo API: {result.error_message}")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

    # ── Тарифи ───────────────────────────────────────────────────────────────

    def rates_view(self, request, shipment_id):
        """Показує доступні тарифи для відправлення."""
        import json
        shipment = get_object_or_404(Shipment, pk=shipment_id)

        rates_data = {}
        if shipment.carrier_shipment_id:
            service    = get_service(shipment.carrier)
            rates_data = service.get_rates(shipment.carrier_shipment_id)

        from .services.jumingo import JUMINGO_APP_URL
        return render(request, "admin/shipping/shipment_rates.html", {
            **self.admin_site.each_context(request),
            "shipment":      shipment,
            "tariffs":       rates_data.get("tariffs", []),
            "rates_error":   rates_data.get("error", ""),
            "rates_raw":     json.dumps(rates_data, ensure_ascii=False, indent=2)[:8000],
            "jumingo_url":   f"{JUMINGO_APP_URL}/de-de/shipments/",
            "resubmit_url":  reverse("admin:shipping_shipment_submit", args=[shipment.pk]),
            "title":         f"Тарифи — #{shipment.pk} → {shipment.recipient_name}",
        })

    # ── Оновлення трекінгу ────────────────────────────────────────────────────

    def track_view(self, request, shipment_id):
        """Вручну оновлює статус і трекінг (Jumingo / UPS / DHL / FedEx)."""
        from shipping.services.tracking_engine import track_with_fallback

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if not (shipment.carrier_shipment_id or shipment.tracking_number):
            messages.warning(request, "⚠️ Відправлення не має ID/трекінг-номера.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        changed, log_entries = track_with_fallback(shipment)

        successful = [e for e in log_entries if not e.get("error")]
        failed     = [e for e in log_entries if e.get("error")]

        if not successful:
            errs = "; ".join(f"{e['tracker']}: {e['error']}" for e in failed)
            messages.error(request, f"❌ Помилка трекінгу: {errs}")
        else:
            tracker_used = successful[0]["tracker"].upper()
            shipment.refresh_from_db()
            if changed:
                messages.success(
                    request,
                    f"✅ [{tracker_used}] Статус оновлено: {shipment.get_status_display()}"
                )
            else:
                messages.info(request, f"ℹ️ [{tracker_used}] Без змін — статус актуальний.")

        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

    # ── Пряма синхронізація даних Jumingo (ціна, сервіс, мітка) ─────────────

    def jumingo_sync_view(self, request, shipment_id):
        """Отримує актуальні дані від Jumingo API (ціна, сервіс, label, ETA)
        і зберігає в Shipment — незалежно від UPS-трекінгу.

        GET /v1/orders/{order_number} — структура відрізняється від /v1/shipments/.
        Парсимо відповідь напряму, не через _apply_tracking_update.
        """
        import requests as _req
        from decimal import Decimal, InvalidOperation

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if not (shipment.carrier_shipment_id or shipment.jumingo_order_number):
            messages.warning(request, "⚠️ Відправлення не має Jumingo ID або номера замовлення.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        service = get_service(shipment.carrier)
        if not service:
            messages.error(request, "❌ Jumingo сервіс не налаштований.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        from tabele.api_logger import logged_request

        # ── Крок 1: GET /v1/orders/{order_number} ────────────────────────────
        data = {}
        if shipment.jumingo_order_number:
            try:
                resp = logged_request(
                    'jumingo', 'sync_order', 'GET',
                    f"{service._base()}/orders/{shipment.jumingo_order_number}",
                    _req.get, headers=service._headers(), timeout=15,
                )
                if resp.status_code == 200:
                    data = resp.json()
                else:
                    raw = {}
                    try:
                        raw = resp.json()
                    except Exception:
                        pass
                    err = raw.get("detail") or raw.get("message") or f"HTTP {resp.status_code}"
                    messages.error(request, f"❌ Jumingo orders: {err}")
                    return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))
            except Exception as e:
                messages.error(request, f"❌ Jumingo orders помилка: {e}")
                return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))
        elif shipment.carrier_shipment_id:
            data = service.track(shipment.carrier_shipment_id, jumingo_order_number="")
            if data.get("error"):
                messages.error(request, f"❌ Jumingo: {data['error']}")
                return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        if not data:
            messages.warning(request, "⚠️ Jumingo повернув порожню відповідь.")
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

        # ── Крок 2: Парсинг orders-структури (/v1/orders/{id} response) ──────
        update_fields = []
        docs     = data.get("documents") or {}
        shipments_list = data.get("shipments") or []

        # Jumingo order number (без "B-" префіксу)
        order_num = docs.get("orderNumber") or docs.get("id") or ""
        if order_num and order_num != shipment.jumingo_order_number:
            shipment.jumingo_order_number = order_num
            update_fields.append("jumingo_order_number")

        # Carrier price — gross = повна сума (з ПДВ)
        gross = data.get("gross")
        if gross is not None:
            try:
                new_price = Decimal(str(gross))
                if new_price != shipment.carrier_price:
                    shipment.carrier_price    = new_price
                    shipment.carrier_currency = data.get("currency", "EUR")
                    update_fields += ["carrier_price", "carrier_currency"]
            except InvalidOperation:
                pass

        # Tracking number from shipments list
        for s in shipments_list:
            tn = s.get("trackingNumber") or ""
            if tn and tn != shipment.tracking_number:
                shipment.tracking_number = tn
                update_fields.append("tracking_number")
                break

        # Store full orders response for rich display on detail page
        shipment.raw_response = data
        update_fields.append("raw_response")

        if update_fields:
            shipment.save(update_fields=list(dict.fromkeys(update_fields)))

        changed = bool([f for f in update_fields if f != "raw_response"])
        if changed:
            messages.success(request, "✅ Дані від Jumingo оновлено (ціна, трекінг, документи).")
        else:
            messages.info(request, "ℹ️ Jumingo — без змін, дані актуальні.")

        return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]))

    # ── Вибір тарифу (Variant 2) ─────────────────────────────────────────────

    def select_tariff_view(self, request, shipment_id):
        """Зберігає обраний тариф в Minerva + PATCH до Jumingo → редірект на Jumingo."""
        from datetime import date, timedelta
        shipment = get_object_or_404(Shipment, pk=shipment_id)

        tariff_id    = request.GET.get("tariff_id", "")
        tariff_name  = request.GET.get("name", "")
        tariff_price = request.GET.get("price", "")
        shipper_name = request.GET.get("shipper", "")

        if not tariff_id:
            messages.error(request, "❌ Не передано tariff_id.")
            return redirect(reverse("admin:shipping_shipment_rates", args=[shipment.pk]))

        # Зберегти тариф в Minerva
        from decimal import Decimal, InvalidOperation
        try:
            shipment.carrier_price = Decimal(tariff_price)
        except (InvalidOperation, TypeError):
            pass
        shipment.carrier_service    = f"{shipper_name} — {tariff_name}" if shipper_name else tariff_name
        shipment.selected_tariff_id = tariff_id
        shipment.carrier_currency   = "EUR"
        shipment.save(update_fields=[
            "carrier_price", "carrier_service", "selected_tariff_id", "carrier_currency"
        ])

        # Тариф збережено → показуємо preview перед відправкою на Jumingo API
        return redirect(reverse("admin:shipping_shipment_jumingo_confirm", args=[shipment.pk]))

    # ── Проксі-завантаження документів Jumingo (мітка, рахунок, підтвердження) ─

    def jumingo_document_view(self, request, shipment_id, doc_type, filename):
        """Повертає PDF документ Jumingo через base64-декодування з /v1/orders/{id}/documents.

        Відповідь API: {
          "labels":        {"s_xxx": {"name": "L-xxx.pdf", "type": "label", "file": "<base64>"}},
          "invoices":      [{"name": "R-xxx.pdf", "type": "invoice",            "file": "<base64>"}],
          "confirmations": [{"name": "A-xxx.pdf", "type": "orderconfirmation",  "file": "<base64>"}],
        }
        """
        import base64
        from django.http import HttpResponse, HttpResponseBadRequest

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order_num = shipment.jumingo_order_number
        if not order_num:
            return HttpResponseBadRequest("No Jumingo order number on this shipment.")
        service = get_service(shipment.carrier)
        if not service:
            return HttpResponseBadRequest("Jumingo service not configured.")

        try:
            docs_data = service.get_order_documents(order_num)
        except Exception as e:
            return HttpResponse(f"Jumingo API error: {e}", status=502,
                                content_type="text/plain; charset=utf-8")

        pdf_b64 = None
        out_filename = filename

        if doc_type == "label":
            labels = docs_data.get("labels") or {}
            items = labels.values() if isinstance(labels, dict) else labels
            for v in items:
                if isinstance(v, dict) and v.get("file"):
                    pdf_b64 = v["file"]
                    out_filename = v.get("name") or filename
                    break
        elif doc_type == "invoice":
            for item in (docs_data.get("invoices") or []):
                if isinstance(item, dict) and item.get("file"):
                    pdf_b64 = item["file"]
                    out_filename = item.get("name") or filename
                    break
        elif doc_type in ("orderconfirmation", "confirmation"):
            for item in (docs_data.get("confirmations") or []):
                if isinstance(item, dict) and item.get("file"):
                    pdf_b64 = item["file"]
                    out_filename = item.get("name") or filename
                    break

        if not pdf_b64:
            return HttpResponse(
                f"Документ '{doc_type}' не знайдено у замовленні {order_num}.\n"
                f"Завантажте вручну: https://app.jumingo.com/orders/{order_num}",
                status=404, content_type="text/plain; charset=utf-8",
            )

        try:
            pdf_bytes = base64.b64decode(pdf_b64)
        except Exception as e:
            return HttpResponse(f"PDF decode error: {e}", status=502,
                                content_type="text/plain; charset=utf-8")

        resp = HttpResponse(pdf_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{out_filename}"'
        return resp

    # ── Бронювання через API (Variant 3) ─────────────────────────────────────

    def book_view(self, request, shipment_id):
        """GET — сторінка підтвердження (посилання саме нічого не замовляє); POST /v1/orders → label → Shipment.
        Оформлюється лише раз (атомарне захоплення, як UPS / DHL / FedEx): подвійне натискання чи друга вкладка
        не створять друге платне замовлення в Jumingo."""
        shipment = get_object_or_404(Shipment, pk=shipment_id)

        if not shipment.selected_tariff_id:
            messages.error(request, "❌ Спочатку оберіть тариф.")
            return redirect(reverse("admin:shipping_shipment_rates", args=[shipment.pk]))
        if shipment.jumingo_order_number:
            messages.warning(request, f"⚠️ Відправлення #{shipment.pk} уже замовлене в Jumingo "
                                      f"(#{shipment.jumingo_order_number}) — повторно не замовляємо.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))
        if request.method != "POST":
            return self._jumingo_confirm(request, shipment)
        claimed = Shipment.objects.filter(
            pk=shipment.pk, jumingo_order_number="", tracking_number="", status__in=self.BOOKABLE,
        ).update(status=Shipment.Status.SUBMITTED, error_message="")
        if not claimed:
            return self._booking_refused(request, shipment, "Jumingo")
        shipment.status = Shipment.Status.SUBMITTED
        try:
            return self._jumingo_book(request, shipment)
        except Exception as exc:  # noqa: BLE001 — зв'язок обірвався: можна повторити, але спершу перевірити в Jumingo
            logger.exception("Jumingo booking failed for shipment %s", shipment.pk)
            self._jumingo_failed(shipment, f"Збій під час замовлення: {exc}")
            messages.error(request, f"❌ Збій під час замовлення в Jumingo: {exc}. Перш ніж замовляти знову, "
                                    f"перевірте в Jumingo, чи замовлення не створено.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

    @staticmethod
    def _jumingo_failed(shipment, text):
        Shipment.objects.filter(pk=shipment.pk, status=Shipment.Status.SUBMITTED).update(
            status=Shipment.Status.ERROR, error_message=str(text)[:2000])

    def _jumingo_confirm(self, request, shipment):
        from django.http import HttpResponse
        from django.template import RequestContext, Template
        page = Template(
            '{% extends "admin/base_site.html" %}{% block content %}'
            '<h1>⚡ Замовити відправлення #{{ s.pk }} через Jumingo API</h1>'
            '<p>Тариф: <b>{{ s.selected_tariff_id }}</b>'
            '{% if s.carrier_price %} · {{ s.carrier_price }} {{ s.carrier_currency }}{% endif %}. '
            'Jumingo створить платне замовлення й етикетку — один раз.</p>'
            '<form method="post">{% csrf_token %}'
            '<button type="submit" class="button default" '
            'onclick="this.disabled=true;this.textContent=\'⏳ Замовляється…\';this.form.submit()">'
            '✅ Підтвердити й замовити</button> '
            '<a class="button" href="{{ back }}">Скасувати</a></form>{% endblock %}')
        ctx = RequestContext(request, {**self.admin_site.each_context(request), "s": shipment,
                                       "title": "Замовлення через Jumingo",
                                       "back": reverse("admin:shipping_shipment_change", args=[shipment.pk])})
        return HttpResponse(page.render(ctx))

    def _jumingo_book(self, request, shipment):
        service = get_service(shipment.carrier)

        # Отримати доступні методи оплати
        cart = service.cart_total(shipment.carrier_shipment_id)

        # Jumingo може повертати camelCase або snake_case
        raw_methods = (
            cart.get("paymentMethods")
            or cart.get("payment_methods")
            or []
        )
        # Елемент може бути рядком або dict
        payment_methods = []
        for m in raw_methods:
            if isinstance(m, str):
                payment_methods.append(m)
            elif isinstance(m, dict):
                payment_methods.append(m.get("name") or m.get("id") or "")

        # Вибрати метод оплати (пріоритет: bill → invoice → prepayment → перший)
        method = None
        for preferred in ("bill", "invoice", "prepayment", "balance"):
            if preferred in payment_methods:
                method = preferred
                break
        if not method and payment_methods:
            method = payment_methods[0]
        if not method:
            err_detail = cart.get("detail") or cart.get("message") or ""
            if "payment" in err_detail.lower():
                messages.error(
                    request,
                    "❌ На Jumingo акаунті не налаштовано метод оплати. "
                    "Зайдіть на jumingo.com → Аккаунт → Zahlungsmethoden → "
                    "додайте картку або SEPA. Поки що використовуйте «✅ Обрати» для ручної оплати.",
                )
            else:
                import json as _json
                messages.error(
                    request,
                    f"❌ Немає доступних методів оплати. Оплатіть вручну на Jumingo. "
                    f"({err_detail or _json.dumps(cart, ensure_ascii=False)[:200]})",
                )
            self._jumingo_failed(shipment, "Немає доступного методу оплати в Jumingo")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        # Оформити замовлення
        order_data = service.book_order(shipment.carrier_shipment_id, method)

        if not order_data.get("success", True) or order_data.get("error"):
            messages.error(request, f"❌ Помилка бронювання: {order_data.get('error', order_data)}")
            self._jumingo_failed(shipment, f"Помилка бронювання: {order_data.get('error', order_data)}")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        order_number = order_data.get("orderNumber", "")
        return_url   = order_data.get("returnUrl", "")

        if order_number:
            shipment.jumingo_order_number = order_number
            shipment.status = Shipment.Status.LABEL_READY
            shipment.save(update_fields=["jumingo_order_number", "status"])

            # Перевірити наявність мітки (labels — dict в API Jumingo, file=base64)
            docs = service.get_order_documents(order_number)
            labels = docs.get("labels") or {}
            label_items = labels.values() if isinstance(labels, dict) else labels
            has_label = any(isinstance(v, dict) and v.get("file") for v in label_items)
            if has_label:
                messages.success(request, f"✅ Замовлення оформлено! #{order_number}. Етикетка готова.")
            else:
                messages.success(request, f"✅ Замовлення #{order_number} оформлено!")

        elif return_url:
            # Потрібна зовнішня оплата (PayPal тощо): замовлення ще не оплачене — відправлення знову можна оформити
            messages.info(request, f"ℹ️ Перейдіть за посиланням для оплати: {return_url}")
            self._jumingo_failed(shipment, f"Потрібна оплата за посиланням Jumingo: {return_url}")
        else:
            self._jumingo_failed(shipment, f"Jumingo не повернув номер замовлення: {order_data}")

        return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

    # ── DHL Rate Comparison ────────────────────────────────────────────────────

    def dhl_rates_view(self, request, shipment_id):
        """Показує тарифи DHL Express для даного відправлення."""
        import json as _json
        from .services.dhl import get_rates as dhl_get_rates

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        order    = shipment.order

        # Знаходимо DHL carrier
        dhl_carrier = Carrier.objects.filter(carrier_type="dhl", is_active=True).first()
        if not dhl_carrier:
            messages.error(request, "❌ Немає активного DHL перевізника. Додайте Carrier з типом DHL.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        if not dhl_carrier.api_key or not dhl_carrier.api_secret:
            messages.error(request, "❌ DHL Carrier не має API ключа/секрету. Заповніть поля.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        # Параметри відправлення
        weight  = float(shipment.weight_kg or 1)
        length  = int(shipment.length_cm  or 20)
        width   = int(shipment.width_cm   or 15)
        height  = int(shipment.height_cm  or 10)

        # Адреси — з відправлення (поміняли відправника й отримувача — посилка до нас), інакше з замовлення
        dest_country = (shipment.recipient_country or (order.addr_country if order else "") or "").upper()
        dest_postal  = shipment.recipient_zip  or (order.addr_zip if order else "") or ""
        dest_city    = shipment.recipient_city or (order.addr_city if order else "") or ""
        origin = ({"country": shipment.sender_country, "postal": shipment.sender_zip, "city": shipment.sender_city}
                  if shipment.sender_country else None)
        boxes = [{"weight_kg": p.weight_kg, "length_cm": p.length_cm, "width_cm": p.width_cm,
                  "height_cm": p.height_cm, "quantity": p.quantity} for p in shipment.packages.order_by("pk")]

        result = dhl_get_rates(
            carrier=dhl_carrier,
            destination_country=dest_country,
            destination_postal=dest_postal,
            destination_city=dest_city,
            weight_kg=weight,
            length_cm=length,
            width_cm=width,
            height_cm=height,
            packages=boxes or None,
            origin=origin,
        )

        return render(request, "admin/shipping/dhl_rates.html", {
            **self.admin_site.each_context(request),
            "shipment":  shipment,
            "order":     order,
            "products":  result.get("products", []),
            "dhl_error": result.get("error"),
            "unpriced":  result.get("unpriced") or [],
            "weight":    weight,
            "dims":      f"{length}×{width}×{height} см",
            "title":     f"DHL Тарифи — #{shipment.pk} → {shipment.recipient_name}",
        })

    # ── DHL Tracking ──────────────────────────────────────────────────────────

    def dhl_track_view(self, request, shipment_id):
        """Трекінг посилки через DHL Express API."""
        from .services.dhl import get_tracking as dhl_get_tracking

        shipment = get_object_or_404(Shipment, pk=shipment_id)

        dhl_carrier = Carrier.objects.filter(carrier_type="dhl", is_active=True).first()
        if not dhl_carrier:
            messages.error(request, "❌ Немає активного DHL перевізника.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        tracking_number = (shipment.tracking_number or "").strip()
        if not tracking_number:
            messages.error(request, "❌ Трекінг-номер не вказано у відправленні.")
            return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

        result = dhl_get_tracking(dhl_carrier, tracking_number)

        return render(request, "admin/shipping/dhl_tracking.html", {
            **self.admin_site.each_context(request),
            "shipment":        shipment,
            "tracking_number": tracking_number,
            "result":          result,
            "dhl_error":       result.get("error"),
            "events":          result.get("events", []),
            "title":           f"DHL Трекінг — {tracking_number}",
        })

    # ── DHL Confirm (preview before API call) ────────────────────────────────

    def dhl_confirm_view(self, request, shipment_id):
        """GET — перегляд даних перед відправкою через DHL API.
           POST — оформлення в DHL (`_dhl_book`), лише один раз для відправлення (`_claim_booking`);
           продукт — з адреси сторінки перевірки або з форми («🚀 Оформити» на сторінці тарифів DHL)."""
        from urllib.parse import urlencode

        shipment = get_object_or_404(Shipment, pk=shipment_id)
        back_url = reverse('admin:shipping_shipment_change', args=[shipment.pk])

        def param(key, default=''):
            return (self._booking_param(request, key, default) or default).strip()

        product_code = param('product_code')
        product_name = param('product_name', product_code)
        price_str    = param('price', '0')

        if not product_code:
            messages.error(request, '❌ Не передано product_code.')
            return redirect(back_url)

        # Перевізник DHL відправлення (вибраний у формі), інакше — перший активний
        dhl_carrier = (shipment.carrier if shipment.carrier and shipment.carrier.carrier_type == 'dhl'
                       and shipment.carrier.is_active else
                       Carrier.objects.filter(carrier_type="dhl", is_active=True).first())

        # POST — підтверджено: оформлюємо в DHL
        if request.method == 'POST':
            if not dhl_carrier:
                messages.error(request, "❌ Немає активного DHL перевізника.")
                return redirect(back_url)
            problem = self._customs_extras_check(request, shipment)
            if problem:
                messages.error(request, f'❌ {problem}')
                return redirect(reverse('admin:shipping_shipment_dhl_confirm', args=[shipment.pk]) + '?'
                                + urlencode({'product_code': product_code, 'product_name': product_name,
                                             'price': price_str, 'account': param('account', 'auto')}))
            if not self._claim_booking(shipment):
                return self._booking_refused(request, shipment, 'DHL')
            self._customs_extras_save(request, shipment)
            customs = self._booking_param(request, 'customs', None)
            return self._dhl_book(request, shipment, dhl_carrier, {
                'product_code':    product_code,
                'product_name':    product_name,
                'price':           price_str,
                # сторінка перевірки — pickup_type, сторінка тарифів — pickup=1
                'pickup':          (param('pickup_type') == 'pickup' or param('pickup') == '1'),
                'pickup_date':     param('pickup_date'),
                'pickup_ready':    param('pickup_ready', '09:00'),
                'pickup_close':    param('pickup_close', '18:00'),
                'pickup_location': param('pickup_location', 'reception'),
                'customs':         None if customs in (None, '') else customs == '1',
                'account':         param('account', 'auto'),
            })

        # Уже оформлене / оформлюється — сторінка перевірки не потрібна
        if shipment.tracking_number or shipment.status not in self.BOOKABLE:
            return self._booking_refused(request, shipment, 'DHL')

        # GET — будуємо превью
        shipper  = self._ups_extract_shipper(shipment)
        to_addr  = self._ups_extract_address(shipment)
        packages = self._ups_extract_packages(shipment)
        customs  = self._ups_extract_customs(shipment)

        try:
            price_f = float(price_str)
        except (ValueError, TypeError):
            price_f = 0.0

        dest_country   = (shipment.recipient_country or '').upper()
        sender_country = (shipment.sender_country or shipment.carrier.sender_country or 'DE').upper()
        is_intl = dest_country != sender_country

        confirm_url = (
            reverse('admin:shipping_shipment_dhl_confirm', args=[shipment.pk])
            + '?' + urlencode({'product_code': product_code,
                               'product_name': product_name,
                               'price': price_str,
                               'account': param('account', 'auto')})
        )
        from .services.dhl import account_choice
        _dhl_c = dhl_carrier                                                       # як `_dhl_book`
        dhl_acct = (account_choice(_dhl_c, shipment.sender_country or _dhl_c.sender_country, param('account', 'auto'))
                    if _dhl_c else ('', ''))

        from datetime import date as _date, timedelta as _td
        _tomorrow = _date.today() + _td(days=1)
        while _tomorrow.weekday() >= 5:
            _tomorrow += _td(days=1)

        return render(request, 'admin/shipping/dhl_confirm.html', {
            **self.admin_site.each_context(request),
            'title':                f'Підтвердити DHL #{shipment.pk}',
            'shipment':             shipment,
            'product_code':         product_code,
            'product_name':         product_name,
            'price':                price_f,
            'shipper':              shipper,
            'to_addr':              to_addr,
            'packages':             packages,
            'customs':              customs,
            'is_intl':              is_intl,
            'confirm_url':          confirm_url,
            'back_url':             back_url,
            'pickup_min_date':      _tomorrow.strftime('%Y-%m-%d'),
            'pickup_default_date':  _tomorrow.strftime('%Y-%m-%d'),
            'dhl_account':          {'number': dhl_acct[0], 'kind': dhl_acct[1],
                                     'choice': param('account', 'auto')},
            'payer':                self._payer_text(sender_country, (_dhl_c.sender_country if _dhl_c else '') or 'DE',
                                                     (customs or {}).get('terms_of_shipment'),
                                                     f'DHL {dhl_acct[0]}'.strip()),
            **self._customs_extras_context(request, shipment, shipper),
        })

    # ── DHL Book (POST /shipments) ────────────────────────────────────────────

    def dhl_book_view(self, request, shipment_id):
        """Оформлює відправлення через DHL POST /shipments — лише POST (CSRF): сторінка перевірки або
        «🚀 Оформити» на сторінці тарифів DHL; посилання (GET) нічого не оформлює."""
        if request.method != "POST":
            return self._booking_needs_post(request, "admin:shipping_shipment_dhl_confirm", shipment_id)
        return self.dhl_confirm_view(request, shipment_id)

    def _dhl_book(self, request, shipment, dhl_carrier, params):
        """Виклик DHL для відправлення, яке цей запит уже «забронював» → трекінг і label."""
        import os
        from django.conf import settings
        from .services.dhl import create_shipment as dhl_create

        product_code = params["product_code"]
        product_name = params["product_name"] or product_code
        try:
            price_f = float(params["price"])
        except (ValueError, TypeError):
            price_f = 0.0

        try:
            result = dhl_create(dhl_carrier, shipment, product_code, product_name, price_f,
                                request_pickup=params["pickup"],
                                pickup_date=params["pickup_date"],
                                pickup_ready_time=params["pickup_ready"] or "09:00",
                                pickup_close_time=params["pickup_close"] or "18:00",
                                pickup_location=params["pickup_location"] or "reception",
                                include_customs=params["customs"],
                                account=params.get("account") or "auto")
        except Exception as e:
            # Збій до відповіді DHL — «❌ Помилка», як і відмова DHL: виправити й оформити ще раз
            logger.exception("DHL booking failed for shipment %s", shipment.pk)
            result = {"success": False, "error": f"{type(e).__name__}: {e}"}
            messages.warning(request, "⚠️ Перш ніж оформлювати знову, перевірте в DHL, чи відправлення "
                                      "не створено (зв'язок міг обірватись уже після бронювання).")

        shipment.raw_request  = result.get("raw_request")
        shipment.raw_response = result.get("raw_response")

        if not result.get("success"):
            shipment.status        = Shipment.Status.ERROR
            shipment.error_message = result.get("error", "")
            shipment.save(update_fields=[
                "raw_request", "raw_response", "status", "error_message"
            ])
            # Показуємо кожен рядок помилки окремим повідомленням
            error_text = result.get("error", "")
            for line in error_text.split("\n"):
                if line.strip():
                    messages.error(request, line.strip())
            return redirect(reverse("admin:shipping_shipment_detail", args=[shipment.pk]) + "#debug")

        tracking_number = result.get("tracking_number", "")
        label_bytes     = result.get("label_bytes")
        for note in result.get("notes") or []:
            messages.warning(request, f"⚠️ {note}")

        # Інвойс DHL (COMMERCIAL_INVOICE_P_10) або свій інвойс → митний документ відправлення, документи замовлення
        customs_url = ""
        if result.get("own_invoice") and shipment.custom_invoice_pdf:
            customs_url = shipment.custom_invoice_pdf.url
            try:
                _copy_shipment_file_local(shipment.custom_invoice_pdf.path, shipment)
                _copy_shipment_file_to_order_docs(shipment.custom_invoice_pdf.path, shipment)
            except Exception as exc:  # noqa: BLE001
                logger.warning("DHL own invoice copy failed: %s", exc)
        elif result.get("invoice_bytes") and tracking_number:
            try:
                cdir = os.path.join(settings.MEDIA_ROOT, "shipping", "customs")
                os.makedirs(cdir, exist_ok=True)
                cpath = os.path.join(cdir, f"dhl_invoice_{shipment.pk}_{tracking_number}.pdf")
                with open(cpath, "wb") as fh:
                    fh.write(result["invoice_bytes"])
                customs_url = f"{settings.MEDIA_URL}shipping/customs/{os.path.basename(cpath)}"
                _copy_shipment_file_local(cpath, shipment)
                _copy_shipment_file_to_order_docs(cpath, shipment)
            except Exception as exc:  # noqa: BLE001
                logger.warning("DHL invoice save failed: %s", exc)

        # Зберегти label PDF до media/labels/dhl/
        label_url = ""
        if label_bytes and tracking_number:
            try:
                labels_dir = os.path.join(settings.MEDIA_ROOT, "labels", "dhl")
                os.makedirs(labels_dir, exist_ok=True)
                label_filename = f"{tracking_number}.pdf"
                label_fpath = os.path.join(labels_dir, label_filename)
                with open(label_fpath, "wb") as fh:
                    fh.write(label_bytes)
                label_url = f"{settings.MEDIA_URL}labels/dhl/{label_filename}"
                _copy_shipment_file_local(label_fpath, shipment)
                _copy_shipment_file_to_order_docs(label_fpath, shipment)
            except Exception as exc:
                logger.warning("DHL label save failed: %s", exc)

        # Оновлюємо Shipment
        update_fields = [
            "tracking_number", "carrier_service", "carrier_price",
            "carrier_currency", "status", "submitted_at",
            "error_message", "raw_request", "raw_response",
        ]
        shipment.tracking_number = tracking_number
        shipment.carrier_service = result.get("carrier_service", product_code)
        shipment.carrier_currency = "EUR"
        shipment.status           = Shipment.Status.LABEL_READY
        shipment.submitted_at     = timezone.now()
        shipment.error_message    = ""
        if result.get("carrier_price"):
            from decimal import Decimal
            shipment.carrier_price = Decimal(str(result["carrier_price"]))
        if label_url:
            shipment.label_url = label_url
            update_fields.append("label_url")
        if customs_url:
            shipment.customs_url = customs_url
            update_fields.append("customs_url")
        boxes = [t for t in (result.get("package_tracking") or []) if t]
        if len(boxes) > 1:
            shipment.package_tracking = boxes
            update_fields.append("package_tracking")
        if result.get("account"):
            kind = "імпорт / третя країна" if result.get("account_kind") == "import" else "експорт / Innerdeutsch"
            shipment.notes = ((shipment.notes.rstrip() + "\n") if shipment.notes else "") + \
                f"DHL_ACCOUNT | {result['account']} ({kind})" + (" | Paperless Trade" if result.get("paperless") else "") \
                + (" | свій інвойс" if result.get("own_invoice") else "") \
                + (f" | MRN {result['mrn']}" if result.get("mrn") else "")
            update_fields.append("notes")
        shipment.save(update_fields=update_fields)

        # Синхронізуємо SalesOrder
        from datetime import date as _date
        order         = shipment.order
        order_fields  = []
        if order:
            if _should_set_order_tn(order, tracking_number):
                order.tracking_number = tracking_number
                order_fields.append("tracking_number")
            if not order.shipping_courier:
                order.shipping_courier = "DHL"
                order_fields.append("shipping_courier")
            # DHL label created ≠ package picked up → статус залишаємо processing
            if not order.shipped_at:
                order.shipped_at = _date.today()
                order_fields.append("shipped_at")
            if order_fields:
                order.save(update_fields=order_fields)

        msg = f"✅ DHL відправлення створено! Трекінг: {tracking_number}."
        if label_url:
            msg += " Етикетка збережена."
        messages.success(request, msg)
        return redirect(reverse("admin:shipping_shipment_change", args=[shipment.pk]))

    # ── Readonly panels ───────────────────────────────────────────────────────

    def action_buttons(self, obj):
        if not obj.pk:
            return "—"
        btns = []
        carrier_type = obj.carrier.carrier_type if obj.carrier else ""
        if obj.status in (Shipment.Status.DRAFT, Shipment.Status.ERROR) and carrier_type == "jumingo":
            url = reverse("admin:shipping_shipment_submit", args=[obj.pk])
            btns.append(
                f'<a href="{url}" style="background:#4caf50;color:#fff;padding:8px 18px;'
                f'border-radius:6px;text-decoration:none;font-weight:700;display:inline-block;margin-right:8px">'
                f'🚀 Надіслати до Jumingo</a>'
            )
        if obj.carrier_shipment_id:
            rates_url = reverse("admin:shipping_shipment_rates", args=[obj.pk])
            track_url = reverse("admin:shipping_shipment_track", args=[obj.pk])
            btns.append(
                f'<a href="{rates_url}" style="background:#2196f3;color:#fff;padding:8px 14px;'
                f'border-radius:6px;text-decoration:none;font-weight:600;margin-right:8px">'
                f'💰 Тарифи</a>'
            )
            if obj.selected_tariff_id and not obj.jumingo_order_number:
                book_url = reverse("admin:shipping_shipment_book", args=[obj.pk])
                btns.append(
                    f'<a href="{book_url}" style="background:#9c27b0;color:#fff;padding:8px 14px;'
                    f'border-radius:6px;text-decoration:none;font-weight:600;margin-right:8px">'
                    f'⚡ Замовити через API</a>'
                )
            btns.append(
                f'<a href="{track_url}" style="background:#ff9800;color:#fff;padding:8px 14px;'
                f'border-radius:6px;text-decoration:none;font-weight:600">'
                f'🔄 Оновити трекінг</a>'
            )
        # DHL — показуємо якщо є DHL carrier
        from .models import Carrier as _Carrier
        if _Carrier.objects.filter(carrier_type="dhl", is_active=True).exists() and obj.pk:
            dhl_rates_url = reverse("admin:shipping_shipment_dhl_rates", args=[obj.pk])
            btns.append(
                f'<a href="{dhl_rates_url}" style="background:#ffcc00;color:#000;padding:8px 14px;'
                f'border-radius:6px;text-decoration:none;font-weight:600;margin-right:8px">'
                f'🟡 DHL Тарифи</a>'
            )
            if obj.tracking_number:
                dhl_track_url = reverse("admin:shipping_shipment_dhl_track", args=[obj.pk])
                btns.append(
                    f'<a href="{dhl_track_url}" style="background:#f9a825;color:#000;padding:8px 14px;'
                    f'border-radius:6px;text-decoration:none;font-weight:600;margin-right:8px">'
                    f'📡 DHL Трекінг</a>'
                )
        return format_html("".join(btns) if btns else '<span style="color:#607d8b">—</span>')
    action_buttons.short_description = _("Дії")

    def order_detail_panel(self, obj):
        if not obj.order_id:
            return "—"
        o = obj.order
        return format_html(
            '<div style="background:#111c26;border:1px solid #2a3f52;'
            'border-radius:6px;padding:12px 16px;font-size:12px">'
            '<b>#{}</b> · {} · {} · {}<br>'
            '<span style="color:#607d8b">{}</span>'
            '</div>',
            o.order_number, o.source, o.client or "—",
            o.shipping_region or "—",
            o.shipping_address or "немає адреси",
        )
    order_detail_panel.short_description = _("Дані замовлення")

    def customs_articles_panel(self, obj):
        import json as _json
        if not obj.customs_articles:
            return format_html('<span style="color:#607d8b">—</span>')
        data = obj.customs_articles
        inv_type = data.get("type", "—")
        items    = data.get("customs_line_items") or data.get("articles") or []
        if not items:
            return format_html('<span style="color:#607d8b">Порожньо</span>')
        total = 0.0
        cells = []
        for it in items:
            val = it.get("value", 0) or 0
            try:
                total += float(val)
            except (TypeError, ValueError):
                pass
            cells.append((it.get("description", ""), it.get("quantity", ""), it.get("customs_number", ""),
                          it.get("origin_country", ""), it.get("weight", ""), val, it.get("currency", "")))
        # значення з артикулів — екрановані (format_html_join), сума — рядком (format_html не форматує числа)
        rows = format_html_join(
            "",
            '<tr style="border-bottom:1px solid #1e2d3e">'
            '<td style="padding:5px 8px;color:#c9d8e4">{}</td>'
            '<td style="padding:5px 8px;color:#9aafbe;text-align:center">{}</td>'
            '<td style="padding:5px 8px;color:#80cbc4;font-family:monospace">{}</td>'
            '<td style="padding:5px 8px;color:#9aafbe;text-align:center">{}</td>'
            '<td style="padding:5px 8px;color:#9aafbe;text-align:right">{}</td>'
            '<td style="padding:5px 8px;color:#4caf50;text-align:right;font-weight:700">{} {}</td></tr>',
            cells,
        )
        return format_html(
            '<div style="font-size:12px">'
            '<div style="color:#607d8b;margin-bottom:6px">Тип: <b style="color:#c9d8e4">{}</b></div>'
            '<table style="width:100%;border-collapse:collapse">'
            '<thead><tr style="background:#162030">'
            '<th style="padding:5px 8px;color:#9aafbe;text-align:left">Опис</th>'
            '<th style="padding:5px 8px;color:#9aafbe">К-ть</th>'
            '<th style="padding:5px 8px;color:#9aafbe;text-align:left">HS-код</th>'
            '<th style="padding:5px 8px;color:#9aafbe">Країна</th>'
            '<th style="padding:5px 8px;color:#9aafbe;text-align:right">Вага кг</th>'
            '<th style="padding:5px 8px;color:#9aafbe;text-align:right">Вартість</th>'
            '</tr></thead><tbody>{}</tbody></table>'
            '<div style="text-align:right;color:#4caf50;font-weight:700;margin-top:6px">Всього: {}</div>'
            '</div>',
            inv_type, rows, f"{total:.2f}",
        )
    customs_articles_panel.short_description = _("Митні артикули")

    # ── List columns ──────────────────────────────────────────────────────────

    def id_badge(self, obj):
        if obj.direction == Shipment.IN:
            return format_html('<b style="color:#9aafbe" title="📥 До нас — вхідна посилка">📥 #{}</b>', obj.pk)
        return format_html('<b style="color:#9aafbe">#{}</b>', obj.pk)
    id_badge.short_description = "#"

    def order_link(self, obj):
        if obj.order_id:
            url = reverse("admin:sales_salesorder_change", args=[obj.order_id])
            return format_html('<a href="{}">{}</a>', url, obj.order)
        if obj.purchase_order_id:          # 📥 вхідна посилка закупівлі
            url = reverse("admin:inventory_purchaseorder_change", args=[obj.purchase_order_id])
            return format_html('<a href="{}" title="Закупівля">🛒 {}</a>', url, obj.purchase_order)
        if obj.direction == Shipment.IN and obj.sender_company:
            return format_html('<span title="Від кого">📥 {}</span>', obj.sender_company)
        return "—"
    order_link.short_description = _("Замовлення")

    def carrier_badge(self, obj):
        colors = {
            "jumingo": "#e91e63", "dhl": "#ffcc00",
            "ups": "#351c75", "fedex": "#4d148c", "other": "#607d8b",
        }
        color = colors.get(obj.carrier.carrier_type, "#607d8b")
        text_color = "#000" if obj.carrier.carrier_type == "dhl" else "#fff"
        return format_html(
            '<span style="background:{};color:{};padding:2px 8px;'
            'border-radius:8px;font-size:11px;font-weight:700">{}</span>',
            color, text_color, obj.carrier.name
        )
    carrier_badge.short_description = _("Перевізник")

    def status_badge(self, obj):
        colors = {
            "draft":       ("#607d8b", "⬜"), "submitted":   ("#2196f3", "📤"),
            "label_ready": ("#00bcd4", "🏷️"), "in_transit":  ("#ff9800", "🚚"),
            "delivered":   ("#4caf50", "✅"), "error":       ("#f44336", "❌"),
            "cancelled":   ("#9e9e9e", "🚫"),
        }
        color, icon = colors.get(obj.status, ("#607d8b", "❓"))
        return format_html(
            '<span style="color:{};font-weight:600;white-space:nowrap">{} {}</span>',
            color, icon, obj.get_status_display()
        )
    status_badge.short_description = _("Статус")

    def status_col(self, obj):
        from django.utils import timezone as tz
        colors = {
            "draft":       ("#607d8b", "⬜"), "submitted":   ("#2196f3", "📤"),
            "label_ready": ("#00bcd4", "🏷️"), "in_transit":  ("#ff9800", "🚚"),
            "delivered":   ("#4caf50", "✅"), "error":       ("#f44336", "❌"),
            "cancelled":   ("#9e9e9e", "🚫"),
        }
        color, icon = colors.get(obj.status, ("#607d8b", "❓"))
        main = format_html(
            '<span style="color:{};font-weight:600;white-space:nowrap">{} {}</span>',
            color, icon, obj.get_status_display()
        )

        def _days_word(n):
            if n % 10 == 1 and n % 100 != 11:
                return f"{n} день"
            if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
                return f"{n} дні"
            return f"{n} днів"

        if obj.status == "delivered":
            start = obj.submitted_at or obj.created_at
            if obj.delivered_at and start:
                days = max(0, (obj.delivered_at - start).days)
                d = obj.delivered_at.strftime("%d.%m.%Y")
                # green = on time, red = late (compare to ETA if available)
                if obj.carrier_eta:
                    late = obj.delivered_at.date() > obj.carrier_eta
                    day_color = "#f44336" if late else "#4caf50"
                else:
                    day_color = "#4caf50"
                sub = f"{d} · доставлено за {_days_word(days)}"
            elif obj.delivered_at:
                sub = obj.delivered_at.strftime("%d.%m.%Y")
                day_color = "#4caf50"
            else:
                sub = ""
                day_color = "#4caf50"
            if sub:
                return format_html(
                    '{}<br><small style="color:{};opacity:.85;font-size:10px">{}</small>',
                    main, day_color, sub,
                )
            return main

        if obj.status == "in_transit":
            today = tz.now().date()
            start = obj.submitted_at or obj.created_at
            if start:
                days = max(0, (tz.now() - start).days)
                transit_hint = f"в дорозі {_days_word(days)}"
                # green = within ETA, red = overdue
                if obj.carrier_eta:
                    day_color = "#f44336" if today > obj.carrier_eta else "#4caf50"
                else:
                    day_color = "#ff9800"  # neutral orange — no ETA to compare
            else:
                transit_hint = ""
                day_color = "#ff9800"
            # secondary line: ETA + days count, or carrier label + days count
            sub = ""
            if obj.carrier_eta:
                eta_str = obj.carrier_eta.strftime("%d.%m.%Y")
                sub = f"Очік. {eta_str}"
                if transit_hint:
                    sub += f" · {transit_hint}"
            elif obj.carrier_status_label:
                label = obj.carrier_status_label
                sub = label if len(label) <= 30 else label[:28] + "…"
                if transit_hint:
                    sub += f" · {transit_hint}"
            elif transit_hint:
                sub = transit_hint
            if sub:
                return format_html(
                    '{}<br><small style="color:{};opacity:.9;font-weight:600;font-size:10px;'
                    'white-space:normal;max-width:170px;display:inline-block">{}</small>',
                    main, day_color, sub,
                )
            return main

        # Інші статуси — очікувана дата або carrier label
        sub = ""
        if obj.carrier_eta:
            sub = "Очік. " + obj.carrier_eta.strftime("%d.%m.%Y")
        elif obj.carrier_status_label:
            label = obj.carrier_status_label
            sub = label if len(label) <= 35 else label[:33] + "…"
        if sub:
            return format_html(
                '{}<br><small style="color:var(--text-dim,#607d8b);opacity:.85;'
                'font-size:10px;white-space:normal;max-width:160px;display:inline-block">{}</small>',
                main, sub
            )
        return main
    status_col.short_description = _("Статус")

    def price_col(self, obj):
        if obj.carrier_price:
            return format_html(
                '<span style="font-weight:700;white-space:nowrap">{}&nbsp;{}</span>',
                obj.carrier_price, obj.carrier_currency or ""
            )
        return format_html('<span style="color:#607d8b">—</span>')
    price_col.short_description = _("Вартість")

    @staticmethod
    def _carrier_tracking_url(carrier_type, tn):
        """Returns public tracking URL for the given carrier type / tracking number."""
        if not tn:
            return ''
        ct = (carrier_type or '').lower()
        if ct == 'ups' or tn.startswith('1Z'):
            return f'https://www.ups.com/track?tracknum={tn}&requester=WT/trackdetails'
        if ct == 'dhl' or tn.startswith(('JD', '00')):
            return f'https://www.dhl.com/en/express/tracking.html?AWB={tn}&brand=DHL'
        if ct == 'fedex':
            return f'https://www.fedex.com/apps/fedextrack/?tracknumbers={tn}'
        return ''

    def tracking_badge(self, obj):
        import re as _re
        tn = obj.tracking_number or ''
        # PRN pickup number stored in notes: "UPS_PICKUP | PRN:xxx | ..."
        notes = obj.notes or ''
        _pm = _re.search(r'(?:UPS_PICKUP|PICKUP)\s*\|\s*PRN:([^\s|]+)', notes)
        prn = _pm.group(1) if _pm else ''
        _PRN = (
            '<br><span style="display:inline-block;margin-top:3px;padding:1px 7px;'
            'border-radius:4px;font-size:10px;font-weight:700;font-family:monospace;'
            'letter-spacing:.03em;'
            'background:rgba(255,152,0,.15);color:#e65100;'
            'border:1px solid rgba(255,152,0,.4)">'
            'PRN\u00a0'
        )
        ct = obj.carrier.carrier_type if obj.carrier else ''
        track_url = self._carrier_tracking_url(ct, tn)
        if tn and track_url:
            tn_html = mark_safe(
                f'<a href="{track_url}" target="_blank" rel="noopener noreferrer" '
                f'style="color:inherit;text-decoration:underline dotted;'
                f'font-family:monospace;font-size:11px">{escape(tn)}</a>'
            )
        elif tn:
            tn_html = mark_safe(f'<code style="font-size:11px">{escape(tn)}</code>')
        else:
            tn_html = None

        if tn_html and prn:
            return format_html('{}' + _PRN + '{}</span>', tn_html, prn)
        if tn_html:
            return format_html('{}', tn_html)
        if prn:
            return format_html(mark_safe(_PRN + '{}</span>'), prn)
        return format_html('<span style="color:#607d8b">—</span>')
    tracking_badge.short_description = _("Трекінг")

    def label_badge(self, obj):
        if obj.label_url:
            return format_html(
                '<a href="{}" target="_blank" style="background:#2196f3;color:#fff;'
                'padding:3px 8px;border-radius:5px;font-size:11px;text-decoration:none">'
                '📄 PDF</a>', obj.label_url
            )
        return format_html('<span style="color:#607d8b">—</span>')
    label_badge.short_description = _("Етикетка")

    def recipient_country_flag(self, obj):
        from config.country_utils import country_flag_html
        # For outbound shipments use carrier sender_country as fallback;
        # for manually-added inbound tracking (no order) only use explicit sender_country
        sender_raw = obj.sender_country or (
            (obj.carrier.sender_country if obj.carrier else '') if obj.order_id else ''
        )
        recipient = obj.recipient_country or ''
        s_html = country_flag_html(sender_raw.upper()) if sender_raw else '—'
        r_html = country_flag_html(recipient) if recipient else '—'
        return format_html(
            '<span style="white-space:nowrap">{} '
            '<span style="color:var(--text-dim,#607d8b)">→</span> {}</span>',
            mark_safe(s_html), mark_safe(r_html)
        )
    recipient_country_flag.short_description = _("Маршрут")
    recipient_country_flag.admin_order_field = "recipient_country"

    def created_at_fmt(self, obj):
        return obj.created_at.strftime("%d.%m.%Y %H:%M")
    created_at_fmt.short_description = _("Створено")

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('order', 'carrier')

    def recipient_col(self, obj):
        """Company (clickable CRM link) with contact name below it."""
        from django.urls import reverse as _rev
        company = obj.recipient_company or ''
        name    = obj.recipient_name or ''
        top_text = company or name
        sub_text = name if (company and name and company.lower() != name.lower()) else ''

        # CRM link via order.customer_key (order is select_related, no extra query)
        crm_url = None
        ck = ''
        if obj.order_id and obj.order:
            ck = obj.order.customer_key or ''
        if ck:
            if ck not in self._crm_cache:
                from crm.models import Customer as _Cust
                c = _Cust.objects.filter(external_key=ck).values('pk').first()
                self._crm_cache[ck] = c['pk'] if c else None
            cust_pk = self._crm_cache.get(ck)
            if cust_pk:
                crm_url = _rev('admin:crm_customer_change', args=[cust_pk])

        if top_text:
            if crm_url:
                top = format_html(
                    '<a href="{}" style="color:var(--link-fg);font-weight:600;'
                    'text-decoration:none" title="Відкрити в CRM">{}</a>',
                    crm_url, top_text,
                )
            else:
                top = format_html('<span style="font-weight:600">{}</span>', top_text)
        else:
            return format_html('<span style="color:var(--text-dim)">—</span>')

        if sub_text:
            return format_html(
                '{}<br><span style="font-size:11px;color:var(--text-dim,#607d8b)">{}</span>',
                top, sub_text,
            )
        return top
    recipient_col.short_description = _("Отримувач")
    recipient_col.admin_order_field = "recipient_company"

    # ── Order Tracking overview ───────────────────────────────────────────────

    def order_tracking_view(self, request):
        """Список замовлень з трекінгом — автовизначення перевізника."""
        from sales.models import SalesOrder

        rows = []
        covered_order_ids = set()

        # 1. Shipments created via Minerva that have a tracking number
        # Exclude cancelled — вони не потребують трекінгу
        # Exclude blank shipments (order=None) — no order to display
        minerva_shipments = (
            Shipment.objects
            .exclude(tracking_number="")
            .filter(tracking_number__isnull=False)
            .filter(order__isnull=False)
            .exclude(status=Shipment.Status.CANCELLED)
            .select_related("carrier", "order")
            .order_by("-created_at")
        )
        for shipment in minerva_shipments:
            tn = shipment.tracking_number or ""
            # ERROR shipment: prefer manually-set TN on the SalesOrder
            if shipment.status == Shipment.Status.ERROR:
                order_tn = (shipment.order.tracking_number or "").strip() if shipment.order else ""
                if order_tn:
                    tn = order_tn
            info = _detect_carrier(tn)
            # If carrier is known, override auto flag based on carrier type
            if shipment.carrier:
                ct = shipment.carrier.carrier_type
                if ct == "dhl":
                    info["auto"] = bool(tn)
                elif ct == "jumingo":
                    info["auto"] = bool(shipment.carrier_shipment_id)
            rows.append({
                "order":       shipment.order,
                "tn":          tn,
                "carrier":     info,
                "via_minerva": True,
                "shipment":    shipment,
                "part_label":  "",
                "total_parts": 1,
            })
            covered_order_ids.add(shipment.order_id)

        # 2. SalesOrders with manual tracking numbers not covered by a Shipment
        manual_orders = (
            SalesOrder.objects
            .exclude(tracking_number="")
            .filter(tracking_number__isnull=False)
            .exclude(id__in=covered_order_ids)
            .order_by("-order_date", "-id")
        )
        for order in manual_orders:
            tns = _parse_tracking_numbers(order.tracking_number or "")
            if not tns:
                tns = [order.tracking_number or ""]
            for idx, tn in enumerate(tns):
                info = _detect_carrier(tn)
                rows.append({
                    "order":       order,
                    "tn":          tn,
                    "carrier":     info,
                    "via_minerva": False,
                    "shipment":    None,
                    "part_label":  f"Part {idx + 1}" if len(tns) > 1 else "",
                    "total_parts": len(tns),
                })

        return render(request, "admin/shipping/order_tracking.html", {
            **self.admin_site.each_context(request),
            "rows":  rows,
            "title": "📡 Відслідковування замовлень",
        })

    def refresh_order_tracking_view(self, request, order_id):
        """Оновлює статус трекінгу для одного замовлення (Jumingo або DHL API)."""
        from sales.models import SalesOrder

        if request.method != "POST":
            return redirect(reverse("admin:shipping_order_tracking"))

        order = get_object_or_404(SalesOrder, pk=order_id)

        # Знаходимо АКТИВНИЙ пов'язаний Shipment (не cancelled)
        minerva_ship = (
            Shipment.objects
            .filter(order=order)
            .exclude(status=Shipment.Status.CANCELLED)
            .select_related("carrier")
            .order_by("-created_at")
            .first()
        )

        # TN: з Shipment → з SalesOrder
        # ERROR shipment: prefer manually-set TN on SalesOrder (user corrected it)
        tn = ""
        if minerva_ship and minerva_ship.status == Shipment.Status.ERROR:
            tn = (order.tracking_number or "").strip()
        if not tn and minerva_ship and minerva_ship.tracking_number:
            tn = minerva_ship.tracking_number.strip()
        if not tn:
            tn = (order.tracking_number or "").strip()

        carrier_type = (
            minerva_ship.carrier.carrier_type
            if minerva_ship and minerva_ship.carrier else ""
        )

        # ── Jumingo: трекінг через Jumingo API ───────────────────────────────
        if carrier_type == "jumingo":
            if not minerva_ship.carrier_shipment_id:
                messages.error(
                    request,
                    f"❌ {order.order_number}: немає Jumingo Shipment ID для трекінгу."
                )
                return redirect(reverse("admin:shipping_order_tracking"))

            from .services.jumingo import JumingoService
            service = JumingoService(minerva_ship.carrier)
            data = service.track(minerva_ship.carrier_shipment_id)

            if not data:
                messages.error(
                    request,
                    f"❌ {order.order_number}: Jumingo не повернув дані "
                    f"(ID: {minerva_ship.carrier_shipment_id})."
                )
                return redirect(reverse("admin:shipping_order_tracking"))

            changed = _apply_tracking_update(minerva_ship, data)

            progress = (
                (data.get("tracking") or {})
                .get("progress", {})
                .get("class", "")
            )
            new_tn = (
                (data.get("tracking") or {})
                .get("data", {})
                .get("tracking_number", "")
            ) or tn or minerva_ship.carrier_shipment_id

            PROGRESS_LABEL = {
                "in_system":   "📦 В системі",
                "in_transit":  "🚚 В дорозі",
                "in_delivery": "🚚 Доставляється",
                "completed":   "✅ Доставлено",
                "exception":   "⚠️ Виняток",
                "undelivered": "↩️ Не доставлено",
            }
            label = PROGRESS_LABEL.get(progress, f"📦 {progress or 'ok'}")

            if changed:
                messages.success(
                    request,
                    f"✅ {order.order_number} [{new_tn}]: Jumingo — {label}"
                )
            else:
                messages.info(
                    request,
                    f"📦 {order.order_number} [{new_tn}]: Jumingo — {label} (без змін)"
                )
            return redirect(reverse("admin:shipping_order_tracking"))

        # ── DHL Express: трекінг через DHL API ───────────────────────────────
        if not tn:
            messages.error(request, "❌ Замовлення не має трекінг-номера.")
            return redirect(reverse("admin:shipping_order_tracking"))

        from .services.dhl import get_tracking as dhl_get_tracking
        info = _detect_carrier(tn)

        if info["carrier"] != "dhl_express" and carrier_type != "dhl":
            messages.warning(
                request,
                f"⚠️ {order.order_number}: автоматичне відслідковування недоступне для {info['label']}. "
                f"Перевір вручну: {info['url'] or '—'}"
            )
            return redirect(reverse("admin:shipping_order_tracking"))

        dhl_carrier = (
            Carrier.objects
            .filter(carrier_type="dhl", is_active=True)
            .exclude(api_key="")
            .order_by("-is_default")
            .first()
        )
        if not dhl_carrier:
            messages.error(request, "❌ Немає активного DHL перевізника з API ключем.")
            return redirect(reverse("admin:shipping_order_tracking"))

        result = dhl_get_tracking(dhl_carrier, tn)

        if result.get("error"):
            messages.error(request, f"❌ {order.order_number}: {result['error']}")
            return redirect(reverse("admin:shipping_order_tracking"))

        # Оновлюємо SalesOrder на основі DHL статусу
        status_str    = result.get("status", "")
        description   = result.get("description", "")
        update_fields = []

        STATUS_MAP = {
            "transit":   "shipped",
            "delivered": "delivered",
            "failure":   "shipped",
            "unknown":   None,
        }
        new_order_status = STATUS_MAP.get(status_str)

        if new_order_status == "delivered" and order.status != "delivered":
            order.status = "delivered"
            update_fields.append("status")
            if not order.delivered_at:
                order.delivered_at = timezone.now()
                update_fields.append("delivered_at")
        elif new_order_status == "shipped" and order.status in ("received", "processing"):
            order.status = "shipped"
            update_fields.append("status")
            if not order.shipped_at:
                order.shipped_at = timezone.now().date()
                update_fields.append("shipped_at")

        if update_fields:
            order.save(update_fields=update_fields)
            messages.success(
                request,
                f"✅ {order.order_number} [{tn}]: статус оновлено → {order.get_status_display()}"
            )
        else:
            icon = {"transit": "🚚", "delivered": "✅"}.get(status_str, "📦")
            messages.info(
                request,
                f"{icon} {order.order_number} [{tn}]: {description or status_str} (без змін)"
            )

        return redirect(reverse("admin:shipping_order_tracking"))


# ── Utility: tracking number sync helper ─────────────────────────────────────

def _should_set_order_tn(order, new_tn: str) -> bool:
    """True if order.tracking_number should be replaced with new_tn.

    Replaces the TN if:
    - order has no TN, OR
    - order's current TN belongs to a cancelled shipment (stale from prior attempt).
    """
    if not order or not new_tn or new_tn == order.tracking_number:
        return False
    if not order.tracking_number:
        return True
    cancelled_tns = set(
        order.shipments.filter(status="cancelled")
                       .values_list("tracking_number", flat=True)
    )
    return order.tracking_number in cancelled_tns


# ── Utility: apply tracking update ───────────────────────────────────────────

def _apply_tracking_update(shipment, data: dict, upgrade_only: bool = False) -> bool:
    """Оновлює Shipment та SalesOrder з відповіді GET /v1/shipments/{id}.
    Повертає True якщо були зміни.

    Структура Jumingo API:
      data["tracking"]["data"]["tracking_number"]  ← трекінг-номер UPS/DHL
      data["tracking"]["progress"]["class"]         ← in_system / in_transit / completed
      data["tracking"]["carrierTrackingPage"]       ← посилання на трекінг перевізника
      data["order"]["number"]                       ← Jumingo order number
    """
    from .services.jumingo import SHIPMENT_STATUS_MAP
    try:
        from shipping.models import ShippingSettings as _SS
        _ss = _SS.get()
        lock_delivered = _ss.order_status_lock_delivered
    except Exception:
        lock_delivered = True  # безпечне значення за замовчуванням

    # Статуси Jumingo tracking.progress.class → Minerva
    PROGRESS_CLASS_MAP = {
        "in_system":   "label_ready",
        "in_transit":  "in_transit",
        "in_delivery": "in_transit",
        "completed":   "delivered",
        "exception":   "error",
        "undelivered": "in_transit",
    }

    changed = False

    # ── Трекінг-номер: tracking.data.tracking_number ─────────────────────────
    tracking_obj  = data.get("tracking") or {}
    tracking_data = tracking_obj.get("data") or {}
    new_tn        = tracking_data.get("tracking_number", "")
    carrier_page  = tracking_obj.get("carrierTrackingPage", "")

    if new_tn and new_tn != shipment.tracking_number:
        shipment.tracking_number = new_tn
        changed = True
    if carrier_page and not shipment.label_url:
        shipment.label_url = carrier_page
        changed = True

    # ── Jumingo order number: order.number ────────────────────────────────────
    order_num = (data.get("order") or {}).get("number", "")
    if order_num and order_num != shipment.jumingo_order_number:
        shipment.jumingo_order_number = order_num
        changed = True

    # ── Вартість доставки: rate.price_total ───────────────────────────────────
    rate = data.get("rate") or {}
    price_total = rate.get("price_total") or rate.get("price_net")
    if price_total:
        from decimal import Decimal, InvalidOperation
        try:
            new_price = Decimal(str(price_total))
            if new_price != shipment.carrier_price:
                shipment.carrier_price    = new_price
                shipment.carrier_currency = rate.get("price_total_currency", "EUR")
                changed = True
        except InvalidOperation:
            pass

    # ── Назва сервісу та тариф ────────────────────────────────────────────────
    carrier_name = (rate.get("carrier") or {}).get("shipper_group_name", "")
    service_name = (rate.get("service") or {}).get("name", "")
    service_str  = f"{carrier_name} {service_name}".strip()
    if service_str and service_str != shipment.carrier_service:
        shipment.carrier_service = service_str
        changed = True

    tariff_id = str(rate.get("id") or rate.get("tariff_id") or "").strip()
    if tariff_id and tariff_id != shipment.selected_tariff_id:
        shipment.selected_tariff_id = tariff_id
        changed = True

    # ── Митна декларація: customs_invoice.lineItems → customs_articles ────────
    customs_inv    = data.get("customs_invoice") or {}
    line_items     = customs_inv.get("lineItems") or []
    existing_items = ((shipment.customs_articles or {}).get("customs_line_items") or [])
    if line_items:
        inv_currency = customs_inv.get("currency", "EUR")
        export_reason = customs_inv.get("exportReason", "Commercial")
        type_map = {
            "Commercial": "commercial", "Gift": "gift",
            "Sample": "sample", "Return": "return", "Private": "private",
        }
        items = []
        for li in line_items:
            item = {
                "description":    (li.get("content") or "")[:35],
                "quantity":       li.get("quantity") or 1,
                "value":          li.get("value") or 0.0,
                "currency":       inv_currency,
                "origin_country": li.get("manufacturingCountry") or "",
                "customs_number": li.get("hsTariffNumber") or "",
            }
            nw = li.get("netWeight") or 0
            if nw:
                item["weight"] = round(float(nw), 3)
            items.append(item)
        if items:
            shipment.customs_articles = {
                "type":               type_map.get(export_reason, "commercial"),
                "currency":           inv_currency,   # для _build_customs_invoice
                "customs_line_items": items,
            }
            shipment.save(update_fields=["customs_articles"])
            changed = True

    # ── Carrier status label та delayed flag ──────────────────────────────────
    progress     = tracking_obj.get("progress") or {}
    prog_label   = (
        progress.get("label") or
        progress.get("status_label") or
        progress.get("statusLabel") or
        progress.get("description") or
        ""
    )
    prog_delayed = bool(
        data.get("delayed") or          # top-level field in GET /v1/shipments/{id}
        progress.get("delayed") or
        progress.get("isDelayed") or
        progress.get("is_delayed") or
        False
    )

    if prog_label and prog_label != shipment.carrier_status_label:
        shipment.carrier_status_label = prog_label[:200]
        changed = True

    old_delayed = shipment.carrier_delayed
    if prog_delayed and not shipment.carrier_delayed:
        shipment.carrier_delayed = True
        changed = True

    # ── ETA дати (очікувана доставка) ─────────────────────────────────────────
    from datetime import date as _date

    def _parse_date(s):
        if not s:
            return None
        try:
            if isinstance(s, str):
                return _date.fromisoformat(s[:10])
        except ValueError:
            pass
        return None

    # Пробуємо кілька можливих шляхів у відповіді Jumingo
    tracking_dates = tracking_obj.get("dates") or {}
    # dates.delivery.* from Jumingo detail response
    dates_block    = data.get("dates") or {}
    delivery_block = dates_block.get("delivery") or {}

    eta_f = (
        _parse_date(tracking_data.get("estimated_delivery_from"))
        or _parse_date(tracking_data.get("estimatedDeliveryFrom"))
        or _parse_date(tracking_data.get("delivery_date_from"))
        or _parse_date(tracking_dates.get("eta_from"))
        or _parse_date(tracking_dates.get("deliveryDateFrom"))
        or _parse_date(progress.get("delivery_date_from"))
        # Jumingo detail: rate.delivery_date_min / dates.delivery.min_delivery_date
        or _parse_date(rate.get("delivery_date_min"))
        or _parse_date(delivery_block.get("min_delivery_date"))
    )
    eta_t = (
        _parse_date(tracking_data.get("estimated_delivery_to"))
        or _parse_date(tracking_data.get("estimatedDeliveryTo"))
        or _parse_date(tracking_data.get("delivery_date_to"))
        or _parse_date(tracking_dates.get("eta_to"))
        or _parse_date(tracking_dates.get("deliveryDateTo"))
        or _parse_date(progress.get("delivery_date_to"))
        # fallback: single date → use as eta_to
        or _parse_date(tracking_data.get("estimated_delivery"))
        or _parse_date(tracking_data.get("estimatedDelivery"))
        or _parse_date(tracking_data.get("promised_delivery"))
        # Jumingo detail: rate.delivery_date_max / dates.delivery.max_delivery_date
        or _parse_date(rate.get("delivery_date_max"))
        or _parse_date(delivery_block.get("max_delivery_date"))
    )

    if eta_f and eta_f != shipment.eta_from:
        shipment.eta_from = eta_f
        changed = True
    if eta_t and eta_t != shipment.eta_to:
        shipment.eta_to = eta_t
        changed = True

    # ── Фактична дата доставки (для delivered посилок) ────────────────────────
    actual_del_str = tracking_data.get("actual_delivery", "")
    if actual_del_str and not shipment.delivered_at:
        try:
            from datetime import datetime as _dt
            raw_dt = _dt.fromisoformat(actual_del_str[:16])
            shipment.delivered_at = timezone.make_aware(
                raw_dt, timezone.get_default_timezone()
            )
            changed = True
        except Exception:
            pass

    # ── Статус: progress.class → Minerva статус ───────────────────────────────
    progress_class  = progress.get("class", "")
    shipment_status = data.get("status", "")
    new_status_str  = (
        PROGRESS_CLASS_MAP.get(progress_class)
        or SHIPMENT_STATUS_MAP.get(shipment_status)
    )
    _STATUS_RANK = {'draft': 0, 'submitted': 1, 'label_ready': 2, 'in_transit': 3, 'delivered': 4}
    if new_status_str and new_status_str != shipment.status:
        if upgrade_only and _STATUS_RANK.get(new_status_str, -1) < _STATUS_RANK.get(shipment.status, -1):
            logger.info("_apply_tracking_update: статус не знижено %s → %s (upgrade_only)",
                        shipment.status, new_status_str)
        else:
            shipment.status = new_status_str
            changed = True

    # Clear carrier_delayed flag when shipment is delivered
    if shipment.status == "delivered" and shipment.carrier_delayed:
        shipment.carrier_delayed = False
        changed = True

    if changed:
        shipment.save()

    # ── Нотифікація при появі затримки ────────────────────────────────────────
    if not old_delayed and prog_delayed:
        try:
            from shipping.models import ShippingSettings as _SS
            _delay_notify = _SS.get().delay_notify_enabled
        except Exception:
            _delay_notify = True
        if _delay_notify:
            try:
                from config.models import NotificationSettings
                ns = NotificationSettings.get()
                order_num = shipment.order.order_number if shipment.order else f"#{shipment.pk}"
                tn = shipment.tracking_number or shipment.carrier_shipment_id or "—"
                eta_str = ""
                if eta_f or eta_t:
                    parts = []
                    if eta_f:
                        parts.append(eta_f.strftime("%d.%m.%y"))
                    if eta_t and eta_t != eta_f:
                        parts.append(eta_t.strftime("%d.%m.%y"))
                    eta_str = f" · Доставка: {' – '.join(parts)}"
                try:
                    from config.models import SystemSettings as _SyS
                    _cname = _SyS.get().company_name or 'Minerva'
                except Exception:
                    _cname = 'Minerva'
                msg = (
                    f"🏛️ <b>{_cname}</b>\n"
                    f"🚨 <b>Затримка відправлення</b>\n"
                    f"Замовлення: <b>{order_num}</b>\n"
                    f"Трекінг: <code>{tn}</code>\n"
                    f"Статус: {prog_label or 'Verspätet'}{eta_str}"
                )
                if ns.telegram_enabled and ns.telegram_bot_token and ns.telegram_chat_id:
                    from dashboard.notifications import _send_telegram
                    _send_telegram(ns, msg)
            except Exception:
                pass

    # ── Синхронізація SalesOrder (незалежно від змін у відправленні) ──────────
    order         = shipment.order
    if not order:
        return changed

    order_changed = False
    update_fields = []

    carrier_name = (rate.get("carrier") or {}).get("shipper_group_name", "")

    # Трекінг-номер: встановлюємо якщо порожній АБО якщо поточний ТН
    # належить скасованому відправленню (замінюємо на активний)
    if _should_set_order_tn(order, new_tn):
        order.tracking_number = new_tn
        order_changed = True
        update_fields.append("tracking_number")

    # Перевізник (UPS / DHL тощо)
    if carrier_name and not order.shipping_courier:
        order.shipping_courier = carrier_name
        order_changed = True
        update_fields.append("shipping_courier")

    # Вартість доставки на замовлення
    if price_total and not order.shipping_cost:
        from decimal import Decimal, InvalidOperation
        try:
            order.shipping_cost     = Decimal(str(price_total))
            order.shipping_currency = rate.get("price_total_currency", "EUR")
            order_changed = True
            update_fields += ["shipping_cost", "shipping_currency"]
        except InvalidOperation:
            pass

    # Статус замовлення + shipped_at
    # label_ready = наклейка надрукована, але кур'єр ще не забрав → статус НЕ міняємо
    if shipment.status == "label_ready":
        if not order.shipped_at:
            order.shipped_at = timezone.now().date()
            order_changed = True
            update_fields.append("shipped_at")
    elif shipment.status == "in_transit" and order.status not in (
        ("shipped", "delivered") if lock_delivered else ("shipped",)
    ):
        order.status = "shipped"
        if not order.shipped_at:
            order.shipped_at = timezone.now().date()
            update_fields.append("shipped_at")
        order_changed = True
        update_fields.append("status")
    elif shipment.status == "delivered" and order.status != "delivered":
        order.status = "delivered"
        order_changed = True
        update_fields.append("status")
        if not order.delivered_at:
            order.delivered_at = shipment.delivered_at or timezone.now()
            order_changed = True
            update_fields.append("delivered_at")

    if order_changed:
        if "status" in update_fields:
            _carr = shipment.carrier
            if _carr:
                ct = (getattr(_carr, 'carrier_type', '') or '').upper() or 'Перевізник'
                order.status_source = f"{ct} Трекінг"
            else:
                order.status_source = "Авто-трекінг"
            update_fields.append("status_source")
            order._skip_status_notification = True  # covered by notify_sync_result
        order.save(update_fields=update_fields)

    return changed


# ── Parse multiple tracking numbers from a single field ───────────────────────

def _parse_tracking_numbers(tn_str: str) -> list:
    """Extract individual TNs from a field that may contain multiple numbers.

    Handles:
      'JD123, JD456'
      'JD123\nJD456'
      'Part1: JD123 Part2: JD456'   ← DigiKey multi-package format
      'JD123 JD456'
    """
    import re
    if not tn_str:
        return []
    s = re.sub(r'\bPart\s*\d+\s*:', ' ', tn_str, flags=re.IGNORECASE)
    parts = re.split(r'[,;\s]+', s)
    return [p.strip() for p in parts if p.strip()]


# ── Carrier detection by tracking number ─────────────────────────────────────

def _detect_carrier(tn: str) -> dict:
    """Визначає перевізника за форматом трекінг-номера."""
    import re
    tn = (tn or "").strip()
    if re.match(r'^\d{10}$', tn):
        return {"carrier": "dhl_express", "label": "DHL Express",
                "color": "#ffcc00", "text": "#000", "auto": True,
                "url": f"https://www.dhl.com/en/express/tracking.html?AWB={tn}&brand=DHL"}
    if re.match(r'^1Z[0-9A-Z]{16}$', tn.upper()):
        return {"carrier": "ups", "label": "UPS",
                "color": "#351c75", "text": "#fff", "auto": False,
                "url": f"https://www.ups.com/track?tracknum={tn}"}
    if re.match(r'^\d{14}$', tn) and (tn.startswith("20") or tn.startswith("59")):
        return {"carrier": "nova_poshta", "label": "Нова Пошта",
                "color": "#e53935", "text": "#fff", "auto": False,
                "url": f"https://novaposhta.ua/tracking/?cargo_number={tn}"}
    if re.match(r'^JD\d{8,}$', tn.upper()):
        return {"carrier": "dhl_paket", "label": "DHL Paket",
                "color": "#ffcc00", "text": "#000", "auto": False,
                "url": f"https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html?lang=de&idc={tn}"}
    if re.match(r'^\d{12,22}$', tn):
        return {"carrier": "dhl_paket", "label": "DHL Paket",
                "color": "#ffcc00", "text": "#000", "auto": False,
                "url": f"https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html?lang=de&idc={tn}"}
    if re.match(r'^[A-Z]{2}\d{9}[A-Z]{2}$', tn.upper()):
        return {"carrier": "post", "label": "Post",
                "color": "#607d8b", "text": "#fff", "auto": False,
                "url": f"https://track24.net/?lang=en&number={tn}"}
    return {"carrier": "unknown", "label": "Невідомий",
            "color": "#37474f", "text": "#fff", "auto": False, "url": ""}


# ── Inject shipping stats into shipping app_index context ─────────────────────

def _get_shipping_stats():
    try:
        from django.db.models import Count
        from datetime import date
        month_start = date.today().replace(day=1)

        qs = Shipment.objects.values("status").annotate(n=Count("pk"))
        by_status = {row["status"]: row["n"] for row in qs}

        delivered_month = Shipment.objects.filter(
            status="delivered",
            created_at__date__gte=month_start,
        ).count()

        return {
            "draft":           by_status.get("draft", 0),
            "submitted":       by_status.get("submitted", 0),
            "label_ready":     by_status.get("label_ready", 0),
            "in_transit":      by_status.get("in_transit", 0),
            "delivered":       by_status.get("delivered", 0),
            "error":           by_status.get("error", 0),
            "delivered_month": delivered_month,
            "active":          (by_status.get("submitted", 0)
                                + by_status.get("label_ready", 0)
                                + by_status.get("in_transit", 0)),
        }
    except Exception:
        empty = {"draft": "—", "submitted": "—", "label_ready": "—",
                 "in_transit": "—", "delivered": "—", "error": "—",
                 "delivered_month": "—", "active": "—"}
        return empty


@admin.register(TrackingRule)
class TrackingRuleAdmin(admin.ModelAdmin):
    list_display  = ("carrier_type", "tracking_number_prefix", "priority", "tracker", "enabled", "interval_override")
    list_editable = ("tracking_number_prefix", "tracker", "enabled", "interval_override")
    list_filter   = ("carrier_type", "tracker", "enabled")
    ordering      = ("carrier_type", "priority")

    def get_list_display_links(self, request, list_display):
        return ("carrier_type",)


@admin.register(TrackingAttemptLog)
class TrackingAttemptLogAdmin(admin.ModelAdmin):
    list_display  = ("created_at", "shipment_id", "tracker", "success", "status_found",
                     "duration_ms", "error_short")
    list_filter   = ("tracker", "success")
    readonly_fields = ("created_at", "shipment", "tracker", "success", "status_found",
                       "error", "duration_ms")
    search_fields = ("tracker", "status_found", "error")

    def has_add_permission(self, request):
        return False

    def error_short(self, obj):
        if not obj.error:
            return ""
        return obj.error[:80] + ("…" if len(obj.error) > 80 else "")
    error_short.short_description = _("Помилка")


@admin.register(ShippingSettings)
class ShippingSettingsAdmin(admin.ModelAdmin):
    """Singleton — налаштування доставки."""

    readonly_fields = ("last_tracking_run", "tracking_actions", "tracking_rules_panel",
                       "tracking_log_link", "packaging_sync_panel", "packaging_stock_panel")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and ({"packaging_default_min", "packaging_alert_enabled"} & set(form.changed_data)):
            from .services import packaging_stock   # тепер мало — одним повідомленням (про кого ще не попереджали)
            transaction.on_commit(packaging_stock.check_all_low)

    fieldsets = [
        ("📦 Запас коробок", {
            "fields": ("packaging_default_min", "packaging_alert_enabled",
                       ("packaging_alert_email", "packaging_alert_telegram"),
                       "packaging_alert_repeat_days", "packaging_stock_panel"),
            "description": (
                "Коробки з «Вести облік на складі»: оформлене відправлення списує коробку його розмірів, "
                "скасоване — повертає. Коли залишиться «Мінімальний запас» або менше — повідомлення "
                "«📦 Мало коробок». Кому на пошту й у які Telegram-чати — «Налаштування → Сповіщення» → "
                "«🗺 Хто що отримує», рядок «📦 Мало коробок»."
            ),
        }),
        ("📦 Синхронізація упаковок", {
            "fields": ("packaging_sync_panel",),
            "description": (
                "Аналізує параметри минулих відправлень і автоматично "
                "налаштовує упаковку для товарів що ніколи не пакувались вручну."
            ),
        }),
        ("🔄 Автоматичний трекінг", {
            "fields": (
                "auto_tracking_enabled",
                "tracking_interval_minutes",
                "last_tracking_run",
                "tracking_actions",
            ),
            "description": (
                "Cron запускає команду кожні 5 хвилин, але команда сама пропустить запуск "
                "якщо ще не вийшов інтервал:<br>"
                "<code>*/5 * * * * docker-compose exec -T web python manage.py track_shipments</code>"
            ),
        }),
        ("🔔 Сповіщення про затримки", {
            "fields": ("delay_notify_enabled", "delay_notify_frequency"),
            "description": (
                "Telegram-сповіщення надсилаються коли ETA посилки прострочена або "
                "перевізник підтвердив затримку."
            ),
        }),
        ("⚙️ Пріоритет та захист статусу", {
            "fields": (
                "status_conflict_priority",
                "prefer_tracking_number",
                "status_upgrade_only",
                "order_status_lock_delivered",
                "trust_cached_tracking",
            ),
            "description": (
                "<b>Пріоритет при конфлікті статусів:</b> що робити якщо DigiKey каже «Доставлено», "
                "а UPS — «В дорозі». <em>Перевізник</em> = не довіряти маркетплейсу поки "
                "є активне відправлення.<br>"
                "<b>Пріоритет трекінг-номера:</b> якщо посилка має трекінг-номер, "
                "система спочатку запитує пряму API (DHL/UPS), потім Jumingo.<br>"
                "<b>Тільки підвищувати статус відправлення:</b> блокує відкат "
                "статусу посилки назад (наприклад «Доставлено» → «В дорозі»).<br>"
                "<b>Блокувати статус після «Доставлено»:</b> захищає замовлення — "
                "трекінг не зможе знизити статус з «Доставлено» назад до «Відправлено».<br>"
                "<b>Довіряти кешу при збої API:</b> якщо API недоступний, "
                "система використає останній збережений статус. "
                "<span style='color:#f85149;font-weight:700'>Небезпечно</span> — "
                "старий кеш «Доставлено» може хибно закрити замовлення яке ще в дорозі."
            ),
        }),
        ("📋 Правила трекінгу", {
            "fields": ("tracking_rules_panel",),
            "description": (
                "<b>Як працює:</b> система перевіряє трекінг-номер на відповідність "
                "префіксу (напр. <code>1Z</code> → UPS, <code>JD</code> → DHL Paket). "
                "Якщо префікс не знайдено — визначає трекер за типом перевізника. "
                "Правила перебираються по пріоритету; при помилці пробує наступний."
            ),
        }),
        ("📝 Лог спроб трекінгу", {
            "fields": ("tracking_log_max_entries", "tracking_log_link"),
        }),
        ("🛒 Підтвердження відправлення в магазині", {
            "fields": ("shop_confirm_prompt", "shop_confirm_sources"),
            "description": (
                "Коли у відправлення є етикетка або трек-номер, а замовлення ще не «Відправлено», "
                "на сторінці відправлення з'являється банер з кнопками: "
                "<b>Підтвердити автоматично</b> · <b>Вручну</b> (лише DigiKey — форма підтвердження) · <b>Відхилити</b>.<br>"
                "DigiKey підтверджується через DigiKey Marketplace API; інші джерела — замовлення "
                "позначається як «Відправлено» в Minerva."
            ),
        }),
    ]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        from sales.models import SalesSource
        choices = [(s.slug, f"{s.name} ({s.slug})") for s in SalesSource.objects.order_by("order", "name")]
        current = set((obj.shop_confirm_sources or []) if obj else [])
        choices += [(slug, slug) for slug in sorted(current - {c[0] for c in choices})]
        form.base_fields["shop_confirm_sources"] = forms.MultipleChoiceField(
            label="Для яких джерел (магазинів)", choices=choices, required=False,
            widget=forms.CheckboxSelectMultiple,
            help_text=ShippingSettings._meta.get_field("shop_confirm_sources").help_text,
        )
        return form

    def tracking_actions(self, obj):
        if not obj or not obj.pk:
            return "—"
        return format_html(
            '<a href="../run-tracking/" style="'
            'display:inline-block;padding:8px 18px;'
            'background:#1976d2;color:#fff;border-radius:6px;'
            'text-decoration:none;font-weight:600;font-size:13px">'
            '🔄 Запустити оновлення зараз</a>&nbsp;&nbsp;'
            '<span style="color:var(--text-muted,#888);font-size:12px">'
            'Ігнорує інтервал — оновить всі активні відправлення негайно</span>'
        )
    tracking_actions.short_description = _("Дії")

    def tracking_rules_panel(self, obj):
        from django.utils.safestring import mark_safe

        try:
            rules = list(TrackingRule.objects.order_by("carrier_type", "priority"))
        except Exception:
            return format_html(
                '<span style="color:#f44336">Таблиця правил недоступна — запустіть migrate</span>'
            )

        if not rules:
            return format_html(
                '<span style="color:#ff9800">Правила не налаштовані.</span> '
                'Запустіть: <code>python manage.py setup_tracking_rules</code><br>'
                '<a href="/admin/shipping/trackingrule/" style="color:#1976d2">Додати вручну →</a>'
            )

        TRACKER_ICONS = {
            "jumingo":   "🔗",
            "dhl":       "📦",
            "dhl_track": "📡",
            "ups":       "🟤",
            "fedex":     "🟣",
        }
        CARRIER_ICONS = {
            "jumingo": "🔗",
            "dhl":     "📦",
            "ups":     "🟤",
            "fedex":   "🟣",
            "other":   "📮",
        }
        PRIORITY_LABELS = {1: "основний", 2: "fallback 1", 3: "fallback 2"}

        rows = []
        prev_carrier = None
        for rule in rules:
            border = "border-top:1px solid var(--border-color,#333)" if rule.carrier_type != prev_carrier else ""
            prev_carrier = rule.carrier_type
            enabled_html = (
                '<span style="color:#4caf50;font-size:11px">✅ увімк</span>'
                if rule.enabled else
                '<span style="color:#f44336;font-size:11px">⛔ вимк</span>'
            )
            prefix_html = (
                f'<code style="background:var(--bg-hover,#1e2d40);padding:1px 5px;border-radius:3px">'
                f'{escape(rule.tracking_number_prefix)}*</code>'
                if rule.tracking_number_prefix else
                '<span style="color:var(--text-muted,#888);font-size:11px">за типом</span>'
            )
            rows.append(
                f'<tr style="font-size:13px;{border}">'
                f'<td style="padding:5px 10px;color:var(--text-muted,#888)">'
                f'{CARRIER_ICONS.get(rule.carrier_type,"📮")} {escape(rule.get_carrier_type_display())}</td>'
                f'<td style="padding:5px 10px">{prefix_html}</td>'
                f'<td style="padding:5px 10px;color:var(--text-muted,#888);font-size:11px">'
                f'{PRIORITY_LABELS.get(rule.priority, f"p{rule.priority}")}</td>'
                f'<td style="padding:5px 10px">'
                f'{TRACKER_ICONS.get(rule.tracker,"🔧")} {escape(rule.get_tracker_display())}</td>'
                f'<td style="padding:5px 10px">{enabled_html}</td>'
                f'</tr>'
            )

        edit_url = reverse("admin:shipping_trackingrule_changelist")
        html = (
            '<table style="border-collapse:collapse;margin-bottom:10px">'
            '<thead><tr style="font-size:11px;color:var(--text-muted,#888)">'
            '<th style="padding:4px 10px;text-align:left">Перевізник</th>'
            '<th style="padding:4px 10px;text-align:left">Префікс</th>'
            '<th style="padding:4px 10px;text-align:left">Роль у ланцюгу</th>'
            '<th style="padding:4px 10px;text-align:left">Трекер</th>'
            '<th style="padding:4px 10px;text-align:left">Стан</th>'
            '</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody>'
            '</table>'
            f'<a href="{escape(edit_url)}" style="display:inline-block;padding:6px 14px;'
            'background:var(--bg-hover,#1e2d40);color:var(--text,#c9d8e4);'
            'border-radius:5px;text-decoration:none;font-size:12px;'
            'border:1px solid var(--border-color,#333)">✏️ Редагувати правила</a>'
        )
        return mark_safe(html)
    tracking_rules_panel.short_description = _("Поточні правила")

    def tracking_log_link(self, obj):
        url = reverse("admin:shipping_trackingattemptlog_changelist")
        count = TrackingAttemptLog.objects.count()
        return format_html(
            '<a href="{}" style="display:inline-block;padding:6px 14px;'
            'background:var(--bg-hover,#1e2d40);color:var(--text,#c9d8e4);'
            'border-radius:5px;text-decoration:none;font-size:12px;'
            'border:1px solid var(--border-color,#333)">📋 Відкрити лог трекінгу ({} записів) →</a>',
            url, count,
        )
    tracking_log_link.short_description = ""

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "",
                self.admin_site.admin_view(self._redirect_singleton),
                name="shipping_shippingsettings_changelist",
            ),
            path(
                "<int:pk>/run-tracking/",
                self.admin_site.admin_view(self._run_tracking),
                name="shipping_shippingsettings_run_tracking",
            ),
            path(
                "<int:pk>/sync-packaging/",
                self.admin_site.admin_view(self._sync_packaging),
                name="shipping_shippingsettings_sync_packaging",
            ),
            path(
                "<int:pk>/packaging-alert/",
                self.admin_site.admin_view(self._packaging_alert_now),
                name="shipping_shippingsettings_packaging_alert",
            ),
        ]
        return custom + urls

    @admin.display(description=_("Коробки з обліком"))
    def packaging_stock_panel(self, obj):
        from .services.packaging_stock import _with_default
        mats = _with_default(list(PackagingMaterial.objects.filter(track_stock=True, is_active=True).order_by("name")))
        changelist = reverse("admin:shipping_packagingmaterial_changelist")
        if not mats:
            return format_html('{} <a href="{}">{} →</a>', _("Жодна коробка ще не має обліку на складі."),
                               changelist, _("Пакувальні матеріали"))
        rows = format_html_join("", '<tr><td><a href="{}">{}</a></td><td style="text-align:right">{}</td>'
                                    '<td style="text-align:right">{}</td><td>{}</td></tr>', (
            (reverse("admin:shipping_packagingmaterial_change", args=[m.pk]), str(m), m.stock_qty,
             (str(m.min_stock) if m.min_stock is not None
              else f"{m.effective_min} ({_('загальний')})" if m.effective_min is not None else "—"),
             "⚠️ " + str(_("мало")) if m.is_low else ("✓" if m.effective_min is not None else "—"))
            for m in mats))
        routes = reverse("admin:config_notificationsettings_changelist")
        send = format_html(
            '<button type="submit" form="pkg-alert-form" class="button" style="margin-top:8px">{}</button>',
            _("🔔 Надіслати зараз про коробки, яких мало"))
        return format_html(
            '<table style="font-size:12px;min-width:360px"><tr><th>{}</th><th>{}</th><th>{}</th><th></th></tr>{}'
            '</table>{}<div class="help">{} <a href="{}">{} →</a></div>'
            '<script>(function(){{var f=document.createElement("form");f.id="pkg-alert-form";f.method="post";'
            'f.action="{}";f.style.display="none";var c=document.querySelector("[name=csrfmiddlewaretoken]");'
            'if(c){{var i=document.createElement("input");i.type="hidden";i.name=c.name;i.value=c.value;'
            'f.appendChild(i);}}document.body.appendChild(f);}})();</script>',
            _("Коробка"), _("На складі"), _("Мінімум"), rows, send,
            _("Кому на пошту й у які чати —"), routes, _("Хто що отримує"),
            reverse("admin:shipping_shippingsettings_packaging_alert", args=[obj.pk if obj else 1]))

    def _packaging_alert_now(self, request, pk):
        """POST «🔔 Надіслати зараз»: «📦 Мало коробок» про всі коробки, яких мало (право змінювати налаштування)."""
        back = redirect(reverse("admin:shipping_shippingsettings_change", args=[pk]))
        if request.method != "POST":
            return back
        if not self.has_change_permission(request):
            messages.error(request, _("Немає права змінювати налаштування доставки."))
            return back
        from .services import packaging_stock
        low, sent = packaging_stock.send_now()
        if not low:
            messages.info(request, _("Зараз усіх коробок достатньо — повідомляти нема про що."))
        elif sent:
            messages.success(request, _("📦 Надіслано ({}) про: {}").format(", ".join(sent),
                                                                          ", ".join(str(m) for m in low)))
        else:
            messages.warning(request, _("Не надіслано: увімкніть ✉️ / 💬 тут і пошту / Telegram у «Налаштування → "
                                        "Сповіщення» (SMTP, бот, адреси)."))
        return back

    def _redirect_singleton(self, request):
        obj = ShippingSettings.get()
        return redirect(reverse("admin:shipping_shippingsettings_change", args=[obj.pk]))

    def _run_tracking(self, request, pk):
        from django.core.management import call_command
        import io
        out = io.StringIO()
        try:
            call_command("track_shipments", "--force", stdout=out)
            messages.success(request, f"✅ Трекінг оновлено. {out.getvalue().strip().splitlines()[-1]}")
        except Exception as e:
            messages.error(request, f"❌ Помилка: {e}")
        return redirect(reverse("admin:shipping_shippingsettings_change", args=[1]))

    def packaging_sync_panel(self, obj):
        if not obj or not obj.pk:
            return "—"
        sync_url = reverse("admin:shipping_shippingsettings_sync_packaging", args=[obj.pk])
        return format_html(
            '<div id="pkg-sync-wrap">'
            '<p style="color:var(--text-muted);font-size:13px;margin:0 0 10px">'
            'Аналізує всі минулі відправлення: для товарів без упаковки, а також коли в коробку '
            'вмістилось більше, ніж Minerva знає, запам\'ятовує коробку, скільки одиниць у неї '
            'вмістилось (усі товари коробки разом) і вагу посилки. '
            'Знаходить або створює відповідний пакувальний матеріал.'
            '</p>'
            '<button type="button" id="pkgSyncPreviewBtn"'
            ' data-url="{}"'
            ' style="padding:8px 18px;background:#1565c0;color:#fff;border:none;'
            'border-radius:6px;cursor:pointer;font-weight:600;font-size:13px">'
            '🔍 Аналізувати відправлення</button>'
            '<div id="pkgSyncResult" style="margin-top:14px"></div>'
            '</div>'
            '<script>'
            '(function(){{'
            'var btn=document.getElementById("pkgSyncPreviewBtn");'
            'if(!btn)return;'
            'btn.addEventListener("click",function(){{'
            '  btn.disabled=true;btn.textContent="⏳ Аналіз...";'
            '  var url=btn.dataset.url;'
            '  fetch(url,{{headers:{{"X-Requested-With":"XMLHttpRequest"}}}})'
            '  .then(function(r){{return r.json();}})'
            '  .then(function(d){{'
            '    btn.disabled=false;btn.textContent="🔍 Аналізувати відправлення";'
            '    var res=document.getElementById("pkgSyncResult");'
            '    if(!d.total){{'
            '      res.innerHTML=\'<span style="color:var(--ok)">✅ Minerva вже знає упаковку всіх товарів</span>\';'
            '      return;'
            '    }}'
            '    var rows=d.candidates.map(function(c,i){{'
            '      var wt=c.weight_g?(c.weight_g+"г"+(c.approx?" ≈":"")):"—";'
            '      var bg=i%2===0?"background:var(--bg-card-2)":"background:var(--bg-hover)";'
            '      return "<tr style=\'"+bg+";border-bottom:1px solid var(--border)\'>"'
            '        +"<td style=\'padding:5px 10px;font-family:monospace;font-weight:600;color:var(--text)\'>"+c.sku+"</td>"'
            '        +"<td style=\'padding:5px 10px;color:var(--text)\'>"+c.order_number+"</td>"'
            '        +"<td style=\'padding:5px 10px;text-align:center;color:var(--text);font-weight:600\'>"+c.qty+"</td>"'
            '        +"<td style=\'padding:5px 10px;color:var(--text)\'>"+c.dims+"</td>"'
            '        +"<td style=\'padding:5px 10px;color:var(--text)\'>"+wt+"</td>"'
            '        +"</tr>";'
            '    }}).join("");'
            '    res.innerHTML='
            '      \'<div style="color:var(--text);margin-bottom:8px">Знайдено <b>\'+d.total+\'</b> нових упаковок товарів (к-сть — скільки одиниць вмістила коробка):</div>\''
            '      +\'<div style="font-size:11px;color:var(--text-muted);margin-bottom:8px">≈ — у коробці було кілька товарів, вага — на всю коробку</div>\''
            '      +\'<div style="border:1px solid var(--border-strong);border-radius:6px;overflow:hidden;margin-bottom:12px">\''
            '      +\'<table style="font-size:12px;border-collapse:collapse;width:100%">\''
            '      +\'<thead><tr style="background:var(--bg-card-2)">\''
            '      +\'<th style="padding:6px 10px;text-align:left;color:var(--text);font-weight:700;border-bottom:2px solid var(--border-strong)">SKU</th>\''
            '      +\'<th style="padding:6px 10px;text-align:left;color:var(--text);font-weight:700;border-bottom:2px solid var(--border-strong)">Замовлення</th>\''
            '      +\'<th style="padding:6px 10px;text-align:center;color:var(--text);font-weight:700;border-bottom:2px solid var(--border-strong)">К-сть</th>\''
            '      +\'<th style="padding:6px 10px;text-align:left;color:var(--text);font-weight:700;border-bottom:2px solid var(--border-strong)">Розміри</th>\''
            '      +\'<th style="padding:6px 10px;text-align:left;color:var(--text);font-weight:700;border-bottom:2px solid var(--border-strong)">Вага</th>\''
            '      +\'</tr></thead><tbody>\'+rows+\'</tbody></table></div>\''
            '      +\'<button type="button" id="pkgSyncApplyBtn"\''
            '      +\' style="padding:8px 20px;background:var(--ok);color:#fff;border:none;\''
            '      +\'border-radius:6px;cursor:pointer;font-weight:600;font-size:13px">\''
            '      +\'✅ Застосувати (\'+d.total+\' товар(ів))</button>\''
            '      +\'<span id="pkgSyncApplyStatus" style="margin-left:12px;font-size:12px;color:var(--text)"></span>\';'
            '    var applyBtn=document.getElementById("pkgSyncApplyBtn");'
            '    if(applyBtn){{'
            '      applyBtn.addEventListener("click",function(){{'
            '        applyBtn.disabled=true;applyBtn.textContent="⏳ Застосування...";'
            '        var csrf=document.querySelector("[name=csrfmiddlewaretoken]");'
            '        fetch(url,{{method:"POST",headers:{{"X-CSRFToken":csrf?csrf.value:"","X-Requested-With":"XMLHttpRequest"}}}})'
            '        .then(function(r){{return r.json();}})'
            '        .then(function(d2){{'
            '          applyBtn.textContent="✅ Готово";'
            '          var st=document.getElementById("pkgSyncApplyStatus");'
            '          if(st)st.textContent=d2.msg||d2.error;'
            '        }}).catch(function(e){{'
            '          applyBtn.disabled=false;applyBtn.textContent="✅ Застосувати";'
            '        }});'
            '      }});'
            '    }}'
            '  }}).catch(function(){{'
            '    btn.disabled=false;btn.textContent="🔍 Аналізувати відправлення";'
            '  }});'
            '}});'
            '}})();'
            '</script>',
            sync_url,
        )
    packaging_sync_panel.short_description = _("Синхронізація")

    def _sync_packaging(self, request, pk):
        """Аналізує минулі відправлення (`services.packaging.learn_plan`, від найновіших):
        товар без упаковки або коробка, у яку вмістилось більше, ніж Minerva знає.
        GET — перегляд, POST — записати (право додавати упаковку товарів)."""
        from django.db import transaction
        from django.http import JsonResponse
        from django.utils.html import escape
        from .services.packaging import learn, learn_plan, materials

        if request.method not in ("GET", "POST"):
            return JsonResponse({"error": "Method not allowed"}, status=405)
        apply = request.method == "POST"
        if apply and not request.user.has_perm("shipping.add_productpackaging"):
            return JsonResponse({"error": "Немає права додавати упаковку товарів"}, status=403)

        pool = materials()
        shipments = (Shipment.objects
                     .filter(order__isnull=False)
                     .select_related("order")
                     .prefetch_related("packages")
                     .order_by("-pk"))
        preview, created = [], 0
        with transaction.atomic():
            for shipment in shipments:
                plan = learn_plan(shipment, pool)
                if not plan:
                    continue
                preview += [{
                    "sku":          escape(c["sku"]),
                    "order_number": escape(shipment.order.order_number or str(shipment.order.pk)),
                    "qty":          c["qty_per_box"],
                    "dims":         escape(c["dims"]),
                    "weight_g":     c["weight_g"],
                    "approx":       c["approx"],
                } for c in plan]
                # Записане враховує наступне (старіше) відправлення; перегляд — відкочується
                created += len(learn(shipment, plan, pool))
            if not apply:
                transaction.set_rollback(True)

        if not apply:
            return JsonResponse({"candidates": preview, "total": len(preview)})
        msg = (f"Створено {created} запис(ів) упаковки" if created
               else "Minerva вже знає упаковку всіх товарів")
        return JsonResponse({"ok": True, "created": created, "msg": msg})

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AddressBook)
class AddressBookAdmin(admin.ModelAdmin):
    list_display  = ('name', 'company', 'cat_badge', 'scope_badge', 'addr_city',
                     'addr_country', 'email', 'phone', 'use_count')
    list_filter   = ('category', 'addr_country', 'is_sender')
    search_fields = ('name', 'company', 'email', 'addr_city', 'addr_zip')
    ordering      = ('-use_count', 'name')

    fieldsets = (
        ('👤 Контакт', {
            'fields': ('name', 'company', 'category', 'is_sender', 'owner'),
        }),
        ('📮 Адреса', {
            'fields': ('addr_street', ('addr_city', 'addr_zip'), ('addr_state', 'addr_country')),
        }),
        ('📞 Зв\'язок', {
            'fields': ('email', 'phone'),
        }),
        ('📝 Нотатки', {
            'fields': ('notes',),
            'classes': ('collapse',),
        }),
    )
    readonly_fields = ('use_count', 'created_at', 'updated_at')

    def get_queryset(self, request):
        from django.db.models import Q
        qs = super().get_queryset(request)
        if request.user.is_superuser:
            return qs
        return qs.filter(Q(owner__isnull=True) | Q(owner=request.user))

    def save_model(self, request, obj, form, change):
        # Non-superusers creating a new entry: default owner = themselves (personal)
        if not change and not obj.owner and not request.user.is_superuser:
            obj.owner = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="Категорія")
    def cat_badge(self, obj):
        colors = {
            'client':    ('#1565c0', '#bbdefb'),
            'supplier':  ('#2e7d32', '#c8e6c9'),
            'sender':    ('#e65100', '#ffe0b2'),
            'warehouse': ('#4527a0', '#ede7f6'),
            'other':     ('#424242', '#eeeeee'),
        }
        bg, fg = colors.get(obj.category, ('#424242', '#eeeeee'))
        return format_html(
            '<span style="background:{};color:{};padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700">'
            '{}</span>', bg, fg, obj.get_category_display()
        )

    @admin.display(description="Доступ")
    def scope_badge(self, obj):
        if obj.owner_id is None:
            return format_html(
                '<span style="color:#3fb950;font-size:11px;font-weight:700">🌐 Спільний</span>'
            )
        return format_html(
            '<span style="color:#58a6ff;font-size:11px;font-weight:700">🔒 {}</span>',
            obj.owner.get_username() if obj.owner else '—'
        )

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                '<int:pk>/use/',
                self.admin_site.admin_view(self._use_view),
                name='shipping_addressbook_use',
            ),
        ]
        return custom + urls

    def _use_view(self, request, pk):
        if request.method == 'POST':
            AddressBook.objects.filter(pk=pk).update(use_count=models.F('use_count') + 1)
        return JsonResponse({'ok': True})


_orig_shipping_app_index = admin.site.app_index


def _shipping_app_index(request, app_label, extra_context=None):
    if app_label == "shipping":
        extra_context = extra_context or {}
        extra_context["shipping_stats"] = _get_shipping_stats()
    return _orig_shipping_app_index(request, app_label, extra_context)


admin.site.app_index = _shipping_app_index
