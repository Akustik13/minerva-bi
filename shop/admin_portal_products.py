"""⬆️ Товари з порталу магазину в Minerva (логіка — shop/portal_products.py): список пропозицій (спершу ті, що чекають
перевірки), картка «було → пропонують, зараз у Minerva» і «✓ Опублікувати» / «✓ Опублікувати все одно» / «✕ Відхилити»
(POST `…/shopproductrequest/<pk>/decide/`: право змінювати ці пропозиції; запис — з правами людини на товари й
асортимент магазину)."""
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Case, IntegerField, Value, When
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from . import portal_products as pp
from .models import ShopListing, ShopProductRequest
from .portal import PortalError

TONES = {"pending": "#e65100", "published": "#2e7d32", "rejected": "#c62828", "draft": "#757575",
         "withdrawn": "#757575"}


def show(kind: str, value, categories: dict | None = None) -> str:
    """Значення поля пропозиції текстом для людини."""
    if value is None:
        return "—"
    if kind == "bool":
        return "так" if value else "ні"
    if kind == "tiers":
        return "; ".join(f"від {q} шт. — {p}" for q, p in value) or "—"
    if kind == "params":
        return "; ".join(f"{k}: {v}" for k, v in value.items()) or "—"
    if kind == "qty":
        return str(value) if value else "—"
    if kind == "category":
        return (categories or {}).get(value, value) or "—"
    return str(value) if value != "" else "—"


def _categories() -> dict:
    from inventory.models import ProductCategory
    return dict(ProductCategory.objects.values_list("slug", "name"))


@admin.register(ShopProductRequest)
class ShopProductRequestAdmin(admin.ModelAdmin):
    list_display = ["id", "created_at", "shop", "sku_col", "kind", "status_col", "created_by_name", "changes_col",
                    "decided_col"]
    list_display_links = ["id", "created_at"]
    list_filter = ["status", "kind", "shop"]
    search_fields = ["sku", "created_by_name", "note"]
    list_select_related = ["shop", "product"]
    readonly_fields = ["review_panel", "shop", "sku", "kind", "status", "created_by_name", "created_at",
                       "submitted_at", "note", "decided_by_name", "decided_at", "decided_in", "decision_note"]
    fieldsets = [
        (None, {"fields": ["review_panel"]}),
        ("Подробиці", {"classes": ["collapse"],
                       "fields": ["shop", "sku", "kind", "status", "created_by_name", "created_at", "submitted_at",
                                  "note", "decided_by_name", "decided_at", "decided_in", "decision_note"]}),
    ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False                    # рішення — лише кнопками «✓ / ✕» (decide), поля не редагуються

    def has_delete_permission(self, request, obj=None):
        return False                    # історія пропозицій лишається

    def get_queryset(self, request):
        order = Case(When(status=ShopProductRequest.PENDING, then=Value(0)),
                     When(status=ShopProductRequest.DRAFT, then=Value(1)), default=Value(2),
                     output_field=IntegerField())
        return super().get_queryset(request).annotate(_first=order).order_by("_first", "-pk")

    def _can_decide(self, request) -> bool:
        return request.user.has_perm("shop.change_shopproductrequest")

    @admin.display(description="Артикул", ordering="sku")
    def sku_col(self, obj):
        if obj.product_id:
            return format_html('<a href="{}" translate="no"><b>{}</b></a>',
                               reverse("admin:inventory_product_change", args=[obj.product_id]), obj.sku)
        return format_html('<b translate="no">{}</b>', obj.sku)

    @admin.display(description="Стан", ordering="status")
    def status_col(self, obj):
        return format_html('<b style="color:{}">{}</b>', TONES.get(obj.status, "inherit"), obj.get_status_display())

    @admin.display(description="Що змінюють")
    def changes_col(self, obj):
        return ", ".join(pp.FIELDS[f][0] for f in pp.FIELDS if f in (obj.data or {}))[:160] or "—"

    @admin.display(description="Рішення", ordering="decided_at")
    def decided_col(self, obj):
        if not obj.decided_at:
            return "—"
        return f"{timezone.localtime(obj.decided_at):%d.%m.%Y %H:%M} · {obj.decided_by_name}"

    @admin.display(description="Пропозиція")
    def review_panel(self, obj):
        if obj is None or not obj.pk:
            return "—"
        cats = _categories()
        head = [format_html("<b>{}</b> · <span translate=\"no\">{}</span> · {}", obj.get_kind_display(),
                            obj.sku, obj.shop.name)]
        if obj.product_id:
            head.append(format_html('<a href="{}">Товар у Minerva →</a>',
                                    reverse("admin:inventory_product_change", args=[obj.product_id])))
            listing = ShopListing.objects.filter(shop=obj.shop, product_id=obj.product_id).first()
            if listing is not None:
                head.append(format_html('<a href="{}">Позиція магазину →</a>',
                                        reverse("admin:shop_shoplisting_change", args=[listing.pk])))
        who = format_html("Запропонував: <b translate=\"no\">{}</b>{}", obj.created_by_name or "—",
                          f" · {timezone.localtime(obj.submitted_at):%d.%m.%Y %H:%M}" if obj.submitted_at else "")
        rows = []
        for r in pp.diff_rows(obj):
            kind = r["kind"]
            label = f"{r['label']} «{r['param']}»" if r.get("param") else r["label"]
            now = "" if r["now"] is None else show(kind, r["now"], cats)
            rows.append((label, show(kind, r["before"], cats), show(kind, r["after"], cats),
                         format_html('<b style="color:#c62828">⚠ {}</b>', now) if r.get("stale") else now))
        table = format_html(
            '<table class="of-table" style="margin:8px 0;width:100%"><thead><tr><th>Поле</th><th>Було при поданні</th>'
            '<th>Пропонують</th>{}</tr></thead><tbody>{}</tbody></table>',
            format_html("<th>Зараз у Minerva</th>") if obj.status in ShopProductRequest.OPEN else "",
            format_html_join("", '<tr><td>{}</td><td translate="no">{}</td><td translate="no"><b>{}</b></td>{}</tr>',
                             ((a, b, c, format_html('<td translate="no">{}</td>', d)
                               if obj.status in ShopProductRequest.OPEN else "") for a, b, c, d in rows)))
        parts = [format_html('<div style="display:flex;gap:14px;flex-wrap:wrap">{}</div>',
                             format_html_join("", "<span>{}</span>", ((h,) for h in head))), who]
        if obj.note:
            parts.append(format_html('<div style="margin-top:6px">💬 <span translate="no">{}</span></div>', obj.note))
        parts.append(table)
        if obj.status == ShopProductRequest.PENDING:
            parts.append(self._decide_block(obj, getattr(obj, "_viewer", None)))
        elif obj.status in (ShopProductRequest.PUBLISHED, ShopProductRequest.REJECTED):
            when = f"{timezone.localtime(obj.decided_at):%d.%m.%Y %H:%M}" if obj.decided_at else ""
            text = (f"✅ Опубліковано {when} · {obj.decided_by_name}" if obj.status == ShopProductRequest.PUBLISHED
                    else f"✕ Відхилено {when} · {obj.decided_by_name}")
            parts.append(format_html("<div><b>{}</b>{}</div>", text,
                                     format_html(' — <span translate="no">{}</span>', obj.decision_note)
                                     if obj.decision_note else ""))
        return format_html_join("", "<div>{}</div>", ((p,) for p in parts))

    def _decide_block(self, obj, request):
        if request is None or not self._can_decide(request):
            return format_html('<div style="opacity:.8">Вирішує людина з правом змінювати «⬆️ Товари з порталу».</div>')
        user = request.user
        _kind, product, listing = pp.target(obj.shop, obj.sku)
        problem = pp.minerva_problem(user, obj, product, listing)
        stale = pp.conflicts(obj, product, listing)
        url = reverse("admin:shop_shopproductrequest_decide", args=[obj.pk])
        warn = []
        if problem:
            warn.append(format_html('<div style="color:#c62828"><b>{}</b></div>', problem))
        if stale:
            warn.append(format_html('<div style="color:#c62828">⚠ {}</div>', pp.STALE))
        approve = "" if problem else format_html(
            '<button type="submit" class="button default" formaction="{}" formmethod="post" name="do" value="{}"'
            '{}>{}</button>', url, "force" if stale else "approve",
            format_html(' onclick="return confirm(&quot;{}&quot;)"',
                        "Значення в Minerva змінилось після подання. Переписати їх?") if stale else "",
            "✓ Опублікувати все одно" if stale else "✓ Опублікувати")
        return format_html(
            '<div style="margin-top:8px;padding:10px;border:1px solid var(--hairline-color,#ccc);border-radius:6px">'
            '{}<div style="display:flex;gap:8px;align-items:flex-start;flex-wrap:wrap;margin-top:6px">{}'
            '<textarea name="reason" rows="2" cols="50" maxlength="1000" placeholder="Причина відхилення (бачить автор)"'
            ' style="flex:1;min-width:240px"></textarea>'
            '<button type="submit" class="button" formaction="{}" formmethod="post" name="do" value="reject">'
            '✕ Відхилити</button></div></div>', format_html_join("", "{}", ((w,) for w in warn)), approve, url)

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            obj._viewer = request                       # для review_panel: права й «Опублікувати» цієї людини
        return obj

    def get_urls(self):
        view = self.admin_site.admin_view
        return [path("<int:pk>/decide/", view(self.decide_view), name="shop_shopproductrequest_decide")] \
            + super().get_urls()

    def decide_view(self, request, pk):
        if request.method != "POST" or not self._can_decide(request):
            raise PermissionDenied
        req = get_object_or_404(ShopProductRequest, pk=pk)
        do = request.POST.get("do", "")
        try:
            if do in ("approve", "force"):
                pp.approve(req, request.user, where="minerva", force=do == "force")
                self.message_user(request, f"№{req.pk} {req.sku}: опубліковано — товар уже в магазині.")
            elif do == "reject":
                self.message_user(request, f"№{req.pk} {req.sku}: "
                                  + pp.reject(req, request.user, request.POST.get("reason", ""), where="minerva"))
            else:
                raise PortalError(400, "bad_action", "Невідома дія.")
        except PortalError as e:
            self.message_user(request, e.message, messages.ERROR)
        return redirect(reverse("admin:shop_shopproductrequest_change", args=[pk]))
