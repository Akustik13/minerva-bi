"""🔎 Хто що шукав на сайті (ShopSearchEvent) — кожен пошук окремо: коли, що, скільки знайшов сайт, хто (покупець з
кабінетом — посилання на акаунт і клієнта CRM; гість — анонімний відбиток дня), мова. Лише перегляд; видалити — для
запитів покупця на видалення даних. Статистика — «📊 Статистика пошуку» (ShopSearchQueryAdmin.stats_view).
"""
from urllib.parse import urlencode

from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html

from .models import ShopSearchEvent


class _WhoFilter(admin.SimpleListFilter):
    title = "Хто шукав"
    parameter_name = "who"

    def lookups(self, request, model_admin):
        return [("account", "👤 Покупці з кабінетом"), ("guest", "Гості (без кабінету)")]

    def queryset(self, request, queryset):
        if self.value() == "account":
            return queryset.exclude(customer=None)
        if self.value() == "guest":
            return queryset.filter(customer=None)
        return queryset


class _FoundFilter(admin.SimpleListFilter):
    title = "Знайшов сайт"
    parameter_name = "found"

    def lookups(self, request, model_admin):
        return [("0", "⚠️ Нічого не знайшов"), ("1", "Щось знайшов")]

    def queryset(self, request, queryset):
        if self.value() == "0":
            return queryset.filter(results=0)
        if self.value() == "1":
            return queryset.filter(results__gt=0)
        return queryset


def who_html(ev, link=True) -> str:
    c = ev.customer
    if c is not None:
        label = c.company or c.name or c.email
        acc = reverse("admin:shop_shopcustomer_change", args=[c.pk])
        crm = (format_html(' · <a href="{}" title="Клієнт CRM">CRM</a>',
                           reverse("admin:crm_customer_change", args=[c.crm_customer_id]))
               if c.crm_customer_id else "")
        return format_html('👤 <a href="{}" translate="no">{}</a> <span style="opacity:.7" translate="no">{}</span>{}',
                           acc, label, c.email if label != c.email else "", crm)
    if ev.visitor:
        tag = f"гість {ev.visitor[:6]}"
        if not link:
            return tag
        day = ev.created_at.date().isoformat()
        url = reverse("admin:shop_shopsearchevent_changelist") + "?" + urlencode({"visitor": ev.visitor,
                                                                                  "created_at__date": day})
        return format_html('<a href="{}" title="Що цей гість шукав того дня (анонімно, без особи)">{}</a>', url, tag)
    return "гість"


@admin.register(ShopSearchEvent)
class ShopSearchEventAdmin(admin.ModelAdmin):
    list_display = ["created_at", "query_col", "results_col", "who_col", "lang", "shop"]
    list_filter = ["shop", _WhoFilter, _FoundFilter, "lang"]
    search_fields = ["query", "customer__email", "customer__company", "customer__name"]
    date_hierarchy = "created_at"
    list_select_related = ["customer", "shop"]
    list_per_page = 100
    readonly_fields = ["shop", "query", "results", "lang", "customer", "visitor", "created_at"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def lookup_allowed(self, lookup, value, request=None):
        # посилання «Хто шукав» / «гість …»: точний запит, відбиток гостя, день, покупець
        if lookup in ("query", "visitor", "created_at__date", "customer", "customer__id__exact"):
            return True
        return super().lookup_allowed(lookup, value, request)

    @admin.display(description="Запит", ordering="query")
    def query_col(self, obj):
        url = reverse("admin:shop_shopsearchevent_changelist") + "?" + urlencode({"query": obj.query})
        return format_html('<a href="{}" translate="no" title="Усі, хто шукав це">{}</a>', url, obj.query)

    @admin.display(description="Знайдено", ordering="results")
    def results_col(self, obj):
        return format_html('<b style="color:#cf222e">⚠️ 0</b>') if obj.results == 0 else obj.results

    @admin.display(description="Хто шукав")
    def who_col(self, obj):
        return who_html(obj)
