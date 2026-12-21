"""🛒 Amazon Business → Pleo в адмінці: підключення (лише адміністратор Minerva — там ключі) і список покупок."""
from __future__ import annotations

import json
import threading

from django import forms
from django.contrib import admin, messages
from django.http import HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from .amazon import client as amz
from .amazon import pleo as pl
from .amazon import sync
from .models import AmazonPleoSettings, AmazonPurchase

_REQ = threading.local()           # запит сторінки налаштувань — для адреси повернення OAuth
ORDER_URL = "https://www.amazon.de/gp/your-account/order-details?orderID={}"


def _is_admin(request) -> bool:
    from core.utils import is_minerva_admin
    return bool(request.user.is_active and request.user.is_staff and is_minerva_admin(request.user))


class AmazonPleoSettingsForm(forms.ModelForm):
    class Meta:
        model = AmazonPleoSettings
        fields = "__all__"
        widgets = {"amazon_client_secret": forms.PasswordInput(render_value=True),
                   "amazon_refresh_token": forms.PasswordInput(render_value=True),
                   "pleo_api_key": forms.PasswordInput(render_value=True)}


@admin.register(AmazonPleoSettings)
class AmazonPleoSettingsAdmin(admin.ModelAdmin):
    form = AmazonPleoSettingsForm
    readonly_fields = ("check_panel", "state_panel", "oauth_panel")
    fieldsets = (
        ("📊 Стан", {"fields": ("state_panel",)}),
        ("🛒 Amazon Business", {
            "fields": ("amazon_enabled", "amazon_app_id", "amazon_client_id", "amazon_client_secret",
                       "oauth_panel", "amazon_refresh_token", "amazon_user_email", "amazon_since"),
            "description": "Застосунок Amazon Business з роллю «Business Purchase Reconciliation» "
                           "(Solution Provider Portal). Як отримати ключі — у гіді «Amazon Business → Pleo».",
        }),
        ("🛒 Amazon — додатково", {"fields": ("amazon_site", "amazon_api_base", "amazon_marketplace_id",
                                             "interval_minutes"),
                                  "classes": ("collapse",)}),
        ("💳 Pleo", {
            "fields": ("pleo_enabled", "pleo_api_key", "pleo_company_id", "pleo_cards", "pleo_days",
                       "pleo_wait_days"),
            "description": "Рахунок прикріплюється до витрати по картці Pleo через Enrichment API. Ключ API Pleo "
                           "для компанії вмикає підтримка Pleo.",
        }),
        ("💳 Pleo — додатково", {"fields": ("pleo_api_base",), "classes": ("collapse",)}),
        ("🔌 Перевірка", {"fields": ("check_panel",)}),
    )

    def has_module_permission(self, request):
        return _is_admin(request)

    def has_view_permission(self, request, obj=None):
        return _is_admin(request)

    def has_change_permission(self, request, obj=None):
        return _is_admin(request)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        AmazonPleoSettings.get()
        return redirect(reverse("admin:accounting_amazonpleosettings_change", args=[1]))

    def get_urls(self):
        view = self.admin_site.admin_view
        return [path("check/", view(self.check_view), name="accounting_amazonpleosettings_check"),
                path("run/", view(self.run_view), name="accounting_amazonpleosettings_run")] + super().get_urls()

    def save_model(self, request, obj, form, change):
        if "amazon_since" in form.changed_data:
            obj.synced_until = None          # нова дата «від» — наступний прохід забере покупки з неї
        super().save_model(request, obj, form, change)

    @admin.display(description="Стан")
    def state_panel(self, obj):
        c = sync.counts()
        inv, pleo = c["invoice"], c["pleo"]
        P = AmazonPurchase
        when = timezone.localtime(obj.last_run_at).strftime("%d.%m.%Y %H:%M") if obj.last_run_at else "ще не було"
        cron = (timezone.localtime(obj.cron_seen_at).strftime("%d.%m.%Y %H:%M") if obj.cron_seen_at
                else "ще не звертався (після оновлення: docker-compose restart cron)")
        lines = [
            ("Останній запуск", f"{when} — {'✓' if obj.last_ok else ('✗' if obj.last_ok is False else '')} "
                                f"{obj.last_note or ''}".strip()),
            ("Покупок у Minerva", f"{c['total']} · 📄 рахунок є: {inv.get(P.INV_DONE, 0)} · "
                                  f"⏳ готується: {inv.get(P.INV_NEW, 0) + inv.get(P.INV_WAIT, 0)} · "
                                  f"⚠️ немає: {inv.get(P.INV_NONE, 0)}"),
            ("Pleo", f"✅ прикріплено: {pleo.get(P.P_SENT, 0)} · ⏳ чекає: {pleo.get(P.P_WAIT, 0)} · "
                     f"❔ пари немає: {pleo.get(P.P_NOT_FOUND, 0)} · ⚠️ помилки: "
                     f"{pleo.get(P.P_ERROR, 0) + pleo.get(P.P_UNRESOLVED, 0)}"),
            ("Cron востаннє", cron),
        ]
        rows = format_html_join("", '<div><b>{}:</b> {}</div>', lines)
        return format_html(
            '{}<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">'
            '<a class="button" href="{}">🛒 Покупки й рахунки →</a>'
            '<button type="submit" class="button" formaction="{}" formmethod="post" formnovalidate '
            'onclick="return confirm(\'Забрати покупки й рахунки зараз (незбережені зміни форми не збережуться)?\')">'
            '▶ Забрати зараз</button></div>',
            rows, reverse("admin:accounting_amazonpurchase_changelist"),
            reverse("admin:accounting_amazonpleosettings_run"))

    @admin.display(description="Авторизація")
    def oauth_panel(self, obj):
        from .views_amazon import redirect_uri
        uri = redirect_uri(getattr(_REQ, "request", None))
        ready = bool(obj.amazon_app_id and obj.amazon_client_id and obj.amazon_client_secret)
        has = "✓ refresh token збережено" if obj.amazon_refresh_token else "refresh token ще немає"
        button = (format_html('<a class="button" href="{}">🔑 Авторизувати в Amazon Business</a>',
                              reverse("accounting:amazon_oauth_start")) if ready
                  else format_html('<span class="help">{}</span>',
                                   "Кнопка з’явиться, коли App ID, Client ID і Client Secret збережено."))
        return format_html(
            '<div>{} · {}</div><div class="help" style="margin-top:6px">OAuth Redirect URI застосунку '
            '(Solution Provider Portal → Edit App) — точно така: <code translate="no">{}</code></div>',
            button, has, uri)

    def get_form(self, request, obj=None, **kwargs):
        _REQ.request = request
        return super().get_form(request, obj, **kwargs)

    @admin.display(description="Перевірка")
    def check_panel(self, obj):
        url = reverse("admin:accounting_amazonpleosettings_check")
        names = json.dumps(["amazon_client_id", "amazon_client_secret", "amazon_refresh_token", "amazon_user_email",
                            "amazon_api_base", "amazon_marketplace_id", "pleo_api_key", "pleo_api_base",
                            "pleo_company_id"])
        return format_html(
            '<button type="button" class="button" id="ap-check" data-url="{}" data-names="{}">🔌 Перевірити зв’язок'
            '</button> <span class="help">значення з форми; порожні ключі — збережені</span>'
            '<div id="ap-check-out" style="margin-top:6px"></div>'
            '<script>(function(){{var b=document.getElementById("ap-check");if(!b)return;b.onclick=function(){{'
            'var o=document.getElementById("ap-check-out");o.textContent="⏳ …";'
            'var f=b.closest("form"),d=new FormData();JSON.parse(b.dataset.names).forEach(function(n){{'
            'var i=f.querySelector("[name="+n+"]");if(i)d.append(n,i.value);}});'
            'd.append("csrfmiddlewaretoken",f.querySelector("[name=csrfmiddlewaretoken]").value);'
            'fetch(b.dataset.url,{{method:"POST",body:d,credentials:"same-origin"}}).then(function(r){{return r.json();}})'
            '.then(function(j){{o.textContent="";(j.sections||[]).forEach(function(s){{var e=document.createElement("div");'
            'e.textContent=(s.ok?"✓ ":"✗ ")+s.name+" — "+s.text;e.style.color=s.ok?"var(--success-fg,#2e7d32)":'
            '"var(--error-fg,#c62828)";o.appendChild(e);}});}}).catch(function(){{o.textContent="✗ Немає відповіді";}});}};}})();'
            '</script>', url, names)

    def check_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not _is_admin(request):
            return JsonResponse({"error": "Немає права"}, status=403)
        s = AmazonPleoSettings.get()

        def val(name):
            return (request.POST.get(name) or "").strip() or getattr(s, name)

        sections = []
        api = amz.Client(client_id=val("amazon_client_id"), client_secret=val("amazon_client_secret"),
                         refresh_token=val("amazon_refresh_token"), base=val("amazon_api_base"),
                         user_email=val("amazon_user_email"), marketplace_id=val("amazon_marketplace_id"))
        if api.client_id or api.refresh_token:
            sections.append(sync.check_amazon(api))
        else:
            sections.append({"name": "Amazon Business", "ok": False, "text": "ключі не вписано"})
        papi = pl.Client(api_key=val("pleo_api_key"), base=val("pleo_api_base"),
                         company_id=(request.POST.get("pleo_company_id") or "").strip() or s.pleo_company_id)
        if papi.api_key:
            res = sync.check_pleo(papi)
            if res.get("ok") and res.get("company") and not s.pleo_company_id:
                AmazonPleoSettings.objects.filter(pk=1).update(pleo_company_id=res["company"])
            sections.append({k: res[k] for k in ("name", "ok", "text")})
        else:
            sections.append({"name": "Pleo", "ok": False, "text": "ключ не вписано"})
        return JsonResponse({"sections": sections})

    def run_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not _is_admin(request):
            return JsonResponse({"error": "Немає права"}, status=403)
        s = AmazonPleoSettings.get()
        if not s.amazon_ready:
            messages.error(request, "Спершу впишіть і збережіть ключі Amazon Business.")
            return redirect(reverse("admin:accounting_amazonpleosettings_change", args=[1]))
        if sync.start():
            messages.success(request, "▶ Забираю покупки й рахунки у фоні — оновіть сторінку за хвилину.")
        else:
            messages.warning(request, "Уже йде — дочекайтесь кінця.")
        return redirect(reverse("admin:accounting_amazonpurchase_changelist"))


@admin.register(AmazonPurchase)
class AmazonPurchaseAdmin(admin.ModelAdmin):
    list_display = ("date_col", "amount_col", "what_col", "card_col", "invoice_col", "pleo_col")
    list_filter = ("invoice_state", "pleo_state", "kind", "card_last4")
    search_fields = ("order_ids", "title", "seller", "invoice_number", "transaction_id", "buyer")
    date_hierarchy = "date"
    list_per_page = 50
    actions = ["action_request_again", "action_pleo_again", "action_pleo_skip"]
    change_list_template = "admin/accounting/amazonpurchase/change_list.html"
    fieldsets = (
        (None, {"fields": ("date", "kind", "amount", "currency", "payment", "card_last4", "buyer")}),
        ("Що куплено", {"fields": ("title", "seller", "orders_col", "invoice_number", "transaction_id")}),
        ("📄 Рахунок", {"fields": ("invoice_state", "invoice_note", "files_col", "docs_col")}),
        ("💳 Pleo", {"fields": ("pleo_state", "pleo_note", "pleo_entry_id", "pleo_merchant", "pleo_sent_at")}),
        ("Дані Amazon", {"fields": ("raw_col",), "classes": ("collapse",)}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("files")

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields] + ["orders_col", "files_col", "docs_col", "raw_col"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        s = AmazonPleoSettings.get()
        extra_context = dict(extra_context or {})
        extra_context.setdefault("title", "🛒 Покупки Amazon Business → Pleo")
        extra_context["ap_settings"] = s
        extra_context["ap_is_admin"] = _is_admin(request)
        extra_context["ap_counts"] = sync.counts()
        return super().changelist_view(request, extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = dict(extra_context or {})
        extra_context.setdefault("title", "🛒 Покупка Amazon Business")
        return super().change_view(request, object_id, form_url, extra_context)

    # ── колонки ──
    @admin.display(description="Дата", ordering="date")
    def date_col(self, obj):
        return timezone.localtime(obj.date).strftime("%d.%m.%Y")

    @admin.display(description="Сума", ordering="amount")
    def amount_col(self, obj):
        sign = "↩ " if obj.kind != AmazonPurchase.CHARGE else ""
        return format_html('<span translate="no" style="white-space:nowrap">{}{} {}</span>', sign, obj.amount,
                           obj.currency)

    @admin.display(description="Що куплено")
    def what_col(self, obj):
        orders = format_html_join(" ", '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>',
                                  ((ORDER_URL.format(o), o) for o in obj.order_list()[:3]))
        return format_html('<div translate="no" style="max-width:420px">{}</div>'
                           '<div class="help" translate="no">{}{}</div>',
                           (obj.title or "—")[:160], (obj.seller + " · ") if obj.seller else "", orders)

    @admin.display(description="Картка", ordering="card_last4")
    def card_col(self, obj):
        if obj.card_last4:
            return format_html('<span translate="no">…{}</span>', obj.card_last4)
        return obj.payment or "—"

    @admin.display(description="Рахунок", ordering="invoice_state")
    def invoice_col(self, obj):
        files = list(obj.files.all())
        if files:
            links = format_html_join(" ", '<a href="{}" target="_blank" rel="noopener">📄 PDF</a>',
                                     ((f.file.url,) for f in files))
            return links
        return format_html('<span title="{}">{}</span>', obj.invoice_note, obj.get_invoice_state_display())

    @admin.display(description="Pleo", ordering="pleo_state")
    def pleo_col(self, obj):
        note = format_html('<div class="help">{}</div>', obj.pleo_note[:120]) if obj.pleo_note else ""
        return format_html("{}{}", obj.get_pleo_state_display(), note)

    # ── картка ──
    @admin.display(description="Замовлення Amazon")
    def orders_col(self, obj):
        return format_html_join(" · ", '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>',
                                ((ORDER_URL.format(o), o) for o in obj.order_list())) or "—"

    @admin.display(description="Файли")
    def files_col(self, obj):
        files = list(obj.files.all())
        if not files:
            return "—"
        return format_html_join(format_html("<br>"), '<a href="{}" target="_blank" rel="noopener">📄 {}</a> '
                                '<span class="help">{} КБ</span>',
                                ((f.file.url, f.name, max(1, f.size // 1024)) for f in files))

    @admin.display(description="Запити рахунків")
    def docs_col(self, obj):
        labels = {sync.NEW: "⏳ ще не запитано", sync.REQUESTED: "⏳ Amazon готує", sync.RETRY: "🔁 повтор згодом",
                  sync.DONE: "✓ отримано", sync.NONE: "✗ не вдалося"}
        rows = [(d.get("order", ""), d.get("shipment", "") or "—", labels.get(d.get("state"), d.get("state", "")),
                 d.get("note", "")) for d in obj.docs or [] if isinstance(d, dict)]
        if not rows:
            return "—"
        return format_html('<table><tr><th>Замовлення</th><th>Відправка</th><th>Стан</th><th></th></tr>{}</table>',
                           format_html_join("", '<tr><td translate="no">{}</td><td translate="no">{}</td>'
                                                '<td>{}</td><td class="help">{}</td></tr>', rows))

    @admin.display(description="Дані Amazon")
    def raw_col(self, obj):
        return format_html('<pre translate="no" style="max-height:420px;overflow:auto;white-space:pre-wrap">{}</pre>',
                           json.dumps(obj.raw or {}, ensure_ascii=False, indent=2)[:20000])

    # ── дії ──
    @admin.action(description="📥 Запросити рахунок в Amazon ще раз", permissions=["change"])
    def action_request_again(self, request, queryset):
        n = sync.request_again(queryset)
        self.message_user(request, f"Рахунок запитається заново для покупок: {n}.")

    @admin.action(description="🔄 Шукати витрату в Pleo ще раз", permissions=["change"])
    def action_pleo_again(self, request, queryset):
        n = sync.pleo_again(queryset)
        self.message_user(request, f"Знову шукатимемо в Pleo: {n} (уже надіслані не змінюються).")

    @admin.action(description="🙈 Не надсилати в Pleo", permissions=["change"])
    def action_pleo_skip(self, request, queryset):
        n = sync.pleo_skip(queryset)
        self.message_user(request, f"Не надсилатимемо в Pleo: {n}.")
