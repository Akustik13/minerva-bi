"""jlcpcb/admin_wizard.py — 🧭 «Нове замовлення JLCPCB по кроках» (JLCDraft): список чернеток і сторінка майстра.

Логіка — jlcpcb/services/wizard.py (Gerber, плата, монтаж, ціна, замовлення) і jlcpcb/services/parts.py (компоненти,
заміни, Global Sourcing, кошик). Тут — лише права й відповіді сторінці:
  перегляд — view чернеток; зміни — лише POST з CSRF і change чернетки (`_refused`); «🚀 Замовити в JLCPCB» —
  ще й право додавати замовлення JLCPCB (`can_order`); пошук деталей — view.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html

from .models import JLCConfig, JLCDraft, JLCDraftLine, JLCPartChoice
from .services import assembly_files, pcb_options, wizard

logger = logging.getLogger(__name__)


def can_order(request) -> bool:
    return request.user.has_perm("jlcpcb.add_jlcorder") and request.user.has_perm("jlcpcb.change_jlcdraft")


def _qty(v) -> str:
    try:
        d = Decimal(str(v)).normalize()
    except Exception:  # noqa: BLE001
        return str(v)
    return f"{d:f}".replace(".", ",")


BUILD_HOURS = ((24, "24 год (терміново)"), (48, "48 год"), (72, "72 год"), (96, "96 год"), (120, "5 днів"),
               (168, "7 днів"))


def _mouser_ready() -> bool:
    try:
        from suppliers.models import MouserSettings
        return bool(MouserSettings.get().search_key)
    except Exception:  # noqa: BLE001 — розділ постачальників недоступний
        return False


def _bom_headers(d: JLCDraft) -> list:
    """Колонки збереженого BOM → [{i, name, field}] — для «Які колонки що означають» (файл читається локально)."""
    if not d.bom_file:
        return []
    try:
        with d.bom_file.open("rb") as f:
            headers, _rows, guessed = assembly_files.read_bom(f.read(), d.bom_name)
    except Exception:  # noqa: BLE001 — файл зник або не читається: просто без вибору колонок
        return []
    chosen = {int(k): v for k, v in (d.bom_columns or {}).items() if str(k).isdigit()} or guessed
    return [{"i": i, "name": h, "field": chosen.get(i, "")} for i, h in enumerate(headers)]


def _ai_ready() -> bool:
    """🧠 AI для замін у майстрі — той самий ключ, що «🔁 Знайти заміну» в оцінці BOM."""
    from suppliers.services import mouser_alt
    return mouser_alt.ai_ready()


@admin.register(JLCDraft)
class JLCDraftAdmin(admin.ModelAdmin):
    change_list_template = "admin/jlcpcb/jlcdraft/change_list.html"
    list_display = ("name_col", "step_col", "board_col", "assembly_col", "status_col", "order_col", "owner",
                    "updated_at")
    list_filter = ("status", "assembly")
    search_fields = ("name", "gerber_name", "bom_name", "order__jlc_order_number")
    ordering = ("-updated_at",)

    # ── список ──
    @admin.display(description="Назва", ordering="name")
    def name_col(self, obj):
        url = reverse("admin:jlcpcb_jlcdraft_change", args=[obj.pk])
        return format_html('<a href="{}"><b>{}</b></a><br><span style="font-size:11px;opacity:.7">{}</span>',
                           url, str(obj), obj.gerber_name)

    @admin.display(description="Крок", ordering="step")
    def step_col(self, obj):
        return obj.get_step_display()

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, {**(extra_context or {}), "title": "🧭 Замовлення JLCPCB по кроках"})

    @admin.display(description="Плата")
    def board_col(self, obj):
        if not (obj.file_key or obj.gerber_name):
            return "—"
        return format_html('<div style="min-width:220px;font-size:12px">{}</div>', pcb_options.describe(obj.pcb_param or {}))

    @admin.display(description="Монтаж", ordering="assembly")
    def assembly_col(self, obj):
        if not obj.assembly:
            return "—"
        return f"🔧 {obj.assembly_qty or '?'} шт · {obj.lines.count()} поз."

    @admin.display(description="Стан", ordering="status")
    def status_col(self, obj):
        return {"draft": "📝 Чернетка", "ordered": "🚀 Замовлено", "cancelled": "✕ Скасовано"}.get(obj.status,
                                                                                              obj.status)

    @admin.display(description="Замовлення JLCPCB")
    def order_col(self, obj):
        if not obj.order_id:
            return "—"
        return format_html('<a href="{}">{}</a>', reverse("admin:jlcpcb_jlcorder_change", args=[obj.order_id]),
                           obj.order.jlc_order_number or obj.order.jlc_order_id)

    # ── адреси ──
    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path("<int:pk>/act/", view(self.act_view), name="jlcpcb_jlcdraft_act"),
            path("<int:pk>/parts/search/", view(self.part_search_view), name="jlcpcb_jlcdraft_part_search"),
            path("<int:pk>/parts/advise/", view(self.part_advise_view), name="jlcpcb_jlcdraft_part_advise"),
            path("<int:pk>/job/<str:job_id>/", view(self.job_view), name="jlcpcb_jlcdraft_job"),
            path("<int:pk>/package/", view(self.package_view), name="jlcpcb_jlcdraft_package"),
        ] + super().get_urls()

    def add_view(self, request, form_url="", extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied
        if request.method != "POST":
            return TemplateResponse(request, "admin/jlcpcb/jlcdraft/new.html", {
                **self.admin_site.each_context(request), "title": "🧭 Нове замовлення JLCPCB по кроках",
                "opts": self.model._meta, "list_url": reverse("admin:jlcpcb_jlcdraft_changelist")})
        d = wizard.new(request.user, name=(request.POST.get("name") or "").strip())
        url = reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk])
        upload = request.FILES.get("gerber")
        if upload:
            try:
                wizard.set_gerber(d, upload)
                messages.success(request, "✓ Gerber у JLCPCB — перевірте параметри плати.")
            except wizard.WizardError as e:
                messages.error(request, str(e))
        return redirect(url)

    def _draft(self, request, pk) -> JLCDraft:
        d = self.get_queryset(request).filter(pk=pk).first()
        if d is None or not self.has_view_permission(request, d):
            raise Http404
        return d

    def change_view(self, request, object_id, form_url="", extra_context=None):
        d = self._draft(request, object_id)
        return TemplateResponse(request, "admin/jlcpcb/jlcdraft/wizard.html", self.context(request, d))

    def context(self, request, d: JLCDraft) -> dict:
        from .services import parts
        cfg = JLCConfig.get()
        lines = list(d.lines.all())
        p, _ = pcb_options.parse(d.pcb_param or {})
        groups = []
        for gid, gname in pcb_options.GROUPS:
            opts = []
            for o in pcb_options.OPTIONS:
                if o["group"] != gid or o.get("form_only") or o.get("ui_only"):
                    continue
                value = p.get(o["key"], o["default"])
                opts.append({**o, "value": _qty(value) if o.get("kind") == "number" else value,
                             "kind": o.get("kind", "pills"), "changed": value != o["default"],
                             "choices": [{"v": v, "label": label, "on": v == value}
                                         for v, label in o.get("choices") or ()]})
            groups.append({"id": gid, "name": gname, "options": opts, "open": any(o["changed"] for o in opts)})
        steps = []
        order = [s[0] for s in JLCDraft.STEPS]
        cur = order.index(d.step) if d.step in order else 0
        for i, (key, name) in enumerate(JLCDraft.STEPS):
            skip = key in ("parts", "cart") and not d.assembly
            steps.append({"key": key, "name": name, "done": i < cur and not skip, "current": i == cur,
                          "skip": skip})
        my_parts = parts.my_parts_safe() if d.assembly and lines else {}
        summary = parts.summary(d, my_parts) if d.assembly and lines else {}
        cmp = {}
        if d.assembly and lines:
            from .services import compare
            try:
                cmp = compare.compare(d, my_parts)
            except Exception:  # noqa: BLE001 — порівняння лише підказка, сторінка має відкритися
                logger.exception("JLC draft %s: compare", d.pk)
        address = d.address or wizard.default_address()
        return {
            **self.admin_site.each_context(request), "title": f"🧭 {d}", "opts": self.model._meta, "d": d,
            "steps": steps, "groups": groups, "pcb_text": pcb_options.describe(p),
            "lines": summary.get("rows") or [parts.line_view(ln) for ln in lines], "summary": summary,
            "lib_hints": parts.lib_hints(),
            "buy": parts.purchase(d) if d.assembly and lines else {}, "sources": JLCDraftLine.SOURCES,
            "balance": wizard.balance() if d.step in ("price", "order") and not d.assembly else None,
            "address_fields": [{"key": k, "label": wizard.ADDRESS_LABELS[k], "required": k in wizard.ADDRESS_REQUIRED,
                                "value": address.get(k) or ""} for k in wizard.ADDRESS_FIELDS],
            "site_quote_url": wizard.SITE_QUOTE_URL, "site_search": cfg.parts_site_search,
            "ai_ready": _ai_ready(),
            "package_url": reverse("admin:jlcpcb_jlcdraft_package", args=[d.pk]),
            "can_mouser": request.user.has_perm("suppliers.add_bomestimate"),
            "cmp": cmp, "mouser_ready": _mouser_ready(),
            "check": d.cpl_check or {}, "fields": list(assembly_files.FIELD_LABELS.items()),
            "bom_headers": _bom_headers(d), "quote": wizard.quote_view(d) if d.quote else {},
            "sides": JLCDraft.SIDES, "builds": BUILD_HOURS, "line_count": len(lines),
            "can_change": self.has_change_permission(request, d) and d.status == JLCDraft.DRAFT,
            "can_order": can_order(request) and d.status == JLCDraft.DRAFT,
            "has_keys": bool(cfg.app_id and cfg.access_key and cfg.secret_key),
            "act_url": reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]),
            "search_url": reverse("admin:jlcpcb_jlcdraft_part_search", args=[d.pk]),
            "list_url": reverse("admin:jlcpcb_jlcdraft_changelist"),
            "settings_url": reverse("admin:jlcpcb_jlcconfig_changelist"),
            "job": request.GET.get("job") or "", "pay_url": wizard.PAY_URL,
            "ui": json.dumps({"act": reverse("admin:jlcpcb_jlcdraft_act", args=[d.pk]),
                              "search": reverse("admin:jlcpcb_jlcdraft_part_search", args=[d.pk]),
                              "advise": reverse("admin:jlcpcb_jlcdraft_part_advise", args=[d.pk]),
                              "lib_hints": parts.lib_hints(),
                              "job": reverse("admin:jlcpcb_jlcdraft_job", args=[d.pk, "_ID_"])},
                             ensure_ascii=False),
        }

    # ── дії ──
    def _refused(self, request, d):
        if request.method != "POST":
            return JsonResponse({"ok": False, "error": "Лише POST."}, status=405, headers={"Allow": "POST"})
        if not self.has_change_permission(request, d):
            return JsonResponse({"ok": False, "error": "Немає права змінювати чернетки JLCPCB."}, status=403)
        if d.status != JLCDraft.DRAFT:
            return JsonResponse({"ok": False, "error": "Це замовлення вже створено — чернетку не змінити."},
                                status=409)
        return None

    def act_view(self, request, pk):
        d = self._draft(request, pk)
        refused = self._refused(request, d)
        if refused:
            if request.headers.get("Accept", "").startswith("application/json"):
                return refused
            messages.error(request, json.loads(refused.content)["error"])
            return redirect(reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk]))
        action = request.POST.get("action") or ""
        handler = getattr(self, f"_act_{action}", None)
        if handler is None:
            return JsonResponse({"ok": False, "error": "Невідома дія."}, status=400)
        try:
            out = handler(request, d)
        except wizard.WizardError as e:
            out = {"ok": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001 — помилка API / мережі: показати, не 500
            logger.exception("JLC draft %s: %s", d.pk, action)
            out = {"ok": False, "error": f"Помилка: {type(e).__name__}: {e}"[:400]}
        if request.headers.get("Accept", "").startswith("application/json"):
            return JsonResponse(out, status=200 if out.get("ok", True) else 400)
        if out.get("error"):
            messages.error(request, out["error"])
        elif out.get("message"):
            messages.success(request, out["message"])
        if out.get("url") and out.get("ok", True):
            return redirect(out["url"])
        url = reverse("admin:jlcpcb_jlcdraft_change", args=[d.pk])
        if out.get("job"):
            url += f"?job={out['job']}"
        return redirect(url + (f"#{out['anchor']}" if out.get("anchor") else ""))

    def _act_rename(self, request, d):
        d.name = (request.POST.get("name") or "").strip()[:200]
        d.save(update_fields=["name", "updated_at"])
        return {"ok": True, "message": "✓ Назву змінено."}

    def _act_gerber(self, request, d):
        upload = request.FILES.get("gerber")
        if not upload:
            raise wizard.WizardError("Виберіть файл Gerber (.zip / .rar).")
        res = wizard.set_gerber(d, upload)
        found = res["found"]
        text = ", ".join(f"{pcb_options.BY_KEY[k]['label'].lower()} {v:g}" if isinstance(v, (int, float))
                         else f"{k} {v}" for k, v in found.items())
        return {"ok": True, "anchor": "s-pcb",
                "message": "✓ Gerber у JLCPCB" + (f" — з файлу: {text}." if text else
                                                   " — параметри плати впишіть самі.")}

    def _act_pcb(self, request, d):
        values = {o["key"]: request.POST.get(o["key"]) for o in pcb_options.OPTIONS}
        errors = wizard.set_pcb(d, values)
        if errors:
            return {"ok": False, "error": " ".join(errors)}
        return {"ok": True, "message": "✓ Параметри плати збережено.", "anchor": "s-assembly"}

    def _act_assembly(self, request, d):
        on = request.POST.get("assembly") == "1"
        wizard.set_assembly_options(d, on, qty=request.POST.get("assembly_qty"),
                                    side=request.POST.get("assembly_side"))
        if not on:
            d.step = "price"
            d.save(update_fields=["step", "updated_at"])
            return {"ok": True, "message": "✓ Без монтажу — далі ціна й доставка.", "anchor": "s-price"}
        msgs = []
        if request.FILES.get("bom"):
            res = wizard.read_bom(d, request.FILES["bom"])
            msgs.append(f"BOM: {res['lines']} позицій")
        if request.FILES.get("cpl"):
            res = wizard.read_cpl(d, request.FILES["cpl"])
            msgs.append(f"координат: {res['placements']}")
        if d.lines.exists() and d.placements and d.step in ("gerber", "pcb", "assembly"):
            d.step = "parts"
            d.save(update_fields=["step", "updated_at"])
        return {"ok": True, "message": "✓ Монтаж: " + (", ".join(msgs) if msgs else "збережено") + ".",
                "anchor": "s-assembly"}

    def _act_bom_columns(self, request, d):
        mapping = {}
        for k, v in request.POST.items():
            if k.startswith("col_") and k[4:].isdigit() and v in assembly_files.FIELDS \
                    and v not in mapping.values():
                mapping[int(k[4:])] = v
        res = wizard.read_bom(d, mapping=mapping)
        return {"ok": True, "message": f"✓ BOM прочитано заново: {res['lines']} позицій.", "anchor": "s-assembly"}

    def _act_goto(self, request, d):
        step = request.POST.get("step") or ""
        if step not in dict(JLCDraft.STEPS):
            raise wizard.WizardError("Немає такого кроку.")
        d.step = step
        d.save(update_fields=["step", "updated_at"])
        return {"ok": True, "anchor": f"s-{step}"}

    # компоненти й закупівля — jlcpcb/services/parts.py
    def _act_match(self, request, d):
        from .services import parts
        job = parts.start_match(d, request.user)
        return {"ok": True, "job": job, "anchor": "s-parts", "message": "⏳ Шукаю деталі в JLCPCB…"}

    def _act_alt(self, request, d):
        from .services import parts
        line = self._line(d, request.POST.get("line"))
        from suppliers.services import mouser_alt
        job = parts.start_alternatives(d, request.user, line=line,
                                       external=request.POST.get("external") == "1",
                                       ai=request.POST.get("ai") == "1" and mouser_alt.ai_ready())
        return {"ok": True, "job": job, "anchor": f"ln-{line.pk}" if line else "s-parts",
                "message": "⏳ Шукаю заміни…"}

    def _act_choose(self, request, d):
        from .services import parts
        line = self._line(d, request.POST.get("line"))
        if line is None:
            raise wizard.WizardError("Немає такої позиції.")
        try:
            parts.choose(line, request.POST.get("code") or "", request.user,
                         remember=request.POST.get("remember", "1") == "1")
        except parts.PartsError as e:
            raise wizard.WizardError(str(e)) from e
        return {"ok": True, "anchor": f"ln-{line.pk}", "message": f"✋ {line.refs[:40]}: вибрано."}

    def _act_choose_ext(self, request, d):
        from .services import parts
        line = self._line(d, request.POST.get("line"))
        if line is None:
            raise wizard.WizardError("Немає такої позиції.")
        try:
            snap = parts.choose_external(line, request.POST.get("code") or "")
        except parts.PartsError as e:
            raise wizard.WizardError(str(e)) from e
        return {"ok": True, "anchor": f"ln-{line.pk}",
                "message": f"🛒 {line.refs[:40]}: Mouser {snap.get('mouser_pn')} — «📦 Свої», купуємо самі."}

    def _act_source(self, request, d):
        from .services import parts
        line = self._line(d, request.POST.get("line"))
        if line is None:
            raise wizard.WizardError("Немає такої позиції.")
        parts.set_source(line, request.POST.get("source") or "")
        return {"ok": True, "anchor": f"ln-{line.pk}"}

    def _act_purchase(self, request, d):
        d.step = "price" if d.step in ("parts", "cart") else d.step
        d.save(update_fields=["step", "updated_at"])
        return {"ok": True, "anchor": "s-price"}

    def _act_mouser(self, request, d):
        from .services import parts
        if not request.user.has_perm("suppliers.add_bomestimate"):
            raise wizard.WizardError("Немає права створювати оцінки BOM (Mouser).")
        try:
            est = parts.to_mouser(d, request.user)
        except parts.PartsError as e:
            raise wizard.WizardError(str(e)) from e
        url = reverse("admin:suppliers_bomestimate_work", args=[est.pk])
        return {"ok": True, "anchor": "s-cart", "url": url,
                "message": f"✓ Оцінка BOM Mouser «{est.name}» — {est.lines.count()} поз. Ціни й кошик — там."}

    def _act_compare(self, request, d):
        from .services import compare
        if not d.assembly or not d.lines.exists():
            raise wizard.WizardError("Спершу BOM (крок «3. Монтаж»).")
        try:
            job = compare.start(d, request.user)
        except compare.CompareError as e:
            raise wizard.WizardError(str(e)) from e
        return {"ok": True, "job": job, "anchor": "s-compare", "message": "⏳ Порівнюю з Mouser…"}

    def _act_mix(self, request, d):
        from .services import compare
        res = compare.apply_mix(d)
        if not res["own"] and not res["jlc"]:
            return {"ok": True, "anchor": "s-compare", "message": "Нічого змінювати — «Звідки» вже як найвигідніше."}
        msg = f"✓ «Звідки» змінено: на Mouser (📦 свої) — {res['own']}, на склад JLCPCB — {res['jlc']}."
        if res["own"]:
            msg += " Кошик Mouser — у кроці «5. Закупівля компонентів» («→ Оцінка BOM Mouser»)."
        if res["kept"]:
            msg += f" Не змінено {res['kept']} поз. — схожа деталь або ніде не вистачає, вирішіть самі."
        return {"ok": True, "anchor": "s-compare", "message": msg}

    def _act_link(self, request, d):
        if not can_order(request):
            return {"ok": False, "error": "Немає права додавати замовлення JLCPCB."}
        res = wizard.link_order(d, request.POST.get("batch") or "")
        return {"ok": True, "anchor": "s-order", "message": res["message"]}

    def _act_shipping(self, request, d):
        method = (request.POST.get("shipping_method") or "").strip()[:100]
        if method and method not in [s["method"] for s in (d.quote or {}).get("ships") or []]:
            raise wizard.WizardError("Такої доставки немає в ціні JLCPCB — порахуйте ціну ще раз.")
        d.shipping_method = method
        if d.step == "price":
            d.step = "order"
        d.save(update_fields=["shipping_method", "step", "updated_at"])
        return {"ok": True, "anchor": "s-order"}

    def _act_quote(self, request, d):
        res = wizard.quote(d, country=request.POST.get("country"), post_code=request.POST.get("post_code"),
                           achieve_date=request.POST.get("achieve_date"))
        return {"ok": True, "anchor": "s-price", "message": res.get("message", "✓ Ціну пораховано.")}

    def _act_order(self, request, d):
        if not can_order(request):
            return {"ok": False, "error": "Немає права створювати замовлення JLCPCB."}
        address = {k: (request.POST.get(f"addr_{k}") or "").strip() for k in wizard.ADDRESS_FIELDS}
        res = wizard.place_order(d, request.user, address=address,
                                 shipping_method=request.POST.get("shipping_method") or "",
                                 confirm=request.POST.get("confirm") == "1")
        return {"ok": True, "anchor": "s-order", "message": res["message"]}

    def _line(self, d, value):
        try:
            return d.lines.filter(pk=int(value)).first()
        except (TypeError, ValueError):
            return None

    # ── пошук деталей (лише читання) ──
    def part_search_view(self, request, pk):
        from .services import parts
        d = self._draft(request, pk)
        q = (request.GET.get("q") or "").strip()
        line = self._line(d, request.GET.get("line"))
        where = request.GET.get("where") or ""
        try:
            if where == "mouser":
                if line is None:
                    raise parts.PartsError("Немає такої позиції.")
                res = parts.search_mouser(q, line)
            else:
                res = parts.search(q, line=line, presale=request.GET.get("presale") or "", where=where)
        except parts.PartsError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, **res})

    def part_advise_view(self, request, pk):
        """🧠 Порада AI щодо заміни (POST, право змінювати чернетку — запит AI коштує грошей). Нічого не змінює."""
        from .services import parts
        d = self._draft(request, pk)
        refused = self._refused(request, d)
        if refused:
            return refused
        line = self._line(d, request.POST.get("line"))
        if line is None:
            return JsonResponse({"ok": False, "error": "Немає такої позиції."}, status=400)
        if not _ai_ready():
            return JsonResponse({"ok": False, "error": "Немає ключа AI — «⚙️ Налаштування AI»."}, status=400)
        codes = [c for c in (request.POST.get("codes") or "").split(",") if c.strip()]
        try:
            res = parts.advise(line, request.POST.get("where") or "", codes, user=request.user)
        except parts.PartsError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        return JsonResponse({"ok": True, **res})

    def package_view(self, request, pk):
        from django.http import HttpResponse
        d = self._draft(request, pk)
        if not d.gerber_file and not d.lines.exists():
            raise Http404
        name, data = wizard.site_package(d)
        resp = HttpResponse(data, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="{name}"'
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    def job_view(self, request, pk, job_id):
        from suppliers.services import jobs
        self._draft(request, pk)
        st = jobs.state(job_id, request.user)
        if st is None:
            return JsonResponse({"ok": False, "error": "Завдання не знайдено."}, status=404)
        return JsonResponse({"ok": True, **st})
