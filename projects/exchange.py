"""🔄 Обмін планом проєкту з іншими програмами й агентом (MCP — agent/tools_projects_manage.py, REST — api/projects.py):
експорт діаграми й плану файлом без браузера, план у JSON, імпорт плану з JSON чи Excel.

  plan_json(project)                — план у форматі обміну FORMAT: фази й кроки (план і прогноз, хто, стан, після
                                      яких кроків — номери 1…N у порядку списку, відступ, примітки); той самий формат
                                      приймає імпорт — план одного проєкту можна перенести в інший;
  parse_json(data) / parse_xlsx(b)  — JSON обміну чи Excel «📤 Експорт → Excel» (ті самі колонки, мова — будь-яка з
                                      export.LANGS) → фази для `apply_import`; помилка — ImportError_ з поясненням;
  parse_file(name, data)            — за розширенням (.json / .xlsx);
  apply_import(project, phases, start, user) — лише в порожній план: фази, кроки з датами й станом, залежності;
                                      кроки без дат — від start за тривалістю й залежностями (plan._fix_dates);
  export_file(project, what, lang, fmt) — (назва, байти, тип): plan pdf (картинка diagram — gantt_png + таблиця),
                                      png, xlsx (export.xlsx), json; шкала й сторони — лише зі сторінки (браузер);
  send_draft(user, project, lang, formats) — чернетка листа з файлами у власній скриньці (export.mail).
"""
import io
import json
from datetime import date, datetime, timedelta

from django.db import transaction
from django.utils import timezone

from .models import ProjectPhase, ProjectStep, StepDependency

FORMAT = "minerva-project-plan"
VERSION = 1
FORMATS = ("pdf", "png", "xlsx", "json")
PHASES_MAX, STEPS_MAX = 30, 300
DAYS_MAX = 999
TITLE_MAX, GATE_MAX, NOTES_MAX = 200, 200, 4000
SIDES = dict(ProjectStep.SIDE_CHOICES)
STATUSES = dict(ProjectStep.STATUS_CHOICES)


class ImportError_(ValueError):
    pass


def _iso(d):
    return d.isoformat() if d else None


# ── експорт плану в JSON ─────────────────────────────────────────────────────

def plan_json(project) -> dict:
    from . import overview
    overview.collect(project)                                    # свіжий прогноз (f_start / f_end, eff_status)
    phases = list(project.phases.order_by("order", "pk"))
    steps = list(ProjectStep.objects.filter(project=project).select_related("assignee", "party")
                 .order_by("order", "pk"))
    out, by_phase = [], {}
    for s in steps:
        by_phase.setdefault(s.phase_id, []).append(s)
    listed = [s for ph in phases for s in by_phase.get(ph.pk, [])] + by_phase.get(None, [])
    number = {s.pk: i for i, s in enumerate(listed, 1)}            # номери — у порядку списку фаз
    deps = {}
    for d in StepDependency.objects.filter(successor__project=project).select_related("predecessor__project"):
        deps.setdefault(d.successor_id, []).append(d)

    def step_row(s):
        own = [d for d in deps.get(s.pk, []) if d.predecessor_id in number]
        other = [d for d in deps.get(s.pk, []) if d.predecessor_id not in number]
        row = {"n": number[s.pk], "title": s.title, "kind": "milestone" if s.kind == ProjectStep.MILESTONE else "task",
               "side": s.side, "days": s.duration_days, "start": _iso(s.start), "end": _iso(s.end),
               "forecast_start": _iso(s.f_start), "forecast_end": _iso(s.f_end), "status": s.eff_status or s.status,
               "trigger": s.trigger, "after": [number[d.predecessor_id] for d in own],
               "lag": own[0].lag_days if own else 0, "notes": s.notes}
        if s.assignee_id:
            row["assignee"] = s.assignee.get_username()
        if s.party_id:
            row["party"] = s.party.name
        if other:
            row["after_other_projects"] = [f"{d.predecessor.project.code}: {d.predecessor.title}" for d in other]
        return row
    for ph in phases:
        out.append({"name": ph.name, "icon": ph.icon, "gate": ph.gate,
                    "steps": [step_row(s) for s in by_phase.get(ph.pk, [])]})
    if by_phase.get(None):
        out.append({"name": "", "icon": "", "gate": "", "steps": [step_row(s) for s in by_phase[None]]})
    return {"format": FORMAT, "version": VERSION, "exported_at": timezone.now().isoformat(),
            "project": {"code": project.code, "name": project.name, "start_date": _iso(project.start_date),
                        "due_date": _iso(project.due_date)},
            "phases": out}


# ── імпорт ───────────────────────────────────────────────────────────────────

def _day(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ImportError_(f"дата «{value}» — пишіть РРРР-ММ-ДД або ДД.ММ.РРРР")


def _words(kind) -> dict:
    """Слова сторін і станів усіма мовами експорту → код (для Excel і довільного JSON)."""
    from .export import L
    out = {}
    for lang in L.values():
        for code, word in lang[f"{kind}_map"].items():
            out[word.lower()] = code
    for code, label in (SIDES if kind == "side" else STATUSES).items():
        out[code] = code
        out[" ".join(label.lower().replace("○", "").replace("●", "").replace("⏳", "").replace("✓", "")
                     .replace("—", "").split())] = code
    return out


def _clean_step(st, n) -> dict:
    if not isinstance(st, dict):
        raise ImportError_(f"крок {n}: очікую об'єкт {{title, …}}")
    title = " ".join(str(st.get("title") or "").split())[:TITLE_MAX]
    if title.startswith("◆"):
        title, milestone = title.lstrip("◆ ").strip(), True
    else:
        milestone = str(st.get("kind") or "").lower() in ("milestone", "віха", "meilenstein", "◆")
    if not title:
        raise ImportError_(f"крок {n}: немає назви")
    sides, statuses = _words("side"), _words("status")
    side = sides.get(str(st.get("side") or "we").strip().lower(), "we")
    status = statuses.get(str(st.get("status") or "todo").strip().lower(), "todo")
    try:
        days = max(min(int(st.get("days") or (0 if milestone else 1)), DAYS_MAX), 0 if milestone else 1)
    except (TypeError, ValueError):
        raise ImportError_(f"крок {n} «{title}»: days — ціле число днів") from None
    start, end = _day(st.get("start")), _day(st.get("end"))
    if milestone:
        start = end = end or start
    if start and end and end < start:
        raise ImportError_(f"крок {n} «{title}»: кінець раніше за початок")
    if start and end and not milestone:
        days = (end - start).days + 1
    after = st.get("after")
    if after not in (None, "parallel") and not isinstance(after, list):
        after = [after]
    if isinstance(after, list):
        try:
            after = [int(x) for x in after]
        except (TypeError, ValueError):
            raise ImportError_(f"крок {n} «{title}»: after — номери кроків 1…N") from None
        bad = [x for x in after if not 1 <= x < n]
        if bad:
            raise ImportError_(f"крок {n} «{title}»: after — лише номери попередніх кроків (1…{n - 1})")
    from .schedule import TRIGGER_TYPES
    try:
        lag = max(min(int(st.get("lag") or 0), 365), -365)
    except (TypeError, ValueError):
        lag = 0
    return {"title": title, "kind": "milestone" if milestone else "task", "side": side, "days": days,
            "start": start, "end": end, "status": status,
            "trigger": st.get("trigger") if st.get("trigger") in TRIGGER_TYPES else "",
            "after": after, "lag": lag, "notes": str(st.get("notes") or "")[:NOTES_MAX],
            "assignee": str(st.get("assignee") or "").strip()[:150]}


def parse_json(data) -> list:
    if isinstance(data, (bytes, str)):
        try:
            data = json.loads(data)
        except ValueError:
            raise ImportError_("файл не є JSON") from None
    phases = data.get("phases") if isinstance(data, dict) else data
    if not isinstance(phases, list) or not phases:
        raise ImportError_("немає фаз: очікую {\"phases\": [{\"name\", \"steps\": [{\"title\", …}]}]}")
    if len(phases) > PHASES_MAX:
        raise ImportError_(f"фаз — щонайбільше {PHASES_MAX}")
    out, n = [], 0
    for ph in phases:
        if not isinstance(ph, dict):
            raise ImportError_("фаза — об'єкт {name, gate, steps}")
        steps = []
        for st in ph.get("steps") or []:
            n += 1
            if n > STEPS_MAX:
                raise ImportError_(f"кроків — щонайбільше {STEPS_MAX}")
            steps.append(_clean_step(st, n))
        out.append({"name": " ".join(str(ph.get("name") or "").split())[:120],
                    "icon": str(ph.get("icon") or "").strip()[:8],
                    "gate": " ".join(str(ph.get("gate") or "").split())[:GATE_MAX], "steps": steps})
    if not n:
        raise ImportError_("у плані немає жодного кроку")
    return out


def parse_xlsx(data: bytes) -> list:
    """Excel «📤 Експорт → Excel» (export.xlsx): рядок заголовків — Фаза | Крок | Хто | Початок | Кінець | Днів | Стан
    будь-якою мовою експорту; рядок лише з фазою — нова фаза; «◆ » перед назвою — віха."""
    from openpyxl import load_workbook

    from .export import L
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 — не xlsx / пошкоджений
        raise ImportError_("файл не є таблицею Excel (.xlsx)") from None
    ws = wb.worksheets[0]
    keys = ("phase", "step", "who", "start", "end", "days", "status")
    labels = {lang[k].lower(): k for lang in L.values() for k in keys}
    cols, phases, phase, n = None, [], None, 0
    for row in ws.iter_rows(values_only=True):
        cells = ["" if v is None else v for v in row]
        if cols is None:
            found = {labels[str(v).strip().lower()]: i for i, v in enumerate(cells)
                     if isinstance(v, str) and v.strip().lower() in labels}
            if "step" in found and "phase" in found:
                cols = found
            continue

        def get(k):
            i = cols.get(k)
            return cells[i] if i is not None and i < len(cells) else ""
        ph_name, title = str(get("phase") or "").strip(), str(get("step") or "").strip()
        if ph_name and not title:
            phase = {"name": ph_name[:120], "icon": "", "gate": "", "steps": []}
            phases.append(phase)
            continue
        if not title:
            continue
        if phase is None:
            phase = {"name": "", "icon": "", "gate": "", "steps": []}
            phases.append(phase)
        n += 1
        if n > STEPS_MAX:
            raise ImportError_(f"кроків — щонайбільше {STEPS_MAX}")
        who = str(get("who") or "").strip()
        side = _words("side").get(who.lower(), "we")
        step = _clean_step({"title": title, "side": side, "start": get("start"), "end": get("end"),
                            "days": get("days") or None, "status": get("status"), "after": []}, n)
        if who and who.lower() not in _words("side"):
            step["notes"] = f"Хто: {who}"
        phase["steps"].append(step)
    if cols is None:
        raise ImportError_("не знайшов рядка заголовків (Фаза | Крок | Хто | Початок | Кінець | Днів | Стан)")
    if not n:
        raise ImportError_("у таблиці немає жодного кроку")
    return phases


def parse_file(name, data) -> list:
    low = str(name or "").lower()
    if low.endswith(".json"):
        return parse_json(data)
    if low.endswith((".xlsx", ".xlsm")):
        return parse_xlsx(data)
    raise ImportError_("імпорт плану — файл .json (формат обміну Minerva) або .xlsx (експорт плану в Excel)")


def summary(phases) -> str:
    steps = [s for ph in phases for s in ph["steps"]]
    miles = sum(1 for s in steps if s["kind"] == "milestone")
    return (f"фаз {len([p for p in phases if p['name']])}, кроків {len(steps)}" + (f" (віх {miles})" if miles else "")
            + (" · " + "; ".join(f"{p['name'] or 'без фази'}: " + ", ".join(s["title"] for s in p["steps"][:4])
                                 + (" …" if len(p["steps"]) > 4 else "") for p in phases[:6]) if phases else ""))


@transaction.atomic
def apply_import(project, phases, start=None, user=None, source=ProjectStep.AI) -> int:
    """Фази й кроки з parse_* → порожній план. Кроки з датами — як є; без дат — від start за залежностями
    (after: номери 1…N; немає ключа after і дат — після попереднього кроку). → кроків."""
    from django.contrib.auth import get_user_model

    from . import plan as plan_mod
    from . import plan_history
    from .models import PlanChange
    if ProjectStep.objects.filter(project=project).exists() or ProjectPhase.objects.filter(project=project).exists():
        raise plan_mod.PlanError("У проєкті вже є план — імпорт лише в порожній план")
    start = start or project.start_date or timezone.localdate()
    users = get_user_model().objects.filter(is_active=True, is_staff=True)
    created, order = [], 0
    with plan_history.context(user=user, source=PlanChange.AI if source == ProjectStep.AI else PlanChange.TEMPLATE):
        for pi, ph in enumerate(phases):
            phase = (ProjectPhase.objects.create(project=project, order=(pi + 1) * 10, name=ph["name"],
                                                 icon=ph.get("icon") or "", gate=ph.get("gate") or "")
                     if ph["name"] else None)
            for st in ph["steps"]:
                order += 10
                milestone = st["kind"] == "milestone"
                who = st.get("assignee") or ""
                person = (users.filter(username__iexact=who).first() or users.filter(email__iexact=who).first()
                          if who else None)
                status = st["status"]
                today = timezone.localdate()
                step = ProjectStep.objects.create(
                    project=project, phase=phase, order=order, title=st["title"],
                    kind=ProjectStep.MILESTONE if milestone else ProjectStep.TASK, side=st["side"],
                    duration_days=st["days"], start=st["start"], end=st["end"], status=status,
                    done_on=(st["end"] or today) if status == ProjectStep.DONE else None,
                    started_on=(st["start"] or today) if status in (ProjectStep.DOING, ProjectStep.DONE) else None,
                    trigger=st["trigger"], notes=st["notes"], assignee=person, source=source, created_by=user)
                created.append((step, st))
        for i, (step, st) in enumerate(created):
            after = st.get("after")
            if after is None:
                after = [] if (i == 0 or st["start"] or st["end"]) else [i]          # номер попереднього (1…N)
            elif after == "parallel":
                prev = created[i - 1][0] if i else None
                after = [] if prev is None else [n for n, (s, _st) in enumerate(created, 1)
                                                 if StepDependency.objects.filter(successor=prev, predecessor=s).exists()]
            for num in after:
                if 1 <= num <= len(created) and num - 1 != i:
                    StepDependency.objects.get_or_create(predecessor=created[num - 1][0], successor=step,
                                                         defaults={"lag_days": st.get("lag") or 0})
        plan_mod._fix_dates(project, start)
    if not project.start_date:
        project.start_date = start
        project.save(update_fields=["start_date", "updated_at"])
    return len(created)


# ── файли ────────────────────────────────────────────────────────────────────

def export_file(project, what="plan", lang="de", fmt="pdf"):
    """(назва, байти, тип) — свіжий файл плану. Діаграма — gantt_png (сервер), не браузер."""
    from . import export, gantt_png, overview
    if what != "plan":
        raise export.ExportError("Без браузера — лише план (діаграма Ганта): шкалу й сторони проєкту експортуйте "
                                 "на сторінці проєкту (📤)")
    if lang not in export.LANGS:
        raise export.ExportError(f"Мова — {', '.join(export.LANGS)}")
    if fmt not in FORMATS:
        raise export.ExportError(f"Формат — {', '.join(FORMATS)}")
    if fmt == "json":
        return (export.file_name(project, what, "json"),
                json.dumps(plan_json(project), ensure_ascii=False, indent=1).encode("utf-8"), "application/json")
    if fmt == "xlsx":
        return (export.file_name(project, what, "xlsx"), export.xlsx(project, lang),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    plan = overview.collect(project)["plan"]
    if not plan.has_plan:
        raise export.ExportError("У проєкті ще немає плану — діаграми немає")
    png = gantt_png.render(project, plan, lang)
    if fmt == "png":
        return export.file_name(project, what, "png"), png, "image/png"
    return export.file_name(project, what, "pdf"), export.pdf(project, what, lang, png, table=True), "application/pdf"


def send_draft(user, project, lang="de", formats=("pdf",), options=None) -> str:
    """Чернетка листа з файлами плану у власній скриньці людини (нічого не надсилається) → адреса форми листа.
    options — ❗ / 📬 / ⏰ (followups.stored): у формі листа галочки вже поставлені."""
    files = [export_file(project, "plan", lang, f) for f in formats]
    from . import export
    return export.mail(user, project, "plan", lang, files, options=options)


def default_start(project):
    return project.start_date or timezone.localdate()


def shift_days(phases, days) -> list:
    """Імпорт у інший проєкт: зсунути дати кроків на days днів (план з минулого проєкту — від нового старту)."""
    delta = timedelta(days=days)
    for ph in phases:
        for st in ph["steps"]:
            st["start"] = st["start"] + delta if st["start"] else None
            st["end"] = st["end"] + delta if st["end"] else None
    return phases
