"""🧬 Саморозвиток Minerva в адмінці — лише адміністратор Minerva (`is_minerva_admin`).

• «💡 Побажання до Minerva» (`WishAdmin`): список з видом, «просили N разів», звідки; панель над списком — скільки
  нових, «🧠 Проаналізувати всі нові» (AI → завдання, evolve/analysis.start у фоні, сторінка оновлюється сама, поки
  йде), дії з вибраними: проаналізувати, «🧾 Скласти завдання без AI», відхилити, знову нове.
• «🧾 Завдання на доробку» (`SpecAdmin`): угорі картки — вікно рішення (коротко, що буде впроваджено, ризик,
  кнопки ✅ Прийняти й реалізувати / ✕ Відхилити / 📋 Копіювати MD / ⬇ MD-файл / 💬 Передано в чат / 🚀 Впроваджено /
  ↺ Ще раз) — кнопки форми картки (`_evolve`): спершу зберігаються правки, потім дія (`response_change`); змінили
  поля, а MD — ні → MD складається заново. Результат виконавця — гілка, коміт, тести, журнал.
• «⚙️ Налаштування саморозвитку» (`EvolveSettingsAdmin`): що бачать LLM, модель аналізу, виконавець і як його
  запустити на ПК.
"""
from django.contrib import admin, messages
from django.db.models import Count
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from core.utils import is_minerva_admin

from . import analysis, build_model, roadmap, services
from .models import EvolveSettings, Spec, Wish


class AdminOnlyMixin:
    def has_module_permission(self, request):
        return is_minerva_admin(request.user)

    def has_view_permission(self, request, obj=None):
        return is_minerva_admin(request.user)

    def has_add_permission(self, request):
        return is_minerva_admin(request.user)

    def has_change_permission(self, request, obj=None):
        return is_minerva_admin(request.user)

    def has_delete_permission(self, request, obj=None):
        return is_minerva_admin(request.user)


class RoadmapMixin:
    """Під назвою кожного рядка — дорожня карта (evolve/roadmap.py), над списком — плитки по стадіях."""
    @admin.display(description="Змінено", ordering="updated_at")
    def changed_col(self, obj):
        return timezone.localtime(obj.updated_at).strftime("%d.%m.%y %H:%M")

    @staticmethod
    def _title(url, title, meta, roadmap_html):
        """Назва, під нею дрібно — вид / ризик, розділ і звідки, далі дорожня карта."""
        return format_html('<a class="evx-title" href="{}" translate="no">{}</a><div class="evx-meta">{}</div>{}',
                           url, title, format_html_join(" · ", "<span>{}</span>", ((x,) for x in meta if x)),
                           roadmap_html)

    def _roadmap_context(self, request):
        if not hasattr(request, "_evx_ctx"):
            request._evx_ctx = roadmap.context()
        return request._evx_ctx

    def get_changelist_instance(self, request):
        self._evx_ctx = self._roadmap_context(request)       # до малювання рядків
        return super().get_changelist_instance(request)

    def changelist_view(self, request, extra_context=None):
        ctx = self._roadmap_context(request)
        extra = {**(extra_context or {}), "evx_over": roadmap.overview(ctx),
                 "evx_wish_url": reverse("admin:evolve_wish_changelist"),
                 "evx_spec_url": reverse("admin:evolve_spec_changelist")}
        return super().changelist_view(request, extra)


# ── 💡 Побажання ─────────────────────────────────────────────────────────────

@admin.register(Wish)
class WishAdmin(AdminOnlyMixin, RoadmapMixin, admin.ModelAdmin):
    list_display = ("title_col", "times_col", "changed_col")
    list_display_links = None                                # посилання — у title_col, під ним дорожня карта
    list_select_related = ("spec",)
    list_filter = ("status", "kind", "source")
    search_fields = ("title", "text", "area", "client", "where")
    readonly_fields = ("times", "source", "client", "api_key", "author", "spec_link", "created_at", "updated_at")
    fieldsets = (
        (None, {"fields": ("title", "kind", "area", "text", "where", "example")}),
        ("Стан", {"fields": ("status", "note", "spec_link", "times")}),
        ("Звідки", {"fields": ("source", "client", "author", "api_key", "created_at", "updated_at")}),
    )
    actions = ["analyse_selected", "spec_selected", "reject_selected", "renew_selected"]
    change_list_template = "admin/evolve/wish/change_list.html"
    list_per_page = 100

    @admin.display(description="Що зробити і на якій стадії", ordering="title")
    def title_col(self, obj):
        rm = roadmap.for_wish(obj, self._evx_ctx)
        spec = obj.spec if obj.spec_id else None
        return self._title(
            reverse("admin:evolve_wish_change", args=[obj.pk]), obj.title,
            (obj.get_kind_display(), obj.area, obj.get_source_display(), obj.client),
            roadmap.html(rm, link=reverse("admin:evolve_spec_change", args=[spec.pk]) if spec else "",
                         link_text=f"{spec.risk_icon} Завдання #{spec.pk}" if spec else ""))

    @admin.display(description="Просили", ordering="times")
    def times_col(self, obj):
        return format_html("<b>{}×</b>", obj.times) if obj.times > 1 else "1"

    @admin.display(description="Завдання")
    def spec_link(self, obj):
        if not obj.spec_id:
            return "—"
        spec = obj.spec
        return format_html('<a href="{}">{} #{} {}</a>', reverse("admin:evolve_spec_change", args=[spec.pk]),
                           spec.risk_icon, spec.pk, spec.get_status_display())

    def save_model(self, request, obj, form, change):
        if not change:
            obj.source, obj.author = Wish.MANUAL, request.user
        obj.title = " ".join(services.redact(obj.title).split())[:200]
        obj.fingerprint = services.fingerprint(obj.title)
        super().save_model(request, obj, form, change)

    def get_urls(self):
        wrap = self.admin_site.admin_view
        return [path("analyse/", wrap(self.analyse_view), name="evolve_wish_analyse")] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra = extra_context or {}
        extra.update({"evx_counts": services.counts(), "evx_state": analysis.state(),
                      "evx_settings": services.settings_()})
        return super().changelist_view(request, extra)

    def analyse_view(self, request):
        if request.method != "POST" or not self.has_change_permission(request):
            return redirect("admin:evolve_wish_changelist")
        self._start(request, None)
        return redirect("admin:evolve_wish_changelist")

    def _start(self, request, ids):
        if not analysis.pending(ids):
            messages.warning(request, "Немає нових побажань для аналізу.")
        elif analysis.start(request.user, ids):
            if analysis.via_runner():
                messages.info(request, "🧠 Аналіз у черзі виконавця Claude Code на ПК (підписка Claude) — він "
                                       "візьме його протягом 10 хв. Сторінка оновиться сама.")
            else:
                messages.info(request, "🧠 Аналіз запущено — Minerva групує побажання в завдання. "
                                       "Сторінка оновиться сама.")
        else:
            messages.warning(request, "Аналіз уже йде — зачекайте.")

    @admin.action(description="🧠 Проаналізувати вибрані (AI → завдання)")
    def analyse_selected(self, request, queryset):
        self._start(request, list(queryset.filter(status=Wish.NEW).values_list("pk", flat=True)))

    @admin.action(description="🧾 Скласти завдання з вибраних без AI")
    def spec_selected(self, request, queryset):
        try:
            spec = analysis.manual_spec(request.user, list(queryset.order_by("pk")))
        except analysis.AnalysisError as e:
            messages.error(request, str(e))
            return None
        messages.success(request, f"Складено завдання #{spec.pk} — перевірте й вирішіть.")
        return HttpResponseRedirect(reverse("admin:evolve_spec_change", args=[spec.pk]))

    @admin.action(description="✕ Відхилити вибрані")
    def reject_selected(self, request, queryset):
        n = queryset.exclude(status=Wish.DONE).update(status=Wish.REJECTED)
        messages.success(request, f"Відхилено: {n}.")

    @admin.action(description="🆕 Знову нові (вийняти із завдання)")
    def renew_selected(self, request, queryset):
        n = queryset.exclude(spec__status__in=(Spec.RUNNING, Spec.MERGED)).update(status=Wish.NEW, spec=None)
        messages.success(request, f"Знову нових: {n}.")


# ── 🧾 Завдання ──────────────────────────────────────────────────────────────

SPEC_TEXT_FIELDS = ("title", "summary", "changes", "acceptance", "questions", "areas", "risk", "risk_reasons")
BUTTONS = {
    "approve": "✅ Прийняти й реалізувати",
    "reject": "✕ Відхилити",
    "to_chat": "💬 Передано в чат Claude Code",
    "merged": "🚀 Злито й впроваджено",
    "requeue": "↺ Ще раз — у чергу виконавця",
    "back": "↩ Назад на перевірку",
    "rebuild": "🔄 Скласти MD заново",
}


class StageFilter(admin.SimpleListFilter):
    title = "стадією"
    parameter_name = "stage"

    def lookups(self, request, model_admin):
        return [(key, label) for key, (label, _who) in roadmap.STAGES.items()]

    def queryset(self, request, queryset):
        return roadmap.in_stage(queryset, self.value()) if self.value() else queryset


class WishInline(admin.TabularInline):
    model = Wish
    fields = ("kind", "title", "times", "status", "source", "client")
    readonly_fields = fields
    extra = 0
    can_delete = False
    show_change_link = True
    verbose_name_plural = "💡 Побажання в цьому завданні"

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Spec)
class SpecAdmin(AdminOnlyMixin, RoadmapMixin, admin.ModelAdmin):
    list_display = ("title_col", "changed_col")
    list_display_links = None                                # посилання — у title_col, під ним дорожня карта
    list_filter = (StageFilter, "risk", "status")
    search_fields = ("title", "summary", "changes", "md", "branch")
    readonly_fields = ("status", "ai_model", "created_by", "decided_by", "decided_at", "runner_panel",
                       "created_at", "updated_at")
    fieldsets = (
        ("Завдання", {"fields": ("title", "summary", "changes", "acceptance", "questions", "areas")}),
        ("Ризик", {"fields": ("risk", "risk_reasons")}),
        ("MD для Claude Code", {"classes": ("collapse",), "fields": ("md",)}),
        ("Рішення", {"fields": ("status", "decision_note", "decided_by", "decided_at", "created_by", "ai_model")}),
        ("Виконавець Claude Code", {"fields": ("runner_panel",)}),
    )
    inlines = [WishInline]
    change_form_template = "admin/evolve/spec/change_form.html"
    change_list_template = "admin/evolve/spec/change_list.html"

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(wishes_n=Count("wishes"))

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.status in (Spec.RUNNING, Spec.MERGED):   # виконавець працює з цим MD
            fields += [f for f in SPEC_TEXT_FIELDS + ("md",) if f not in fields]
        return fields

    @admin.display(description="Завдання і на якій стадії", ordering="title")
    def title_col(self, obj):
        return self._title(reverse("admin:evolve_spec_change", args=[obj.pk]), f"#{obj.pk} {obj.title}",
                           (f"Ризик: {obj.get_risk_display()}", obj.areas, f"Побажань: {obj.wishes_n}",
                            build_model.short(obj)),
                           roadmap.html(roadmap.for_spec(obj, self._evx_ctx)))

    @admin.display(description="Результат")
    def runner_panel(self, obj):
        if not obj or not (obj.claimed_at or obj.result or obj.log):
            return "Ще не виконувалось."
        rows = [("Виконавець", obj.runner), ("Модель", build_model.name(obj.model_used)), ("Узято", _dt(obj.claimed_at)), ("Закінчено", _dt(obj.finished_at)),
                ("Спроб", obj.attempts), ("Гілка", obj.branch), ("Коміт", obj.commit),
                ("Злито в main", " · ".join(x for x in (_dt(obj.merged_at), obj.merged_commit[:8]) if x)),
                ("Витрати", f"${obj.cost_usd}" if obj.cost_usd else "")]
        head = format_html_join("", '<div><b>{}:</b> <span translate="no">{}</span></div>',
                                ((k, v) for k, v in rows if v not in ("", None, 0)))
        blocks = format_html_join(
            "", '<details {}><summary>{}</summary><pre class="evx-pre" translate="no">{}</pre></details>',
            ((("open" if name == "Що зробив Claude Code" else ""), name, text)
             for name, text in (("Що зробив Claude Code", obj.result), ("Тести", obj.tests),
                                ("Змінені файли", obj.diffstat), ("Журнал", obj.log)) if text))
        return format_html("{}{}", head, blocks)

    def get_urls(self):
        wrap = self.admin_site.admin_view
        return [path("<int:pk>/md/", wrap(self.md_view), name="evolve_spec_md")] + super().get_urls()

    def md_view(self, request, pk):
        spec = get_object_or_404(Spec, pk=pk)
        if not self.has_view_permission(request, spec):
            return HttpResponse(status=403)
        response = HttpResponse(services.task_md(spec), content_type="text/markdown; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="minerva-task-{spec.pk}.md"'
        return response

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        changed = set(form.changed_data or ())
        model = request.POST.get("_evolve_model", "")          # вибір — у вікні рішення, поруч із «✅ Прийняти»
        if model in dict(Spec.BUILD_MODELS) and obj.status not in (Spec.RUNNING, Spec.MERGED):
            obj.build_model = model
        if changed & {"title", "summary", "changes", "acceptance"}:   # інше завдання — порада Claude не про нього
            obj.model_pick = obj.model_why = ""
        super().save_model(request, obj, form, change)
        # CharField обрізає пробіли й \r\n → «md змінено» навіть без правки: порівнюємо самі тексти
        md_edited = _norm(form.cleaned_data.get("md")) != _norm(form.initial.get("md"))
        if not obj.md.strip() or (changed & set(SPEC_TEXT_FIELDS) and not md_edited):
            obj.md = analysis.build_md(obj)
            obj.save(update_fields=["md"])

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        extra = extra_context or {}
        if object_id:
            spec = Spec.objects.filter(pk=object_id).first()
            if spec is not None:
                ctx = roadmap.context()
                s = ctx["settings"]
                rm = roadmap.for_spec(spec, ctx, wish=spec.wishes.order_by("created_at").first())
                extra.update({"evx": spec, "evx_buttons": self._buttons(spec, s), "evx_settings": s,
                              "evx_rm": rm, "evx_label": rm["badge"],
                              "evx_main": self._main_button(spec), "evx_model": _model_box(spec),
                              "evx_changes": spec.lines("changes"), "evx_acceptance": spec.lines("acceptance"),
                              "evx_questions": spec.lines("questions"),
                              "evx_md_url": reverse("admin:evolve_spec_md", args=[spec.pk]),
                              "evx_md": services.task_md(spec)})
        return super().changeform_view(request, object_id, form_url, extra)

    @staticmethod
    def _main_button(spec) -> str:
        """Яку кнопку виділити — та, до якої веде «Далі» дорожньої карти."""
        return {"decide": "approve", "fix": "requeue", "deploy": "merged", "chat": "merged"}.get(roadmap.stage(spec), "")

    @staticmethod
    def _buttons(spec, s) -> list:
        st = spec.status
        out = []
        if st in (Spec.DRAFT, Spec.READY, Spec.MANUAL):
            out.append(("approve", spec.risk == Spec.CRITICAL))
        if st in (Spec.FAILED, Spec.DONE):
            out.append(("requeue", spec.risk == Spec.CRITICAL))
        if st == Spec.APPROVED:
            out.append(("back", False))
        if st in (Spec.DONE, Spec.MANUAL, Spec.APPROVED, Spec.FAILED):
            out.append(("merged", False))
        if st in (Spec.DRAFT, Spec.READY, Spec.FAILED, Spec.DONE):
            out.append(("to_chat", False))
        if st not in (Spec.RUNNING, Spec.MERGED, Spec.REJECTED):
            out.append(("reject", False))
        if st not in (Spec.RUNNING,):
            out.append(("rebuild", False))
        return [(key, BUTTONS[key], disabled) for key, disabled in out]

    def response_change(self, request, obj):
        action = request.POST.get("_evolve", "")
        if not action:
            return super().response_change(request, obj)
        note = request.POST.get("_evolve_note", "")
        try:
            if action == "rebuild":
                obj.md = analysis.build_md(obj)
                obj.save(update_fields=["md", "updated_at"])
                messages.success(request, "MD складено заново з полів завдання.")
            elif action == "requeue":
                services.requeue(obj, request.user)
                messages.success(request, "Знову в черзі виконавця.")
            elif action == "back":
                services.back_to_review(obj, request.user)
                messages.success(request, "Повернено на перевірку.")
            elif action in services.ACTIONS:
                services.ACTIONS[action](obj, request.user, note)
                messages.success(request, _DONE_TEXT.get(action, "Готово."))
                if action == "approve" and not services.settings_().runner_enabled:
                    messages.warning(request, "Виконавця вимкнено в «⚙️ Налаштування саморозвитку» — завдання "
                                              "чекає в черзі. Або скопіюйте MD і дайте Claude Code в чаті.")
            else:
                messages.error(request, "Невідома дія.")
        except services.EvolveError as e:
            messages.error(request, str(e))
        return HttpResponseRedirect(reverse("admin:evolve_spec_change", args=[obj.pk]))


_DONE_TEXT = {
    "approve": "✅ Прийнято — виконавець Claude Code візьме завдання й зробить його на окремій гілці.",
    "reject": "Завдання відхилено (і його побажання).",
    "to_chat": "Позначено: реалізується в чаті Claude Code.",
    "merged": "🚀 Позначено як впроваджене — побажання «зроблено».",
}


def _model_box(spec) -> dict:
    """Вибір моделі у вікні рішення й рядок під ним: що й чому вирішив Claude, чим зроблено."""
    return {"choices": Spec.BUILD_MODELS, "value": spec.build_model, "auto": spec.build_model == build_model.AUTO,
            "locked": spec.status in (Spec.RUNNING, Spec.MERGED, Spec.REJECTED),
            "pick": build_model.name(build_model.clean(spec.model_pick, "", spec.risk)[0]), "why": spec.model_why,
            "used": "" if spec.status == Spec.RUNNING else build_model.name(spec.model_used)}


def _norm(text) -> str:
    return "\n".join(line.rstrip() for line in str(text or "").replace("\r\n", "\n").strip().splitlines())


def _dt(value):
    return timezone.localtime(value).strftime("%d.%m.%Y %H:%M") if value else ""


# ── ⚙️ Налаштування ──────────────────────────────────────────────────────────

@admin.register(EvolveSettings)
class EvolveSettingsAdmin(AdminOnlyMixin, admin.ModelAdmin):
    readonly_fields = ("prompt_preview", "runner_status", "runner_howto")
    fieldsets = (
        ("💡 Побажання від LLM", {"fields": ("enabled", "daily_limit", "prompt", "prompt_preview")}),
        ("🧠 Аналіз", {"fields": ("analysis_via", "ai_model", "notify")}),
        ("🤖 Виконавець Claude Code на ПК", {"fields": ("runner_enabled", "runner_limit_pct", "runner_budget_usd", "runner_status",
                                                       "runner_howto")}),
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        EvolveSettings.load()
        return redirect("admin:evolve_evolvesettings_change", 1)

    @admin.display(description="Що LLM отримують у MCP зараз")
    def prompt_preview(self, obj):
        return format_html('<pre class="evx-pre" style="white-space:pre-wrap;max-width:900px" translate="no">{}</pre>',
                           services.prompt_text(obj))

    @admin.display(description="Стан")
    def runner_status(self, obj):
        c = services.counts()
        seen = (f"востаннє звертався {_dt(obj.runner_seen_at)} ({obj.runner_name or 'ПК'})" if obj.runner_seen_at
                else "ще не звертався")
        usage = services.usage_text()
        return format_html("Виконавець {}. У черзі: {}, готово на гілці: {}.{}", seen, c["queue"], c["done"],
                           format_html("<br>{}", usage) if usage else "")

    @admin.display(description="Як запустити")
    def runner_howto(self, obj):
        return mark_safe(
            '<ol style="margin:0;padding-left:18px;max-width:900px">'
            '<li>«REST API → API Ключі» → новий ключ з правом <code>evolve:write</code>, власник — адміністратор.</li>'
            '<li>На ПК розробки з репозиторієм Minerva й Claude Code: '
            '<code translate="no">python evolve\\runner\\evolve_runner.py --setup</code> — адреса Minerva, ключ, '
            'тека репозиторію (файл <code translate="no">%USERPROFILE%\\.minerva-evolve\\config.json</code>).</li>'
            '<li>Claude Code на цьому ПК має бути увійшов (<code translate="no">claude</code>) або '
            '<code translate="no">claude setup-token</code> → змінна <code translate="no">CLAUDE_CODE_OAUTH_TOKEN</code>.'
            '</li><li>Увімкніть тут «Виконавець … може брати завдання», потім '
            '<code translate="no">python evolve\\runner\\evolve_runner.py --loop</code> (або Планувальник завдань '
            'Windows з <code translate="no">--once</code> кожні 10 хв).</li>'
            '<li>Виконавець робить завдання в окремій теці на гілці <code translate="no">evolve/&lt;N&gt;-…</code> і '
            'звітує сюди. Злити в main і оновити сервер — ви.</li></ol>')
