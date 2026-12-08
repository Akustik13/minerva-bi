"""
jlcpcb/services/compare.py — ⚖️ BOM: JLCPCB чи Mouser — де та сама кількість деталей дешевша.

  lookup(draft, client, report) — 🌍 деталі Mouser для всіх позицій, що ставляться: номер — MPN з BOM, інакше MPN
                                  деталі, яку підібрав JLCPCB (так для «10k 0603» знаходиться та сама деталь);
                                  номери — пачками по 10 (Mouser search_numbers, кеш), не знайдено — пошук за
                                  параметрами (до KEYWORD_MAX за раз: ліміт Mouser 30 запитів на хвилину й 1000 на
                                  день) → line.external (той самий знімок, що 🔁 заміни, з цінами за ступенями);
  start(draft, user)            — lookup у фоні (suppliers.services.jobs);
  compare(draft)                — кожна позиція, що ставиться, за ту саму кількість (need — з запасом JLCPCB на
                                  втрати): JLCPCB — склад, ціна за ступенем, уже в «My Parts» (як у кроці
                                  «Компоненти»); Mouser — min / кратність, вигідніший ступінь (як в оцінці BOM);
                                  обидві у валюті Minerva (offers.pricing.fx; без курсу — примітка); плата JLCPCB за
                                  ручне завантаження котушки (Extended і свої деталі — JLCConfig.pcba_extended_fee);
                                  що дешевше; разом — «усе з JLCPCB», «усе з Mouser» і «найвигідніше» (Mouser — лише
                                  та сама деталь, схожа — лише коли в JLCPCB немає);
  apply_mix(draft)              — «найвигідніше» → «Звідки» позицій: дешевше на Mouser → 📦 свої (далі «→ Оцінка BOM
                                  Mouser»: кошик Mouser і чернетка закупівлі), дешевше в JLCPCB → 🏭 склад JLCPCB;
                                  позиції Global Sourcing і «не ставити» не змінюються;
  text(res)                     — те саме текстом (MCP, agent/tools_jlc.py).

Доставка своїх деталей до JLCPCB і мито не враховуються; ціни Global Sourcing — лише на сайті jlcpcb.com.
"""
from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP

from django.utils import timezone

from jlcpcb.services import parts
from suppliers.services import mouser_alt
from suppliers.services.mouser import norm

logger = logging.getLogger(__name__)

KEYWORD_MAX = 12            # пошуків Mouser за параметрами за один запуск (ліміт Mouser 30 на хвилину)
SAME_PCT = Decimal("2")     # різниця до 2 % — «однаково», лишається JLCPCB (без пересилання своїх деталей)
CENT = Decimal("0.01")
ZERO = Decimal("0")
JLC_CURRENCY = "USD"
STOP_CODES = ("day_limit", "rate_limited", "bad_key", "no_key")


class CompareError(Exception):
    pass


def placed(ln) -> bool:
    from jlcpcb.models import JLCDraftLine as L
    return not ln.skip and ln.source != L.SRC_NONE


def number_of(ln) -> str:
    """Що шукати на Mouser: MPN з BOM, інакше MPN деталі, яку підібрав JLCPCB."""
    return (ln.mpn or (ln.part or {}).get("mpn") or "").strip()


def _pick(cands, ln, key, n):
    if not cands:
        return None
    from suppliers.services.bom import _mfr_word, _score
    pool = list(cands)
    if norm(key):
        pool = [p for p in pool if norm(p.get("mpn")) == norm(key)] or pool
    word = _mfr_word(ln.manufacturer or (ln.part or {}).get("manufacturer") or "")
    if word:
        pool = [p for p in pool if word in (p.get("manufacturer") or "").lower()] or pool
    pool.sort(key=lambda p: _score(p, n))
    return pool[0]


def lookup(draft, client=None, report=None, keyword_max=KEYWORD_MAX) -> dict:
    """🌍 Mouser для позицій чернетки → line.external. → лічильники {lines, found, same, by_params, none,
    not_checked, error}."""
    from suppliers.models import MouserSettings
    from suppliers.services.mouser import Client, MouserError
    if client is None:
        cfg = MouserSettings.get()
        if not cfg.search_key:
            raise CompareError("Mouser: немає ключа Search API («🔌 Підключення Mouser») — порівняти не вийде.")
        client = Client(cfg)
    report = report or (lambda text: None)
    lines = [ln for ln in draft.lines.all() if placed(ln)]
    out = {"lines": len(lines), "found": 0, "same": 0, "by_params": 0, "none": 0, "not_checked": 0, "error": ""}
    numbers = list(dict.fromkeys(number_of(ln) for ln in lines if number_of(ln)))
    index = {}
    if numbers:
        report(f"🌍 Mouser: шукаю {len(numbers)} номерів…")
        try:
            for p in client.search_numbers(numbers, exact=True):
                for k in {norm(p.get("mouser_pn")), norm(p.get("mpn"))}:
                    if k:
                        index.setdefault(k, []).append(p)
        except MouserError as e:
            raise CompareError(f"Mouser: {e}") from e
    keywords = 0
    for i, ln in enumerate(lines, 1):
        n = parts.need(ln, draft)
        key = number_of(ln)
        cands, by = (index.get(norm(key), []) if key else []), "number"
        if not cands:
            if out["error"] or keywords >= keyword_max:
                out["not_checked"] += 1
                continue
            specs = parts.line_specs(ln)
            qs = mouser_alt.queries(specs, parts._AltLine(ln))
            if qs:
                keywords += 1
                by = "params"
                report(f"🌍 Mouser {i} / {len(lines)} · «{qs[0][:40]}»")
                try:
                    found = client.search_keyword(qs[0], limit=30)
                except MouserError as e:
                    if getattr(e, "code", "") in STOP_CODES:
                        out["error"] = str(e)
                    out["not_checked"] += 1
                    continue
                cands = [p for p in found if mouser_alt.compare(specs, p)["verdict"] != "differs"]
        best = _pick(cands, ln, key, n)
        if best:
            ln.external = parts.mouser_snapshot(best, ln, n, by=by, key=key)
            out["found"] += 1
            out["same"] += int(ln.external["verdict"] == "same")
            out["by_params"] += int(by == "params")
        else:
            ln.external = {"found": False, "need": n, "by": by, "key": key, "at": timezone.now().isoformat()}
            out["none"] += 1
        ln.save(update_fields=["external"])
    return out


def start(draft, user, match=False, mouser=True, mix=False) -> str:
    """У фоні: match — підібрати деталі JLCPCB заново, mouser — lookup, mix — потім apply_mix."""
    from suppliers.services import jobs

    def run(report):
        msgs = []
        if match:
            res = parts.match(draft, report=report)
            msgs.append(f"✓ Є в JLCPCB: {res['found']} · мало на складі: {res['low']} · немає: {res['missing']}."
                        + (" ⚠️ " + "; ".join(res["errors"][:2]) if res["errors"] else ""))
        if mouser:
            try:
                res = lookup(draft, report=report)
            except CompareError as e:
                msgs.append(f"⚠️ {e}")
                return {"message": " ".join(msgs)}
            msg = (f"⚖️ Mouser: знайдено {res['found']} з {res['lines']} поз. (та сама деталь — {res['same']}"
                   + (f", за параметрами — {res['by_params']}" if res["by_params"] else "") + ")."
                   + (f" Не знайдено: {res['none']}." if res["none"] else "")
                   + (f" Не перевірено: {res['not_checked']} — запустіть ще раз." if res["not_checked"] else ""))
            if res["error"]:
                msg += f" ⚠️ {res['error'][:200]}"
            msgs.append(msg)
        if mix:
            res = apply_mix(draft)
            msgs.append(f"«Звідки»: на Mouser {res['own']}, на склад JLCPCB {res['jlc']}"
                        + (f", вирішіть самі {res['kept']}" if res["kept"] else "") + ".")
        return {"message": " ".join(msgs) or "Готово."}
    return jobs.start(user, f"JLC compare {draft.pk}", run, progress=True)


# ── Порівняння ────────────────────────────────────────────────────────────────

def _money(value):
    return value.quantize(CENT, ROUND_HALF_UP) if value is not None else None


def _rates():
    """→ (валюта порівняння, функція перерахунку (сума, валюта) → сума | None)."""
    from offers.pricing import fx, home_currency
    home = home_currency()
    cache = {}

    def conv(amount, cur):
        if amount is None:
            return None
        cur = (cur or "").upper() or home
        if cur not in cache:
            cache[cur] = fx(cur, home)
        rate = cache[cur]
        return None if rate is None else _money(Decimal(amount) * rate)
    return home, conv


def _jlc_side(ln, n, my_parts, fee):
    from jlcpcb.models import JLCDraftLine as L
    p = ln.part or {}
    if not p or not ln.part_code:
        return None
    have = int((my_parts or {}).get(ln.part_code.upper(), {}).get("total", 0) or 0)
    n_buy = max(n - have, 0)
    q = parts.buy_qty(n_buy, p) if n_buy else 0
    unit = parts.price_at(p.get("breaks"), q or 1)
    total = ZERO if not q else (_money(unit * q) if unit is not None else None)
    ok = (p.get("stock") or 0) + have >= n and p.get("buyable", True) is not False
    return {"code": ln.part_code, "mpn": p.get("mpn", ""), "manufacturer": p.get("manufacturer", ""),
            "lib": parts.LIBRARIES.get(p.get("library"), ""), "library": p.get("library", ""),
            "stock": p.get("stock") or 0, "have": have, "buy": q, "unit": unit, "total": total,
            "currency": JLC_CURRENCY, "fee": fee if p.get("library") == "extended" else ZERO, "ok": ok,
            "chosen": ln.match == L.CHOSEN, "url": p.get("url", "")}


def _mouser_side(ln, n, fee):
    from suppliers.services.bom import buy
    e = ln.external or {}
    if not e.get("found"):
        return None
    if e.get("breaks"):
        r = buy(n, {"breaks": e["breaks"], "min": e.get("min") or 1, "mult": e.get("mult") or 1})
        q, unit, total, note = r["qty"], r["unit"], r["total"], r["note"]
        stale = False
    else:                                   # знімок 🔁 замін до порівняння — лише на ту кількість, що тоді
        stale = int(e.get("need") or 0) != n
        q = int(e.get("buy_qty") or 0)
        unit = parts._dec(e.get("unit"))
        total = _money(unit * q) if unit is not None and q else None
        note = ""
    return {"mouser_pn": e.get("mouser_pn", ""), "mpn": e.get("mpn", ""), "manufacturer": e.get("manufacturer", ""),
            "stock": e.get("stock") or 0, "buy": q, "unit": unit, "total": total, "currency": e.get("currency") or "",
            "fee": fee, "ok": (e.get("stock") or 0) >= n and not e.get("obsolete"), "verdict": e.get("verdict") or "",
            "lead_days": e.get("lead_days"), "url": e.get("url", ""), "note": note, "stale": stale,
            "obsolete": bool(e.get("obsolete")), "by": e.get("by", ""), "at": e.get("at", "")}


def _cost(side, conv, fee_cur):
    if side is None or side["total"] is None:
        return None, None
    parts_home = conv(side["total"], side["currency"])
    fee_home = conv(side["fee"], fee_cur)
    if parts_home is None or fee_home is None:
        return None, None
    return parts_home, fee_home


def _best(row):
    j, m = row["jlc"], row["mouser"]
    jc, mc = row["jlc_cost"], row["mouser_cost"]
    m_same = m is not None and m["verdict"] == "same"
    j_ok = j is not None and jc is not None and j["ok"]
    m_ok = m is not None and mc is not None and m["ok"]
    if j_ok and m_ok and m_same:
        if mc < jc and (jc - mc) * 100 > jc * SAME_PCT:
            return "mouser", True, ""
        return "jlc", True, "≈ однаково" if mc < jc else ""
    if j_ok:
        return "jlc", True, ""
    if m_ok:
        if not m_same:
            return "mouser", False, "❔ схожа деталь — перевірте"
        return "mouser", True, "у JLCPCB мало на складі" if jc is not None else ""
    if jc is not None and mc is not None:          # ніде не вистачає — дешевше з того, що є
        side = "mouser" if mc < jc and m_same else "jlc"
        return side, False, "⚠️ ніде не вистачає на складі"
    if jc is not None:
        return "jlc", False, "⚠️ мало на складі JLCPCB"
    if mc is not None:
        return "mouser", False, "⚠️ мало на складі Mouser" if m_same else "❔ схожа деталь, мало на складі"
    return "", False, ""


def compare(draft, my_parts=None) -> dict:
    """→ {currency, rows, totals {jlc, mouser, mix}, checked, unchecked, no_rate, fee, …} — див. опис модуля."""
    from jlcpcb.models import JLCConfig, JLCDraftLine as L
    cfg = JLCConfig.get()
    fee = Decimal(cfg.pcba_extended_fee or 0)
    my_parts = my_parts if my_parts is not None else parts.my_parts_safe()
    cur, conv = _rates()
    rows, checked, unchecked, no_rate, global_lines = [], 0, 0, set(), 0
    oldest = None
    for ln in draft.lines.all():
        if not placed(ln):
            continue
        n = parts.need(ln, draft)
        j = _jlc_side(ln, n, my_parts, fee)
        m = _mouser_side(ln, n, fee)
        if ln.external:
            checked += 1
            at = (ln.external or {}).get("at") or ""
            oldest = at if at and (oldest is None or at < oldest) else oldest
        else:
            unchecked += 1
        global_lines += int(ln.source == L.SRC_GLOBAL)
        jp, jf = _cost(j, conv, JLC_CURRENCY)
        mp, mf = _cost(m, conv, JLC_CURRENCY)
        if j is not None and j["total"] is not None and jp is None:
            no_rate.add(JLC_CURRENCY)
        if m is not None and m["total"] is not None and mp is None:
            no_rate.add(m["currency"] or "?")
        row = {"line": ln.pk, "position": ln.position, "refs": ln.refs, "value": ln.value, "footprint": ln.footprint,
               "mpn": ln.mpn, "manufacturer": ln.manufacturer, "need": n, "source": ln.source,
               "source_text": dict(L.SOURCES).get(ln.source, ln.source), "jlc": j, "mouser": m,
               "jlc_parts": jp, "jlc_fee": jf, "jlc_cost": (jp + jf) if jp is not None else None,
               "mouser_parts": mp, "mouser_fee": mf, "mouser_cost": (mp + mf) if mp is not None else None,
               "checked": bool(ln.external)}
        row["best"], row["auto"], row["why"] = _best(row)
        if row["best"] and row["jlc_cost"] is not None and row["mouser_cost"] is not None:
            other = "mouser" if row["best"] == "jlc" else "jlc"
            row["saving"] = abs(row["jlc_cost"] - row["mouser_cost"])
            row["cheaper"] = row[f"{row['best']}_cost"] <= row[f"{other}_cost"]
        else:
            row["saving"], row["cheaper"] = None, True
        rows.append(row)
    totals = {k: {"parts": ZERO, "fees": ZERO, "lines": 0, "missing": 0, "short": 0} for k in ("jlc", "mouser", "mix")}
    totals["mix"]["to_mouser"] = 0
    totals["mouser"]["similar"] = 0
    for r in rows:
        for side in ("jlc", "mouser"):
            t = totals[side]
            if r[f"{side}_parts"] is None:
                t["missing"] += 1
                continue
            t["lines"] += 1
            t["parts"] += r[f"{side}_parts"]
            t["fees"] += r[f"{side}_fee"]
            t["short"] += int(not r[side]["ok"])
            if side == "mouser" and r["mouser"]["verdict"] != "same":
                t["similar"] += 1
        t = totals["mix"]
        side = r["best"]
        if not side or r[f"{side}_parts"] is None:
            t["missing"] += 1
            continue
        t["lines"] += 1
        t["parts"] += r[f"{side}_parts"]
        t["fees"] += r[f"{side}_fee"]
        t["short"] += int(not r[side]["ok"])
        t["to_mouser"] += int(side == "mouser")
    for t in totals.values():
        t["total"] = t["parts"] + t["fees"]
    j, x = totals["jlc"], totals["mix"]
    saving = j["total"] - x["total"] if j["missing"] == x["missing"] == 0 else None
    return {"currency": cur, "rows": rows, "totals": totals, "saving": saving, "checked": checked,
            "unchecked": unchecked, "no_rate": sorted(no_rate), "fee": fee, "fee_currency": JLC_CURRENCY,
            "global": global_lines, "boards": parts.boards(draft), "checked_at": oldest or "",
            "to_apply": sum(1 for r in rows if r["auto"] and _target(r) and _target(r) != r["source"]
                            and r["source"] in (L.SRC_JLC, L.SRC_OWN))}


def _target(row) -> str:
    from jlcpcb.models import JLCDraftLine as L
    return {"mouser": L.SRC_OWN, "jlc": L.SRC_JLC}.get(row["best"], "")


def apply_mix(draft, res=None) -> dict:
    """«Найвигідніше» → «Звідки» (лише впевнені рядки: та сама деталь, є на складі). → {own, jlc, kept}."""
    from jlcpcb.models import JLCDraftLine as L
    res = res or compare(draft)
    lines = {ln.pk: ln for ln in draft.lines.all()}
    out = {"own": 0, "jlc": 0, "kept": 0}
    for r in res["rows"]:
        ln = lines.get(r["line"])
        want = _target(r)
        if ln is None or not want or ln.source not in (L.SRC_JLC, L.SRC_OWN):
            continue
        if not r["auto"]:
            out["kept"] += 1
            continue
        if want != ln.source:
            ln.source = want
            ln.save(update_fields=["source"])
            out["own" if want == L.SRC_OWN else "jlc"] += 1
    return out


# ── Текстом (MCP) ─────────────────────────────────────────────────────────────

def _m(v, cur=""):
    return "—" if v is None else f"{v:.2f}" + (f" {cur}" if cur else "")


def text(res, limit_rows=200) -> str:
    cur = res["currency"]
    t = res["totals"]
    out = [f"⚖️ JLCPCB чи Mouser · {res['boards']} плат · суми у {cur} (деталі + плата JLCPCB за ручну котушку "
           f"{res['fee']} {res['fee_currency']} за Extended / свою деталь)"]
    for key, name in (("jlc", "Усе з JLCPCB"), ("mouser", "Усе з Mouser"), ("mix", "Найвигідніше")):
        x = t[key]
        line = (f"{name}: {_m(x['total'], cur)} (деталі {_m(x['parts'])} + котушки {_m(x['fees'])}) · позицій "
                f"{x['lines']}")
        if x["missing"]:
            line += f" · без ціни / не знайдено {x['missing']}"
        if x["short"]:
            line += f" · ⚠️ мало на складі {x['short']}"
        if key == "mouser" and x.get("similar"):
            line += f" · схожі (не та сама деталь) {x['similar']}"
        if key == "mix":
            line += f" · з Mouser {x['to_mouser']}"
        out.append(line)
    if res["saving"] is not None:
        out.append(f"Економія «найвигідніше» проти «усе з JLCPCB»: {_m(res['saving'], cur)}")
    if res["no_rate"]:
        out.append(f"⚠️ Немає курсу {', '.join(res['no_rate'])} → {cur} («Курси валют» магазину) — ці позиції не "
                   "пораховано")
    if res["unchecked"]:
        out.append(f"Mouser ще не перевірено для {res['unchecked']} поз.")
    if res["global"]:
        out.append(f"🌍 Global Sourcing: {res['global']} поз. — ціни лише на сайті jlcpcb.com")
    out.append("Доставка своїх деталей до JLCPCB і мито не враховано.")
    for r in res["rows"][:limit_rows]:
        j, m = r["jlc"], r["mouser"]
        head = f"{r['position']}. {r['mpn'] or r['value'] or '—'}" + (f" · {r['footprint']}" if r["footprint"] else "") \
            + f" · {parts_refs(r['refs'])} · треба {r['need']}"
        js = (f"JLCPCB {j['code']}" + (f" {j['lib']}" if j["lib"] else "") + f" · склад {j['stock']}"
              + (f" · уже в My Parts {j['have']}" if j["have"] else "")
              + (f" · {j['buy']} × {j['unit']} = {_m(j['total'], j['currency'])}" if j["total"] is not None
                 else " · без ціни") + ("" if j["ok"] else " ⚠️ мало")) if j else "JLCPCB: немає"
        ms = (f"Mouser {m['mouser_pn']} ({m['mpn']})" + ("" if m["verdict"] == "same" else " ≈ схожа")
              + f" · склад {m['stock']}"
              + (f" · {m['buy']} × {m['unit']} = {_m(m['total'], m['currency'])}" if m["total"] is not None
                 else " · без ціни") + ("" if m["ok"] else " ⚠️ мало")
              + (" · знімок застарів" if m["stale"] else "")) if m else (
            "Mouser: не знайдено" if r["checked"] else "Mouser: ще не перевірено")
        best = {"jlc": "→ JLCPCB", "mouser": "→ Mouser", "": "→ ?"}[r["best"]]
        cost = f"{_m(r['jlc_cost'])} / {_m(r['mouser_cost'])} {cur}"
        out.append(f"{head}\n   {js}\n   {ms}\n   {best} ({cost})" + (f" {r['why']}" if r["why"] else "")
                   + f" · зараз: {r['source_text']}")
    if len(res["rows"]) > limit_rows:
        out.append(f"… ще {len(res['rows']) - limit_rows} поз.")
    return "\n".join(out)


def parts_refs(refs: str, limit: int = 40) -> str:
    refs = " ".join(str(refs or "").split())
    return refs if len(refs) <= limit else refs[:limit].rstrip(", ") + "…"
