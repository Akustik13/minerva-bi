"""Адмінка номерів продукції: реєстр зі швидкою панеллю «🔢 Новий номер» / «🔍 Знайти номер», картка номера,
довідники, налаштування, імпорт таблиці Excel і вивантаження.

Логіка — services.py (видача, пошук, довідка), assist.py (AI-підбір), excel.py (імпорт / експорт); тут — права,
сторінки й JSON для швидкої панелі. Номер видається лише POST з правом add (`services.take`, атомарно).
"""
import functools
import json
import logging
import operator
import uuid

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from .models import Application, Creator, NumberCustomer, NumberSettings, ProductNumber, ProductType
from . import assist, excel, services

logger = logging.getLogger(__name__)

SUGGEST_LIMIT = 40            # AI-підборів на людину за 10 хв
IMPORT_TTL = 1800             # розібрана таблиця чекає «Імпортувати» пів години
IMPORT_MAX_MB = 20


def _json_body(request) -> dict:
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body or b"{}")
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}
    return request.POST.dict()


def _project(value):
    """Проєкт за pk, кодом P-… або «P-2026-001 · Назва»."""
    from projects.models import Project
    value = str(value or "").strip()
    if not value:
        return None
    if value.isdigit():
        return Project.objects.filter(pk=int(value)).first()
    return Project.objects.filter(code__iexact=value.split()[0]).first()


# ── Фільтри ───────────────────────────────────────────────────────────────────

class DuplicateFilter(admin.SimpleListFilter):
    title = "⚠️ Дублі"
    parameter_name = "dup"

    def lookups(self, request, model_admin):
        return [("1", "Номер має кілька записів")]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return queryset.filter(number__in=services.duplicate_numbers())
        return queryset


class ProductsFilter(admin.SimpleListFilter):
    title = "📦 Товари на складі"
    parameter_name = "stock"

    def lookups(self, request, model_admin):
        return [("yes", "Є товар з цим номером"), ("no", "Товару ще немає")]

    def queryset(self, request, queryset):
        if self.value() not in ("yes", "no"):
            return queryset
        from django.db.models import Exists, OuterRef
        from django.db.models.functions import Upper
        from inventory.models import Product
        sub = Product.objects.annotate(_u=Upper("sku")).filter(_u__startswith=Upper(OuterRef("base")))
        qs = queryset.annotate(_has=Exists(sub))
        return qs.filter(_has=self.value() == "yes")


# ── Форми ─────────────────────────────────────────────────────────────────────

class ManualNumberForm(forms.ModelForm):
    """«Записати наявний номер вручну» — номер, який уже десь використали (варіант AN240202-04H, номер з Altium)."""

    class Meta:
        model = ProductNumber
        fields = ("number", "description", "status", "customer", "project", "modified_on", "hfss_file",
                  "altium_file", "gerber_files", "variants", "notes")

    def clean_number(self):
        raw = self.cleaned_data.get("number", "")
        p = services.parse(raw)
        if p is None or p.number.upper() != " ".join(str(raw).split()).upper():
            raise forms.ValidationError("Номер — 2 латинські літери й 6 цифр, за бажанням варіант через дефіс: "
                                        "TB240401 або AN240202-04H.")
        missing = []
        if not ProductType.objects.filter(code=p.type).exists():
            missing.append(f"тип {p.type}")
        if not Application.objects.filter(code=p.app).exists():
            missing.append(f"частоту {p.app}")
        if not Creator.objects.filter(code=p.creator).exists():
            missing.append(f"розробника {p.creator}")
        if missing:
            raise forms.ValidationError("У довідниках немає: " + ", ".join(missing) + ". Спершу додайте їх.")
        if ProductNumber.objects.filter(number__iexact=p.number).exists():
            raise forms.ValidationError(f"{p.number} уже є в реєстрі — відкрийте його через пошук.")
        return p.number


# ── Реєстр ────────────────────────────────────────────────────────────────────

@admin.register(ProductNumber)
class ProductNumberAdmin(admin.ModelAdmin):
    change_list_template = "admin/product_numbers/productnumber/change_list.html"
    change_form_template = "admin/product_numbers/productnumber/change_form.html"
    list_display = ("number_col", "meaning_col", "description_col", "customer_col", "status_col", "modified_on",
                    "products_col", "project_col")
    list_display_links = None
    list_filter = ("status", "type", "application", "creator", "customer", ProductsFilter,
                   ("project", admin.EmptyFieldListFilter), "source", DuplicateFilter)
    search_fields = ("number", "description", "notes", "customer__name", "hfss_file", "altium_file", "gerber_files",
                     "variants", "request_text", "project__code", "project__name")
    autocomplete_fields = ("customer", "project")
    list_per_page = 100
    list_select_related = ("type", "application", "creator", "customer", "project")
    readonly_fields = ("number", "meaning_panel", "products_panel", "group_panel", "source", "request_text",
                       "created_by", "created_at", "updated_at", "excel_row")

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is None:
            kwargs["form"] = ManualNumberForm
        return super().get_form(request, obj, change=change, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        return () if obj is None else self.readonly_fields

    def get_fieldsets(self, request, obj=None):
        self._pn_can_change = bool(obj and self.has_change_permission(request, obj))   # кнопка «🔀» у картці
        files = ("📁 Файли", {"fields": ["hfss_file", "altium_file", "gerber_files", "variants"]})
        if obj is None:
            return [(None, {"fields": ["number", "description", "status", "customer", "project", "modified_on"],
                            "description": "Номер, який уже використали поза Minerva (варіант плати, номер з "
                                           "Altium). Новий номер беріть угорі списку — «🔢 Новий номер»."}),
                    files, ("📝 Примітки", {"fields": ["notes"]})]
        return [
            (None, {"fields": ["meaning_panel", "description", "status", "customer", "project", "modified_on"]}),
            ("📦 Товари складу з цим номером", {"fields": ["products_panel"]}),
            files,
            ("📝 Примітки", {"fields": ["notes"]}),
            ("🗂 Група номерів", {"fields": ["group_panel"], "classes": ["collapse"]}),
            ("Службове", {"fields": ["number", "source", "request_text", "created_by", "created_at", "updated_at",
                                     "excel_row"], "classes": ["collapse"]}),
        ]

    def get_search_results(self, request, queryset, search_term):
        """Номер чи артикул (AN220213-01C-175-MHF1) → записи цієї основи; частина (AN08) — група."""
        p = services.parse(search_term)
        if p:
            return queryset.filter(base=p.base), False
        pre = services.prefix_of(search_term)
        if pre:
            return queryset.filter(base__startswith=pre), False
        return super().get_search_results(request, queryset, search_term)

    def get_changelist_instance(self, request):
        cl = super().get_changelist_instance(request)
        self._products = {}
        bases = {o.base for o in cl.result_list}
        if bases and request.user.has_perm("inventory.view_product"):
            from inventory.models import Product
            cond = functools.reduce(operator.or_, (Q(sku__istartswith=b) for b in bases))
            for sku in Product.objects.filter(cond).values_list("sku", flat=True):
                key = sku[:8].upper()
                self._products[key] = self._products.get(key, 0) + 1
        return cl

    def add_view(self, request, form_url="", extra_context=None):
        """Новий номер — швидка панель угорі списку; ця форма — лише «записати наявний номер вручну»."""
        if request.method == "GET" and request.GET.get("manual") != "1":
            url = reverse("admin:product_numbers_productnumber_changelist") + "?new=1"
            if request.GET.get("project"):
                url += "&for_project=" + str(request.GET["project"])
            return redirect(url)
        return super().add_view(request, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if not change:
            p = services.parse(obj.number)
            obj.number, obj.base, obj.suffix, obj.serial = p.number, p.base, p.suffix, p.serial
            obj.type = ProductType.objects.filter(code=p.type).first()
            obj.application = Application.objects.filter(code=p.app).first()
            obj.creator = Creator.objects.filter(code=p.creator).first()
            obj.source = ProductNumber.MINERVA
            obj.created_by = request.user
            obj.modified_on = obj.modified_on or timezone.localdate()
        elif form.changed_data and "modified_on" not in form.changed_data:
            obj.modified_on = timezone.localdate()
        super().save_model(request, obj, form, change)

    # ── Колонки ──

    @admin.display(description="Номер", ordering="base")
    def number_col(self, obj):
        return format_html('<a href="{}" translate="no" class="pn-num">{}</a> '
                           '<button type="button" class="pn-copy" data-pn-copy="{}" title="Копіювати">📋</button>',
                           services.admin_url(obj), obj.number, obj.number)

    @admin.display(description="Тип · частота · автор")
    def meaning_col(self, obj):
        bits = [(obj.base[:2], obj.type.name if obj.type_id else "?"),
                (obj.base[2:4], obj.application.name if obj.application_id else "?"),
                (obj.base[4:6], obj.creator.name if obj.creator_id else "?")]
        return format_html_join(" · ", '<span title="{}" translate="no">{}</span>', ((n, c) for c, n in bits))

    @admin.display(description="Опис")
    def description_col(self, obj):
        text = " ".join((obj.description or "").split())
        return format_html('<span translate="no" title="{}">{}</span>', text,
                           text if len(text) <= 90 else text[:88] + "…") if text else "—"

    @admin.display(description="Клієнт", ordering="customer__name")
    def customer_col(self, obj):
        return format_html('<span translate="no">{}</span>', obj.customer.name) if obj.customer_id else "—"

    @admin.display(description="Стан", ordering="status")
    def status_col(self, obj):
        return format_html('<span class="pn-st pn-st-{}">{}</span>', services.STATUS_TONE.get(obj.status, ""),
                           obj.get_status_display())

    @admin.display(description="Склад")
    def products_col(self, obj):
        n = getattr(self, "_products", {}).get(obj.base.upper(), 0)
        if not n:
            return "—"
        return format_html('<a href="{}?q={}" title="Товари з артикулом, що починається з {}">📦 {}</a>',
                           reverse("admin:inventory_product_changelist"), obj.base, obj.base, n)

    @admin.display(description="Проєкт", ordering="project__code")
    def project_col(self, obj):
        if not obj.project_id:
            return "—"
        return format_html('<a href="{}" title="{}" translate="no">{}</a>',
                           reverse("admin:projects_project_change", args=[obj.project_id]), obj.project.name,
                           obj.project.code)

    # ── Панелі картки ──

    @admin.display(description="Номер")
    def meaning_panel(self, obj):
        dec = services.decode(obj.base)
        parts = format_html_join("", '<div class="pn-part{}"><b translate="no">{}</b> <span>{}</span> '
                                     '<span class="pn-muted" translate="no">{}</span></div>',
                                 (("" if x["known"] else " pn-unknown", x["code"], x["label"], x["name"] or
                                   ("немає в довіднику" if not x["known"] else "")) for x in dec["parts"]))
        suffix = format_html('<div class="pn-part"><b translate="no">{}</b> <span>Варіант</span></div>',
                             obj.suffix) if obj.suffix else ""
        dup = ProductNumber.objects.filter(number__iexact=obj.number).exclude(pk=obj.pk).count()
        fix = ""
        if dup and getattr(self, "_pn_can_change", False):
            # type=button (не submit: Enter у полях картки не має її натискати); POST — скрипт change_form.html
            fix = format_html(' <button type="button" class="button" data-pn-renumber="{}" data-pn-old="{}">'
                              '🔀 Дати цьому запису новий номер</button>',
                              reverse("admin:product_numbers_renumber", args=[obj.pk]), obj.number)
        warn = format_html('<div class="pn-warn">⚠️ Цей номер має ще записів: {} — <a href="{}?q={}">показати</a>{}</div>',
                           dup, reverse("admin:product_numbers_productnumber_changelist"), obj.number, fix) if dup else ""
        return format_html('<div class="pn-head"><span class="pn-big" translate="no">{}</span> '
                           '<button type="button" class="pn-copy" data-pn-copy="{}">📋 Копіювати</button> '
                           '<span class="pn-st pn-st-{}">{}</span></div><div class="pn-parts">{}{}</div>{}',
                           obj.number, obj.number, services.STATUS_TONE.get(obj.status, ""), obj.get_status_display(),
                           parts, suffix, warn)

    @admin.display(description="Товари")
    def products_panel(self, obj):
        rows = services.products_for(obj.base)
        add = format_html('<a class="button" href="{}?sku={}">＋ Новий товар з цим номером</a>',
                          reverse("admin:inventory_product_add"), obj.number)
        if not rows:
            return format_html('<div class="pn-muted">На складі ще немає товару з артикулом, що починається з '
                               '<b translate="no">{}</b>.</div>{}', obj.base, add)
        body = format_html_join("", '<tr><td><a href="{}" translate="no">{}</a></td><td translate="no">{}</td>'
                                    '<td style="text-align:right">{}</td><td style="text-align:right">{}</td></tr>',
                                ((r["url"], r["sku"], r["name"], f'{r["on_hand"]:g}', f'{r["available"]:g}')
                                 for r in rows))
        return format_html('<table class="pn-table"><thead><tr><th>Артикул</th><th>Назва</th><th>На складі</th>'
                           '<th>Доступно</th></tr></thead><tbody>{}</tbody></table>{}', body, add)

    @admin.display(description="Група")
    def group_panel(self, obj):
        g = services.group_info(obj.group, limit=10)
        rows = format_html_join("", '<tr><td><a href="{}" translate="no">{}</a></td><td translate="no">{}</td>'
                                    '<td>{}</td></tr>',
                                ((x["url"], x["number"], (x["description"] or "—")[:90], x["status_name"])
                                 for x in g["latest"]))
        return format_html('<div class="pn-muted">У групі <b translate="no">{}</b> номерів: {} · наступний вільний: '
                           '<b translate="no">{}</b></div><table class="pn-table">{}</table>',
                           g["prefix"], g["count"], g["next"] or "—", rows)

    # ── Сторінки й JSON швидкої панелі ──

    def get_urls(self):
        wrap = self.admin_site.admin_view
        return [
            path("quick/peek/", wrap(self.peek_view), name="product_numbers_peek"),
            path("quick/suggest/", wrap(self.suggest_view), name="product_numbers_suggest"),
            path("quick/take/", wrap(self.take_view), name="product_numbers_take"),
            path("quick/undo/<int:pk>/", wrap(self.undo_view), name="product_numbers_undo"),
            path("quick/add-me/", wrap(self.add_me_view), name="product_numbers_add_me"),
            path("<int:pk>/renumber/", wrap(self.renumber_view), name="product_numbers_renumber"),
            path("lookup/", wrap(self.lookup_view), name="product_numbers_lookup"),
            path("import/", wrap(self.import_view), name="product_numbers_import"),
            path("export/", wrap(self.export_view), name="product_numbers_export"),
        ] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        get = request.GET.copy()
        focus = get.pop("new", [""])[0]
        for_project = _project(get.pop("for_project", [""])[0]) if "for_project" in get else None
        lookup_q = get.pop("pq", [""])[0]
        request.GET = get
        user = request.user
        can_add = self.has_add_permission(request)
        recent = list(ProductNumber.objects.filter(created_by=user).order_by("-created_at")[:6]) if can_add else []
        dicts = services.dictionaries(user)
        projects = []
        if can_add and user.has_perm("projects.view_project"):
            from projects.models import Project
            projects = [{"id": p.pk, "label": f"{p.code} · {p.name}"[:120]}
                        for p in Project.objects.exclude(status__in=("done", "cancelled")).order_by("-updated_at")[:300]]
        cust_for_project = None
        if for_project is not None and for_project.customer_id:
            nc = NumberCustomer.objects.filter(crm_customer_id=for_project.customer_id).first()
            cust_for_project = nc.pk if nc else None
        quick = {
            "dicts": dicts, "projects": projects, "canAdd": can_add,
            "aiOn": NumberSettings.load().ai_enabled,
            "project": ({"id": for_project.pk, "label": f"{for_project.code} · {for_project.name}"[:120],
                         "customer": cust_for_project} if for_project else None),
            "focus": focus == "1", "q": lookup_q,
            "urls": {"peek": reverse("admin:product_numbers_peek"), "suggest": reverse("admin:product_numbers_suggest"),
                     "take": reverse("admin:product_numbers_take"), "lookup": reverse("admin:product_numbers_lookup"),
                     "addMe": reverse("admin:product_numbers_add_me"),
                     "undo": reverse("admin:product_numbers_undo", args=[0])},
            "recent": [{"id": o.pk, "number": o.number, "description": o.description[:120],
                        "url": services.admin_url(o), "undo": services.can_undo(o, user)} for o in recent],
        }
        s = NumberSettings.load()
        extra = {"pn_quick": quick, "pn_stats": services.stats(), "pn_last_import": s.last_import_at,
                 "pn_can_import": self._can_import(request), "pn_can_export": self._can_export(request),
                 "title": "🔢 Номери продукції"}
        extra.update(extra_context or {})
        return super().changelist_view(request, extra)

    def _can_import(self, request):
        from core.utils import user_can
        return (self.has_add_permission(request) and self.has_change_permission(request)
                and user_can(request.user, "import"))

    def _can_export(self, request):
        from core.utils import user_can
        return self.has_view_permission(request) and user_can(request.user, "export")

    def peek_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        try:
            data = services.peek(request.GET.get("type"), request.GET.get("application"), request.GET.get("creator"))
        except services.NumberError as e:
            return JsonResponse({"ok": False, "error": str(e)})
        return JsonResponse({"ok": True, **data})

    def suggest_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_add_permission(request):
            return JsonResponse({"error": "Немає права брати номери."}, status=403)
        from core.shared_cache import cache
        key = f"pn-suggest-rate:{request.user.pk}"
        n = (cache.get(key) or 0) + 1
        cache.set(key, n, 600)
        if n > SUGGEST_LIMIT:
            return JsonResponse({"error": "Забагато підборів за 10 хвилин — зачекайте трохи."}, status=429)
        body = _json_body(request)
        data = assist.suggest(body.get("text", ""), request.user, use_ai=str(body.get("ai", "1")) != "0",
                              creator=body.get("creator", ""))
        data.pop("guess", None)
        return JsonResponse(data)

    def take_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_add_permission(request):
            return JsonResponse({"ok": False, "error": "Немає права брати номери."}, status=403)
        b = _json_body(request)
        project = _project(b.get("project"))
        if project is not None and not request.user.has_perm("projects.view_project"):
            project = None
        customer = b.get("customer") or None
        if customer and str(customer).isdigit():
            customer = f"#{customer}"
        source = ProductNumber.AI if str(b.get("from_ai", "")) in ("1", "true") else ProductNumber.MINERVA
        if str(b.get("confirm", "")) not in ("1", "true"):
            same = services.recent_same(request.user, b.get("description", ""), b.get("request", ""))
            if same is not None:                       # подвійне «Взяти» з тим самим описом — спершу питаємо
                return JsonResponse({"ok": False, "repeat": {"id": same.pk, "number": same.number,
                                                            "url": services.admin_url(same)},
                                     "error": f"Ви щойно взяли {same.number} з тим самим описом."}, status=409)
        try:
            obj = services.take(b.get("type"), b.get("application"), b.get("creator"),
                                description=b.get("description", ""), customer=customer, project=project,
                                status=b.get("status", ""), user=request.user, source=source,
                                request_text=b.get("request", ""))
        except services.NumberError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        self.log_addition(request, obj, [{"added": {}}])
        return JsonResponse({"ok": True, "id": obj.pk, "number": obj.number, "url": services.admin_url(obj),
                             "undo": True, "meaning": services.meaning_text(obj.type, obj.application, obj.creator,
                                                                            obj.serial)})

    def undo_view(self, request, pk):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        obj = get_object_or_404(ProductNumber, pk=pk)
        if not self.has_add_permission(request):
            return JsonResponse({"ok": False, "error": "Немає права."}, status=403)
        number = obj.number
        if services.can_undo(obj, request.user):
            self.log_deletions(request, ProductNumber.objects.filter(pk=obj.pk))
        error = services.undo(obj, request.user)
        if error:
            return JsonResponse({"ok": False, "error": error}, status=400)
        return JsonResponse({"ok": True, "number": number})

    def add_me_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_add_permission(request):
            return JsonResponse({"ok": False, "error": "Немає права."}, status=403)
        code = str(_json_body(request).get("code", "") or "").strip()
        try:                                           # code — «👷 Це я» (наявний код), без нього — новий код
            c = services.link_creator(request.user, code) if code else services.add_creator(request.user)
        except services.NumberError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, "code": c.code, "name": c.name})

    def renumber_view(self, request, pk):
        """«🔀 Дати цьому запису новий номер» — для дубля (той самий номер у різних виробів)."""
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        obj = get_object_or_404(ProductNumber, pk=pk)
        if not self.has_change_permission(request, obj):
            raise PermissionDenied
        old = obj.number
        try:
            obj = services.renumber(obj, request.user)
        except services.NumberError as e:
            messages.error(request, str(e))
        else:
            self.log_change(request, obj, [{"changed": {"fields": ["number"]}}])
            messages.success(request, f"Новий номер {obj.number} замість {old} — номер {old} лишився за іншим "
                                      "записом. Якщо старий номер уже стоїть на платі чи в Altium, виправте й там.")
        return redirect(services.admin_url(obj))

    def lookup_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        data = services.lookup(request.GET.get("q", ""))
        if not request.user.has_perm("inventory.view_product"):
            data.pop("products", None)
        if not request.user.has_perm("projects.view_project"):
            for r in data.get("records", []):
                r["project"] = None
            for r in (data.get("group") or {}).get("latest", []):
                r["project"] = None
        return JsonResponse(data, json_dumps_params={"default": str})

    def import_view(self, request):
        if not self._can_import(request):
            raise PermissionDenied
        from core.shared_cache import cache
        ctx = {**self.admin_site.each_context(request), "title": "📥 Імпорт таблиці номерів (Excel)",
               "opts": self.model._meta, "settings": NumberSettings.load()}
        if request.method == "POST":
            action = request.POST.get("action", "preview")
            update = request.POST.get("update") == "1"
            if action == "apply":
                token = request.POST.get("token", "")
                parsed = cache.get(f"pn-import:{request.user.pk}:{token}") if token else None
                if parsed is None:
                    messages.error(request, "Розібрана таблиця вже не збережена — завантажте файл ще раз.")
                    return redirect(reverse("admin:product_numbers_import"))
                result = excel.apply(parsed, update=update, user=request.user)
                cache.delete(f"pn-import:{request.user.pk}:{token}")
                messages.success(request, f"Імпортовано: нових номерів {result['created']}, оновлено "
                                          f"{result['updated']}, без змін {result['unchanged']}.")
                ctx.update({"result": result, "done": True})
                return render(request, "admin/product_numbers/productnumber/import.html", ctx)
            f = request.FILES.get("file")
            if f is None:
                messages.error(request, "Виберіть файл .xlsx.")
                return redirect(reverse("admin:product_numbers_import"))
            if f.size > IMPORT_MAX_MB * 1024 * 1024:
                messages.error(request, f"Файл більший за {IMPORT_MAX_MB} МБ.")
                return redirect(reverse("admin:product_numbers_import"))
            try:
                parsed = excel.read(f)
            except Exception as e:  # noqa: BLE001 — не та таблиця / зламаний файл → зрозуміле повідомлення
                logger.warning("product numbers import: %s", e)
                messages.error(request, f"Не вдалося прочитати таблицю: {e}")
                return redirect(reverse("admin:product_numbers_import"))
            preview = excel.apply(parsed, update=update, dry_run=True, user=request.user)
            token = uuid.uuid4().hex
            cache.set(f"pn-import:{request.user.pk}:{token}", parsed, IMPORT_TTL)
            ctx.update({"result": preview, "token": token, "update": update, "filename": f.name,
                        "sample": parsed["rows"][:15]})
        return render(request, "admin/product_numbers/productnumber/import.html", ctx)

    def export_view(self, request):
        if not self._can_export(request):
            raise PermissionDenied
        get = request.GET.copy()
        for k in ("new", "for_project", "pq"):
            get.pop(k, None)
        request.GET = get
        cl = self.get_changelist_instance(request)
        data = excel.export(cl.get_queryset(request))
        resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="product-numbers-{timezone.localdate():%Y%m%d}.xlsx"'
        return resp


# ── Довідники ─────────────────────────────────────────────────────────────────

class _CountMixin:
    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_n=Count("numbers"))

    @admin.display(description="Номерів", ordering="_n")
    def numbers_col(self, obj):
        return obj._n or "—"


@admin.register(ProductType)
class ProductTypeAdmin(_CountMixin, admin.ModelAdmin):
    list_display = ("code", "name", "numbers_col", "is_active", "order")
    list_editable = ("is_active", "order")
    search_fields = ("code", "name", "keywords")
    fields = ("code", "name", "keywords", "is_active", "order")


@admin.register(Application)
class ApplicationAdmin(_CountMixin, admin.ModelAdmin):
    list_display = ("code", "name", "band_from_mhz", "band_to_mhz", "numbers_col", "is_active", "order")
    list_editable = ("is_active", "order")
    search_fields = ("code", "name", "keywords")
    fields = ("code", "name", "band_from_mhz", "band_to_mhz", "keywords", "is_active", "order")


@admin.register(Creator)
class CreatorAdmin(_CountMixin, admin.ModelAdmin):
    list_display = ("code", "name", "user", "numbers_col", "is_active")
    list_editable = ("is_active",)
    search_fields = ("code", "name", "user__username", "user__first_name", "user__last_name")
    autocomplete_fields = ("user",)


@admin.register(NumberCustomer)
class NumberCustomerAdmin(_CountMixin, admin.ModelAdmin):
    list_display = ("name", "code", "crm_customer", "numbers_col", "is_active")
    list_editable = ("is_active",)
    search_fields = ("name", "code", "crm_customer__company", "crm_customer__name")
    autocomplete_fields = ("crm_customer",)


@admin.register(NumberSettings)
class NumberSettingsAdmin(admin.ModelAdmin):
    fields = ("ai_enabled", "ai_model", "default_status", "undo_minutes", "last_import_at", "last_import_text")
    readonly_fields = ("last_import_at", "last_import_text")

    def has_add_permission(self, request):
        return not NumberSettings.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        return redirect(reverse("admin:product_numbers_numbersettings_change", args=[NumberSettings.load().pk]))

    @admin.display(description="Підсумок останнього імпорту")
    def last_import_text(self, obj):
        d = obj.last_import or {}
        if not d:
            return "—"
        return (f"рядків {d.get('rows', 0)} · нових номерів {d.get('created', 0)} · оновлено {d.get('updated', 0)} · "
                f"без змін {d.get('unchanged', 0)} · помилок {d.get('errors', 0)} · дублів у таблиці "
                f"{len(d.get('duplicates', []))}")
