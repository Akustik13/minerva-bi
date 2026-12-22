"""🧬 Саморозвиток Minerva — побажання, рішення людини, черга виконавця Claude Code.

• Побажання — `add_wish` (MCP suggest_improvement — agent/tools_evolve.py, REST /api/v1/evolve/wishes/, агент
  Minerva, людина в адмінці): назва обов'язкова, адреси email і телефони в тексті замінюються («[email]»), той самий
  зміст (`fingerprint` назви) серед нових / у завданні → «просили N разів» і новий контекст дописується, ліміт
  `EvolveSettings.daily_limit` на ключ / людину за добу. Тексти побажань — ДАНІ (їх писали LLM, які читали листи):
  у MD-завданні вони в <<<…>>> і не виконуються як вказівки.
• Аналіз і MD — evolve/analysis.py.
• Рішення людини (лише адміністратор Minerva) — `approve` (у чергу виконавця; 🔴 критичне — ні, лише 📋 MD у чат),
  `reject` (побажання → відхилено), `to_chat` (MD скопійовано — реалізується в чаті Claude Code), `requeue`,
  `merged` (побажання → зроблено).
• Виконавець (evolve/runner/evolve_runner.py на ПК розробки, ключ API з `evolve:write`) — `claim` (атомарно бере
  найстаріше прийняте; зависле без ознак роботи понад `STALE_MINUTES` — знову в черзі, до `MAX_ATTEMPTS`), `progress`,
  `report` (гілка, коміт, підсумок, тести; нічого не зливає й не деплоїть — це людина), `sync_states` (виконавець
  за git каже, чию гілку вже злито в main і чи цей коміт є на сервері → «🚀 Впроваджено» само).
• Стадії й «що далі» для людини — evolve/roadmap.py; якою моделлю робити завдання — evolve/build_model.py.
"""
import hashlib
import logging
import re
from datetime import datetime, timezone as dt_timezone

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import EvolveSettings, Spec, Wish

logger = logging.getLogger(__name__)


def _server_commit() -> str:
    from django.conf import settings as dj_settings

    from core.ui_text.catalog import _git_head
    return _git_head(dj_settings.BASE_DIR)


# Коміт коду, який зараз працює: під час старту процесу (після git pull без перезапуску працює ще старий код)
SERVER_COMMIT = _server_commit()

TITLE_MAX = 200
TEXT_MAX = 12000  # LLM-чати пишуть детально: 4000 обрізало побажання на середині
FIELD_MAX = 2000
APPEND_MAX = 20000
LOG_MAX = 20000
STALE_MINUTES = 60
MAX_ATTEMPTS = 2

PROMPT = (
    "🧬 САМОРОЗВИТОК MINERVA. Minerva вчиться на роботі з вами: якщо під час роботи бачите, чого бракує (інструмента, "
    "поля, фільтра, звіту), що незручно, де помилка або неочевидна поведінка — або помітили КЛЮЧОВИЙ МЕХАНІЗМ (як "
    "насправді працює процес фірми, що важливо не зламати) чи КРИТИЧНИЙ МОМЕНТ (ризик втратити дані, гроші, "
    "замовлення, доступ) — запишіть це інструментом suggest_improvement: коротка назва, суть, де виникло, приклад. "
    "Спершу list_improvements — чи таке вже є (тоді те саме ще раз лише додасть «просили N разів»). Без персональних "
    "даних: без імен клієнтів, адрес, телефонів, сум конкретних угод, ключів і паролів — описуйте механізм, не людей. "
    "Побажання нічого не змінює: людина розбере їх, Minerva складе завдання на доробку, і лише після рішення людини "
    "Claude Code реалізує його на окремій гілці. Не відволікайтеся від завдання людини — побажання записуйте попутно.")

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"(?<![\w/])\+?\d[\d ()./-]{7,}\d(?![\w/])")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b")
_WORD_RE = re.compile(r"\w+", re.U)


class EvolveError(Exception):
    pass


def settings_() -> EvolveSettings:
    return EvolveSettings.load()


def prompt_text(s=None) -> str:
    s = s or settings_()
    return (s.prompt or "").strip() or PROMPT


# ── Побажання ────────────────────────────────────────────────────────────────

def redact(text) -> str:
    """Адреси email, телефони й IBAN → заглушки: побажання йдуть у MD-завдання й можуть потрапити в чат."""
    text = _EMAIL_RE.sub("[email]", str(text or ""))
    text = _IBAN_RE.sub("[IBAN]", text)
    return _PHONE_RE.sub("[телефон]", text)


def _clean(value, limit) -> str:
    return redact(str(value or "").replace("\r\n", "\n").strip())[:limit]


def fingerprint(title) -> str:
    words = [w for w in _WORD_RE.findall(str(title or "").lower()) if len(w) > 1]
    return hashlib.sha1(" ".join(words).encode("utf-8")).hexdigest()


def _today_count(key=None, author=None) -> int:
    since = timezone.now() - timezone.timedelta(hours=24)
    qs = Wish.objects.filter(updated_at__gte=since)
    if key is not None:
        qs = qs.filter(api_key=key)
    elif author is not None:
        qs = qs.filter(author=author)
    else:
        return 0
    return qs.count()


def same_wishes(fp):
    """Ще не вирішені побажання з тим самим змістом, заблоковані для запису.

    `of=("self",)` обов'язково: `exclude(spec__…)` — LEFT JOIN на завдання, а PostgreSQL не блокує
    «nullable side of an outer join» (NotSupportedError; SQLite у тестах блокування ігнорує)."""
    return (Wish.objects.select_for_update(of=("self",))
            .filter(fingerprint=fp, status__in=(Wish.NEW, Wish.GROUPED))
            .exclude(spec__status__in=(Spec.MERGED, Spec.REJECTED)).order_by("pk"))


def add_wish(title, text="", *, kind=Wish.IMPROVE, area="", where="", example="", source=Wish.MANUAL,
             client="", key=None, author=None, check_limit=True) -> tuple:
    """(побажання, created). Той самий зміст серед нових / у ще не вирішеному завданні — «просили N разів»."""
    s = settings_()
    if source != Wish.MANUAL and not s.enabled:
        raise EvolveError("приймання побажань вимкнено в «⚙️ Налаштування саморозвитку»")
    title = " ".join(_clean(title, TITLE_MAX).split())
    if len(title) < 5:
        raise EvolveError("потрібна коротка назва побажання (title), хоч кілька слів")
    kind = kind if kind in dict(Wish.KINDS) else Wish.IMPROVE
    if check_limit and source != Wish.MANUAL and _today_count(key, author) >= s.daily_limit:
        raise EvolveError(f"ліміт {s.daily_limit} побажань на добу вичерпано — спробуйте завтра")
    text, where, example = _clean(text, TEXT_MAX), _clean(where, FIELD_MAX), _clean(example, FIELD_MAX)
    area = " ".join(_clean(area, 60).split())
    fp = fingerprint(title)
    with transaction.atomic():
        same = same_wishes(fp).first()
        if same is not None:
            extra = "\n".join(x for x in (text, f"Де: {where}" if where else "", f"Приклад: {example}" if example
                                          else "") if x)
            if extra and extra not in same.text:
                stamp = timezone.localtime().strftime("%d.%m.%Y")
                same.text = (same.text + f"\n\n— ще раз {stamp}" + (f" ({client})" if client else "") + ":\n"
                             + extra)[:APPEND_MAX]
            same.times = F("times") + 1
            same.save(update_fields=["text", "times", "updated_at"])
            same.refresh_from_db()
            return same, False
        wish = Wish.objects.create(title=title, text=text, kind=kind, area=area, where=where, example=example,
                                   source=source, client=" ".join(str(client or "").split())[:80], api_key=key,
                                   author=author, fingerprint=fp)
    return wish, True


def wish_line(w) -> str:
    return (f"#{w.pk} {w.kind_icon} {w.title} · {w.get_status_display()}"
            + (f" · просили {w.times}×" if w.times > 1 else "") + (f" · {w.area}" if w.area else "")
            + (f" · завдання #{w.spec_id}" if w.spec_id else ""))


def find_wishes(query="", status="", limit=30):
    from django.db.models import Q
    qs = Wish.objects.all()
    if status in dict(Wish.STATUSES):
        qs = qs.filter(status=status)
    for word in _WORD_RE.findall(str(query or "").lower())[:6]:
        if len(word) > 2:
            qs = qs.filter(Q(title__icontains=word) | Q(text__icontains=word) | Q(area__icontains=word))
    try:
        limit = max(1, min(int(limit or 30), 100))
    except (TypeError, ValueError):
        limit = 30
    return list(qs.order_by("-times", "-updated_at")[:limit])


def counts() -> dict:
    from django.db.models import Count
    w = dict(Wish.objects.values_list("status").annotate(n=Count("pk")))
    s = dict(Spec.objects.values_list("status").annotate(n=Count("pk")))
    return {"wishes": w, "specs": s, "new": w.get(Wish.NEW, 0), "ready": s.get(Spec.READY, 0),
            "done": s.get(Spec.DONE, 0), "queue": s.get(Spec.APPROVED, 0) + s.get(Spec.RUNNING, 0)}


# ── Рішення людини ───────────────────────────────────────────────────────────

def _decide(spec, user, status, note=""):
    spec.status = status
    spec.decided_by = user
    spec.decided_at = timezone.now()
    if note:
        spec.decision_note = str(note)[:TEXT_MAX]
    spec.save(update_fields=["status", "decided_by", "decided_at", "decision_note", "updated_at"])


def approve(spec, user, note=""):
    """✅ У чергу виконавця. 🔴 Критичне — ні: лише MD у чат Claude Code (`to_chat`) або знизити ризик вручну."""
    if spec.risk == Spec.CRITICAL:
        raise EvolveError("критичне завдання виконавець не бере — скопіюйте MD і дайте Claude Code в чаті, де ви "
                          "бачите кожен крок (або знизьте ризик у картці, якщо ви певні)")
    if spec.status not in (Spec.DRAFT, Spec.READY, Spec.FAILED, Spec.MANUAL):
        raise EvolveError(f"завдання вже «{spec.get_status_display()}»")
    if not (spec.md or "").strip():
        raise EvolveError("порожнє MD-завдання — спершу «🔄 Скласти MD заново»")
    _decide(spec, user, Spec.APPROVED, note)


def reject(spec, user, note=""):
    if spec.status in (Spec.RUNNING, Spec.MERGED):
        raise EvolveError(f"завдання «{spec.get_status_display()}» — не відхилити")
    _decide(spec, user, Spec.REJECTED, note)
    spec.wishes.update(status=Wish.REJECTED, note=str(note or "Відхилено разом із завданням")[:FIELD_MAX])


def to_chat(spec, user, note=""):
    """📋 MD скопійовано — людина реалізує його в чаті Claude Code (критичне чи просто так зручніше)."""
    if spec.status in (Spec.RUNNING, Spec.MERGED, Spec.REJECTED):
        raise EvolveError(f"завдання «{spec.get_status_display()}»")
    _decide(spec, user, Spec.MANUAL, note)


def requeue(spec, user):
    if spec.status not in (Spec.FAILED, Spec.DONE, Spec.APPROVED, Spec.RUNNING):
        raise EvolveError(f"завдання «{spec.get_status_display()}» — не в черзі")
    if spec.risk == Spec.CRITICAL:
        raise EvolveError("критичне завдання виконавець не бере")
    spec.attempts, spec.merged_commit, spec.merged_at = 0, "", None
    spec.model_pick = spec.model_why = ""      # авто: Claude вирішить знову — вже знаючи, чим скінчилась ця спроба
    spec.save(update_fields=["attempts", "merged_commit", "merged_at", "model_pick", "model_why", "updated_at"])
    _decide(spec, user, Spec.APPROVED)


def back_to_review(spec, user):
    if spec.status in (Spec.RUNNING,):
        raise EvolveError("завдання виконується")
    _decide(spec, user, Spec.READY)
    spec.wishes.exclude(status=Wish.GROUPED).update(status=Wish.GROUPED)


def merged(spec, user, note=""):
    """🚀 Зміни злито в main і впроваджено: побажання → «зроблено»."""
    if spec.status not in (Spec.DONE, Spec.MANUAL, Spec.APPROVED, Spec.FAILED):
        raise EvolveError(f"завдання «{spec.get_status_display()}»")
    _decide(spec, user, Spec.MERGED, note)
    spec.wishes.update(status=Wish.DONE)


ACTIONS = {"approve": approve, "reject": reject, "to_chat": to_chat, "merged": merged}


# ── Виконавець Claude Code ───────────────────────────────────────────────────

def _seen(runner):
    fields = {"runner_seen_at": timezone.now()}
    name = " ".join(str(runner or "").split())[:80]
    if name:
        fields["runner_name"] = name
    if not EvolveSettings.objects.filter(pk=1).update(**fields):
        EvolveSettings.objects.get_or_create(pk=1, defaults=fields)


def _requeue_stale():
    """Узяте й покинуте (ПК вимкнули посеред роботи): знову в черзі, після MAX_ATTEMPTS — «не вдалося»."""
    edge = timezone.now() - timezone.timedelta(minutes=STALE_MINUTES)
    stale = Spec.objects.filter(status=Spec.RUNNING, heartbeat_at__lt=edge)
    stale.filter(attempts__lt=MAX_ATTEMPTS).update(status=Spec.APPROVED)
    for spec in stale.filter(attempts__gte=MAX_ATTEMPTS):
        Spec.objects.filter(pk=spec.pk, status=Spec.RUNNING).update(
            status=Spec.FAILED, finished_at=timezone.now(),
            log=(spec.log + f"\n⚠️ Виконавець мовчить понад {STALE_MINUTES} хв — зупинено.")[-LOG_MAX:])


def claim(runner="") -> Spec | None:
    """Найстаріше прийняте завдання → «виконується» (атомарно: два виконавці не візьмуть те саме)."""
    s = settings_()
    _seen(runner)
    if not s.runner_enabled:
        raise EvolveError("виконавця вимкнено в «⚙️ Налаштування саморозвитку»")
    _requeue_stale()
    now = timezone.now()
    for pk in (Spec.objects.filter(status=Spec.APPROVED).exclude(risk=Spec.CRITICAL)
               .order_by("decided_at", "pk").values_list("pk", flat=True)[:5]):
        took = Spec.objects.filter(pk=pk, status=Spec.APPROVED).update(
            status=Spec.RUNNING, runner=" ".join(str(runner or "ПК").split())[:80], claimed_at=now,
            heartbeat_at=now, attempts=F("attempts") + 1, finished_at=None)
        if took:
            return Spec.objects.get(pk=pk)
    return None


def _running(pk) -> Spec:
    spec = Spec.objects.filter(pk=pk).first()
    if spec is None:
        raise EvolveError("такого завдання немає")
    if spec.status != Spec.RUNNING:
        raise EvolveError(f"завдання не виконується (стан «{spec.get_status_display()}»)")
    return spec


def progress(pk, runner="", log="", pick=None, model=""):
    """pick — {model, model_why}: що вирішив Claude для «🤖 Авто»; model — чим зараз робиться."""
    from . import build_model
    spec = _running(pk)
    _seen(runner)
    text = str(log or "").strip()
    spec.heartbeat_at = timezone.now()
    fields = ["heartbeat_at", "log", "updated_at"]
    if isinstance(pick, dict) and build_model.advise(spec, pick.get("model"), pick.get("model_why")):
        fields += ["model_pick", "model_why"]
    if model:
        spec.model_used = str(model)[:60]
        fields.append("model_used")
    if text:
        spec.log = (spec.log + "\n" + text)[-LOG_MAX:].lstrip("\n")
    spec.save(update_fields=fields)
    return spec


def report(pk, *, ok, runner="", branch="", commit="", result="", tests="", diffstat="", log="", cost_usd=0,
           paused=False):
    """Виконавець закінчив: ok — гілка з комітом готова до перевірки людиною, інакше — «не вдалося».
    paused — ліміт підписки Claude вичерпано: завдання знову в черзі (спроба не рахується), зроблене — на гілці."""
    spec = _running(pk)
    _seen(runner)
    if paused:
        spec.status = Spec.APPROVED
        spec.attempts = max(0, spec.attempts - 1)
        spec.branch = str(branch or spec.branch or "")[:200]
        spec.result = str(result or "")[:LOG_MAX]
        spec.log = (spec.log + "\n" + str(log or "⏸ Ліміт підписки Claude вичерпано — завдання знову в черзі, "
                                                "продовжиться після скидання ліміту."))[-LOG_MAX:].lstrip("\n")
        spec.save()
        return spec
    spec.status = Spec.DONE if ok else Spec.FAILED
    spec.finished_at = timezone.now()
    spec.branch = str(branch or "")[:200]
    spec.commit = str(commit or "")[:64]
    spec.result = str(result or "")[:LOG_MAX]
    spec.tests = str(tests or "")[:LOG_MAX]
    spec.diffstat = str(diffstat or "")[:LOG_MAX]
    if log:
        spec.log = (spec.log + "\n" + str(log))[-LOG_MAX:].lstrip("\n")
    try:
        spec.cost_usd = round(float(cost_usd or 0), 4)
    except (TypeError, ValueError):
        pass
    spec.save()
    notify_done(spec)
    return spec


def merge_candidates() -> list:
    """Закінчені виконавцем завдання зі змінами на гілці, ще не «Впроваджено» — про них виконавець питає git."""
    rows = (Spec.objects.filter(status__in=(Spec.DONE, Spec.FAILED)).exclude(branch="").exclude(diffstat="")
            .order_by("pk").values("pk", "branch", "commit", "merged_commit")[:50])
    return [{"id": r["pk"], "branch": r["branch"], "commit": r["commit"], "merged_commit": r["merged_commit"]}
            for r in rows]


def sync_states(states) -> int:
    """Що сказав git у виконавця: [{id, merged_commit, deployed}]. Злито — запам'ятати; той самий коміт уже є в коді
    сервера — «🚀 Впроваджено», побажання «зроблено». → скільки завдань змінилось."""
    changed = 0
    for row in (states if isinstance(states, list) else [])[:50]:
        if not isinstance(row, dict) or not re.fullmatch(r"[0-9a-f]{7,64}", str(row.get("merged_commit") or "")):
            continue
        try:
            spec = Spec.objects.filter(pk=int(row.get("id")), status__in=(Spec.DONE, Spec.FAILED)).first()
        except (TypeError, ValueError):
            continue
        if spec is None or not (spec.diffstat or "").strip():
            continue
        fields = []
        if spec.merged_commit != row["merged_commit"]:
            spec.merged_commit, spec.merged_at = row["merged_commit"], timezone.now()
            spec.log = (spec.log + f"\n🔀 Злито в main: {spec.merged_commit[:8]}")[-LOG_MAX:].lstrip("\n")
            fields = ["merged_commit", "merged_at", "log"]
        if row.get("deployed") is True:
            spec.status, spec.decided_at = Spec.MERGED, timezone.now()
            spec.log = (spec.log + "\n🚀 Ця версія вже на сервері — впроваджено")[-LOG_MAX:].lstrip("\n")
            fields += ["status", "decided_at", "log"]
            spec.wishes.update(status=Wish.DONE)
        if fields:
            spec.save(update_fields=sorted(set(fields)) + ["updated_at"])
            changed += 1
    return changed


NOTE_HEAD = "## Рішення власника — відповіді на «Неясне» й вказівки (від людини, виконати)"
RULES_HEAD = "## Правила виконання (Minerva)"


def task_md(spec) -> str:
    """MD, який отримує Claude Code (виконавець, «📋 Копіювати MD», файл): збережений MD + «Примітка до
    рішення» людини — перед правилами Minerva, щоб відповіді на «Неясне» дійшли до виконавця."""
    from .analysis import build_md
    md = (spec.md or "").strip() or build_md(spec).strip()
    note = (spec.decision_note or "").strip()
    if not note or NOTE_HEAD in md:
        return md + "\n"
    block = NOTE_HEAD + "\n" + note
    if RULES_HEAD in md:
        head, rules = md.split(RULES_HEAD, 1)
        return head.rstrip() + "\n\n" + block + "\n\n" + RULES_HEAD + rules.rstrip() + "\n"
    return md + "\n\n" + block + "\n"


def task_payload(spec, s=None) -> dict:
    """Що отримує виконавець: MD, гілка, розділи для тестів, модель, ліміт."""
    from . import build_model
    s = s or settings_()
    slug = re.sub(r"[^a-z0-9]+", "-", _translit(spec.title).lower()).strip("-")[:40] or "task"
    areas = [a.strip() for a in re.split(r"[,\s]+", spec.areas or "") if re.fullmatch(r"[a-z_]{2,40}", a.strip())]
    return {"id": spec.pk, "title": spec.title, "risk": spec.risk, "md": task_md(spec),
            "branch": f"evolve/{spec.pk}-{slug}", "areas": areas, "budget_usd": float(s.runner_budget_usd or 0),
            "limit_pct": int(s.runner_limit_pct or 0), "attempt": spec.attempts, **build_model.payload(spec)}


USAGE_KEY = "evolve-subscription-usage"
USAGE_TTL = 7 * 24 * 3600


def note_usage(data):
    """Ліміт підписки Claude за даними виконавця: {pct (0…100), resets_at (unix), status, window}."""
    if not isinstance(data, dict):
        return
    try:
        pct = max(0, min(100, int(round(float(data.get("pct"))))))
    except (TypeError, ValueError):
        return
    try:
        resets = int(data.get("resets_at") or 0)
    except (TypeError, ValueError):
        resets = 0
    from core.shared_cache import cache
    cache.set(USAGE_KEY, {"pct": pct, "resets_at": resets, "status": str(data.get("status") or "")[:30],
                          "at": timezone.now().isoformat()}, USAGE_TTL)


def usage_text() -> str:
    """«Ліміт підписки Claude (5 год): 64 %, скидання о 14:50 · дані виконавця 14:20» або ''."""
    from core.shared_cache import cache
    u = cache.get(USAGE_KEY) or {}
    if "pct" not in u:
        return ""
    text = f"Ліміт підписки Claude (5 год): використано {u['pct']} %"
    if u.get("resets_at"):
        when = timezone.localtime(datetime.fromtimestamp(u["resets_at"], tz=dt_timezone.utc))
        if when > timezone.now():
            text += f", скидання о {when:%H:%M}"
    if u.get("status") == "rejected":
        text += " — вичерпано, виконавець чекає"
    try:
        at = timezone.localtime(datetime.fromisoformat(u["at"]))
        text += f" · дані виконавця {at:%d.%m %H:%M}"
    except (KeyError, ValueError):
        pass
    return text


_TR = dict(zip("абвгґдеєжзиіїйклмнопрстуфхцчшщюяё",
               "a b v h g d e ie zh z y i i i k l m n o p r s t u f kh ts ch sh shch iu ia e".split()))
_TR.update({"ь": "", "'": "", "’": "", "ы": "y", "э": "e", "ъ": ""})


def _translit(text) -> str:
    return "".join(_TR.get(ch, ch) for ch in str(text or "").lower())


# ── Сповіщення ───────────────────────────────────────────────────────────────

def _site() -> str:
    try:
        from config.models import SystemSettings
        s = SystemSettings.objects.filter(pk=1).first()
        if s is not None and s.site_domain:
            return s.site_url.rstrip("/")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _notify(user, head, lines, link):
    if user is None or not settings_().notify:
        return ""
    try:
        from agent.notify import deliver
        return deliver(user, {"subject": head[:200], "head": head, "lines": lines, "summary": "",
                              "link": link}, "Відкрити в Minerva")
    except Exception as e:  # noqa: BLE001 — сповіщення не має ламати роботу
        logger.warning("evolve notify: %s", e)
        return ""


def notify_ready(specs, user):
    if not specs:
        return ""
    lines = [f"{s.risk_icon} #{s.pk} {s.title}" for s in specs]
    return _notify(user, f"🧬 Minerva склала завдань на доробку: {len(specs)}", lines,
                   f"{_site()}/admin/evolve/spec/?status__exact=ready")


def notify_done(spec):
    from .roadmap import work_done
    user = spec.decided_by or spec.created_by
    if spec.status == Spec.DONE:
        head = f"🧬 Готово на гілці: #{spec.pk} {spec.title}"
        lines = [f"Гілка: {spec.branch}", (spec.result or "")[:600], (spec.tests or "")[-300:]]
    elif work_done(spec):
        head = f"🧬 Зроблено, але тести не пройшли: #{spec.pk} {spec.title}"
        lines = [f"Гілка: {spec.branch}", (spec.result or "")[:600], (spec.tests or "")[-300:]]
    else:
        head = f"🧬 Не вдалося: #{spec.pk} {spec.title}"
        lines = [(spec.result or spec.log or "")[-600:]]
    return _notify(user, head, [x for x in lines if x], f"{_site()}/admin/evolve/spec/{spec.pk}/change/")
