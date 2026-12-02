"""🚦 Швидкі вигляди списку постачальників — чипи над `/admin/inventory/supplier/` (як у закупівлях,
inventory/po_views.py): «✅ Працюємо», «🌱 Нові», «🔎 У пошуку» (усі етапи пошуку) і кожен етап, «⏸ Не зараз»,
«✖ Не підходять», «⛔ Не працювати», «Усі» — з лічильником (з тими самими пошуком і фільтрами праворуч).

Адреса — `?view=<вигляд>`; старе `?status__exact=<етап>` — вигляд цього етапу. Не фільтр Django
(`SupplierChangeList`): «✖ Скинути фільтри» його не скидає, сортування й сторінки зберігають. Вибір людини —
`core.list_views` (`LIST_KEY`): список без параметрів відкривається з останнім вибраним (ще нічого — «Усі»).
"""
from django.contrib.admin.views.main import ChangeList
from django.db.models import Count

from core import list_views

PARAM = "view"
LIST_KEY = "inventory.supplier"
DEFAULT = "all"
ALL = "all"
STATUS_PARAM = "status__exact"

# ключ, підпис, етапи (None — усі), тон, підказка, ряд (main — головні, stage — етапи пошуку, closed — осторонь)
VIEWS = (
    ("active", "✅ Працюємо", ("active",), "ok", "Наші постачальники — купуємо в них", "main"),
    ("new", "🌱 Нові", ("potential",), "accent",
     "Щойно додані (візитка, пошта, інтернет) — ще ніхто не дивився: розберіть", "main"),
    ("search", "🔎 У пошуку", ("review", "contact", "waiting", "replied", "testing"), "accent",
     "Усі етапи пошуку разом: перевірити, написати, чекаємо, відповіли, тестуємо", "main"),
    ("review", "🔍 Перевірити", ("review",), "warn", "Відібрали — оцінити: сайт, профіль, що роблять", "stage"),
    ("contact", "✉️ Написати", ("contact",), "warn", "Підходять — написати чи надіслати запит (RFQ)", "stage"),
    ("waiting", "⏳ Чекаємо", ("waiting",), "muted", "Написали чи надіслали запит — чекаємо відповідь", "stage"),
    ("replied", "💬 Відповіли", ("replied",), "accent", "Відповіли — розмова, пропозиція, уточнення", "stage"),
    ("testing", "🧪 Тестуємо", ("testing",), "accent", "Зразки чи перша пробна закупівля", "stage"),
    ("paused", "⏸ Не зараз", ("paused",), "muted", "Можливо, пізніше", "closed"),
    ("rejected", "✖ Не підходять", ("rejected",), "err", "Відсіяли — з причиною", "closed"),
    ("blocked", "⛔ Не працювати", ("blocked",), "err", "Чорний список — поганий досвід", "closed"),
    (ALL, "Усі", None, "muted", "Усі постачальники, будь-який етап", "closed"),
)
KEYS = tuple(v[0] for v in VIEWS)
STATUSES = {v[0]: v[2] for v in VIEWS}
STATUS_VIEW = {statuses[0]: key for key, statuses in STATUSES.items() if statuses and len(statuses) == 1}


def current(params):
    view = params.get(PARAM)
    if view in KEYS:
        return view
    return STATUS_VIEW.get(params.get(STATUS_PARAM))


def apply(qs, view):
    statuses = STATUSES.get(view)
    return qs.filter(status__in=statuses) if statuses else qs


def saved(user):
    view = list_views.saved(user, LIST_KEY)
    return view if view in KEYS else DEFAULT


def remember(user, view):
    if view in KEYS:
        list_views.remember(user, LIST_KEY, view)


def start_url(request):
    """Куди перекинути список без жодних параметрів (None — лишити: «Усі»)."""
    if request.method != "GET" or request.GET:
        return None
    view = saved(request.user)
    return None if view == ALL else f"{request.path}?{PARAM}={view}"


class SupplierChangeList(ChangeList):
    def get_filters_params(self, params=None):
        lookup = super().get_filters_params(params)
        lookup.pop(PARAM, None)
        if lookup.get(STATUS_PARAM) and lookup[STATUS_PARAM][-1] in STATUS_VIEW:
            lookup.pop(STATUS_PARAM)
        return lookup

    def get_queryset(self, request, exclude_parameters=None):
        qs = super().get_queryset(request, exclude_parameters)
        if exclude_parameters == [PARAM]:
            return qs
        return apply(qs, current(self.params))


def counts(cl, request):
    qs = cl.get_queryset(request, exclude_parameters=[PARAM])
    rows = qs.prefetch_related(None).order_by().values("status").annotate(n=Count("pk", distinct=True))
    return {r["status"]: r["n"] for r in rows}


def chips(cl, request):
    """[{row, items: [{key, label, count, href, on, tone, hint}]}] — три ряди: головні, етапи пошуку, осторонь."""
    by_status = counts(cl, request)
    total = sum(by_status.values())
    view = current(cl.params) or ALL
    rows = []
    for key, label, statuses, tone, hint, row in VIEWS:
        n = total if statuses is None else sum(by_status.get(s, 0) for s in statuses)
        if not rows or rows[-1]["row"] != row:
            rows.append({"row": row, "items": []})
        rows[-1]["items"].append({"key": key, "label": label, "count": n, "on": key == view, "tone": tone,
                                  "hint": hint, "href": cl.get_query_string({PARAM: key, STATUS_PARAM: None,
                                                                             "p": None})})
    return rows
