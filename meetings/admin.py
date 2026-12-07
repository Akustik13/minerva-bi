"""🎙 Наради — сторінки в адмінці (усе — лише власнику наради; суперкористувач і адміністратор Minerva чужих нарад
не бачать: список, сторінка й кожна дія відповідають 404).

Адреси (MeetingAdmin.get_urls; жодна не закінчується на add / change / delete — Layer 4 ModuleAccessMiddleware):
  new/                       підготовка «🎙 Записати нараду» (GET форма, POST — services.create)
  quick/                     «⚡ Швидкий запис» (GET сторінка, ?from=bench — з вікна запису; POST — services.quick_start
                             + квиток → 302 на вікно запису)
  <pk>/page/                 сторінка наради (change_view веде сюди)
  <pk>/record/               POST → одноразове посилання → 302 на вікно запису (RAG-ПК) з #minerva=<квиток>
  <pk>/ragpc/                POST «🖥 Відкрити на RAG-ПК» → одноразове посилання → 302 на сторінку наради на RAG-ПК
                             (#minerva-view=<квиток>: стан, тека, файли, помилка; services.issue_view_ticket)
  <pk>/status/               GET JSON для опитування (без розшифровки)
  <pk>/item/<item>/          POST JSON ✓ / ✕ / ↺ пункту → свіжий фрагмент
  <pk>/kb/                   POST «📚 Додати в мою базу знань»
  <pk>/save/                 POST «✏️ Змінити»
  <pk>/retry/                POST «🔄 Спробувати ще раз»
  <pk>/moments/              POST JSON «🔄 Знайти ключові моменти ще раз» — Claude у Minerva (meetings/ai_moments.py)
  <pk>/fix/                  POST JSON «✏️ Виправити помилки розпізнавання» — Claude пропонує правки (meetings/ai_fix.py)
  <pk>/brief/                POST JSON «📝 Скласти підсумок і звірити з агендою» — Claude (meetings/ai_brief.py)
  <pk>/brief/send/           POST JSON «✉️ Надіслати підсумок листом» — чернетка у власній скриньці (meetings/minutes.py)
  <pk>/fix/decide/           POST JSON ✓ / ✕ / ↶ правок розшифровки → свіжа панель і рядки
  <pk>/continue/             GET підготовка продовження («… (продовження)»)
  <pk>/remove/               POST «🗑 Видалити нараду»
  <pk>/projects/             POST JSON «📁 Проєкти наради» (add / remove / main — meetings/parts.py)
  <pk>/part/                 POST JSON «🏷 Звідси — про проєкт …» (set / remove)
  protocols/                 «🧾 Протоколи згоди» — лише адміністратор Minerva, лише метадані
Права (правило 16 CLAUDE.md): зміни — лише POST; item / save / kb / retry / projects / part — ще й has_perm('meetings.change_meeting'),
record / continue / new / quick — services.can_record (право add + записування ввімкнено); remove — власнику завжди (прибрати
свій запис і розшифровку людина може й тоді, коли їй лишили лише перегляд). Кнопок без права сторінка не показує.
Логіка — meetings/services.py, що показати — meetings/admin_pages.py.
"""
import contextvars
import json

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode

from . import admin_pages, consent, knowledge, parts, services
from .models import Meeting, MeetingItem, MeetingSettings
from .services import MeetingError


def _json_body(request) -> dict:
    if (request.content_type or "").startswith("application/json"):
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}
    return {k: request.POST.get(k) for k in request.POST}


def _post_only(request):
    """Не POST → 405 (JSON для fetch, сторінка — для звичайного переходу)."""
    if request.method == "POST":
        return None
    response = JsonResponse({"ok": False, "error": "Лише POST"}, status=405)
    response["Allow"] = "POST"
    return response


def _digits(value):
    value = str(value or "").strip()
    return value if value.isdigit() else None


class PendingFilter(admin.SimpleListFilter):
    title = "Чекають ✓ / ✕"
    parameter_name = "pending"

    def lookups(self, request, model_admin):
        return (("yes", "Є пункти, що чекають ✓ / ✕"), ("no", "Усе перевірено"))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(pending_n__gt=0)
        if self.value() == "no":
            return queryset.filter(pending_n=0)
        return queryset


@admin.register(Meeting)
class MeetingAdmin(admin.ModelAdmin):
    list_display = ("date_col", "title_col", "project_col", "status_col", "pending_col")
    list_display_links = None
    list_filter = ("status", PendingFilter)
    search_fields = ("title",)
    actions = None
    list_per_page = 50
    change_list_template = "admin/meetings/meeting/change_list.html"

    # ── список: лише свої наради (і для суперкористувача) ──
    def get_queryset(self, request):
        return (super().get_queryset(request).filter(owner=request.user).select_related("project")
                .prefetch_related("project_links__project")
                .annotate(pending_n=Count("items", filter=Q(items__status=MeetingItem.PENDING))))

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.owner_id != request.user.pk:
            return False
        return super().has_change_permission(request, obj)

    def changelist_view(self, request, extra_context=None):
        extra = {"title": "🎙 Мої наради", "can_record": services.can_record(request.user),
                 "new_url": reverse("admin:meetings_meeting_new"),
                 "refusal": services.DISABLED_TEXT if not services.enabled()
                 and request.user.has_perm("meetings.add_meeting") else "",
                 "is_admin": services._is_admin(request.user),
                 "protocols_url": reverse("admin:meetings_meeting_protocols")}
        if extra["can_record"]:
            extra["quick"] = admin_pages.quick_context(request.user)
        return super().changelist_view(request, {**(extra_context or {}), **extra})

    def add_view(self, request, form_url="", extra_context=None):
        return redirect(reverse("admin:meetings_meeting_new") + (f"?{request.GET.urlencode()}" if request.GET else ""))

    def change_view(self, request, object_id, form_url="", extra_context=None):
        m = services.get_own(request.user, _digits(object_id))
        return redirect(services.page_path(m))

    @admin.display(description="Коли", ordering="created_at")
    def date_col(self, obj):
        start = admin_pages.local(obj.start)
        return f"{start:%d.%m.%Y %H:%M}" if start else "—"

    @admin.display(description="Нарада", ordering="title")
    def title_col(self, obj):
        return format_html('<a href="{}"><span translate="no">{}</span></a>', services.page_path(obj), obj.title)

    @admin.display(description="Проєкт", ordering="project__code")
    def project_col(self, obj):
        codes = [obj.project.code] if obj.project_id else []
        codes += [link.project.code for link in obj.project_links.all() if link.project_id != obj.project_id]
        return format_html('<span translate="no">{}</span>', ", ".join(codes)) if codes else "—"

    @admin.display(description="Стан", ordering="status")
    def status_col(self, obj):
        return format_html('<span class="mt-chip mt-chip-{}">{}</span>', admin_pages.STATUS_TONE.get(obj.status, "idle"),
                           obj.get_status_display())

    @admin.display(description="Чекають ✓ / ✕", ordering="pending_n")
    def pending_col(self, obj):
        n = getattr(obj, "pending_n", 0) or 0
        return format_html('<b>{}</b>', n) if n else "—"

    # ── адреси ──
    def get_urls(self):
        w = self.admin_site.admin_view
        own = [
            path("new/", w(self.new_view), name="meetings_meeting_new"),
            path("quick/", w(self.quick_view), name="meetings_meeting_quick"),
            path("protocols/", w(self.protocols_view), name="meetings_meeting_protocols"),
            path("<int:pk>/page/", w(self.page_view), name="meetings_meeting_page"),
            path("<int:pk>/record/", w(self.record_view), name="meetings_meeting_record"),
            path("<int:pk>/ragpc/", w(self.ragpc_view), name="meetings_meeting_ragpc"),
            path("<int:pk>/status/", w(self.status_view), name="meetings_meeting_status"),
            path("<int:pk>/item/<int:item_pk>/", w(self.item_view), name="meetings_meeting_item"),
            path("<int:pk>/kb/", w(self.kb_view), name="meetings_meeting_kb"),
            path("<int:pk>/save/", w(self.save_view), name="meetings_meeting_save"),
            path("<int:pk>/retry/", w(self.retry_view), name="meetings_meeting_retry"),
            path("<int:pk>/moments/", w(self.moments_view), name="meetings_meeting_moments"),
            path("<int:pk>/fix/", w(self.fix_view), name="meetings_meeting_fix"),
            path("<int:pk>/brief/", w(self.brief_view), name="meetings_meeting_brief"),
            path("<int:pk>/brief/send/", w(self.brief_send_view), name="meetings_meeting_brief_send"),
            path("<int:pk>/fix/decide/", w(self.fix_decide_view), name="meetings_meeting_fix_decide"),
            path("<int:pk>/continue/", w(self.continue_view), name="meetings_meeting_continue"),
            path("<int:pk>/remove/", w(self.remove_view), name="meetings_meeting_remove"),
            path("<int:pk>/projects/", w(self.projects_view), name="meetings_meeting_projects"),
            path("<int:pk>/part/", w(self.part_view), name="meetings_meeting_part"),
            path("<int:pk>/agenda/", w(self.agenda_view), name="meetings_meeting_agenda"),
            path("<int:pk>/agenda/file/", w(self.agenda_upload_view), name="meetings_meeting_agenda_upload"),
            path("<int:pk>/agenda/file/<int:fid>/", w(self.agenda_file_view), name="meetings_meeting_agenda_file"),
        ]
        return own + super().get_urls()

    def _ctx(self, request, title, **extra):
        return {**self.admin_site.each_context(request), "title": title, "opts": self.model._meta,
                "list_url": reverse("admin:meetings_meeting_changelist"), **extra}

    def _page(self, m, anchor=""):
        return redirect(services.page_path(m) + anchor)

    # ── підготовка ──
    def _prepare(self, request, state, *, error="", status=200, continues=None):
        refusal = services.record_refusal(request.user)
        ctx = self._ctx(request, "🎙 Записати нараду", refusal=refusal, error=error, continues=continues,
                        form_url=reverse("admin:meetings_meeting_new"))
        if not refusal and state is not None:
            ctx.update(admin_pages.prepare_context(request.user, state))
        return TemplateResponse(request, "admin/meetings/meeting/prepare.html", ctx, status=status)

    def new_view(self, request):
        user = request.user
        if services.record_refusal(user):
            return self._prepare(request, None, status=403 if request.method == "POST" else 200)
        if request.method == "POST":
            try:
                m = services.create(user, admin_pages.data_from_post(request.POST))
            except MeetingError as e:
                return self._prepare(request, admin_pages.state_from_post(user, request.POST), error=str(e),
                                     status=400)
            messages.success(request, "🎙 Нараду підготовлено. Коли всі зберуться — «🎙 Відкрити вікно запису»; "
                                      "згоду підтвердите там перед ▶.")
            return self._page(m)
        data = services.prefill(user, project=_digits(request.GET.get("project")),
                                event=_digits(request.GET.get("event")),
                                customer=_digits(request.GET.get("customer")))
        return self._prepare(request, admin_pages.state_from_prefill(data))

    def quick_view(self, request):
        """«⚡ Записати зараз»: GET — сторінка швидкого запису (з вікна запису на RAG-ПК — ?from=bench), POST —
        нарада (services.quick_start) і одразу одноразове посилання → 302 на вікно запису, як record/."""
        from_bench = (request.POST if request.method == "POST" else request.GET).get("from") == "bench"
        back = reverse("admin:meetings_meeting_quick") + ("?from=bench" if from_bench else "")
        if request.method != "POST":
            ctx = self._ctx(request, "⚡ Швидкий запис наради",
                            quick=admin_pages.quick_context(request.user, from_bench=from_bench))
            return TemplateResponse(request, "admin/meetings/meeting/quick.html", ctx)
        try:
            m = services.quick_start(request.user, {"title": request.POST.get("title"),
                                                    "project": _digits(request.POST.get("project")),
                                                    "event": _digits(request.POST.get("event"))})
            ticket = services.issue_ticket(m, request.user)
        except MeetingError as e:
            messages.error(request, f"❌ {e}")
            return redirect(back)
        response = HttpResponseRedirect(services.record_url(ticket))
        response["Referrer-Policy"] = "no-referrer"
        return response

    def continue_view(self, request, pk):
        m = services.get_own(request.user, pk)
        if services.record_refusal(request.user):
            return self._prepare(request, None)
        state = admin_pages.state_from_prefill(services.continue_prefill(request.user, m))
        return self._prepare(request, state, continues=m)

    # ── сторінка наради ──
    def page_view(self, request, pk):
        m = services.get_own(request.user, pk)
        ctx = self._ctx(request, f"🎙 Нарада від {m.day:%d.%m.%Y}", **admin_pages.page_context(request.user, m))
        return TemplateResponse(request, "admin/meetings/meeting/page.html", ctx)

    def status_view(self, request, pk):
        m = services.get_own(request.user, pk)
        return JsonResponse(admin_pages.status_json(m))

    def _change_refused(self, request, m, *, as_json=False):
        """Дії, що змінюють нараду (✓ / ✕, «✏️ Змінити», база знань, «🔄 Спробувати ще раз»), — лише власнику з
        правом змінювати наради (роль або «✏️ Змінити доступ»). «🗑 Видалити нараду» — власнику завжди (приватність:
        прибрати свій запис людина може й без права змінювати)."""
        if admin_pages.can_change(request.user):
            return None
        if as_json:
            return JsonResponse({"ok": False, "error": admin_pages.NO_CHANGE_TEXT}, status=403)
        messages.error(request, f"❌ {admin_pages.NO_CHANGE_TEXT}")
        return self._page(m)

    def record_view(self, request, pk):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        if not services.can_record(request.user):
            messages.error(request, f"❌ {services.record_refusal(request.user) or services.NO_RIGHT_TEXT}")
            return self._page(m)
        try:
            ticket = services.issue_ticket(m, request.user)
        except MeetingError as e:
            messages.error(request, f"❌ {e}")
            return self._page(m)
        response = HttpResponseRedirect(services.record_url(ticket))
        response["Referrer-Policy"] = "no-referrer"
        return response

    def ragpc_view(self, request, pk):
        """«🖥 Відкрити на RAG-ПК»: POST → одноразове посилання → 302 на сторінку цієї наради на RAG-ПК (стан, тека,
        файли, помилка). Лише власник (get_own), без права змінювати — теж: нічого не змінюється."""
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        try:
            ticket = services.issue_view_ticket(request.user, m)
        except MeetingError as e:
            messages.error(request, f"❌ {e}")
            return self._page(m)
        response = HttpResponseRedirect(services.view_url(ticket))
        response["Referrer-Policy"] = "no-referrer"
        return response

    def item_view(self, request, pk, item_pk):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        item = services.item_for(request.user, m, item_pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        action = str(data.get("action") or "")
        try:
            if action == "accept":
                fields = {k: data[k] for k in ("title", "kind", "category", "probability", "impact", "owner", "date",
                                               "side", "project") if data.get(k) not in (None, "")}
                if "assignee" in data:
                    fields["assignee"] = data.get("assignee") or None
                services.accept(request.user, item, str(data.get("target") or ""), fields)
            elif action == "reject":
                services.reject(request.user, item)
            elif action == "restore":
                services.restore(request.user, item)
            else:
                return JsonResponse({"ok": False, "error": "Невідома дія"}, status=400)
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        item = MeetingItem.objects.select_related("highlight", "risk", "step", "event").get(pk=item.pk)
        return JsonResponse({"ok": True, "status": item.status, "html": admin_pages.render_item(request.user, m, item),
                             "pending": m.items.filter(status=MeetingItem.PENDING).count()})

    def agenda_view(self, request, pk):
        """📋 Агенда: POST JSON {action: add {text, parent} | edit {item, text, note, tr_text, tr_note} | status {item,
        status} | move {item, delta} | remove {item} | suggest | take {ref} | take_all | tr_lang {lang} | translate |
        ai_ok {item} | ai_no {item} | ai_all — ✓ / ✕ звірки з розшифровкою (meetings/ai_brief.py)}
        → {ok, html} — свіжий блок агенди (з підказками після suggest / take, поки вони є; translate — 🌐 перекласти
        під пунктами те, чого ще немає, translated — скільки); send {to: [...], extra, lang, ai} → {ok, compose} —
        чернетка листа з агендою у власній скриньці. Лише власник з правом змінювати наради."""
        from . import agenda
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        action = str(data.get("action") or "")
        user, item = request.user, data.get("item")
        suggestions, extra = None, {}
        try:
            if action == "add":
                agenda.add(user, m, data.get("text"), parent=data.get("parent"))
            elif action == "send":
                to = list(data.get("to") or []) if isinstance(data.get("to"), list) else [data.get("to")]
                compose = agenda.send(user, m, to + [data.get("extra") or ""], str(data.get("lang") or ""),
                                      ai=bool(data.get("ai")), attach=bool(data.get("attach", True)))
                return JsonResponse({"ok": True, "compose": compose})
            elif action == "file_remove":
                agenda.remove_file(user, m, data.get("file"))
            elif action == "edit":
                agenda.edit(user, m, item, text=data.get("text"), note=data.get("note"),
                            tr_text=data.get("tr_text"), tr_note=data.get("tr_note"))
            elif action == "tr_lang":
                agenda.set_tr_lang(user, m, data.get("lang"))
            elif action == "translate":
                extra["translated"] = agenda.translate_missing(user, m)
            elif action == "status":
                agenda.set_status(user, m, item, str(data.get("status") or ""))
            elif action == "move":
                agenda.move(user, m, item, data.get("delta"))
            elif action == "remove":
                agenda.remove(user, m, item)
            elif action in ("take", "take_all"):
                agenda.take(user, m, ["*"] if action == "take_all" else [str(data.get("ref") or "")])
                suggestions = agenda.suggest(user, m) if action == "take" else None
            elif action == "suggest":
                suggestions = agenda.suggest(user, m)
            elif action in ("ai_ok", "ai_no", "ai_all"):
                from . import ai_brief
                extra["changed"] = ai_brief.decide(user, m, {"ai_ok": "accept", "ai_no": "dismiss",
                                                             "ai_all": "accept_all"}[action], item)
            else:
                return JsonResponse({"ok": False, "error": "Невідома дія"}, status=400)
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        if suggestions is not None and not suggestions and action == "take":
            suggestions = None                                   # узяли останню підказку — список ховається
        return JsonResponse({"ok": True, "html": admin_pages.render_agenda(user, m, suggestions), **extra})

    def agenda_upload_view(self, request, pk):
        """📎 Файли агенди: POST multipart {file (кілька), item — до пункту, порожньо — до агенди} → {ok, html}."""
        from . import agenda
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        uploads = request.FILES.getlist("file")
        if not uploads:
            return JsonResponse({"ok": False, "error": "Виберіть файл"}, status=400)
        added, errors = 0, []
        for upload in uploads:
            try:
                agenda.add_file(request.user, m, upload, item=request.POST.get("item"))
                added += 1
            except MeetingError as e:
                errors.append(f"{upload.name}: {e}")
        return JsonResponse({"ok": bool(added), "added": added, "error": "; ".join(errors),
                             "html": admin_pages.render_agenda(request.user, m)}, status=200 if added else 400)

    def agenda_file_view(self, request, pk, fid):
        """📎 Файл агенди — лише власнику наради (/media/ теку meetings/ не віддає): картинки й PDF — у браузері,
        інше — завантаженням; nosniff, CSP sandbox."""
        from django.http import FileResponse

        from . import agenda
        m = services.get_own(request.user, pk)
        try:
            f = agenda.file_for(request.user, m, fid)
            handle = f.file.open("rb")
        except (MeetingError, OSError):
            raise Http404("Файл не знайдено") from None
        inline = f.content_type in ("image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf")
        response = FileResponse(handle, as_attachment=not inline, filename=f.name,
                                content_type=f.content_type if inline else "application/octet-stream")
        response["X-Content-Type-Options"] = "nosniff"
        if f.content_type != "application/pdf":
            response["Content-Security-Policy"] = "sandbox"
        return response

    def projects_view(self, request, pk):
        """📁 Проєкти наради: POST JSON {action: add | remove | main, project} → {ok} (сторінка оновлюється)."""
        return self._parts_action(request, pk, lambda user, m, data: {
            "add": lambda: parts.add_project(user, m, data.get("project"), main=bool(data.get("main"))),
            "remove": lambda: parts.remove_project(user, m, data.get("project")),
            "main": lambda: parts.set_main(user, m, data.get("project")),
        })

    def part_view(self, request, pk):
        """🏷 Частини: POST JSON {action: set, second, project ('' — загальне), note} | {action: remove, part}."""
        return self._parts_action(request, pk, lambda user, m, data: {
            "set": lambda: parts.set_part(user, m, data.get("second"), data.get("project"), data.get("note")),
            "remove": lambda: parts.remove_part(user, m, data.get("part")),
        })

    def _parts_action(self, request, pk, actions):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        run = actions(request.user, m, data).get(str(data.get("action") or ""))
        if run is None:
            return JsonResponse({"ok": False, "error": "Невідома дія"}, status=400)
        try:
            with transaction.atomic():
                run()
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        m = Meeting.objects.get(pk=m.pk)
        if m.approved_at and m.has_transcript:      # уже в базі знань — частини одразу у своїх проєктах
            try:
                knowledge.publish(m)
            except MeetingError as e:
                return JsonResponse({"ok": True, "note": str(e)})
        return JsonResponse({"ok": True})

    def kb_view(self, request, pk):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m)
        if refused:
            return refused
        try:
            pks = knowledge.publish(m)
        except MeetingError as e:
            messages.error(request, f"❌ {e}")
        else:
            n = len(pks)
            messages.success(request, f"📚 Розшифровку додано у вашу базу знань: {n} "
                                      f"{admin_pages.plural(n, 'документ', 'документи', 'документів')} (бачите лише "
                                      f"ви).")
        return self._page(m, "#kb")

    def save_view(self, request, pk):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m)
        if refused:
            return refused
        post = request.POST
        data = {"title": post.get("title", ""), "consent_note": post.get("consent_note", "")}
        if post.get("participants_form"):
            data["participants"] = admin_pages.participants_from_post(post)
        for key in ("project", "customer"):
            if key in post:
                data[key] = post.get(key) or None
        if m.status == Meeting.READY:
            for key in ("lang_l", "lang_r", "retention", "consent_lang"):
                if key in post:
                    data[key] = post.get(key)
        try:
            services.edit(request.user, m, data)
        except MeetingError as e:
            messages.error(request, f"❌ {e}")
        else:
            messages.success(request, "✏️ Зміни збережено")
        return self._page(m)

    def moments_view(self, request, pk):
        """POST JSON {model, consent} → «🔄 Знайти ключові моменти ще раз» Claude у Minerva (meetings/ai_moments.py) у
        фоні; хід — status/ (ai_moments)."""
        from . import ai_moments
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        try:
            st = ai_moments.start(m, request.user, str(data.get("model") or ""),
                                  data.get("consent") in (True, "1", "true", "on"))
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, "state": st})

    def fix_view(self, request, pk):
        """POST JSON {model, consent} → «✏️ Виправити помилки розпізнавання»: Claude у фоні пропонує правки
        (meetings/ai_fix.py); хід — status/ (ai_fix)."""
        from . import ai_fix
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        try:
            st = ai_fix.start(m, request.user, str(data.get("model") or ""),
                              data.get("consent") in (True, "1", "true", "on"))
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, "state": st})

    def brief_view(self, request, pk):
        """POST JSON {model, consent, lang} → «📝 Скласти підсумок і звірити з агендою»: Claude у фоні
        (meetings/ai_brief.py); хід — status/ (ai_brief)."""
        from . import ai_brief
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        try:
            st = ai_brief.start(m, request.user, str(data.get("model") or ""),
                                data.get("consent") in (True, "1", "true", "on"), str(data.get("lang") or "uk"))
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, "state": st})

    def brief_send_view(self, request, pk):
        """POST JSON {to: [...], extra, lang, ai, parts: [...]} → {ok, compose} — чернетка листа з підсумком наради
        й агендою з результатами у власній скриньці (meetings/minutes.py); надсилає людина."""
        from . import minutes
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        to = list(data.get("to") or []) if isinstance(data.get("to"), list) else [data.get("to")]
        parts = data.get("parts") if isinstance(data.get("parts"), list) else []
        try:
            compose = minutes.send(request.user, m, to + [data.get("extra") or ""], str(data.get("lang") or ""),
                                   [str(p) for p in parts], ai=bool(data.get("ai")))
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, "compose": compose})

    def fix_decide_view(self, request, pk):
        """POST JSON {action accept | reject | reset, ids: [...] | "all"} → {panel, rows {n: html тексту}, counts}."""
        from . import ai_fix
        from .models import MeetingTranscript
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m, as_json=True)
        if refused:
            return refused
        data = _json_body(request)
        ids = data.get("ids")
        try:
            res = ai_fix.decide(request.user, m, str(data.get("action") or ""),
                                "all" if ids == "all" else (ids if isinstance(ids, list) else []))
        except MeetingError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        tr = MeetingTranscript.objects.filter(meeting=m).first()
        return JsonResponse({"ok": True, "changed": res["changed"], "skipped": res["skipped"],
                             "counts": res["counts"], "panel": admin_pages.fix_panel_html(request.user, m, tr),
                             "rows": {str(n): admin_pages.fix_text_html(seg) for n, seg in res["rows"].items()}})

    def retry_view(self, request, pk):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        refused = self._change_refused(request, m)
        if refused:
            return refused
        try:
            services.retry(request.user, m)
        except MeetingError as e:
            messages.error(request, f"❌ {e}")
        else:
            messages.info(request, services.RETRY_TEXT)
        return self._page(m)

    def remove_view(self, request, pk):
        refused = _post_only(request)
        if refused:
            return refused
        m = services.get_own(request.user, pk)
        # без перевірки права змінювати: видалити свій запис (і розшифровку) власник може завжди — приватність
        out = services.delete_meeting(request.user, m, scrub=request.POST.get("scrub") == "1", request=request)
        text = "🗑 Нараду, розшифровку й документи бази знань видалено."
        if out["accepted"]:
            text += (f" Пунктів, уже доданих у проєкт або календар, лишилось: {out['accepted']}"
                     + (" (без цитат)." if out["scrubbed"] else "."))
        messages.success(request, text)
        return redirect(reverse("admin:meetings_meeting_changelist"))

    # ── «🧾 Протоколи згоди» (адміністратор Minerva; лише метадані) ──
    def protocols_view(self, request):
        user = request.user
        if not services._is_admin(user):
            raise Http404("Сторінку не знайдено")
        if request.method == "POST":
            if request.POST.get("action") == "delete":
                m = Meeting.objects.filter(pk=_digits(request.POST.get("pk")) or 0).first()
                if m is None:
                    raise Http404("Нараду не знайдено")
                n = m.pk
                services.admin_delete(user, m, request=request)
                messages.success(request, f"🗑 Нараду #{n} видалено (у журналі аудиту — лише номер і час згоди).")
            q = request.POST.get("q", "")
            return redirect(reverse("admin:meetings_meeting_protocols") + (f"?{urlencode({'q': q})}" if q else ""))
        q = request.GET.get("q", "")
        rows = [dict(r, lang_label=admin_pages.CONSENT_LANG_LABELS.get(r["consent_lang"], ""))
                for r in services.protocols(user, q)]
        ctx = self._ctx(request, "🧾 Протоколи згоди", rows=rows, q=q, total=len(rows),
                        max_rows=services.PROTOCOLS_MAX)
        return TemplateResponse(request, "admin/meetings/meeting/protocols.html", ctx)


# ── ⚙️ Налаштування нарад ────────────────────────────────────────────────────

_REQUEST = contextvars.ContextVar("meetings_settings_request", default=None)


class MeetingSettingsForm(forms.ModelForm):
    texts_reviewed = forms.BooleanField(
        required=False, label="Тексти згоди перевірив юрист / DSB",
        help_text="Відмітьте, коли тексти для читання вголос і примітку для запрошення перевірили. Minerva запам’ятає, "
                  "хто й коли.")

    class Meta:
        model = MeetingSettings
        exclude = ("bench_seen_at", "bench_info", "cleanup_at", "texts_reviewed_at", "texts_reviewed_by")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["texts_reviewed"].initial = bool(getattr(self.instance, "texts_reviewed_at", None))
        for lang in consent.LANGS:
            name = f"consent_text_{lang}"
            if name in self.fields:
                built_in = "\n---\n".join(x for x in consent._split(consent._read(lang)) if x)
                self.fields[name].widget = forms.Textarea(attrs={
                    "rows": 6, "cols": 90, "translate": "no", "placeholder": built_in})


@admin.register(MeetingSettings)
class MeetingSettingsAdmin(admin.ModelAdmin):
    form = MeetingSettingsForm
    readonly_fields = ("checklist_panel", "reviewed_info", "bench_panel", "keys_panel", "backup_note",
                       "protocols_panel")
    fieldsets = (
        ("🚦 Запуск", {
            "fields": ("checklist_panel", "enabled", "texts_reviewed", "reviewed_info", "privacy_url",
                       "works_council_informed", "protocols_panel"),
            "description": "Поки «Записування нарад увімкнено» вимкнено, кнопок «🎙 Записати нараду» ніде немає. "
                           "Вмикайте після перевірки текстів згоди й посилання на інформацію за ст. 13 DSGVO."}),
        ("🎙 Вікно запису (RAG-ПК)", {"fields": ("bench_url", "ticket_ttl_seconds", "bench_panel")}),
        ("🔑 Ключі для RAG-ПК", {"fields": ("keys_panel",)}),
        ("🗣 Згода — тексти для читання вголос", {
            "fields": ("consent_text_de", "consent_text_en", "consent_text_uk"),
            "description": "Порожньо — вбудований текст (сірим у полі). Спершу питання, яке читають перед ▶, потім "
                           "рядок «---» і фраза, яку кажуть, щойно запис почався. Що прочитали — те й лягає в "
                           "протокол згоди наради."}),
        ("🗄 Зберігання", {"fields": ("default_retention", "transcript_retention_days", "audio_retention_days",
                                     "protocol_retention_days", "inactive_owner_days", "backup_note")}),
        ("🔔 Сповіщення", {"fields": ("notify_email", "notify_telegram"),
                          "description": "Лист і Telegram тому, хто записав: лише дата, код проєкту й скільки пунктів "
                                         "чекають ✓ / ✕ — без назви й тексту наради."}),
    )

    def has_add_permission(self, request):
        return (services._is_admin(request.user) and not MeetingSettings.objects.exists())

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return services._is_admin(request.user)

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise Http404
        return redirect(reverse("admin:meetings_meetingsettings_change", args=[MeetingSettings.load().pk]))

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        token = _REQUEST.set(request)
        try:
            response = super().changeform_view(request, object_id, form_url, extra_context)
            if hasattr(response, "render") and not getattr(response, "is_rendered", True):
                response.render()          # поля «тільки читання» малюються зараз — поки відомо, хто дивиться
            return response
        finally:
            _REQUEST.reset(token)

    def save_model(self, request, obj, form, change):
        reviewed = bool(form.cleaned_data.get("texts_reviewed"))
        if reviewed != bool(obj.texts_reviewed_at):
            services.mark_texts_reviewed(obj, request.user, reviewed)
        super().save_model(request, obj, form, change)

    def get_urls(self):
        own = [path("key/", self.admin_site.admin_view(self.key_view), name="meetings_meetingsettings_key")]
        return own + super().get_urls()

    def key_view(self, request):
        """«🔑 Створити ключ для RAG-ПК (наради)» — лише POST і з правом створювати ключі API → сторінка ключа."""
        from api.models import APIKey
        back = redirect(reverse("admin:meetings_meetingsettings_change", args=[MeetingSettings.load().pk]))
        if request.method != "POST" or not request.user.has_perm("api.add_apikey"):
            messages.error(request, "❌ Немає права створювати ключі API")
            return back
        key = APIKey.objects.create(name=f"RAG-ПК — наради ({timezone.localdate():%d.%m.%Y})",
                                    scopes=["meetings:write"], log_mode=APIKey.LOG_ERRORS)
        messages.success(request, "🔑 Створено ключ для RAG-ПК (наради). Скопіюйте його з цієї сторінки й вставте на "
                                  "RAG-ПК: «RAG — керування» → «🎙 Наради» → «Ключ Minerva (наради)». Старий ключ, "
                                  "якщо він більше не потрібен, вимкніть.")
        return redirect(reverse("admin:api_apikey_change", args=[key.pk]))

    @admin.display(description="Тексти згоди перевірив юрист / DSB", boolean=True)
    def texts_reviewed(self, obj):
        """Для перегляду без права змінювати (у формі — галочка MeetingSettingsForm.texts_reviewed)."""
        return bool(obj and obj.texts_reviewed_at)

    @admin.display(description="Що ще треба до першого запису")
    def checklist_panel(self, obj):
        rows = services.rollout_checklist(obj)
        return format_html('<ul class="mt-check">{}</ul>', format_html_join(
            "", '<li class="{}">{} {}</li>', (("ok" if r["ok"] else "todo", "✅" if r["ok"] else "⬜", r["label"])
                                              for r in rows)))

    @admin.display(description="Хто відмітив перевірку текстів")
    def reviewed_info(self, obj):
        if not obj or not obj.texts_reviewed_at:
            return "ще ніхто"
        who = services.user_name(obj.texts_reviewed_by) if obj.texts_reviewed_by_id else "—"
        return format_html('<span translate="no">{}</span> · {}', who,
                           f"{timezone.localtime(obj.texts_reviewed_at):%d.%m.%Y %H:%M}")

    @admin.display(description="RAG-ПК на зв'язку")
    def bench_panel(self, obj):
        return format_html('{}<div class="help">Стан надсилає сам RAG-ПК (кожні ~2 хв). Перевірити, чи відкривається '
                           'вікно запису з цього ПК: <a href="{}" target="_blank" rel="noopener">🔌 Перевірити вікно '
                           'запису</a>.</div>', admin_pages.bench_text(obj), services.bench_url(obj) + "/#check")

    @admin.display(description="Ключі для RAG-ПК (наради)")
    def keys_panel(self, obj):
        from core.secrets import mask
        keys = services.bench_keys()
        rows = format_html_join("", "<li><a href='{}'>{}</a> · <span translate='no'>{}</span> · {}</li>", (
            (reverse("admin:api_apikey_change", args=[k.pk]), k.name, mask(k.key),
             f"востаннє {timezone.localtime(k.last_used):%d.%m.%Y %H:%M}" if k.last_used else "ще не використовувався")
            for k in keys))
        listing = format_html("<ul style='margin:0;padding-left:18px'>{}</ul>", rows) if keys else format_html(
            '<span class="mt-warn">{}</span>', "ще немає — RAG-ПК не зможе передавати розшифровки")
        request = _REQUEST.get()
        button = ""
        if request is not None and request.user.has_perm("api.add_apikey"):
            button = format_html('<button type="submit" class="button" formaction="{}" formnovalidate>'
                                 '🔑 Створити ключ для RAG-ПК (наради)</button>',
                                 reverse("admin:meetings_meetingsettings_key"))
        return format_html(
            "{}<div style='margin-top:6px'>{}</div><div class='help'>Службовий ключ лише з правом "
            "<code>meetings:write</code>: ним RAG-ПК обмінює посилання на вікно запису й передає розшифровку та "
            "ключові моменти. Повний ключ — на його сторінці; його вставляють на RAG-ПК («RAG — керування» → "
            "«🎙 Наради»). Журнал запитів ключа — лише помилки.</div>", listing, button)

    @admin.display(description="Резервні копії й інші винятки")
    def backup_note(self, obj):
        return ("ℹ️ Строки вище діють у робочій базі. Резервні копії Minerva містять розшифровки, доки копію не "
                "перезаписано (зберігаються останні копії з «Резервного копіювання»); адміністратор сервера технічно "
                "має доступ до бази й копій. На RAG-ПК вектори бази знань можуть лишатися в знімках до їх "
                "перезапису. Вкажіть це в інформації за ст. 13 DSGVO.")

    @admin.display(description="Протоколи згоди")
    def protocols_panel(self, obj):
        return format_html('<a href="{}">🧾 Протоколи згоди</a> <span class="help">— лише метадані (дата, хто '
                           'записав, час і галочки згоди, адреси учасників) для запитів за ст. 15 / 17 DSGVO; '
                           'бачить лише адміністратор Minerva</span>', reverse("admin:meetings_meeting_protocols"))
