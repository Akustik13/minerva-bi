"""🧭 Дорожня карта саморозвитку: на якій стадії побажання чи завдання, чий зараз крок і що робити далі.

Лише читання, без AI. `for_spec` / `for_wish` → словник {steps, who, now, next, badge}; `context()` — один раз на
сторінку (налаштування, черга, що робиться зараз, останній аналіз), щоб списки не робили запит на кожен рядок.
Кроки: Побажання → Аналіз → Рішення → Реалізація → Тести → Злиття → На сервері. Стани кроку:
done (зроблено) · active (робиться саме) · wait (у черзі, саме) · you (чекає вас) · bad (не вийшло) · todo · off.
«Злито» й «на сервері» визначає виконавець (git) — `services.sync_states`.
"""
from django.template.loader import render_to_string
from django.utils import timezone

from .build_model import name as model_name
from .models import AnalysisRun, Spec, Wish

STEPS = [("wish", "💡", "Побажання"), ("analysis", "🧠", "Аналіз"), ("decision", "👀", "Рішення"),
         ("build", "🤖", "Реалізація"), ("tests", "🧪", "Тести"), ("merge", "🔀", "Злиття"),
         ("deploy", "🚀", "На сервері")]
OFFLINE_MINUTES = 30        # виконавець питає чергу кожні 10 хв
YOU, AUTO, END, OFF = "you", "auto", "end", "off"
WHO = {YOU: "👤 Ваш крок", AUTO: "🤖 Іде саме", END: "✓ Завершено", OFF: "Закрито"}

# Стадії для фільтра, плиток і мітки: ключ → (мітка, чий крок)
STAGES = {
    "decide": ("👀 Чекає вашого рішення", YOU),
    "queue": ("⏳ У черзі виконавця", AUTO),
    "running": ("⚙️ Виконується зараз", AUTO),
    "fix": ("⚠️ Потребує уваги", YOU),
    "merge": ("🔀 Готово — чекає злиття", YOU),
    "deploy": ("📥 Злито — оновіть сервер", YOU),
    "chat": ("💬 У чаті Claude Code", YOU),
    "live": ("🚀 Впроваджено", END),
    "rejected": ("✕ Відхилено", OFF),
}


def stage(spec) -> str:
    if spec.status in (Spec.DONE, Spec.FAILED) and spec.merged_commit:
        return "deploy"
    return {Spec.DRAFT: "decide", Spec.READY: "decide", Spec.APPROVED: "queue", Spec.RUNNING: "running",
            Spec.FAILED: "fix", Spec.DONE: "merge", Spec.MANUAL: "chat", Spec.MERGED: "live",
            Spec.REJECTED: "rejected"}[spec.status]


def in_stage(qs, key):
    """Ті самі правила, що `stage`, для фільтра списку й плиток."""
    finished = (Spec.DONE, Spec.FAILED)
    rules = {
        "decide": lambda: qs.filter(status__in=(Spec.DRAFT, Spec.READY)),
        "queue": lambda: qs.filter(status=Spec.APPROVED), "running": lambda: qs.filter(status=Spec.RUNNING),
        "fix": lambda: qs.filter(status=Spec.FAILED, merged_commit=""),
        "merge": lambda: qs.filter(status=Spec.DONE, merged_commit=""),
        "deploy": lambda: qs.filter(status__in=finished).exclude(merged_commit=""),
        "chat": lambda: qs.filter(status=Spec.MANUAL), "live": lambda: qs.filter(status=Spec.MERGED),
        "rejected": lambda: qs.filter(status=Spec.REJECTED),
    }
    return rules[key]() if key in rules else qs


def label(spec) -> str:
    if spec.status == Spec.FAILED and not spec.merged_commit and work_done(spec):
        return "⚠️ Зроблено, але тести не пройшли"
    return STAGES[stage(spec)][0]


# ── Що сталося у виконавця ───────────────────────────────────────────────────

def failed_checks(spec) -> list:
    """Які перевірки не пройшли: «✗ test agent: FAILED…» → «test agent» (push гілки — не перевірка)."""
    out = []
    for line in (spec.tests or "").splitlines():
        if line.startswith("✗ ") and not line.startswith("✗ push"):
            out.append(line[2:].split(":", 1)[0].strip())
    return out


def braked(spec) -> bool:
    return "⛔ Зупинено гальмом" in (spec.result or "")


def work_done(spec) -> bool:
    """Claude Code закінчив роботу й на гілці є зміни — «не вдалося» лише через перевірку."""
    return bool((spec.diffstat or "").strip() and failed_checks(spec) and not braked(spec)
                and "Claude Code закінчив з помилкою" not in (spec.result or ""))


def checking(spec) -> bool:
    """Claude Code уже закінчив — виконавець проганяє тести (за останнім запуском у журналі)."""
    log = spec.log or ""
    return log.rfind("🧪 Перевірка") > max(log.rfind("🧬 Завдання #"), log.rfind("запускаю Claude Code"))


def _last_line(text) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else ""


def _why_failed(spec) -> str:
    for line in (spec.result or "").splitlines():
        if line.startswith("⚠️"):
            return line.lstrip("⚠️ ").strip()[:200]
    return _last_line(spec.log)


def old_claude(text) -> bool:
    """Claude Code на ПК старіший, ніж вимагає модель (пише виконавець, evolve_runner.old_claude)."""
    return "Claude Code на ПК застарілий" in (text or "")


def _built(spec) -> str:
    """Під кроком «Реалізація»: коли закінчено і якою моделлю."""
    return " · ".join(x for x in (_when(spec.finished_at), model_name(spec.model_used)) if x)


def _when(value) -> str:
    return timezone.localtime(value).strftime("%d.%m %H:%M") if value else ""


def _minutes(value) -> int:
    return max(0, int((timezone.now() - value).total_seconds() // 60)) if value else 0


# ── Контекст сторінки ────────────────────────────────────────────────────────

def context() -> dict:
    from .services import settings_
    s = settings_()
    running = list(Spec.objects.filter(status=Spec.RUNNING).order_by("claimed_at"))
    queue = list(Spec.objects.filter(status=Spec.APPROVED).order_by("decided_at", "pk").values_list("pk", flat=True))
    seen = s.runner_seen_at
    return {"settings": s, "running": running, "queue": queue, "seen": seen,
            "online": bool(seen and _minutes(seen) < OFFLINE_MINUTES),
            "run": AnalysisRun.objects.order_by("-pk").first() if s.analysis_via == s.VIA_RUNNER else None}


def _offline(ctx) -> tuple:
    if ctx["seen"]:
        return (f"Виконавець на ПК не звертався з {_when(ctx['seen'])}",
                "Запустіть «Minerva Evolve» на ПК — тоді продовжиться саме")
    return "Виконавець на ПК ще не звертався", "Запустіть «Minerva Evolve» на ПК — тоді почнеться саме"


def _build(states, texts, who, now, next_, badge) -> dict:
    steps = [{"key": key, "icon": icon, "title": title, "state": states.get(key, "todo"),
              "text": texts.get(key, ""), "n": i} for i, (key, icon, title) in enumerate(STEPS, 1)]
    return {"steps": steps, "who": who, "who_text": WHO[who], "now": now, "next": next_, "badge": badge}


# ── Побажання ────────────────────────────────────────────────────────────────

def for_wish(wish, ctx) -> dict:
    if wish.spec_id:
        return for_spec(wish.spec, ctx, wish=wish)
    states, texts = {"wish": "done"}, {"wish": _when(wish.created_at)}
    if wish.status == Wish.REJECTED:
        states.update({key: "off" for key, _i, _t in STEPS[1:]})
        return _build(states, texts, OFF, "Побажання відхилено", "", STAGES["rejected"][0])
    if wish.status == Wish.DONE:
        return _build({key: "done" for key, _i, _t in STEPS}, texts, END, "Зроблено", "", STAGES["live"][0])
    run = ctx.get("run")
    if run is not None and wish.pk in (run.wish_ids or []) and run.status in (run.QUEUED, run.RUNNING):
        if run.status == run.RUNNING:
            states["analysis"] = "active"
            return _build(states, texts, AUTO, "Claude Code аналізує побажання",
                          "Нічого не треба: за кілька хвилин з'явиться завдання", "🧠 Аналізується")
        if not ctx["online"]:
            states["analysis"] = "you"
            now, next_ = _offline(ctx)
            return _build(states, texts, YOU, now, next_, "⏳ Чекає аналізу")
        states["analysis"] = "wait"
        return _build(states, texts, AUTO, "Аналіз у черзі — виконавець візьме його протягом 10 хв",
                      "Нічого не треба: за кілька хвилин з'явиться завдання", "⏳ Чекає аналізу")
    states["analysis"] = "you"
    if run is not None and run.status == run.FAILED and wish.pk in (run.wish_ids or []):
        states["analysis"] = "bad"
        return _build(states, texts, YOU, "Аналіз не вдався — причина написана над списком",
                      "Усуньте її й натисніть «🧠 Проаналізувати всі нові» ще раз", "⚠️ Аналіз не вдався")
    if (wish.note or "").startswith("🧠 Аналіз:"):
        return _build(states, texts, YOU, "Аналіз не зробив із цього завдання — причина в «Примітці»",
                      "Уточніть текст і проаналізуйте ще раз або відхиліть побажання", "🆕 Нове")
    return _build(states, texts, YOU, "Нове — ще не проаналізовано", "Натисніть «🧠 Проаналізувати всі нові»", "🆕 Нове")


# ── Завдання ─────────────────────────────────────────────────────────────────

def for_spec(spec, ctx, wish=None) -> dict:
    states = {"wish": "done", "analysis": "done"}
    texts = {"wish": _when(wish.created_at) if wish else "", "analysis": _when(spec.created_at)}
    key = stage(spec)
    if key != "decide":
        states["decision"], texts["decision"] = "done", _when(spec.decided_at)
    who, now, next_ = _PARTS[key](spec, ctx, states, texts)
    return _build(states, texts, who, now, next_, label(spec))


def _decide(spec, ctx, states, texts):
    states["decision"] = "you"
    if spec.risk == Spec.CRITICAL:
        return YOU, "Критичне завдання — виконавець його не бере", \
            "Прочитайте й натисніть «📋 Копіювати MD», далі дайте його Claude в чаті"
    if spec.lines("questions"):
        return YOU, "Завдання складено, є питання в «Неясне»", \
            "Дайте відповіді в «Примітці до рішення» і натисніть «✅ Прийняти й реалізувати» або «✕ Відхилити»"
    return YOU, "Завдання складено", "Прочитайте й натисніть «✅ Прийняти й реалізувати» або «✕ Відхилити»"


def _queue(spec, ctx, states, texts):
    states["build"] = "wait"
    if not ctx["settings"].runner_enabled:
        states["build"] = "you"
        return YOU, "Прийнято, але виконавця вимкнено", "Увімкніть його в «⚙️ Налаштування саморозвитку»"
    if not ctx["online"]:
        states["build"] = "you"
        return (YOU, *_offline(ctx))
    nothing = "Нічого не треба: коли буде готово, прийде лист і Telegram"
    if (spec.result or "").startswith("⏸"):
        texts["build"] = "пауза: ліміт підписки"
        return AUTO, "Ліміт підписки Claude вичерпано — продовжиться сам, щойно ліміт скинеться", nothing
    place = ctx["queue"].index(spec.pk) if spec.pk in ctx["queue"] else 0
    if ctx["running"]:
        texts["build"] = f"у черзі: {place + 1}"
        return AUTO, f"У черзі на {place + 1} місці — зараз робиться завдання #{ctx['running'][0].pk}", nothing
    if place:
        texts["build"] = f"у черзі: {place + 1}"
        return AUTO, f"У черзі на {place + 1} місці", nothing
    return AUTO, "Наступне в черзі — виконавець візьме його протягом 10 хв", nothing


def _running(spec, ctx, states, texts):
    quiet = _minutes(spec.heartbeat_at)
    minutes = _minutes(spec.claimed_at)
    where = "tests" if checking(spec) else "build"
    if where == "tests":
        states["build"] = "done"
    states[where], texts[where] = "active", f"{minutes} хв"
    if spec.model_used:
        texts["build"] = " · ".join(x for x in (texts.get("build"), model_name(spec.model_used)) if x)
    if quiet >= OFFLINE_MINUTES:
        states[where] = "you"
        return YOU, f"Немає ознак роботи вже {quiet} хв", "Перевірте вікно «Minerva Evolve» на ПК, чи воно відкрите"
    next_ = "Нічого не треба: коли буде готово, прийде лист і Telegram"
    if where == "tests":
        return AUTO, f"Claude Code закінчив, проганяються тести — {minutes} хв від початку", next_
    return AUTO, f"Claude Code працює над завданням — {minutes} хв", next_


def _fix(spec, ctx, states, texts):
    if work_done(spec):
        states["build"], states["tests"] = "done", "bad"
        texts["build"], texts["tests"] = _built(spec), ", ".join(failed_checks(spec))[:60]
        return YOU, "Claude Code усе зробив, але не пройшла перевірка", \
            f"Напишіть Claude в чаті «перевір і злий #{spec.pk}» або натисніть «↺ Ще раз — у чергу виконавця»"
    states["build"] = "bad"
    texts["build"] = _built(spec)
    if old_claude(spec.result):
        return YOU, "Claude Code на ПК застарілий для вибраної моделі", \
            "Оновіть його командою з «Результату» і натисніть «↺ Ще раз» — або поставте модель «🤖 Авто»"
    if braked(spec):
        return YOU, "Зупинено гальмом: завдання взяло більше ліміту підписки, ніж дозволено", \
            "Підніміть % у налаштуваннях і натисніть «↺ Ще раз» — продовжить з того, що вже зроблено"
    return YOU, "Claude Code не зміг зробити завдання — причина нижче в «Результаті»", \
        "Натисніть «↺ Ще раз — у чергу виконавця» або передайте завдання Claude в чат"


def _done(spec, texts, states):
    states["build"], states["tests"] = "done", "done"
    texts["build"] = _built(spec)
    if failed_checks(spec):
        texts["tests"] = "виправлено під час злиття"


def _merge(spec, ctx, states, texts):
    _done(spec, texts, states)
    states["merge"] = "you"
    return YOU, "Зроблено на окремій гілці, тести пройшли", f"Напишіть Claude в чаті «злий #{spec.pk}»"


def _deploy(spec, ctx, states, texts):
    _done(spec, texts, states)
    states["merge"], states["deploy"] = "done", "you"
    texts["merge"] = _when(spec.merged_at)
    return YOU, "Злито в main, але на сервері ще стара версія", \
        "Оновіть NAS (./update.sh) — Minerva сама позначить «Впроваджено»"


def _chat(spec, ctx, states, texts):
    states["build"] = "you"
    texts["build"] = "у чаті"
    return YOU, "Робиться вручну в чаті Claude Code", \
        "Коли зміни будуть на сервері, натисніть «🚀 Злито й впроваджено»"


def _live(spec, ctx, states, texts):
    states.update({key: "done" for key, _i, _t in STEPS})
    texts["build"], texts["merge"] = _built(spec), _when(spec.merged_at)
    texts["deploy"], texts["decision"] = _when(spec.decided_at), ""      # decided_at тепер — коли впроваджено
    return END, "Уже працює на сервері", ""


def _rejected(spec, ctx, states, texts):
    states.update({"decision": "bad", "build": "off", "tests": "off", "merge": "off", "deploy": "off"})
    return OFF, "Завдання відхилено", ""


_PARTS = {"decide": _decide, "queue": _queue, "running": _running, "fix": _fix, "merge": _merge, "deploy": _deploy,
          "chat": _chat, "live": _live, "rejected": _rejected}


# ── Показ ────────────────────────────────────────────────────────────────────

def html(rm, *, link="", link_text="") -> str:
    """Компактна карта для рядка списку (у картці — той самий шаблон з full=True)."""
    return render_to_string("admin/evolve/_roadmap.html", {"rm": rm, "link": link, "link_text": link_text})


def overview(ctx) -> dict:
    """Плитки по стадіях і рядок «що зараз» над списками."""
    specs = Spec.objects.all()
    new = Wish.objects.filter(status=Wish.NEW).count()
    tiles = [{"key": key, "n": in_stage(specs, key).count(), "label": STAGES[key][0], "who": STAGES[key][1]}
             for key in ("decide", "queue", "running", "fix", "merge", "deploy", "live")]
    run = ctx.get("run")
    analysing = run is not None and run.status in (run.QUEUED, run.RUNNING)
    count = {t["key"]: t["n"] for t in tiles}
    return {"new": new, "tiles": tiles, "busy": bool(ctx["running"] or count["queue"] or analysing),
            "yours": sum(t["n"] for t in tiles if t["who"] == YOU) + (0 if analysing else new),
            "running": ctx["running"][0] if ctx["running"] else None,
            "running_minutes": _minutes(ctx["running"][0].claimed_at) if ctx["running"] else 0,
            "online": ctx["online"], "seen": ctx["seen"], "enabled": ctx["settings"].runner_enabled}
