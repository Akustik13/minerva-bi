"""
suppliers/services/bom_eta.py — ⏱ «Коли буде» для кожного тиражу оцінки BOM (без мережі, зі знімка деталі платформи).

  cell(qty, part, today, own=False) — коли буде кількість, яку купуємо на тираж, на платформі (Mouser, DigiKey,
      JLCPCB) → {kind, days, date (ISO | ""), date_t (дд.мм.рррр), now, rest} або None (не купуємо, деталь не
      знайдена):
        own     — усе беремо з нашого складу Minerva;
        stock   — на складі платформи вистачає: відвантажать одразу;
        order   — бракує, але поставки, що вже їдуть до платформи (Mouser «On Order» з датами), покривають решту:
                  дата останньої потрібної поставки;
        lead    — бракує, а поставок немає або мало: заводський строк виробника (Mouser LeadTime, DigiKey
                  ManufacturerLeadWeeks) від сьогодні — орієнтовно;
        presale — 🟩 JLCPCB: на складі немає, JLCPCB докупить (передзамовлення), строку JLCPCB не дає;
        unknown — бракує, а строку платформа не дала (JLCPCB його не дає ніколи).
      now — скільки є на складі платформи зараз (відвантажать одразу), rest — решта, що прийде пізніше.
  worst(etas) — найпізніше серед кількох (позиції однієї групи в порівнянні) — у тому самому вигляді.
  variant(etas) — коли буде все на тираж: {kind найпізнішої відомої, days, date, date_t, unknown, presale, late}
      або None.
  sort_key(eta) — дні для сортування таблиці (own / stock — 0); невідоме — None (такі рядки в кінці).
  text(eta, lang) / variant_text(v, lang) — коротко для Excel, листа й MCP (uk / de / en).
Строки й дати поставок — на час пошуку цін (estimate.priced_at): «🔄 Перерахувати» оновлює.
"""
from __future__ import annotations

import datetime as dt

KINDS = ("own", "stock", "order", "lead", "presale", "unknown")
KNOWN = ("own", "stock", "order", "lead")


def _day(value):
    try:
        return dt.date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _int(value) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _mk(kind, days, day, now=0, rest=0) -> dict:
    date = day.isoformat() if day else ""
    return {"kind": kind, "days": days, "date": date, "date_t": date_text(date), "now": now, "rest": rest}


def cell(qty, part, today, own=False) -> dict | None:
    if own:
        return _mk("own", 0, today)
    qty = _int(qty)
    part = part or {}
    if qty <= 0 or not part.get("mouser_pn"):
        return None
    stock = _int(part.get("stock"))
    if stock >= qty:
        return _mk("stock", 0, today, qty)
    now, rest = stock, qty - stock
    have = stock
    orders = sorted(((_day(o.get("date")), _int(o.get("qty"))) for o in part.get("on_order") or []
                     if isinstance(o, dict)), key=lambda x: (x[0] is None, x[0] or today))
    for day, q in orders:
        if day is None or q <= 0:
            continue
        have += q
        if have >= qty:
            return _mk("order", max((day - today).days, 0), day, now, rest)
    lead = _int(part.get("lead_days"))
    if lead:
        return _mk("lead", lead, today + dt.timedelta(days=lead), now, rest)
    return _mk("presale" if part.get("presale") else "unknown", None, None, now, rest)


def _rank(e):
    return (e["days"], KINDS.index(e["kind"]))


def worst(etas) -> dict | None:
    live = [e for e in etas if e]
    if not live:
        return None
    known = [e for e in live if e["kind"] in KNOWN]
    if len(known) < len(live):          # невідоме — гірше за будь-яку дату
        return next(e for e in live if e["kind"] not in KNOWN)
    return max(known, key=_rank)


def variant(etas) -> dict | None:
    live = [e for e in etas if e]
    if not live:
        return None
    known = [e for e in live if e["kind"] in KNOWN]
    top = max(known, key=_rank) if known else None
    return {"kind": top["kind"] if top else "unknown", "days": top["days"] if top else None,
            "date": top["date"] if top else "", "date_t": top["date_t"] if top else "",
            "unknown": sum(1 for e in live if e["kind"] == "unknown"),
            "presale": sum(1 for e in live if e["kind"] == "presale"),
            "late": sum(1 for e in live if e["kind"] in ("order", "lead"))}


def sort_key(eta):
    if not eta or eta["kind"] not in KNOWN:
        return None
    return eta["days"] or 0


def date_text(value, lang="uk") -> str:
    d = _day(value)
    if not d:
        return ""
    return d.isoformat() if lang == "en" else d.strftime("%d.%m.%Y")


WORDS = {
    "uk": {"own": "наш склад", "stock": "зі складу", "order": "поставка до {date}",
           "lead": "~{days} дн. (до ~{date})", "presale": "передзамовлення", "unknown": "строк невідомий",
           "part": "{now} шт одразу, решта {rest} — {when}",
           "v_stock": "усе є на складі — одразу", "v_order": "усе буде до {date}", "v_lead": "усе буде ~ до {date}",
           "v_rest_stock": "решта — зі складу одразу", "v_rest": "решта буде до {date}",
           "v_unknown": "строк невідомий: {n} поз.", "v_presale": "передзамовлення: {n} поз."},
    "de": {"own": "eigenes Lager", "stock": "ab Lager", "order": "Lieferung bis {date}",
           "lead": "ca. {days} Tage (bis ca. {date})", "presale": "Vorbestellung", "unknown": "Lieferzeit unbekannt",
           "part": "{now} Stk sofort, Rest {rest} – {when}",
           "v_stock": "alles ab Lager – sofort", "v_order": "alles bis {date}", "v_lead": "alles bis ca. {date}",
           "v_rest_stock": "Rest ab Lager – sofort", "v_rest": "Rest bis {date}",
           "v_unknown": "Lieferzeit unbekannt: {n} Pos.", "v_presale": "Vorbestellung: {n} Pos."},
    "en": {"own": "own stock", "stock": "from stock", "order": "delivery by {date}",
           "lead": "~{days} days (by ~{date})", "presale": "pre-order", "unknown": "lead time unknown",
           "part": "{now} pcs now, the remaining {rest} – {when}",
           "v_stock": "everything in stock – ships now", "v_order": "everything by {date}",
           "v_lead": "everything by ~{date}", "v_rest_stock": "the rest from stock – ships now",
           "v_rest": "the rest by {date}", "v_unknown": "lead time unknown: {n} lines",
           "v_presale": "pre-order: {n} lines"},
}


def _words(lang):
    return WORDS.get(lang) or WORDS["uk"]


def text(eta, lang="uk") -> str:
    if not eta:
        return ""
    w = _words(lang)
    when = w[eta["kind"]].format(days=eta["days"], date=date_text(eta["date"], lang))
    if eta["kind"] in ("order", "lead", "presale", "unknown") and eta.get("now") and eta.get("rest"):
        return w["part"].format(now=eta["now"], rest=eta["rest"], when=when)
    return when


def variant_text(v, lang="uk") -> str:
    if not v:
        return ""
    w = _words(lang)
    gaps = v["unknown"] or v["presale"]
    d = date_text(v["date"], lang)
    if v["kind"] in ("own", "stock"):
        out = [w["v_rest_stock"] if gaps else w["v_stock"]]
    elif v["kind"] == "order":
        out = [(w["v_rest"] if gaps else w["v_order"]).format(date=d)]
    elif v["kind"] == "lead":
        out = [(w["v_rest"].replace("{date}", "~{date}") if gaps else w["v_lead"]).format(date=d)]
    else:
        out = []
    if v["unknown"]:
        out.append(w["v_unknown"].format(n=v["unknown"]))
    if v["presale"]:
        out.append(w["v_presale"].format(n=v["presale"]))
    return "; ".join(out)
