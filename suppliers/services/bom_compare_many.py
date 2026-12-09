"""
suppliers/services/bom_compare_many.py — ⚖️ той самий BOM на кількох платформах разом (🟦 Mouser, 🟥 DigiKey,
🟩 JLCPCB — 2 або 3 оцінки): де дешевше кожна позиція й увесь тираж, «кожну там, де дешевше».

  compare(ests, boards=None, currency="") — без мережі до платформ, зі збережених цін (bom.plan кожної оцінки на тих
      самих тиражах, кожна — зі своїми налаштуваннями). Валюта порівняння — currency (одна з валют оцінок або валюта
      Minerva), інакше валюта першої оцінки; суми інших перераховуються за rate():
        cols   — [{est, platform, name, icon, currency, rate, rate_from, lines, priced_at, site}];
        rows   — позиції: sides [сторона | None] по колонках (bom_compare._side: MPN, позначення, кількість, деталь
                 платформи, комірки тиражів), cells [{boards, vals [{total (у валюті порівняння), own (у своїй), unit,
                 qty, missing, states, priced, stock, eta (⏱ bom_eta — коли буде на цій платформі), pstock (на складі
                 платформи зараз | None)} | None], best (індекс колонки | None), tie}], only (лише на одній
                 платформі), none (ціни ніде);
        totals — [{boards, sums [у валюті порівняння | None], own, per_board, missing, short, lead, eta, mix {total,
                 picks [позицій на кожній], missing, save [економія проти «все на …»; неповна сума — None]},
                 gaps [позицій, які мають ціну деінде, а тут — ні: сума неповна, «найдешевше» — лише з 0]}];
        notes  — курси й що не перераховано.
  Пари позицій — як у bom_compare (cross): той самий MPN (без номера деталі платформи), далі за спільними
  позначеннями, решта — окремі рядки (лише на одній платформі).
  Курс — bom_compare.fx_rate (ті самі джерела, що й у порівнянні двох оцінок).
  pick_lines(res, col, boards) — pk позицій колонки, які «кожну там, де дешевше» бере на ній (файл для сайту лише з
      ними); text(res) — коротко (агент, лист); xlsx(res) — Excel; file_name(res).
"""
from __future__ import annotations

import io
import re
from decimal import ROUND_HALF_UP, Decimal

from suppliers.services import bom, bom_eta, platforms
from suppliers.services.bom_compare import CompareError, _group, _plan, _q, _stem, default_boards, fx_rate

ZERO = Decimal("0")
CENT = Decimal("0.01")
UNIT = Decimal("0.0001")
MAX_COLS = 3


def _priced(c) -> bool:
    return bool(c) and not c["missing"] and not (c["states"] <= {"skip", "stock"})


def _attach(rows, index, groups, order, j, n):
    """Сторони колонки j: той самий ключ → за позначеннями (рядки без цієї колонки) → нові рядки."""
    left = []
    for k in order:
        r = index.get(k)
        if r is not None and r["sides"][j] is None:
            r["sides"][j] = groups[k]
        else:
            left.append(k)
    free = [r for r in rows if r["sides"][j] is None and r["refs_set"]]
    cands = []
    for k in left:
        rs = groups[k]["refs_set"]
        if not rs:
            continue
        for ri, r in enumerate(free):
            hit = len(rs & r["refs_set"])
            if hit:
                cands.append((-hit, groups[k]["pos"], r["pos"], k, ri))
    used_k, used_r = set(), set()
    for _h, _a, _b, k, ri in sorted(cands):
        if k in used_k or ri in used_r:
            continue
        used_k.add(k)
        used_r.add(ri)
        free[ri]["sides"][j] = groups[k]
        free[ri]["by_refs"] = True
        index.setdefault(k, free[ri])
    for k in left:
        if k in used_k:
            continue
        g = groups[k]
        r = {"key": k, "sides": [None] * n, "pos": g["pos"], "refs_set": set(g["refs_set"]), "by_refs": False}
        r["sides"][j] = g
        rows.append(r)
        index.setdefault(k, r)


def compare(ests, boards=None, currency="") -> dict:
    ests = list(ests)
    if not 2 <= len(ests) <= MAX_COLS:
        raise CompareError(f"Виберіть від двох до {MAX_COLS} оцінок BOM.")
    if len({e.pk for e in ests}) != len(ests):
        raise CompareError("Одна й та сама оцінка двічі.")
    runs = bom.parse_boards(", ".join(str(x) for x in boards)) if boards else default_boards(ests[0], ests[1])
    if not boards:
        for e in ests[2:]:
            runs = sorted(set(runs) | set(bom.parse_boards(e.boards)))[:bom.MAX_BOARDS]
    plans = [_plan(e, runs) for e in ests]
    own = [p["currency"] or e.currency or "" for p, e in zip(plans, ests)]
    base = str(currency or "").upper() or next((c for c in own if c), "")
    n = len(ests)
    cols, notes = [], []
    for e, p, cur in zip(ests, plans, own):
        plat = platforms.clean(e.platform)
        r, src = fx_rate(cur, base) if cur else (Decimal(1), "")
        if r is None:
            notes.append(f"{platforms.name(plat)}: ціни в {cur}, курсу {cur} → {base} немає — у порівнянні без них.")
        elif src:
            notes.append(f"{platforms.name(plat)}: {cur} → {base} за курсом {r:.4f} ({src}).")
        cols.append({"est": e, "platform": plat, "name": platforms.name(plat), "icon": platforms.ICONS[plat],
                     "currency": cur, "rate": r, "rate_from": src, "lines": len(p["rows"]), "priced_at": e.priced_at,
                     "site": platforms.site(plat, getattr(e, "price_region", ""))})
    rows, index = [], {}
    for j, p in enumerate(plans):
        groups, order = _group(p, cross=True)
        _attach(rows, index, groups, order, j, n)

    def conv(value, j, places=CENT):
        r = cols[j]["rate"]
        return None if (value is None or r is None) else (Decimal(value) * r).quantize(places, ROUND_HALF_UP)

    for r in rows:
        first = next(s for s in r["sides"] if s)
        r.update({"mpn": next((s["mpn"] for s in r["sides"] if s and s["mpn"]), ""),
                  "manufacturer": next((s["manufacturer"] for s in r["sides"] if s and s["manufacturer"]), ""),
                  "description": first["description"], "refs": first["refs"], "qty_per": first["qty_per"],
                  "image": next((s["image"] for s in r["sides"] if s and s["image"]), ""),
                  "only": sum(1 for s in r["sides"] if s) == 1,
                  "skip": all(s["skip"] for s in r["sides"] if s)})
        cells = []
        for i, nb in enumerate(runs):
            vals = []
            for j, s in enumerate(r["sides"]):
                c = s["cells"][i] if s else None
                if c is None:
                    vals.append(None)
                    continue
                priced = _priced(c) and cols[j]["rate"] is not None
                vals.append({"total": conv(c["total"], j), "own": c["total"], "unit": conv(c["unit"], j, UNIT)
                             if c["unit"] is not None else None, "qty": c["qty"], "missing": c["missing"],
                             "states": c["states"], "priced": priced, "stock": c["from_stock"],
                             "skip": c["states"] <= {"skip"}, "only_stock": c["states"] <= {"skip", "stock"},
                             "eta": c.get("eta"),
                             "pstock": s["part"].get("stock") if (s["part"] or {}).get("mouser_pn") else None})
            priced = [(v["total"], j) for j, v in enumerate(vals) if v and v["priced"]]
            best, tie = None, False
            if priced:
                low = min(t for t, _ in priced)
                at = [j for t, j in priced if t == low]
                best, tie = at[0], len(at) > 1 and len(at) == len(priced)
            cells.append({"boards": nb, "vals": vals, "best": best, "tie": tie})
        r["cells"] = cells
        r["none"] = all(c["best"] is None for c in cells) and not r["skip"]
    rows.sort(key=lambda r: tuple((s["pos"] if s else 10 ** 9) for s in r["sides"]))

    totals = []
    for i, nb in enumerate(runs):
        own_sums = [p["variants"][i]["total"] for p in plans]
        sums = [conv(v, j) for j, v in enumerate(own_sums)]
        raw = [ZERO] * n
        picks = [0] * n
        gaps = [0] * n
        missing = 0
        for r in rows:
            c = r["cells"][i]
            if c["best"] is not None:
                raw[c["best"]] += c["vals"][c["best"]]["own"]
                picks[c["best"]] += 1
                for j, v in enumerate(c["vals"]):
                    if not (v and (v["priced"] or v["only_stock"])):
                        gaps[j] += 1                # ціна є деінде, а тут — ні (немає позиції / ціни / курсу)
            elif any(v and not v["only_stock"] for v in c["vals"]):
                missing += 1
        mix_total = sum((conv(raw[j], j) or ZERO for j in range(n) if picks[j]), ZERO)
        whole = [s if (s is not None and not gaps[j]) else None for j, s in enumerate(sums)]
        live = [s for s in whole if s is not None]
        totals.append({
            "boards": nb, "sums": sums, "own": own_sums,
            "per_board": [(s / nb).quantize(UNIT, ROUND_HALF_UP) if s is not None else None for s in sums],
            "missing": [p["variants"][i]["missing"] for p in plans],
            "short": [p["variants"][i]["short"] for p in plans],
            "lead": [p["variants"][i]["lead_days"] for p in plans],
            "eta": [p["variants"][i].get("eta") for p in plans],
            "gaps": gaps,
            "cheapest": (whole.index(min(live)) if live else None),
            "mix": {"total": mix_total, "picks": picks, "missing": missing,
                    "per_board": (mix_total / nb).quantize(UNIT, ROUND_HALF_UP),
                    "save": [(s - mix_total) if s is not None else None for s in whole]},
        })
    return {"ests": ests, "cols": cols, "boards": runs, "currency": base, "rows": rows, "totals": totals,
            "notes": notes, "currencies": sorted({c for c in own if c}),
            "name": ests[0].name, "matched_by_refs": sum(1 for r in rows if r["by_refs"]),
            "only": sum(1 for r in rows if r["only"]), "none": sum(1 for r in rows if r["none"])}


def pick_lines(res, col, boards) -> list:
    """pk позицій колонки col, які «кожну там, де дешевше» бере на ній, для тиражу boards."""
    if boards not in res["boards"]:
        raise CompareError(f"Тиражу {boards} немає в порівнянні.")
    if not 0 <= col < len(res["cols"]):
        raise CompareError("Немає такої платформи в порівнянні.")
    i = res["boards"].index(boards)
    out = []
    for r in res["rows"]:
        s = r["sides"][col]
        if s and r["cells"][i]["best"] == col:
            out += s["line_ids"]
    return out


# ── Текст і Excel ─────────────────────────────────────────────────────────────

def _m(value) -> str:
    if value is None:
        return "—"
    return f"{Decimal(value):,.2f}".replace(",", " ").replace(".", ",")


def _avail(v) -> str:
    """« (склад 100, 100 шт одразу, решта 900 — ~84 дн. …)» — для тексту агенту й листа."""
    if not v or v["skip"]:
        return ""
    bits = []
    if v.get("pstock") is not None:
        bits.append(f"склад {v['pstock']}")
    if v.get("eta"):
        bits.append(bom_eta.text(v["eta"]))
    return f" ({', '.join(bits)})" if bits else ""


def text(res, limit=40) -> str:
    cur, cols = res["currency"], res["cols"]
    out = ["⚖️ " + " ↔ ".join(f"{c['icon']} {c['name']} #{c['est'].pk} ({c['lines']} позицій"
                              + (f", {c['currency']}" if c["currency"] else "") + ")" for c in cols)]
    out += res["notes"]
    for t in res["totals"]:
        parts = [f"{c['name']} {_m(s)}" + (f" (без ціни {m})" if m else "")
                 + (f" — неповна: {g} поз. з ціною лише деінде" if g else "")
                 for c, s, m, g in zip(cols, t["sums"], t["missing"], t["gaps"])]
        mx = t["mix"]
        line = f"{t['boards']} шт, {cur}: " + " · ".join(parts)
        line += (f" · кожну там, де дешевше: {_m(mx['total'])} ("
                 + ", ".join(f"{c['name']} {k} поз." for c, k in zip(cols, mx["picks"]) if k)
                 + (f", без ціни ніде {mx['missing']}" if mx["missing"] else "") + ")")
        saves = [f"«все на {c['name']}» {_m(s)}" for c, s in zip(cols, mx["save"]) if s is not None]
        if saves:
            line += " · економія проти " + ", ".join(saves)
        etas = [f"{c['name']} {bom_eta.variant_text(e)}" for c, e in zip(cols, t["eta"]) if e]
        if etas:
            line += " · ⏱ " + " | ".join(etas)
        out.append(line)
    last = len(res["boards"]) - 1
    shown = 0
    for r in res["rows"]:
        c = r["cells"][last]
        if c["best"] is None and not r["none"]:
            continue
        if shown >= limit:
            out.append("…")
            break
        shown += 1
        vals = " · ".join(f"{col['name']} {_m(v['total']) if v and v['priced'] else '—'}" + _avail(v)
                          for col, v in zip(cols, c["vals"]))
        who = r["mpn"] or (r["description"] or "")[:40]
        best = f" → {cols[c['best']]['name']}" if c["best"] is not None and not c["tie"] else (
            " → однаково" if c["tie"] else " → ціни ніде немає")
        out.append(f"{r['refs'][:30] or '—'} {who}: {vals}{best}")
    return "\n".join(out)


def file_name(res) -> str:
    tags = "_".join(platforms.file_tag(c["platform"]) for c in res["cols"])
    return f"Compare_{_stem(res['ests'][0])}_{tags}.xlsx"


XL = {
    "uk": {"sheet": "Платформи", "title": "{name} — {plats} · суми в {cur}", "run": "Тираж", "sum": "{p}, {cur}",
           "mix": "Кожну там, де дешевше, {cur}", "picks": "Позицій на {p}", "none": "Без ціни ніде",
           "save": "Економія проти «все на {p}»", "miss": "{p}: без ціни", "no": "№", "refs": "Позначення",
           "mpn": "MPN", "mfr": "Виробник", "desc": "Опис", "per": "На 1", "pn": "{p} №", "cell": "{n} шт: {p}, {cur}",
           "best": "{n} шт: дешевше", "tie": "однаково", "rate": "{p}: 1 {src} = {rate} {cur}",
           "eta": "{p}: коли буде все", "stock": "{p}: на складі"},
    "de": {"sheet": "Vergleich", "title": "{name} — {plats} · Beträge in {cur}", "run": "Auflage", "sum": "{p}, {cur}",
           "mix": "Jede Position beim günstigsten Anbieter, {cur}", "picks": "Pos. bei {p}", "none": "Ohne Preis",
           "save": "Ersparnis ggü. „alles bei {p}“", "miss": "{p}: ohne Preis", "no": "Nr.", "refs": "Bezeichner",
           "mpn": "MPN", "mfr": "Hersteller", "desc": "Beschreibung", "per": "Pro Stück", "pn": "{p} Nr.",
           "cell": "{n} Stk: {p}, {cur}", "best": "{n} Stk: günstiger", "tie": "gleich",
           "rate": "{p}: 1 {src} = {rate} {cur}", "eta": "{p}: Verfügbarkeit", "stock": "{p}: Lagerbestand"},
    "en": {"sheet": "Comparison", "title": "{name} — {plats} · amounts in {cur}", "run": "Quantity", "sum": "{p}, {cur}",
           "mix": "Each part where cheapest, {cur}", "picks": "Parts on {p}", "none": "No price anywhere",
           "save": "Saving vs. all on {p}", "miss": "{p}: no price", "no": "No.", "refs": "Designators", "mpn": "MPN",
           "mfr": "Manufacturer", "desc": "Description", "per": "Per board", "pn": "{p} No.",
           "cell": "{n} pcs: {p}, {cur}", "best": "{n} pcs: cheaper", "tie": "same",
           "rate": "{p}: 1 {src} = {rate} {cur}", "eta": "{p}: availability", "stock": "{p}: in stock"},
}


def xlsx(res, lang="uk") -> bytes:
    """Excel порівняння: підсумки тиражів і позиції; назви колонок мовою lang (uk / de / en — для листа)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    t_ = XL.get(lang) or XL["uk"]
    cur, cols = res["currency"], res["cols"]
    wb = Workbook()
    ws = wb.active
    ws.title = t_["sheet"]
    ws.append([t_["title"].format(name=res["name"], plats=" ↔ ".join(c["name"] for c in cols), cur=cur)])
    ws["A1"].font = Font(bold=True, size=12)
    if lang == "uk":
        for note in res["notes"]:
            ws.append([note])
    else:
        for c in cols:
            if c["rate"] is not None and c["currency"] and c["currency"] != cur:
                ws.append([t_["rate"].format(p=c["name"], src=c["currency"], rate=f"{c['rate']:.4f}", cur=cur)])
    ws.append([])
    head = [t_["run"]] + [t_["sum"].format(p=c["name"], cur=cur) for c in cols] + [t_["mix"].format(cur=cur)] +         [t_["picks"].format(p=c["name"]) for c in cols] + [t_["none"]] +         [t_["save"].format(p=c["name"]) for c in cols] + [t_["miss"].format(p=c["name"]) for c in cols] + \
        [t_["eta"].format(p=c["name"]) for c in cols]
    ws.append(head)
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for t in res["totals"]:
        mx = t["mix"]
        ws.append([t["boards"]] + [float(s) if s is not None else None for s in t["sums"]] + [float(mx["total"])]
                  + list(mx["picks"]) + [mx["missing"]]
                  + [float(s) if s is not None else None for s in mx["save"]] + list(t["missing"])
                  + [bom_eta.variant_text(e, lang) or None for e in t["eta"]])
    ws.append([])
    head = [t_["no"], t_["refs"], t_["mpn"], t_["mfr"], t_["desc"], t_["per"]] +         [t_["pn"].format(p=c["name"]) for c in cols] + [t_["stock"].format(p=c["name"]) for c in cols]
    for nb in res["boards"]:
        head += [t_["cell"].format(n=nb, p=c["name"], cur=cur) for c in cols] + [t_["best"].format(n=nb)]
    ws.append(head)
    hr = ws.max_row
    for c in ws[hr]:
        c.font = Font(bold=True)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    win = PatternFill("solid", fgColor="E8F5E9")
    for r in res["rows"]:
        first = next(s for s in r["sides"] if s)
        row = [first["pos"], r["refs"], r["mpn"], r["manufacturer"], (r["description"] or "")[:200],
               float(r["qty_per"])]
        row += [(", ".join(s["mouser"]) + (f" (🔁 {s['swap']['mpn'] or s['swap']['pn']})" if s.get("swap") else ""))
                if s else "" for s in r["sides"]]
        row += [s["part"].get("stock") if (s and (s["part"] or {}).get("mouser_pn") and not s["skip"]) else None
                for s in r["sides"]]
        marks = []
        for c in r["cells"]:
            for j, v in enumerate(c["vals"]):
                row.append(float(v["total"]) if v and v["priced"] else None)
                if c["best"] == j and not c["tie"]:
                    marks.append(len(row))
            row.append((t_["tie"] if c["tie"] else cols[c["best"]]["name"]) if c["best"] is not None else "—")
        ws.append(row)
        for col_no in marks:
            ws.cell(row=ws.max_row, column=col_no).fill = win
    widths = [6, 22, 24, 18, 40, 7] + [22] * len(cols) + [11] * len(cols) + \
        [13] * ((len(cols) + 1) * len(res["boards"]))
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    for row in ws.iter_rows(min_row=hr + 1):
        for c in row[6 + 2 * len(cols):]:
            if isinstance(c.value, float):
                c.number_format = "#,##0.00"
    ws.freeze_panes = ws.cell(row=hr + 1, column=4)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


_RUN_RE = re.compile(r"^\d+$")


def clean_ids(raw) -> list:
    """«2, 5,6» / ['2', '5'] → [2, 5] (без повторів, до MAX_COLS)."""
    vals = raw if isinstance(raw, (list, tuple)) else re.split(r"[,;\s]+", str(raw or ""))
    out = []
    for v in vals:
        v = str(v).strip().lstrip("#")
        if _RUN_RE.match(v) and int(v) not in out:
            out.append(int(v))
    return out[:MAX_COLS]


def order(ests) -> list:
    """Колонки за платформою (Mouser → DigiKey → JLCPCB), далі — за датою."""
    keys = {p: i for i, p in enumerate(platforms.KEYS)}
    return sorted(ests, key=lambda e: (keys.get(platforms.clean(e.platform), 9), e.created_at, e.pk))


def qty_text(value) -> str:
    return _q(value)
