"""
suppliers/admin_mouser.py — 🧮 Оцінка BOM (Mouser), 📜 Замовлення Mouser, 🔌 Підключення Mouser.

Сторінки (розділ «🏭 Постачальники»):
  /admin/suppliers/bomestimate/                — оцінки BOM;
  …/bomestimate/new/                           — файл / вставка / BOM товару → колонки → оцінка (пошук у фоні);
  …/bomestimate/<pk>/work/                     — позиції, деталі Mouser, ціни для тиражів, кошик, закупівля;
  …/bomestimate/<pk>/action/                   — POST: price, settings, choose, skip, edit, add, delete, cart,
                                                 cart_refresh, rename, alt_all (🔁 заміни для всіх у фоні);
  …/bomestimate/<pk>/job/<id>/                 — стан пошуку у фоні (JSON);
  …/bomestimate/<pk>/search/?q=                — пошук деталі на Mouser для позиції (JSON);
  …/bomestimate/<pk>/alt/                      — 🔁 заміна для позиції (suppliers/services/mouser_alt.py):
                                                 GET ?line= — останній результат (JSON), POST line, ai — пошук у фоні;
  …/bomestimate/<pk>/export/ · csv/?boards=    — Excel оцінки · CSV для Mouser BOM Tool;
  …/bomestimate/<pk>/mouser-xlsx/?boards=      — ⬇ Excel для швидкого завантаження на mouser.de (BOM Tool);
  …/bomestimate/compare/?a=&b=[&boards=]      — ⚖️ порівняння двох оцінок (suppliers/services/bom_compare.py),
                                                 «було» — старіша (keep=1 — як вибрано), export=xlsx — Excel;
                                                 дія списку «⚖️ Порівняти дві оцінки BOM»;
  …/bomestimate/mouser-orders/                 — історія замовлень Mouser, імпорт у закупівлі (POST);
  …/bomestimate/mouser-orders/detail/          — що в замовленні (JSON);
  /admin/suppliers/mousersettings/             — ключі, регіон, як рахувати, авто-імпорт; …/check/ — перевірка.

Права: перегляд — suppliers.view_bomestimate, нова оцінка — add, перерахунок / кошик / зміни — change; імпорт
замовлень — inventory.add_purchaseorder; налаштування (ключі) — лише адміністратор Minerva.
"""
from __future__ import annotations

import json
import secrets
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.http import Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.html import format_html

from suppliers.models import BomEstimate, BomLine, MouserChoice, MouserSettings
from suppliers.services import bom, bom_columns, bom_compare, bom_mail, mouser_alt
from suppliers.services.mouser import MouserError, norm, to_decimal

TABLE_TTL = 3600
STATE_ICONS = {"ok": "✅", "short": "⚠️", "stock": "📦", "none": "✗", "no_price": "❔", "skip": "—"}
MARKS = ("short", "chosen", "break", "stock")     # фільтри за значками над таблицею (row_marks)


def row_marks(line, cells) -> list:
    """Значки рядка для фільтрів: ⚠️ short — на якийсь тираж на складі Mouser менше, ніж купити; ✋ chosen —
    деталь вибрала людина; 💡 break — купуємо більше за вигіднішим ступенем ціни; 📦 stock — частина з нашого складу."""
    out = []
    if any(c.get("state") == "short" for c in cells):
        out.append("short")
    if line.match == BomLine.CHOSEN:
        out.append("chosen")
    if any(c.get("note") and c.get("state") in ("ok", "short") for c in cells):
        out.append("break")
    if any(c.get("state") == "stock" or c.get("from_stock") for c in cells):
        out.append("stock")
    return out
PERIODS = [(30, "30 днів"), (60, "60 днів"), (90, "90 днів"), (180, "пів року"), (365, "рік"), (730, "2 роки")]


def picture(line, part) -> dict:
    """🖼 Фото позиції: деталь Mouser, інакше фото товару Minerva → {src, href, title} або {}."""
    src = bom.image_url(part)
    if src:
        return {"src": src, "href": (part or {}).get("url") or src, "title": "Фото Mouser — відкрити деталь на Mouser",
                "ext": True}
    if line.product_id:
        from inventory import thumbs
        src = thumbs.thumb_url(line.product)
        if src:
            return {"src": src, "href": thumbs.image_href(line.product) or src, "title": "Фото товару Minerva",
                    "ext": False}
    return {}


def _can(request, action, model="bomestimate", app="suppliers"):
    return request.user.has_perm(f"{app}.{action}_{model}")


def num(value, places=2) -> str:
    """1234.5 → «1 234,50»; None → «—»."""
    if value is None or value == "":
        return "—"
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return str(value)
    s = f"{d:,.{places}f}".replace(",", " ").replace(".", ",")
    return s


def qty_text(value) -> str:
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return str(value)
    return f"{d.normalize():f}" if d != d.to_integral() else str(int(d))


def unit_text(value) -> str:
    """Ціна за штуку — до 4 знаків, без зайвих нулів (0,0123 / 1,25)."""
    if value is None:
        return "—"
    d = Decimal(str(value))
    places = 4 if d < 1 else 2
    return num(d, places)


# ── 🔌 Підключення Mouser ─────────────────────────────────────────────────────

class MouserSettingsForm(forms.ModelForm):
    class Meta:
        model = MouserSettings
        fields = "__all__"
        widgets = {"search_key": forms.PasswordInput(render_value=True),
                   "order_key": forms.PasswordInput(render_value=True)}


@admin.register(MouserSettings)
class MouserSettingsAdmin(admin.ModelAdmin):
    form = MouserSettingsForm
    readonly_fields = ("orders_synced_at", "orders_result", "check_panel", "usage")
    autocomplete_fields = ()
    raw_id_fields = ("supplier",)
    fieldsets = (
        ("🔑 Ключі Mouser API", {"fields": ("search_key", "order_key", "check_panel", "usage"),
                                "description": "My Mouser → APIs: Search API — пошук і ціни (30 запитів на хвилину, "
                                               "1000 на день), Cart / Order API — кошик і історія замовлень."}),
        ("🌍 Регіон і сайт", {"fields": ("country_code", "currency_code", "site", "cart_url")}),
        ("🧮 Оцінка BOM — за замовчуванням", {"fields": ("spare_pct", "use_stock", "optimize_breaks")}),
        ("📜 Замовлення Mouser → закупівлі", {"fields": ("orders_auto", "orders_interval_hours", "orders_days",
                                                         "supplier", "orders_synced_at", "orders_result")}),
    )

    def has_module_permission(self, request):
        return self._admin(request)

    def has_add_permission(self, request):
        return not MouserSettings.objects.exists() and self._admin(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return self._admin(request)

    def has_view_permission(self, request, obj=None):
        return self._admin(request)

    @staticmethod
    def _admin(request):
        from core.utils import is_minerva_admin
        return bool(request.user.is_active and request.user.is_staff and is_minerva_admin(request.user))

    def changelist_view(self, request, extra_context=None):
        MouserSettings.get()
        return redirect(reverse("admin:suppliers_mousersettings_change", args=[1]))

    def get_urls(self):
        view = self.admin_site.admin_view
        return [path("check/", view(self.check_view), name="suppliers_mousersettings_check")] + super().get_urls()

    @admin.display(description="Перевірка")
    def check_panel(self, obj):
        url = reverse("admin:suppliers_mousersettings_check")
        return format_html(
            '<button type="button" class="button" id="ms-check" data-url="{}">🔌 Перевірити зв’язок</button> '
            '<span id="ms-check-out" class="help"></span>'
            '<script>(function(){{var b=document.getElementById("ms-check");if(!b)return;b.onclick=function(){{'
            'var o=document.getElementById("ms-check-out");o.textContent="⏳ …";'
            'var f=b.closest("form"),d=new FormData();["search_key","order_key","country_code","currency_code"]'
            '.forEach(function(n){{var i=f.querySelector("[name="+n+"]");if(i)d.append(n,i.value);}});'
            'd.append("csrfmiddlewaretoken",f.querySelector("[name=csrfmiddlewaretoken]").value);'
            'fetch(b.dataset.url,{{method:"POST",body:d,credentials:"same-origin"}}).then(function(r){{return r.json();}})'
            '.then(function(j){{o.textContent="";(j.sections||[]).forEach(function(s){{var e=document.createElement("div");'
            'e.textContent=(s.ok?"✓ ":"✗ ")+s.name+" — "+s.text;e.style.color=s.ok?"var(--success-fg,#2e7d32)":'
            '"var(--error-fg,#c62828)";o.appendChild(e);}});}}).catch(function(){{o.textContent="✗ Немає відповіді";}});}};}})();'
            '</script>', url)

    @admin.display(description="Сьогодні")
    def usage(self, obj):
        from suppliers.services.mouser import DAY_LIMIT, calls_today
        return f"Запитів Search API сьогодні: {calls_today()} з {DAY_LIMIT}"

    def check_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self._admin(request):
            return JsonResponse({"error": "Немає права"}, status=403)
        import datetime
        from suppliers.services.mouser import Client
        cfg = MouserSettings.get()
        sk = (request.POST.get("search_key") or "").strip() or cfg.search_key
        ok_ = (request.POST.get("order_key") or "").strip() or cfg.order_key
        client = Client(search_key=sk, order_key=ok_, country=request.POST.get("country_code") or cfg.country_code,
                        currency=request.POST.get("currency_code") or cfg.currency_code)
        sections = []
        if sk:
            try:
                parts = client.search_numbers(["LM358DR"], exact=True)
                p = parts[0] if parts else None
                text = (f"знайдено {p['mouser_pn']}: {p['stock']} шт на складі, від "
                        f"{p['breaks'][0][1] if p['breaks'] else '—'} {p['currency']}") if p else "відповідь є, деталь не знайдено"
                sections.append({"name": "Search API", "ok": True, "text": text})
            except MouserError as e:
                sections.append({"name": "Search API", "ok": False, "text": str(e)})
        else:
            sections.append({"name": "Search API", "ok": False, "text": "ключ не вписано"})
        if ok_:
            try:
                today = timezone.localdate()
                rows = client.order_history(today - datetime.timedelta(days=90), today)
                sections.append({"name": "Cart / Order API", "ok": True,
                                 "text": f"замовлень за 90 днів: {len(rows)}"})
            except MouserError as e:
                sections.append({"name": "Cart / Order API", "ok": False, "text": str(e)})
        else:
            sections.append({"name": "Cart / Order API", "ok": False, "text": "ключ не вписано (кошик і замовлення "
                                                                              "не працюватимуть)"})
        return JsonResponse({"sections": sections})


@admin.register(MouserChoice)
class MouserChoiceAdmin(admin.ModelAdmin):
    list_display = ("mpn", "mouser_pn", "user", "updated_at")
    search_fields = ("mpn", "mouser_pn")
    readonly_fields = ("mpn_key", "user", "updated_at")
    fields = ("mpn", "mouser_pn", "mpn_key", "user", "updated_at")

    def has_module_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        obj.mpn_key = norm(obj.mpn)[:120]
        obj.user = request.user
        super().save_model(request, obj, form, change)


# ── 🧮 Оцінки BOM ─────────────────────────────────────────────────────────────

class BomNewForm(forms.Form):
    name = forms.CharField(label="Назва", max_length=200, required=False)
    file = forms.FileField(label="Файл BOM (.xlsx, .csv, .txt)", required=False)
    text = forms.CharField(label="…або вставте таблицю (з Excel / Altium / KiCad)", required=False,
                           widget=forms.Textarea(attrs={"rows": 6}))
    product = forms.CharField(label="…або BOM товару Minerva (артикул)", max_length=255, required=False)
    boards = forms.CharField(label="Тиражі (плат / виробів)", max_length=100, initial="1, 10, 100")
    project = forms.CharField(label="Проєкт (код P-… або #id, необов’язково)", max_length=40, required=False)


def _project(value):
    value = str(value or "").strip()
    if not value:
        return None
    from projects.models import Project
    if value.lstrip("#").isdigit():
        return Project.objects.filter(pk=int(value.lstrip("#"))).first()
    return Project.objects.filter(code__iexact=value).first()


PREVIEW_MAX = 500                       # рядків у перегляді кроку 2 (більше позицій BOM і не приймає — bom.MAX_LINES)


def _preview(token, name, headers, rows) -> dict:
    """Крок 2: усі рядки таблиці (до PREVIEW_MAX) і що з кожного вийде за вгаданими колонками — позиція N, додано до
    позиції N (той самий MPN), «не купувати» (DNP), пропущено (порожній, «Total», примітка); підсумок позицій."""
    guessed = bom.guess(headers)
    states = []
    try:
        lines = bom.rows_to_lines(headers, rows, guessed, states=states)
    except bom.BomError:
        lines, states = None, []
    shown = rows[:PREVIEW_MAX]
    out_rows = [{"cells": r, "state": states[i] if i < len(states) else None} for i, r in enumerate(shown)]
    summary = None
    if lines is not None:
        summary = {"lines": len(lines), "buy": sum(1 for x in lines if not x["skip"]),
                   "skip": sum(1 for x in lines if x["skip"]),
                   "merged": sum(1 for s in states if s[0] == "merged"),
                   "ignored": sum(1 for s in states if s[0] == "ignored")}
    return {"token": token, "name": name, "rows": out_rows, "count": len(rows), "shown": len(shown),
            "summary": summary,
            "cols": [{"i": i, "head": h, "field": guessed.get(i, "")} for i, h in enumerate(headers)],
            "fields": [(f, bom.FIELD_LABELS[f]) for f in bom.FIELDS]}


@admin.register(BomEstimate)
class BomEstimateAdmin(admin.ModelAdmin):
    list_display = ("name_col", "source", "lines_col", "status", "totals_col", "cart_col", "po_col", "owner",
                    "created_at")
    list_filter = ("status", "source")
    search_fields = ("name", "source_name", "lines__mpn", "lines__mouser_pn")
    list_per_page = 50
    actions = ["compare_selected"]

    @admin.action(description="⚖️ Порівняти дві оцінки BOM", permissions=["view"])
    def compare_selected(self, request, queryset):
        ests = list(queryset.order_by("created_at", "pk").values_list("pk", flat=True)[:3])
        if len(ests) != 2:
            self.message_user(request, "Виберіть рівно дві оцінки BOM — «було» і «стало».", messages.WARNING)
            return None
        return redirect(reverse("admin:suppliers_bomestimate_compare") + f"?a={ests[0]}&b={ests[1]}")

    def get_queryset(self, request):
        from django.db.models import Count
        return super().get_queryset(request).select_related("owner", "purchase_order").annotate(_n=Count("lines"))

    @admin.display(description="Назва", ordering="name")
    def name_col(self, obj):
        return format_html('<a href="{}">🧮 {}</a>', reverse("admin:suppliers_bomestimate_work", args=[obj.pk]),
                           obj.name)

    @admin.display(description="Позицій", ordering="_n")
    def lines_col(self, obj):
        return obj._n

    @admin.display(description="Сума за тиражами")
    def totals_col(self, obj):
        s = obj.summary or {}
        cur = s.get("currency") or obj.currency
        parts = [f"{v['boards']} шт: {num(v['total'])} {cur}" for v in s.get("variants") or []]
        return " · ".join(parts) or "—"

    @admin.display(description="Кошик")
    def cart_col(self, obj):
        return f"🛒 ×{obj.cart_boards}" if obj.cart_key else "—"

    @admin.display(description="Закупівля")
    def po_col(self, obj):
        po = obj.purchase_order
        if not po:
            return "—"
        return format_html('<a href="{}">{}</a> <span class="help">{}</span>',
                           reverse("admin:inventory_purchaseorder_change", args=[po.pk]), po, po.get_status_display())

    def add_view(self, request, form_url="", extra_context=None):
        return redirect(reverse("admin:suppliers_bomestimate_new"))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if str(object_id).isdigit():
            return redirect(reverse("admin:suppliers_bomestimate_work", args=[int(object_id)]))
        return super().change_view(request, object_id, form_url, extra_context)

    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path("new/", view(self.new_view), name="suppliers_bomestimate_new"),
            path("compare/", view(self.compare_view), name="suppliers_bomestimate_compare"),
            path("mouser-orders/", view(self.orders_view), name="suppliers_bomestimate_orders"),
            path("mouser-orders/detail/", view(self.order_detail_view), name="suppliers_bomestimate_order_detail"),
            path("<int:pk>/work/", view(self.work_view), name="suppliers_bomestimate_work"),
            path("<int:pk>/action/", view(self.action_view), name="suppliers_bomestimate_action"),
            path("<int:pk>/job/<str:job_id>/", view(self.job_view), name="suppliers_bomestimate_job"),
            path("<int:pk>/search/", view(self.search_view), name="suppliers_bomestimate_search"),
            path("<int:pk>/alt/", view(self.alt_view), name="suppliers_bomestimate_alt"),
            path("<int:pk>/export/", view(self.export_view), name="suppliers_bomestimate_export"),
            path("<int:pk>/csv/", view(self.csv_view), name="suppliers_bomestimate_csv"),
            path("<int:pk>/mouser-xlsx/", view(self.mouser_xlsx_view), name="suppliers_bomestimate_mouser_xlsx"),
            path("export-columns/", view(self.columns_view), name="suppliers_bomestimate_columns"),
            path("<int:pk>/mail/", view(self.mail_view), name="suppliers_bomestimate_mail"),
            path("<int:pk>/bom-xlsx/", view(self.bom_xlsx_view), name="suppliers_bomestimate_bom_xlsx"),
        ] + super().get_urls()

    def _ctx(self, request, title, **kw):
        return {**self.admin_site.each_context(request), "title": title, "opts": self.model._meta,
                "list_url": reverse("admin:suppliers_bomestimate_changelist"),
                "orders_url": reverse("admin:suppliers_bomestimate_orders"),
                "settings_url": reverse("admin:suppliers_mousersettings_changelist"),
                "is_admin": MouserSettingsAdmin._admin(request), "cfg": MouserSettings.get(), **kw}

    def _estimate(self, request, pk):
        est = self.get_queryset(request).filter(pk=pk).first()
        if est is None or not self.has_view_permission(request, est):
            raise Http404
        return est

    # ── нова оцінка ──
    def new_view(self, request):
        from core.shared_cache import cache
        if not _can(request, "add"):
            raise Http404
        form = BomNewForm(request.POST or None, request.FILES or None)
        table = None
        if request.method == "POST" and request.POST.get("stage") == "create":
            token = request.POST.get("token") or ""
            stored = cache.get(f"bom-table:{request.user.pk}:{token}") if token else None
            if stored is None:
                self.message_user(request, "Таблиця застаріла — завантажте BOM ще раз.", messages.ERROR)
                return redirect(reverse("admin:suppliers_bomestimate_new"))
            mapping = {}
            for i in range(len(stored["headers"])):
                f = request.POST.get(f"col_{i}") or ""
                if f in bom.FIELDS and f not in mapping.values():
                    mapping[i] = f
            try:
                lines = bom.rows_to_lines(stored["headers"], stored["rows"], mapping)
                est = bom.create(request.user, stored["name"], lines, source=stored["source"],
                                 source_name=stored["source_name"], project=_project(stored.get("project")),
                                 boards=stored["boards"])
            except bom.BomError as e:
                self.message_user(request, str(e), messages.ERROR)
                return redirect(reverse("admin:suppliers_bomestimate_new"))
            cache.delete(f"bom-table:{request.user.pk}:{token}")
            return self._start(request, est)
        if request.method == "POST" and form.is_valid():
            cd = form.cleaned_data
            if cd["product"]:
                from inventory.services.stock import resolve_sku
                product = resolve_sku(cd["product"])
                if product is None or not product.components.exists():
                    self.message_user(request, f"У товару «{cd['product']}» немає BOM (компонентів).", messages.ERROR)
                else:
                    est = bom.create(request.user, cd["name"] or f"BOM {product.sku}", bom.from_product(product),
                                     source=BomEstimate.SRC_PRODUCT, source_name=product.sku, product=product,
                                     project=_project(cd["project"]), boards=cd["boards"])
                    return self._start(request, est)
            else:
                upload = cd.get("file")
                try:
                    if upload:
                        if upload.size > 5 * 1024 * 1024:
                            raise bom.BomError("Файл більший за 5 МБ.")
                        headers, rows = bom.read_table(upload.read(), upload.name)
                        source, source_name = BomEstimate.SRC_FILE, upload.name
                    elif cd["text"].strip():
                        headers, rows = bom.read_table(cd["text"], "")
                        source, source_name = BomEstimate.SRC_PASTE, ""
                    else:
                        raise bom.BomError("Виберіть файл, вставте таблицю або впишіть артикул товару.")
                except bom.BomError as e:
                    self.message_user(request, str(e), messages.ERROR)
                else:
                    token = secrets.token_hex(8)
                    name = cd["name"] or (source_name.rsplit(".", 1)[0] if source_name else "BOM")
                    cache.set(f"bom-table:{request.user.pk}:{token}", {
                        "headers": headers, "rows": rows, "name": name, "source": source,
                        "source_name": source_name, "boards": cd["boards"], "project": cd["project"]}, TABLE_TTL)
                    table = _preview(token, name, headers, rows)
        return TemplateResponse(request, "admin/suppliers/bom_new.html", self._ctx(
            request, "🧮 Нова оцінка BOM", form=form, table=table))

    def _start(self, request, est):
        url = reverse("admin:suppliers_bomestimate_work", args=[est.pk])
        if not MouserSettings.get().search_key:
            self.message_user(request, "BOM збережено, але ключа Mouser Search API ще немає — впишіть його в "
                                       "«🔌 Підключення Mouser» і натисніть «🔄 Перерахувати».", messages.WARNING)
            return redirect(url)
        job = bom.start(est, request.user)
        return redirect(f"{url}?job={job}")

    # ── сторінка оцінки ──
    def work_view(self, request, pk):
        est = self._estimate(request, pk)
        data = bom.plan(est, save=False)
        before = bom.bought_before([r["line"] for r in data["rows"]])
        cur = data["currency"]
        rows = []
        mark_counts = dict.fromkeys(MARKS, 0)
        for r in data["rows"]:
            ln, p = r["line"], r["part"]
            cells = []
            for c in r["cells"]:
                cells.append({**c, "icon": STATE_ICONS.get(c.get("state"), ""),
                              "qty_t": qty_text(c["qty"]) if c.get("qty") else "",
                              "unit_t": unit_text(c.get("unit")) if c.get("unit") is not None else "",
                              "total_t": num(c.get("total")) if c.get("total") is not None else ""})
            marks = row_marks(ln, r["cells"])
            for m in marks:
                mark_counts[m] += 1
            rows.append({"line": ln, "part": p, "cells": cells, "qty_per": qty_text(ln.qty_per),
                         "marks": " ".join(marks), "pic": picture(ln, p),
                         "have": qty_text(r["have"]) if r["have"] is not None else None,
                         "breaks": [(b[0], unit_text(to_decimal(b[1]))) for b in (p.get("breaks") or [])[:8]],
                         "before": [{**b, "qty_t": qty_text(b["qty"]), "unit_t": unit_text(b["unit"])
                                     if b["unit"] is not None else ""} for b in before.get(ln.pk, [])],
                         "edit": json.dumps({"id": ln.pk, "mpn": ln.mpn, "manufacturer": ln.manufacturer,
                                             "description": ln.description, "qty_per": qty_text(ln.qty_per),
                                             "refs": ln.refs[:500]}, ensure_ascii=False)})
        variants = [{**v, "total_t": num(v["total"]), "per_board_t": unit_text(v["per_board"])}
                    for v in data["variants"]]
        cart = est.cart or {}
        from suppliers.services import mouser_cart
        return TemplateResponse(request, "admin/suppliers/bom_work.html", self._ctx(
            request, f"🧮 {est.name}", est=est, rows=rows, variants=variants, counts=data["counts"], currency=cur,
            boards=data["boards"], cart=cart, cart_link=mouser_cart.cart_link(est) if est.cart_key else "",
            cart_items=[{**it, "unit_t": unit_text(to_decimal(it.get("unit"))), "total_t": num(it.get("total"))}
                        for it in cart.get("items") or []],
            cart_total_t=num(cart.get("merchandise")) if cart.get("merchandise") else "",
            can_change=self.has_change_permission(request, est), job=request.GET.get("job") or "",
            has_search_key=bool(MouserSettings.get().search_key), has_order_key=bool(MouserSettings.get().order_key),
            can_po=request.user.has_perm("inventory.add_purchaseorder"), ai_ready=mouser_alt.ai_ready(),
            alt_targets=len(mouser_alt.targets(est)), alt_max=mouser_alt.LINES_MAX,
            cols=bom_columns.ui(request.user), marks=mark_counts, others=self._others(request, est.pk),
            mail_langs=[(c, bom_mail.LANG_NAMES[c]) for c in bom_mail.LANGS]))

    def _others(self, request, but=None, limit=200):
        qs = BomEstimate.objects.filter(pk__in=self.get_queryset(request).values("pk")).order_by("-created_at", "-pk")
        if but:
            qs = qs.exclude(pk=but)
        return list(qs.values("pk", "name", "created_at")[:limit])

    # ── ⚖️ порівняння двох оцінок ──
    def compare_view(self, request):
        """⚖️ ?a=&b=[&boards=1, 10, 100][&keep=1][&export=xlsx] — без запитів до Mouser (bom_compare)."""
        ids = [str(request.GET.get(k) or "").strip() for k in ("a", "b")]
        if not all(x.isdigit() for x in ids):
            messages.warning(request, "Виберіть дві оцінки BOM — «було» і «стало».")
            return redirect(reverse("admin:suppliers_bomestimate_changelist"))
        a, b = (self._estimate(request, int(x)) for x in ids)
        if a.pk == b.pk:
            messages.warning(request, "Виберіть дві різні оцінки BOM.")
            return redirect(reverse("admin:suppliers_bomestimate_work", args=[a.pk]))
        if not request.GET.get("keep") and (b.created_at, b.pk) < (a.created_at, a.pk):
            a, b = b, a
        raw = " ".join(str(request.GET.get("boards") or "").split())[:100]
        res = bom_compare.compare(a, b, bom.parse_boards(raw) if raw else None)
        if request.GET.get("export") == "xlsx":
            resp = HttpResponse(bom_compare.xlsx(res), content_type=bom_mail.XLSX)
            resp["Content-Disposition"] = content_disposition_header(True, bom_compare.file_name(a, b))
            return resp
        cur = res["currency"]
        rows = []
        last = len(res["boards"]) - 1
        for r in res["rows"]:
            cells = []
            for c in r["cells"]:
                cells.append({"boards": c["boards"], "a": self._cmp_cell(c["a"]), "b": self._cmp_cell(c["b"]),
                              "a_total": self._cmp_total(c["a"], c["a_total"]),
                              "b_total": self._cmp_total(c["b"], c["b_total"]),
                              "diff": c["diff"], "diff_t": self._signed(c["diff"]),
                              "a_missing": c["a_missing"], "b_missing": c["b_missing"]})
            d = r["cells"][last]["diff"] if r["cells"] else None
            rows.append({**r, "cells": cells, "sort_diff": str(abs(d)) if d is not None else "0",
                         "a_v": self._cmp_side(r["a"]), "b_v": self._cmp_side(r["b"])})
        totals = [{**t, "a_t": num(t["a"]), "b_t": num(t["b"]) if t["b"] is not None else "—",
                   "diff_t": self._signed(t["diff"]),
                   "pct_t": (("+" if t["pct"] > 0 else "") + num(t["pct"], 1) + " %") if t["pct"] is not None else "",
                   "a_pb": unit_text(t["a_per_board"]),
                   "b_pb": unit_text(t["b_per_board"]) if t["b_per_board"] is not None else "—",
                   "parts": [(bom_compare.KIND_LABELS[k], self._signed(v), v) for k, v in t["by_kind"]]}
                  for t in res["totals"]]
        diffs = sum(n for k, n in res["counts"].items() if k != "same")
        yes = {True: "так", False: "ні"}
        settings_diff = [f"{label}: A {va}, B {vb}" for label, va, vb in (
            ("запас на втрати", f"{a.spare_pct} %", f"{b.spare_pct} %"),
            ("наш склад", yes[a.use_stock], yes[b.use_stock]),
            ("вигідніший ступінь ціни", yes[a.optimize_breaks], yes[b.optimize_breaks])) if va != vb]
        others = self._others(request)
        for est in (a, b):
            if not any(o["pk"] == est.pk for o in others):
                others.append({"pk": est.pk, "name": est.name, "created_at": est.created_at})
        return TemplateResponse(request, "admin/suppliers/bom_compare.html", self._ctx(
            request, f"⚖️ {a.name} → {b.name}", a=a, b=b, res=res, rows=rows, totals=totals, currency=cur,
            boards_text=", ".join(str(x) for x in res["boards"]), last_boards=res["boards"][last],
            counts=res["counts"], kinds=[(k, bom_compare.KIND_LABELS[k], bom_compare.KIND_HELP[k], res["counts"][k])
                                         for k in bom_compare.KINDS], diffs=diffs, settings_diff=settings_diff,
            others=others, swap_url=reverse("admin:suppliers_bomestimate_compare")
            + f"?a={b.pk}&b={a.pk}&keep=1" + (f"&boards={raw}" if raw else ""),
            xlsx_url=reverse("admin:suppliers_bomestimate_compare")
            + f"?a={a.pk}&b={b.pk}&keep=1&export=xlsx" + (f"&boards={raw}" if raw else "")))

    @staticmethod
    def _signed(value) -> str:
        if value is None:
            return "—"
        return ("+" if value > 0 else "") + num(value)

    @staticmethod
    def _cmp_total(cell, total) -> str:
        """Сума сторони в комірці тиражу; «не купувати» або сторони немає — ''."""
        if total is None or not cell or cell["states"] <= {"skip"}:
            return ""
        return num(total)

    @staticmethod
    def _cmp_cell(c):
        """Комірка однієї сторони: «2 × 0,1330», 📦 зі складу, ✗ без ціни."""
        if not c:
            return None
        states = c["states"]
        if states <= {"skip"}:
            return {"text": "—", "cls": "spf-muted"}
        if c["missing"] and not c["qty"]:
            return {"text": "✗ без ціни", "cls": "bw-bad"}
        if not c["qty"] and c["from_stock"]:
            return {"text": f"📦 {c['from_stock']} зі складу", "cls": "spf-muted"}
        t = f"{c['qty']} × {unit_text(c['unit'])}" if c["unit"] is not None else f"{c['qty']} шт"
        if c["from_stock"]:
            t += f" + 📦 {c['from_stock']}"
        if c["missing"]:
            t += " · ✗ частина без ціни"
        return {"text": t, "cls": "bw-warn" if "short" in states else ""}

    @staticmethod
    def _cmp_side(s):
        if not s:
            return None
        return {**s, "qty_t": qty_text(s["qty_per"]), "mouser_t": ", ".join(s["mouser"]),
                "lines": len(s["line_ids"])}

    def job_view(self, request, pk, job_id):
        from suppliers.services import jobs
        self._estimate(request, pk)
        s = jobs.state(job_id, request.user)
        if s is None:
            return JsonResponse({"status": "gone"})
        return JsonResponse({"status": s.get("status"), "progress": s.get("progress"), "error": s.get("error"),
                             "message": (s.get("result") or {}).get("message", "")})

    def action_view(self, request, pk):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        est = self._estimate(request, pk)
        if not self.has_change_permission(request, est):
            raise Http404
        do = request.POST.get("do") or ""
        url = reverse("admin:suppliers_bomestimate_work", args=[est.pk])
        line = None
        if request.POST.get("line", "").isdigit():
            line = est.lines.filter(pk=int(request.POST["line"])).first()
        try:
            if do == "price":
                if not MouserSettings.get().search_key:
                    raise bom.BomError("Немає ключа Mouser Search API — «🔌 Підключення Mouser».")
                return redirect(f"{url}?job={bom.start(est, request.user)}")
            if do == "settings":
                est.boards = ", ".join(str(b) for b in bom.parse_boards(request.POST.get("boards")))
                try:
                    est.spare_pct = max(0, min(int(request.POST.get("spare_pct") or 0), 200))
                except ValueError:
                    pass
                est.use_stock = bool(request.POST.get("use_stock"))
                est.optimize_breaks = bool(request.POST.get("optimize_breaks"))
                if request.POST.get("name", "").strip():
                    est.name = request.POST["name"].strip()[:200]
                if "project" in request.POST:
                    est.project = _project(request.POST.get("project"))
                est.notes = (request.POST.get("notes") or est.notes or "")[:4000]
                est.save()
                bom.plan(est)
                self.message_user(request, "✓ Збережено й пораховано заново (без запитів до Mouser).")
            elif do == "choose" and line is not None:
                mouser_alt.take(line, request.POST.get("mouser_pn"), request.user)   # заміна — без нового запиту
                self.message_user(request, f"✋ Позиція {line.position}: {line.mouser_pn}" + (
                    f" ({line.part.get('mpn')}, {line.part.get('manufacturer')})"
                    if line.mpn and norm(line.part.get("mpn")) != norm(line.mpn) else ""))
            elif do == "alt_all":
                if not MouserSettings.get().search_key:
                    raise bom.BomError("Немає ключа Mouser Search API — «🔌 Підключення Mouser».")
                ai = bool(request.POST.get("ai")) and mouser_alt.ai_ready()
                job = mouser_alt.start_many(est, request.user, ai=ai, propose=bool(request.POST.get("propose")))
                return redirect(f"{url}?job={job}")
            elif do == "skip" and line is not None:
                line.skip = not line.skip
                line.save(update_fields=["skip"])
                bom.plan(est)
            elif do in ("edit", "add"):
                if do == "add":
                    line = BomLine(estimate=est, position=(est.lines.order_by("-position").values_list(
                        "position", flat=True).first() or 0) + 1)
                if line is None:
                    raise bom.BomError("Позицію не знайдено.")
                old = (line.mpn, line.manufacturer)
                line.mpn = (request.POST.get("mpn") or "").strip()[:120]
                line.manufacturer = (request.POST.get("manufacturer") or "").strip()[:120]
                line.description = (request.POST.get("description") or "").strip()[:300]
                line.refs = (request.POST.get("refs") or "").strip()[:4000]
                try:
                    line.qty_per = max(Decimal(str(request.POST.get("qty_per") or "1").replace(",", ".")), Decimal("0"))
                except InvalidOperation:
                    raise bom.BomError("Кількість на плату — число.")
                if do == "add" or old != (line.mpn, line.manufacturer):
                    line.match, line.mouser_pn, line.part, line.candidates = BomLine.PENDING, "", {}, []
                    from inventory.services.stock import resolve_sku
                    line.product = resolve_sku(line.mpn) if line.mpn else None
                line.save()
                bom.plan(est)
                self.message_user(request, f"✓ Позиція {line.position} збережена" + (
                    " — натисніть «🔄 Перерахувати», щоб знайти деталь" if not line.mouser_pn else ""))
            elif do == "delete" and line is not None:
                line.delete()
                bom.plan(est)
            elif do == "cart":
                from suppliers.services import mouser_cart
                boards = int(request.POST.get("boards") or 0)
                draft = bool(request.POST.get("draft_po")) and request.user.has_perm("inventory.add_purchaseorder")
                snap = mouser_cart.create(est, boards, request.user, draft=draft)
                est.refresh_from_db()
                msg = f"🛒 Кошик Mouser на {boards} шт: {len(snap.get('items') or [])} позицій"
                if snap.get("merchandise"):
                    msg += f", {num(snap['merchandise'])} {snap.get('currency') or ''}"
                if est.purchase_order_id and draft:
                    msg += f" · чернетка закупівлі {est.purchase_order}"
                self.message_user(request, msg)
                if snap.get("errors"):
                    self.message_user(request, f"Mouser: {snap['errors']}", messages.WARNING)
            elif do == "cart_refresh":
                from suppliers.services import mouser_cart
                mouser_cart.refresh(est)
                self.message_user(request, "🔄 Кошик прочитано з Mouser")
            elif do == "delete_estimate" and self.has_delete_permission(request, est):
                est.delete()
                self.message_user(request, "🗑 Оцінку видалено")
                return redirect(reverse("admin:suppliers_bomestimate_changelist"))
            else:
                raise bom.BomError("Невідома дія.")
        except (bom.BomError, MouserError) as e:
            self.message_user(request, str(e), messages.ERROR)
        anchor = f"#l{line.pk}" if line is not None and line.pk else ("#cart" if do.startswith("cart") else "")
        return redirect(url + anchor)

    def search_view(self, request, pk):
        est = self._estimate(request, pk)
        if not self.has_change_permission(request, est):
            return JsonResponse({"error": "Немає права"}, status=403)
        q = " ".join(str(request.GET.get("q") or "").split())[:120]
        if not q:
            return JsonResponse({"parts": []})
        from suppliers.services.mouser import Client
        try:
            client = Client()
            parts = client.search_numbers([q], exact=False) if " " not in q else []
            if not parts:
                parts = client.search_keyword(q, limit=20)
        except MouserError as e:
            return JsonResponse({"error": str(e)}, status=502)
        return JsonResponse({"parts": [{**bom._compact(p), "min": p["min"], "mult": p["mult"],
                                        "lead_time": p["lead_time"], "lead_days": p["lead_days"], "price_t": unit_text(to_decimal(
                                            p["breaks"][0][1])) if p["breaks"] else ""} for p in parts[:20]]})

    def alt_view(self, request, pk):
        """🔁 Заміна для позиції: GET ?line= — останній результат; POST line, ai — пошук у фоні → {job}."""
        est = self._estimate(request, pk)
        if not self.has_change_permission(request, est):
            return JsonResponse({"error": "Немає права"}, status=403)
        raw = request.POST.get("line") if request.method == "POST" else request.GET.get("line")
        line = est.lines.filter(pk=int(raw)).first() if str(raw or "").isdigit() else None
        if line is None:
            return JsonResponse({"error": "Позицію не знайдено"}, status=404)
        if request.method == "GET":
            res = mouser_alt.cached(line)
            if res:
                res = {**res, "parts": [{**c, "price_t": unit_text(to_decimal(c["price_need"])) if c.get("price_need")
                                         else ""} for c in res["parts"]]}
            return JsonResponse({"result": res, "ai_ready": mouser_alt.ai_ready(),
                                 "want": mouser_alt.labels(mouser_alt.line_specs(line))})
        if request.method != "POST":
            return HttpResponseNotAllowed(["GET", "POST"])
        if not MouserSettings.get().search_key:
            return JsonResponse({"error": "Немає ключа Mouser Search API — «🔌 Підключення Mouser»."}, status=400)
        ai = bool(request.POST.get("ai")) and mouser_alt.ai_ready()
        return JsonResponse({"job": mouser_alt.start_one(line, request.user, ai=ai)})

    def export_view(self, request, pk):
        """⬇ Excel усієї оцінки — колонки, які людина вибрала в «⚙ Колонки» (bom_columns)."""
        est = self._estimate(request, pk)
        lang = request.GET.get("lang") if request.GET.get("lang") in bom_mail.LANGS else "uk"
        data = bom_columns.estimate_xlsx(est, bom_columns.prefs(request.user)["estimate"], lang)
        resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(est, "Mouser_prices", "xlsx"))
        return resp

    def csv_view(self, request, pk):
        est = self._estimate(request, pk)
        from suppliers.services import mouser_cart
        try:
            boards = int(request.GET.get("boards") or 0)
            text = mouser_cart.csv_text(est, boards, bom_columns.prefs(request.user)["upload"])
        except (ValueError, bom.BomError) as e:
            raise Http404(str(e))
        resp = HttpResponse("﻿" + text, content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(est, f"Mouser_{boards}pcs", "csv"))
        return resp

    def mouser_xlsx_view(self, request, pk):
        """⬇ Excel для mouser.de: перший рядок — назви колонок, далі — що купити на тираж (mouser_cart.upload_rows)."""
        est = self._estimate(request, pk)
        from suppliers.services import mouser_cart
        try:
            boards = int(request.GET.get("boards") or 0)
            data = mouser_cart.xlsx_bytes(est, boards, bom_columns.prefs(request.user)["upload"])
        except (ValueError, bom.BomError) as e:
            raise Http404(str(e))
        resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(est, f"Mouser_{boards}pcs", "xlsx"))
        return resp

    def bom_xlsx_view(self, request, pk):
        """📋 BOM для листа (bom_mail.bom_xlsx) — щоб переглянути вкладення перед надсиланням."""
        est = self._estimate(request, pk)
        data = bom_mail.bom_xlsx(est, bom_mail.clean_lang(request.GET.get("lang")))
        resp = HttpResponse(data, content_type=bom_mail.XLSX)
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(est, "", "xlsx"))
        return resp

    def mail_view(self, request, pk):
        """✉️ Надіслати листом: GET — перегляд листа (bom_mail.preview), POST mode=draft — чернетка → «✏️ Написати»,
        mode=send — одразу зі скриньки людини. Право — як на «⬇ Excel» (перегляд оцінки)."""
        est = self._estimate(request, pk)
        src = request.POST if request.method == "POST" else request.GET
        args = {"lang": src.get("lang"), "attach": src.getlist("att"), "boards": src.get("boards") or None}
        try:
            if request.method == "GET":
                return JsonResponse(bom_mail.preview(est, request, **args))
            if request.method != "POST":
                return HttpResponseNotAllowed(["GET", "POST"])
            mail = {"to": src.get("to", ""), "cc": src.get("cc", ""), "subject": src.get("subject", ""),
                    "body": src.get("body", ""), **args}
            if src.get("mode") == "send":
                out = bom_mail.send(est, request, **mail)
                return JsonResponse({"ok": True, "text": f"✉️ Надіслано: {', '.join(out['to'] + out['cc'])} · "
                                                         f"вкладень {len(out['files'])} · з {out['from']}"})
            d = bom_mail.draft(est, request, **mail)
            return JsonResponse({"ok": True, "url": f"/email/compose/?draft={d.pk}"})
        except bom_mail.BomMailError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)

    def columns_view(self, request):
        """⚙ Колонки Excel — вибір людини (лише для неї): POST up / est_col + sections, reset — усі колонки."""
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_view_permission(request):
            raise Http404
        pk = request.POST.get("est") or ""
        back = (reverse("admin:suppliers_bomestimate_work", args=[int(pk)]) if pk.isdigit()
                else reverse("admin:suppliers_bomestimate_changelist"))
        sections = set(request.POST.getlist("sections"))
        try:
            if request.POST.get("reset"):
                bom_columns.save(request.user, reset=True)
                self.message_user(request, "⚙ Колонки Excel: знову всі.", messages.SUCCESS)
            else:
                bom_columns.save(request.user,
                                 upload=request.POST.getlist("up") if "upload" in sections else None,
                                 estimate=request.POST.getlist("est_col") if "estimate" in sections else None)
                self.message_user(request, "⚙ Колонки Excel збережено — лише для вас; діють у «📗 Excel», CSV "
                                           "і «⬇ Excel» усіх оцінок.", messages.SUCCESS)
        except bom_columns.ColumnsError as e:
            self.message_user(request, str(e), messages.ERROR)
        return redirect(back)

    # ── 📜 Замовлення Mouser ──
    def orders_view(self, request):
        from suppliers.services import mouser_orders
        if not (_can(request, "view") and request.user.has_perm("inventory.view_purchaseorder")):
            raise Http404
        can_import = request.user.has_perm("inventory.add_purchaseorder") and \
            request.user.has_perm("inventory.change_purchaseorder")
        try:
            days = int(request.GET.get("days") or request.POST.get("days") or MouserSettings.get().orders_days or 60)
        except ValueError:
            days = 60
        days = max(1, min(days, mouser_orders.MAX_DAYS))
        if request.method == "POST":
            if not can_import:
                raise Http404
            only = request.POST.getlist("order") if request.POST.get("which") != "all" else None
            try:
                out = mouser_orders.sync(days=days, user=request.user, only=only)
                self.message_user(request, "📥 " + out["text"])
                for m in out["messages"][:5]:
                    self.message_user(request, m, messages.WARNING)
            except MouserError as e:
                self.message_user(request, str(e), messages.ERROR)
            return redirect(f"{reverse('admin:suppliers_bomestimate_orders')}?days={days}")
        rows, error = [], ""
        try:
            rows = mouser_orders.history(days=days, fresh=bool(request.GET.get("fresh")))
        except MouserError as e:
            error = str(e)
        sup = None
        try:
            sup = mouser_orders.supplier() if rows else None
        except Exception:  # noqa: BLE001
            sup = None
        return TemplateResponse(request, "admin/suppliers/mouser_orders.html", self._ctx(
            request, "📜 Замовлення Mouser", rows=rows, error=error, days=days, periods=PERIODS,
            can_import=can_import, has_order_key=bool(MouserSettings.get().order_key),
            po_list=(reverse("admin:inventory_purchaseorder_changelist") + "?external_source__exact=mouser"),
            supplier=sup))

    def order_detail_view(self, request):
        from suppliers.services import mouser_orders
        if not (_can(request, "view") and request.user.has_perm("inventory.view_purchaseorder")):
            return JsonResponse({"error": "Немає права"}, status=403)
        web, sales = str(request.GET.get("web") or "")[:30], str(request.GET.get("sales") or "")[:30]
        try:
            d = mouser_orders.detail(web=web, sales=sales)
        except MouserError as e:
            return JsonResponse({"error": str(e)}, status=502)
        return JsonResponse({**d, "lines": [{**ln, "unit_t": unit_text(to_decimal(ln.get("unit"))),
                                             "total_t": num(ln.get("total"))} for ln in d.get("lines") or []],
                             "total_t": num(d.get("total"))})
