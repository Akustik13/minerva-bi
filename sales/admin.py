from django.contrib import admin
from core.mixins import AuditableMixin
from projects.panels import ProjectsBlockMixin
from crm.utils import sync_customer_from_order
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe
from django.db.models import Sum
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import path, reverse
from django import forms
from django.forms import widgets
from .models import SalesOrder, SalesOrderLine, SalesSource, SalesSettings
from .forms import SalesImportForm, SalesExcelUploadForm
import openpyxl
from decimal import Decimal, InvalidOperation
import re


COMMON_CURRENCIES = ["USD", "EUR", "GBP", "CHF", "JPY", "CNY", "PLN", "UAH",
                     "CZK", "HUF", "CAD", "AUD", "SEK", "NOK", "DKK"]


class CurrencyComboWidget(widgets.TextInput):
    """Text input with datalist — shows all options on focus, allows free entry."""
    def render(self, name, value, attrs=None, renderer=None):
        if attrs is None:
            attrs = {}
        list_id = "sv-currency-datalist"
        attrs["list"] = list_id
        attrs.setdefault("style", "width:82px")
        # On focus: clear so all datalist options appear; on blur: restore if empty
        attrs["onfocus"] = "this._sv=this.value;this.value=''"
        attrs["onblur"] = "if(!this.value)this.value=this._sv"
        html = super().render(name, value, attrs, renderer)
        options = "".join(f'<option value="{c}">' for c in COMMON_CURRENCIES)
        html += f'<datalist id="{list_id}">{options}</datalist>'
        return mark_safe(html)


class SalesOrderLineInlineForm(forms.ModelForm):
    currency = forms.CharField(
        max_length=8,
        required=False,
        initial="USD",
        widget=CurrencyComboWidget(),
    )
    unit_price = forms.DecimalField(
        required=False,
        max_digits=18,
        decimal_places=4,
        widget=forms.NumberInput(attrs={"step": "0.0001", "style": "width:90px"}),
    )
    total_price = forms.DecimalField(
        required=False,
        max_digits=18,
        decimal_places=4,
        widget=forms.NumberInput(attrs={"step": "0.0001", "style": "width:90px"}),
    )

    class Meta:
        model = SalesOrderLine
        fields = "__all__"
import json
import os
import tempfile
import uuid
from datetime import date
from pathlib import Path
import shutil


_SOURCE_TIPS = {
    "slug": (
        "Код (slug) — внутрішній ідентифікатор джерела",
        "Це короткий технічний код, який система зберігає\n"
        "всередині кожного замовлення замість повної назви.\n\n"
        "Правила:\n"
        "• тільки латинські літери та цифри\n"
        "• замість пробілу — підкреслення _\n"
        "• Приклади: digikey, nova_post, webshop\n\n"
        "Структуру бази даних НЕ змінює — це просто\n"
        "текстове значення, яке зберігається в замовленнях.\n\n"
        "❗ Якщо після збереження джерела ви вирішите\n"
        "змінити цей код — замовлення що вже мають старий код\n"
        "перестануть відображатися під цим джерелом.\n"
        "Назву і колір змінювати можна вільно."
    ),
    "name": (
        "Назва — відображається в інтерфейсі",
        "Це те, що бачать користувачі в списках та бейджах.\n"
        "Можна писати будь-якою мовою, з пробілами.\n\n"
        "Змінювати можна вільно — на базу даних не впливає."
    ),
    "color": (
        "Колір бейджу (мітки) у форматі HEX",
        "Визначає колір кольорової мітки джерела замовлення.\n\n"
        "Формат: # і 6 символів (цифри 0-9 та літери a-f)\n"
        "Приклади:\n"
        "• #e91e63 — рожевий (DigiKey)\n"
        "• #ff9800 — помаранчевий (Nova Post)\n"
        "• #4caf50 — зелений\n"
        "• #607d8b — сірий (default)\n\n"
        "Змінювати можна вільно — лише зовнішній вигляд."
    ),
    "order": (
        "Порядок відображення в списках та дропдаунах",
        "Менше число — вище в списку.\n\n"
        "Приклади: 1, 2, 3 … або 10, 20, 30\n"
        "(числа з запасом зручніші — легше вставити між ними).\n\n"
        "Змінювати можна вільно — на дані не впливає."
    ),
}


def source_choices(current=""):
    """Вибір «Source» у картці замовлення: джерела з довідника + поточне значення замовлення, навіть якщо
    його в довіднику немає — інакше браузер покаже перше джерело і «Зберегти» тихо змінить джерело."""
    choices = list(SalesSource.objects.order_by("order", "name").values_list("slug", "name"))
    current = (current or "").strip() if isinstance(current, str) else ""
    if choices and current and current not in {slug for slug, _ in choices}:
        choices.insert(0, (current, f"{current} — немає в довіднику джерел"))
    return choices


def _mtip_sales(field_key):
    title, body = _SOURCE_TIPS.get(field_key, ("", ""))
    body_html = body.replace("\n", "<br>")
    return mark_safe(
        f'<i class="mtip" aria-label="{title}">'
        f'?<span class="mtip-body"><b>{title}</b><br>{body_html}</span>'
        f'</i>'
    )


@admin.register(SalesSource)
class SalesSourceAdmin(admin.ModelAdmin):
    list_display       = ("order", "slug", "name", "color_badge")
    list_display_links = ("slug",)
    list_editable      = ("order",)
    search_fields      = ("slug", "name")
    ordering           = ("order", "name")

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        for field_key in ("slug", "name", "color", "order"):
            if field_key in form.base_fields:
                form.base_fields[field_key].help_text = _mtip_sales(field_key)
        return form

    def color_badge(self, obj):
        return format_html(
            '<span style="background:{};color:#fff;padding:3px 12px;border-radius:10px;'
            'font-size:12px;font-weight:bold">{}</span>',
            obj.color, obj.name)
    color_badge.short_description = "Вигляд бейджу"


@admin.register(SalesSettings)
class SalesSettingsAdmin(admin.ModelAdmin):
    change_form_template = 'admin/sales/salessettings/change_form.html'
    fieldsets = (
        ('📁 Локальне збереження документів', {
            'fields': ('local_save_enabled', 'local_docs_path'),
            'description': (
                'Вкажіть папку на ПК, куди автоматично копіюватимуться всі документи '
                '(завантажені файли та згенеровані PDF). '
                'Працює коли Django запущено локально або при монтуванні тому Docker → Windows.'
            ),
        }),
        ('🖥️ Відображення списку замовлень', {
            'fields': ('show_product_image_tooltip', 'show_pdf_preview', 'datasheet_priority', 'image_priority',
                       'label_open_mode'),
            'description': (
                '<b>Попередній перегляд фото / PDF</b> — при наведенні на Артикул або значок 📄 '
                'показує фото або PDF у маленькому спливаючому вікні.<br>'
                '<b>Пріоритет PDF / Фото</b> — якщо у товару є і локально завантажений файл, '
                'і посилання (URL) — вкажіть що відображати в першу чергу. '
                'Fallback: якщо пріоритетне джерело порожнє — використовується інше.'
            ),
        }),
        ('🏷️ Етикетки DYMO', {
            'fields': ('dymo_open_mode', 'dymo_print_preview', 'dymo_origin_mark', 'order_label_photos',
                       'order_label_photo_style', 'dymo_label_source',
                       'antenna_label_sources', 'antenna_label_digikey', 'antenna_label_window'),
            'description': (
                'Кнопка 🖨️ Друкувати в замовленнях, картці товару й на сторінці «Наклейки DYMO»; '
                'правий клік на ній — інші варіанти. Етикетки, якої немає в базі, не буває: антени (AN…), '
                'фільтри (FT…) та інші товари формуються з шаблону; тут — що вікно перевірки бере за замовчуванням. '
                'Перегляд, копії й позначка в куті — для всіх етикеток.'
            ),
        }),
        ('⚙️ Поведінка при генерації документів', {
            'fields': ('auto_save_to_server', 'auto_save_labels_to_server'),
            'description': (
                '<b>Автоматично зберігати PDF на сервер</b> — для кнопок 💾 на Пакувальному листі / Proforma / CN23. '
                '<b>Зберігати мітки перевізника</b> — при створенні UPS/DHL мітки '
                'PDF автоматично копіюється у папку документів замовлення на сервері '
                'і відображається в розділі «📋 Завантажені документи».'
            ),
        }),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = SalesSettings.get()
        return redirect(reverse('admin:sales_salessettings_change', args=[obj.pk]))


class OrderPackagingInline(admin.TabularInline):
    model = None  # встановлюється нижче після імпорту
    extra = 0
    fields = ('packaging', 'qty_boxes', 'actual_weight_g', 'notes')
    verbose_name        = 'Тип коробки'
    verbose_name_plural = '📦 Фактична упаковка (статистика)'

    def get_formset(self, request, obj=None, **kwargs):
        fs = super().get_formset(request, obj, **kwargs)
        fs.form.base_fields['qty_boxes'].label = 'К-сть шт (однакових)'
        fs.form.base_fields['qty_boxes'].help_text = 'Скільки однакових коробок цього розміру (наприклад 5 = п\'ять однакових коробок)'
        return fs

try:
    from shipping.models import OrderPackaging as _OP
    OrderPackagingInline.model = _OP
except Exception:
    OrderPackagingInline = None  # shipping не встановлено


class SalesOrderLineInline(admin.TabularInline):
    model = SalesOrderLine
    form = SalesOrderLineInlineForm
    extra = 0
    readonly_fields = ("stock_status",)
    fields = ("product", "sku_raw", "qty", "unit_price", "total_price", "currency", "stock_status")
    autocomplete_fields = ("product",)

    # Темний фон для inline


    def stock_status(self, obj):
        if not obj.product:
            if obj.sku_raw:
                return format_html('<span style="color:#ff9800">⚠️ {} не в базі</span>', obj.sku_raw)
            return "—"
        cover = _line_cover(obj)
        stock = float(cover["free"])
        needed = float(cover.get("need", obj.qty) or 0)
        sent = float(cover.get("sent") or 0)
        wait = ""
        if stock < needed:
            # бракує, але вже замовлено в постачальника — «📥 +300 PO-10 · 15.11.2026»
            from inventory.services import stock as _stock
            inc = _stock.incoming_info([obj.product_id]).get(obj.product_id)
            if inc:
                wait = format_html(' <span style="font-size:11px;color:var(--link-fg,#58a6ff)" title="{}">📥 +{} {}{}</span>',
                                   "Чекаємо поставку від постачальника", int(inc["qty"]), ", ".join(inc["codes"]),
                                   f" · {inc['date']:%d.%m.%Y}" if inc["date"] else "")
        if sent and needed <= 0:
            return format_html('<span style="background:#2e7d32;color:#fff;padding:2px 8px;border-radius:8px;'
                               'font-size:11px">📦 ✓ {} відправлено</span>', int(sent))
        # товару на всі незакриті замовлення не вистачає — місце в черзі (кому вже є, а кому чекати)
        return format_html('{}{}{}', self._stock_badge(stock, needed, sent, wait), _queue_html(cover.get("queue")),
                           _bom_html(cover.get("bom")))
    stock_status.short_description = "На складі"

    @staticmethod
    def _stock_badge(stock, needed, sent, wait):
        if sent:
            # частину відправлено посилками: явно «ще відправити N», вільно на складі — для залишку
            tone = "#4caf50" if stock >= needed else ("#ff9800" if stock > 0 else "#f44336")
            return format_html('<span style="background:#e65100;color:#fff;padding:2px 8px;border-radius:8px;font-size:11px;'
                               'font-weight:700">⏳ ще відправити {}</span> <span style="background:{};color:#fff;'
                               'padding:2px 8px;border-radius:8px;font-size:11px">вільно {}</span> <span style="font-size:11px;'
                               'color:var(--text-muted)">📦 ✓ {} відправлено</span>{}',
                               int(needed), tone, max(0, int(stock)), int(sent), wait)
        if stock <= 0:
            return format_html('<span style="background:#f44336;color:#fff;padding:2px 8px;border-radius:8px;font-size:11px">🚫 Немає (0)</span>{}', wait)
        elif stock < needed:
            return format_html('<span style="background:#ff9800;color:#fff;padding:2px 8px;border-radius:8px;font-size:11px">⚠️ {} / {}</span>{}', int(stock), int(needed), wait)
        return format_html('<span style="background:#4caf50;color:#fff;padding:2px 8px;border-radius:8px;font-size:11px">✅ {} шт.</span>', int(stock))


def _queue_title(q):
    """Пояснення черги (підказка): скільки є, скільки треба всім, правило."""
    return (f"На всі незакриті замовлення не вистачає: для них є {int(q['pool'])}, потрібно {int(q['total'])}. "
            "Товар іде за чергою: 📌 закріплені → дедлайн відправки → дата замовлення.")


def _queue_html(q, wait_text=True):
    """«🔢 черга 3/3 · бракує 3 · ⚠️ дозамовити 2» для позиції, коли товару на всіх не вистачає (stock.lines_cover).
    🏭 Виріб «Збирається заздалегідь»: чого бракує, а з компонентів можна зібрати, — «🔧 зібрати N», не «дозамовити»,
    і смужка «готові · зібрати · бракує» (inventory/services/assembly.order_bar) з посиланням «🔧 Зібрати…»."""
    if not q:
        return ""
    parts = [format_html('{}🔢 черга {}/{}', "📌 " if q["pinned"] else "", q["rank"], q["of"])]
    if q["short"] > 0:
        parts.append(format_html('<b style="color:#ff9800">⏳ бракує {}</b>', int(q["short"])))
        if q.get("build"):
            parts.append(format_html('<b style="color:#1e88e5">🔧 зібрати {}</b>', _qty(q["build"])))
        if wait_text and q["wait"] > 0:
            parts.append(format_html('<b style="color:#f44336">⚠️ дозамовити {}</b>', int(q["wait"])))
    else:
        parts.append(format_html('<b style="color:#4caf50">✅ можна відправляти</b>'))
    bar = ""
    if q.get("can") is not None:
        from inventory.services import assembly
        bar = assembly.order_bar(q)
        if q["short"] > 0 and q.get("pid"):
            url = reverse("admin:inventory_product_assemble", args=[q["pid"]])
            want = q.get("build") or q["wait"] or q["short"]
            bar = format_html('{}<a href="{}?qty={}" style="font-size:11px" target="_blank">{}</a>', bar, url,
                              _qty(want), "🔧 Зібрати…")
    return format_html('<div style="font-size:11px;color:var(--text-muted);margin-top:3px" title="{}">{}</div>{}',
                       _queue_title(q), mark_safe(" · ".join(parts)), bar)


def _bom_html(bom):
    """«🔧 CA-SMAM-…: бракує 2 (черга 3/3)» — виробу бракує компонента BOM за чергою на компонент (stock.lines_cover)."""
    if not bom:
        return ""
    return format_html_join(
        "", '<div style="font-size:11px;margin-top:3px;color:#ff9800" title="{}">🔧 {}: <b>бракує {}</b> '
            '<span style="color:var(--text-muted)">(черга {}/{}){}</span></div>',
        (("Компонент BOM: без нього виріб не зібрати й не відправити. Черга на компонент — разом з його "
          "прямими продажами: 📌 → дедлайн → дата замовлення.", b["sku"], _qty(b["short"]), b["rank"], b["of"],
          f" · ⚠️ дозамовити {_qty(b['wait'])}" if b["wait"] > 0 else "") for b in bom))


def _qty(q):
    q = Decimal(str(q or 0))
    return f"{q.normalize():f}" if q != q.to_integral() else str(int(q))


def _line_cover(line):
    """Доступно для позиції: доступно на складі + те, що вже взяло це замовлення (кеш на замовленні)."""
    from inventory.services import stock as stock_service
    order = line.order
    cover = getattr(order, "_stock_cover", None)
    if cover is None:
        cover = order._stock_cover = stock_service.order_lines_cover(order)
    if line.pk in cover:
        return cover[line.pk]
    if not line.product_id:
        return {"available": Decimal("0"), "held": Decimal("0"), "free": Decimal("0")}
    a = stock_service.get_available(line.product)
    return {"available": a, "held": Decimal("0"), "free": a}


def _base_qs():
    """Unfiltered SalesOrder queryset for computing counts."""
    return SalesOrder.objects.all()


# ── Фільтри списку замовлень: одне правило для кнопок угорі, бічних фільтрів, лічильників і плиток Продажів ──

def _overdue(qs):
    """🔴 Прострочені: чекають відправки (sales.revenue.to_ship — без скасованих, відправлених, доставлених і запитів
    пропозиції, з «Впливає на склад»), а дедлайн відправки вже минув (сьогодні — ще ні). Те саме правило, що
    дашборд, сповіщення й задачі; раніше сюди потрапляли й запити пропозиції та замовлення без складу."""
    from django.utils import timezone
    from sales.revenue import to_ship
    return to_ship(qs).filter(shipping_deadline__lt=timezone.localdate())


def _shipped_this_month(qs):
    """🚚 Відправлено цього місяця: дата відправки — у поточному місяці (за часом Minerva, Europe/Berlin)."""
    from datetime import timedelta
    from django.utils import timezone
    start = timezone.localdate().replace(day=1)
    return qs.filter(shipped_at__gte=start, shipped_at__lt=(start + timedelta(days=32)).replace(day=1))


def _waiting(qs):
    """⏳ Чекає відправки — sales.revenue.to_ship (раніше «без дати відправки»: туди потрапляли й доставлені
    без дати, скасовані та запити пропозиції)."""
    from sales.revenue import to_ship
    return to_ship(qs)


def _shipped(qs):
    """✅ Відправлено: є дата відправки або статус «Відправлено» / «Доставлено» (імпортовані без дати — теж)."""
    from django.db.models import Q
    return qs.filter(Q(shipped_at__isnull=False) | Q(status__in=("shipped", "delivered")))


def _delayed(qs):
    """🚨 Затримка: є відправлення в дорозі, яке перевізник позначив затримкою."""
    from django.db.models import Exists, OuterRef
    from shipping.models import Shipment
    return qs.filter(Exists(Shipment.objects.filter(order=OuterRef("pk"), carrier_delayed=True,
                                                    status="in_transit")))


def _in_transit(qs):
    """🚚 В дорозі: статус «Відправлено» і є відправлення в дорозі."""
    from django.db.models import Exists, OuterRef
    from shipping.models import Shipment
    return qs.filter(Exists(Shipment.objects.filter(order=OuterRef("pk"), status="in_transit")), status="shipped")


def _list_counts(request) -> dict:
    """Лічильники кнопок угорі й бічних фільтрів — один раз на запит (раніше кожен фільтр і changelist_view
    рахували те саме ще раз: ~16 запитів по всіх замовленнях)."""
    cached = getattr(request, "_sv_list_counts", None)
    if cached is not None:
        return cached
    from django.db.models import Count, Q
    base = _base_qs().order_by()
    flags = base.aggregate(flagged=Count("id", filter=Q(is_flagged=True)))
    counts = {
        "status": dict(base.values_list("status").annotate(n=Count("id")).values_list("status", "n")),
        "source": dict(base.values_list("source").annotate(n=Count("id")).values_list("source", "n")),
        "country": list(base.exclude(addr_country="").values_list("addr_country").annotate(n=Count("id"))
                        .order_by("-n").values_list("addr_country", "n")),
        "flagged": flags["flagged"],
        "overdue": _overdue(base).count(),
        "month": _shipped_this_month(base).count(),
        "waiting": _waiting(base).count(),
        "shipped": _shipped(base).count(),
        "delayed": _delayed(base).count(),
        "in_transit": _in_transit(base).count(),
    }
    if request is not None:
        request._sv_list_counts = counts
    return counts


DATE_PARAMS = ("order_date__year", "order_date__month", "order_date__day")   # date_hierarchy = "order_date"
MONTHS = ("січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень",
          "жовтень", "листопад", "грудень")
_KEEP_PARAMS = ("o", "_popup", "_to_field")   # сортування й службове — «Скинути фільтри» їх лишає
_SERVICE_PARAMS = ("q", "all", "e", "_facets", "_changelist_filters")   # не фільтри (пошук — окремим пунктом)


def _active_filters(cl) -> dict:
    """Що зараз звужує список замовлень (смуга «Діє:» над списком): кожен увімкнений фільтр — назва, значення й
    посилання «✕» без нього; дата (рік / місяць / день угорі), пошук; «✕ Скинути фільтри» — без усього цього
    (сортування лишається). Значення, якого немає серед варіантів фільтра (напр. статус без замовлень), — як є."""
    from django.contrib.admin.views.main import SEARCH_VAR
    params = cl.params
    chips = []
    filter_params = []
    for spec in cl.filter_specs:
        expected = list(spec.expected_parameters())
        filter_params += expected
        if not any(p in params for p in expected):
            continue
        without = cl.get_query_string(remove=expected)
        display = None
        for choice in spec.choices(cl):
            if choice.get("selected") and choice.get("query_string") != without:
                display = re.sub(r"\s+\d+$", "", str(choice.get("display")))   # без лічильника «… 120»
                break
        if display is None:
            display = ", ".join(str(params[p]) for p in expected if p in params)
        chips.append({"key": expected[0], "title": str(spec.title), "value": display, "remove": without})
    date = [params.get(p) for p in DATE_PARAMS]
    if date[0]:
        parts = [str(date[0])]
        if date[1] and str(date[1]).isdigit() and 1 <= int(date[1]) <= 12:
            parts.append(MONTHS[int(date[1]) - 1])
        if date[2]:
            parts.append(str(date[2]))
        chips.append({"key": "date", "title": "Дата замовлення", "value": " · ".join(parts),
                      "remove": cl.get_query_string(remove=list(DATE_PARAMS))})
    if cl.query:
        chips.append({"key": "q", "title": "Пошук", "value": f"«{cl.query}»",
                      "remove": cl.get_query_string(remove=[SEARCH_VAR])})
    # поле з адреси (посилання з інших сторінок: ?email=…, ?customer_key=…) — Django фільтрує й за ним; параметр
    # бічного фільтра без варіантів (напр. країна, якої немає в замовленнях) Django не застосовує — без смуги
    consumed = {getattr(f, "parameter_name", None) for f in (cl.list_filter or ())}
    for p in params:
        if p in consumed or p in filter_params or p in DATE_PARAMS or p in _KEEP_PARAMS or p in _SERVICE_PARAMS:
            continue
        try:
            title = str(cl.model._meta.get_field(p.split("__")[0]).verbose_name)
        except Exception:   # noqa: BLE001 — не поле моделі: як є
            title = p
        chips.append({"key": p, "title": title, "value": str(params[p]), "remove": cl.get_query_string(remove=[p])})
    known = set(filter_params) | set(DATE_PARAMS) | {SEARCH_VAR}
    remove_all = list(known) + [p for p in params if p not in known and p not in _KEEP_PARAMS]
    return {"chips": chips, "reset": cl.get_query_string(remove=remove_all)}


def _top_counts(cl, request, active=None) -> dict:
    """Числа на кнопках угорі: скільки замовлень покаже список, якщо натиснути кнопку, — з усіма іншими увімкненими
    фільтрами (пошук, дата, інші кнопки, бічні фільтри). Без жодного фільтра — ті самі загальні числа, що в бічних
    фільтрах (_list_counts). Раніше числа завжди були по всіх замовленнях: «DigiKey 500» поруч із вибраним
    «Отримано», а натиснеш — 12."""
    counts = _list_counts(request)
    keys = ("status", "source", "in_transit", "delayed", "overdue", "flagged")
    if not (active if active is not None else _active_filters(cl))["chips"]:
        return {k: counts[k] for k in keys}
    from django.db.models import Count

    def base(param):    # як ChangeList для лічильників Django (filters.get_facet_queryset): усе, крім цього фільтра
        return cl.get_queryset(request, exclude_parameters=[param]).order_by()

    try:
        return {
            "status": dict(base("status").values_list("status").annotate(n=Count("id")).values_list("status", "n")),
            "source": dict(base("source").values_list("source").annotate(n=Count("id")).values_list("source", "n")),
            "in_transit": _in_transit(base("in_transit")).count(),
            "delayed": _delayed(base("delayed")).count(),
            "overdue": _overdue(base("overdue")).count(),
            "flagged": base("flagged").filter(is_flagged=True).count(),
        }
    except Exception:   # noqa: BLE001 — неправильні параметри адреси: загальні числа, список Django покаже сам
        return {k: counts[k] for k in keys}


def _prime_list(orders) -> None:
    """Сторінка списку замовлень: усе, що картки й колонки беруть про кожне замовлення, — кількома запитами на
    всю сторінку замість 20–30 на кожне (клієнт CRM і його RFM, відправлення, сума, країна, етикетки).
    Правила ті самі, що SalesOrder.crm_customer / customer_link_display / label_buttons_list."""
    from django.db.models import Q, prefetch_related_objects
    from crm.models import Customer
    from crm import utils as crm_utils

    orders = list(orders)
    if not orders:
        return
    prefetch_related_objects(orders, "shipments")

    # клієнт CRM: ключ → email (SalesOrder.crm_customer), для колонки «Клієнт» ще й назва компанії (iexact)
    keys = {o.customer_key for o in orders if o.customer_key}
    by_key = {c.external_key: c for c in Customer.objects.filter(external_key__in=keys)} if keys else {}
    emails = {o.email for o in orders if o.email and by_key.get(o.customer_key) is None}
    by_email = {}
    if emails:
        for c in Customer.objects.filter(email__in=emails):     # порядок моделі — як .first()
            by_email.setdefault(c.email, c)
    for o in orders:
        o._crm_cust = (by_key.get(o.customer_key) if o.customer_key else None) or (
            by_email.get(o.email) if o.email else None)
    names = {o.client for o in orders if o._crm_cust is None and o.client}
    by_name = {}
    if names:
        cond = Q()
        for n in names:
            cond |= Q(name__iexact=n)
        for c in Customer.objects.filter(cond):
            for n in names:
                if (c.name or "").casefold() == n.casefold():
                    by_name.setdefault(n.casefold(), c)
    for o in orders:
        o._crm_by_name = by_name.get(o.client.casefold()) if (o._crm_cust is None and o.client) else None

    # один об'єкт на клієнта — RFM / «замов.» рахуються груповими запитами на всіх (crm/utils.prefetch_stats)
    unique = {}
    for o in orders:
        for attr in ("_crm_cust", "_crm_by_name"):
            c = getattr(o, attr)
            if c is not None:
                setattr(o, attr, unique.setdefault(c.pk, c))
    if unique:
        try:
            crm_utils.prefetch_stats(unique.values())
        except Exception:   # noqa: BLE001 — без RFM (колонка покаже «RFM error», як раніше)
            pass

    # країна — формат коду з «Налаштувань системи» один раз (config/country_utils.display_country)
    from config.country_utils import get_country_format
    fmt = get_country_format()
    for o in orders:
        o._country_fmt = fmt

    # етикетки: файли .dymo — один перелік теки, вид шаблону — один запит на всі артикули сторінки
    from django.conf import settings
    from labels_app.views import label_kinds
    labels_dir = Path(getattr(settings, 'LABELS_DIR', Path(settings.BASE_DIR) / 'labels'))
    try:
        stems = [f.stem.upper() for f in labels_dir.glob('*.dymo')]
    except OSError:
        stems = []
    skus = {_label_sku(line) for o in orders for line in o.lines.all()} - {''}
    kinds = label_kinds(sorted(skus)) if skus else {}
    for o in orders:
        o._label_info = (labels_dir, stems, kinds)


def _label_sku(line) -> str:
    """Артикул етикетки позиції (той, що замовили: DigiKey Supplier SKU може відрізнятись від товару);
    Unicode-дефіси → ASCII."""
    sku = (line.sku_raw or '').strip() or (line.product.sku if line.product else '')
    return sku.strip().replace('–', '-').replace('—', '-').replace('‐', '-').replace('‑', '-')


def _has_label_file(stems, sku) -> bool:
    """Є файл етикетки артикула: «<артикул>.dymo» або «<артикул> …» / «<артикул>_…» (без регістру)."""
    sku_up = sku.upper()
    return any(s == sku_up or (s.startswith(sku_up) and len(s) > len(sku_up) and s[len(sku_up)] in (' ', '_'))
               for s in stems)


def _lines_total(obj):
    """Σ total_price позицій (колонка «Сума»): з уже завантажених позицій, без запиту на кожне замовлення."""
    cache = getattr(obj, "_prefetched_objects_cache", {})
    if "lines" in cache:
        vals = [l.total_price for l in cache["lines"] if l.total_price is not None]
        return sum(vals, Decimal("0")) if vals else None
    return obj.lines.aggregate(t=Sum("total_price"))["t"]


def _notify_blocked(ns, order, kind) -> str:
    """Чому «Налаштування сповіщень» не дозволяють лист клієнту цього виду ('' — дозволяють): «📧 Надіслати
    клієнту» (customer) — customer_notify_enabled; «📥 Підтвердження замовлення» (order_confirm) —
    order_confirm_notify_enabled і джерело замовлення в order_confirm_notify_sources (порожньо — усі); обидва — лише
    з увімкненим Email. Те саме правило — для кнопок у картці й для самих листів (GET-шаблон і POST-відправлення)."""
    if not ns.email_enabled:
        return "SMTP не налаштовано. Увімкніть Email у Налаштуваннях сповіщень."
    from dashboard.notify_routes import blocked, order_address
    rule = blocked(ns, order_address(order))
    if rule:
        return (f"Клієнт у списку «🚫 Не надсилати листи цим клієнтам» ({rule}) — Налаштування → Сповіщення → "
                "«🗺 Хто що отримує».")
    if kind == "customer":
        return "" if ns.customer_notify_enabled else "Лист клієнту про відправку вимкнено в Налаштуваннях сповіщень."
    if not ns.order_confirm_notify_enabled:
        return "Підтвердження замовлення вимкнено в Налаштуваннях сповіщень."
    sources = [s.strip() for s in (ns.order_confirm_notify_sources or "").split(",") if s.strip()]
    if sources and order.source not in sources:
        return f"Підтвердження замовлення для джерела «{order.source}» вимкнено в Налаштуваннях сповіщень."
    return ""


def _mail_from(ns, kind) -> dict:
    """«Від:» у вікні листа клієнту (kind ship | confirm): адреса, з якої лист піде зараз, і чому не з вибраної
    скриньки (dashboard/customer_mail.py)."""
    from dashboard import customer_mail
    s = customer_mail.sender(ns, kind)
    note = f"⚠ {s.problem} — лист піде з SMTP сповіщень" if s.problem else s.source
    return {'from': s.address, 'from_note': note}


def _mail_html(text) -> str:
    """HTML-версія листа клієнту з тексту форми: усе екранується, рядки — <br> (текст не стає розміткою листа)."""
    from django.template.defaultfilters import linebreaksbr
    return ('<html><body style="font-family:sans-serif;font-size:14px;line-height:1.7">'
            + linebreaksbr(escape(text)) + '</body></html>')


class StatusFilter(admin.SimpleListFilter):
    title = "Статус"
    parameter_name = "status"

    STATUS_ICONS = {
        "received":   "📥",
        "processing": "⚙️",
        "shipped":    "🚚",
        "delivered":  "✅",
        "cancelled":  "❌",
    }

    def lookups(self, request, model_admin):
        counts = _list_counts(request)["status"]
        return [
            (val, f"{self.STATUS_ICONS.get(val, '')} {label} {counts[val]}")
            for val, label in SalesOrder.STATUS_CHOICES
            if val in counts
        ]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(status=self.value())
        return queryset


class SourceFilter(admin.SimpleListFilter):
    title = "Джерело"
    parameter_name = "source"

    def lookups(self, request, model_admin):
        counts = _list_counts(request)["source"]
        # Pull friendly names from SalesSource
        names = dict(SalesSource.objects.values_list("slug", "name"))
        return [
            (slug, f"{names.get(slug, slug)} {n}")
            for slug, n in sorted(counts.items(), key=lambda x: -x[1])
        ]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(source=self.value())
        return queryset


class CountryFilter(admin.SimpleListFilter):
    title = "Країна"
    parameter_name = "addr_country"

    def lookups(self, request, model_admin):
        return [(cc, f"{cc} {n}") for cc, n in _list_counts(request)["country"]]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(addr_country=self.value())
        return queryset


class UnshippedFilter(admin.SimpleListFilter):
    title = "Відправка"
    parameter_name = "shipped"

    def lookups(self, request, model_admin):
        counts = _list_counts(request)
        waiting, shipped = counts["waiting"], counts["shipped"]
        return [
            ("no",  f"⏳ Чекає відправки {waiting}" if waiting else "⏳ Чекає відправки"),
            ("yes", f"✅ Відправлено {shipped}" if shipped else "✅ Відправлено"),
        ]

    def queryset(self, request, queryset):
        if self.value() == "no":
            return _waiting(queryset)
        if self.value() == "yes":
            return _shipped(queryset)
        return queryset


class OverdueFilter(admin.SimpleListFilter):
    title = "Прострочені"
    parameter_name = "overdue"

    def lookups(self, request, model_admin):
        n = _list_counts(request)["overdue"]
        label = f"🔴 Прострочений дедлайн {n}" if n else "🔴 Прострочений дедлайн"
        return [("1", label)]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return _overdue(queryset)
        return queryset


class ShippedThisMonthFilter(admin.SimpleListFilter):
    title = "Відправлено за місяць"
    parameter_name = "shipped_period"

    def lookups(self, request, model_admin):
        n = _list_counts(request)["month"]
        label = f"🚚 Цього місяця {n}" if n else "🚚 Цього місяця"
        return [("month", label)]

    def queryset(self, request, queryset):
        if self.value() == "month":
            return _shipped_this_month(queryset)
        return queryset


class DelayedShipmentFilter(admin.SimpleListFilter):
    title = "Затримка"
    parameter_name = "delayed"

    def lookups(self, request, model_admin):
        n = _list_counts(request)["delayed"]
        label = f"🚨 Затримка відправлення {n}" if n else "🚨 Затримка відправлення"
        return [("1", label)]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return _delayed(queryset)
        return queryset


class InTransitFilter(admin.SimpleListFilter):
    title = "В дорозі"
    parameter_name = "in_transit"

    def lookups(self, request, model_admin):
        n = _list_counts(request)["in_transit"]
        return [("1", f"🚚 В дорозі {n}" if n else "🚚 В дорозі")]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return _in_transit(queryset)
        return queryset


class FlaggedFilter(admin.SimpleListFilter):
    title = "Важливі"
    parameter_name = "flagged"

    def lookups(self, request, model_admin):
        n = _list_counts(request)["flagged"]
        return [("1", f"⭐ Важливі {n}" if n else "⭐ Важливі")]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return queryset.filter(is_flagged=True)
        return queryset


class ShopOrdersFilter(admin.SimpleListFilter):
    """Замовлення з інтернет-магазинів (джерело = код будь-якого магазину) — пункт меню «🧾 Замовлення з сайту»;
    код джерела магазину може змінитись (sevskiy_de), тож не одне зашите джерело."""
    title = "Інтернет-магазини"
    parameter_name = "from_shop"

    def lookups(self, request, model_admin):
        return [("1", "🛒 З інтернет-магазинів"), ("0", "Не з магазинів")]

    def queryset(self, request, queryset):
        if self.value() not in ("0", "1"):
            return queryset
        try:
            from shop.models import Shop
            slugs = list(Shop.objects.values_list("slug", flat=True))
        except Exception:  # noqa: BLE001 — без застосунку shop
            slugs = []
        return queryset.filter(source__in=slugs) if self.value() == "1" else queryset.exclude(source__in=slugs)


class PaymentStatusFilter(admin.SimpleListFilter):
    """Стан оплати: «Не оплачено» разом з «Очікує оплати» — що ще треба отримати."""
    title = "Оплата"
    parameter_name = "pay"

    def lookups(self, request, model_admin):
        return [("open", "💳 Не оплачено / очікує"), ("paid", "Оплачено"), ("failed", "Помилка оплати"),
                ("refunded", "Повернено"), ("none", "Без даних про оплату")]

    def queryset(self, request, queryset):
        v = self.value()
        if v == "open":
            return queryset.filter(payment_status__in=("unpaid", "pending"))
        if v == "none":
            return queryset.filter(payment_status="")
        if v in ("paid", "failed", "refunded"):
            return queryset.filter(payment_status=v)
        return queryset


def export_sales_excel(modeladmin, request, queryset):
    try:
        from exports import export_sales
        return export_sales(queryset)
    except Exception as e:
        from django.contrib import messages
        messages.error(request, f"Помилка: {e}")
export_sales_excel.short_description = "📥 Експортувати в Excel"
export_sales_excel.allowed_permissions = ("export",)     # SalesOrderAdmin.has_export_permission


class SalesOrderDocumentsForm(forms.ModelForm):
    """Форма з полями для завантаження документів"""
    
    # Видаліть upload_documents взагалі - будемо обробляти через request.FILES
    
    local_base_path = forms.CharField(
        required=False,
        max_length=500,
        widget=forms.HiddenInput(),
    )
    
    class Meta:
        model = SalesOrder
        fields = '__all__'

@admin.action(description="📝 Створити Angebot із запиту пропозиції", permissions=["offer"])
def create_offer_from_quote(modeladmin, request, queryset):
    """Запит пропозиції з магазину (QUOTE) → Angebot з поточними цінами Minerva (offers/services.py)."""
    from django.contrib import messages
    from django.urls import reverse
    from offers.services import create_from_quote
    quotes = list(queryset.filter(document_type="QUOTE"))
    if not quotes:
        modeladmin.message_user(request, "Виберіть запити пропозиції (тип документа «Запит пропозиції»).",
                                messages.WARNING)
        return None
    made = [create_from_quote(q, request.user) for q in quotes]
    modeladmin.message_user(request, "Створено Angebote: " + ", ".join(o.number for o in made))
    if len(made) == 1:
        return redirect(reverse("admin:offers_offer_change", args=[made[0].pk]))
    return None


@admin.action(description="🤖 Завдання агенту для вибраних…", permissions=["agent"])
def agent_task_for_orders(modeladmin, request, queryset):
    """Сторінка нового завдання агенту (agent/admin.py) з номерами цих замовлень у тексті."""
    from django.urls import reverse
    url = reverse("admin:agent_agenttask_add")
    return redirect(f"{url}?orders=" + ",".join(str(pk) for pk in queryset.values_list("pk", flat=True)[:200]))


@admin.register(SalesOrder)
class SalesOrderAdmin(ProjectsBlockMixin, AuditableMixin, admin.ModelAdmin):
    projects_block_kind = "order"              # «📁 Проєкти»: проєкт і крок плану (projects/panels.py)
    projects_block_after = "📦 Замовлення"
    form = SalesOrderDocumentsForm
    # ── Прибрано: phone, tracking_number, customer_link (без лінку) ───────────
    list_display = (
        "flag_col", "note_col",
        "order_number", "source_badge", "status_badge", "order_date_fmt", 'deadline_display',
        "customer_link_display", "country_display",
        "shipped_badge",
        "items_count", "items_summary", "bom_status_summary", "order_total",
        "stock_warning",
        "label_buttons_list",
        # "customer_link",  # disabled - no FK
    )
    search_fields = ("order_number", "tracking_number", "client", "email", "phone",
                     "addr_city", "addr_street", "customer_ref")
    list_filter   = (StatusFilter, SourceFilter, ShopOrdersFilter, PaymentStatusFilter, "payment_method", CountryFilter,
                     UnshippedFilter, OverdueFilter, ShippedThisMonthFilter, DelayedShipmentFilter, InTransitFilter,
                     FlaggedFilter)
    ordering       = ("-order_date",)

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        from .models import SalesSource

        # Лічильники кнопок угорі — ті самі, що в бічних фільтрах (_list_counts: один раз на запит)
        counts = _list_counts(request)
        extra_context['sv_status_counts'] = counts['status']
        # джерела з довідника + джерела замовлень, яких у довіднику немає (інакше фільтр без кнопки)
        names = dict(SalesSource.objects.values_list('slug', 'name'))
        extra_context['sv_sources'] = sorted(
            ({'slug': slug, 'name': names.get(slug) or slug, 'count': counts['source'].get(slug, 0)}
             for slug in set(names) | {s for s in counts['source'] if s}),
            key=lambda s: (s['name'] or '').lower())
        extra_context['sv_count_delayed'] = counts['delayed']
        extra_context['sv_count_overdue'] = counts['overdue']
        extra_context['sv_count_flagged'] = counts['flagged']
        extra_context['sv_count_in_transit'] = counts['in_transit']
        # ⭐ і 📝 у рядку / картці — лише з правом змінювати (сервер усе одно відмовить 403); flag_col читає з self
        self._list_can_change = extra_context['sv_can_change'] = self.has_change_permission(request)
        _ss = SalesSettings.get()
        extra_context['sv_show_img_tooltip'] = _ss.show_product_image_tooltip
        extra_context['sv_show_pdf_preview'] = _ss.show_pdf_preview
        extra_context['sv_datasheet_prio']   = _ss.datasheet_priority
        extra_context['sv_image_prio']       = _ss.image_priority
        extra_context['sv_label_open_mode']  = _ss.label_open_mode
        extra_context['sv_dymo_open_mode']   = _ss.dymo_open_mode
        extra_context['sv_dymo_label_source'] = _ss.dymo_label_source
        extra_context['sv_dymo_print_preview'] = _ss.dymo_print_preview
        # Картки малюються, лише коли людина дивиться картки (cookie sv_view, ставить svSetView у шаблоні; без неї —
        # обидва вигляди, як раніше): 100 карток — половина часу сторінки й 1,2 МБ HTML
        extra_context['sv_render_cards'] = request.COOKIES.get('sv_view') != 'table'

        response = super().changelist_view(request, extra_context=extra_context)

        # Що діє зараз: смуга «Діє:» з ✕ на кожному фільтрі й «✕ Скинути фільтри»; підсвітка кнопок угорі — з адреси
        # на сервері; числа на кнопках — скільки покаже кнопка з іншими увімкненими фільтрами
        if hasattr(response, 'context_data') and response.context_data.get('cl') is not None:
            cl = response.context_data['cl']
            ctx = response.context_data
            try:
                active = _active_filters(cl)
                top = _top_counts(cl, request, active)
                ctx['sv_active'] = active
                ctx['sv_on'] = {k: cl.params.get(k, '') for k in
                                ('status', 'source', 'in_transit', 'delayed', 'overdue', 'flagged')}
                ctx['sv_status_counts'] = top['status']
                ctx['sv_sources'] = [dict(s, count=top['source'].get(s['slug'], 0)) for s in ctx['sv_sources']]
                for key in ('delayed', 'overdue', 'flagged', 'in_transit'):
                    ctx[f'sv_count_{key}'] = top[key]
            except Exception:   # noqa: BLE001 — без смуги «Діє:», список працює
                ctx['sv_active'] = {'chips': [], 'reset': ''}

        # Batch-fetch stock for every product on current page — 2 queries total
        if hasattr(response, 'context_data'):
            cl = response.context_data.get('cl')
            if cl and cl.result_list:
                import json as _json
                from .models import SalesOrderLine
                from django.db.models import Sum
                try:
                    from inventory.services import stock as stock_service
                    order_pks = [o.pk for o in cl.result_list]
                    line_objs = list(stock_service.annotate_line_held(
                        SalesOrderLine.objects.filter(order_id__in=order_pks, product_id__isnull=False)
                        .select_related('order', 'product')).order_by('pk'))
                    line_data = [{'order_id': l.order_id, 'product_id': l.product_id, 'qty': l.qty}
                                 for l in line_objs]
                    product_ids = list({lp['product_id'] for lp in line_data})
                    # «Склад зараз» = доступно (на складі − резерв) + те, що вже взяло це замовлення:
                    # списане чи заброньоване під нього не рахується як нестача; товару на всі незакриті
                    # замовлення не вистачає — скільки лишилось для нього за чергою (stock.lines_cover —
                    # так само, як картка замовлення)
                    ships_late = stock_service._ships_late()     # налаштування складу — раз на сторінку
                    cover = stock_service.lines_cover(line_objs, ships_late)
                    order_stock = {}
                    line_rows = []
                    for l in line_objs:
                        c = cover[l.pk]
                        sent = c['sent']                        # відправлено посилками — уже пішло
                        row = {
                            'pid':   l.product_id,
                            'need':  max(0, int((l.qty or 0) - sent)),
                            'sent':  int(sent),
                            'stock': max(0, int(c['free'])),
                        }
                        q = c.get('queue')
                        if q:
                            # 🔢 черга: на всі незакриті замовлення товару не вистачає
                            row['q'] = {'r': q['rank'], 'n': q['of'], 'pin': q['pinned'], 'pool': int(q['pool']),
                                        'total': int(q['total']), 'short': int(q['short']), 'wait': int(q['wait'])}
                            if q.get('can') is not None:
                                # 🏭 збирається заздалегідь: готові для позиції · зібрати · очікується · можна
                                row['q'].update({'give': _qty(q['give']), 'build': _qty(q['build']),
                                                 'inc': _qty(q['inc']), 'can': _qty(q['can']), 'pid': q['pid']})
                        if c.get('bom'):
                            # 🔧 виробу бракує компонента BOM за чергою на компонент (кабель для антени)
                            row['bom'] = [{'sku': b['sku'], 'short': _qty(b['short']), 'r': b['rank'], 'n': b['of'],
                                           'wait': _qty(b['wait'])} for b in c['bom']]
                        line_rows.append(row)
                        order_stock.setdefault(str(l.order_id), []).append(row)
                    response.context_data['sv_order_stock_json'] = _json.dumps(order_stock)
                    self._stock_cache = order_stock  # per-request cache for stock_warning()

                    # 📥 Чекаємо поставку: позиції, яким бракує товару (ще потрібно > вільно), а він уже замовлений у
                    # постачальника (закупівлі ordered / partial — stock.incoming_info): біля позиції «+300 PO-10»,
                    # угорі картки — що саме чекаємо і коли; поставка пізніше за дедлайн — червоним
                    from datetime import date as _date
                    incoming = stock_service.incoming_info(product_ids)
                    deadline_map = {
                        o.pk: o.shipping_deadline
                        for o in cl.result_list
                        if o.shipping_deadline and o.status in ('received', 'processing')
                    }
                    sku_by_line = {l.pk: (l.sku_raw or (l.product.sku if l.product_id else '') or '?')
                                   for l in line_objs}
                    order_po: dict = {}
                    for l, row in zip(line_objs, line_rows):
                        inc = incoming.get(l.product_id)
                        if not inc or row['need'] <= row['stock']:
                            continue
                        row['inc'] = int(inc['qty'])
                        row['inc_po'] = ', '.join(inc['codes'])
                        row['inc_date'] = inc['date'].strftime('%d.%m.%Y') if inc['date'] else ''
                        d = order_po.setdefault(str(l.order_id), {'has_po': True, 'items': [], 'expected_date': None,
                                                                   'no_date': False, 'is_late': False})
                        d['items'].append(f"{sku_by_line[l.pk]} +{int(inc['qty'])} ({', '.join(inc['codes'])})")
                        if inc['date'] is None:
                            d['no_date'] = True
                        elif d['expected_date'] is None or inc['date'] > d['expected_date']:
                            d['expected_date'] = inc['date']
                    for oid_str, d in order_po.items():
                        deadline = deadline_map.get(int(oid_str))
                        ed = d['expected_date']
                        d['is_late'] = bool(ed and deadline and ed > deadline)
                        d['expected_date'] = ed.strftime('%d.%m.%Y') if ed else ''
                        d['items'] = '; '.join(d['items'])
                    response.context_data['sv_order_stock_json'] = _json.dumps(order_stock)
                    response.context_data['sv_order_po_json'] = _json.dumps(order_po)
                except Exception:
                    response.context_data['sv_order_stock_json'] = '{}'
                    response.context_data['sv_order_po_json'] = '{}'

        return response
    date_hierarchy = "order_date"
    actions        = [
        export_sales_excel,
        create_offer_from_quote,
        agent_task_for_orders,
        # Статус
        "action_set_status_received",
        "action_set_status_processing",
        "action_set_status_shipped",
        "action_set_status_cancelled",
        # Валюта продажу
        "action_set_currency_usd",
        "action_set_currency_eur",
        "action_set_currency_gbp",
        "action_set_currency_custom",
        # Валюта доставки
        "action_set_shipping_currency_usd",
        "action_set_shipping_currency_eur",
        "action_set_shipping_currency_gbp",
        # Тип документа
        "action_set_doctype_sale",
        "action_set_doctype_sample",
        "action_set_doctype_transfer",
        "action_set_doctype_warranty",
        "action_set_doctype_other",
        # Впливає на склад
        "action_set_affects_stock_yes",
        "action_set_affects_stock_no",
        # Джерело (проміжна форма)
        "action_change_source",
    ]
    preserve_filters = True
    inlines        = [i for i in [SalesOrderLineInline, OrderPackagingInline] if i is not None]

    # ── Права дій списку: Django не показує й не виконує дію, якщо has_<право>_permission → False ──
    # (дії статусу, валюти, типу, складу й джерела — allowed_permissions = ("change",) біля кожної)

    def has_export_permission(self, request):
        """«📥 Експортувати в Excel» — «Може експортувати» і операція «Експорт» продажів (ролі Minerva)."""
        from core.utils import user_can, user_has_operation
        return user_can(request.user, "export") and user_has_operation(request.user, "sales", "export")

    def has_offer_permission(self, request):
        """«📝 Створити Angebot із запиту пропозиції» — право створювати Angebote."""
        return request.user.has_perm("offers.add_offer")

    def has_agent_permission(self, request):
        """«🤖 Завдання агенту для вибраних…» — право давати завдання агенту."""
        return request.user.has_perm("agent.add_agenttask")

    # ── Actions: Статус ───────────────────────────────────────────────────────

    def _set_status(self, request, queryset, status):
        """Масова зміна статусу — кожне замовлення зберігається окремо, тож склад реагує так само, як у
        картці (inventory/services/stock.py: скасування повертає товар, «Відправлено» списує…)."""
        n = 0
        pks = list(queryset.values_list("pk", flat=True))
        with transaction.atomic():
            for order in SalesOrder.objects.filter(pk__in=pks).order_by("pk"):
                if order.status != status:
                    order.status = status
                    order._skip_status_notification = True   # як і раніше: масова зміна — без сповіщень про статус
                    order.save(update_fields=["status"])
                    n += 1
        return n

    def action_set_status_received(self, request, queryset):
        n = self._set_status(request, queryset, "received")
        self.message_user(request, f"📥 Статус «Отримано» встановлено для {n} замовлень.")
    action_set_status_received.short_description = "📥 Статус → Отримано"
    action_set_status_received.allowed_permissions = ("change",)

    def action_set_status_processing(self, request, queryset):
        n = self._set_status(request, queryset, "processing")
        self.message_user(request, f"⚙️ Статус «В обробці» встановлено для {n} замовлень.")
    action_set_status_processing.short_description = "⚙️ Статус → В обробці"
    action_set_status_processing.allowed_permissions = ("change",)

    def action_set_status_shipped(self, request, queryset):
        n = self._set_status(request, queryset, "shipped")
        self.message_user(request, f"🚀 Статус «Відправлено» встановлено для {n} замовлень.")
    action_set_status_shipped.short_description = "🚀 Статус → Відправлено"
    action_set_status_shipped.allowed_permissions = ("change",)

    def action_set_status_cancelled(self, request, queryset):
        n = self._set_status(request, queryset, "cancelled")
        self.message_user(request, f"❌ Статус «Скасовано» встановлено для {n} замовлень — "
                                   f"їхній товар повернуто на склад.")
    action_set_status_cancelled.short_description = "❌ Статус → Скасовано"
    action_set_status_cancelled.allowed_permissions = ("change",)

    # ── Actions: Валюта продажу ───────────────────────────────────────────────

    def _apply_currency(self, request, queryset, code: str):
        """Оновлює валюту замовлення і всіх рядків.
        SalesOrder.shipping_currency (вартість доставки) НЕ змінюється."""
        from .models import SalesOrderLine
        n = queryset.update(currency=code)
        SalesOrderLine.objects.filter(order__in=queryset).update(currency=code)
        self.message_user(request, f"💱 Валюта → {code} встановлено для {n} замовлень і їх рядків.")

    def action_set_currency_usd(self, request, queryset):
        self._apply_currency(request, queryset, "USD")
    action_set_currency_usd.short_description = "💵 Валюта → USD"
    action_set_currency_usd.allowed_permissions = ("change",)

    def action_set_currency_eur(self, request, queryset):
        self._apply_currency(request, queryset, "EUR")
    action_set_currency_eur.short_description = "💶 Валюта → EUR"
    action_set_currency_eur.allowed_permissions = ("change",)

    def action_set_currency_gbp(self, request, queryset):
        self._apply_currency(request, queryset, "GBP")
    action_set_currency_gbp.short_description = "💷 Валюта → GBP"
    action_set_currency_gbp.allowed_permissions = ("change",)

    def action_set_currency_custom(self, request, queryset):
        """Встановлює довільну валюту (NZD, AUD, CAD тощо) через проміжну форму."""
        from django.contrib.admin import helpers

        if "apply" in request.POST:
            code = request.POST.get("currency_code", "").strip().upper()
            if code:
                self._apply_currency(request, queryset, code)
            return None

        return render(
            request,
            "admin/sales/action_set_currency.html",
            {
                "queryset": queryset,
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                **self.admin_site.each_context(request),
            },
        )
    action_set_currency_custom.short_description = "💱 Валюта → інша (NZD, AUD, CAD…)"
    action_set_currency_custom.allowed_permissions = ("change",)

    # ── Actions: Валюта доставки ──────────────────────────────────────────────

    def action_set_shipping_currency_usd(self, request, queryset):
        n = queryset.update(shipping_currency="USD")
        self.message_user(request, f"💵 Валюта доставки → USD для {n} замовлень.")
    action_set_shipping_currency_usd.short_description = "💵 Валюта доставки → USD"
    action_set_shipping_currency_usd.allowed_permissions = ("change",)

    def action_set_shipping_currency_eur(self, request, queryset):
        n = queryset.update(shipping_currency="EUR")
        self.message_user(request, f"💶 Валюта доставки → EUR для {n} замовлень.")
    action_set_shipping_currency_eur.short_description = "💶 Валюта доставки → EUR"
    action_set_shipping_currency_eur.allowed_permissions = ("change",)

    def action_set_shipping_currency_gbp(self, request, queryset):
        n = queryset.update(shipping_currency="GBP")
        self.message_user(request, f"💷 Валюта доставки → GBP для {n} замовлень.")
    action_set_shipping_currency_gbp.short_description = "💷 Валюта доставки → GBP"
    action_set_shipping_currency_gbp.allowed_permissions = ("change",)

    # ── Actions: Тип документа ────────────────────────────────────────────────

    def action_set_doctype_sale(self, request, queryset):
        n = queryset.update(document_type="SALE")
        self.message_user(request, f"📄 Тип → Sale для {n} замовлень.")
    action_set_doctype_sale.short_description = "📄 Тип документа → Sale"
    action_set_doctype_sale.allowed_permissions = ("change",)

    def action_set_doctype_sample(self, request, queryset):
        n = queryset.update(document_type="SAMPLE")
        self.message_user(request, f"🧪 Тип → Sample для {n} замовлень.")
    action_set_doctype_sample.short_description = "🧪 Тип документа → Sample"
    action_set_doctype_sample.allowed_permissions = ("change",)

    def action_set_doctype_transfer(self, request, queryset):
        n = queryset.update(document_type="TRANSFER")
        self.message_user(request, f"↔️ Тип → Transfer для {n} замовлень.")
    action_set_doctype_transfer.short_description = "↔️ Тип документа → Transfer"
    action_set_doctype_transfer.allowed_permissions = ("change",)

    def action_set_doctype_warranty(self, request, queryset):
        n = queryset.update(document_type="WARRANTY")
        self.message_user(request, f"🛡️ Тип → Warranty для {n} замовлень.")
    action_set_doctype_warranty.short_description = "🛡️ Тип документа → Warranty"
    action_set_doctype_warranty.allowed_permissions = ("change",)

    def action_set_doctype_other(self, request, queryset):
        n = queryset.update(document_type="OTHER")
        self.message_user(request, f"📎 Тип → Other для {n} замовлень.")
    action_set_doctype_other.short_description = "📎 Тип документа → Other"
    action_set_doctype_other.allowed_permissions = ("change",)

    # ── Actions: Впливає на склад ─────────────────────────────────────────────

    def _set_affects_stock(self, queryset, value):
        """По одному (save(update_fields)), як масові дії статусу: склад реагує в сигналі — вимкнули «Впливає на
        склад» → резерви знімаються, увімкнули → бронь / списання за статусом (inventory/services/stock)."""
        n = 0
        with transaction.atomic():
            for order in queryset.exclude(affects_stock=value).order_by("pk"):
                order.affects_stock = value
                order.save(update_fields=["affects_stock"])
                n += 1
        return n

    def action_set_affects_stock_yes(self, request, queryset):
        n = self._set_affects_stock(queryset, True)
        self.message_user(request, f"✅ «Впливає на склад» увімкнено для {n} замовлень.")
    action_set_affects_stock_yes.short_description = "✅ Склад → Впливає"
    action_set_affects_stock_yes.allowed_permissions = ("change",)

    def action_set_affects_stock_no(self, request, queryset):
        n = self._set_affects_stock(queryset, False)
        self.message_user(request, f"⬜ «Впливає на склад» вимкнено для {n} замовлень.")
    action_set_affects_stock_no.short_description = "⬜ Склад → Не впливає"
    action_set_affects_stock_no.allowed_permissions = ("change",)

    # ── Action: Змінити джерело (проміжна форма) ──────────────────────────────

    def action_change_source(self, request, queryset):
        from .models import SalesSource
        from django.contrib.admin import helpers

        if "apply" in request.POST:
            slug = request.POST.get("source_slug", "").strip()
            if slug:
                # по одному: рухи складу замовлення переходять на новий ключ (stock.rekey_order у сигналі)
                n, busy = 0, []
                pks = list(queryset.values_list("pk", flat=True))
                with transaction.atomic():
                    for order in SalesOrder.objects.filter(pk__in=pks).order_by("pk"):
                        if order.source == slug:
                            continue
                        if SalesOrder.objects.filter(source=slug, order_number=order.order_number).exists():
                            busy.append(order.order_number)
                            continue
                        order.source = slug
                        order.save(update_fields=["source"])
                        n += 1
                self.message_user(request, f"📦 Джерело «{slug}» встановлено для {n} замовлень.")
                if busy:
                    from django.contrib import messages as _msg
                    self.message_user(request, f"⚠️ У джерелі «{slug}» вже є замовлення з номерами: "
                                               f"{', '.join(busy[:20])} — їх не перенесено.", _msg.WARNING)
            return None

        sources = SalesSource.objects.all()
        return render(
            request,
            "admin/sales/action_change_source.html",
            {
                "queryset": queryset,
                "sources": sources,
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
                **self.admin_site.each_context(request),
            },
        )
    action_change_source.short_description = "📦 Змінити джерело..."
    action_change_source.allowed_permissions = ("change",)

    fieldsets = (
        ("📦 Замовлення", {
            "fields": ("source", "status", "status_source", "document_type", "affects_stock",
                       "order_number", "customer_ref", "order_date", "is_flagged", "internal_note",
                       ("payment_method", "payment_status", "payment_reference"))
        }),
        ("👤 Клієнт (білінг)", {
            "fields": ("crm_link", "payment_invoice_panel", "client", "contact_name", "email", "phone", "buyer_vat_id"),
            "description": "Дані особи, яка зробила замовлення (білінговий контакт).",
        }),
        ("🚚 Доставка", {
            "fields": (
                # ── Отримувач (формат як на етикетці) ────────────────────────
                "ship_company",
                "ship_name",
                ("addr_street",),
                ("addr_city", "addr_zip"),
                ("addr_state", "addr_country"),
                ("ship_phone", "ship_email"),
                # ── Логістика ─────────────────────────────────────────────────
                "shipping_deadline", "shipped_at", "delivered_at",
                "shipping_courier", "tracking_number", "parcel_tracking", "lieferschein_nr",
                ("shipping_cost", "shipping_currency"),
            ),
            "description": (
                "Отримувач посилки (може відрізнятись від білінгового клієнта). "
                "Якщо поля порожні — при створенні відправлення беруться з розділу «Клієнт (білінг)»."
            ),
        }),
        ("📋 Legacy адреса (raw)", {
            "fields": ("shipping_region", "shipping_address"),
            "classes": ("collapse",),
            "description": "Оригінальний текстовий формат адреси — збережено для сумісності з імпортом",
        }),
        
        ("📦 Залишки на складі & БОМ", {
            "fields": ("stock_summary", "bom_assembly_status")
        }),
        ("🏷️ Етикетки DYMO", {
            "fields": ("label_buttons_detail",),
            "description": "Клік на 🖨️ — як у «Продажі → Налаштування → 🏷️ Етикетки DYMO»: завантажити .dymo "
                           "або одразу надрукувати через службу DYMO Connect; правий клік — інші варіанти",
        }),
        
        ("📦 Пакування", {
            "fields": ("packaging_panel",),
            "description": "Рекомендована упаковка на основі товарів замовлення. Фактичну упаковку зафіксуй нижче (inline).",
        }),
        ("📄 Автоматичні документи", {
            "fields": ("doc_buttons",),
            "description": "PDF генерується на льоту з даних замовлення",
        }),
        ("📄 Word шаблони", {
            "fields": ("doc_templates_panel",),
            "description": "Генерація документів з Word (.docx) шаблонів — зберігається на сервер та локально",
        }),
        ("📄 Документи замовлення", {
            "fields": ("documents_list", "upload_widget"),
            "description": "Завантаження документів: етикетки, декларації, чеки тощо. Автоматичне збереження на сервер та локально.",
        }),
        ("🔁 Сайт магазину — документи, оплата, перевірка", {
            "fields": ("shop_bridge_panel",),
            "description": "Що бачить сайт магазину про це замовлення: хто відповідає за документи, яку версію "
                           "документа бачить покупець, оплата й відправка — і що перевірити людині.",
        }),
    )

    readonly_fields = ['stock_summary', 'label_buttons_detail',
                       'documents_list', 'upload_widget', 'doc_buttons', 'doc_templates_panel',
                       'packaging_panel', 'status_source', 'crm_link', 'bom_assembly_status',
                       'documents_view', 'doc_buttons_view', 'parcel_tracking', 'payment_invoice_panel',
                       'stock_summary_view', 'shop_bridge_panel', 'shop_bridge_view']

    # Хто замовлення лише переглядає — документи без «🗑️», «📤 Завантажити» й «💾», склад без «📌» (ті самі дії
    # сервер і так відхиляє: _list_edit_refused)
    _VIEW_ONLY_FIELDS = {'documents_list': 'documents_view', 'doc_buttons': 'doc_buttons_view', 'upload_widget': None,
                         'stock_summary': 'stock_summary_view', 'shop_bridge_panel': 'shop_bridge_view'}

    @admin.display(description="")
    def shop_bridge_panel(self, obj):
        from shop.admin_bridge import order_panel
        return order_panel(obj, editable=True)

    @admin.display(description="")
    def shop_bridge_view(self, obj):
        from shop.admin_bridge import order_panel
        return order_panel(obj, editable=False)

    def shop_bridge_action_view(self, request, pk):
        """POST JSON — дії панелі «🔁 Сайт магазину» (shop/admin_bridge.order_action); право змінювати замовлення."""
        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        from shop.admin_bridge import order_action
        return order_action(request, order)

    @staticmethod
    def _parcel_shipments(obj):
        """Живі відправлення замовлення (без скасованих), від першого — для «📦 Посилки» біля трек-номера."""
        if not obj or not obj.pk:
            return []
        from shipping.models import Shipment
        if not hasattr(obj, "_parcel_cache"):
            obj._parcel_cache = list(
                obj.shipments.exclude(status=Shipment.Status.CANCELLED).exclude(direction="in")
                .select_related("carrier").prefetch_related("packages", "lines").order_by("pk"))
        return obj._parcel_cache

    @staticmethod
    def _parcel_boxes(s):
        """Коробки посилки текстом: «30×20×15 см, 1.2 кг ×2» (без коробок — розміри й вага відправлення)."""
        def num(v):
            return f"{v:f}".rstrip("0").rstrip(".") if v is not None else "?"
        boxes = list(s.packages.all())
        if boxes:
            return "; ".join(
                f"{num(b.length_cm)}×{num(b.width_cm)}×{num(b.height_cm)} см, {num(b.weight_kg)} кг"
                + (f" ×{b.quantity}" if (b.quantity or 1) > 1 else "") for b in boxes)
        if s.weight_kg:
            dims = (f"{num(s.length_cm)}×{num(s.width_cm)}×{num(s.height_cm)} см, "
                    if s.length_cm and s.width_cm and s.height_cm else "")
            return f"{dims}{num(s.weight_kg)} кг"
        return ""

    @admin.display(description="📦 Посилки")
    def parcel_tracking(self, obj):
        """Кожна посилка окремо, коли замовлення пішло кількома відправленнями (поля замовлення — лише одне):
        трек-номер, перевізник і послуга, статус, коли оформлено, що в ній, коробки, вартість; разом — сума."""
        from decimal import Decimal
        from django.utils import timezone
        from shipping.services import parcels as _parcels

        items = self._parcel_shipments(obj)
        if not self._parcels_to_show(obj):
            return "—"
        lines = _parcels.order_lines(obj)
        by_pk = {line.pk: line for line in lines}
        seen, rows, totals = {}, [], {}
        cell = 'style="padding:4px 8px;border-bottom:1px solid var(--hairline-color,#2c3a47);vertical-align:top"'
        for n, s in enumerate(items, 1):
            tn = (s.tracking_number or "").strip()
            same = seen.get(tn.upper()) if tn else None
            if tn:
                seen.setdefault(tn.upper(), n)
            warn = format_html(
                '<div style="color:var(--warn,#ef6c00)" title="{}">⚠️ той самий номер, що посилка {} · '
                '<a href="{}">🔧 автоперевірка</a> · <a href="{}">✏️ вручну</a></div>',
                "Номер іншої посилки. Справжній — на етикетці цієї посилки: «🔧 автоперевірка» знайде його сама "
                "(з підтвердженням), «✏️ вручну» — вписати на сторінці посилки", same,
                reverse("admin:shipping_shipment_repair_tracking") + f"?order={obj.pk}",
                reverse("admin:shipping_shipment_detail", args=[s.pk]) + "?fix=1#fix-tracking") if same else ""
            boxes_tn = [t for t in (s.package_tracking or []) if t]
            if len(boxes_tn) > 1:
                warn = format_html('{}<div style="font-size:11.5px">{}</div>', warn, mark_safe("".join(
                    str(format_html('<div>📦 {}/{} · <span translate="no">{}</span></div>', i, len(boxes_tn), t))
                    for i, t in enumerate(boxes_tn, 1))))
            inside = "; ".join(
                f"{_parcels.line_sku(by_pk[pk])} × {_parcels.qty_text(q)}"
                for pk, q in _parcels.contents(s, lines).items() if q and pk in by_pk)
            if s.carrier_price:
                cur = (s.carrier_currency or "EUR").upper()
                totals[cur] = totals.get(cur, Decimal("0")) + s.carrier_price
                price = f"{s.carrier_price:.2f} {cur}".replace(".", ",")
            else:
                price = "—"
            when = s.submitted_at or s.created_at
            rows.append(format_html(
                '<tr><td {c}><b>{}/{}</b></td>'
                '<td {c}><a href="{}"><b translate="no">{}</b></a>{}</td>'
                '<td {c}><span translate="no">{}</span></td>'
                '<td {c}>{}</td><td {c}>{}</td>'
                '<td {c}><span translate="no">{}</span></td>'
                '<td {c}>{}</td><td {c}><span style="white-space:nowrap">{}</span></td></tr>',
                n, len(items), reverse("admin:shipping_shipment_detail", args=[s.pk]),
                tn or "без трек-номера", warn,
                " · ".join(x for x in (str(s.carrier) if s.carrier_id else "", s.carrier_service or "") if x) or "—",
                s.get_status_display(), timezone.localtime(when).strftime("%d.%m.%Y") if when else "—",
                inside or "—", self._parcel_boxes(s) or "—", price, c=mark_safe(cell)))
        head = "".join(f'<th {cell}>{h}</th>' for h in (
            "№", "Трек-номер", "Перевізник", "Статус", "Оформлено", "Що в посилці", "Коробки", "Вартість"))
        total = ""
        if totals:
            total_text = " + ".join(f"{v:.2f} {k}".replace(".", ",") for k, v in totals.items())
            fill = ""
            if len(totals) == 1:
                (cur, value), = totals.items()
                if (obj.shipping_cost or 0) != value:
                    fill = format_html(
                        ' <button type="button" class="button" style="padding:2px 8px" '
                        'onclick="var c=document.getElementById(\'id_shipping_cost\'),'
                        'k=document.getElementById(\'id_shipping_currency\');'
                        'if(c){{c.value=\'{}\';c.dispatchEvent(new Event(\'change\'))}}'
                        'if(k&&k.value!==undefined){{k.value=\'{}\'}}"'
                        ' title="{}">↧ Вписати у «Вартість доставки»</button>',
                        f"{value:.2f}", cur,
                        "Підставити суму всіх посилок у поле замовлення (збережеться після «Зберегти»)")
            total = format_html('<div style="margin-top:6px">Разом за посилки: <b>{}</b>{}</div>', total_text, fill)
        return format_html(
            '<div style="overflow-x:auto"><table style="border-collapse:collapse;font-size:12.5px;min-width:640px">'
            '<thead><tr>{}</tr></thead><tbody>{}</tbody></table></div>{}',
            mark_safe(head), mark_safe("".join(str(r) for r in rows)), total)

    def _parcels_to_show(self, obj) -> bool:
        """«📦 Посилки» потрібні: дві й більше посилки або одна з кількома коробками (свої трек-номери)."""
        items = self._parcel_shipments(obj)
        return len(items) > 1 or any(len([t for t in (s.package_tracking or []) if t]) > 1 for s in items)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        from shop.bridge import info_of
        if obj is None or info_of(obj) is None:    # «🔁 Сайт магазину» — лише замовлення з сайту магазину
            fieldsets = [(name, options) for name, options in fieldsets
                         if "shop_bridge_panel" not in options.get("fields", ())]
        if not self._parcels_to_show(obj):
            fieldsets = [(name, {**options, "fields": tuple(f for f in options.get("fields", ())
                                                            if f != "parcel_tracking")})
                         for name, options in fieldsets]
        if obj is None or self.has_change_permission(request, obj):
            return fieldsets
        swap = self._VIEW_ONLY_FIELDS
        return [
            (name, {**options, "fields": tuple(swap.get(f, f) for f in options.get("fields", ())
                                               if not (isinstance(f, str) and f in swap and swap[f] is None))})
            for name, options in fieldsets
        ]

    def _docs_panel_html(self, obj, editable=True):
        """Inner HTML for the documents panel (used by documents_list and doc_list_view).
        editable=False — без «🗑️» (хто замовлення лише переглядає)."""
        from django.conf import settings
        from urllib.parse import quote
        source = obj.source or 'manual'
        media_path = settings.MEDIA_ROOT / 'orders' / source / obj.order_number

        if not media_path.exists():
            return '<em style="color:var(--text-dim,#607d8b)">Документів немає</em>'

        files = list(media_path.glob('*'))
        if not files:
            return '<em style="color:var(--text-dim,#607d8b)">Документів немає</em>'

        delete_url = f'/admin/sales/salesorder/{obj.pk}/doc/delete/'
        rows = ''
        for file in sorted(files):
            size_kb = file.stat().st_size / 1024
            # URL-encode filename to handle special chars like # which break URLs
            safe_name = quote(file.name, safe='')
            url = f'{settings.MEDIA_URL}orders/{source}/{obj.order_number}/{safe_name}'
            name, href = escape(file.name), escape(url)          # назву файлу дав той, хто його завантажив
            is_pdf = file.suffix.lower() == '.pdf'
            pdf_attrs = (
                f' data-doc-pdf="{href}" data-doc-name="{name}"'
                f' style="color:var(--text,#c9d8e4);text-decoration:none;cursor:pointer"'
            ) if is_pdf else ' style="color:var(--text,#c9d8e4);text-decoration:none"'
            rows += (
                f'<tr style="border-bottom:1px solid var(--border-strong,#2a3f52)">'
                f'<td style="padding:8px 4px 8px 0">'
                f'<a href="{href}" target="_blank" title="Переглянути у браузері"'
                f'{pdf_attrs}>'
                f'📄 {name}</a></td>'
                f'<td style="padding:8px 4px;text-align:right;color:var(--text-muted,#9aafbe);font-size:11px;white-space:nowrap">'
                f'{size_kb:.1f} KB</td>'
                f'<td style="padding:8px 0;text-align:right;white-space:nowrap">'
                f'<button type="button"'
                f' data-dl-url="{href}" data-dl-name="{name}"'
                f' onclick="dlDocFile(this.dataset.dlUrl,this.dataset.dlName)"'
                f' style="background:#417690;color:#fff;border:none;padding:5px 10px;'
                f'border-radius:3px;font-size:11px;margin-right:4px;cursor:pointer" title="Завантажити файл на ПК">⬇️</button>'
                + (
                f'<button type="button"'
                f' data-del-url="{delete_url}"'
                f' data-filename="{name}"'
                f' onclick="deleteOrderDoc(this)"'
                f' style="background:#c62828;color:#fff;border:none;padding:5px 10px;'
                f'border-radius:3px;font-size:11px;cursor:pointer"'
                f' title="Видалити файл з сервера">🗑️</button>'
                if editable else '') +
                f'</td></tr>'
            )

        # Linked invoices section
        inv_rows = ''
        try:
            from django.db.models import Q as _Q
            from shipping.models import Invoice as _Inv
            inv_qs = _Inv.objects.filter(
                _Q(sales_order=obj) | _Q(digikey_order_no=obj.order_number)
            ).order_by("-invoice_number")
            for inv in inv_qs:
                inv_rows += (
                    f'<tr style="border-bottom:1px solid var(--border-strong,#2a3f52)">'
                    f'<td style="padding:8px 4px 8px 0">'
                    f'<a href="/invoices/{inv.pk}/" target="_blank"'
                    f' style="color:var(--text,#c9d8e4);text-decoration:none"'
                    f' data-doc-pdf="/invoices/{inv.pk}/pdf/" data-doc-name="Invoice_{inv.invoice_number}.pdf">'
                    f'🧾 Invoice #{inv.invoice_number}</a></td>'
                    f'<td style="padding:8px 4px;text-align:right;color:var(--text-muted,#9aafbe);font-size:11px;white-space:nowrap">'
                    f'{inv.subtotal:.2f} USD без ПДВ</td>'
                    f'<td style="padding:8px 0;text-align:right;white-space:nowrap">'
                    f'<a href="/invoices/{inv.pk}/pdf/" target="_blank"'
                    f' style="background:#417690;color:#fff;text-decoration:none;padding:5px 10px;'
                    f'border-radius:3px;font-size:11px;margin-right:4px">PDF</a>'
                    + (
                    f'<a href="/invoices/{inv.pk}/download/"'
                    f' style="background:#5d4037;color:#fff;text-decoration:none;padding:5px 10px;'
                    f'border-radius:3px;font-size:11px;margin-right:4px">.docx</a>'
                    if inv.docx_file else ''
                    ) +
                    f'<a href="/invoices/{inv.pk}/" target="_blank"'
                    f' style="background:#2e7d32;color:#fff;text-decoration:none;padding:5px 10px;'
                    f'border-radius:3px;font-size:11px">деталі</a>'
                    f'</td></tr>'
                )
        except Exception:
            pass

        inv_section = ''
        if inv_rows:
            inv_section = (
                f'<div style="color:#c9a84c;font-weight:bold;margin:14px 0 8px;font-size:13px">'
                f'🧾 Інвойси</div>'
                f'<table style="width:100%;border-collapse:collapse">{inv_rows}</table>'
            )

        return (
            f'<div style="color:var(--text-muted,#9aafbe);font-weight:bold;margin-bottom:10px;font-size:13px">'
            f'📁 Завантажені документи ({len(files)})</div>'
            f'<table style="width:100%;border-collapse:collapse">{rows}</table>'
            f'{inv_section}'
        )

    def _documents_html(self, obj, editable=True):
        """Показує список завантажених документів з кнопками видалення (editable=False — без них)."""
        if not obj.pk:
            return format_html('<em style="color:var(--text-dim,#607d8b)">Збережіть замовлення для завантаження документів</em>')

        js = (
            '<script>'
            'if(!window._delDocDef){'
            'window._delDocDef=true;'
            'window._refreshDocsPanel=function(pk){'
            'fetch("/admin/sales/salesorder/"+pk+"/doc/list/",'
            '{headers:{"X-Requested-With":"XMLHttpRequest"}})'
            '.then(r=>r.text())'
            '.then(html=>{'
            'var p=document.getElementById("order-docs-panel");'
            'if(p)p.innerHTML=html;'
            '})'
            '.catch(()=>{})'
            '};'
            'function deleteOrderDoc(btn){'
            'var fn=btn.dataset.filename;'
            'if(!confirm("Видалити файл \\""+fn+"\\" з сервера?"))return;'
            'btn.disabled=true;btn.textContent="…";'
            'var csrf=document.querySelector("[name=csrfmiddlewaretoken]").value;'
            'var fd=new FormData();fd.append("filename",fn);'
            'var pk=document.getElementById("order-docs-panel").dataset.pk;'
            'fetch(btn.dataset.delUrl,{method:"POST",'
            'headers:{"X-CSRFToken":csrf},body:fd})'
            '.then(r=>r.json())'
            '.then(d=>{'
            'if(d.ok){_refreshDocsPanel(pk);}'
            'else{alert("Помилка: "+(d.error||"?"));'
            'btn.disabled=false;btn.textContent="🗑️";}})'
            '.catch(()=>{alert("Помилка мережі");'
            'btn.disabled=false;btn.textContent="🗑️";})'
            '}'
            'window.dlDocFile=function(url,name){var a=document.createElement("a");a.href=url;a.download=name;document.body.appendChild(a);a.click();document.body.removeChild(a);};'
            '(function(){'
            'if(document.getElementById("sv-doc-pdf-tip"))return;'
            'var dt=document.createElement("div");'
            'dt.id="sv-doc-pdf-tip";'
            'dt.style.cssText="position:fixed;z-index:9998;display:none;background:var(--bg-card,#1a2535);border:1px solid var(--border-strong,#243347);border-radius:8px;box-shadow:0 4px 20px rgba(0,0,0,.6);overflow:hidden;pointer-events:none";'
            'var hd=document.createElement("div");'
            'hd.style.cssText="display:flex;align-items:center;gap:6px;padding:6px 10px;background:var(--bg-hover,#1e2d40);border-bottom:1px solid var(--border-strong,#243347);font-size:12px;color:var(--text,#c9d8e4)";'
            'hd.innerHTML="📄 <span id=\'sv-doc-pdf-name\'></span>";'
            'var fc=document.createElement("div");'
            'fc.id="sv-doc-pdf-frame";'
            'dt.appendChild(hd);dt.appendChild(fc);document.body.appendChild(dt);'
            'var ht=null,ce=null;'
            'function dpos(e){var W=window.innerWidth,H=window.innerHeight;var x=e.clientX+16,y=e.clientY-50;if(x+330>W)x=e.clientX-340;if(y+460>H)y=H-465;if(y<5)y=5;dt.style.left=x+"px";dt.style.top=y+"px";}'
            'function dshow(el,e){ce=el;var url=el.dataset.docPdf||"";document.getElementById("sv-doc-pdf-name").textContent=el.dataset.docName||"";document.getElementById("sv-doc-pdf-frame").innerHTML=url?"<iframe src=\'"+url+"\' style=\'display:block;width:320px;height:420px;border:none;background:#fff\' title=\'PDF\'></iframe>":"";dt.style.display="block";dpos(e);}'
            'function dhide(){dt.style.display="none";document.getElementById("sv-doc-pdf-frame").innerHTML="";ce=null;}'
            'document.addEventListener("mouseover",function(e){var el=e.target.closest("[data-doc-pdf]");if(el){clearTimeout(ht);ht=setTimeout(function(){dshow(el,e);},350);}else if(ce&&!dt.contains(e.target)){clearTimeout(ht);}});'
            'document.addEventListener("mousemove",function(e){if(dt.style.display!=="none")dpos(e);});'
            'document.addEventListener("mouseout",function(e){var el=e.target.closest("[data-doc-pdf]");if(el){clearTimeout(ht);setTimeout(function(){if(ce===el)dhide();},200);}});'
            '})();'
            '}'
            '</script>'
        )

        inner = self._docs_panel_html(obj, editable)
        return format_html(
            '{}<div id="order-docs-panel" data-pk="{}"'
            ' style="background:var(--bg-card,#161b22);border:1px solid var(--border-strong,#2a3f52);'
            'border-radius:6px;padding:15px;margin-top:10px">'
            '{}</div>',
            mark_safe(js), obj.pk, mark_safe(inner)
        )

    def documents_list(self, obj):
        return self._documents_html(obj, editable=True)

    documents_list.short_description = '📋 Завантажені документи'

    @admin.display(description='📋 Завантажені документи')
    def documents_view(self, obj):
        """Ті самі документи без «🗑️» — тим, хто замовлення лише переглядає (get_fieldsets)."""
        return self._documents_html(obj, editable=False)

    def doc_buttons(self, obj):
        return self._doc_buttons_html(obj, editable=True)

    @admin.display(description="📄 Генерація документів")
    def doc_buttons_view(self, obj):
        """Ті самі PDF без «💾» (зберегти в папку замовлення) — тим, хто замовлення лише переглядає."""
        return self._doc_buttons_html(obj, editable=False)

    def _doc_buttons_html(self, obj, editable=True):
        """PDF generation buttons with inline quick-edit override panels (editable=False — без «💾»)."""
        if not obj.pk:
            return mark_safe('<em style="color:#607d8b">Збережіть замовлення</em>')

        # Check visibility toggle
        try:
            from config.models import DocumentSettings as _DS
            if not _DS.get().show_auto_pdf_panel:
                return mark_safe(
                    '<em style="color:var(--text-dim,#607d8b);font-size:12px">'
                    'Секцію вимкнено в '
                    '<a href="/admin/config/documentsettings/1/change/" '
                    'style="color:var(--link-fg)">Налаштуваннях документів</a>.'
                    '</em>'
                )
        except Exception:
            pass

        # Load DocumentSettings for pre-populating override fields
        try:
            from config.models import DocumentSettings, DOCUMENT_LANGUAGE_CHOICES, CN23_TYPE_CHOICES
            ds = DocumentSettings.get()
            lang_opts = ''.join(
                f'<option value="{v}"{"selected" if ds.doc_language == v else ""}>{lbl}</option>'
                for v, lbl in DOCUMENT_LANGUAGE_CHOICES
            )
            cn_opts = ''.join(
                f'<option value="{v}"{"selected" if ds.customs_default_type == v else ""}>{lbl}</option>'
                for v, lbl in CN23_TYPE_CHOICES
            )
            show_prices_ck  = 'checked' if ds.packing_list_show_prices else ''
            footer_note_v   = (ds.packing_list_footer_note or '').replace('"', '&quot;')
            pay_terms_v     = (ds.proforma_payment_terms or '').replace('"', '&quot;')
            pf_notes_v      = (ds.proforma_notes or '').replace('"', '&quot;')
            reason_v        = (ds.customs_reason or '').replace('"', '&quot;')
        except Exception:
            lang_opts = '<option value="en">English (EN)</option>'
            cn_opts   = '<option value="SALE">Sale / Verkauf — продаж</option>'
            show_prices_ck = footer_note_v = pay_terms_v = pf_notes_v = reason_v = ''

        # Shared inline styles for override panel inputs
        _inp = ('background:#111c26;border:1px solid #2a3f52;color:#c9d8e4;'
                'padding:5px 8px;border-radius:4px;font-size:12px;'
                'width:100%;box-sizing:border-box;margin-top:3px')
        _sel = ('background:#111c26;border:1px solid #2a3f52;color:#c9d8e4;'
                'padding:5px 8px;border-radius:4px;font-size:12px;margin-top:3px')
        _lbl = 'font-size:11px;color:#9aafbe;display:block'

        pl_panel = (
            f'<div style="display:grid;grid-template-columns:1fr auto;gap:12px;margin-bottom:10px">'
            f'  <div><label style="{_lbl}">🌐 Мова</label>'
            f'  <select name="language" style="{_sel}">{lang_opts}</select></div>'
            f'  <div style="display:flex;align-items:flex-end;gap:6px;padding-bottom:5px">'
            f'    <input type="checkbox" name="show_prices" id="ck-pl-prices" {show_prices_ck}'
            f'     style="width:15px;height:15px;cursor:pointer;margin:0">'
            f'    <label for="ck-pl-prices" style="font-size:12px;color:#c9d8e4;cursor:pointer;white-space:nowrap">💰 Ціни</label>'
            f'  </div>'
            f'</div>'
            f'<div><label style="{_lbl}">📝 Нотатка внизу</label>'
            f'<input type="text" name="footer_note" value="{footer_note_v}" style="{_inp}"'
            f' placeholder="For customs use only…"></div>'
        )

        pf_panel = (
            f'<div style="margin-bottom:10px"><label style="{_lbl}">💳 Умови оплати</label>'
            f'<input type="text" name="payment_terms" value="{pay_terms_v}" style="{_inp}"></div>'
            f'<div><label style="{_lbl}">📝 Примітки</label>'
            f'<input type="text" name="notes" value="{pf_notes_v}" style="{_inp}" placeholder="…"></div>'
        )

        cn_panel = (
            f'<div style="margin-bottom:10px"><label style="{_lbl}">📋 Тип декларації</label>'
            f'<select name="declaration_type" style="{_sel};width:100%">{cn_opts}</select></div>'
            f'<div><label style="{_lbl}">📝 Опис товару (fallback)</label>'
            f'<input type="text" name="reason" value="{reason_v}" style="{_inp}"></div>'
        )

        base = f"/admin/sales/salesorder/{obj.pk}/doc"

        # ── Marketplace / invoice quick-links ───────────────────────────────
        def save_btn(url, doc_id, title, color, attrs=''):
            """«💾» — зберегти PDF у папку замовлення (POST, право змінювати замовлення); переглядачам — нічого."""
            if not editable:
                return ''
            return (f'<button type="button"{attrs}'
                    f' data-save-url="{url}" data-doc-id="{doc_id}"'
                    f' onclick="_docSave(this)"'
                    f' title="{title}"'
                    f' style="background:{color};color:#fff;border:none;'
                    f'border-left:1px solid rgba(255,255,255,.3);'
                    f'padding:7px 11px;cursor:pointer;font-size:13px">💾</button>')

        extra_links_html = ''
        acct_url = f"/admin/accounting/invoice/add/?order={obj.pk}"
        extra_links_html += (
            f'<a href="{acct_url}"'
            f' style="display:inline-flex;align-items:center;gap:6px;'
            f'background:#1565c0;color:#fff;padding:7px 14px;border-radius:7px;'
            f'text-decoration:none;font-size:13px;font-weight:600;white-space:nowrap;'
            f'margin-right:8px;margin-bottom:8px">'
            f'💰 Рахунок</a>'
        )
        if obj.order_number:
            inv_url      = f"/invoices/?auto={obj.order_number}"
            inv_save_url = f"/admin/sales/salesorder/{obj.pk}/doc/invoice-save/"
            # Show invoice number on button if already exists
            inv_label_extra = ''
            try:
                from shipping.models import Invoice as _Inv
                linked = (
                    _Inv.objects.filter(sales_order=obj).order_by('-pk').first()
                    or _Inv.objects.filter(digikey_order_no=obj.order_number).order_by('-pk').first()
                )
                if linked:
                    inv_label_extra = f' #{linked.invoice_number}'
            except Exception:
                pass
            inv_label = f'🧾 Invoice{inv_label_extra}'
            extra_links_html += (
                f'<span style="display:inline-flex;align-items:stretch;border-radius:7px;'
                f'overflow:hidden;margin-right:8px;margin-bottom:8px">'
                f'<a href="{inv_url}" target="_blank"'
                f' style="background:#7b1fa2;color:#fff;padding:7px 14px;'
                f'text-decoration:none;font-size:13px;font-weight:600;white-space:nowrap">'
                f'{inv_label}</a>'
                + save_btn(inv_save_url, "inv", "Зберегти PDF інвойсу в документи (генерує якщо нема)", "#7b1fa2")
                + f'</span>'
            )
        if obj.source == 'digikey':
            pk_url      = f"/bots/digikey/packlist/{obj.pk}/"
            pk_save_url = f"/bots/digikey/packlist/{obj.pk}/?action=save"
            extra_links_html += (
                f'<span style="display:inline-flex;align-items:stretch;border-radius:7px;'
                f'overflow:hidden;margin-right:8px;margin-bottom:8px">'
                f'<a href="{pk_url}" target="_blank"'
                f' style="background:#1565c0;color:#fff;padding:7px 14px;'
                f'text-decoration:none;font-size:13px;font-weight:600;white-space:nowrap">'
                f'📦 Pack List (DigiKey)</a>'
                + save_btn(pk_save_url, "dkpl", "Зберегти Pack List в документи замовлення", "#1565c0")
                + f'</span>'
            )
        if extra_links_html:
            extra_links_html = (
                f'<div style="margin-bottom:8px;padding-bottom:10px;'
                f'border-bottom:1px solid var(--border-strong,#2a3f52)">'
                f'{extra_links_html}</div>'
            )

        docs = [
            (f"{base}/packing-list/", f"{base}/packing-list/?action=save",
             "📋 Пакувальний лист", "#1976d2", "pl", pl_panel),
            (f"{base}/order-confirmation/", f"{base}/order-confirmation/?action=save",
             "✅ Auftragsbestätigung", "#00897b", "oc", pf_panel),
            (f"{base}/proforma/",     f"{base}/proforma/?action=save",
             "📄 Proforma Invoice",   "#388e3c", "pf", pf_panel),
            (f"{base}/customs/",      f"{base}/customs/?action=save",
             "🛃 Митна декларація",   "#6a1b9a", "cn", cn_panel),
        ]

        parts = []
        for dl_url, save_url, label, color, doc_id, panel_html in docs:
            parts.append(
                f'<div style="margin:4px 0 10px 0">'
                # ── button row ──────────────────────────────────────────────
                f'<span style="display:inline-flex;align-items:stretch;'
                f'border-radius:7px;overflow:hidden;margin-right:6px">'
                f'<a id="dlbtn-{doc_id}" href="{dl_url}" target="_blank"'
                f' onclick="return _docOpen(this,\'{doc_id}\')"'
                f' style="background:{color};color:#fff;padding:7px 14px;'
                f'text-decoration:none;font-size:13px;font-weight:600;white-space:nowrap">'
                f'{label}</a>'
                + save_btn(save_url, doc_id, "Зберегти PDF на сервер в папку замовлення", color,
                           f' id="savebtn-{doc_id}"')
                + f'</span>'
                # ── quick-edit toggle ────────────────────────────────────────
                f'<button type="button" id="ovr-toggle-{doc_id}"'
                f' onclick="_toggleDocOvr(\'{doc_id}\')"'
                f' title="Швидке редагування документа"'
                f' style="background:#1e2d3e;color:#9aafbe;border:1px solid #2a3f52;'
                f'border-radius:6px;padding:5px 10px;cursor:pointer;font-size:13px;'
                f'vertical-align:middle;transition:all .15s">⚙️</button>'
                # ── override panel ───────────────────────────────────────────
                f'<div id="doc-ovr-{doc_id}"'
                f' style="display:none;margin-top:8px;padding:13px 15px;'
                f'background:#0b1520;border:1px solid #2a3f52;'
                f'border-left:3px solid {color};border-radius:6px;max-width:480px">'
                f'<div style="font-size:11px;color:#607d8b;margin-bottom:10px;'
                f'letter-spacing:.04em;text-transform:uppercase;font-weight:600">'
                f'⚙️ Редагування для цього документу</div>'
                f'{panel_html}'
                f'</div>'
                f'</div>'
            )

        js = (
            '<script>'
            'if(!window._docOvrDef){window._docOvrDef=true;'

            'function _docParams(id){'
            'var p=document.getElementById("doc-ovr-"+id);'
            'if(!p||p.style.display==="none")return "";'
            'var a=[];'
            'p.querySelectorAll("input[name],select[name],textarea[name]").forEach(function(el){'
            'if(el.type==="checkbox"){a.push(el.name+"="+(el.checked?"1":"0"));}'
            'else{a.push(encodeURIComponent(el.name)+"="+encodeURIComponent(el.value));}'
            '});'
            'return a.join("&");}'

            'function _docOpen(anchor,id){'
            'var extra=_docParams(id);'
            'if(extra){var base=anchor.href.split("?")[0];window.open(base+"?"+extra,"_blank");return false;}'
            'return true;}'

            'function _docSave(btn){'
            'var id=btn.dataset.docId;'
            'var extra=_docParams(id);'
            'var base=btn.dataset.saveUrl.split("?")[0];'
            'var url=base+"?action=save"+(extra?"&"+extra:"");'
            'btn.disabled=true;btn.textContent="⏳";'
            # «💾» зберігає файл у папці замовлення — POST з CSRF (сервер приймає лише так і з правом змінювати)
            'var tk=document.querySelector("[name=csrfmiddlewaretoken]");'
            'fetch(url,{method:"POST",headers:{"X-Requested-With":"XMLHttpRequest","X-CSRFToken":tk?tk.value:""}})'
            '.then(r=>r.json())'
            '.then(d=>{'
            'if(d.already_exists){'
            'btn.textContent="ℹ️";btn.title=d.error||"Вже існує";'
            'setTimeout(()=>{btn.disabled=false;btn.textContent="💾";},3000);'
            'return;}'
            'if(d.ok){'
            'btn.textContent="✅";'
            'var pk=document.getElementById("order-docs-panel")?.dataset.pk;'
            'if(pk&&typeof _refreshDocsPanel==="function")_refreshDocsPanel(pk);'
            'var _p=document.getElementById("order-docs-panel");'
            'if(_p){var _fs=_p.closest("fieldset.collapse,fieldset.collapsed");'
            'if(_fs){'
            '_fs.classList.remove("collapsed");_fs.style.display="";'
            'var _rows=_fs.querySelectorAll(".form-row,.form-group");'
            '_rows.forEach(function(r){r.style.display="";});'
            'setTimeout(function(){_fs.scrollIntoView({behavior:"smooth",block:"nearest"});},50);'
            '}}'
            'if(d.local&&d.local.skip&&d.local.hint){'
            'var dbgId="doc-local-dbg-"+id;'
            'var dbg=document.getElementById(dbgId);'
            'if(!dbg){dbg=document.createElement("div");dbg.id=dbgId;'
            'dbg.style.cssText="margin-top:6px;padding:6px 10px;border-radius:4px;'
            'font-size:11px;font-family:monospace;line-height:1.6;border-left:3px solid #37474f";'
            'var wrap=document.getElementById("savebtn-"+id);'
            'if(wrap)wrap.parentNode.insertAdjacentElement("afterend",dbg);}'
            'dbg.style.borderColor="#37474f";dbg.style.color="#607d8b";'
            'dbg.textContent="⏭️ "+d.local.skip;}'
            'if(d.url&&d.filename&&window.MinervaLocalSave&&MinervaLocalSave.supported){'
            'var _lsId="ls-dbg-"+id;'
            'var _lsEl=document.getElementById(_lsId);'
            'if(!_lsEl){_lsEl=document.createElement("div");_lsEl.id=_lsId;'
            '_lsEl.style.cssText="margin-top:4px;padding:5px 10px;border-radius:4px;'
            'font-size:11px;font-family:monospace;border-left:3px solid #1565c0";'
            'var _w2=document.getElementById("savebtn-"+id);'
            'if(_w2)_w2.parentNode.insertAdjacentElement("afterend",_lsEl);}'
            '_lsEl.style.color="#90caf9";_lsEl.textContent="💾 Збереження локально...";'
            'var _subs=(d.source_slug&&d.date_str&&d.order_number)?[d.source_slug,d.date_str,d.order_number]:null;'
            'MinervaLocalSave.saveUrlToFolder(d.url,d.filename,_subs).then(function(r){'
            'if(r.ok){'
            '_lsEl.textContent="✅ "+r.path;'
            '_lsEl.style.borderColor="#4caf50";_lsEl.style.color="#81c784";'
            '}else if(r.reason==="no_handle"){'
            '_lsEl.textContent="📂 Локальна папка не обрана (Налаштування → Обрати папку)";'
            '_lsEl.style.borderColor="#37474f";_lsEl.style.color="#607d8b";'
            '}else{'
            '_lsEl.textContent="⚠️ Локально: "+r.reason;'
            '_lsEl.style.borderColor="#f57f17";_lsEl.style.color="#ffb74d";}'
            '});}'
            'setTimeout(()=>{btn.disabled=false;btn.textContent="💾";},3000);'
            '}else{'
            'btn.textContent="❌";alert("Помилка: "+(d.error||"?"));'
            'setTimeout(()=>{btn.disabled=false;btn.textContent="💾";},3000);'
            '}})'
            '.catch(()=>{'
            'btn.textContent="❌";alert("Помилка мережі");'
            'setTimeout(()=>{btn.disabled=false;btn.textContent="💾";},3000);'
            '});}'

            'function _toggleDocOvr(id){'
            'var p=document.getElementById("doc-ovr-"+id);'
            'var btn=document.getElementById("ovr-toggle-"+id);'
            'var open=p.style.display!=="none";'
            'p.style.display=open?"none":"block";'
            'btn.style.background=open?"#1e2d3e":"#1a3a5c";'
            'btn.style.color=open?"#9aafbe":"#58a6ff";'
            'btn.style.borderColor=open?"#2a3f52":"#58a6ff";}'

            '}'
            '</script>'
        )
        return mark_safe(js + extra_links_html + ''.join(parts))

    doc_buttons.short_description = "📄 Генерація документів"

    def doc_templates_panel(self, obj):
        """Word шаблони — генерація docx документів із збереженням на сервер і локально."""
        if not obj.pk:
            return mark_safe('<em style="color:var(--text-dim)">Збережіть замовлення</em>')

        source_id = ''
        try:
            from sales.models import SalesSource as _SS
            src = _SS.objects.filter(slug=obj.source).first()
            if src:
                source_id = str(src.pk)
        except Exception:
            pass

        source_slug  = (obj.source or 'manual').replace('"', '')
        order_number = (obj.order_number or '').replace('"', '')

        pl_last = obj.packing_lists.order_by('-created_at').first()
        ci_last = obj.commercial_invoices.order_by('-created_at').first()
        inv_last = obj.sales_invoices.order_by('-pk').first()
        from .admin_invoices import order_button as invoice_order_button
        pl_btn_style = ('display:inline-block;font-size:12px;padding:5px 12px;border-radius:6px;'
                        'background:var(--bg-hover);border:1px solid var(--border-strong);'
                        'color:var(--text);text-decoration:none;margin-right:6px')
        pl_html = (
            f'<div style="margin-bottom:12px;padding-bottom:10px;border-bottom:1px solid var(--border-strong)">'
            f'<a href="/packing-lists/new/?order={obj.pk}" style="{pl_btn_style}">📋 Packing List (свій шаблон)</a>'
            + (f'<a href="/packing-lists/{pl_last.pk}/edit/" style="{pl_btn_style}">✏️ PL #{escape(pl_last.number)}</a>'
               if pl_last else '')
            + f'<a href="/commercial-invoices/new/?order={obj.pk}" style="{pl_btn_style}">💵 Commercial Invoice (свій шаблон)</a>'
            + (f'<a href="/commercial-invoices/{ci_last.pk}/edit/" style="{pl_btn_style}">✏️ Invoice #{escape(ci_last.number)}</a>'
               if ci_last else '')
            + invoice_order_button(obj, inv_last, pl_btn_style)
            + '<div style="font-size:11px;color:var(--text-dim);margin-top:6px">форма з даними замовлення → DOCX/PDF у документи замовлення</div>'
            f'</div>'
        )

        html = pl_html + (
            f'<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px">'
            f'<div id="doc-templates-list" style="display:flex;gap:8px;flex-wrap:wrap">'
            f'<span style="font-size:12px;color:var(--text-dim)">⏳ Завантаження...</span>'
            f'</div>'
            f'<div style="display:flex;gap:8px;align-items:center;flex-shrink:0">'
            f'<button type="button" onclick="DocumentWidget.loadTemplates(\'doc-templates-list\')" '
            f'title="Оновити список шаблонів" '
            f'style="font-size:11px;background:none;border:none;color:var(--text-dim);cursor:pointer;padding:2px 4px">🔄</button>'
            f'<a href="/admin/documents/documenttemplate/add/" style="font-size:11px;color:var(--link-fg)">+ Шаблон</a>'
            f'</div>'
            f'</div>'
            f'<div id="doc-gen-status"></div>'
            f'<div id="docs-list" style="margin-top:10px"></div>'
            f'<script src="/static/admin/js/document_widget.js"></script>'
            f'<script>'
            f'DocumentWidget.init("sales","{obj.pk}",'
            f'{{"sourceId":"{source_id}","orderNumber":"{order_number}","sourceSlug":"{source_slug}"}});'
            f'</script>'
        )
        return mark_safe(html)

    doc_templates_panel.short_description = "📄 Word шаблони"

    def packaging_panel(self, obj):
        """Рекомендована упаковка замовлення — `shipping.services.packaging.recommend`:
        📜 так само вже відправляли, інакше упаковки товарів (позиції ділять коробку)."""
        if not obj.pk:
            return mark_safe('<em style="color:#607d8b">Збережіть замовлення</em>')
        try:
            from shipping.services.packaging import recommend
        except ImportError:
            return mark_safe('<span style="color:#607d8b">— модуль shipping недоступний</span>')

        rec = recommend(obj)
        if not rec:
            return mark_safe('<span style="color:#607d8b">— рядків замовлення немає</span>')

        def _grams(v):
            return f'{int(round(v))} г'

        rows_html = []
        for info in rec.lines:
            line, product = info.line, info.line.product
            sku = escape(product.sku if product else (line.sku_raw or "?"))
            qty = escape(f'{line.qty.normalize():f}' if line.qty is not None else '')
            if not product:
                pack = '<span style="color:#607d8b">— товар не в базі</span>'
            elif rec.source == 'history':
                pack = '<span style="color:#80cbc4">📜 як минулого разу</span>'
            elif info.rec:
                badge = (
                    ' <span title="Підібрано автоматично зі списку упаковок товару" '
                    'style="font-size:10px;background:#1e3a24;color:#81c784;padding:1px 6px;'
                    'border-radius:4px;border:1px solid #2e7d32">🤖 Авто</span>'
                    if info.auto else ''
                )
                notes = ''
                if info.auto and info.rec.notes:
                    n = info.rec.notes
                    notes = (f' <span style="font-size:10px;color:#607d8b" title="{escape(n)}">'
                             f'({escape(n[:40])}{"…" if len(n) > 40 else ""})</span>')
                pack = (f'<span style="color:#80cbc4" translate="no">{escape(info.rec.packaging)}</span>'
                        f' <span style="color:#9aafbe">· до {info.capacity} шт у коробці</span>'
                        f'{badge}{notes}')
            else:
                pack = (f'<span style="color:#607d8b">— упаковку не налаштовано '
                        f'<a href="/admin/inventory/product/{product.pk}/change/#packaging" '
                        f'target="_blank" style="color:#2196f3">налаштувати</a></span>')
            if not product:
                weight = '—'
            elif info.weight_g is None:
                weight = '<span style="color:#ff9800">⚠️ не вказана</span>'
            else:
                weight = ('≈ ' if info.approx else '') + _grams(info.weight_g)
            rows_html.append(
                f'<tr><td style="color:#9aafbe;font-family:monospace" translate="no">{sku}</td>'
                f'<td style="color:#c9d8e4;text-align:center">{qty}</td>'
                f'<td>{pack}</td><td style="color:#aed581">{weight}</td></tr>'
            )

        table = (
            '<table style="width:100%;border-collapse:collapse;font-size:12px;margin-bottom:10px">'
            '<thead><tr style="border-bottom:1px solid #2a3f52">'
            '<th style="text-align:left;padding:4px 8px;color:#607d8b">SKU</th>'
            '<th style="text-align:center;padding:4px 8px;color:#607d8b">К-сть</th>'
            '<th style="text-align:left;padding:4px 8px;color:#607d8b">Упаковка</th>'
            '<th style="text-align:left;padding:4px 8px;color:#607d8b">Вага товару</th>'
            '</tr></thead><tbody>'
            + ''.join(rows_html)
            + '</tbody></table>'
        )

        # Підсумок: коробки й вага посилки
        parts = []
        if rec.source == 'history' and rec.shipment:
            url = reverse('admin:shipping_shipment_detail', args=[rec.shipment.pk])
            parts.append(
                '<b style="color:#c9d8e4">📜 Так само вже відправляли:</b> '
                f'<a href="{url}" target="_blank" style="color:#2196f3" translate="no">'
                f'{escape(rec.shipment.order.order_number)}</a> — ті самі товари й кількості'
            )
        if rec.boxes:
            boxes = []
            for b in rec.boxes:
                s = f'<span style="color:#80cbc4" translate="no">{escape(b.label)}</span> × {b.qty}'
                if b.lines > 1:
                    s += f' <span style="color:#9aafbe">({b.lines} позиції разом)</span>'
                boxes.append(s)
            parts.append('<b style="color:#c9d8e4">Коробки:</b> ' + ', '.join(boxes))
        if rec.weight_g > 0:
            kg = rec.weight_g / 1000
            parts.append(
                '<b style="color:#c9d8e4">Орієнтовна вага посилки:</b> '
                f'<span style="color:#aed581;font-weight:700">{"≈ " if rec.approx_weight else ""}'
                f'{kg:.3f} кг ({_grams(rec.weight_g)})</span>'
            )
        if parts:
            summary = (
                '<div style="padding:8px 12px;background:#0d2137;border-radius:6px;'
                'border-left:3px solid #2196f3;font-size:12px;color:#9aafbe;line-height:1.7">'
                + '<br>'.join(parts)
            )
            if rec.missing_weight:
                summary += '<br><span style="color:#ff9800">⚠️ Деякі товари без вказаної ваги — результат неточний</span>'
            if rec.approx_weight:
                summary += ('<br><span style="color:#607d8b">≈ — у частини товарів немає «Вага нетто», '
                            'вагу взято з «Орієнт. ваги посилки»</span>')
            summary += '</div>'
        else:
            summary = '<div style="color:#607d8b;font-size:12px">Заповни поле «Вага нетто (г/шт)» у картці товару для розрахунку</div>'

        # Зафіксована упаковка (existing OrderPackaging records)
        fixed = ''
        has_existing = False
        try:
            from shipping.models import OrderPackaging
            used = OrderPackaging.objects.filter(order=obj).select_related('packaging')
            if used.exists():
                has_existing = True
                fixed_items = ', '.join(
                    escape(f'{u.packaging} ×{u.qty_boxes}'
                           + (f' ({u.actual_weight_g} г)' if u.actual_weight_g else ''))
                    for u in used
                )
                fixed = (
                    f'<div style="margin-top:8px;padding:6px 12px;background:#0d2b1a;'
                    f'border-radius:6px;border-left:3px solid #4caf50;font-size:12px">'
                    f'<span style="color:#4caf50;font-weight:700">✅ Зафіксовано:</span> '
                    f'<span style="color:#9aafbe" translate="no">{fixed_items}</span></div>'
                )
        except Exception:
            pass

        # Кнопка авто-заповнення (тільки якщо є рекомендації і немає зафіксованих)
        apply_btn_html = ''
        if rec.boxes and not has_existing:
            unknown = [b.label for b in rec.boxes if not b.packaging]
            if unknown:
                apply_btn_html = (
                    '<div style="margin-top:8px;font-size:12px;color:#ff9800">'
                    f'⚠️ Коробки <span translate="no">{escape(", ".join(unknown))}</span> немає в '
                    '<a href="/admin/shipping/packagingmaterial/" target="_blank" style="color:#2196f3">'
                    'пакувальних матеріалах</a> — додайте її, щоб застосувати рекомендацію</div>'
                )
            else:
                recs_list = [{"pk": b.packaging.pk, "qty_boxes": b.qty,
                              "weight_g": int(round((b.weight_g or 0) * b.qty))}
                             for b in rec.boxes]
                recs_attr = escape(json.dumps(recs_list))
                apply_btn_html = (
                    '<div style="margin-top:10px;padding:8px 12px;background:#0d1f35;'
                    'border-radius:6px;border-left:3px solid #1565c0;font-size:12px;'
                    'display:flex;align-items:center;gap:12px;flex-wrap:wrap">'
                    '<button type="button" id="mv-pack-apply-btn" '
                    f'data-pack-recs="{recs_attr}" '
                    'onclick="mvApplyPackaging(this)" '
                    'style="background:#1565c0;color:#fff;border:none;border-radius:6px;'
                    'padding:6px 14px;font-size:12px;font-weight:600;cursor:pointer">'
                    '🤖 Застосувати рекомендацію</button>'
                    '<span style="color:#607d8b">'
                    'Заповнить поля «📦 Фактична упаковка» нижче автоматично</span>'
                    '</div>'
                )

        return mark_safe(table + summary + fixed + apply_btn_html)

    packaging_panel.short_description = '📦 Рекомендована упаковка'

    def upload_widget(self, obj):
        """HTML-віджет для завантаження файлів. JS — у salesorder_change_form.html."""
        if not obj.pk:
            return format_html('<em style="color:#7d8590">Збережіть замовлення спочатку</em>')

        upload_url = str(reverse('admin:sales_salesorder_upload_docs', args=[obj.pk]))
        settings_url = str(reverse('admin:sales_salessettings_changelist'))
        cfg = SalesSettings.get()

        # Інформаційний рядок про локальне збереження
        if cfg.local_save_enabled and cfg.local_docs_path:
            import os as _os, re as _re
            from pathlib import Path as _PathW
            _raw = cfg.local_docs_path.strip()
            # Windows C:\... is absolute even when checked on Linux server
            _is_abs = (bool(_re.match(r'^[A-Za-z]:[/\\]', _raw))
                       or _PathW(_raw.replace('\\', _os.sep)).is_absolute())
            if _is_abs:
                local_info = (
                    '<div style="margin:8px 0;padding:8px 12px;'
                    'background:rgba(46,125,50,.12);border:1px solid rgba(46,125,50,.3);'
                    'border-radius:5px;font-size:12px;display:flex;align-items:center;'
                    'gap:10px;flex-wrap:wrap;color:var(--text,#e6edf3)">'
                    '📂 Копія зберігається в: '
                    '<code style="color:var(--ok,#3fb950);word-break:break-all">'
                    + _raw +
                    '</code>'
                    ' <a href="' + settings_url + '" style="color:var(--text-muted,#9aafbe);font-size:11px;white-space:nowrap">'
                    '⚙️ Налаштування</a>'
                    '</div>'
                )
            else:
                local_info = (
                    '<div style="margin:8px 0;padding:8px 12px;'
                    'background:rgba(230,81,0,.12);border:1px solid rgba(230,81,0,.4);'
                    'border-radius:5px;font-size:12px;color:var(--text,#e6edf3)">'
                    '⚠️ <b>Шлях відносний</b> (<code style="color:var(--warn,#e3b341)">' + _raw + '</code>) — '
                    'вкажіть повний абсолютний шлях, наприклад: '
                    '<code>C:\\Users\\prymv\\Documents\\Orders</code>. '
                    '<a href="' + settings_url + '" style="color:var(--warn,#e3b341)">⚙️ Налаштування</a>'
                    '</div>'
                )
        elif cfg.local_save_enabled:
            local_info = (
                '<div style="margin:8px 0;padding:6px 10px;'
                'background:rgba(230,81,0,.1);border:1px solid rgba(230,81,0,.3);'
                'border-radius:5px;font-size:12px;color:var(--text,#e6edf3)">'
                '⚠️ Локальне збереження увімкнено, але шлях не вказано. '
                '<a href="' + settings_url + '" style="color:var(--warn,#e3b341)">⚙️ Вказати шлях</a>'
                '</div>'
            )
        else:
            local_info = (
                '<div style="margin:8px 0;font-size:11px;color:var(--text-dim,#607d8b)">'
                '📂 Локальне збереження вимкнено. '
                '<a href="' + settings_url + '" style="color:var(--text-muted,#9aafbe)">⚙️ Налаштування</a>'
                '</div>'
            )

        # Server-side label auto-save status
        if cfg.auto_save_labels_to_server:
            server_order_path = f'media/orders/{obj.source or "manual"}/{obj.order_number}/'
            server_save_info = (
                '<div style="margin:6px 0;padding:7px 12px;'
                'background:rgba(46,125,50,.12);border:1px solid rgba(46,125,50,.3);'
                'border-radius:5px;font-size:12px;display:flex;align-items:center;'
                'gap:8px;flex-wrap:wrap;color:var(--text,#e6edf3)">'
                '📦 Мітки перевізника (UPS/DHL): автозбереження в '
                '<code style="color:var(--ok,#3fb950);word-break:break-all">'
                + server_order_path +
                '</code>'
                ' <a href="' + settings_url + '" style="color:var(--text-muted,#9aafbe);font-size:11px;white-space:nowrap">'
                '⚙️ Налаштування</a>'
                '</div>'
            )
        else:
            server_save_info = (
                '<div style="margin:6px 0;font-size:11px;color:var(--text-dim,#607d8b)">'
                '📦 Автозбереження міток перевізника вимкнено. '
                '<a href="' + settings_url + '" style="color:var(--text-muted,#9aafbe)">⚙️ Налаштування</a>'
                '</div>'
            )

        # 📎 Вкладення з пошти того, хто дивиться (email_assistant/attachment_docs.py) — пошта лише його
        try:
            from email_assistant.attachment_docs import OFF, mode_of
            from email_assistant.models import EmailAccount
            _req = getattr(self, 'request', None)
            _mail_mode = (mode_of(_req.user.pk) if _req is not None
                          and EmailAccount.objects.filter(user_id=_req.user.pk).exists() else None)
        except Exception:  # noqa: BLE001
            _mail_mode = None
        if _mail_mode is None:
            mail_docs_info = ''
        elif _mail_mode != OFF:
            mail_docs_info = (
                '<div style="margin:6px 0;padding:7px 12px;background:rgba(46,125,50,.12);'
                'border:1px solid rgba(46,125,50,.3);border-radius:5px;font-size:12px;color:var(--text,#e6edf3)">'
                '📎 Вкладення з вашої пошти: PDF, Word, Excel… з листів до цього замовлення '
                'Minerva кладе сюди сама (той самий файл не дублюється). '
                '<span style="color:var(--text-muted,#9aafbe);font-size:11px">Пошта → ⋯ Ще → 📎</span>'
                '</div>'
            )
        else:
            mail_docs_info = (
                '<div style="margin:6px 0;font-size:11px;color:var(--text-dim,#607d8b)">'
                '📎 Вкладення з вашої пошти сюди не зберігаються — увімкнути: Пошта → ⋯ Ще → '
                '«📎 Вкладення → документи замовлення».'
                '</div>'
            )

        html = (
            '<div id="docWidgetRoot"'
            ' data-upload-url="' + upload_url + '"'
            ' data-order-number="' + (obj.order_number or '') + '"'
            ' data-source="' + (obj.source or '') + '"'
            ' style="background:var(--bg-card-2,#1c2128);border:1px solid var(--border-strong,#2a3f52);'
            'padding:16px;border-radius:8px">'
            '<label for="docFiles"'
            ' style="display:inline-block;padding:8px 20px;background:#417690;color:#fff;'
            'border-radius:6px;cursor:pointer;font-size:14px;font-weight:bold;margin-bottom:10px">'
            '📎 Вибрати файли для завантаження</label>'
            '<input type="file" id="docFiles" multiple style="display:none">'
            '<p style="margin:0 0 6px;font-size:12px;color:var(--text-dim,#607d8b)">'
            'Можна кілька файлів одночасно. Завантаження на сервер починається автоматично після вибору.</p>'
            + server_save_info
            + mail_docs_info
            + local_info +
            '<div id="docResult" style="margin-top:10px;font-size:13px;color:var(--text,#e6edf3)"></div>'
            '</div>'
        )
        return mark_safe(html)

    upload_widget.short_description = '📤 Завантажити документи'
    
    def get_changelist_instance(self, request):
        """Картки списку: «📦 Частково» й «🚚 Залишок» для замовлень, відправлених частинами (parcel_info)."""
        cl = super().get_changelist_instance(request)
        try:
            from shipping.services import parcels
            parcels.annotate_orders(cl.result_list)
        except Exception:
            pass
        _prime_list(cl.result_list)    # клієнт CRM і RFM, відправлення, країна, етикетки — пакетом на сторінку
        return cl

    def change_view(self, request, object_id, form_url='', extra_context=None):
        """Зберігаємо request для доступу в методах"""
        self.request = request
        extra_context = extra_context or {}
        try:
            obj = self.get_object(request, object_id)
            if obj and obj.source == "digikey" and obj.status == "received":
                # "processing" = already Accepted in DigiKey — no point calling /accept
                from django.urls import reverse as _rev
                extra_context["digikey_confirm_url"] = _rev(
                    "admin:bots_digikeyconfig_confirm_order",
                    args=[obj.order_number],
                )
            if obj and obj.source == "digikey":
                extra_context["digikey_packlist_url"] = f"/bots/digikey/packlist/{obj.pk}/"
            if obj and obj.source == "digikey" and obj.status in ("processing", "shipped"):
                extra_context["digikey_ship_url"] = f"/bots/digikey/ship/{obj.pk}/"
                # частинами: DigiKey приймає лише все замовлення разом — підтвердження на сторінці останньої
                # посилки (усі трек-номери одним разом)
                from shipping.services import parcels as _parcels
                if _parcels.has_parcels(obj):
                    _last = (_parcels.live_parcels(obj) or [None])[-1]
                    if _last is not None:
                        extra_context["digikey_ship_url"] = reverse(
                            "admin:shipping_shipment_detail", args=[_last.pk])
                # DigiKey уже показує відправленим: статус від DigiKey, позначка з синхронізації / «Трекінг з DigiKey»
                # (підтвердили вручну на порталі), або всі посилки з трек-номером підтверджені в магазині
                dk_confirmed = ((obj.status == "shipped" and obj.status_source == "DigiKey Marketplace")
                                or bool(obj.marketplace_shipped_at))
                if not dk_confirmed and _parcels.has_parcels(obj):
                    _tracked = [p for p in _parcels.live_parcels(obj) if p.tracking_number]
                    dk_confirmed = bool(_tracked) and all(p.shop_confirmed_at for p in _tracked)
                extra_context["digikey_already_shipped"] = dk_confirmed
                extra_context["digikey_not_confirmed"] = (
                    not dk_confirmed and bool(obj.tracking_number)
                )
            if obj and obj.source == "digikey":
                extra_context["digikey_fetch_tracking_url"] = f"/admin/sales/salesorder/{obj.pk}/digikey-fetch-tracking/"
                extra_context["digikey_messages_url"]       = f"/admin/sales/salesorder/{obj.pk}/digikey-messages/"
                extra_context["digikey_messages_reply_base"] = f"/admin/sales/salesorder/{obj.pk}/digikey-messages/"
                extra_context["digikey_messages_new_topic_url"] = f"/admin/sales/salesorder/{obj.pk}/digikey-messages/new-topic/"
                extra_context["digikey_messages_forward_url"] = f"/admin/sales/salesorder/{obj.pk}/digikey-messages/forward/"
                try:
                    from bots.models import DigiKeyConfig
                    from bots.services.dk_message_watch import recipients
                    extra_context["digikey_messages_forward_to"] = ", ".join(recipients(DigiKeyConfig.get()))
                except Exception:  # noqa: BLE001 — без підказки адрес
                    extra_context["digikey_messages_forward_to"] = ""
            # Листи клієнту, рахунок EU — лише тим, хто може змінювати замовлення (ті самі перевірки в самих view)
            can_change = bool(obj and obj.pk and self.has_change_permission(request, obj))
            # 💶 Перекази з номером цього замовлення, які розпізнав сайт (shop/transfers.py)
            if obj and obj.pk:
                try:
                    from shop import transfers as _transfers
                    _rows = _transfers.order_rows(obj)
                    if _rows:
                        extra_context["shop_transfers"] = [
                            {"row": r, "money": _transfers.money(r.amount, r.currency),
                             "expected": (_transfers.money(r.expected, r.currency) if r.expected is not None else ""),
                             "open": r.state in r.OPEN, "label": _transfers.settle_label(r)} for r in _rows]
                        extra_context["shop_transfers_can"] = can_change and _transfers.can_settle(request.user)
                except Exception:  # noqa: BLE001 — картка замовлення відкривається й без цього блоку
                    pass
            # EU Invoice button — repurposed to open /invoices/ with order pre-filled
            if obj and obj.pk:
                extra_context["eu_invoice_suggest_url"]  = f"/admin/sales/salesorder/{obj.pk}/eu-invoice/suggest/"
                if can_change:
                    extra_context["eu_invoice_generate_url"] = f"/admin/sales/salesorder/{obj.pk}/eu-invoice/generate/"
                extra_context["eu_invoice_number"]       = obj.eu_invoice_number
                extra_context["order_source"]            = obj.source
                extra_context["order_number_for_invoice"] = obj.order_number or ""
            # Customer shipment notification button
            if can_change:
                try:
                    from config.models import NotificationSettings as _NS
                    _ns = _NS.get()
                    if not _notify_blocked(_ns, obj, "customer"):
                        extra_context["notify_customer_url"] = f"/admin/sales/salesorder/{obj.pk}/notify-customer/"
                        extra_context["notify_customer_auto"] = _ns.customer_notify_auto
                        extra_context["ship_notify_sent_at"] = obj.ship_notify_sent_at
                    if not _notify_blocked(_ns, obj, "order_confirm"):
                        extra_context["notify_order_confirm_url"] = f"/admin/sales/salesorder/{obj.pk}/notify-order-confirm/"
                        extra_context["order_confirm_sent_at"] = obj.order_confirm_sent_at
                except Exception:
                    pass
            # Auto-sync shipping fields from active shipment (GET only)
            if obj and request.method == "GET":
                _sync_order_from_active_shipment(obj)
            # 📦 Відправлення частинами — що вже поїхало й що лишилось (shipping/services/parcels.py)
            if obj and obj.pk:
                extra_context["parcels_info"] = _parcels_info(obj)
                extra_context["parcel_split"] = _parcel_split_link(obj)
            # Linked invoices panel
            if obj and obj.pk:
                try:
                    from django.db.models import Q as _Q
                    from shipping.models import Invoice as _Inv
                    extra_context["order_invoices"] = list(
                        _Inv.objects.filter(
                            _Q(sales_order=obj) | _Q(digikey_order_no=obj.order_number)
                        ).order_by("-invoice_number").values(
                            "pk", "invoice_number", "invoice_date",
                            "total_amount", "subtotal", "pdf_file",
                        )
                    )
                except Exception:
                    extra_context["order_invoices"] = []
        except Exception:
            pass
        return super().change_view(request, object_id, form_url, extra_context)
    
    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        held = getattr(obj, "_parcels_held", None)
        if held:
            from django.contrib import messages
            try:
                from shipping.services import parcels
                left = parcels.progress(obj).remainder_text()
            except Exception:
                left = ""
            messages.warning(request, f"📦 Замовлення лишилось «{obj.get_status_display()}»: ще не відправлено "
                                      f"{left or 'частину позицій'}. Воно закриється, коли поїде остання посилка; "
                                      f"залишок скасовано — зменште кількість у позиції.")

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        from django.contrib import messages
        for f in formset.forms:
            instance = getattr(f, 'instance', None)
            msg = getattr(instance, '_inventory_correction_msg', None)
            if msg:
                messages.warning(
                    request,
                    f'⚠️ Склад автоматично скориговано: {msg}',
                )

    def get_form(self, request, obj=None, **kwargs):
        """Підставляє збережений шлях із session або settings; динамічні джерела."""
        from django.conf import settings as _s
        form = super().get_form(request, obj, **kwargs)

        # Динамічний dropdown для поля source
        if "source" in form.base_fields:
            choices = source_choices(obj.source if obj is not None else "")
            if choices:
                form.base_fields["source"].widget = forms.Select(
                    choices=choices,
                    attrs={"style": "max-width:300px"},
                )

        # Пріоритет: session → settings.LOCAL_DOCS_BASE_PATH → ''
        saved = request.session.get('local_base_path', '')
        default = getattr(_s, 'LOCAL_DOCS_BASE_PATH', '')
        form.base_fields['local_base_path'].initial = saved or default

        return form
    
    # ── Колонки ────────────────────────────────────────────────────────────────

    def deadline_display(self, obj):
        """Дедлайн відправки з підсвіткою та днями залишилось"""
        if not obj.shipping_deadline:
            return format_html('<span style="color:#7d8590">—</span>')
        
        # Якщо вже відправлено - показати тільки дату
        if obj.shipped_at:
            return format_html(
                '<div style="font-size:12px;color:var(--text-muted)">{}</div>',
                obj.shipping_deadline.strftime('%d.%m.%Y')
            )
        
        # Розрахувати дні до дедлайну
        today = date.today()
        delta = (obj.shipping_deadline - today).days
        
        # Кольори залежно від термінів
        if delta < 0:
            # Прострочено
            color = '#f85149'
            bg = 'rgba(248,81,73,0.1)'
            icon = '🔴'
            text = f'Прострочено {abs(delta)}д'
        elif delta == 0:
            # Сьогодні
            color = '#e65100'
            bg = 'rgba(230,81,0,0.12)'
            icon = '⚠️'
            text = 'Сьогодні!'
        elif delta <= 2:
            # Критично (1-2 дні)
            color = '#e65100'
            bg = 'rgba(230,81,0,0.1)'
            icon = '⏰'
            text = f'Залишилось {delta}д'
        elif delta <= 5:
            # Увага (3-5 днів)
            color = '#58a6ff'
            bg = 'rgba(88,166,255,0.08)'
            icon = '📅'
            text = f'Залишилось {delta}д'
        else:
            # Нормально (>5 днів)
            color = '#3fb950'
            bg = 'rgba(63,185,80,0.08)'
            icon = '✅'
            text = f'Залишилось {delta}д'
        
        return format_html(
            '<div style="font-size:12px;line-height:1.5">'
            '<div style="color:var(--text);font-weight:700;font-family:monospace">{}</div>'
            '<div style="margin-top:3px;padding:2px 8px;border-radius:4px;'
            'background:{};color:{};font-size:11px;font-weight:700;display:inline-block">'
            '{} {}</div></div>',
            obj.shipping_deadline.strftime('%d.%m.%Y'),
            bg,
            color,
            icon,
            text
        )

    deadline_display.short_description = '📦 Дедлайн'
    deadline_display.admin_order_field = 'shipping_deadline'


    def customer_link_display(self, obj):
        """Посилання на клієнта в CRM з RFM статусом."""
        from django.utils.html import format_html
        from django.urls import reverse
        
        if not obj.email and not obj.client:
            return "—"

        from crm.models import Customer

        # Шукаємо клієнта: ключ → email → назва компанії; сторінка списку вже знайшла всіх (_prime_list)
        if hasattr(obj, "_crm_by_name"):
            customer = obj._crm_cust or obj._crm_by_name
        else:
            customer = None
            if obj.customer_key:
                customer = Customer.objects.filter(external_key=obj.customer_key).first()
            if not customer and obj.email:
                customer = Customer.objects.filter(email=obj.email).first()
            if not customer and obj.client:
                customer = Customer.objects.filter(name__iexact=obj.client).first()
        
        if not customer:
            return format_html(
                '<div style="opacity:0.6">{}<br><small>⚠️ Не в CRM</small></div>',
                obj.client or obj.email
            )
        
        # Отримуємо RFM з обробкою помилок
        try:
            rfm = customer.rfm_score()
            segment = rfm.get('segment', '👤 Customer')
        except Exception as e:
            # Якщо rfm_score() падає - показуємо просто ім'я
            return format_html(
                '<a href="{}" style="text-decoration:none;color:#64b5f6">'
                '<div style="font-weight:600">{}</div>'
                '<div style="font-size:10px;color:#999">⚠️ RFM error</div></a>',
                reverse('admin:crm_customer_change', args=[customer.pk]),
                customer.company or customer.name
            )

        icons = {
            '🏆 Champions': '🏆', '💎 Loyal': '💎', '⭐ Potential': '⭐',
            '🔄 Regular': '🔄', '😴 At Risk': '😴', '💤 Hibernating': '💤', '🆕 New': '🆕',
        }
        colors = {
            '🏆 Champions': '#4caf50', '💎 Loyal': '#2196f3', '⭐ Potential': '#ff9800',
            '🔄 Regular': '#9c27b0', '😴 At Risk': '#f44336', '💤 Hibernating': '#757575', '🆕 New': '#00bcd4',
        }

        url = reverse('admin:crm_customer_change', args=[customer.pk])
        display_name = customer.company or customer.name
        sub_name = customer.name if customer.company else ""

        return format_html(
            '<a href="{}" style="text-decoration:none;color:#64b5f6">'
            '<div style="font-weight:600">{}</div>'
            '{}'
            '<div style="font-size:10px;color:{}">{}</div></a>',
            url,
            display_name,
            format_html('<div style="font-size:11px;color:#9aafbe">{}</div>', sub_name) if sub_name else "",
            colors.get(segment, '#616161'),
            segment,
        )
    customer_link_display.short_description = "Клієнт"

    @admin.display(description="💳 Оплата й рахунок")
    def payment_invoice_panel(self, obj):
        """Як оплачує покупець і куди виставити рахунок (sales/payment_info.py — ті самі дані, що в листі
        «Нове замовлення»): спосіб · стан оплати, платіжна адреса з сайту, USt-IdNr, ПДВ, підсумок від сайту."""
        if not obj or not obj.pk:
            return "—"
        from .payment_info import COLORS, delivery_lines, invoice, payment, site_note
        pay, inv, note = payment(obj), invoice(obj), site_note(obj)
        if not pay and not inv["from_site"] and not note:
            return "—"            # DigiKey, ручні замовлення — без шуму
        parts = []
        if pay:
            parts.append(format_html('<div><b style="color:{}">💳 {}</b>{}</div>', COLORS[pay["tone"]], pay["text"],
                                     format_html(" · {}", pay["reference"]) if pay["reference"] else ""))
        else:
            parts.append(format_html('<div style="opacity:.7">{}</div>', "💳 Спосіб оплати не вказано"))
        rate = inv["vat_rate"]
        details = " · ".join(x for x in (f'USt-IdNr: {inv["vat_id"]}' if inv["vat_id"] else "", inv["email"],
                                          inv["phone"], f"ПДВ {rate.normalize():f} %" if rate is not None else "") if x)
        parts.append(format_html(
            '<div style="margin-top:4px">🧾 <b>{}</b> {}{}</div>',
            "Рахунок на:" if inv["from_site"] else "Рахунок (дані клієнта):", ", ".join(inv["lines"]) or "—",
            format_html('<div style="opacity:.8;font-size:12px">{}</div>', details) if details else ""))
        if inv["separate"]:
            parts.append(format_html('<div style="margin-top:4px">🚚 <b>{}</b> {}</div>', "Доставка на іншу адресу:",
                                     ", ".join(delivery_lines(obj))))
        if note:
            parts.append(format_html('<div style="margin-top:4px;opacity:.8;font-size:12px">📝 {}</div>', note))
        return format_html_join("", "{}", ((x,) for x in parts))

    def crm_link(self, obj):
        """Посилання на картку клієнта в CRM (для форми редагування)."""
        if not obj.pk:
            return "—"
        from crm.models import Customer
        customer = None
        if obj.customer_key:
            customer = Customer.objects.filter(external_key=obj.customer_key).first()
        if not customer and obj.email:
            customer = Customer.objects.filter(email=obj.email).first()
        if not customer and obj.client:
            customer = Customer.objects.filter(name__iexact=obj.client).first()
        if not customer:
            return format_html('<span style="color:var(--text-dim)">⚠️ Клієнта не знайдено в CRM</span>')
        url = reverse('admin:crm_customer_change', args=[customer.pk])
        name = customer.company or customer.name or customer.email or f"#{customer.pk}"
        return format_html(
            '<a href="{}" target="_blank" style="color:var(--link-fg);font-weight:600">'
            '👤 {}</a>',
            url, name,
        )
    crm_link.short_description = "Картка CRM"

    def order_date_fmt(self, obj):
        if not obj.order_date:
            return format_html('<span style="color:#999">—</span>')
        return format_html('<span style="white-space:nowrap">{}</span>',
                           obj.order_date.strftime("%d.%m.%Y"))
    order_date_fmt.short_description = "Дата"
    order_date_fmt.admin_order_field = "order_date"

    def country_display(self, obj):
        from config.country_utils import display_country
        return display_country(obj.addr_country or "", getattr(obj, "_country_fmt", None))
    country_display.short_description = "Країна"
    country_display.admin_order_field = "addr_country"

    def source_badge(self, obj):
        if not hasattr(self, '_source_map'):
            self._source_map = {
                s.slug: (s.color, s.name)
                for s in SalesSource.objects.all()
            }
        color, name = self._source_map.get(obj.source, ("#607d8b", obj.source))
        return format_html(
            '<span style="background:{};color:#fff;padding:2px 8px;border-radius:10px;'
            'font-size:11px;white-space:nowrap">{}</span>', color, name)
    source_badge.short_description = "Джерело"

    def status_badge(self, obj):
        colors = {"received": "#1565c0", "processing": "#e65100",
                  "shipped": "#2e7d32", "delivered": "#00695c", "cancelled": "#c62828"}
        color = colors.get(obj.status, "#757575")
        badge = format_html(
            '<span style="background:{};color:#fff;padding:3px 10px;border-radius:12px;'
            'font-size:11px;font-weight:bold;white-space:nowrap">{}</span>',
            color, obj.get_status_display())
        from .payment_info import COLORS, payment
        pay = payment(obj)
        if not pay:
            return badge
        return format_html('{}<div style="margin-top:4px;font-size:11px;font-weight:600;color:{};white-space:nowrap" '
                           'title="{}">💳 {}</div>', badge, COLORS[pay["tone"]], pay["reference"] or "Оплата", pay["text"])
    status_badge.short_description = "Статус"
    status_badge.admin_order_field = "status"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('lines__product')

    def items_count(self, obj):
        return len(obj.lines.all())
    items_count.short_description = "Поз."

    def items_summary(self, obj):
        lines = sorted(obj.lines.all(), key=lambda l: l.pk)
        if not lines:
            return mark_safe('<span style="opacity:.4">—</span>')
        parts = []
        for line in lines[:4]:
            sku = line.sku_raw or (line.product.sku if line.product else '?')
            q = line.qty
            qty_str = str(int(q)) if q == int(q) else str(q)
            parts.append(
                f'<span style="font-weight:700">{sku}</span>'
                f'<span style="opacity:.6">&nbsp;×{qty_str}</span>'
            )
        if len(lines) > 4:
            parts.append(f'<span style="opacity:.45">+{len(lines) - 4} ще</span>')
        html = '<br>'.join(parts)
        return mark_safe(f'<span style="font-size:12px;font-family:monospace;line-height:1.7">{html}</span>')
    items_summary.short_description = "Товари"

    def bom_status_summary(self, obj):
        """Короткий БОМ статус на картці замовлення."""
        try:
            from inventory.models import Product
            from inventory.utils import get_assembly_status

            lines = obj.lines.all()      # уже завантажені з товаром (get_queryset: prefetch lines__product)
            bom_lines = [l for l in lines if l.product and l.product.bom_type == Product.BomType.KEY]

            if not bom_lines:
                return mark_safe('<span style="opacity:.4">—</span>')

            # Перевірить всі BOM товари
            all_ok = True
            status_parts = []
            for line in bom_lines:
                status = get_assembly_status(line.product, int(line.qty or 1))
                if not status['can_assemble']:
                    all_ok = False
                    buildable = status.get('buildable', 0)
                    needed = int(line.qty or 1)
                    status_parts.append(f'<span style="color:#f44336">❌ {line.product.sku}: {buildable}/{needed}</span>')
                else:
                    status_parts.append(f'<span style="color:#4caf50">✅ {line.product.sku}: {int(line.qty or 1)} шт.</span>')

            html = '<br>'.join(status_parts)
            return mark_safe(f'<span style="font-size:12px;line-height:1.7">{html}</span>')
        except Exception:
            return mark_safe('<span style="opacity:.4">—</span>')
    bom_status_summary.short_description = "🔧 БОМ"

    def order_total(self, obj):
        """Показує суму з валютою."""
        try:
            total = _lines_total(obj)
        except Exception:
            total = None
        
        if not total:
            return "—"
        
        # Визначаємо символ валюти
        currency_symbols = {
            'USD': '$',
            'EUR': '€',
            'GBP': '£',
        }
        symbol = currency_symbols.get(obj.currency, obj.currency or '€')
        
        return format_html('<b>{}{}</b>', symbol, f"{float(total):.2f}")
    order_total.short_description = "Сума"

    def shipped_badge(self, obj):
        if obj.shipped_at:
            return format_html('<span style="color:#2e7d32;font-weight:700;white-space:nowrap">✅ {}</span>',
                               obj.shipped_at.strftime("%d.%m.%Y"))
        return format_html('<span style="color:#e65100;font-weight:700;white-space:nowrap">⏳ Очікує</span>')
    shipped_badge.short_description = "Відправлено"
    shipped_badge.admin_order_field = "shipped_at"

    @admin.display(description="⭐")
    def flag_col(self, obj):
        icon = '⭐' if obj.is_flagged else '☆'
        if not getattr(self, '_list_can_change', True):          # лише перегляд — позначка без кнопки
            return format_html('<span style="color:#FFB300;font-size:16px" title="{}">⭐</span>',
                               'Позначено як важливе') if obj.is_flagged else ''
        return format_html(
            '<button class="sv-flag-btn {}" data-pk="{}" onclick="svFlagOrder({});return false" '
            'style="background:none;border:none;cursor:pointer;font-size:16px;padding:0 2px;'
            'color:{}" title="{}">{}</button>',
            'sv-flagged' if obj.is_flagged else '', obj.pk, obj.pk,
            '#FFB300' if obj.is_flagged else 'var(--text-dim)',
            'Зняти позначку' if obj.is_flagged else 'Позначити як важливе', icon,
        )

    @admin.display(description="📝 Нотатка")
    def note_col(self, obj):
        if not obj.internal_note:
            return format_html('<span style="color:var(--text-dim);font-size:11px">—</span>')
        truncated = obj.internal_note[:40] + ('…' if len(obj.internal_note) > 40 else '')
        return format_html('<span style="font-size:11px" title="{}">{}</span>',
                           obj.internal_note, truncated)

    def stock_warning(self, obj):
        from django.utils.safestring import mark_safe
        from inventory.models import Product
        from inventory.utils import get_assembly_status

        # Use batch-fetched cache from changelist_view (0 extra queries)
        lines_data = []
        if hasattr(self, '_stock_cache'):
            lines_data = self._stock_cache.get(str(obj.pk), [])

        if not lines_data:
            return format_html('<span style="color:var(--text-dim);font-size:11px">—</span>')

        is_shipped = bool(obj.shipped_at)
        cells = []

        for item in lines_data:
            stock = item['stock']
            need  = item['need']
            after = stock - need  # negative means deficit

            if is_shipped:
                # After shipment: show current stock (already deducted)
                cells.append(
                    f'<span style="color:var(--text-dim);font-size:11px">{stock}</span>'
                )
            elif stock >= need:
                cells.append(
                    f'<span style="color:var(--ok);font-weight:600;font-size:12px">{stock}</span>'
                    f'<span style="color:var(--text-dim);font-size:10px">/{after}</span>'
                )
            elif stock > 0:
                cells.append(
                    f'<span style="color:var(--warn,#ff9800);font-weight:600;font-size:12px">{stock}</span>'
                    f'<span style="color:var(--err);font-size:10px">/{after}</span>'
                )
            else:
                cells.append(
                    f'<span style="color:var(--err);font-weight:600;font-size:12px">0</span>'
                    f'<span style="color:var(--err);font-size:10px">/−{need}</span>'
                )

        # Додати БОМ інформацію
        try:
            lines = obj.lines.all()      # уже завантажені з товаром
            bom_lines = [l for l in lines if l.product and l.product.bom_type == Product.BomType.KEY]
            if bom_lines:
                bom_parts = []
                for line in bom_lines:
                    status = get_assembly_status(line.product, int(line.qty or 1))
                    if status['can_assemble']:
                        bom_parts.append(f"✅ {int(line.qty or 1)}")
                    else:
                        buildable = status.get('buildable', 0)
                        bom_parts.append(f"❌ {buildable}/{int(line.qty or 1)}")
                cells.append(f'<span style="font-size:11px">🔧 {", ".join(bom_parts)}</span>')
        except Exception:
            pass

        sep = '<span style="color:var(--text-dim);margin:0 2px">·</span>'
        return mark_safe(sep.join(cells))
    stock_warning.short_description = "Склад зараз/залишок"

    def customer_link(self, obj):
        if not obj.customer:
            return "—"
        from django.urls import reverse
        url = reverse("admin:crm_customer_change", args=[obj.customer.pk])
        return format_html('<a href="{}">👤 {}</a>', url, obj.customer.name)
    customer_link.short_description = "Клієнт CRM"

    # ── Кнопки етикеток у списку ───────────────────────────────────────────────

    def label_buttons_list(self, obj):
        from django.conf import settings
        from labels_app.views import label_kinds
        # тека етикеток і вид шаблону — один раз на сторінку (_prime_list); раніше — перелік теки на кожну позицію
        info = getattr(obj, "_label_info", None)
        if info is None:
            labels_dir = Path(getattr(settings, 'LABELS_DIR', Path(settings.BASE_DIR) / 'labels'))
            stems = [f.stem.upper() for f in labels_dir.glob('*.dymo')]
            kinds = {}
        else:
            labels_dir, stems, kinds = info
        buttons = []
        for line in obj.lines.all():
            # етикетка — для артикула, який замовили (DigiKey: Supplier SKU може відрізнятись від товару), як у картках
            sku = _label_sku(line)
            qty = int(line.qty or 1)
            if not sku:
                continue
            found = _has_label_file(stems, sku)
            kind = kinds[sku] if sku in kinds else label_kinds([sku])[sku]
            if found or kind:
                # клік / правий клік — labels/_label_actions.html (підключено в salesorder_changelist.html);
                # файлу в базі немає — етикетка з шаблону: інший колір і 🧩
                buttons.append(format_html(
                    '<button type="button" data-svl="{}" data-sku="{}" data-qty="{}" data-order="{}" data-file="{}" '
                    'data-svl-act="print" title="{} · правий клік — меню: з бази / згенерувати" '
                    'style="display:inline-block;margin:2px;background:{};color:#fff;border:none;'
                    'padding:3px 8px;border-radius:6px;font-size:11px;cursor:pointer;'
                    'white-space:nowrap">🖨️ {}{}</button>', kind, sku, qty, obj.pk, '1' if found else '',
                    '📄 файл з бази' if found else '🧩 з шаблону — файлу в базі немає',
                    '#1976d2' if found else '#455a64', sku, '' if found else ' 🧩'))
            else:
                buttons.append(
                    f'<span style="display:inline-block;margin:2px;background:#bdbdbd;color:#fff;'
                    f'padding:3px 8px;border-radius:6px;font-size:11px;white-space:nowrap" '
                    f'title="Пошук: {escape(str(labels_dir))} | SKU={escape(repr(sku))}">❌ {escape(sku)}</span>')
        return mark_safe("".join(buttons)) if buttons else format_html('<span style="color:#999">—</span>')
    label_buttons_list.short_description = "🏷️ Етикетки"

    # ── Детальний блок етикеток ────────────────────────────────────────────────

    def label_buttons_detail(self, obj):
        from pathlib import Path
        from django.conf import settings
        from django.template.loader import render_to_string
        from labels_app.views import KIND_TITLES, label_context, label_kinds, uses_template
        import re as _re

        if not obj.pk:
            return mark_safe('<em style="color:#607d8b">Збережіть замовлення</em>')

        label_ctx = label_context()
        source = label_ctx['label_source']
        labels_dir = Path(getattr(settings, 'LABELS_DIR', Path(settings.BASE_DIR) / 'labels'))
        rows = []
        inputs_js = []

        for line in obj.lines.all():
            # етикетка — для артикула, який замовили (DigiKey: Supplier SKU може відрізнятись від товару)
            sku = (line.sku_raw or '').strip() or (line.product.sku if line.product else '')
            name = line.product.name if line.product else (line.sku_raw or '—')
            qty = int(line.qty or 1)
            if not sku:
                continue
            sku = sku.strip().replace('\u2013', '-').replace('\u2014', '-').replace('\u2010', '-').replace('\u2011', '-')
            sku_up = sku.upper()
            # safe ID: тільки [a-z0-9_]
            sku_id = _re.sub(r'[^a-z0-9]', '_', sku.lower())

            label_path = None
            for f in labels_dir.glob('*.dymo'):
                s = f.stem.upper()
                if s == sku_up:
                    label_path = f
                    break
                if label_path is None and s.startswith(sku_up) and len(s) > len(sku_up) and s[len(sku_up)] in (' ', '_'):
                    label_path = f

            kind = label_kinds([sku])[sku]
            if label_path or kind:
                # клік — як у «Звідки брати етикетку DYMO», правий клік — меню (labels/_label_actions.html)
                print_btn = format_html(
                    '<button type="button" data-svl="{}" data-sku="{}" data-qty="{}" data-order="{}" data-file="{}" '
                    'data-svl-act="print" title="Правий клік — меню: з бази / згенерувати" '
                    'style="background:#1976d2;color:#fff;padding:7px 14px;border:none;'
                    'border-radius:7px;cursor:pointer;font-weight:bold;font-size:13px">'
                    '🖨️ Друкувати ({} шт.)</button>', kind, sku, qty, obj.pk, '1' if label_path else '', qty)
                upload_btn = (
                    f'<button type="button" onclick="document.getElementById(\'dfi_{sku_id}\').click()" '
                    f'style="background:var(--bg-hover,#1e2d40);color:var(--text,#c9d8e4);'
                    f'border:1px solid var(--border-color,#333);padding:7px 14px;'
                    f'border-radius:7px;cursor:pointer;font-size:13px;margin-left:8px">'
                    f'{"🔄 Оновити етикетку" if label_path else "📎 Додати файл"}</button>'
                )
                notes = []
                if uses_template(kind, bool(label_path), source):
                    notes.append('🧩 з шаблону ' + KIND_TITLES.get(kind, 'товару'))
                if label_path:
                    notes.append(f'📄 у базі: {label_path.name}')
                status = f'<span style="color:#4caf50;font-size:12px;margin-left:8px">✅ {" · ".join(notes)}</span>'
                actions = print_btn + upload_btn + status
            else:
                upload_btn = (
                    f'<button type="button" onclick="document.getElementById(\'dfi_{sku_id}\').click()" '
                    f'style="background:#388e3c;color:#fff;border:none;padding:7px 14px;'
                    f'border-radius:7px;cursor:pointer;font-size:13px;font-weight:bold">'
                    f'📎 Додати етикетку</button>'
                )
                status = f'<span style="color:#f44336;font-size:12px;margin-left:8px">❌ {sku}.dymo відсутній</span>'
                actions = upload_btn + status

            # прихований file input + авто-завантаження по change
            hidden_input = (
                f'<input type="file" id="dfi_{sku_id}" accept=".dymo" style="display:none" '
                f'data-sku="{sku}">'
            )
            result_div = f'<div id="dres_{sku_id}" style="font-size:12px;margin-top:4px"></div>'

            rows.append(
                f'<tr style="border-bottom:1px solid rgba(128,128,128,0.15)">'
                f'<td style="padding:10px;font-weight:bold">{sku}</td>'
                f'<td style="padding:10px;opacity:0.85">{name}</td>'
                f'<td style="padding:10px;text-align:center;font-weight:bold">{qty}</td>'
                f'<td style="padding:10px">{actions}{hidden_input}{result_div}</td>'
                f'</tr>'
            )

        if not rows:
            return mark_safe('<p style="color:#999">Немає позицій</p>')

        html = (
            '<table style="border-collapse:collapse;width:100%;'
            'border-radius:8px;overflow:hidden;border:1px solid rgba(128,128,128,0.2)">'
            '<thead><tr style="background:rgba(21,101,192,0.85);color:#e3f2fd">'
            '<th style="padding:10px;text-align:left">SKU</th>'
            '<th style="padding:10px;text-align:left">Назва</th>'
            '<th style="padding:10px;text-align:center">К-сть</th>'
            '<th style="padding:10px;text-align:left">Дія</th>'
            '</tr></thead><tbody>' + ''.join(rows) + '</tbody></table>'
            '<div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">'
            + format_html(
                '<button type="button" data-svl="order" data-order="{}" data-sku="{}" data-svl-act="print" '
                'title="Номер замовлення, країна доставки й усі артикули з кількістю · правий клік — меню" '
                'style="background:#1976d2;color:#fff;border:none;padding:8px 18px;'
                'border-radius:7px;cursor:pointer;font-size:13px;font-weight:600">'
                '🏷️ Етикетка замовлення</button>', obj.pk, obj.order_number) +
            '<button type="button" onclick="svShowAllLabels()" '
            'style="background:var(--bg-hover,#1e2d40);color:var(--text,#c9d8e4);'
            'border:1px solid var(--border-color,#333);padding:8px 18px;'
            'border-radius:7px;cursor:pointer;font-size:13px;font-weight:600">'
            '📂 Переглянути всі етикетки</button>'
            '</div>'
        )
        return mark_safe(html + render_to_string('labels/_label_actions.html', label_ctx))
    label_buttons_detail.short_description = "Друк та завантаження етикеток"


    # ── Склад ──────────────────────────────────────────────────────────────────

    def stock_summary(self, obj):
        return self._stock_summary(obj, editable=True)
    stock_summary.short_description = "📦 Залишки на складі"

    def stock_summary_view(self, obj):
        """Склад для того, хто замовлення лише переглядає: без «📌 Товар — цьому замовленню першим»."""
        return self._stock_summary(obj, editable=False)
    stock_summary_view.short_description = "📦 Залишки на складі"

    @staticmethod
    def _stock_first_html(obj, editable):
        """«📌 Товар — цьому замовленню першим» (stock.queue_key): лише коли товару на всіх не вистачає."""
        from django.utils import timezone
        pinned = obj.stock_first_at
        if pinned:
            text = format_html('📌 Товар — цьому замовленню першим (з {})',
                               timezone.localtime(pinned).strftime('%d.%m.%Y %H:%M'))
        else:
            text = format_html('Черга: дедлайн відправки → дата замовлення. Віддати товар цьому замовленню '
                               'раніше за інші?')
        button = ''
        if editable:
            button = format_html(
                '<button type="button" class="sv-stock-first" data-pk="{}" data-on="{}" '
                'onclick="svStockFirst(this)" style="margin-left:10px;padding:5px 12px;border-radius:6px;'
                'border:1px solid #1976d2;background:{};color:{};cursor:pointer;font-size:12px;font-weight:600">'
                '{}</button>'
                '<script>window.svStockFirst=window.svStockFirst||function(b){{'
                'var on=b.dataset.on==="1";if(!confirm(on?"Зняти 📌? Замовлення повернеться в чергу за дедлайном.":'
                '"📌 Віддати товар цьому замовленню першим? Інші замовлення з цим товаром можуть чекати поставку."))return;'
                'var t=document.querySelector("[name=csrfmiddlewaretoken]");b.disabled=true;'
                'fetch("/admin/sales/salesorder/"+b.dataset.pk+"/stock-first/",{{method:"POST",credentials:"same-origin",'
                'headers:{{"X-CSRFToken":t?t.value:"","Content-Type":"application/json"}},body:JSON.stringify({{on:!on}})}})'
                '.then(function(r){{return r.json()}}).then(function(d){{if(d.ok){{location.reload()}}else{{'
                'b.disabled=false;alert(d.error||"Не вдалося")}}}}).catch(function(){{b.disabled=false}})}}</script>',
                obj.pk, "1" if pinned else "0",
                "#1976d2" if pinned else "transparent", "#fff" if pinned else "#1976d2",
                "✕ Зняти 📌" if pinned else "📌 Віддати товар першим")
        return format_html('<div style="margin:0 0 12px;padding:8px 12px;border-radius:6px;font-size:12px;'
                           'background:rgba(25,118,210,.08);border:1px solid rgba(25,118,210,.3)">{}{}</div>',
                           text, button)

    def _stock_summary(self, obj, editable=True):
        from inventory.services import stock as stock_service
        if not obj.pk:
            return mark_safe('<em style="color:#607d8b">Збережіть замовлення</em>')
        lines = obj.lines.all()
        if not lines:
            return "Немає позицій"
        # доступно + те, що вже взяло це замовлення (його списання / резерв не рахуються як нестача);
        # товару на всі незакриті замовлення не вистачає — за чергою (stock.lines_cover)
        cover = stock_service.order_lines_cover(obj)
        rows, has_problems, queued, to_build = [], False, False, False
        for line in lines:
            sku = escape(line.product.sku if line.product else line.sku_raw)
            name = escape(line.product.name if line.product else "— SKU не знайдено —")
            needed = float(line.qty or 0)
            qnote = ""
            if line.product:
                c = cover.get(line.pk, {})
                stock = float(c.get("free", 0))
                needed = float(c.get("need", needed))
                if c.get("queue"):
                    queued = True
                    qnote = _queue_html(c["queue"])
                if c.get("bom"):
                    # виріб є, але бракує компонента BOM (кабель для антени) — зібрати / відправити не вийде
                    queued = has_problems = True
                    qnote += _bom_html(c["bom"])
                if stock <= 0:
                    s = "🚫 НЕМАЄ"
                    row_style = "border-left:4px solid #f44336"
                    tc = "#f44336"
                    has_problems = True
                elif stock < needed:
                    s = f"⚠️ {int(stock)} / треба {int(needed)}"
                    row_style = "border-left:4px solid #ff9800"
                    tc = "#ff9800"
                    q = c.get("queue") or {}
                    if q.get("build") and not q.get("wait") and not c.get("bom"):
                        # 🏭 чого бракує — збирається з компонентів (inventory/services/assembly.py)
                        row_style = "border-left:4px solid #1e88e5"
                        to_build = True
                    else:
                        has_problems = True
                else:
                    s = f"✅ {int(stock)} шт."
                    row_style = "border-left:4px solid #4caf50"
                    tc = "#4caf50"
            else:
                s = "⚠️ Не в базі"
                row_style = "border-left:4px solid #ff9800"
                tc = "#ff9800"

            rows.append(
                f"<tr style='{row_style}'>"
                f"<td style='padding:10px;font-weight:bold'>{sku}</td>"
                f"<td style='padding:10px'>{name}</td>"
                f"<td style='padding:10px;text-align:center'>{int(needed)}</td>"
                f"<td style='padding:10px;color:{tc};font-weight:bold'>{s}{qnote}</td></tr>"
            )

        summary_icon = "⚠️" if has_problems else ("🔧" if to_build else "✅")
        summary_text = ("Є проблеми з наявністю!" if has_problems else
                        "Частину треба зібрати — компонентів вистачає" if to_build else "Всі товари є на складі")
        summary_color = "#f44336" if has_problems else ("#1e88e5" if to_build else "#4caf50")
        first = self._stock_first_html(obj, editable) if (queued or obj.stock_first_at) else ""

        return mark_safe(
            f'<div style="border-left:4px solid {summary_color};padding:10px 16px;'
            f'margin-bottom:12px;border-radius:4px;font-weight:bold;'
            f'color:{summary_color}">'
            f'{summary_icon} {summary_text}</div>'
            + first +
            '<table style="border-collapse:collapse;width:100%;'
            'border-radius:8px;overflow:hidden;border:1px solid rgba(128,128,128,0.2)">'
            '<thead><tr style="background:rgba(55,71,79,0.9);color:#eceff1">'
            '<th style="padding:10px;text-align:left">SKU</th>'
            '<th style="padding:10px;text-align:left">Назва</th>'
            '<th style="padding:10px;text-align:center">Потрібно</th>'
            '<th style="padding:10px;text-align:left">Склад</th>'
            '</tr></thead>'
            '<tbody style="background:transparent">'
            + "".join(rows) +
            '</tbody></table>'
        )

    def bom_assembly_status(self, obj):
        """Показує статус БОМ: чи можна зібрати товари в замовленні."""
        try:
            from inventory.utils import get_bom_analysis, get_assembly_status
            from inventory.models import Product

            if not obj.pk:
                return mark_safe('<em style="color:#607d8b">Збережіть замовлення</em>')

            lines = obj.lines.all().select_related('product')
            bom_lines = [l for l in lines if l.product and l.product.bom_type == Product.BomType.KEY]

            if not bom_lines:
                return mark_safe('<em style="color:#607d8b">Замовлення не містить товарів з БОМ</em>')

            rows = []
            any_issues = False

            for line in bom_lines:
                product = line.product
                qty = int(line.qty or 1)

                status = get_assembly_status(product, qty)
                analysis = get_bom_analysis(product)

                if status['can_assemble']:
                    icon = "✅"
                    color = "#4caf50"
                    border = "4px solid #4caf50"
                    msg = f"Можна зібрати: {qty} шт. (макс: {status['buildable']} шт.)"
                else:
                    icon = "❌"
                    color = "#f44336"
                    border = "4px solid #f44336"
                    msg = status['reason']
                    any_issues = True

                # Деталь компонентів
                comp_details = ""
                if analysis['has_bom']:
                    comp_rows = []
                    for comp_info in analysis['components']:
                        comp_sku = comp_info['product'].sku
                        after = comp_info['buildable'] if 'buildable' in comp_info else int(comp_info['stock'] / comp_info['qty_per'])
                        qty_per = int(comp_info['qty_per']) if comp_info['qty_per'] == int(comp_info['qty_per']) else comp_info['qty_per']
                        comp_rows.append(
                            f"<div style='padding:4px 0;font-size:11px;color:var(--text-muted,#9aafbe)'>"
                            f"  {comp_sku}: {int(comp_info['stock'])} шт. "
                            f"({qty_per} шт/одиниця) → макс {after} шт. зібрати"
                            f"</div>"
                        )
                    comp_details = "".join(comp_rows)

                rows.append(
                    f"<div style='border-left:{border};padding:12px;margin-bottom:8px;border-radius:4px'>"
                    f"<div style='font-weight:bold;color:{color};margin-bottom:6px'>"
                    f"{icon} {product.sku}: {msg}"
                    f"</div>"
                    f"{comp_details}"
                    f"</div>"
                )

            summary_icon = "⚠️" if any_issues else "✅"
            summary_text = "Є проблеми з БОМ!" if any_issues else "БОМ готово до збирання"
            summary_color = "#f44336" if any_issues else "#4caf50"

            return mark_safe(
                f'<div style="border-left:4px solid {summary_color};padding:10px 16px;'
                f'margin-bottom:12px;border-radius:4px;font-weight:bold;'
                f'color:{summary_color}">'
                f'{summary_icon} {summary_text}</div>'
                + "".join(rows)
            )
        except Exception as e:
            import logging
            import traceback
            logging.error(f"BOM assembly status error for order {obj.pk}: {e}\n{traceback.format_exc()}")
            return mark_safe(f'<em style="color:#f44336">❌ Помилка при обчисленні БОМ: {str(e)[:100]}</em>')

    bom_assembly_status.short_description = "🔧 БОМ: готовність до збирання"

    # ══════════════════════════════════════════════════════════════════════════
    # MANUAL IMPORT EXCEL
    # ══════════════════════════════════════════════════════════════════════════
    
    change_list_template = 'admin/sales/salesorder_changelist.html'
    change_form_template = 'admin/sales/salesorder_change_form.html'

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        mapping = {
            '_prefill_client':          'client',
            '_prefill_contact_name':    'contact_name',
            '_prefill_email':           'email',
            '_prefill_phone':           'phone',
            '_prefill_addr_street':     'addr_street',
            '_prefill_addr_city':       'addr_city',
            '_prefill_addr_zip':        'addr_zip',
            '_prefill_addr_state':      'addr_state',
            '_prefill_addr_country':    'addr_country',
            '_prefill_shipping_address':'shipping_address',
        }
        for param, field in mapping.items():
            val = request.GET.get(param)
            if val:
                initial[field] = val
        return initial

    def get_urls(self):
        """Додаємо URL для manual import, завантаження документів та PDF-генерації."""
        urls = super().get_urls()
        custom_urls = [
            path('import-excel/',
                 self.admin_site.admin_view(self.import_excel_view),
                 name='sales_salesorder_import'),
            path('<int:pk>/upload-docs/',
                 self.admin_site.admin_view(self.upload_docs_view),
                 name='sales_salesorder_upload_docs'),
            path('<int:pk>/shop-bridge/',
                 self.admin_site.admin_view(self.shop_bridge_action_view),
                 name='sales_salesorder_shop_bridge'),
            path('check-local-path/',
                 self.admin_site.admin_view(self.check_local_path_view),
                 name='sales_salesorder_check_local_path'),
            # PDF document generators (download + ?action=save)
            path('<int:pk>/doc/packing-list/',
                 self.admin_site.admin_view(self._doc_packing_list),
                 name='sales_salesorder_doc_packing_list'),
            path('<int:pk>/doc/proforma/',
                 self.admin_site.admin_view(self._doc_proforma),
                 name='sales_salesorder_doc_proforma'),
            path('<int:pk>/doc/order-confirmation/',
                 self.admin_site.admin_view(self._doc_order_confirmation),
                 name='sales_salesorder_doc_order_confirmation'),
            path('<int:pk>/doc/customs/',
                 self.admin_site.admin_view(self._doc_customs),
                 name='sales_salesorder_doc_customs'),
            # Delete uploaded document
            path('<int:pk>/doc/delete/',
                 self.admin_site.admin_view(self.delete_doc_view),
                 name='sales_salesorder_delete_doc'),
            # AJAX: refresh documents panel
            path('<int:pk>/doc/list/',
                 self.admin_site.admin_view(self.doc_list_view),
                 name='sales_salesorder_doc_list'),
            # AJAX: card expand panel (docs + autodoc + packaging)
            path('<int:pk>/card-expand/',
                 self.admin_site.admin_view(self.card_expand_view),
                 name='sales_salesorder_card_expand'),
            # AJAX: flag toggle + note save
            path('<int:pk>/flag/',
                 self.admin_site.admin_view(self.flag_order_view),
                 name='sales_salesorder_flag'),
            path('<int:pk>/note/',
                 self.admin_site.admin_view(self.set_note_view),
                 name='sales_salesorder_note'),
            # AJAX: inventory sync (GET=preview, POST=apply)
            path('<int:pk>/sync-inventory/',
                 self.admin_site.admin_view(self.sync_inventory_view),
                 name='sales_salesorder_sync_inventory'),
            # DigiKey: fetch tracking number from Marketplace API
            path('<int:pk>/digikey-fetch-tracking/',
                 self.admin_site.admin_view(self.digikey_fetch_tracking_view),
                 name='sales_salesorder_digikey_fetch_tracking'),
            # Push tracking to Shipment record
            path('<int:pk>/push-to-shipping/',
                 self.admin_site.admin_view(self.push_to_shipping_view),
                 name='sales_salesorder_push_to_shipping'),
            # EU Invoice: suggest next number + generate PDF
            # Save EU/Shipping invoice PDF to order docs folder
            path('<int:pk>/doc/invoice-save/',
                 self.admin_site.admin_view(self.doc_invoice_save_view),
                 name='sales_salesorder_doc_invoice_save'),
            path('<int:pk>/eu-invoice/suggest/',
                 self.admin_site.admin_view(self.eu_invoice_suggest_view),
                 name='sales_salesorder_eu_invoice_suggest'),
            path('<int:pk>/eu-invoice/generate/',
                 self.admin_site.admin_view(self.eu_invoice_generate_view),
                 name='sales_salesorder_eu_invoice_generate'),
            # Customer shipment notification
            path('<int:pk>/notify-customer/',
                 self.admin_site.admin_view(self.notify_customer_view),
                 name='sales_salesorder_notify_customer'),
            # Customer order confirmation notification
            path('<int:pk>/notify-order-confirm/',
                 self.admin_site.admin_view(self.notify_order_confirm_view),
                 name='sales_salesorder_notify_order_confirm'),
            # DigiKey Messages (per-order)
            path('<int:pk>/digikey-messages/',
                 self.admin_site.admin_view(self.digikey_messages_view),
                 name='sales_salesorder_digikey_messages'),
            path('<int:pk>/digikey-messages/<str:topic_id>/reply/',
                 self.admin_site.admin_view(self.digikey_messages_reply_view),
                 name='sales_salesorder_digikey_messages_reply'),
            path('<int:pk>/digikey-messages/new-topic/',
                 self.admin_site.admin_view(self.digikey_messages_new_topic_view),
                 name='sales_salesorder_digikey_messages_new_topic'),
            path('<int:pk>/digikey-messages/forward/',
                 self.admin_site.admin_view(self.digikey_messages_forward_view),
                 name='sales_salesorder_digikey_messages_forward'),
            # AJAX: stock availability check (returns JSON per line)
            path('<int:pk>/stock-avail/',
                 self.admin_site.admin_view(self.stock_avail_view),
                 name='sales_salesorder_stock_avail'),
            # 📌 Товар — цьому замовленню першим (черга на товар, stock.queue_key)
            path('<int:pk>/stock-first/',
                 self.admin_site.admin_view(self.stock_first_view),
                 name='sales_salesorder_stock_first'),
        ]
        return custom_urls + urls

    def stock_avail_view(self, request, pk):
        """AJAX GET: stock availability + active PO info per line (batch queries)."""
        from django.http import JsonResponse
        from inventory.models import InventoryTransaction, PurchaseOrderLine as _POLine
        order = get_object_or_404(SalesOrder, pk=pk)
        lines = list(order.lines.select_related('product').all())
        if not lines:
            return JsonResponse({'ok': True, 'lines': [], 'ok_count': 0, 'bad_count': 0})

        product_ids = [l.product_id for l in lines if l.product_id]

        # Доступно для позиції = доступно на складі + те, що вже взяло це замовлення (stock service)
        from inventory.services import stock as stock_service
        cover = stock_service.order_lines_cover(order)
        line_free = {pk: max(0, int(c["free"])) for pk, c in cover.items()}

        # Batch active PO query — aggregate ordered qty + earliest expected_date per product
        po_map = {}  # product_id → {qty_ordered, expected_date}
        if product_ids:
            for row in (
                _POLine.objects
                .filter(product_id__in=product_ids, purchase_order__status='ordered')
                .values('product_id', 'purchase_order__expected_date', 'qty_ordered')
            ):
                pid = row['product_id']
                ed  = row['purchase_order__expected_date']
                qty = float(row['qty_ordered'] or 0)
                if pid not in po_map:
                    po_map[pid] = {'qty_ordered': qty, 'expected_date': ed}
                else:
                    po_map[pid]['qty_ordered'] += qty
                    # keep the latest expected date (worst-case delivery)
                    cur_ed = po_map[pid]['expected_date']
                    if ed is not None and (cur_ed is None or ed > cur_ed):
                        po_map[pid]['expected_date'] = ed

        result = []
        ok_count = bad_count = 0
        from inventory.models import Product
        from inventory.utils import get_assembly_status

        for line in lines:
            if not line.product_id:
                bad_count += 1
                result.append({
                    'sku': line.sku_raw or '?', 'name': '—', 'product_pk': None,
                    'needed': int(line.qty or 0), 'stock': 0, 'status': 'missing', 'short': 0,
                    'po_qty': 0, 'po_date': '', 'bom_status': '',
                })
                continue
            p = line.product
            stock  = line_free.get(line.pk, 0)
            needed = int(line.qty or 0)
            short  = max(0, needed - stock)
            if stock >= needed:
                status = 'ok';  ok_count += 1
            elif stock > 0:
                status = 'low'; bad_count += 1
            else:
                status = 'empty'; bad_count += 1

            po_info = po_map.get(p.pk, {})
            po_qty  = int(po_info.get('qty_ordered') or 0)
            po_ed   = po_info.get('expected_date')

            # Додати БОМ статус та компоненти
            bom_status = ''
            bom_components = []
            if p.bom_type == Product.BomType.KEY:
                try:
                    from inventory.utils import get_bom_analysis
                    asm_status = get_assembly_status(p, needed)
                    analysis = get_bom_analysis(p)

                    if asm_status['can_assemble']:
                        bom_status = f"✅ {needed}"
                    else:
                        buildable = asm_status.get('buildable', 0)
                        bom_status = f"❌ {buildable}/{needed}"

                    # Додати компоненти
                    if analysis['has_bom']:
                        for comp_info in analysis['components']:
                            comp = comp_info['product']
                            comp_stock = int(comp_info['stock'])
                            comp_buildable = comp_info['buildable']
                            qty_per = int(comp_info['qty_per']) if comp_info['qty_per'] == int(comp_info['qty_per']) else comp_info['qty_per']
                            bom_components.append({
                                'sku': comp.sku,
                                'stock': comp_stock,
                                'qty_per': qty_per,
                                'buildable': comp_buildable,
                            })
                except Exception:
                    bom_status = ''

            q = (cover.get(line.pk) or {}).get('queue')
            result.append({
                'sku': p.sku, 'name': p.name, 'product_pk': p.pk,
                'needed': needed, 'stock': stock, 'status': status, 'short': short,
                'po_qty': po_qty,
                'po_date': po_ed.strftime('%d.%m.%Y') if po_ed else '',
                'bom_status': bom_status,
                'bom_components': bom_components,
                # 🔢 черга: товару на всі незакриті замовлення не вистачає (stock.lines_cover)
                'queue': ({'r': q['rank'], 'n': q['of'], 'pin': q['pinned'], 'pool': int(q['pool']),
                           'total': int(q['total']), 'short': int(q['short']), 'wait': int(q['wait'])}
                          if q else None),
            })
        return JsonResponse({'ok': True, 'lines': result,
                             'ok_count': ok_count, 'bad_count': bad_count})

    def _list_edit_refused(self, request, order=None):
        """Дії, що змінюють замовлення (⭐ і 📝 у списку, документи, синхронізація складу, трекінг, рахунок EU,
        повідомлення DigiKey): лише POST (з CSRF) і з правом змінювати — інакше JSON 405 / 403."""
        from django.http import JsonResponse
        if request.method != 'POST':
            response = JsonResponse({'ok': False, 'error': 'Потрібен POST'}, status=405)
            response['Allow'] = 'POST'
            return response
        if order is not None and not self.has_change_permission(request, order):
            return JsonResponse({'ok': False, 'error': 'Немає права змінювати замовлення'}, status=403)
        return None

    def _order_to_change(self, request, pk, **lookup):
        """(замовлення, None) для дії, що його змінює, або (None, відмова _list_edit_refused); немає замовлення — 404.
        Метод перевіряється до пошуку замовлення, право — на знайдене замовлення."""
        refused = self._list_edit_refused(request)
        if refused is not None:
            return None, refused
        order = get_object_or_404(SalesOrder, pk=pk, **lookup)
        refused = self._list_edit_refused(request, order)
        return (None, refused) if refused is not None else (order, None)

    def stock_first_view(self, request, pk):
        """POST {on: true|false}: «📌 Товар — цьому замовленню першим» — коли товару на всі незакриті замовлення не
        вистачає, це замовлення отримує його раніше за чергу за дедлайном (stock.queue_key). Склад не рухає.
        Лише POST і з правом змінювати замовлення (_order_to_change)."""
        from django.http import JsonResponse
        from django.utils import timezone
        import json as _json
        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        try:
            data = _json.loads(request.body or b'{}')
        except ValueError:
            data = {}
        on = bool(data.get('on', not order.stock_first_at))
        if on != bool(order.stock_first_at):
            order.stock_first_at = timezone.now() if on else None
            order.save(update_fields=['stock_first_at'])
            self.log_change(request, order, '📌 Товар — цьому замовленню першим' if on else '📌 знято: черга за дедлайном')
        return JsonResponse({'ok': True, 'on': bool(order.stock_first_at)})

    def flag_order_view(self, request, pk):
        from django.http import JsonResponse
        refused = self._list_edit_refused(request)
        if refused is None:
            order = get_object_or_404(SalesOrder, pk=pk)
            refused = self._list_edit_refused(request, order)
        if refused is not None:
            return refused
        order.is_flagged = not order.is_flagged
        order.save(update_fields=['is_flagged'])
        return JsonResponse({'flagged': order.is_flagged, 'pk': pk})

    def set_note_view(self, request, pk):
        from django.http import JsonResponse
        import json as _json
        refused = self._list_edit_refused(request)
        if refused is None:
            order = get_object_or_404(SalesOrder, pk=pk)
            refused = self._list_edit_refused(request, order)
        if refused is not None:
            return refused
        try:
            data = _json.loads(request.body or b'{}')
        except Exception:
            data = {}
        order.internal_note = (data.get('note') or '').strip()[:500]
        order.save(update_fields=['internal_note'])
        return JsonResponse({'ok': True, 'note': order.internal_note})

    def digikey_fetch_tracking_view(self, request, pk):
        """POST /sales/salesorder/<pk>/digikey-fetch-tracking/
        Підтягує tracking_number і shipping_courier з DigiKey Marketplace API (лише з правом змінювати замовлення)."""
        from django.http import JsonResponse

        order, refused = self._order_to_change(request, pk, source="digikey")
        if refused is not None:
            return refused

        try:
            from bots.models import DigiKeyConfig
            from bots.services.digikey import (
                _fetch_marketplace_order, _extract_tracking, _extract_carrier, get_marketplace_token,
            )
            config = DigiKeyConfig.get()
            token  = get_marketplace_token(config)
            data   = _fetch_marketplace_order(config, order.order_number, token)
        except Exception as e:
            return JsonResponse({"ok": False, "error": str(e)})

        tracking = _extract_tracking(data)
        carrier  = _extract_carrier(data)
        # підтвердили відправлення вручну на supplier.digikey.com — Minerva запам'ятовує (банер зникає, посилки — ✓)
        from bots.services.digikey import DK_SHIPPED_STATES, _parcels_dk_shipped
        dk_state = str((data or {}).get("orderState") or "")
        shipped_on_digikey = dk_state in DK_SHIPPED_STATES
        if shipped_on_digikey:
            _parcels_dk_shipped(order, dk_state)

        updated = []
        if tracking and tracking != order.tracking_number:
            order.tracking_number = tracking
            updated.append("tracking_number")
        if carrier and carrier != order.shipping_courier:
            order.shipping_courier = carrier
            updated.append("shipping_courier")

        if updated:
            order.save(update_fields=updated)

        return JsonResponse({
            "ok":      True,
            "updated": updated,
            "tracking_number":  order.tracking_number,
            "shipping_courier": order.shipping_courier,
            "dk_state": dk_state,
            "shipped_on_digikey": shipped_on_digikey,
        })

    def push_to_shipping_view(self, request, pk):
        """POST — створює або оновлює Shipment запис для відстеження посилки (лише з правом змінювати замовлення)."""
        from django.http import JsonResponse

        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        if not order.tracking_number:
            return JsonResponse({"ok": False, "error": "Немає трекінг-номера"})

        try:
            from shipping.services.import_tracking import ensure_shipment_for_order
            shipment, created = ensure_shipment_for_order(
                order,
                order.tracking_number,
                order.shipping_courier or "",
            )
        except Exception as e:
            return JsonResponse({"ok": False, "error": str(e)})

        return JsonResponse({
            "ok":      True,
            "created": created,
            "shipment_pk": shipment.pk,
            "shipment_url": f"/admin/shipping/shipment/{shipment.pk}/change/",
        })

    def doc_invoice_save_view(self, request, pk):
        """AJAX POST (з CSRF, з правом змінювати замовлення) — якщо інвойс є: повідомляє 'вже існує'. Якщо нема:
        генерує і зберігає PDF. GET нічого не створює (405)."""
        from django.http import JsonResponse
        from django.conf import settings
        from pathlib import Path
        from datetime import date as _date

        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused

        # ── Перевіряємо чи є вже інвойс ────────────────────────────────────
        try:
            from shipping.models import Invoice
            inv = (
                Invoice.objects.filter(sales_order=order).order_by('-pk').first()
                or Invoice.objects.filter(digikey_order_no=order.order_number).order_by('-pk').first()
            )
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=500)

        if inv:
            # Вже існує — просто повідомляємо
            return JsonResponse({
                'ok': False,
                'already_exists': True,
                'invoice_number': inv.invoice_number,
                'error': f'Вже існує #{inv.invoice_number}',
            })

        # ── Інвойсу нема — генеруємо автоматично ────────────────────────────
        if not order.order_number:
            return JsonResponse({'ok': False, 'error': 'Немає номера замовлення'}, status=400)

        try:
            from shipping.services.invoice_service import InvoiceService
            inv = InvoiceService.generate_from_digikey_order(order.order_number, request.user)
        except Exception as e:
            return JsonResponse({'ok': False, 'error': f'Генерація інвойсу: {e}'}, status=500)

        # ── Отримуємо PDF байти ─────────────────────────────────────────────
        pdf_bytes = None
        if inv.pdf_file:
            p = Path(settings.MEDIA_ROOT) / str(inv.pdf_file)
            if p.exists():
                pdf_bytes = p.read_bytes()

        if not pdf_bytes and inv.docx_file:
            docx_path = Path(settings.MEDIA_ROOT) / str(inv.docx_file)
            if docx_path.exists():
                try:
                    from shipping.services.invoice_service import convert_docx_to_pdf
                    out_dir = Path(settings.MEDIA_ROOT) / 'invoices'
                    pdf_path = convert_docx_to_pdf(docx_path, out_dir)
                    if pdf_path and pdf_path.exists():
                        pdf_bytes = pdf_path.read_bytes()
                        inv.pdf_file = f"invoices/{pdf_path.name}"
                        inv.save(update_fields=['pdf_file'])
                except Exception as e:
                    return JsonResponse({'ok': False, 'error': f'PDF конвертація: {e}'}, status=500)

        if not pdf_bytes:
            return JsonResponse({'ok': False, 'error': 'PDF не вдалось отримати після генерації'}, status=500)

        # ── Зберігаємо в папку документів замовлення ────────────────────────
        filename = f"Invoice_{inv.invoice_number}.pdf"
        dest_dir = settings.MEDIA_ROOT / 'orders' / (order.source or 'manual') / order.order_number
        dest_dir.mkdir(parents=True, exist_ok=True)
        (dest_dir / filename).write_bytes(pdf_bytes)
        rel_url = f"{settings.MEDIA_URL}orders/{order.source or 'manual'}/{order.order_number}/{filename}"

        return JsonResponse({
            'ok': True,
            'filename': filename,
            'url': rel_url,
            'order_number': order.order_number,
            'source_slug': order.source or 'manual',
            'date_str': _date.today().strftime('%Y-%m-%d'),
            'local': {},
        })

    def eu_invoice_suggest_view(self, request, pk):
        """GET — повертає запропонований номер рахунку та поточні VAT IDs."""
        from django.http import JsonResponse
        from .eu_invoice_numbers import get_next_invoice_number
        order = get_object_or_404(SalesOrder, pk=pk)
        try:
            from config.models import SystemSettings
            default_vat = float(SystemSettings.get().default_vat_rate)
        except Exception:
            default_vat = 19.0
        return JsonResponse({
            "suggested_number": get_next_invoice_number(),
            "buyer_vat_id":     order.buyer_vat_id,
            "ship_vat_id":      order.ship_vat_id,
            "eu_invoice_number": order.eu_invoice_number,
            "default_vat_rate": default_vat,
            "shipping_cost":    float(order.shipping_cost or 0),
        })

    def eu_invoice_generate_view(self, request, pk):
        """POST — генерує EU Invoice PDF; зберігає поля та повертає PDF (видає номер і змінює замовлення — лише з
        правом змінювати його)."""
        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused

        from django.http import JsonResponse
        import json as _json
        from datetime import date as _date
        from decimal import Decimal as _Dec, InvalidOperation
        from .eu_invoice_numbers import InvoiceNumberTaken, assign_invoice_number
        from .eu_invoice_pdf import generate_eu_invoice

        try:
            body = _json.loads(request.body)
        except Exception:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        def _dec(key, default="0"):
            try:
                return _Dec(str(body.get(key, default)))
            except InvalidOperation:
                return _Dec(default)

        requested = body.get("invoice_number")
        try:
            requested = int(requested) if requested not in (None, "") else None
        except (TypeError, ValueError):
            return JsonResponse({"error": "Номер рахунку має бути цілим числом"}, status=400)
        if requested is not None and requested < 1:
            return JsonResponse({"error": "Номер рахунку має бути більшим за 0"}, status=400)
        invoice_date_s  = body.get("invoice_date", "") or str(_date.today())
        buyer_name      = (body.get("buyer_name") or "").strip()
        buyer_address   = (body.get("buyer_address") or "").strip()
        buyer_vat_id    = (body.get("buyer_vat_id") or "").strip()
        ship_vat_id     = (body.get("ship_vat_id") or "").strip()
        discount_pct    = _dec("discount_pct", "0")
        vat_rate        = _dec("vat_rate", "19")
        shipping_cost   = _dec("shipping_cost", str(order.shipping_cost or "0"))

        try:
            from datetime import datetime
            invoice_date = datetime.strptime(invoice_date_s, "%Y-%m-%d").date()
        except Exception:
            invoice_date = _date.today()

        # Номер видає сервер під блокуванням (assign_invoice_number): у замовлення вже є — той самий,
        # номер з форми — лише вільний; «максимум + 1» з браузера двом замовленням не дістанеться
        try:
            invoice_number = assign_invoice_number(order, requested)
        except InvoiceNumberTaken as exc:
            return JsonResponse({"error": str(exc), "taken_by": exc.order.order_number}, status=409)

        # Save back to order
        order.eu_invoice_date   = invoice_date
        order.buyer_vat_id      = buyer_vat_id
        order.ship_vat_id       = ship_vat_id
        order.save(update_fields=["eu_invoice_date", "buyer_vat_id", "ship_vat_id"])

        # Fetch fresh DigiKey Marketplace API data if this is a DigiKey order
        dk_order_data = None
        if order.source == "digikey" and order.order_number:
            try:
                from bots.models import DigiKeyConfig
                from bots.services.digikey import fetch_marketplace_order_data
                config = DigiKeyConfig.get()
                dk_order_data = fetch_marketplace_order_data(config, order.order_number)
            except Exception:
                pass  # Fall back to DB data

        try:
            pdf_bytes = generate_eu_invoice(
                order,
                invoice_number=invoice_number,
                invoice_date=invoice_date,
                buyer_name=buyer_name,
                buyer_address=buyer_address,
                buyer_vat_id=buyer_vat_id,
                ship_vat_id=ship_vat_id,
                discount_pct=discount_pct,
                vat_rate=vat_rate,
                shipping_cost=shipping_cost,
                dk_order_data=dk_order_data,
            )
        except Exception as e:
            return JsonResponse({"error": f"PDF generation failed: {e}"}, status=500)

        # Optionally save to order media folder
        filename = f"EU_Invoice_{invoice_number}_{order.order_number}.pdf"
        try:
            import os
            from django.conf import settings as _s
            media_dir = os.path.join(
                _s.MEDIA_ROOT, "orders",
                order.source, order.order_number,
            )
            os.makedirs(media_dir, exist_ok=True)
            with open(os.path.join(media_dir, filename), "wb") as f:
                f.write(pdf_bytes)
        except Exception:
            pass  # Save failure is non-fatal — still return the PDF

        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["X-Invoice-Number"] = str(invoice_number)    # виданий номер (форма могла пропонувати інший)
        return response

    def _notify_refused(self, request, order, ns, kind):
        """Листи клієнту з картки (шаблон — GET, відправлення — POST з CSRF): лише з правом змінювати замовлення й
        коли цей лист дозволено в «Налаштуваннях сповіщень» (_notify_blocked) — інакше JSON 405 / 403."""
        from django.http import JsonResponse
        if request.method not in ('GET', 'POST'):
            response = JsonResponse({'ok': False, 'error': 'Method not allowed'}, status=405)
            response['Allow'] = 'GET, POST'
            return response
        if not self.has_change_permission(request, order):
            return JsonResponse({'ok': False, 'error': 'Немає права змінювати замовлення'}, status=403)
        blocked = _notify_blocked(ns, order, kind)
        if blocked:
            return JsonResponse({'ok': False, 'error': blocked}, status=403)
        return None

    @staticmethod
    def _notify_parcel(request, order):
        """?shipment=<pk> — лист про цю посилку (лише відправлення цього замовлення), інакше None."""
        pk = str(request.GET.get('shipment') or '')
        if not pk.isdigit():
            return None
        return order.shipments.filter(pk=pk).first()

    def notify_customer_view(self, request, pk):
        """GET — повертає JSON з попередньо заповненим листом з шаблону.
           POST — надсилає лист клієнту через SMTP.
           Обидва — лише з правом змінювати замовлення й з увімкненим листом (_notify_refused)."""
        from django.http import JsonResponse
        import json as _json

        order = get_object_or_404(SalesOrder, pk=pk)

        try:
            from config.models import NotificationSettings as _NS
            ns = _NS.get()
        except Exception:
            return JsonResponse({'ok': False, 'error': 'NotificationSettings недоступні'})

        refused = self._notify_refused(request, order, ns, 'customer')
        if refused is not None:
            return refused

        if request.method == 'GET':
            _EU = {
                'AT','BE','BG','CY','CZ','DE','DK','EE','ES','FI',
                'FR','GR','HR','HU','IE','IT','LT','LU','LV','MT',
                'NL','PL','PT','RO','SE','SI','SK',
            }
            to_email    = (order.ship_email or order.email or '').strip()
            country     = (order.addr_country or '').strip().upper()
            is_eu       = country in _EU

            # замовлення частинами — лист про посилку (її трек-номер, вміст і що ще буде) — ship_mail_context
            from dashboard.notifications import ship_mail_context
            ctx, parcel, subject_suffix = ship_mail_context(order, self._notify_parcel(request, order))

            def _render(tpl):
                try:
                    return (tpl or '').format(**ctx)
                except KeyError:
                    return tpl or ''

            body_eu    = _render(ns.customer_notify_body)
            body_noneu = _render(getattr(ns, 'customer_notify_body_noneu', '') or ns.customer_notify_body)
            subject    = _render(ns.customer_notify_subject) + subject_suffix

            # 🏷️ етикетка посилки — у вкладення (галочка у вікні), лише коли лист про посилку зі сторінки відправлення
            label = None
            chosen = self._notify_parcel(request, order)
            if chosen is not None:
                from shipping.services.ship_advice import label_file
                found = label_file(chosen)
                if found:
                    label = {'name': found[1]}
                to_email = to_email or (chosen.recipient_email or '').strip()

            return JsonResponse({
                'label':     label,
                'ok':        True,
                'to':        to_email,
                'cc':        (getattr(ns, 'customer_notify_cc', '') or '').strip(),
                'subject':   subject,
                'body':      body_eu if is_eu else body_noneu,
                'body_eu':   body_eu,
                'body_noneu': body_noneu,
                'is_eu':     is_eu,
                'country':   country,
                'auto':      ns.customer_notify_auto,
                **_mail_from(ns, 'ship'),
            })

        if request.method == 'POST':
            try:
                data = _json.loads(request.body or b'{}')
            except Exception:
                data = {}

            to_email  = (data.get('to') or '').strip()
            cc_email  = (data.get('cc') or '').strip()
            subject   = (data.get('subject') or '').strip()
            body_text = (data.get('body') or '').strip()

            if not to_email:
                return JsonResponse({'ok': False, 'error': 'Не вказано отримувача (Кому)'})
            if not subject:
                return JsonResponse({'ok': False, 'error': 'Не вказано тему листа'})

            attachments = []
            chosen = self._notify_parcel(request, order)
            if data.get('attach_label') and chosen is not None:
                from shipping.services.ship_advice import label_file
                found = label_file(chosen)
                if not found:
                    return JsonResponse({'ok': False, 'error': 'Файл етикетки не знайдено — зніміть галочку «Етикетка»'})
                with open(found[0], 'rb') as fh:
                    attachments.append({'name': found[1], 'content': fh.read(), 'content_type': found[2]})

            try:
                from dashboard import customer_mail
                # з адреси «👤 Клієнтам — з адреси» (SMTP сповіщень або скринька пошти Minerva)
                customer_mail.send(ns, 'ship', [to_email], subject, body_text, _mail_html(body_text),
                                   cc=customer_mail.cc_list(cc_email), attachments=attachments)
                from dashboard.notifications import mark_ship_mail_sent
                from shipping.services.parcels import current_parcel
                mark_ship_mail_sent(order, current_parcel(order, chosen) or chosen)
                return JsonResponse({'ok': True})
            except Exception as e:
                return JsonResponse({'ok': False, 'error': str(e)})

        return JsonResponse({'ok': False, 'error': 'Method not allowed'}, status=405)

    def notify_order_confirm_view(self, request, pk):
        """GET — JSON з попередньо заповненим листом підтвердження замовлення.
           POST — надсилає лист клієнту через SMTP.
           Обидва — лише з правом змінювати замовлення, з увімкненим листом і для дозволених джерел (_notify_refused)."""
        from django.http import JsonResponse
        import json as _json
        order = get_object_or_404(SalesOrder, pk=pk)
        try:
            from config.models import NotificationSettings
            ns = NotificationSettings.get()
        except Exception:
            return JsonResponse({'ok': False, 'error': 'NotificationSettings недоступні'})

        refused = self._notify_refused(request, order, ns, 'order_confirm')
        if refused is not None:
            return refused
        from shop.bridge import webshop_duty
        if webshop_duty(order, 'OC'):   # 🔁 підтвердження цього замовлення надсилає сайт — другого не шлемо
            return JsonResponse({'ok': False, 'code': 'shop_duty',
                                 'error': 'За Bestellbestätigung цього замовлення відповідає сайт магазину. '
                                          'Змінити — «📄 Документи для сайту» в картці замовлення.'}, status=409)

        if request.method == 'GET':
            to_email = (order.ship_email or order.email or '').strip()
            if not to_email:
                try:
                    to_email = (order.customer.email or '').strip()
                except Exception:
                    to_email = ''

            customer_name = (order.ship_name or order.client or order.contact_name or '').strip()
            order_date = order.order_date.strftime('%d.%m.%Y') if order.order_date else ''

            lines = order.lines.select_related('product').all()
            items_lines = []
            for line in lines:
                sku = line.sku_raw or (line.product.sku if line.product else '')
                qty = int(line.qty) if line.qty == int(line.qty) else line.qty
                items_lines.append(f'• {sku} — {qty} pcs.')
            items_str = '\n'.join(items_lines) if items_lines else '—'

            def _render(tmpl):
                return (tmpl
                        .replace('{order_number}', order.order_number or '')
                        .replace('{customer_name}', customer_name)
                        .replace('{order_date}', order_date)
                        .replace('{items}', items_str))

            subject = _render(ns.order_confirm_notify_subject or '')
            body    = _render(ns.order_confirm_notify_body or '')
            cc      = (ns.order_confirm_notify_cc or '').strip()
            auto    = ns.order_confirm_notify_auto

            return JsonResponse({
                'ok': True, 'to': to_email, 'cc': cc,
                'subject': subject, 'body': body, 'auto': auto,
                **_mail_from(ns, 'confirm'),
            })

        if request.method == 'POST':
            try:
                data = _json.loads(request.body or b'{}')
            except Exception:
                data = {}
            to_email   = (data.get('to') or '').strip()
            cc_email   = (data.get('cc') or '').strip()
            subject    = (data.get('subject') or '').strip()
            body_text  = (data.get('body') or '').strip()

            if not to_email:
                return JsonResponse({'ok': False, 'error': 'Не вказано адресу отримувача'})
            if not subject:
                return JsonResponse({'ok': False, 'error': 'Не вказано тему листа'})

            try:
                from dashboard import customer_mail
                # з адреси «👤 Клієнтам — з адреси» (SMTP сповіщень або скринька пошти Minerva)
                customer_mail.send(ns, 'confirm', [to_email], subject, body_text, _mail_html(body_text),
                                   cc=customer_mail.cc_list(cc_email))
                from django.utils import timezone as _tz
                SalesOrder.objects.filter(pk=pk).update(order_confirm_sent_at=_tz.now())
                return JsonResponse({'ok': True})
            except Exception as e:
                return JsonResponse({'ok': False, 'error': str(e)})

        return JsonResponse({'ok': False, 'error': 'Method not allowed'}, status=405)

    # ── DigiKey Messages (per-order) ──────────────────────────────────────────

    def _dk_messages_token(self):
        from bots.models import DigiKeyConfig
        from bots.services.digikey import get_marketplace_token
        config = DigiKeyConfig.get()
        if not config.marketplace_refresh_token:
            return config, None
        try:
            return config, get_marketplace_token(config)
        except Exception:
            return config, None

    def digikey_messages_view(self, request, pk):
        """GET — JSON список тем розмов (всіх або для цього замовлення).

        DigiKey Messages API фільтрує по UUID замовлення, а не по order_number.
        Завантажуємо всі теми і фільтруємо на стороні сервера по order_number.
        """
        from django.http import JsonResponse
        from bots.services.dk_message_watch import order_topics
        order = get_object_or_404(SalesOrder, pk=pk)
        if order.source != "digikey" or not order.order_number:
            return JsonResponse({"topics": []})
        config, token = self._dk_messages_token()
        if not token:
            return JsonResponse({"error": "Marketplace не авторизовано"}, status=401)
        try:
            # API OrderId приймає UUID, а не order_number — увесь список тем (не лише перші 100) і відбір за номером
            result = order_topics(config, token, order.order_number)
            return JsonResponse({"topics": result, "order_number": order.order_number})
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    def digikey_messages_forward_view(self, request, pk):
        """POST {to} — «✉️ Чат на пошту»: усі теми замовлення з DigiKey наживо → один лист (право змінювати замовлення)."""
        import json as _json

        from django.http import JsonResponse

        from bots.services import dk_message_watch
        from dashboard.notifications import MAX_RECIPIENTS, parse_recipients
        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        try:
            body = _json.loads(request.body or b"{}")
        except ValueError:
            body = {}
        to, bad = parse_recipients(body.get("to") or "")
        if bad:
            return JsonResponse({"error": "Неправильна адреса: " + ", ".join(bad[:5])}, status=400)
        if len(to) > MAX_RECIPIENTS:
            return JsonResponse({"error": f"Не більше {MAX_RECIPIENTS} адрес."}, status=400)
        try:
            done = dk_message_watch.forward_order(order, to, user=request.user.get_username())
        except dk_message_watch.ForwardError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        except Exception as exc:  # noqa: BLE001 — DigiKey / SMTP
            return JsonResponse({"error": f"Не надіслано: {exc}"[:300]}, status=502)
        return JsonResponse({"ok": True, "to": done["to"], "messages": done["messages"]})

    def digikey_messages_reply_view(self, request, pk, topic_id):
        """POST — відповісти на тему (покупцю на DigiKey — лише з правом змінювати замовлення)."""
        from django.http import JsonResponse
        from bots.services.digikey_messages import reply, get_topic
        _, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        import json as _json
        body = {}
        try:
            body = _json.loads(request.body)
        except Exception:
            pass
        content = (body.get("content") or "").strip()
        if not content:
            return JsonResponse({"error": "Порожнє повідомлення"}, status=400)
        config, token = self._dk_messages_token()
        if not token:
            return JsonResponse({"error": "Не авторизовано"}, status=401)
        try:
            reply(config, token, topic_id, content, sender="Supplier", recipient="Customer")
            full = get_topic(config, token, topic_id)
            return JsonResponse({"ok": True, "topic": full})
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    def digikey_messages_new_topic_view(self, request, pk):
        """POST — створити нову тему (покупцю на DigiKey — лише з правом змінювати замовлення)."""
        from django.http import JsonResponse
        from bots.services.digikey_messages import create_topic
        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        import json as _json
        body = {}
        try:
            body = _json.loads(request.body)
        except Exception:
            pass
        topic_title = (body.get("topic") or "").strip() or "Запит від постачальника"
        content = (body.get("content") or "").strip()
        if not content:
            return JsonResponse({"error": "content обов'язковий"}, status=400)
        config, token = self._dk_messages_token()
        if not token:
            return JsonResponse({"error": "Не авторизовано"}, status=401)
        try:
            topic = create_topic(config, token, order.order_number, topic_title, content)
            return JsonResponse({"ok": True, "topic": topic})
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=500)

    def sync_inventory_view(self, request, pk):
        """
        GET  → розбіжності між позиціями замовлення і рухами складу (inventory/services/stock.py).
        POST → виправляє їх тим самим сервісом, що й збереження замовлення (без подвійного повернення) — лише з
               правом змінювати замовлення (_list_edit_refused); інші методи — 405.
        """
        from django.http import JsonResponse
        from inventory.services import stock as stock_service

        if request.method == 'GET':
            order = get_object_or_404(SalesOrder, pk=pk)
        else:
            order, refused = self._order_to_change(request, pk)
            if refused is not None:
                return refused

        cancelled = order.status == "cancelled"
        if not cancelled and not order.lines.exists():
            return JsonResponse({'ok': False, 'error': 'Замовлення не має рядків'})

        # скасоване — що воно ще тримає (скасоване до жовтня 2026 товар не повертало); «не впливає на склад» —
        # резерви, що ще тримаються; інше — позиції ↔ рухи (і компоненти BOM)
        mismatches = stock_service.order_stock_issues(order)
        if not cancelled and not order.affects_stock and not mismatches:
            return JsonResponse({'ok': False, 'error': 'Замовлення не впливає на склад (affects_stock=False)'})
        if request.method == 'GET':
            return JsonResponse({'ok': True, 'mismatches': mismatches, 'order': str(order)})

        if not mismatches:
            return JsonResponse({'ok': True, 'fixed': 0, 'message': 'Розбіжностей не знайдено'})
        try:
            if cancelled:
                n = stock_service.release_order_stock(order, performed_by=request.user)
                changes = [f"повернуто на склад: {n}"] if n else []
            else:
                changes = stock_service.sync_order(order, performed_by=request.user)
        except Exception as e:
            return JsonResponse({'ok': False, 'fixed': 0, 'errors': [str(e)]})
        return JsonResponse({
            'ok': True,
            'fixed': len(changes),
            'message': f'Скориговано: {len(changes)}' + (' — ' + '; '.join(changes) if changes else ''),
        })

    # ── PDF document views ─────────────────────────────────────────────────────

    def _doc_order(self, request, pk):
        """PDF замовлення: переглянути / завантажити (GET) — кожен, хто бачить замовлення; «💾» (?action=save —
        файл у папці замовлення) — лише POST з CSRF і з правом змінювати замовлення (_order_to_change)."""
        if request.GET.get('action') == 'save':
            return self._order_to_change(request, pk)
        return get_object_or_404(SalesOrder, pk=pk), None

    def _doc_packing_list(self, request, pk):
        order, refused = self._doc_order(request, pk)
        if refused is not None:
            return refused
        from sales.doc_generators import generate_packing_list
        overrides = {k: v for k, v in request.GET.items() if k != 'action'}
        buf = generate_packing_list(order, overrides=overrides or None)
        if request.GET.get('action') == 'save':
            return self._save_pdf_to_media(order, buf, f'PackingList-{order.order_number}.pdf')
        response = HttpResponse(buf.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="PackingList-{order.order_number}.pdf"'
        )
        return response

    def _doc_proforma(self, request, pk):
        order, refused = self._doc_order(request, pk)
        if refused is not None:
            return refused
        from sales.doc_generators import generate_proforma
        overrides = {k: v for k, v in request.GET.items() if k != 'action'}
        buf = generate_proforma(order, overrides=overrides or None)
        if request.GET.get('action') == 'save':
            return self._save_pdf_to_media(order, buf, f'ProformaInvoice-{order.order_number}.pdf')
        response = HttpResponse(buf.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="ProformaInvoice-{order.order_number}.pdf"'
        )
        return response

    def _doc_order_confirmation(self, request, pk):
        order, refused = self._doc_order(request, pk)
        if refused is not None:
            return refused
        from sales.doc_generators import generate_order_confirmation
        overrides = {k: v for k, v in request.GET.items() if k != 'action'}
        buf = generate_order_confirmation(order, overrides=overrides or None)
        if request.GET.get('action') == 'save':
            return self._save_pdf_to_media(order, buf, f'OrderConfirmation-{order.order_number}.pdf')
        response = HttpResponse(buf.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="OrderConfirmation-{order.order_number}.pdf"'
        )
        return response

    def _doc_customs(self, request, pk):
        order, refused = self._doc_order(request, pk)
        if refused is not None:
            return refused
        from sales.doc_generators import generate_customs
        overrides = {k: v for k, v in request.GET.items() if k != 'action'}
        buf = generate_customs(order, overrides=overrides or None)
        if request.GET.get('action') == 'save':
            return self._save_pdf_to_media(order, buf, f'CustomsDeclaration-{order.order_number}.pdf')
        response = HttpResponse(buf.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="CustomsDeclaration-{order.order_number}.pdf"'
        )
        return response

    def _save_pdf_to_media(self, order, buf, filename):
        """Зберігає PDF в media/orders/{source}/{order_number}/ та повертає JSON.
        Якщо SalesSettings.local_save_enabled — копіює також локально."""
        from django.http import JsonResponse
        from django.conf import settings
        dest_dir = settings.MEDIA_ROOT / 'orders' / (order.source or 'manual') / order.order_number
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / filename
        dest_file.write_bytes(buf.getvalue())
        rel_url = (
            f'{settings.MEDIA_URL}orders/{order.source or "manual"}'
            f'/{order.order_number}/{filename}'
        )
        # ── Локальна копія з детальним debug-інфо ────────────────────────────
        import os, sys as _sys
        from pathlib import Path as _Path
        from datetime import date as _date
        local_info = {}
        try:
            cfg = SalesSettings.get()
            if not cfg.local_save_enabled:
                local_info = {'skip': 'local_save_enabled = False'}
            elif not cfg.local_docs_path:
                local_info = {'skip': 'local_docs_path не вказано'}
            else:
                import re as _re
                raw_base = cfg.local_docs_path.strip()
                is_win_path = bool(_re.match(r'^[A-Za-z]:[/\\]', raw_base))
                # Windows-шлях на Linux-сервері — не намагатись записувати
                if is_win_path and _sys.platform != 'win32':
                    local_info = {
                        'skip': 'Windows-шлях недоступний з Linux/Docker сервера',
                        'hint': 'Вкажіть Linux-шлях до примонтованого тому, напр. /volume1/homes/...',
                        'platform': _sys.platform,
                    }
                else:
                    base_path = _Path(raw_base.replace('\\', os.sep))
                    if base_path.name == order.order_number:
                        local_dir = base_path
                    else:
                        local_dir = base_path / order.order_number
                    dest_local = local_dir / filename
                    local_info['base'] = raw_base
                    local_info['target'] = str(dest_local)
                    local_info['platform'] = _sys.platform
                    local_info['is_absolute'] = (is_win_path
                        or _Path(raw_base.replace('\\', os.sep)).is_absolute())
                    local_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(dest_file), str(dest_local))
                local_info['ok'] = True
        except Exception as e:
            local_info['ok'] = False
            local_info['error'] = str(e)
        return JsonResponse({
            'ok': True,
            'filename': filename,
            'url': rel_url,
            'local': local_info,
            'order_number': order.order_number,
            'source_slug': order.source or 'manual',
            'date_str': _date.today().strftime('%Y-%m-%d'),
        })

    def delete_doc_view(self, request, pk):
        """AJAX POST — видаляє один файл із media/orders/{source}/{order_number}/ (з правом змінювати замовлення)."""
        from django.http import JsonResponse
        from django.conf import settings
        order, refused = self._order_to_change(request, pk)
        if refused is not None:
            return refused
        filename = request.POST.get('filename', '').strip()
        # Захист від path traversal
        if not filename or '/' in filename or '\\' in filename or '..' in filename:
            return JsonResponse({'error': 'Invalid filename'}, status=400)
        target = settings.MEDIA_ROOT / 'orders' / order.source / order.order_number / filename
        if not target.is_file():
            return JsonResponse({'error': 'File not found'}, status=404)
        target.unlink()
        return JsonResponse({'ok': True, 'deleted': filename})

    def doc_list_view(self, request, pk):
        """AJAX GET — повертає HTML-фрагмент панелі документів для оновлення без перезавантаження."""
        order = get_object_or_404(SalesOrder, pk=pk)
        return HttpResponse(self._docs_panel_html(order, self.has_change_permission(request, order)))

    def card_expand_view(self, request, pk):
        """AJAX GET — документи замовлення для розгорнутої секції картки («📎 Вибрати файли» і «🗑️» — лише тим,
        хто може змінювати замовлення)."""
        order = get_object_or_404(SalesOrder, pk=pk)
        doc_list_url = reverse('admin:sales_salesorder_doc_list', args=[pk])

        editable = self.has_change_permission(request, order)
        docs_html = self._docs_panel_html(order, editable)
        if not editable:
            return HttpResponse(f'<div id="cex-docs-{pk}">{docs_html}</div>')
        sep = '<div style="border-top:1px solid var(--border-strong,#2a3f52);margin:12px 0"></div>'

        html = (
            f'<div id="cex-docs-{pk}">{docs_html}</div>'
            f'{sep}'
            '<div>'
            f'<label style="display:inline-block;padding:6px 16px;background:#417690;color:#fff;'
            f'border-radius:6px;cursor:pointer;font-size:12px;font-weight:600">'
            f'📎 Вибрати файли'
            f'<input type="file" multiple style="display:none"'
            f' onchange="_cexUpload(this,{pk},{json.dumps(doc_list_url)},document.getElementById(\'cex-upres-{pk}\'))">'
            f'</label>'
            f'<span id="cex-upres-{pk}" style="margin-left:10px;font-size:12px;color:var(--text-muted)"></span>'
            '</div>'
        )
        return HttpResponse(html)

    def upload_docs_view(self, request, pk):
        """AJAX-ендпоінт: зберігає документи замовлення на сервер (і локально) — лише POST і з правом змінювати
        замовлення (_list_edit_refused)."""
        from django.http import JsonResponse
        from django.conf import settings
        from datetime import date as _date

        refused = self._list_edit_refused(request)
        if refused is not None:
            return refused

        try:
            order = SalesOrder.objects.get(pk=pk)
        except SalesOrder.DoesNotExist:
            return JsonResponse({'error': 'Замовлення не знайдено'}, status=404)
        refused = self._list_edit_refused(request, order)
        if refused is not None:
            return refused

        files = request.FILES.getlist('documents')
        if not files:
            return JsonResponse({'error': 'Файли не вибрані'}, status=400)

        import os
        from pathlib import Path as _Path

        cfg = SalesSettings.get()
        local_base_path = ''
        if cfg.local_save_enabled and cfg.local_docs_path:
            local_base_path = cfg.local_docs_path.strip().rstrip('/\\')

        server_base = settings.MEDIA_ROOT / 'orders' / order.source / order.order_number
        server_base.mkdir(parents=True, exist_ok=True)

        # Локальний шлях (server-side copy — Firefox fallback)
        local_dir = None
        local_error = None
        local_dir_str = ''
        if local_base_path:
            try:
                import os as _os, re as _re2, sys as _sys2
                normalized  = local_base_path.replace('\\', _os.sep)
                # Windows-шлях на Linux-сервері — не намагатись записувати
                if _re2.match(r'^[A-Za-z]:[/\\]', local_base_path) and _sys2.platform != 'win32':
                    local_error = 'Windows-шлях недоступний з Linux/Docker сервера'
                    local_dir = None
                else:
                    path_obj = _Path(normalized)
                    if order.order_number and path_obj.name == order.order_number:
                        local_dir = path_obj
                    else:
                        local_dir = path_obj / order.order_number
                    local_dir.mkdir(parents=True, exist_ok=True)
                    local_dir_str = str(local_dir)
            except Exception as e:
                local_error = str(e)
                local_dir = None

        results = []
        for f in files:
            try:
                dest = server_base / f.name
                with dest.open('wb+') as fh:
                    for chunk in f.chunks():
                        fh.write(chunk)

                local_status = None
                if local_base_path:
                    if local_error:
                        local_status = {'ok': False, 'msg': local_error}
                    elif local_dir:
                        try:
                            local_file = local_dir / f.name
                            shutil.copy2(str(dest), str(local_file))
                            local_status = {'ok': True, 'msg': str(local_file)}
                        except Exception as e:
                            local_status = {'ok': False, 'msg': str(e)}

                results.append({'name': f.name, 'status': 'saved', 'size': f.size, 'local': local_status})
            except Exception as e:
                results.append({'name': f.name, 'status': 'error', 'size': 0, 'error': str(e)})

        debug = {
            'local_base_path_received': local_base_path or '(порожньо)',
            'local_path_attempted': local_dir_str or '(не будувався)',
            'local_mkdir_error': local_error or None,
        }
        return JsonResponse({'results': results, 'debug': debug})

    def check_local_path_view(self, request):
        """AJAX GET — перевіряє чи існує вказаний шлях на сервері і чи доступний для запису."""
        from django.http import JsonResponse
        import os, sys, re
        raw = request.GET.get('path', '').strip()
        if not raw:
            return JsonResponse({'error': 'Шлях не вказано'})
        is_windows_path = bool(re.match(r'^[A-Za-z]:[/\\]', raw))
        # Windows-шлях на Linux-сервері — фізично неможливо
        if is_windows_path and sys.platform != 'win32':
            return JsonResponse({
                'path': raw,
                'platform': sys.platform,
                'windows_on_linux': True,
                'exists': False,
                'writable': False,
            })
        normalized = raw.replace('\\', os.sep)
        exists   = os.path.isdir(normalized)
        writable = os.access(normalized, os.W_OK) if exists else False
        return JsonResponse({
            'path': raw,
            'normalized': normalized,
            'platform': sys.platform,
            'exists': exists,
            'writable': writable,
        })

    def import_excel_view(self, request):
        """3-кроковий wizard імпорту замовлень з Excel з динамічним маппінгом колонок."""
        from collections import defaultdict
        from datetime import datetime

        # ── Поля БД для маппінгу й авто-маппінг — sales/importing.py ─────────────
        from sales import importing
        ORDER_FIELDS, LINE_FIELDS = importing.ORDER_FIELDS, importing.LINE_FIELDS
        ALL_DB_FIELDS = ORDER_FIELDS + LINE_FIELDS
        ORDER_FIELD_KEYS = {k for k, _ in ORDER_FIELDS}
        LINE_FIELD_KEYS  = {k for k, _ in LINE_FIELDS}

        def parse_price(value):
            if not value:
                return None, None
            s = str(value).strip()
            su = s.upper()
            currency = 'USD' if ('$' in s or 'USD' in su) else ('EUR' if ('€' in s or 'EUR' in su) else None)
            price_str = re.sub(r'[^\d\.,]', '', s)
            if not price_str:
                return None, currency
            # Determine decimal separator: if both comma and dot present,
            # the last one is the decimal separator
            has_comma = ',' in price_str
            has_dot   = '.' in price_str
            if has_comma and has_dot:
                if price_str.rfind(',') > price_str.rfind('.'):
                    # European: 1.234,56 → remove dot thousands, comma→dot
                    price_str = price_str.replace('.', '').replace(',', '.')
                else:
                    # US: 1,234.56 → remove comma thousands
                    price_str = price_str.replace(',', '')
            else:
                # Only comma (European decimal) or only dot — normalise comma
                price_str = price_str.replace(',', '.')
            try:
                return (Decimal(price_str) if price_str else None), currency
            except InvalidOperation:
                return None, currency

        def convert_date(value):
            if not value:
                return None
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            if isinstance(value, str):
                v = value.strip()
                for fmt in ('%d.%m.%Y', '%d/%m/%Y', '%Y-%m-%d', '%m/%d/%Y'):
                    try:
                        return datetime.strptime(v, fmt).date()
                    except ValueError:
                        continue
            return None

        ctx_base = dict(
            self.admin_site.each_context(request),
            title="📥 Імпорт замовлень з Excel",
            opts=self.model._meta,
            order_fields=ORDER_FIELDS,
            line_fields=LINE_FIELDS,
        )

        # ── STEP 1: форма завантаження ─────────────────────────────────────────
        if request.method == "GET" or request.POST.get("step") not in ("1", "2"):
            form = SalesExcelUploadForm()
            return render(request, "admin/sales/import_excel.html",
                          {**ctx_base, "step": 1, "form": form})

        # ── STEP 1 POST: аналіз файлу ─────────────────────────────────────────
        if request.POST.get("step") == "1":
            form = SalesExcelUploadForm(request.POST, request.FILES)
            if not form.is_valid():
                return render(request, "admin/sales/import_excel.html",
                              {**ctx_base, "step": 1, "form": form})

            uploaded = request.FILES["excel_file"]
            if not uploaded.name.lower().endswith(".xlsx"):
                form.add_error("excel_file", "Підтримується лише формат .xlsx")
                return render(request, "admin/sales/import_excel.html",
                              {**ctx_base, "step": 1, "form": form})

            tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
            for chunk in uploaded.chunks():
                tmp.write(chunk)
            tmp.close()
            request.session["sales_excel_import_tmp"] = tmp.name

            try:
                wb = openpyxl.load_workbook(tmp.name, read_only=True, data_only=True)
            except Exception as e:
                os.unlink(tmp.name)
                form.add_error("excel_file", f"Не вдалося відкрити файл: {e}")
                return render(request, "admin/sales/import_excel.html",
                              {**ctx_base, "step": 1, "form": form})

            sheet_data = {}
            for sname in wb.sheetnames:
                ws = wb[sname]
                header_cols = []
                for row in ws.iter_rows(max_row=10, values_only=True):
                    non_empty = [c for c in row if c is not None and str(c).strip()]
                    if non_empty:
                        header_cols = [str(c).strip() if c is not None else "" for c in row]
                        break
                sheet_data[sname] = header_cols
            wb.close()

            auto_map = {name: importing.guess_mapping(cols) for name, cols in sheet_data.items()}
            return render(request, "admin/sales/import_excel.html", {
                **ctx_base,
                "step": 2,
                "sheet_names": wb.sheetnames,
                "sheet_data_json": json.dumps(sheet_data, ensure_ascii=False),
                "auto_map_json": json.dumps(auto_map, ensure_ascii=False),
                "first_sheet": wb.sheetnames[0] if wb.sheetnames else "",
                "first_cols": sheet_data.get(wb.sheetnames[0], []) if wb.sheetnames else [],
                "file_name": uploaded.name,
            })

        # ── STEP 2 POST: виконання імпорту ────────────────────────────────────
        if request.POST.get("step") == "2":
            tmp_path = request.session.get("sales_excel_import_tmp")
            if not tmp_path or not os.path.exists(tmp_path):
                from django.contrib import messages as _msg
                _msg.error(request, "Сесія застаріла — завантажте файл знову.")
                return redirect(reverse("admin:sales_salesorder_import"))

            sheet_name    = request.POST.get("sheet_name", "")
            conflict_mode = request.POST.get("conflict_mode", "skip")
            dry_run       = bool(request.POST.get("dry_run"))
            default_source = request.POST.get("default_source", "manual").strip() or "manual"

            # Збираємо маппінг: col_idx → field_name
            mappings = {}
            for key, val in request.POST.items():
                if key.startswith("col_") and val and val != "--":
                    try:
                        mappings[int(key[4:])] = val
                    except ValueError:
                        pass

            dups = importing.duplicate_fields(mappings)
            if dups:
                from django.contrib import messages as _msg
                _msg.error(request, "Одне поле вибрано для кількох колонок: " + "; ".join(
                    f"«{importing.FIELD_LABELS.get(f, f)}» — колонки "
                    + ", ".join(importing.column_letter(i) for i in cols)
                    for f, cols in dups.items()) + ". Виберіть для кожного поля одну колонку.")
                return redirect(reverse("admin:sales_salesorder_import"))

            if not any(v == "order_number" for v in mappings.values()):
                from django.contrib import messages as _msg
                _msg.error(request, "Необхідно вибрати колонку для поля 'Номер замовлення'.")
                return redirect(reverse("admin:sales_salesorder_import"))

            wb = openpyxl.load_workbook(tmp_path, read_only=True, data_only=True)
            if sheet_name not in wb.sheetnames:
                sheet_name = wb.sheetnames[0]
            ws = wb[sheet_name]

            stats = {"created": 0, "updated": 0, "skipped": 0,
                     "lines_created": 0, "errors": []}

            # Групуємо рядки по order_number
            orders_data = defaultdict(lambda: {"header": {}, "lines": []})
            header_skipped = False

            for row_num, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if all(c is None or str(c).strip() == "" for c in row):
                    continue
                if not header_skipped:
                    header_skipped = True
                    continue

                row_vals = {}
                for idx, field in mappings.items():
                    row_vals[field] = row[idx] if idx < len(row) else None

                order_num_raw = row_vals.get("order_number")
                if not order_num_raw or str(order_num_raw).strip() == "":
                    continue
                order_key = str(order_num_raw).strip()

                entry = orders_data[order_key]

                # Header — заповнюємо тільки перший раз
                if not entry["header"]:
                    hdr = {"order_number": order_key,
                           "source": default_source}
                    for field in ORDER_FIELD_KEYS - {"order_number"}:
                        raw = row_vals.get(field)
                        if raw is None:
                            continue
                        if field in ("order_date", "shipped_at", "shipping_deadline"):
                            hdr[field] = convert_date(raw)
                        elif field == "shipping_cost":
                            price, curr = parse_price(raw)
                            hdr["shipping_cost"] = price or Decimal("0")
                            if "shipping_currency" not in row_vals or not row_vals.get("shipping_currency"):
                                hdr["shipping_currency"] = curr or "EUR"
                        elif field == "source":
                            hdr["source"] = str(raw).strip() or default_source
                        elif field == "shipping_courier":
                            from sales.utils import normalize_courier
                            hdr["shipping_courier"] = normalize_courier(str(raw).strip())
                        else:
                            hdr[field] = str(raw).strip() if raw is not None else ""
                    entry["header"] = hdr

                # Line item
                sku_raw = row_vals.get("sku_raw")
                qty_raw = row_vals.get("qty")
                if sku_raw and str(sku_raw).strip():
                    try:
                        qty = Decimal(str(qty_raw).replace(",", ".")) if qty_raw else Decimal("1")
                    except InvalidOperation:
                        qty = Decimal("1")
                    unit_price, u_curr = parse_price(row_vals.get("unit_price"))
                    total_price, t_curr = parse_price(row_vals.get("total_price_line"))
                    currency_raw = row_vals.get("currency_line")
                    line_curr = (str(currency_raw).strip() if currency_raw else None) or u_curr or t_curr or "USD"
                    entry["lines"].append({
                        "sku": str(sku_raw).strip(),
                        "qty": qty,
                        "unit_price": unit_price,
                        "total_price": total_price,
                        "currency": line_curr,
                    })
            wb.close()

            # ── Зберігаємо в БД ───────────────────────────────────────────────
            # Кожне замовлення — у власному savepoint: помилка (невідомий артикул, дубль номера…) скасовує
            # лише це замовлення, решта імпортується (на PostgreSQL помилка без savepoint зупиняє все).
            from crm.models import Customer
            from inventory.services.stock import resolve_sku

            stats["failed_orders"] = 0
            with transaction.atomic():
                for order_key, data in orders_data.items():
                    hdr = data["header"]
                    source = (hdr.get("source") or default_source).strip() or default_source
                    hdr["source"] = source
                    unknown = sorted({ln["sku"] for ln in data["lines"] if resolve_sku(ln["sku"]) is None})
                    if unknown:
                        stats["errors"].append(
                            f"Замовлення {order_key}: артикулів немає в каталозі Minerva — "
                            f"{', '.join(unknown)}. Замовлення не імпортовано: додайте товар або аліас "
                            f"(Склад → Товари) і запустіть імпорт ще раз.")
                        stats["failed_orders"] += 1
                        continue
                    existing = SalesOrder.objects.filter(source=source, order_number=order_key).first()
                    if existing and conflict_mode == "skip":
                        stats["skipped"] += 1
                        continue
                    try:
                        with transaction.atomic():
                            # Customer
                            email = hdr.get("email", "")
                            client = hdr.get("client", "")
                            if email or client:
                                cust_key = Customer.generate_key(
                                    email or client, client or email)
                                hdr["customer_key"] = cust_key
                                Customer.objects.get_or_create(
                                    external_key=cust_key,
                                    defaults={
                                        "name": client or (email.split("@")[0] if email else ""),
                                        "email": email,
                                        "phone": hdr.get("phone", ""),
                                        "country": (hdr.get("addr_country") or hdr.get("shipping_region") or "")[:2],
                                        "source": source,
                                    },
                                )

                            if existing:
                                for k, v in hdr.items():
                                    setattr(existing, k, v)
                                existing.save()
                                existing.lines.all().delete()
                                order = existing
                            else:
                                order = SalesOrder.objects.create(**hdr)

                            n_lines = 0
                            for line in data["lines"]:
                                SalesOrderLine.objects.create(
                                    order=order,
                                    product=resolve_sku(line["sku"]),
                                    sku_raw=line["sku"],
                                    qty=line["qty"],
                                    unit_price=line["unit_price"],
                                    total_price=line["total_price"],
                                    currency=line["currency"],
                                )
                                n_lines += 1
                    except Exception as e:
                        stats["errors"].append(f"Замовлення {order_key}: {e} — замовлення не імпортовано.")
                        stats["failed_orders"] += 1
                        continue
                    stats["updated" if existing else "created"] += 1
                    stats["lines_created"] += n_lines

                if dry_run:
                    transaction.set_rollback(True)

            return render(request, "admin/sales/import_excel.html", {
                **ctx_base,
                "step": 3,
                "stats": stats,
                "dry_run": dry_run,
            })

        # Fallback
        return redirect(reverse("admin:sales_salesorder_import"))


# ── Inject sales stats into sales app_index context ────────────────────────────

def _get_sales_stats():
    try:
        from django.db.models import Count
        qs = SalesOrder.objects.values("status").annotate(n=Count("pk"))
        by_status = {row["status"]: row["n"] for row in qs}

        # ті самі правила, що фільтри списку, куди ведуть плитки (?overdue=1, ?shipped_period=month)
        overdue = _overdue(SalesOrder.objects.all()).count()
        shipped_month = _shipped_this_month(SalesOrder.objects.all()).count()

        return {
            "received":      by_status.get("received", 0),
            "processing":    by_status.get("processing", 0),
            "overdue":       overdue,
            "shipped_month": shipped_month,
        }
    except Exception:
        return {"received": "—", "processing": "—", "overdue": "—", "shipped_month": "—"}


def _parcel_split_link(order):
    """«✂️» біля «🚚 Створити відправлення» в картці замовлення, поки посилок у замовлення ще немає (з посилками —
    смуга «📦 Відправлено частинами» вгорі): є відправлення на все замовлення — «Відправили лише частину?» →
    блок «📦 Що в цій посилці» останнього з них; відправлень немає — «Відправити лише частину» → той самий блок
    у формі нового відправлення. Скасоване замовлення — нічого."""
    try:
        from django.urls import reverse
        from shipping.services import parcels
        if order.status == "cancelled" or not order.lines.exists():
            return None
        if parcels.has_parcels(order):
            # уже частинами: кнопка на залишок, поки щось не лежить у жодній посилці
            p = parcels.progress(order)
            if p.to_pack <= 0:
                return None
            return {"url": reverse("admin:shipping_shipment_create", args=[order.pk]) + "#parcel-card",
                    "label": "🚚 Відправити залишок", "primary": True,
                    "title": f"Ще не в жодній посилці: {p.unpacked_text()}"}
        whole = parcels.whole_parcels(order)
        if whole:
            s = whole[-1]
            return {"url": reverse("admin:shipping_shipment_detail", args=[s.pk]) + "#parcel",
                    "label": "✂️ Відправили лише частину?",
                    "title": f"Відправлення #{s.pk} записане як усе замовлення. Якщо в коробці була лише частина — "
                             f"вкажіть, що в ній: замовлення лишиться відкритим для решти."}
        if order.status not in ("received", "processing"):
            return None
        return {"url": reverse("admin:shipping_shipment_create", args=[order.pk]) + "#parcel-card",
                "label": "✂️ Відправити лише частину",
                "title": "Нове відправлення, у якому ви вкажете, скільки чого лежить у коробці; решта замовлення "
                         "лишиться відкритою."}
    except Exception:
        return None


def _parcels_info(order):
    """Блок «📦 Відправлено частинами» в картці замовлення: лише коли в замовленні є посилки (частини)."""
    try:
        from django.urls import reverse
        from shipping.services import parcels
        if not parcels.has_parcels(order):
            return None
        p = parcels.progress(order)
        return {
            "sent": parcels.qty_text(p.out), "ordered": parcels.qty_text(p.ordered),
            "remainder": p.left_text(), "to_pack": p.to_pack > 0,
            "parcels": [{"pk": x["shipment"].pk, "n": x["n"], "status": x["shipment"].get_status_display(),
                         "whole": x["whole"], "qty": parcels.qty_text(x["qty"]),
                         "url": reverse("admin:shipping_shipment_detail", args=[x["shipment"].pk])}
                        for x in p.parcels],
            "new_url": reverse("admin:shipping_shipment_create", args=[order.pk]),
        }
    except Exception:
        return None


def _sync_order_from_active_shipment(order) -> None:
    """Syncs shipping fields on order from its active (non-cancelled/error) shipment.

    Updates only fields that are stale or empty. Never overwrites user-edited data
    unless the existing value clearly belongs to a cancelled shipment (tracking_number).
    Silent — any exception is swallowed.
    """
    try:
        shipment = (
            order.shipments
                 .exclude(status__in=("cancelled", "error"))
                 .order_by("-pk")
                 .first()
        )
        if not shipment:
            return

        changed_fields = []

        # tracking_number: replace only if current belongs to a cancelled shipment
        new_tn = shipment.tracking_number
        if new_tn and new_tn != order.tracking_number:
            cancelled_tns = set(
                order.shipments.filter(status="cancelled")
                               .values_list("tracking_number", flat=True)
            )
            if not order.tracking_number or order.tracking_number in cancelled_tns:
                order.tracking_number = new_tn
                changed_fields.append("tracking_number")

        # shipping_cost: fill from carrier_price if order still shows 0
        if shipment.carrier_price and (not order.shipping_cost or order.shipping_cost == 0):
            order.shipping_cost = shipment.carrier_price
            changed_fields.append("shipping_cost")

        # shipping_currency: fill if empty
        if shipment.carrier_currency and not order.shipping_currency:
            order.shipping_currency = shipment.carrier_currency
            changed_fields.append("shipping_currency")

        # shipping_courier: fill if empty, derive from carrier name/type
        if not order.shipping_courier:
            courier = (
                shipment.carrier_service
                or (shipment.carrier.get_carrier_type_display() if shipment.carrier else "")
            )
            if courier:
                order.shipping_courier = courier
                changed_fields.append("shipping_courier")

        # lieferschein_nr: fill from Jumingo order number if empty
        if not order.lieferschein_nr and shipment.jumingo_order_number:
            order.lieferschein_nr = shipment.jumingo_order_number
            changed_fields.append("lieferschein_nr")

        if changed_fields:
            order.save(update_fields=changed_fields)
    except Exception:
        pass


_orig_sales_app_index = admin.site.app_index


def _sales_app_index(request, app_label, extra_context=None):
    if app_label == "sales":
        extra_context = extra_context or {}
        extra_context["sales_stats"] = _get_sales_stats()
    return _orig_sales_app_index(request, app_label, extra_context)


admin.site.app_index = _sales_app_index


from . import admin_invoices  # noqa: E402,F401 — 🧾 Рахунки (Rechnung): пункт меню й налаштування
