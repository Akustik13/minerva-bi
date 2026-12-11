"""Періоди й підсумки: надходження (кредит), витрати (дебет), результат, категорії, порівняння з попереднім періодом.

Лише з розшифрованих записів у пам'яті (нічого не зберігається). Перекази між своїми рахунками (категорія виду
«переказ») — окремо, у результат не входять. Інші валюти не перераховуються — показуються окремо.
"""
from __future__ import annotations

import calendar
import collections
import datetime as dt
from decimal import Decimal

from . import store

PRESETS = [
    ("this_month", "Цей місяць"), ("last_month", "Минулий місяць"),
    ("this_quarter", "Цей квартал"), ("last_quarter", "Минулий квартал"),
    ("this_year", "Цей рік"), ("last_year", "Минулий рік"),
    ("90d", "Останні 90 днів"), ("12m", "Останні 12 місяців"), ("all", "Увесь час"), ("custom", "Свій період"),
]
MONTHS = ["", "січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"]
ZERO = Decimal("0")


def _month_end(d: dt.date) -> dt.date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _add_months(d: dt.date, n: int) -> dt.date:
    m = d.month - 1 + n
    return dt.date(d.year + m // 12, m % 12 + 1, 1)


def _parse(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def period(preset: str, start=None, end=None, today=None, entries=()):
    """(початок, кінець, назва пресета) — обидві дати включно."""
    today = today or dt.date.today()
    first = today.replace(day=1)
    q0 = dt.date(today.year, (today.month - 1) // 3 * 3 + 1, 1)
    if preset == "custom":
        s, e = _parse(start), _parse(end)
        if s and e:
            return (min(s, e), max(s, e), preset)
        preset = "this_month"
    if preset == "last_month":
        s = _add_months(first, -1)
        return s, _month_end(s), preset
    if preset == "this_quarter":
        return q0, _month_end(_add_months(q0, 2)), preset
    if preset == "last_quarter":
        s = _add_months(q0, -3)
        return s, _month_end(_add_months(s, 2)), preset
    if preset == "this_year":
        return dt.date(today.year, 1, 1), dt.date(today.year, 12, 31), preset
    if preset == "last_year":
        return dt.date(today.year - 1, 1, 1), dt.date(today.year - 1, 12, 31), preset
    if preset == "90d":
        return today - dt.timedelta(days=89), today, preset
    if preset == "12m":
        return _add_months(first, -11), _month_end(today), preset
    if preset == "all":
        dates = [e.date for e in entries if e.date]
        return (min(dates) if dates else first), (max(dates) if dates else today), preset
    return first, _month_end(today), "this_month"


def previous(start: dt.date, end: dt.date):
    """Попередній період тієї ж довжини: цілі місяці → ті самі кілька місяців перед ними, інакше — днями."""
    if start.day == 1 and end == _month_end(end):
        months = (end.year - start.year) * 12 + end.month - start.month + 1
        s = _add_months(start, -months)
        return s, _month_end(_add_months(s, months - 1))
    days = (end - start).days + 1
    return start - dt.timedelta(days=days), start - dt.timedelta(days=1)


def main_currency(entries) -> str:
    counts = collections.Counter(e.currency for e in entries if e.currency)
    return "EUR" if not counts or "EUR" in counts else counts.most_common(1)[0][0]


def in_period(entries, start, end):
    return [e for e in entries if e.date and start <= e.date <= end and e.amount is not None]


def _is_transfer(e, cats) -> bool:
    c = cats.get(e.cat)
    return bool(c and c.kind == "transfer")


def totals(entries, cats, currency: str) -> dict:
    t = {"income": ZERO, "expense": ZERO, "transfer": ZERO, "n": 0}
    for e in entries:
        if e.currency != currency:
            continue
        t["n"] += 1
        if _is_transfer(e, cats):
            t["transfer"] += e.amount
        elif e.amount > 0:
            t["income"] += e.amount
        else:
            t["expense"] += e.amount
    t["result"] = t["income"] + t["expense"]
    return t


def _delta(now: Decimal, before: Decimal):
    if not before:
        return None
    return round((now - before) / abs(before) * 100)


def by_who(entries, who: str):
    """Лише операції з цим «хто» (ім'я так, як у списку; або IBAN)."""
    key = store.who_key(who)
    if not key:
        return list(entries)
    iban = key.replace(" ", "")
    return [e for e in entries
            if store.who_key(store.who(e)) == key or (e.iban and store.norm(e.iban).replace(" ", "") == iban)]


def counterparties(entries, start, end, limit: int = 400) -> list[dict]:
    """Хто траплявся за період — для підказок у полі «Хто»: найбільший оборот першим."""
    seen = {}
    for e in in_period(entries, start, end):
        name = store.who(e)
        b = seen.setdefault(store.who_key(name), {"name": name, "n": 0, "volume": ZERO})
        b["n"] += 1
        b["volume"] += abs(e.amount)
    return sorted(seen.values(), key=lambda b: (-b["volume"], b["name"]))[:limit]


def summary(entries, cats, start, end, who: str = "") -> dict:
    cur = main_currency(entries)
    if who:
        entries = by_who(entries, who)
    rows = in_period(entries, start, end)
    prev_s, prev_e = previous(start, end)
    t = totals(rows, cats, cur)
    p = totals(in_period(entries, prev_s, prev_e), cats, cur)

    by_cat = collections.OrderedDict()
    for e in rows:
        if e.currency != cur:
            continue
        key = e.cat if e.cat in cats else None
        b = by_cat.setdefault(key, {"cat": cats.get(key), "in": ZERO, "out": ZERO, "n": 0})
        b["n"] += 1
        if e.amount > 0:
            b["in"] += e.amount
        else:
            b["out"] += e.amount
    expense_total = abs(t["expense"]) or Decimal("1")
    income_total = t["income"] or Decimal("1")
    cat_rows = []
    for key, b in by_cat.items():
        transfer = bool(b["cat"] and b["cat"].kind == "transfer")
        b.update(key=key, net=b["in"] + b["out"], transfer=transfer,
                 share_out=0 if transfer else round(abs(b["out"]) / expense_total * 100),
                 share_in=0 if transfer else round(b["in"] / income_total * 100))
        cat_rows.append(b)
    order = {c.pk: (c.order, c.name) for c in cats.values()}
    cat_rows.sort(key=lambda b: (b["key"] is None, order.get(b["key"], (0, ""))))

    # графік: по днях, якщо період до 62 днів, інакше по місяцях
    daily = (end - start).days < 62
    buckets = collections.OrderedDict()
    if daily:
        d = start
        while d <= end:
            buckets[d] = {"label": d.strftime("%d.%m"), "in": ZERO, "out": ZERO}
            d += dt.timedelta(days=1)
    else:
        d = start.replace(day=1)
        while d <= end:
            buckets[d] = {"label": f"{MONTHS[d.month]} {d.year % 100:02d}", "in": ZERO, "out": ZERO}
            d = _add_months(d, 1)
    for e in rows:
        if e.currency != cur or _is_transfer(e, cats):
            continue
        key = e.date if daily else e.date.replace(day=1)
        if key in buckets:
            buckets[key]["in" if e.amount > 0 else "out"] += e.amount
    chart = {"labels": [b["label"] for b in buckets.values()],
             "income": [float(b["in"]) for b in buckets.values()],
             "expense": [float(-b["out"]) for b in buckets.values()],
             "result": [float(b["in"] + b["out"]) for b in buckets.values()]}

    who_in, who_out = collections.Counter(), collections.Counter()
    for e in rows:
        if e.currency != cur or _is_transfer(e, cats):
            continue
        (who_in if e.amount > 0 else who_out)[store.who(e)] += e.amount
    other = collections.defaultdict(lambda: {"in": ZERO, "out": ZERO, "n": 0})
    for e in rows:
        if e.currency != cur:
            o = other[e.currency]
            o["n"] += 1
            o["in" if e.amount > 0 else "out"] += e.amount
    return {
        "currency": cur, "start": start, "end": end, "prev_start": prev_s, "prev_end": prev_e,
        "totals": t, "prev": p,
        "delta": {"income": _delta(t["income"], p["income"]), "expense": _delta(abs(t["expense"]), abs(p["expense"])),
                  "result": _delta(t["result"], p["result"])},
        "categories": cat_rows, "chart": chart, "daily": daily,
        "top_in": who_in.most_common(10), "top_out": sorted(who_out.items(), key=lambda kv: kv[1])[:10],
        "other": dict(other), "who": who,
    }
