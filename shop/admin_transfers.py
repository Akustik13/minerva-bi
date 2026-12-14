"""💶 Перекази за замовленнями сайту — список, рішення людини, «🔄 Перевірити зараз», блок у картці магазину
(логіка — shop/transfers.py)."""
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme
from urllib.parse import quote

from . import transfers
from .models import Shop, ShopTransfer

STATE_COLORS = {ShopTransfer.PAID_AUTO: "#2e7d32", ShopTransfer.PAID_BEFORE: "#2e7d32",
                ShopTransfer.ACCEPTED: "#2e7d32", ShopTransfer.REVIEW: "#ef6c00", ShopTransfer.UNKNOWN: "#ef6c00",
                ShopTransfer.DISMISSED: "#757575"}


def _back(request, default: str) -> str:
    nxt = request.POST.get("next") or request.GET.get("next") or ""
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}) and nxt.startswith("/admin/"):
        return nxt
    return default


def _when(d) -> str:
    return timezone.localtime(d).strftime("%d.%m.%Y %H:%M") if d else "—"


class TodoFilter(admin.SimpleListFilter):
    title = "Розібрати"
    parameter_name = "todo"

    def lookups(self, request, model_admin):
        return [("1", "⚠️ Треба розібрати")]

    def queryset(self, request, queryset):
        return queryset.filter(state__in=ShopTransfer.OPEN) if self.value() == "1" else queryset


@admin.register(ShopTransfer)
class ShopTransferAdmin(admin.ModelAdmin):
    list_display = ["booked_on", "order_col", "amount_col", "expected_col", "state_col", "note", "site", "decided_col",
                    "act_col"]
    list_filter = [TodoFilter, "state", "shop"]
    search_fields = ["order_number", "order__client", "order__email"]
    list_select_related = ["order", "shop", "decided_by"]
    actions = ["action_accept", "action_dismiss"]
    readonly_fields = ["shop", "order_number", "order_col", "booked_on", "amount", "currency", "expected", "state",
                       "note", "site", "booking_id", "notified_at", "decided_by", "decided_at", "created_at",
                       "updated_at"]
    fields = readonly_fields
    change_list_template = "admin/shop/shoptransfer/change_list.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_settle_permission(self, request):
        return transfers.can_settle(request.user)

    @admin.display(description="Замовлення", ordering="order_number")
    def order_col(self, obj):
        if obj.order_id:
            return format_html('<a href="{}" translate="no">{}</a>',
                               reverse("admin:sales_salesorder_change", args=[obj.order_id]), obj.order_number)
        return format_html('<span translate="no">{}</span>', obj.order_number)

    @admin.display(description="Надійшло", ordering="amount")
    def amount_col(self, obj):
        return format_html('<b translate="no">{}</b>', transfers.money(obj.amount, obj.currency))

    @admin.display(description="Сума замовлення")
    def expected_col(self, obj):
        return transfers.money(obj.expected, obj.currency) if obj.expected is not None else "—"

    @admin.display(description="Стан", ordering="state")
    def state_col(self, obj):
        return format_html('<span style="color:{};font-weight:600;white-space:nowrap">{}</span>',
                           STATE_COLORS.get(obj.state, "inherit"), obj.get_state_display())

    @admin.display(description="Вирішив")
    def decided_col(self, obj):
        if not obj.decided_at:
            return "—"
        who = obj.decided_by.get_full_name() or obj.decided_by.username if obj.decided_by else "—"
        return format_html("{}<br><small>{}</small>", who, _when(obj.decided_at))

    @admin.display(description="")
    def act_col(self, obj):
        request = getattr(self, "_request", None)
        if obj.state not in ShopTransfer.OPEN or request is None or not transfers.can_settle(request.user):
            return ""
        back = quote(request.get_full_path(), safe="")
        return format_html(
            '<span style="white-space:nowrap"><button type="submit" class="button" formaction="{}?next={}" '
            'formnovalidate>{}</button> <button type="submit" class="button" formaction="{}?next={}" formnovalidate '
            'title="{}">✕</button></span>',
            reverse("admin:shop_shoptransfer_accept", args=[obj.pk]), back, transfers.settle_label(obj),
            reverse("admin:shop_shoptransfer_dismiss", args=[obj.pk]), back, "Не оплата цього замовлення")

    def changelist_view(self, request, extra_context=None):
        self._request = request
        extra_context = extra_context or {}
        extra_context["transfer_shops"] = [
            {"shop": s, "sites": transfers.site_lines(s), "at": transfers._when((s.transfer_check or {}).get("at"))}
            for s in Shop.objects.order_by("-is_default", "name") if s.transfer_check]
        extra_context["transfer_open"] = ShopTransfer.objects.filter(state__in=ShopTransfer.OPEN).count()
        extra_context["transfer_can_check"] = request.user.has_perm("shop.change_shop")
        return super().changelist_view(request, extra_context)

    # ── Дії ──
    @admin.action(description="✓ Прийняти як оплачено / розібрано", permissions=["settle"])
    def action_accept(self, request, queryset):
        done, errors = 0, []
        for row in queryset.filter(state__in=ShopTransfer.OPEN).select_related("order", "shop"):
            row.refresh_from_db()
            if row.state not in ShopTransfer.OPEN:
                continue   # той самий номер уже прийнято разом з попереднім рядком
            try:
                transfers.accept(row, request.user)
                done += 1
            except transfers.TransferError as e:
                errors.append(f"{row.order_number}: {e.message}")
        self.message_user(request, f"Розібрано: {done}.")
        for e in errors:
            self.message_user(request, e, messages.ERROR)

    @admin.action(description="✕ Не оплата цього замовлення", permissions=["settle"])
    def action_dismiss(self, request, queryset):
        done = 0
        for row in queryset.filter(state__in=ShopTransfer.OPEN).select_related("shop"):
            try:
                transfers.dismiss(row, request.user)
                done += 1
            except transfers.TransferError as e:
                self.message_user(request, f"{row.order_number}: {e.message}", messages.ERROR)
        self.message_user(request, f"Не рахуються: {done}.")

    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path("check/", view(self._check_view), name="shop_shoptransfer_check"),
            path("<int:pk>/accept/", view(self._accept_view), name="shop_shoptransfer_accept"),
            path("<int:pk>/dismiss/", view(self._dismiss_view), name="shop_shoptransfer_dismiss"),
        ] + super().get_urls()

    def _check_view(self, request):
        """POST: перевірити зараз (усі магазини або ?shop=pk)."""
        if request.method != "POST" or not request.user.has_perm("shop.change_shop"):
            raise PermissionDenied
        shops = Shop.objects.order_by("pk")
        if request.GET.get("shop", "").isdigit():
            shops = shops.filter(pk=int(request.GET["shop"]))
        checked = 0
        for shop in shops:
            if not transfers.site_hooks(shop):
                continue
            r = transfers.check_shop(shop)
            checked += 1
            text = (f"{shop.name}: нових переказів {r.get('new', 0)}, позначено оплаченими {r.get('paid', 0)}, "
                    f"перевірити {r.get('review', 0)}")
            self.message_user(request, text, messages.WARNING if r.get("errors") else messages.SUCCESS)
            for line in transfers.site_lines(shop):
                if not line["ok"]:
                    self.message_user(request, f"{line['host']}: {line['error']}", messages.ERROR)
        if not checked:
            self.message_user(request, "Немає магазину з підключеним сайтом (вебхук …/api/shop/webhook.php).",
                              messages.WARNING)
        return redirect(_back(request, reverse("admin:shop_shoptransfer_changelist")))

    def _row(self, request, pk):
        if request.method != "POST":
            raise PermissionDenied
        return get_object_or_404(ShopTransfer.objects.select_related("order", "shop"), pk=pk)

    def _accept_view(self, request, pk):
        row = self._row(request, pk)
        try:
            self.message_user(request, transfers.accept(row, request.user, request=request))
        except transfers.TransferError as e:
            if e.status == 403:
                raise PermissionDenied
            self.message_user(request, e.message, messages.ERROR)
        return redirect(_back(request, reverse("admin:shop_shoptransfer_changelist")))

    def _dismiss_view(self, request, pk):
        row = self._row(request, pk)
        try:
            self.message_user(request, transfers.dismiss(row, request.user))
        except transfers.TransferError as e:
            if e.status == 403:
                raise PermissionDenied
            self.message_user(request, e.message, messages.ERROR)
        return redirect(_back(request, reverse("admin:shop_shoptransfer_changelist")))


def card_html(shop) -> str:
    """Блок «💶 Перекази за замовленнями» у картці магазину (лише читання + «🔄 Перевірити зараз»)."""
    if not shop or not shop.pk:
        return "Спершу збережіть магазин."
    hooks = transfers.site_hooks(shop)
    lines = transfers.site_lines(shop)
    st = shop.transfer_check if isinstance(shop.transfer_check, dict) else {}
    rows = list(ShopTransfer.objects.filter(shop=shop).select_related("order")[:5])
    open_n = ShopTransfer.objects.filter(shop=shop, state__in=ShopTransfer.OPEN).count()
    changelist = reverse("admin:shop_shoptransfer_changelist")
    if not hooks:
        head = format_html('<div style="color:#ef6c00">{}</div>',
                           "Сайт не підключено: немає вебхука …/api/shop/webhook.php цього магазину "
                           "(«🔗 Підключити сайт»).")
    elif not lines:
        head = format_html("<div>{}</div>", "Ще не перевіряли — Minerva перевіряє сама кожні 30 хв.")
    else:
        head = format_html_join("", "{}", ((_site_html(line),) for line in lines))
    last = transfers._when(st.get("at"))
    table = format_html_join(
        "", '<tr><td>{}</td><td translate="no">{}</td><td translate="no" style="text-align:right">{}</td>'
            '<td style="color:{}">{}</td></tr>',
        ((r.booked_on.strftime("%d.%m.%Y"), r.order_number, transfers.money(r.amount, r.currency),
          STATE_COLORS.get(r.state, "inherit"), r.get_state_display()) for r in rows))
    return format_html(
        '<div id="transfers">{}</div>'
        '<div style="margin-top:6px">Остання перевірка Minerva: {}{}</div>'
        '{}'
        '<div style="margin-top:6px"><a href="{}?shop__id__exact={}">Усі перекази →</a></div>'
        '<div style="margin-top:8px"><button type="submit" class="button" formaction="{}?shop={}&amp;next={}" '
        'formnovalidate>🔄 Перевірити зараз</button> <span class="help">{}</span></div>',
        head, _when(last) if last else "—",
        format_html(' · <a href="{}?todo=1&amp;shop__id__exact={}" style="color:#ef6c00;font-weight:600">'
                    '⚠️ перевірити: {}</a>', changelist, shop.pk, open_n) if open_n else "",
        format_html('<table style="margin-top:6px;font-size:12px"><tbody>{}</tbody></table>', table) if rows else "",
        changelist, shop.pk,
        reverse("admin:shop_shoptransfer_check"), shop.pk,
        quote(reverse("admin:shop_shop_change", args=[shop.pk]), safe=""),
        "незбережені зміни на сторінці не зберігаються")


def _site_html(line) -> str:
    ok = "#2e7d32"
    warn = "#ef6c00"
    if not line["ok"]:
        status = format_html('<span style="color:{}">❌ {}</span>{}', warn, line["error"] or "сайт не відповів",
                             format_html(" — {}", line["problem"]) if line["problem"] else "")
    else:
        status = format_html('<span style="color:{}">{}</span>', ok if line["reader_ok"] else warn, line["reader"])
        if line["reader_success"]:
            status = format_html("{} · востаннє вдало: {}", status, _when(line["reader_success"]))
        status = format_html("{} · розпізнаних переказів за 30 днів: {}", status, line["count"])
    return format_html('<div><b translate="no">{}</b>: {}</div>', line["host"], status)
