"""
suppliers/admin_mouser.py — 🧮 Оцінка BOM (Mouser, DigiKey, JLCPCB), 📜 Замовлення Mouser, 🔌 Підключення Mouser
(меню «🤖 API та скрипти» → Mouser).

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
from suppliers.services import bom, bom_columns, bom_compare, bom_eta, bom_mail, mouser_alt
from suppliers.services.mouser import MouserError, norm, to_decimal

TABLE_TTL = 3600
STATE_ICONS = {"ok": "✅", "short": "⚠️", "stock": "📦", "none": "✗", "no_price": "❔", "skip": "—"}
MARKS = ("short", "chosen", "break", "stock", "alt")   # фільтри за значками над таблицею (row_marks)


def row_marks(line, cells, swap=None) -> list:
    """Значки рядка для фільтрів: ⚠️ short — на якийсь тираж на складі Mouser менше, ніж купити; ✋ chosen —
    деталь вибрала людина; 💡 break — купуємо більше за вигіднішим ступенем ціни; 📦 stock — частина з нашого складу;
    🔁 alt — купуємо не ту деталь, що в BOM (mouser_alt.substitute: аналог, інший варіант MPN, підібрано за описом)."""
    out = []
    if any(c.get("state") == "short" for c in cells):
        out.append("short")
    if line.match == BomLine.CHOSEN:
        out.append("chosen")
    if any(c.get("note") and c.get("state") in ("ok", "short") for c in cells):
        out.append("break")
    if any(c.get("state") == "stock" or c.get("from_stock") for c in cells):
        out.append("stock")
    if swap:
        out.append("alt")
    return out
PERIODS = [(30, "30 днів"), (60, "60 днів"), (90, "90 днів"), (180, "пів року"), (365, "рік"), (730, "2 роки")]


def sort_values(line, part, row) -> dict:
    """↕ Значення рядка оцінки для сортування таблиці (клік по заголовку колонки, «↕ Сортувати»): pos, refs, mpn,
    qty (на 1 плату), stock (на складі платформи), unit (ціна за 1 шт першого ступеня), lead (строк, дн.), have
    (наш склад), t0… (сума на кожен тираж), w0… (⏱ коли буде на кожен тираж, днів від сьогодні — bom_eta.sort_key).
    Чого немає (деталь не знайдена, без ціни, «не купувати», строк невідомий) — без ключа: такі рядки в кінці за
    будь-якого напрямку."""
    part = part or {}
    out = {"pos": line.position or 0, "refs": (line.refs or "")[:60],
           "mpn": (line.mpn or line.description or "")[:60], "qty": str(line.qty_per or 0)}
    if part.get("mouser_pn") and not line.skip:
        out["stock"] = int(part.get("stock") or 0)
        first = (part.get("breaks") or [None])[0]
        unit = to_decimal(first[1]) if first else None
        if unit is not None:
            out["unit"] = str(unit)
        if part.get("lead_days"):
            out["lead"] = int(part["lead_days"])
    if row.get("have") is not None:
        out["have"] = str(row["have"])
    for i, c in enumerate(row.get("cells") or []):
        if c.get("total") is not None and c.get("state") != "skip":
            out[f"t{i}"] = str(c["total"])
        w = bom_eta.sort_key(c.get("eta"))
        if w is not None:
            out[f"w{i}"] = w
    return out


def picture(line, part, pname="Mouser") -> dict:
    """🖼 Фото позиції: деталь платформи (Mouser / DigiKey; JLCPCB — копія в Minerva), інакше фото товару Minerva →
    {src, href, title, ext} або {}."""
    src = bom.image_url(part)
    if src:
        return {"src": src, "href": (part or {}).get("url") or src,
                "title": f"Фото {pname} — відкрити деталь на {pname}", "ext": src.startswith("https://")}
    if line.product_id:
        from inventory import thumbs
        src = thumbs.thumb_url(line.product)
        if src:
            return {"src": src, "href": thumbs.image_href(line.product) or src, "title": "Фото товару Minerva",
                    "ext": False}
    return {}


def _can(request, action, model="bomestimate", app="suppliers"):
    return request.user.has_perm(f"{app}.{action}_{model}")


def _home_currency() -> str:
    from offers.pricing import home_currency
    return home_currency()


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
    list_display = ("mpn", "platform", "mouser_pn", "user", "updated_at")
    list_filter = ("platform",)
    search_fields = ("mpn", "mouser_pn")
    readonly_fields = ("mpn_key", "user", "updated_at")
    fields = ("platform", "mpn", "mouser_pn", "mpn_key", "user", "updated_at")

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


def _platforms_of(request) -> list:
    """Вибрані платформи з форми (порядок — platforms.KEYS)."""
    from suppliers.services import platforms
    got = set(request.POST.getlist("platforms"))
    return [p for p in platforms.KEYS if p in got]


def _platform_choices(chosen=None, where=None) -> list:
    """Галочки «Де шукати»: Mouser — за замовчуванням, DigiKey — якщо є доступ (platforms.DEFAULT_ON), JLCPCB —
    лише якщо вибрати (або як вибрала людина). 🌍 регіон і валюта цін — where ({region, currency} з форми) або
    налаштування платформи; вибір — лише там, де платформа їх приймає (platforms.regional)."""
    from suppliers.services import platforms
    where = where or {}
    out = []
    for p in platforms.KEYS:
        ready = platforms.ready(p)
        on = (p in chosen) if chosen else (p == platforms.MOUSER or (p in platforms.DEFAULT_ON and ready))
        loc = platforms.locale(p, where.get("region"), where.get("currency"))
        out.append({"key": p, "name": platforms.name(p), "icon": platforms.ICONS[p], "ready": ready,
                    "missing": platforms.missing(p), "on": on, "regional": platforms.regional(p),
                    "region": loc["region"], "currency": loc["currency"], "site": platforms.site(p, loc["region"]),
                    "note": platforms.region_note(p), "regions": platforms.REGIONS,
                    "currencies": platforms.CURRENCIES})
    return out


def _locale_of(request) -> dict:
    """🌍 Регіон і валюта цін з форми (поки — лише DigiKey: dk_region / dk_currency)."""
    from suppliers.services import platforms
    return {"region": platforms.clean_region(request.POST.get("dk_region")),
            "currency": platforms.clean_currency(request.POST.get("dk_currency"))}


def _alt_ai(request) -> bool:
    """🧠 Галочка «AI-помічник для замін» (нова оцінка, «🔄 Перерахувати») — лише коли AI налаштовано."""
    return bool(request.POST.get("alt_ai")) and mouser_alt.ai_ready()


def _need_search(est):
    from suppliers.services import platforms
    why = platforms.missing(est.platform)
    if why:
        raise bom.BomError(why[:1].upper() + why[1:] + ".")


def _tag(est) -> str:
    from suppliers.services import platforms
    return platforms.file_tag(est.platform)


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
    list_filter = ("platform", "status", "source")
    search_fields = ("name", "source_name", "lines__mpn", "lines__mouser_pn")
    list_per_page = 50
    actions = ["compare_selected", "copy_platforms", "copy_jlcpcb"]

    @admin.action(description="⚖️ Порівняти оцінки BOM (2–3: платформи або «було → стало»)", permissions=["view"])
    def compare_selected(self, request, queryset):
        """Дві оцінки на одній платформі — «було → стало»; різні платформи або три — «⚖️ Порівняння платформ»."""
        ests = list(queryset.order_by("created_at", "pk").values_list("pk", "platform")[:4])
        if not 2 <= len(ests) <= 3:
            self.message_user(request, "Виберіть дві оцінки («було» і «стало» або дві платформи) чи три — "
                                       "той самий BOM на Mouser, DigiKey і JLCPCB.", messages.WARNING)
            return None
        if len(ests) == 2 and ests[0][1] == ests[1][1]:
            return redirect(reverse("admin:suppliers_bomestimate_compare") + f"?a={ests[0][0]}&b={ests[1][0]}")
        return redirect(reverse("admin:suppliers_bomestimate_platforms") + "?ids=" + ",".join(str(p) for p, _ in ests))

    @admin.action(description="🟦🟥 Той самий BOM ще на іншій платформі (Mouser ↔ DigiKey)", permissions=["add"])
    def copy_platforms(self, request, queryset):
        """Mouser ↔ DigiKey (platforms.DEFAULT_ON); оцінка JLCPCB — на обох."""
        from suppliers.services import platforms
        return self._copy(request, queryset, lambda est: [p for p in platforms.DEFAULT_ON
                                                          if p != platforms.clean(est.platform)])

    @admin.action(description="🟩 Той самий BOM ще на JLCPCB (деталі для монтажу)", permissions=["add"])
    def copy_jlcpcb(self, request, queryset):
        from suppliers.services import platforms
        return self._copy(request, queryset, lambda est: [platforms.JLCPCB])

    def _copy(self, request, queryset, targets):
        """Кожна вибрана оцінка → така сама на платформах targets(est) (bom.copy_to) + пошук у фоні; одна — її
        сторінка."""
        from suppliers.services import platforms
        ests = list(queryset.order_by("created_at", "pk")[:bom.COPY_MAX + 1])
        if len(ests) > bom.COPY_MAX:
            self.message_user(request, f"За раз — до {bom.COPY_MAX} оцінок BOM. Виберіть менше.", messages.WARNING)
            return None
        made, had, refused, started = [], [], 0, {}
        for est in ests:
            if not self.has_change_permission(request, est):
                refused += 1
                continue
            for p in targets(est):
                if p == platforms.clean(est.platform):
                    self.message_user(request, f"«{est.name}» уже на {platforms.name(p)}.", messages.WARNING)
                    continue
                try:
                    new, created = bom.copy_to(est, p, request.user)
                except bom.BomError as e:
                    self.message_user(request, f"«{est.name}»: {e}", messages.WARNING)
                    continue
                (made if created else had).append(new)
                if created and platforms.ready(p):
                    started[new.pk] = bom.start(new, request.user)
        if refused:
            self.message_user(request, f"Без права змінювати — пропущено оцінок: {refused}.", messages.WARNING)
        for p in {platforms.clean(e.platform) for e in made if not platforms.ready(e.platform)}:
            self.message_user(request, f"{platforms.name(p)}: BOM збережено, але {platforms.missing(p)} — після "
                                       f"цього натисніть «🔄 Перерахувати».", messages.WARNING)
        if had:
            self.message_user(request, "Уже є на іншій платформі: " + ", ".join(
                f"{e.name} ({platforms.ICONS[platforms.clean(e.platform)]} {platforms.name(e.platform)})" for e in had))
        if made:
            self.message_user(request, f"🧮 Той самий BOM ще на іншій платформі — окремих оцінок: {len(made)}, "
                                       f"шукаю деталі. Перемикач і «⚖️ Порівняти платформи» — угорі сторінки оцінки.")
        one = (made + had)[:1] if len(ests) == 1 else []
        if one:
            url = reverse("admin:suppliers_bomestimate_work", args=[one[0].pk])
            job = started.get(one[0].pk)
            return redirect(f"{url}?job={job}" if job else url)
        return None

    def get_queryset(self, request):
        from django.db.models import Count
        return super().get_queryset(request).select_related("owner", "purchase_order").annotate(_n=Count("lines"))

    @admin.display(description="Назва", ordering="name")
    def name_col(self, obj):
        from suppliers.services import platforms
        p = platforms.clean(obj.platform)
        return format_html('<a href="{}">🧮 {}</a> <span class="help" title="{}">{} {}</span>',
                           reverse("admin:suppliers_bomestimate_work", args=[obj.pk]), obj.name,
                           "Де шукали деталі", platforms.ICONS[p], platforms.name(p))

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
            path("compare/platforms/", view(self.platforms_view), name="suppliers_bomestimate_platforms"),
            path("compare/platforms/mail/", view(self.platforms_mail_view),
                 name="suppliers_bomestimate_platforms_mail"),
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
            plats = _platforms_of(request) or stored.get("platforms")
            where = _locale_of(request) if request.POST.get("dk_region") else (stored.get("where") or {})
            try:
                lines = bom.rows_to_lines(stored["headers"], stored["rows"], mapping)
                ests = bom.create_many(request.user, stored["name"], lines, plats, source=stored["source"],
                                       source_name=stored["source_name"], project=_project(stored.get("project")),
                                       boards=stored["boards"], region=where.get("region", ""),
                                       price_currency=where.get("currency", ""))
            except bom.BomError as e:
                self.message_user(request, str(e), messages.ERROR)
                return redirect(reverse("admin:suppliers_bomestimate_new"))
            cache.delete(f"bom-table:{request.user.pk}:{token}")
            ai = _alt_ai(request) if "platforms" in request.POST else bool(stored.get("alt_ai"))
            return self._start_many(request, ests, alt_ai=ai)
        if request.method == "POST" and form.is_valid():
            cd = form.cleaned_data
            if cd["product"]:
                from inventory.services.stock import resolve_sku
                product = resolve_sku(cd["product"])
                if product is None or not product.components.exists():
                    self.message_user(request, f"У товару «{cd['product']}» немає BOM (компонентів).", messages.ERROR)
                else:
                    where = _locale_of(request)
                    ests = bom.create_many(request.user, cd["name"] or f"BOM {product.sku}",
                                           bom.from_product(product), _platforms_of(request),
                                           source=BomEstimate.SRC_PRODUCT, source_name=product.sku, product=product,
                                           project=_project(cd["project"]), boards=cd["boards"],
                                           region=where["region"], price_currency=where["currency"])
                    return self._start_many(request, ests)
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
                        "source_name": source_name, "boards": cd["boards"], "project": cd["project"],
                        "platforms": _platforms_of(request), "where": _locale_of(request),
                        "alt_ai": _alt_ai(request)}, TABLE_TTL)
                    table = _preview(token, name, headers, rows)
        chosen = _platforms_of(request) if request.method == "POST" else None
        where = _locale_of(request) if request.method == "POST" else None
        return TemplateResponse(request, "admin/suppliers/bom_new.html", self._ctx(
            request, "🧮 Нова оцінка BOM", form=form, table=table, plats=_platform_choices(chosen, where),
            ai_ready=mouser_alt.ai_ready(), alt_ai=_alt_ai(request) if request.method == "POST" else None))

    def _start(self, request, est):
        return self._start_many(request, [est])

    def _start_many(self, request, ests, alt_ai=None):
        """Пошук деталей для кожної оцінки (своя платформа) у фоні → сторінка першої; без ключа — попередження.
        alt_ai — 🧠 AI для замін, які JLCPCB шукає одразу (None — з галочки форми)."""
        alt_ai = _alt_ai(request) if alt_ai is None else alt_ai
        from suppliers.services import platforms
        started = {}
        for est in ests:
            why = platforms.missing(est.platform)
            if why:
                self.message_user(request, f"{platforms.name(est.platform)}: BOM збережено, але {why} — після "
                                           f"цього натисніть «🔄 Перерахувати».", messages.WARNING)
                continue
            started[est.pk] = bom.start(est, request.user, alt_ai=alt_ai)
        if len(ests) > 1:
            names = ", ".join(f"{platforms.ICONS[platforms.clean(e.platform)]} {platforms.name(e.platform)}"
                              for e in ests)
            self.message_user(request, f"🧮 Той самий BOM — окремою оцінкою на кожній платформі: {names}. Перемикач — "
                                       f"угорі сторінки, «⚖️ Порівняти платформи» — коли пошук закінчиться.")
        url = reverse("admin:suppliers_bomestimate_work", args=[ests[0].pk])
        job = started.get(ests[0].pk)
        return redirect(f"{url}?job={job}" if job else url)

    # ── сторінка оцінки ──
    def work_view(self, request, pk):
        est = self._estimate(request, pk)
        data = bom.plan(est, save=False)
        before = bom.bought_before([r["line"] for r in data["rows"]])
        cur = data["currency"]
        rows = []
        mark_counts = dict.fromkeys(MARKS, 0)
        from suppliers.services import platforms as _plats
        pname = _plats.name(est.platform)
        for r in data["rows"]:
            ln, p = r["line"], r["part"]
            cells = []
            for c in r["cells"]:
                cells.append({**c, "icon": STATE_ICONS.get(c.get("state"), ""),
                              "qty_t": qty_text(c["qty"]) if c.get("qty") else "",
                              "unit_t": unit_text(c.get("unit")) if c.get("unit") is not None else "",
                              "total_t": num(c.get("total")) if c.get("total") is not None else ""})
            swap = mouser_alt.substitute(ln, p)
            marks = row_marks(ln, r["cells"], swap)
            for m in marks:
                mark_counts[m] += 1
            rows.append({"line": ln, "part": p, "cells": cells, "qty_per": qty_text(ln.qty_per), "swap": swap,
                         "marks": " ".join(marks), "pic": picture(ln, p, pname),
                         "have": qty_text(r["have"]) if r["have"] is not None else None,
                         "breaks": [(b[0], unit_text(to_decimal(b[1]))) for b in (p.get("breaks") or [])[:8]],
                         "before": [{**b, "qty_t": qty_text(b["qty"]), "unit_t": unit_text(b["unit"])
                                     if b["unit"] is not None else ""} for b in before.get(ln.pk, [])],
                         "sort": json.dumps(sort_values(ln, p, r), ensure_ascii=False),
                         "edit": json.dumps({"id": ln.pk, "mpn": ln.mpn, "manufacturer": ln.manufacturer,
                                             "description": ln.description, "qty_per": qty_text(ln.qty_per),
                                             "refs": ln.refs[:500]}, ensure_ascii=False)})
        variants = [{**v, "total_t": num(v["total"]), "per_board_t": unit_text(v["per_board"])}
                    for v in data["variants"]]
        cart = est.cart or {}
        from suppliers.services import mouser_cart, platforms
        plat = platforms.info(est.platform, est.price_region, est.price_currency)
        return TemplateResponse(request, "admin/suppliers/bom_work.html", self._ctx(
            request, f"🧮 {est.name}", est=est, rows=rows, variants=variants, counts=data["counts"], currency=cur,
            boards=data["boards"], cart=cart, cart_link=mouser_cart.cart_link(est) if est.cart_key else "",
            cart_items=[{**it, "unit_t": unit_text(to_decimal(it.get("unit"))), "total_t": num(it.get("total"))}
                        for it in cart.get("items") or []],
            cart_total_t=num(cart.get("merchandise")) if cart.get("merchandise") else "",
            can_change=self.has_change_permission(request, est), job=request.GET.get("job") or "",
            has_search_key=platforms.ready(est.platform), search_missing=platforms.missing(est.platform),
            has_order_key=plat["cart"] and bool(MouserSettings.get().order_key), P=plat,
            siblings=self._siblings(request, est), more_plats=self._more_plats(request, est),
            platforms_url=self._platforms_url(request, est),
            file_tag=platforms.file_tag(est.platform),
            can_po=request.user.has_perm("inventory.add_purchaseorder"), ai_ready=mouser_alt.ai_ready(),
            alt_targets=len(mouser_alt.targets(est)), alt_max=mouser_alt.LINES_MAX,
            cols=bom_columns.ui(request.user, est.platform), marks=mark_counts,
            others=self._others(request, est.pk), jlc=self._jlc_info(request, est, data["rows"]),
            mail_langs=[(c, bom_mail.LANG_NAMES[c]) for c in bom_mail.LANGS],
            regions=platforms.REGIONS, currencies=platforms.CURRENCIES))

    @staticmethod
    def _jlc_info(request, est, rows):
        """🟩 JLCPCB: скільки Extended (плата за котушку при монтажі) і передзамовлень; майстер нового замовлення."""
        from suppliers.services import platforms
        if platforms.clean(est.platform) != platforms.JLCPCB:
            return {}
        live = [r["part"] for r in rows if r["part"].get("mouser_pn") and not r["line"].skip]
        wizard = ""
        if request.user.has_perm("jlcpcb.add_jlcdraft"):
            wizard = reverse("admin:jlcpcb_jlcdraft_changelist")
        return {"extended": sum(1 for p in live if p.get("library") == "extended"),
                "basic": sum(1 for p in live if p.get("library") in ("basic", "preferred")),
                "presale": sum(1 for p in live if p.get("presale")), "wizard": wizard}

    def _others(self, request, but=None, limit=200):
        from suppliers.services import platforms
        qs = BomEstimate.objects.filter(pk__in=self.get_queryset(request).values("pk")).order_by("-created_at", "-pk")
        if but:
            qs = qs.exclude(pk=but)
        rows = list(qs.values("pk", "name", "created_at", "platform")[:limit])
        for r in rows:
            r["icon"] = platforms.ICONS[platforms.clean(r["platform"])]
        return rows

    def _platforms_url(self, request, est):
        """«⚖️ Порівняти платформи» — ця оцінка й інші платформи того самого BOM (до 3), без запитів до платформ."""
        from suppliers.services import bom_compare_many as many
        visible = set(self.get_queryset(request).values_list("pk", flat=True).filter(batch=est.batch)) \
            if est.batch else set()
        ests = [est] + [s for s in bom.siblings(est) if s.pk in visible]
        if len(ests) < 2:
            return ""
        return self._many_url(many.order(ests[:many.MAX_COLS]))

    def _siblings(self, request, est):
        """Той самий BOM на інших платформах (batch) — перемикач угорі сторінки й «⚖️ Порівняти платформи»."""
        from suppliers.services import platforms
        visible = set(self.get_queryset(request).values_list("pk", flat=True).filter(batch=est.batch)) \
            if est.batch else set()
        out = []
        for s in bom.siblings(est):
            if s.pk not in visible:
                continue
            p = platforms.clean(s.platform)
            first, last = sorted([est, s], key=lambda e: (platforms.KEYS.index(platforms.clean(e.platform)), e.pk))
            out.append({"pk": s.pk, "icon": platforms.ICONS[p], "name": platforms.name(p),
                        "status": s.get_status_display(), "pricing": s.status == BomEstimate.PRICING,
                        "url": reverse("admin:suppliers_bomestimate_work", args=[s.pk]),
                        "compare": reverse("admin:suppliers_bomestimate_compare") + f"?a={first.pk}&b={last.pk}"
                                   + "&keep=1"})
        return out

    def _more_plats(self, request, est):
        """Платформи, де цього BOM ще немає — кнопки «＋ Ще на …» (право додавати оцінки й змінювати цю)."""
        from suppliers.services import platforms
        if not (self.has_add_permission(request) and self.has_change_permission(request, est)):
            return []
        have = {platforms.clean(est.platform)} | {platforms.clean(s.platform) for s in bom.siblings(est)}
        return [{"key": p, "icon": platforms.ICONS[p], "name": platforms.name(p), "missing": platforms.missing(p)}
                for p in platforms.KEYS if p not in have]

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
        from suppliers.services import platforms
        if (platforms.clean(a.platform) != platforms.clean(b.platform) and not request.GET.get("export")
                and not request.GET.get("pair")):          # різні платформи — сторінка «⚖️ Порівняння платформ»
            raw = " ".join(str(request.GET.get("boards") or "").split())[:100]
            return redirect(self._many_url([a, b], raw))
        if not request.GET.get("keep"):
            order = {p: i for i, p in enumerate(platforms.KEYS)}
            pa, pb = order.get(platforms.clean(a.platform)), order.get(platforms.clean(b.platform))
            if (pa, (a.created_at, a.pk)) > (pb, (b.created_at, b.pk)):
                a, b = b, a
        raw = " ".join(str(request.GET.get("boards") or "").split())[:100]
        res = bom_compare.compare(a, b, bom.parse_boards(raw) if raw else None)
        if request.GET.get("export") == "pick" and res["cross"]:
            return self._pick_file(request, res, a, b)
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
                              "cheaper": c.get("cheaper"),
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
                   "parts": [(res["labels"][k], self._signed(v), v) for k, v in t["by_kind"]],
                   "mix_v": self._mix_view(t["mix"], t)}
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
            counts=res["counts"], kinds=[(k, res["labels"][k], platforms.relabel(bom_compare.KIND_HELP[k], a.platform),
                                          res["counts"][k]) for k in bom_compare.KINDS],
            diffs=diffs, settings_diff=settings_diff, cross=res["cross"],
            pick_url=reverse("admin:suppliers_bomestimate_compare")
            + f"?a={a.pk}&b={b.pk}&keep=1&export=pick" + (f"&boards={raw}" if raw else ""),
            others=others, swap_url=reverse("admin:suppliers_bomestimate_compare")
            + f"?a={b.pk}&b={a.pk}&keep=1" + (f"&boards={raw}" if raw else ""),
            xlsx_url=reverse("admin:suppliers_bomestimate_compare")
            + f"?a={a.pk}&b={b.pk}&keep=1&export=xlsx" + (f"&boards={raw}" if raw else "")))

    # ── ⚖️ порівняння платформ: 2–3 оцінки того самого BOM (suppliers/services/bom_compare_many.py) ──
    def _many(self, request, src):
        """(res, ests, boards_raw, cur) з ?ids= (або кількох ids) · boards · cur; CompareError — текст для людини."""
        from suppliers.services import bom_compare_many as many
        raw_ids = ",".join(src.getlist("ids")) if hasattr(src, "getlist") else str(src.get("ids") or "")
        ids = many.clean_ids(raw_ids)
        ests = many.order([self._estimate(request, pk) for pk in ids])
        raw = " ".join(str(src.get("boards") or "").split())[:100]
        cur = str(src.get("cur") or "").strip().upper()[:3]
        res = many.compare(ests, bom.parse_boards(raw) if raw else None, cur)
        return res, ests, raw, cur

    def _many_url(self, ests, raw="", cur="", **extra):
        from urllib.parse import urlencode
        q = [("ids", ",".join(str(e.pk) for e in ests))]
        if raw:
            q.append(("boards", raw))
        if cur:
            q.append(("cur", cur))
        q += [(k, v) for k, v in extra.items() if v not in (None, "")]
        return reverse("admin:suppliers_bomestimate_platforms") + "?" + urlencode(q)

    def platforms_view(self, request):
        """⚖️ ?ids=2,5,6[&boards=][&cur=EUR][&export=xlsx[&lang=]|pick&col=&n=] — без запитів до платформ."""
        from suppliers.services import bom_compare_many as many
        from suppliers.services import bom_compare_mail, platforms
        try:
            res, ests, raw, cur = self._many(request, request.GET)
        except bom_compare.CompareError as e:
            messages.warning(request, str(e))
            return redirect(reverse("admin:suppliers_bomestimate_changelist"))
        export = request.GET.get("export")
        if export == "xlsx":
            resp = HttpResponse(many.xlsx(res, bom_mail.clean_lang(request.GET.get("lang") or "uk")),
                                content_type=bom_mail.XLSX)
            resp["Content-Disposition"] = content_disposition_header(True, many.file_name(res))
            return resp
        if export == "pick":
            try:
                f = bom_compare_mail.pick_file(res, int(request.GET.get("col") or -1), int(request.GET.get("n") or 0),
                                               request.user)
            except (ValueError, bom_compare.CompareError):
                raise Http404("Тираж або платформа не ті.")
            if f is None:
                raise Http404("На цій платформі для цього тиражу нічого не дешевше.")
            resp = HttpResponse(f["content"], content_type=bom_mail.XLSX)
            resp["Content-Disposition"] = content_disposition_header(True, f["name"])
            return resp
        base = res["currency"]
        cols = []
        for c in res["cols"]:
            cols.append({**c, "pk": c["est"].pk, "url": reverse("admin:suppliers_bomestimate_work", args=[c["est"].pk]),
                         "other": bool(c["currency"]) and c["currency"] != base,
                         "rate_t": f"{c['rate']:.4f}" if c["rate"] is not None else "",
                         "loc": platforms.info(c["platform"], c["est"].price_region, c["est"].price_currency)})
        totals = []
        for t in res["totals"]:
            cells = []
            for j, c in enumerate(cols):
                s = t["sums"][j]
                cells.append({"sum_t": num(s) if s is not None else "", "none": s is None,
                              "own_t": f"{num(t['own'][j])} {c['currency']}" if c["other"] else "",
                              "per_t": unit_text(t["per_board"][j]) if t["per_board"][j] is not None else "",
                              "missing": t["missing"][j], "short": t["short"][j], "lead": t["lead"][j],
                              "eta": t["eta"][j],
                              "gaps": t["gaps"][j], "cheapest": t["cheapest"] == j})
            mx = t["mix"]
            best = t["sums"][t["cheapest"]] if t["cheapest"] is not None else None
            save = (best - mx["total"]) if best is not None else None
            picks = [{"icon": c["icon"], "name": c["name"], "n": k,
                      "url": self._many_url(ests, raw, cur, export="pick", col=j, n=t["boards"])}
                     for j, (c, k) in enumerate(zip(cols, mx["picks"])) if k]
            totals.append({"boards": t["boards"], "cells": cells, "mix_t": num(mx["total"]),
                           "mix_pb": unit_text(mx["per_board"]), "picks": picks, "multi": len(picks) > 1,
                           "missing": mx["missing"], "save_t": num(save) if save is not None else "",
                           "save_pos": save is not None and save > 0,
                           "cheapest": cols[t["cheapest"]] if t["cheapest"] is not None else None,
                           "partial": t["cheapest"] is None and any(t["gaps"])})
        rows = []
        for r in res["rows"]:
            cells = []
            for i, c in enumerate(r["cells"]):
                vals = []
                for j, v in enumerate(c["vals"]):
                    side = r["sides"][j]
                    if v is None:
                        vals.append(None)
                        continue
                    if v["skip"]:
                        text, cls = "—", "spf-muted"
                    elif v["missing"] and not v["qty"]:
                        text, cls = "✗ без ціни", "bw-bad"
                    elif not v["qty"] and v["stock"]:
                        text, cls = f"📦 {v['stock']} зі складу", "spf-muted"
                    else:
                        text = f"{v['qty']} × {unit_text(v['unit'])}" if v["unit"] is not None else f"{v['qty']} шт"
                        cls = "bw-warn" if v["missing"] else ""
                        if v["stock"]:
                            text += f" + 📦 {v['stock']}"
                    vals.append({"text": text, "cls": cls, "total_t": num(v["total"]) if v["priced"] else "",
                                 "best": c["best"] == j and not c["tie"], "pn": ", ".join(side["mouser"]),
                                 "url": side["url"], "noprice": v["priced"] is False and not v["only_stock"],
                                 "swap": side.get("swap"), "eta": None if v["skip"] else v["eta"],
                                 "pstock": None if v["skip"] else v["pstock"], "pname": cols[j]["name"]})
                state = "tie" if c["tie"] else ("none" if c["best"] is None else str(c["best"]))
                cells.append({"vals": vals, "state": state})
            first = next(s for s in r["sides"] if s)
            rows.append({"pos": first["pos"], "refs": r["refs"], "mpn": r["mpn"], "manufacturer": r["manufacturer"],
                         "description": r["description"], "qty_t": qty_text(r["qty_per"]), "image": r["image"],
                         "only": r["only"], "none": r["none"], "by_refs": r["by_refs"], "cells": cells,
                         "where": [bool(s) for s in r["sides"]]})
        picked = {e.pk for e in ests}
        cand, seen = [], set()
        for e in ests:
            for x in [e] + bom.siblings(e):
                if x.pk in seen:
                    continue
                seen.add(x.pk)
                p = platforms.clean(x.platform)
                cand.append({"pk": x.pk, "icon": platforms.ICONS[p], "name": platforms.name(p), "title": x.name,
                             "on": x.pk in picked, "status": x.get_status_display(),
                             "date": x.priced_at or x.created_at})
        cand = [c for c in cand if c["pk"] in set(self.get_queryset(request).filter(
            pk__in=[c["pk"] for c in cand]).values_list("pk", flat=True))]
        others = [o for o in self._others(request) if o["pk"] not in seen]
        currencies = sorted(set(res["currencies"]) | {base} | ({_home_currency()} - {""}))
        last = res["boards"][-1]
        can_mail = all(self.has_change_permission(request, e) for e in ests)
        return TemplateResponse(request, "admin/suppliers/bom_compare_platforms.html", self._ctx(
            request, "⚖️ " + " ↔ ".join(f"{c['name']}" for c in cols) + f" · {res['name']}", res=res, cols=cols,
            totals=totals, rows=rows, currency=base, currencies=currencies, boards=res["boards"], last_boards=last,
            boards_text=", ".join(str(x) for x in res["boards"]), raw=raw, cand=cand, others=others,
            ids=",".join(str(e.pk) for e in ests), can_mail=can_mail,
            xlsx_url=self._many_url(ests, raw, cur, export="xlsx"),
            mail_url=reverse("admin:suppliers_bomestimate_platforms_mail"),
            pick_base=self._many_url(ests, raw, cur, export="pick"),
            mail_langs=[(c, bom_mail.LANG_NAMES[c]) for c in bom_mail.LANGS],
            pair_url=(reverse("admin:suppliers_bomestimate_compare") + f"?a={ests[0].pk}&b={ests[1].pk}&keep=1&pair=1"
                      if len(ests) == 2 else "")))

    def platforms_mail_view(self, request):
        """✉️ Звіт порівняння листом (bom_compare_mail): GET — перегляд, POST mode=draft | send."""
        from suppliers.services import bom_compare_mail
        src = request.POST if request.method == "POST" else request.GET
        try:
            res, ests, raw, cur = self._many(request, src)
        except bom_compare.CompareError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        if not all(self.has_change_permission(request, e) for e in ests):
            return JsonResponse({"ok": False, "error": "Немає права надсилати ці оцінки."}, status=403)
        args = {"lang": src.get("lang"), "attach": src.getlist("att"), "boards": src.get("n")}
        try:
            if request.method != "POST":
                return JsonResponse(bom_compare_mail.preview(res, request, **args))
            mail = {"to": src.get("to", ""), "cc": src.get("cc", ""), "subject": src.get("subject", ""),
                    "body": src.get("body", ""), **args}
            if src.get("mode") == "send":
                out = bom_compare_mail.send(res, request, **mail)
                return JsonResponse({"ok": True, "text": f"✉️ Звіт надіслано: {', '.join(out['to'])}"
                                                         + (f", копія {', '.join(out['cc'])}" if out["cc"] else "")
                                                         + f" · вкладень {len(out['files'])}"})
            d = bom_compare_mail.draft(res, request, **mail)
            return JsonResponse({"ok": True, "url": f"/email/compose/?draft={d.pk}"})
        except bom_mail.BomMailError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)

    @staticmethod
    def _mix_view(mx, t):
        if not mx:
            return None
        return {**mx, "total_t": num(mx["total"]), "save_a_t": num(mx["save_a"]) if mx["save_a"] is not None else "—",
                "save_b_t": num(mx["save_b"]) if mx["save_b"] is not None else "—",
                "per_board_t": unit_text((mx["total"] / t["boards"]).quantize(Decimal("0.0001")))}

    def _pick_file(self, request, res, a, b):
        """📗 Файл для сайту сторони side — лише позиції, які «кожну там, де дешевше» бере на ній."""
        import copy

        from suppliers.services import mouser_cart, platforms
        side = request.GET.get("side")
        try:
            n = int(request.GET.get("n") or 0)
            if side not in ("a", "b"):
                raise ValueError
            only = set(bom_compare.pick_lines(res, side, n))
        except (ValueError, bom_compare.CompareError):
            raise Http404("Тираж або сторона не ті.")
        est = a if side == "a" else b
        e = copy.copy(est)
        e.boards = str(n)
        data = mouser_cart.xlsx_bytes(e, n, bom_columns.prefs(request.user)["upload"], only=only)
        resp = HttpResponse(data, content_type=bom_mail.XLSX)
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(
            est, f"{platforms.file_tag(est.platform)}_{n}pcs_cheaper", "xlsx"))
        return resp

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
            if do == "platform":
                from suppliers.services import platforms
                if not self.has_add_permission(request):
                    raise bom.BomError("Немає права створювати оцінки BOM.")
                new, created = bom.copy_to(est, request.POST.get("platform") or "", request.user)
                if not created:
                    self.message_user(request, f"Цей BOM уже є на {platforms.name(new.platform)} — ось його оцінка.")
                    return redirect(reverse("admin:suppliers_bomestimate_work", args=[new.pk]))
                self.message_user(request, f"🧮 Той самий BOM ще на {platforms.name(new.platform)} — окрема оцінка, "
                                           f"шукаю деталі. «⚖️ Порівняти платформи» — угорі сторінки, коли пошук "
                                           f"закінчиться.")
                return self._start_many(request, [new])
            if do == "price":
                _need_search(est)
                return redirect(f"{url}?job={bom.start(est, request.user, alt_ai=_alt_ai(request))}")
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
                moved = False
                from suppliers.services import platforms
                if platforms.regional(est.platform) and "price_region" in request.POST:
                    reg = platforms.clean_region(request.POST.get("price_region"))
                    want = platforms.clean_currency(request.POST.get("price_currency"))
                    old = platforms.locale(est.platform, est.price_region, est.price_currency)
                    moved = platforms.locale(est.platform, reg, want) != old
                    est.price_region, est.price_currency = reg, want
                est.save()
                if moved and platforms.ready(est.platform):
                    loc = platforms.locale(est.platform, est.price_region, est.price_currency)
                    self.message_user(request, f"🌍 Регіон і валюта {platforms.name(est.platform)} тепер "
                                               f"{loc['region']} · {loc['currency']} — шукаю ціни заново.")
                    return redirect(f"{url}?job={bom.start(est, request.user)}")
                bom.plan(est)
                self.message_user(request, "✓ Збережено й пораховано заново (без запитів до Mouser / DigiKey)."
                                  + (" Регіон і валюта діятимуть з наступним пошуком цін." if moved else ""))
            elif do == "choose" and line is not None:
                mouser_alt.take(line, request.POST.get("mouser_pn"), request.user)   # заміна — без нового запиту
                self.message_user(request, f"✋ Позиція {line.position}: {line.mouser_pn}" + (
                    f" ({line.part.get('mpn')}, {line.part.get('manufacturer')})"
                    if line.mpn and norm(line.part.get("mpn")) != norm(line.mpn) else ""))
            elif do == "alt_all":
                _need_search(est)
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
            elif do in ("cart", "cart_refresh") and est.platform != BomEstimate.MOUSER:
                raise bom.BomError("Кошик через API — лише для Mouser. Для DigiKey — «📗 Excel» для тиражу й "
                                   "завантажте його на сайті DigiKey (BOM Manager).")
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
        from suppliers.services import platforms
        try:
            client = platforms.client_for(est)
            parts = client.search_numbers([q], exact=False) if " " not in q else []
            if not parts:
                parts = client.search_keyword(q, limit=20)
        except MouserError as e:
            return JsonResponse({"error": str(e)}, status=502)
        if platforms.clean(est.platform) == platforms.JLCPCB:     # 🖼 фото JLCPCB — копія в Minerva
            from suppliers.services import jlc_parts
            jlc_parts.fill_images(parts[:20])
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
        try:
            _need_search(est)
        except bom.BomError as e:
            return JsonResponse({"error": str(e)}, status=400)
        ai = bool(request.POST.get("ai")) and mouser_alt.ai_ready()
        return JsonResponse({"job": mouser_alt.start_one(line, request.user, ai=ai)})

    def export_view(self, request, pk):
        """⬇ Excel усієї оцінки — колонки, які людина вибрала в «⚙ Колонки» (bom_columns)."""
        est = self._estimate(request, pk)
        lang = request.GET.get("lang") if request.GET.get("lang") in bom_mail.LANGS else "uk"
        data = bom_columns.estimate_xlsx(est, bom_columns.prefs(request.user)["estimate"], lang)
        resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(
            est, f"{_tag(est)}_prices", "xlsx"))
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
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(
            est, f"{_tag(est)}_{boards}pcs", "csv"))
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
        resp["Content-Disposition"] = content_disposition_header(True, bom.file_name(
            est, f"{_tag(est)}_{boards}pcs", "xlsx"))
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
