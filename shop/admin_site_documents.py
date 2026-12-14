"""📄 Документи з сайту — список, «🔄 Забрати зараз», блок у картці магазину (логіка — shop/site_documents.py)."""
from urllib.parse import quote

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from . import site_documents
from .admin_transfers import _back, _when
from .models import Shop, ShopSiteDocument as D

STATE_COLORS = {D.SAVED: "#2e7d32", D.WAITING: "#ef6c00", D.ERROR: "#c62828"}


@admin.register(D)
class ShopSiteDocumentAdmin(admin.ModelAdmin):
    list_display = ["sent_col", "order_col", "kind", "number", "state_col", "file_col", "note", "site"]
    list_filter = ["state", "kind", "shop"]
    search_fields = ["order_number", "number", "order__client", "order__email"]
    list_select_related = ["order", "shop"]
    readonly_fields = ["shop", "order_number", "order_col", "kind", "number", "filename", "sent_at", "latest",
                       "state", "saved_as", "note", "site", "receipt_id", "sha256", "size", "created_at", "updated_at"]
    fields = readonly_fields
    change_list_template = "admin/shop/shopsitedocument/change_list.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="Надіслано покупцю", ordering="sent_at")
    def sent_col(self, obj):
        return _when(obj.sent_at)

    @admin.display(description="Замовлення", ordering="order_number")
    def order_col(self, obj):
        if obj.order_id:
            return format_html('<a href="{}" translate="no">{}</a>',
                               reverse("admin:sales_salesorder_change", args=[obj.order_id]), obj.order_number)
        return format_html('<span translate="no">{}</span>', obj.order_number)

    @admin.display(description="Стан", ordering="state")
    def state_col(self, obj):
        return format_html('<span style="color:{};font-weight:600;white-space:nowrap">{}</span>',
                           STATE_COLORS.get(obj.state, "inherit"), obj.get_state_display())

    @admin.display(description="Файл у теці замовлення")
    def file_col(self, obj):
        if not obj.saved_as:
            return "—"
        return format_html('<span translate="no">{}</span>{}', obj.saved_as, "" if obj.latest else " · стара версія")

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["doc_shops"] = [
            {"shop": s, "sites": site_documents.site_lines(s),
             "at": site_documents._when((s.documents_check or {}).get("at"))}
            for s in Shop.objects.order_by("-is_default", "name") if s.documents_check]
        extra_context["doc_can_check"] = request.user.has_perm("shop.change_shop")
        return super().changelist_view(request, extra_context)

    def get_urls(self):
        view = self.admin_site.admin_view
        return [path("check/", view(self._check_view), name="shop_shopsitedocument_check")] + super().get_urls()

    def _check_view(self, request):
        """POST: забрати зараз (усі магазини або ?shop=pk)."""
        if request.method != "POST" or not request.user.has_perm("shop.change_shop"):
            raise PermissionDenied
        shops = Shop.objects.order_by("pk")
        if request.GET.get("shop", "").isdigit():
            shops = shops.filter(pk=int(request.GET["shop"]))
        checked = 0
        for shop in shops:
            if not site_documents.site_hooks(shop):
                continue
            r = site_documents.check_shop(shop)
            checked += 1
            self.message_user(request, f"{shop.name}: нових документів {r.get('new', 0)}, у теки замовлень "
                                       f"{r.get('saved', 0)}, чекають замовлення {r.get('waiting', 0)}, "
                                       f"помилок {r.get('errors', 0)}",
                              messages.WARNING if r.get("errors") or r.get("site_errors") else messages.SUCCESS)
            for line in site_documents.site_lines(shop):
                if not line["ok"]:
                    self.message_user(request, f"{line['host']}: {line['error']}", messages.ERROR)
        if not checked:
            self.message_user(request, "Немає магазину з підключеним сайтом (вебхук …/api/shop/webhook.php).",
                              messages.WARNING)
        return redirect(_back(request, reverse("admin:shop_shopsitedocument_changelist")))


def card_html(shop) -> str:
    """Блок «📄 Документи з сайту» у картці магазину (лише читання + «🔄 Забрати зараз»)."""
    if not shop or not shop.pk:
        return "Спершу збережіть магазин."
    hooks = site_documents.site_hooks(shop)
    lines = site_documents.site_lines(shop)
    n = site_documents.counts(shop)
    rows = list(D.objects.filter(shop=shop).select_related("order")[:5])
    changelist = reverse("admin:shop_shopsitedocument_changelist")
    if not hooks:
        head = format_html('<div style="color:#ef6c00">{}</div>',
                           "Сайт не підключено: немає вебхука …/api/shop/webhook.php цього магазину "
                           "(«🔗 Підключити сайт»).")
    elif not lines:
        head = format_html("<div>{}</div>", "Ще не забирали — Minerva забирає сама кожні 30 хв.")
    else:
        head = format_html_join("", "{}", ((_site_html(line),) for line in lines))
    last = site_documents._when((shop.documents_check or {}).get("at"))
    problems = n.get(D.WAITING, 0) + n.get(D.ERROR, 0)
    table = format_html_join(
        "", '<tr><td>{}</td><td translate="no">{}</td><td>{}</td><td translate="no">{}</td>'
            '<td style="color:{}">{}</td></tr>',
        ((_when(r.sent_at), r.order_number, r.get_kind_display(), r.number,
          STATE_COLORS.get(r.state, "inherit"), r.get_state_display()) for r in rows))
    return format_html(
        '<div id="site-documents">{}</div>'
        '<div style="margin-top:6px">Остання перевірка Minerva: {} · у теках замовлень: {}{}</div>'
        '{}'
        '<div style="margin-top:6px"><a href="{}?shop__id__exact={}">Усі документи з сайту →</a></div>'
        '<div style="margin-top:8px"><button type="submit" class="button" formaction="{}?shop={}&amp;next={}" '
        'formnovalidate>🔄 Забрати зараз</button> <span class="help">{}</span></div>',
        head, _when(last) if last else "—", n.get(D.SAVED, 0),
        format_html(' · <span style="color:#ef6c00;font-weight:600">⚠️ не збережено: {}</span>', problems)
        if problems else "",
        format_html('<table style="margin-top:6px;font-size:12px"><tbody>{}</tbody></table>', table) if rows else "",
        changelist, shop.pk,
        reverse("admin:shop_shopsitedocument_check"), shop.pk,
        quote(reverse("admin:shop_shop_change", args=[shop.pk]), safe=""),
        "незбережені зміни на сторінці не зберігаються")


def _site_html(line) -> str:
    if not line["ok"]:
        status = format_html('<span style="color:#ef6c00">❌ {}</span>', line["error"] or "сайт не відповів")
        if line["last_ok"]:
            status = format_html("{} · востаннє вдало: {}", status, _when(line["last_ok"]))
    else:
        status = format_html('<span style="color:#2e7d32">✓ {}</span>',
                             f"надісланих покупцям документів на сайті: {line['count']}")
    return format_html('<div><b translate="no">{}</b>: {}</div>', line["host"], status)
