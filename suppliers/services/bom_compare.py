"""
suppliers/services/bom_compare.py — ⚖️ порівняння двох оцінок BOM: «було» A → «стало» B.

  compare(a, b, boards=None) — без мережі, зі збережених цін Mouser: обидві оцінки рахуються bom.plan() на тих самих
                               тиражах (кожна — зі своїми налаштуваннями: запас, наш склад, ступені ціни) → позиції
                               парами, що змінилось, сума кожного тиражу A і B, різниця й звідки вона;
  default_boards(a, b)       — тиражі за замовчуванням: спершу спільні, потім решта (до bom.MAX_BOARDS);
  text(result)               — те саме коротким текстом (агент / MCP);
  xlsx(result)               — таблиця в Excel; file_name(a, b) — назва файлу.

Пари позицій:
  1) той самий MPN (нормалізовано: без пробілів і регістру; без MPN — деталь Mouser, товар Minerva, опис); кілька
     позицій з тим самим ключем в одній оцінці — разом (кількість і позначення додаються);
  2) решта — за спільними позначеннями (R1, C2…; «R1-R4» розгортається): інша деталь на тому самому місці → 🔁 замінено;
  3) що лишилось — ➕ додано (лише в B) / ➖ прибрано (лише в A).
Що змінилось (kind, одне на рядок, у такому порядку): added, removed, replaced, qty (кількість на плату або «не
купувати»), part (той самий MPN — інша деталь Mouser), price (лише сума), same.
Валюти різні — суми B перераховуються у валюту A за fx_rate(): «Курси валют» Minerva (offers.pricing.fx) → «Курс для
cін DigiKey», якщо там свій або онлайн (bots.services.dk_prices.fx) → онлайн-курс ЄЦБ (core.fx_online, кеш кілька
годин; ONLINE); курсу немає ніде — без різниці.

Різні платформи (A — Mouser, B — DigiKey, той самий BOM: BomEstimate.batch) — `cross`: позиції без MPN зіставляються
не за номером деталі платформи (він різний), «🔀 Інша деталь» не буває; у кожній комірці тиражу `cheaper` a | b —
де позиція дешевша (лише повністю з ціною з обох боків, інакше — там, де ціна є); у підсумку тиражу `mix` — «кожну
там, де дешевше»: сума, скільки позицій на кожній платформі, без ціни на обох, економія проти «все на A / все на B»;
`pick_lines(res, side, boards)` — позиції цієї сторони, які брати на ній (файл для сайту лише з ними).
"""
from __future__ import annotations

import copy
import re
from decimal import ROUND_HALF_UP, Decimal

from suppliers.services import bom, platforms
from suppliers.services.mouser import norm

ZERO = Decimal("0")
CENT = Decimal("0.01")
KINDS = ("added", "removed", "replaced", "qty", "part", "price", "same")
KIND_LABELS = {"added": "➕ Додано", "removed": "➖ Прибрано", "replaced": "🔁 Замінено", "qty": "🔢 Кількість",
               "part": "🔀 Інша деталь Mouser", "price": "💲 Лише ціна", "same": "= Без змін"}
KIND_HELP = {"added": "Позиція є лише в B", "removed": "Позиція є лише в A",
             "replaced": "На тих самих позначеннях — інший MPN",
             "qty": "Інша кількість на плату або «не купувати»",
             "part": "Той самий MPN, але інша деталь Mouser (котушка / стрічка, інший номер)",
             "price": "Та сама деталь і кількість — інша сума (ціна Mouser, наш склад, запас, ступінь ціни)",
             "same": "Нічого не змінилось"}
REFS_MAX = 2000
_RANGE_RE = re.compile(r"^([A-Za-z]+)(\d+)-(?:([A-Za-z]+))?(\d+)$")


class CompareError(Exception):
    pass


ONLINE = True                      # тести вимикають онлайн-курс ЄЦБ


def fx_rate(src, dst) -> tuple:
    """(курс 1 src = N dst | None, звідки)."""
    src, dst = str(src or "").upper(), str(dst or "").upper()
    if not src or not dst or src == dst:
        return Decimal(1), ""
    from offers.pricing import fx
    r = fx(src, dst)
    if r:
        return r, "«Курси валют» Minerva"
    try:
        from bots.services import dk_prices
        s = dk_prices.settings()
        if s.fx_source != s.FX_RATES:
            r = dk_prices.fx(src, dst, s)
            if r:
                return r, "«Курс для цін DigiKey»"
    except Exception:  # noqa: BLE001 — без налаштувань DigiKey
        r = None
    if ONLINE:
        from core import fx_online
        data = fx_online.latest()
        r = fx_online.cross(data, src, dst)
        if r:
            return r, f"онлайн-курс ЄЦБ від {(data or {}).get('date', '')}".strip()
    return None, ""


def refs_set(text) -> set:
    """«R1, R2-R4 C5» → {R1, R2, R3, R4, C5} (діапазон — до 500 позначень)."""
    out = set()
    for part in re.split(r"[,;\s]+", str(text or "").upper()):
        if not part:
            continue
        m = _RANGE_RE.match(part)
        if m and (not m.group(3) or m.group(3) == m.group(1)) and 0 <= int(m.group(4)) - int(m.group(2)) <= 500:
            for n in range(int(m.group(2)), int(m.group(4)) + 1):
                out.add(f"{m.group(1)}{n}")
        else:
            out.add(part)
        if len(out) > REFS_MAX:
            break
    return out


def key_of(line, cross=False) -> str:
    """Ключ пари позицій; cross (різні платформи) — без номера деталі платформи (у Mouser і DigiKey він різний)."""
    p = line.part or {}
    k = norm(line.mpn) or norm(p.get("mpn"))
    if k:
        return "mpn:" + k
    k = "" if cross else (norm(line.mouser_pn) or norm(p.get("mouser_pn")) or norm(line.mouser_hint))
    if k:
        return "mouser:" + k
    if line.product_id:
        return f"product:{line.product_id}"
    d = " ".join((line.description or "").lower().split())
    return ("desc:" + d) if d else f"line:{line.pk}"


def default_boards(a, b) -> list:
    ra, rb = bom.parse_boards(a.boards), bom.parse_boards(b.boards)
    common = [x for x in ra if x in rb]
    rest = sorted(set(ra) ^ set(rb))
    return sorted((common + rest)[:bom.MAX_BOARDS])


def _plan(est, boards):
    e = copy.copy(est)
    e.boards = ", ".join(str(x) for x in boards)
    return bom.plan(e, save=False)


def _group(plan, cross=False) -> tuple:
    """{ключ: сторона} і порядок ключів — зі збереженням порядку позицій."""
    groups, order = {}, []
    for r in plan["rows"]:
        ln = r["line"]
        k = key_of(ln, cross)
        g = groups.get(k)
        if g is None:
            g = groups[k] = {"key": k, "rows": []}
            order.append(k)
        g["rows"].append(r)
    for g in groups.values():
        _side(g)
    return groups, order


def _swap(rows):
    """🔁 Що купуємо замість оригіналу з BOM (mouser_alt.substitute) — перша така позиція групи або None."""
    from suppliers.services import mouser_alt
    for r in rows:
        if not r["line"].skip:
            sw = mouser_alt.substitute(r["line"], r["part"] or {})
            if sw:
                return sw
    return None


def _side(g):
    rows = g["rows"]
    lines = [r["line"] for r in rows]
    first = lines[0]
    part = next((r["part"] for r in rows if (r["part"] or {}).get("mouser_pn")), rows[0]["part"] or {})
    refs_text = ", ".join(x for x in (ln.refs.strip() for ln in lines) if x)
    live = [ln for ln in lines if not ln.skip]
    g.update({
        "pos": min(ln.position for ln in lines), "line_ids": [ln.pk for ln in lines],
        "mpn": next((ln.mpn for ln in lines if ln.mpn), "") or part.get("mpn") or "",
        "manufacturer": next((ln.manufacturer for ln in lines if ln.manufacturer), "") or part.get("manufacturer") or "",
        "description": next((ln.description for ln in lines if ln.description), "") or part.get("description") or "",
        "refs": refs_text, "refs_set": refs_set(refs_text),
        "qty_per": sum((Decimal(ln.qty_per) for ln in live), ZERO), "skip": not live,
        "mouser": sorted({(r["part"] or {}).get("mouser_pn") for r in rows if (r["part"] or {}).get("mouser_pn")
                          and not r["line"].skip}),
        "part": part, "image": bom.image_url(part), "url": part.get("url") or "",
        "product": first.product if first.product_id else None,
        "swap": _swap(rows),
    })
    from suppliers.services import bom_eta
    cells = []
    for i in range(len(rows[0]["cells"])):
        total, missing, qty, units, states = ZERO, 0, 0, set(), set()
        for r in rows:
            c = r["cells"][i]
            st = c.get("state")
            states.add(st)
            if st in ("skip", "stock"):
                continue
            if c.get("total") is None:
                missing += 1
                continue
            total += c["total"]
            qty += int(c.get("qty") or 0)
            if c.get("unit") is not None:
                units.add(c["unit"])
        cells.append({"total": total, "missing": missing, "qty": qty, "states": states,
                      "unit": units.pop() if len(units) == 1 else None,
                      "from_stock": sum(int(r["cells"][i].get("from_stock") or 0) for r in rows),
                      "eta": bom_eta.worst(r["cells"][i].get("eta") for r in rows)})
    g["cells"] = cells


def _pair_by_refs(left_a, left_b, ga, gb) -> list:
    pairs = []
    cands = []
    for ka in left_a:
        ra = ga[ka]["refs_set"]
        if not ra:
            continue
        for kb in left_b:
            n = len(ra & gb[kb]["refs_set"])
            if n:
                cands.append((-n, ga[ka]["pos"], gb[kb]["pos"], ka, kb))
    used_a, used_b = set(), set()
    for _n, _pa, _pb, ka, kb in sorted(cands):
        if ka in used_a or kb in used_b:
            continue
        used_a.add(ka)
        used_b.add(kb)
        pairs.append((ka, kb))
    return pairs


def _q(value) -> str:
    d = Decimal(value)
    return f"{d.normalize():f}" if d != d.to_integral() else str(int(d))


def _flags(a, b, names=("Mouser", "Mouser")) -> list:
    out = []
    if a and b:
        if a["skip"] != b["skip"]:
            out.append("🚫 у B не купуємо" if b["skip"] else "✓ у B знову купуємо")
        elif a["qty_per"] != b["qty_per"]:
            out.append(f"на 1 плату {_q(a['qty_per'])} → {_q(b['qty_per'])}")
        if norm(a["mpn"]) != norm(b["mpn"]):
            out.append(f"MPN {a['mpn'] or '—'} → {b['mpn'] or '—'}")
        elif (a["manufacturer"] and b["manufacturer"]
              and a["manufacturer"].strip().lower() != b["manufacturer"].strip().lower()):
            out.append(f"виробник {a['manufacturer']} → {b['manufacturer']}")
        if names[0] == names[1] and a["mouser"] != b["mouser"] and not (a["skip"] or b["skip"]):
            out.append(f"{names[0]} {', '.join(a['mouser']) or '—'} → {', '.join(b['mouser']) or '—'}")
        plus, minus = b["refs_set"] - a["refs_set"], a["refs_set"] - b["refs_set"]
        if plus:
            out.append("позначення + " + ", ".join(sorted(plus, key=_ref_sort)[:12]) + ("…" if len(plus) > 12 else ""))
        if minus:
            out.append("позначення − " + ", ".join(sorted(minus, key=_ref_sort)[:12]) + ("…" if len(minus) > 12 else ""))
    return out


def _ref_sort(r):
    m = re.match(r"^([A-Z]+)(\d+)$", r)
    return (m.group(1), int(m.group(2))) if m else (r, 0)


def _kind(a, b, cells, cross=False) -> str:
    if a is None:
        return "added"
    if b is None:
        return "removed"
    if a["key"] != b["key"]:
        return "replaced"
    if a["skip"] != b["skip"] or a["qty_per"] != b["qty_per"]:
        return "qty"
    if not cross and a["mouser"] != b["mouser"]:
        return "part"
    if any(c["diff"] not in (None, ZERO) for c in cells) or any(
            (c["a_missing"] != c["b_missing"]) for c in cells):
        return "price"
    return "same"


def _priced(cell, total) -> bool:
    """Сторона комірки повністю з ціною (не «не купувати», не лише зі складу, без «✗ без ціни»)."""
    return bool(cell) and total is not None and not cell["missing"] and not (cell["states"] <= {"skip", "stock"})


def _cheaper(c) -> str | None:
    """a | b — де позиція дешевша для тиражу (або де лише є ціна); однаково / нема з чим — None."""
    pa, pb = _priced(c["a"], c["a_total"]), _priced(c["b"], c["b_total"])
    if pa and pb:
        if c["a_total"] == c["b_total"]:
            return None
        return "a" if c["a_total"] < c["b_total"] else "b"
    return "a" if pa else ("b" if pb else None)


def _mix(rows, i, total_a, total_b, rate=Decimal(1)) -> dict:
    """«Кожну там, де дешевше» для тиражу i. Позиції B — у валюті B і перераховуються разом (як сума B), щоб
    округлення кожної позиції не давало «економії» −0,01."""
    s, raw_b, n_a, n_b, none = ZERO, ZERO, 0, 0, 0
    for r in rows:
        c = r["cells"][i]
        pick = c.get("cheaper")
        pa, pb = _priced(c["a"], c["a_total"]), _priced(c["b"], c["b_total"])
        if pick == "a" or (pick is None and pa):  # однакова ціна — на A (так само pick_lines)
            s += c["a_total"]
            n_a += 1
        elif pick == "b" or (pick is None and pb):
            raw_b += c["b"]["total"]
            n_b += 1
        elif (c["a"] or c["b"]) and not ({*((c["a"] or {}).get("states") or ()),
                                          *((c["b"] or {}).get("states") or ())} <= {"skip", "stock"}):
            none += 1
    s += (raw_b * rate).quantize(CENT, ROUND_HALF_UP)
    return {"total": s, "a": n_a, "b": n_b, "missing": none,
            "save_a": (total_a - s) if total_a is not None else None,
            "save_b": (total_b - s) if total_b is not None else None}


def pick_lines(res, side, boards) -> list:
    """pk позицій сторони side (a | b), які в «кожну там, де дешевше» беремо на ній, для тиражу boards."""
    if boards not in res["boards"]:
        raise CompareError(f"Тиражу {boards} немає в порівнянні.")
    i = res["boards"].index(boards)
    out = []
    for r in res["rows"]:
        c, s = r["cells"][i], r[side]
        if not s:
            continue
        pick = c.get("cheaper")
        mine = _priced(c[side], c[f"{side}_total"])
        other = "b" if side == "a" else "a"
        if pick == side or (pick is None and mine and (side == "a" or not _priced(c[other], c[f"{other}_total"]))):
            out += s["line_ids"]
    return out


def compare(a, b, boards=None) -> dict:
    """Див. опис модуля. boards — список тиражів (None — default_boards)."""
    if a.pk == b.pk:
        raise CompareError("Виберіть дві різні оцінки BOM.")
    plat_a, plat_b = platforms.clean(a.platform), platforms.clean(b.platform)
    cross = plat_a != plat_b
    names = (platforms.name(plat_a), platforms.name(plat_b))
    runs = bom.parse_boards(", ".join(str(x) for x in boards)) if boards else default_boards(a, b)
    pa, pb = _plan(a, runs), _plan(b, runs)
    cur_a, cur_b = pa["currency"] or pb["currency"], pb["currency"] or pa["currency"]
    rate, rate_note = Decimal(1), ""
    if cur_a and cur_b and cur_a.upper() != cur_b.upper():
        rate, src = fx_rate(cur_b, cur_a)
        rate_note = (f"Суми B перераховано з {cur_b} у {cur_a} за курсом {rate:.4f} ({src})." if rate
                     else f"A — у {cur_a}, B — у {cur_b}, курсу немає ні в «Курсах валют», ні онлайн: різницю не "
                          f"пораховано.")
    ga, order_a = _group(pa, cross)
    gb, order_b = _group(pb, cross)
    pairs = [(k, k) for k in order_a if k in gb]
    left_a = [k for k in order_a if k not in gb]
    left_b = [k for k in order_b if k not in ga]
    by_refs = _pair_by_refs(left_a, left_b, ga, gb)
    pairs += by_refs
    paired_a = {x for x, _ in pairs}
    paired_b = {y for _, y in pairs}
    pairs += [(k, None) for k in order_a if k not in paired_a]
    pairs += [(None, k) for k in order_b if k not in paired_b]

    labels = {k: (platforms.relabel(v, plat_a) if not cross else v) for k, v in KIND_LABELS.items()}
    rows = []
    for ka, kb in pairs:
        sa, sb = (ga[ka] if ka else None), (gb[kb] if kb else None)
        cells = []
        for i, n in enumerate(runs):
            ca, cb = (sa["cells"][i] if sa else None), (sb["cells"][i] if sb else None)
            ta = ca["total"] if ca else ZERO
            tb = (cb["total"] * rate).quantize(CENT, ROUND_HALF_UP) if (cb and rate) else (ZERO if not cb else None)
            cells.append({"boards": n, "a": ca, "b": cb, "a_total": ta if ca else None, "b_total": tb if cb else None,
                          "diff": (tb - ta) if tb is not None else None,
                          "a_missing": ca["missing"] if ca else 0, "b_missing": cb["missing"] if cb else 0})
        if cross:
            for c in cells:
                c["cheaper"] = _cheaper(c)
        kind = _kind(sa, sb, cells, cross)
        rows.append({"kind": kind, "label": labels[kind], "a": sa, "b": sb, "cells": cells,
                     "flags": _flags(sa, sb, names), "pos_a": sa["pos"] if sa else None,
                     "pos_b": sb["pos"] if sb else None,
                     "image": (sb or sa)["image"] or (sa or {}).get("image") or "",
                     "url": (sb or sa)["url"] or (sa or {}).get("url") or ""})
    rows.sort(key=lambda r: (r["pos_a"] if r["pos_a"] is not None else 10 ** 9,
                             r["pos_b"] if r["pos_b"] is not None else 10 ** 9))

    totals = []
    for i, n in enumerate(runs):
        va, vb = pa["variants"][i], pb["variants"][i]
        ta = va["total"]
        tb = (vb["total"] * rate).quantize(CENT, ROUND_HALF_UP) if rate else None
        diff = (tb - ta) if tb is not None else None
        by_kind = {k: ZERO for k in KINDS if k != "same"}
        for r in rows:
            d = r["cells"][i]["diff"]
            if d and r["kind"] in by_kind:
                by_kind[r["kind"]] += d
        totals.append({
            "boards": n, "a": ta, "b": tb, "diff": diff,
            "pct": (diff / ta * 100).quantize(Decimal("0.1"), ROUND_HALF_UP) if (diff is not None and ta) else None,
            "a_per_board": (ta / n).quantize(Decimal("0.0001"), ROUND_HALF_UP),
            "b_per_board": (tb / n).quantize(Decimal("0.0001"), ROUND_HALF_UP) if tb is not None else None,
            "a_missing": va["missing"], "b_missing": vb["missing"], "a_short": va["short"], "b_short": vb["short"],
            "a_lead": va["lead_days"], "b_lead": vb["lead_days"], "a_eta": va.get("eta"), "b_eta": vb.get("eta"),
            "by_kind": [(k, v) for k, v in by_kind.items() if v],
            "mix": _mix(rows, i, ta, tb, rate) if (cross and rate) else None,    # без курсу — не порівнюємо
        })
    counts = {k: 0 for k in KINDS}
    for r in rows:
        counts[r["kind"]] += 1
    return {"a": a, "b": b, "boards": runs, "currency": cur_a or cur_b, "currency_b": cur_b, "rate": rate,
            "rate_note": rate_note, "rows": rows, "totals": totals, "counts": counts, "labels": labels,
            "matched_by_refs": len(by_refs), "cross": cross, "platform_a": plat_a, "platform_b": plat_b,
            "name_a": names[0], "name_b": names[1],
            "icon_a": platforms.ICONS[plat_a], "icon_b": platforms.ICONS[plat_b],
            "lines_a": len(pa["rows"]), "lines_b": len(pb["rows"])}


# ── Текст і Excel ─────────────────────────────────────────────────────────────

def _m(value) -> str:
    if value is None:
        return "—"
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",")


def _signed(value) -> str:
    if value is None:
        return "—"
    return ("+" if value > 0 else "") + _m(value)


def text(res, limit=60) -> str:
    a, b, cur = res["a"], res["b"], res["currency"]
    labels = res.get("labels") or KIND_LABELS
    if res.get("cross"):
        out = [f"A #{a.pk} {a.name} — {res['name_a']} ({res['lines_a']} позицій) ↔ B #{b.pk} {b.name} — "
               f"{res['name_b']} ({res['lines_b']} позицій)"]
    else:
        out = [f"A #{a.pk} {a.name} ({res['lines_a']} позицій) → B #{b.pk} {b.name} ({res['lines_b']} позицій)"]
    if res["rate_note"]:
        out.append(res["rate_note"])
    for t in res["totals"]:
        line = (f"{t['boards']} шт: A {_m(t['a'])} → B {_m(t['b'])} {cur} · різниця {_signed(t['diff'])}"
                + (f" ({'+' if t['pct'] > 0 else ''}{t['pct']} %)" if t["pct"] is not None else ""))
        if t["by_kind"]:
            line += " · з них " + ", ".join(f"{labels[k]} {_signed(v)}" for k, v in t["by_kind"])
        mx = t.get("mix")
        if mx:
            line += (f" · кожну там, де дешевше: {_m(mx['total'])} {cur} ({res['name_a']} {mx['a']} поз., "
                     f"{res['name_b']} {mx['b']} поз." + (f", без ціни {mx['missing']}" if mx["missing"] else "")
                     + f"; економія проти «все на {res['name_a']}» {_m(mx['save_a'])}"
                     + (f", проти «все на {res['name_b']}» {_m(mx['save_b'])}" if mx["save_b"] is not None else "")
                     + ")")
        miss = []
        if t["a_missing"]:
            miss.append(f"A без ціни {t['a_missing']}")
        if t["b_missing"]:
            miss.append(f"B без ціни {t['b_missing']}")
        out.append(line + (f" · {', '.join(miss)}" if miss else ""))
    out.append("Позиції: " + ", ".join(f"{labels[k]} {n}" for k, n in res["counts"].items() if n))
    shown = 0
    for r in res["rows"]:
        if r["kind"] == "same":
            continue
        if shown >= limit:
            out.append(f"… ще {sum(1 for x in res['rows'] if x['kind'] != 'same') - shown}")
            break
        shown += 1
        sa, sb = r["a"], r["b"]
        who = (f"A{sa['pos']} {sa['refs'][:40] or '—'} {sa['mpn'] or sa['description'][:40]}" if sa else "—") + " → " + \
              (f"B{sb['pos']} {sb['refs'][:40] or '—'} {sb['mpn'] or sb['description'][:40]}" if sb else "—")
        money = "; ".join(f"{c['boards']} шт {_signed(c['diff'])}"
                          + (f" (дешевше {res['name_' + c['cheaper']]})" if c.get("cheaper") else "")
                          for c in r["cells"] if c["diff"])
        out.append(f"{r['label']}: {who}" + (f" · {'; '.join(r['flags'])}" if r["flags"] else "")
                   + (f" · {money}" if money else ""))
    return "\n".join(out)


def _stem(est, limit=50) -> str:
    s = bom._UNSAFE_NAME_RE.sub("_", est.name or "").strip("._-")[:limit].strip("._-")
    return re.sub(r"_{2,}", "_", s) or f"BOM-{est.pk}"


def file_name(a, b) -> str:
    return f"Compare_{_stem(a)}_vs_{_stem(b)}.xlsx"


def xlsx(res) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    a, b, cur = res["a"], res["b"], res["currency"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Порівняння"
    if res.get("cross"):
        ws.append([f"A: {a.name} — {res['name_a']}", "", "", f"B: {b.name} — {res['name_b']}"])
    else:
        ws.append([f"A: {a.name}", "", "", f"B: {b.name}"])
    ws.append([res["rate_note"]] if res["rate_note"] else [])
    na, nb = res.get("name_a", "Mouser"), res.get("name_b", "Mouser")
    head = ["Що змінилось", "Деталі", "№ A", "Позначення A", "MPN A", "На 1 A", f"{na} A", "№ B", "Позначення B",
            "MPN B", "На 1 B", f"{nb} B", "Виробник", "Опис"]
    per = 4 if res.get("cross") else 3
    for n in res["boards"]:
        head += [f"{n} шт: A, {cur}", f"{n} шт: B, {cur}", f"{n} шт: різниця"]
        if res.get("cross"):
            head.append(f"{n} шт: дешевше")
    ws.append(head)
    hr = ws.max_row
    for c in ws[hr]:
        c.font = Font(bold=True)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    fills = {"added": "E8F5E9", "removed": "FFEBEE", "replaced": "FFF8E1", "qty": "E3F2FD", "part": "F3E5F5",
             "price": "FAFAFA"}
    for r in res["rows"]:
        sa, sb = r["a"] or {}, r["b"] or {}
        row = [r["label"], "; ".join(r["flags"]),
               sa.get("pos"), sa.get("refs", ""), sa.get("mpn", ""), float(sa["qty_per"]) if sa else None,
               ", ".join(sa.get("mouser") or []),
               sb.get("pos"), sb.get("refs", ""), sb.get("mpn", ""), float(sb["qty_per"]) if sb else None,
               ", ".join(sb.get("mouser") or []),
               (sb or sa).get("manufacturer", ""), ((sb or sa).get("description") or "")[:200]]
        for c in r["cells"]:
            row += [float(c["a_total"]) if c["a_total"] is not None else None,
                    float(c["b_total"]) if c["b_total"] is not None else None,
                    float(c["diff"]) if c["diff"] is not None else None]
            if res.get("cross"):
                row.append(res["name_" + c["cheaper"]] if c.get("cheaper") else "")
        ws.append(row)
        if r["kind"] in fills:
            fill = PatternFill("solid", fgColor=fills[r["kind"]])
            for c in ws[ws.max_row][:2]:
                c.fill = fill
    first_money = len(head) - per * len(res["boards"]) + 1
    for i in range(first_money, len(head) + 1):
        if per == 4 and (i - first_money) % 4 == 3:
            continue
        for (c,) in ws.iter_rows(min_row=hr + 1, min_col=i, max_col=i):
            c.number_format = '#,##0.00;[Red]-#,##0.00'
    ws.append([])
    ws.append(["Тираж", f"A, {cur}", f"B, {cur}", "Різниця", "%", "За 1 шт A", "За 1 шт B", "A без ціни",
               "B без ціни", "Звідки різниця"]
              + ([f"Кожну там, де дешевше, {cur}", f"Позицій на {na}", f"Позицій на {nb}", "Без ціни на обох",
                  f"Економія проти «все на {na}»", f"Економія проти «все на {nb}»"] if res.get("cross") else []))
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for t in res["totals"]:
        ws.append([t["boards"], float(t["a"]), float(t["b"]) if t["b"] is not None else None,
                   float(t["diff"]) if t["diff"] is not None else None,
                   float(t["pct"]) if t["pct"] is not None else None, float(t["a_per_board"]),
                   float(t["b_per_board"]) if t["b_per_board"] is not None else None, t["a_missing"], t["b_missing"],
                   ", ".join(f"{(res.get('labels') or KIND_LABELS)[k]} {_signed(v)}" for k, v in t["by_kind"])]
                  + ([float(t["mix"]["total"]), t["mix"]["a"], t["mix"]["b"], t["mix"]["missing"],
                      float(t["mix"]["save_a"]) if t["mix"]["save_a"] is not None else None,
                      float(t["mix"]["save_b"]) if t["mix"]["save_b"] is not None else None]
                     if t.get("mix") else []))
    widths = [18, 34, 5, 18, 22, 7, 20, 5, 18, 22, 7, 20, 16, 40] + [13] * (per * len(res["boards"]))
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=hr + 1, column=3)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
