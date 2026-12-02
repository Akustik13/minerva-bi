"""📍 Як виглядає склад (Location): значок і колір — свої або типу складу, код — сам з назви, мітка для списків.

  TYPE_LOOK              — значок і колір кожного типу складу (поле порожнє — береться звідси);
  look(loc)              — (значок, колір) складу; badge(loc) — мітка «🟩 PCB» на кольорі складу (як бейдж категорії:
                           білий або чорний текст — category_badges.text_color);
  info() / badge_code()  — мітка за кодом складу без запиту на рядок (усі склади одним запитом, кеш TTL секунд,
                           збереження / видалення складу його скидає — inventory/signals.py);
  make_code(name, type)  — код з назви: транслітерація, великі латинські, «-» між словами, ≤ CODE_MAX, без повтору
                           («Плати» → PLATY, «Склад компонентів» → SKLAD-KOMPONENTIV; та сама назва — PLATY-2);
                           порожня назва — код типу (PCB, COMP, FIN, LOC). Те саме в JS картки складу (підказка).
Палітри значків і кольорів — inventory/category_badges.py (ті самі, що в категоріях товарів).
"""
import re
import time

from django.utils.html import format_html

from . import category_badges as cb

# тип складу → (значок, колір); ключі — Location.LocationType
TYPE_LOOK = {
    "finished": ("🏭", "#2e7d32"),
    "components": ("🔧", "#1565c0"),
    "pcb": ("🟩", "#00897b"),
    "other": ("📦", "#6d4c41"),
}
TYPE_CODE = {"finished": "FIN", "components": "COMP", "pcb": "PCB", "other": "LOC"}
CODE_MAX = 20                      # код з назви — не довше (поле до 50; довгий код незручний у списках)
TTL = 30                           # секунд кеш міток за кодом (інший процес gunicorn побачить зміну не пізніше)

# українська (і російська) → латиниця; так само — LOC_TRANSLIT у admin/inventory/location/change_form.html
TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ye", "ж": "zh", "з": "z",
    "и": "y", "і": "i", "ї": "yi", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "shch", "ь": "", "ю": "yu", "я": "ya", "ы": "y", "э": "e", "ё": "yo", "ъ": "", "'": "", "’": "",
    "ʼ": "",
}

_cache = {"at": 0.0, "map": None}


def look(loc) -> tuple:
    """(значок, колір) складу: свої, а порожні — типу складу."""
    t_icon, t_color = TYPE_LOOK.get(getattr(loc, "location_type", "") or "", TYPE_LOOK["other"])
    icon = cb.clean_icon(getattr(loc, "icon", "") or "") or t_icon
    color = cb.clean_color(getattr(loc, "color", "") or "") or t_color
    return icon, color


def _title(loc) -> str:
    parts = [p for p in (loc.name if loc.name != loc.code else "", loc.get_location_type_display()) if p]
    return " · ".join(parts)


def badge(loc, name=False):
    """Мітка складу «🟩 PCB» (name=True — «🟩 PCB · Плати») на кольорі складу; підказка — назва й тип."""
    if loc is None:
        return "—"
    icon, color = look(loc)
    text = f"{loc.code} · {loc.name}" if name and loc.name and loc.name != loc.code else loc.code
    return cb.badge(text, color, icon, title=_title(loc))


def info() -> dict:
    """{код: {code, name, icon, color, type, title}} усіх складів — кеш TTL секунд."""
    now = time.monotonic()
    if _cache["map"] is None or now - _cache["at"] > TTL:
        from .models import Location
        out = {}
        for loc in Location.objects.all():
            icon, color = look(loc)
            out[loc.code] = {"code": loc.code, "name": loc.name, "icon": icon, "color": color,
                             "type": loc.location_type, "title": _title(loc), "pk": loc.pk}
        _cache.update(at=now, map=out)
    return _cache["map"]


def forget():
    """Склад змінено / видалено — мітки за кодом перечитуються (сигнал)."""
    _cache.update(at=0.0, map=None)


def badge_code(code, name=""):
    """Мітка за кодом складу (з info()); невідомий код — просто текстом."""
    if not code:
        return "—"
    i = info().get(code)
    if i is None:
        return format_html('<span translate="no">{}</span>', code)
    text = f"{code} · {i['name']}" if name and i["name"] and i["name"] != code else code
    return cb.badge(text, i["color"], i["icon"], title=i["title"])


def label(loc) -> str:
    """Текст для <option>: «🟩 PCB · Плати» (у списках вибору кольору немає — лише значок)."""
    icon, _c = look(loc)
    tail = f" · {loc.name}" if loc.name and loc.name != loc.code else ""
    return f"{icon} {loc.code}{tail}"


def slug(text) -> str:
    """«Склад компонентів» → «SKLAD-KOMPONENTIV» (≤ CODE_MAX, обрізано по слову)."""
    low = "".join(TRANSLIT.get(ch, ch) for ch in (text or "").strip().lower())
    words = [w for w in re.split(r"[^a-z0-9]+", low) if w]
    out = ""
    for w in words:
        nxt = f"{out}-{w}" if out else w
        if len(nxt) > CODE_MAX:
            if not out:
                out = w[:CODE_MAX]
            break
        out = nxt
    return out.upper()


def make_code(name="", location_type="", exclude_pk=None) -> str:
    """Вільний код складу з назви (або типу): «PLATY», зайнятий — «PLATY-2», «PLATY-3»…"""
    from .models import Location
    base = slug(name) or TYPE_CODE.get(location_type or "", "LOC")
    qs = Location.objects.all()
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    code, n = base, 2
    while qs.filter(code__iexact=code).exists():
        code = f"{base[:CODE_MAX - len(str(n)) - 1]}-{n}"
        n += 1
    return code
