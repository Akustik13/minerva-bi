"""
jlcpcb/services/parts.py — компоненти для монтажу JLCPCB: підбір деталі для кожної позиції BOM, 🔁 заміни,
що вже лежить у JLCPCB («My Parts»), деталі поза JLCPCB (Mouser), закупівля компонентів і орієнтовна ціна монтажу.

Звідки деталі — jlcpcb/services/parts_api.py (Open API за C-номером + пошук сайту jlcpcb.com).

  match(draft, client, report) — підбір: ✋ вибір людини для цього MPN / номіналу+корпусу → C-номер з BOM → MPN
                                 (точно) → номінал + корпус (лише деталі, що не суперечать параметрам);
                                 стани found / low (на складі JLCPCB менше, ніж треба) / missing / chosen;
  alternatives(line, …)        — 🔁 заміни: підказка заміни самого JLCPCB (componentAlternativesCode) + пошук за
                                 параметрами (suppliers.services.mouser_alt: specs / queries / compare — ✓ такі
                                 самі / ≈ схожа / ✗ інша); external=True — ще й Mouser (зовнішня закупівля: що є
                                 в дистриб'ютора, коли в JLCPCB немає); найкраща «✓ такі самі» в наявності стає
                                 деталлю позиції «❔ перевірте», лише коли деталі немає зовсім;
  external(line)               — 🌍 поза JLCPCB: деталь на Mouser за MPN (або за параметрами) → line.external;
  choose(line, code, user)     — людина вибрала деталь (✋), запам'ятати (JLCPartChoice);
  set_source(line, source)     — склад JLCPCB / Global Sourcing (замовити на сайті) / свої (надішлемо) / не ставити;
  need(line, draft)            — скільки штук треба: на плату × змонтованих плат (+ запас JLCPCB на втрати);
  summary(draft)               — підсумок: стан позицій, джерела, «My Parts», орієнтовна ціна деталей і монтажу;
  purchase(draft)              — що купити й де: склад JLCPCB (купується разом з монтажем), Global Sourcing
                                 (список для сайту), свої (→ оцінка BOM Mouser з кошиком і закупівлею Minerva).

Закупівлі компонентів через Open API немає: JLCPCB бере деталі зі свого складу під час замовлення монтажу;
Global Sourcing і передзамовлення — на сайті jlcpcb.com (Minerva дає готові списки).
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from jlcpcb.services import part_images
from suppliers.services import mouser_alt
from suppliers.services.mouser import norm

logger = logging.getLogger(__name__)

SEARCH_TTL = 6 * 3600
PAGE_SIZE = 30
SHOW_MAX = 15
DIFFERS_MAX = 4
ENOUGH_SAME = 4
MAX_QUERIES = 3
LOSS_DEFAULT = 5                         # запас на втрати дрібних деталей, якщо JLCPCB не сказав свій (lossNumber)
LIBRARIES = {"basic": "Basic", "extended": "Extended", "preferred": "Preferred"}
CHIP_RE = re.compile(r"\b(01005|0201|0402|0603|0805)\b")
CODE_RE = re.compile(r"^C\d{1,9}$", re.I)
CENT = Decimal("0.01")


class PartsError(Exception):
    pass


def _dec(v):
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v).replace(",", ".").replace("$", "").strip())
    except (InvalidOperation, ValueError):
        return None


def price_at(breaks, qty) -> Decimal | None:
    price = None
    for b_qty, b_price in breaks or []:
        if qty >= int(b_qty) or price is None:
            price = _dec(b_price)
        if qty < int(b_qty):
            break
    return price


def buy_qty(need: int, p: dict) -> int:
    mn, mult = max(int(p.get("min") or 1), 1), max(int(p.get("mult") or 1), 1)
    q = max(need, mn)
    return int(math.ceil(q / mult) * mult)


def compact(p: dict, n: int = 1) -> dict:
    q = buy_qty(n, p) if n else 0
    unit = price_at(p.get("breaks"), q or 1)
    return {"code": p.get("code", ""), "mpn": p.get("mpn", ""), "manufacturer": p.get("manufacturer", ""),
            "description": (p.get("description") or "")[:160], "package": p.get("package", ""),
            "library": p.get("library", ""), "lib": LIBRARIES.get(p.get("library"), ""),
            "stock": p.get("stock") or 0, "unit": str(unit) if unit is not None else "", "buy_qty": q,
            "url": p.get("url", ""), "datasheet": p.get("datasheet", ""), "alternative": p.get("alternative", ""),
            "buyable": p.get("buyable", True), "no_buy": p.get("no_buy", ""),
            "image": p.get("image") or part_images.existing(p.get("code")),
            **({"image_src": p["image_src"], "image_at": p.get("image_at")} if p.get("image_src") else {})}


# ── Позиція ───────────────────────────────────────────────────────────────────

def line_key(line) -> str:
    if norm(line.mpn):
        return "m:" + norm(line.mpn)
    v = norm(line.value) + "|" + norm(line.footprint)
    return "v:" + v if v != "|" else ""


def line_text(line) -> str:
    return " ".join(x for x in (line.value, line.description, line.footprint) if x)


def line_specs(line) -> dict:
    return mouser_alt.specs(line_text(line), line.refs or "")


def boards(draft) -> int:
    return int(draft.assembly_qty or (draft.pcb_param or {}).get("qty") or 1)


def need(line, draft=None) -> int:
    n = boards(draft or line.draft)
    base = int(math.ceil(float(line.qty_per or 0) * n))
    if base <= 0 or line.skip:
        return 0
    p = line.part or {}
    if p.get("loss"):
        base += int(p["loss"])                       # запас на втрати, який рахує сам JLCPCB
    elif CHIP_RE.search(f"{line.footprint} {line.value} {line.description} {p.get('package', '')}"):
        base += LOSS_DEFAULT
    return base


def compare(line, p: dict, want=None) -> dict:
    want = line_specs(line) if want is None else want
    have_text = " ".join(x for x in (p.get("description"), p.get("package"),
                                     " ".join(f"{k} {v}" for k, v in (p.get("attributes") or {}).items())) if x)
    return mouser_alt.compare(want, {"description": have_text, "category": p.get("category", "")})


def _score(p, n):
    unit = price_at(p.get("breaks"), buy_qty(n, p))
    lib = {"basic": 0, "preferred": 0}.get(p.get("library"), 1)
    return (0 if (p.get("stock") or 0) >= n else (1 if p.get("stock") else 2), lib,
            unit if unit is not None else Decimal("1e9"))


def select(line, found: list, n: int, check_params: bool) -> tuple:
    pool = [p for p in found if p.get("code")]
    if norm(line.mpn):
        same = [p for p in pool if norm(p.get("mpn")) == norm(line.mpn)]
        if not same:
            return None, [compact(p, n) for p in sorted(pool, key=lambda p: _score(p, n))[:6]]
        pool = same
    if check_params:
        ok = []
        for p in pool:
            v = compare(line, p)["verdict"]
            if v != "differs":
                ok.append((0 if v == "same" else 1, p))
        ok.sort(key=lambda x: (x[0], _score(x[1], n)))
        pool = [p for _v, p in ok]
    else:
        pool.sort(key=lambda p: _score(p, n))
    if not pool:
        return None, []
    return pool[0], [compact(p, n) for p in pool[1:7]]


def _note(old: str, add: str) -> str:
    head = add.split(":")[0]
    keep = [x for x in (old or "").split(" · ") if x and not x.startswith(head)]
    return " · ".join(keep + [add])[:300]


def _state(line, p, n):
    from jlcpcb.models import JLCDraftLine as L
    if not p:
        return L.MISSING
    return L.FOUND if (p.get("stock") or 0) >= n else L.LOW


def match(draft, client=None, report=None) -> dict:
    from jlcpcb.models import JLCDraftLine as L, JLCPartChoice
    from jlcpcb.services import parts_api
    client = client or parts_api.Client()
    report = report or (lambda text: None)
    lines = [ln for ln in draft.lines.all() if not ln.skip and ln.source != L.SRC_NONE]
    keys = [line_key(ln) for ln in lines if line_key(ln)]
    choices = {c.key: c.part_code for c in JLCPartChoice.objects.filter(key__in=keys)}
    out = {"found": 0, "low": 0, "missing": 0, "errors": []}
    codes = {}
    for ln in lines:
        code = choices.get(line_key(ln)) or (ln.part_code if ln.match == L.CHOSEN else "") or ln.lcsc_hint
        if code and CODE_RE.match(code):
            codes[ln.pk] = code.upper()
    known = {}
    if codes:
        report(f"🔎 Перевіряю {len(set(codes.values()))} C-номерів у JLCPCB…")
        try:
            known = {p["code"]: p for p in client.details(sorted(set(codes.values())))}
        except parts_api.PartsAPIError as e:
            out["errors"].append(str(e))
    search_off = ""
    for i, ln in enumerate(lines, 1):
        n = need(ln, draft)
        p, others, how = None, [], ""
        code = codes.get(ln.pk)
        if code and code in known:
            p = known[code]
            how = "✋ ваш вибір" if choices.get(line_key(ln)) == code else "C-номер з BOM"
        if p is None and (ln.mpn or ln.value) and not search_off:
            q = ln.mpn or " ".join(x for x in (ln.value, ln.footprint) if x)
            report(f"🔎 {i} / {len(lines)} · {q[:40]}")
            try:
                found = client.search(q, size=PAGE_SIZE)
            except parts_api.PartsAPIError as e:
                search_off = str(e)
                found = []
            p, others = select(ln, found, n, check_params=not ln.mpn)
            if p:
                how = "MPN" if ln.mpn else "номінал і корпус"
        part_images.fill(([p] if p else []) + others)     # 🖼 фото — копія в Minerva, поки посилання свіже
        ln.part, ln.part_code = p or {}, (p or {}).get("code", "")
        ln.candidates = others
        n = need(ln, draft)
        ln.match = _state(ln, p, n)
        if p and choices.get(line_key(ln)) == ln.part_code and ln.match == L.FOUND:
            ln.match = L.CHOSEN
        if code and code not in known:
            ln.note = _note(ln.note, f"C-номер з BOM: {code} — у JLCPCB не знайдено")
        elif how:
            ln.note = _note(ln.note, f"знайдено за: {how}")
        if ln.source == L.SRC_GLOBAL and ln.match == L.FOUND:
            ln.source = L.SRC_JLC
        ln.save(update_fields=["part", "part_code", "candidates", "match", "source", "note"])
        out["found" if ln.match in (L.FOUND, L.CHOSEN) else "low" if ln.match == L.LOW else "missing"] += 1
    if search_off:
        out["errors"].append(search_off)
    if draft.step in ("gerber", "pcb", "assembly"):
        draft.step = "parts"
        draft.save(update_fields=["step", "updated_at"])
    return out


def backfill_images(draft, report=None) -> int:
    """🖼 Фото позиціям майстра без нього (Open API JLCPCB за C-номером фото не віддає) — part_images.backfill."""
    lines = [ln for ln in draft.lines.all() if (ln.part or {}).get("code")]
    before = {ln.pk: ((ln.part or {}).get("image"), [c.get("image") for c in ln.candidates or []]) for ln in lines}
    got = part_images.backfill([ln.part for ln in lines] + [c for ln in lines for c in ln.candidates or []
                                                            if isinstance(c, dict)], report=report)
    for ln in lines:
        if before[ln.pk] != ((ln.part or {}).get("image"), [c.get("image") for c in ln.candidates or []]):
            ln.save(update_fields=["part", "candidates"])
    return got


def start_match(draft, user) -> str:
    from suppliers.services import jobs

    def run(report):
        res = match(draft, report=report)
        try:
            backfill_images(draft, report)                   # 🖼 фото деталям, знайденим за C-номером
        except Exception:  # noqa: BLE001 — фото лише прикраса
            logger.warning("jlc wizard images", exc_info=True)
        msg = f"✓ Є в JLCPCB: {res['found']} · мало на складі: {res['low']} · немає: {res['missing']}."
        if res["missing"] or res["low"]:
            msg += " Для них — «🔁 Заміни для відсутніх і нестачі»."
        if res["errors"]:
            msg += " ⚠️ " + "; ".join(res["errors"][:2])
        return {"message": msg, **{k: v for k, v in res.items() if k != "errors"}}
    return jobs.start(user, f"JLC BOM {draft.pk}", run, progress=True)


# ── Пошук людиною ─────────────────────────────────────────────────────────────

def _cache_key(line) -> str:
    fp = hashlib.sha1(f"{line.mpn}|{line.value}|{line.footprint}|{line.description}".encode()).hexdigest()[:12]
    return f"jlc-parts:{line.pk}:{fp}"


def _remember(line, found):
    from core.shared_cache import cache
    key = _cache_key(line)
    seen = cache.get(key) or {}
    for p in found:
        if p.get("code"):
            seen[p["code"].upper()] = p
    cache.set(key, dict(list(seen.items())[-200:]), SEARCH_TTL)


def seen_part(line, code) -> dict | None:
    from core.shared_cache import cache
    return (cache.get(_cache_key(line)) or {}).get((code or "").upper())


def search(q: str, line=None, client=None, presale: str = "") -> dict:
    from jlcpcb.services import parts_api
    q = " ".join((q or "").split())[:120]
    if not q and line is not None:
        q = line.mpn or " ".join(x for x in (line.value, line.footprint) if x)
    if len(q) < 2:
        raise PartsError("Впишіть щонайменше 2 символи.")
    client = client or parts_api.Client()
    try:
        found = client.search(q, size=PAGE_SIZE, presale=presale)
    except parts_api.PartsAPIError as e:
        raise PartsError(str(e)) from e
    n = need(line) if line is not None else 1
    rows = []
    for p in found[:PAGE_SIZE]:
        row = compact(p, n)
        if line is not None:
            c = compare(line, p)
            row.update(verdict=c["verdict"], verdict_text=mouser_alt.VERDICTS[c["verdict"]],
                       checks=[{"text": x["text"], "state": x["state"], "have": x.get("have", "")}
                               for x in c["checks"]])
        rows.append(row)
    if line is not None:
        rows.sort(key=lambda r: ({"same": 0, "close": 1, "differs": 2}[r["verdict"]], 0 if r["stock"] >= n else 1))
        _remember(line, found)
    part_images.fill(rows)                                 # 🖼 фото — копія в Minerva
    return {"q": q, "need": n, "parts": rows, "presale": presale}


# ── 🔁 Заміни ─────────────────────────────────────────────────────────────────

class _AltLine:
    """Позиція JLC у вигляді, який розуміє mouser_alt.queries."""

    def __init__(self, line):
        self.description = " ".join(x for x in (line.description, line.footprint) if x)
        self.value = line.value
        self.mpn = line.mpn
        self.refs = line.refs
        self.manufacturer = line.manufacturer


AI_EQUIV_SEARCH = 4      # відомих аналогів від AI, які шукаємо в JLCPCB за MPN


def ai_for(lines, user=None) -> tuple:
    """🧠 Підказки AI для позицій майстра — під бібліотеку JLCPCB (mouser_alt.ai_system("jlcpcb")) →
    ([hint | None], вартість $); помилка — mouser_alt.AltError."""
    return mouser_alt.ai_hints([_AltLine(x) for x in lines], user, platform="jlcpcb")


def alternatives(line, client=None, external=False, report=None, propose=True, ai=False, user=None,
                 hint=None) -> dict:
    """🔁 Заміни позиції в JLCPCB (+ поза складом). ai=True без hint — спитати 🧠 AI тут (параметри з MPN і опису,
    відомі аналоги — їх шукаємо за MPN, запити); hint — готова відповідь AI (start_alternatives питає пачкою)."""
    from jlcpcb.models import JLCDraftLine as L
    from jlcpcb.services import parts_api
    client = client or parts_api.Client()
    report = report or (lambda text: None)
    want = line_specs(line)
    ai_info = {"used": False, "cost": "", "note": "", "error": "", "equivalents": []}
    if ai and hint is None:
        report("🧠 Питаю AI…")
        try:
            hints, spent = ai_for([line], user)
            hint = hints[0] if hints else None
            ai_info["cost"] = f"{spent:.4f}"
        except mouser_alt.AltError as e:
            ai_info["error"] = str(e)[:300]
    if hint:
        ai_info.update(used=True, note=hint.get("note", ""), equivalents=[dict(e) for e in
                                                                           hint.get("equivalents") or []])
        if hint.get("kind") and not want.get("kind"):
            want["kind"] = hint["kind"]
        for k, v in (hint.get("params") or {}).items():
            want.setdefault(k, v)
    n = need(line)
    pool, used, note = {}, [], ""
    current = (line.part_code or "").upper()

    def add(found, origin):
        for p in found:
            k = (p.get("code") or "").upper()
            if k and k != current:
                pool.setdefault(k, (p, set()))[1].add(origin)

    suggested = [c for c in {(line.part or {}).get("alternative", "")} | {c.get("alternative", "")
                 for c in line.candidates or []} if c and CODE_RE.match(c)]
    try:
        if suggested:
            report("🔁 Заміна, яку радить JLCPCB…")
            add(client.details(suggested), "jlc_alt")
        for e in ai_info["equivalents"][:AI_EQUIV_SEARCH]:     # 🧠 відомі аналоги — у JLCPCB за MPN
            report(f"🧠 JLCPCB: {e['mpn']}")
            hits = [p for p in client.search(e["mpn"], size=PAGE_SIZE)
                    if norm(p.get("mpn")) and (norm(p.get("mpn")).startswith(norm(e["mpn"]))
                                               or norm(e["mpn"]).startswith(norm(p.get("mpn"))))]
            e["found"] = bool(hits)
            add(hits, "ai")
        qs = mouser_alt.queries(want, _AltLine(line), (hint or {}).get("queries") or [])
        if line.mpn:
            qs = [line.mpn] + [q for q in qs if q.lower() != line.mpn.lower()]
        for q in qs:
            if len(used) >= MAX_QUERIES:
                break
            same = sum(1 for p, _o in pool.values()
                       if compare(line, p, want)["verdict"] == "same" and (p.get("stock") or 0) >= n)
            if same >= ENOUGH_SAME:
                break
            report(f"🔎 JLCPCB: «{q}»")
            used.append(q)
            add(client.search(q, size=PAGE_SIZE), "search")
        if external:                              # чого немає на складі, але JLCPCB докупить (передзамовлення)
            for q in (used or qs)[:2]:
                report(f"🌍 JLCPCB докупить: «{q}»")
                add(client.search(q, size=PAGE_SIZE, presale="buy"), "buy")
    except parts_api.PartsAPIError as e:
        note = str(e)
        if not pool and not external:
            raise PartsError(note) from e
    rows = []
    for k, (p, origin) in pool.items():
        c = compare(line, p, want)
        row = compact(p, n)
        row.update(verdict=c["verdict"], verdict_text=mouser_alt.VERDICTS[c["verdict"]], origin=sorted(origin),
                   checks=[{"text": x["text"], "state": x["state"], "have": x.get("have", "")} for x in c["checks"]])
        rows.append(row)
    rows.sort(key=lambda r: ({"same": 0, "close": 1, "differs": 2}[r["verdict"]],
                             0 if "jlc_alt" in r["origin"] else (1 if "ai" in r["origin"] else 2),
                             0 if r["stock"] >= n else (1 if r["buyable"] else 2),
                             {"basic": 0, "preferred": 0}.get(r["library"], 1), _dec(r["unit"]) or Decimal("1e9")))
    good = [r for r in rows if r["verdict"] != "differs"]
    bad = [r for r in rows if r["verdict"] == "differs"]
    shown = good[:SHOW_MAX] + bad[:DIFFERS_MAX if len(good) < SHOW_MAX else 0]
    part_images.fill(shown)                                # 🖼 фото — копія в Minerva
    _remember(line, [pool[r["code"].upper()][0] for r in shown])
    ext = None
    if external:
        try:
            ext = _external(line, report)
        except PartsError as e:
            note = (note + " · " if note else "") + str(e)
    result = {"want": mouser_alt.labels(want), "queries": used, "need": n, "parts": shown, "note": note,
              "ai": ai_info,
              "external": ext, "at": timezone.localtime().strftime("%d.%m.%Y %H:%M"),
              "counts": {v: sum(1 for r in rows if r["verdict"] == v) for v in mouser_alt.VERDICTS}}
    line.candidates = shown
    fields = ["candidates"]
    if not shown:
        line.note = _note(line.note, "🔁 заміни: у JLCPCB нічого схожого — виберіть «Свої» або «Global Sourcing»")
        fields.append("note")
    if ext is not None:
        line.external = ext
        fields.append("external")
    if propose and line.match == L.MISSING:
        best = next((r for r in shown if r["verdict"] == "same" and r["stock"] >= n), None)
        if best:
            p = pool[best["code"].upper()][0]
            part_images.fill([p])
            line.part, line.part_code, line.match = p, p["code"], L.CHECK
            line.source = L.SRC_JLC
            line.note = _note(line.note, f"🔁 заміна: {p['code']} {p.get('mpn', '')} — перевірте")
            fields += ["part", "part_code", "match", "source", "note"]
    line.save(update_fields=fields)
    return result


def _external(line, report=None) -> dict:
    """Деталь поза JLCPCB — на Mouser (наявна інтеграція): за MPN, інакше за параметрами. → знімок або {}."""
    from suppliers.models import MouserSettings
    from suppliers.services.mouser import Client as Mouser, MouserError
    cfg = MouserSettings.get()
    if not cfg.search_key:
        raise PartsError("Mouser: немає ключа Search API («🔌 Підключення Mouser») — зовнішню закупівлю не "
                         "перевірено.")
    report = report or (lambda text: None)
    n = need(line)
    m = Mouser(cfg)
    by = "number"
    try:
        found = []
        if line.mpn:
            report(f"🌍 Mouser: {line.mpn}")
            found = m.search_numbers([line.mpn], exact=True)
        if not found:
            qs = mouser_alt.queries(line_specs(line), _AltLine(line))
            if qs:
                by = "params"
                report(f"🌍 Mouser: «{qs[0]}»")
                found = [p for p in m.search_keyword(qs[0], limit=30)
                         if mouser_alt.compare(line_specs(line), p)["verdict"] != "differs"]
    except MouserError as e:
        raise PartsError(f"Mouser: {e}") from e
    if not found:
        return {"found": False, "at": timezone.now().isoformat(), "need": n, "by": by}
    from suppliers.services.bom import _score
    found.sort(key=lambda p: _score(p, n))
    return mouser_snapshot(found[0], line, n, by=by, key=line.mpn)


def mouser_snapshot(p: dict, line, n: int, by: str = "number", key: str = "") -> dict:
    """Деталь Mouser для позиції → line.external: ціни за ступенями (порівняння перераховує для іншого тиражу),
    скільки купити на n шт, вердикт same (той самий MPN) / close / differs."""
    from suppliers.services.bom import order_qty, _price_at
    q = order_qty(n, p)
    unit = _price_at(p.get("breaks"), q) if q else None
    key = key or line.mpn
    same = bool(norm(key)) and norm(p.get("mpn")) == norm(key)
    return {"found": True, "mouser_pn": p.get("mouser_pn") or "", "mpn": p.get("mpn") or "",
            "manufacturer": p.get("manufacturer") or "", "description": (p.get("description") or "")[:160],
            "stock": p.get("stock") or 0, "buy_qty": q, "unit": str(unit) if unit is not None else "",
            "currency": p.get("currency") or "", "lead_days": p.get("lead_days"), "url": p.get("url") or "",
            "need": n, "breaks": [[int(b_qty), str(b_price)] for b_qty, b_price in (p.get("breaks") or [])][:12],
            "min": int(p.get("min") or 1), "mult": int(p.get("mult") or 1), "obsolete": bool(p.get("obsolete")),
            "lifecycle": p.get("lifecycle") or "", "by": by, "key": key or "",
            "verdict": "same" if same else mouser_alt.compare(line_specs(line), p)["verdict"],
            "at": timezone.now().isoformat()}


def start_alternatives(draft, user, line=None, external=False, ai=False) -> str:
    """🔁 Заміни у фоні: одна позиція або всі відсутні / з нестачею; ai — 🧠 AI одним запитом на всі позиції."""
    from jlcpcb.models import JLCDraftLine as L
    from suppliers.services import jobs

    def run(report):
        targets = [line] if line is not None else [
            ln for ln in draft.lines.all() if not ln.skip and ln.source != L.SRC_NONE
            and ln.match in (L.MISSING, L.LOW)]
        if not targets:
            return {"message": "Немає позицій без деталі чи з нестачею на складі JLCPCB — заміни не потрібні."}
        done, proposed, errors, notes = 0, 0, [], []
        hints, ai_text = [None] * len(targets), ""
        if ai and mouser_alt.ai_ready():
            report(f"🧠 Питаю AI про {len(targets)} поз.…")
            try:
                hints, spent = ai_for(targets, user)
                ai_text = f" 🧠 AI: ${spent:.4f}."
            except mouser_alt.AltError as e:
                ai_text = f" 🧠 AI не відповів: {str(e)[:120]} — шукаю без нього."
        for i, ln in enumerate(targets, 1):
            report(f"🔁 {i} / {len(targets)} · {(ln.mpn or ln.value)[:30]}")
            before = ln.match
            try:
                res = alternatives(ln, external=external or ln.match == L.MISSING, report=report, user=user,
                                   hint=hints[i - 1] if i - 1 < len(hints) else None)
                done += 1
                proposed += int(before == L.MISSING and ln.match == L.CHECK)
                for part in (res.get("note") or "").split(" · "):
                    if part and part not in notes:
                        notes.append(part)
            except PartsError as e:
                errors.append(f"{ln.refs[:20]}: {e}")
        msg = f"🔁 Заміни переглянуто для {done} поз." + (f" Запропоновано {proposed} — перевірте ❔." if proposed
                                                         else "") + ai_text
        if errors or notes:
            msg += " ⚠️ " + "; ".join((errors + notes)[:2])
        return {"message": msg}
    return jobs.start(user, f"JLC alt {draft.pk}", run, progress=True)


# ── Вибір людини ──────────────────────────────────────────────────────────────

def choose(line, code: str, user=None, remember=True, client=None) -> dict:
    from jlcpcb.models import JLCDraftLine as L, JLCPartChoice
    from jlcpcb.services import parts_api
    code = (code or "").strip().upper()
    if not CODE_RE.match(code):
        raise PartsError("Потрібен C-номер JLCPCB (наприклад, C25804).")
    p = seen_part(line, code)
    if p is None:
        try:
            found = (client or parts_api.Client()).details([code])
        except parts_api.PartsAPIError as e:
            raise PartsError(str(e)) from e
        p = found[0] if found else None
    if p is None:
        raise PartsError(f"{code}: такої деталі в JLCPCB немає.")
    part_images.fill([p])
    line.part, line.part_code = p, p["code"]
    n = need(line)
    line.match = L.CHOSEN if (p.get("stock") or 0) >= n else L.LOW
    if line.source in (L.SRC_NONE,):
        line.source = L.SRC_JLC
    if line.mpn and norm(p.get("mpn")) != norm(line.mpn):
        line.note = _note(line.note, f"🔁 заміна для {line.mpn}: {p.get('mpn')} ({p.get('manufacturer')})")
    line.save(update_fields=["part", "part_code", "match", "source", "note"])
    key = line_key(line)
    if remember and key:
        JLCPartChoice.objects.update_or_create(key=key[:200], defaults={
            "part_code": p["code"], "label": (line.mpn or f"{line.value} {line.footprint}")[:200],
            "user": user if getattr(user, "pk", None) else None})
    return p


def set_source(line, source):
    from jlcpcb.models import JLCDraftLine as L
    if source not in dict(L.SOURCES):
        raise PartsError("Невідоме джерело.")
    line.source = source
    line.save(update_fields=["source"])


# ── Підсумок, закупівля, ціна монтажу ─────────────────────────────────────────

ICONS = {"pending": "⏳", "found": "✓", "low": "⚠️", "missing": "✗", "chosen": "✋", "check": "❔"}


def line_view(ln, my_parts=None) -> dict:
    p = ln.part or {}
    n = need(ln)
    q = buy_qty(n, p) if p and n else 0
    have = (my_parts or {}).get((ln.part_code or "").upper(), {}).get("total", 0)
    q_buy = max(q - have, 0) if q else 0
    unit = price_at(p.get("breaks"), q_buy or q or 1) if p else None
    total = (unit * q_buy).quantize(CENT) if unit is not None and q_buy else (Decimal("0") if p and q else None)
    return {"ln": ln, "p": p, "need": n, "buy": q_buy, "have": have, "unit": unit, "total": total,
            "icon": ICONS.get(ln.match, ""), "short": bool(n) and (p.get("stock") or 0) + have < n,
            "lib": LIBRARIES.get(p.get("library"), ""), "candidates": ln.candidates or [], "ext": ln.external or {},
            "qty_per": f"{Decimal(ln.qty_per).normalize():f}"}


def my_parts_safe() -> dict:
    from jlcpcb.services import parts_api
    try:
        return parts_api.Client().my_parts()
    except Exception:  # noqa: BLE001 — «My Parts» лише підказка
        return {}


def summary(draft, my_parts=None) -> dict:
    from jlcpcb.models import JLCConfig, JLCDraftLine as L
    cfg = JLCConfig.get()
    my_parts = my_parts if my_parts is not None else my_parts_safe()
    rows = [line_view(ln, my_parts) for ln in draft.lines.all()]
    out = {"lines": len(rows), "placed": 0, "skip": 0, "states": {}, "sources": {}, "extended": 0,
           "jlc_parts": Decimal("0"), "no_price": 0, "todo": 0, "joints": 0, "joints_unknown": 0,
           "own": 0, "global": 0, "in_my_parts": 0}
    for r in rows:
        ln = r["ln"]
        if ln.skip or ln.source == L.SRC_NONE:
            out["skip"] += 1
            continue
        out["placed"] += 1
        out["states"][ln.match] = out["states"].get(ln.match, 0) + 1
        out["sources"][ln.source] = out["sources"].get(ln.source, 0) + 1
        if r["have"]:
            out["in_my_parts"] += 1
        p = r["p"]
        if p.get("joints"):
            out["joints"] += int(p["joints"]) * boards(draft) * len(_refs(ln))
        else:
            out["joints_unknown"] += 1
        if ln.source == L.SRC_OWN:
            out["own"] += 1
            continue
        if ln.source == L.SRC_GLOBAL:
            out["global"] += 1
            continue
        if ln.match in (L.MISSING, L.PENDING, L.CHECK) or r["short"]:
            out["todo"] += 1
        if p.get("library") == "extended":
            out["extended"] += 1
        if r["total"] is None:
            out["no_price"] += 1
        else:
            out["jlc_parts"] += r["total"]
    fees = {"setup": cfg.pcba_setup_fee, "stencil": cfg.pcba_stencil_fee,
            "extended": (cfg.pcba_extended_fee * out["extended"]).quantize(CENT),
            "joints": (cfg.pcba_joint_price * out["joints"]).quantize(CENT)}
    out["fees"] = fees
    out["assembly"] = sum(fees.values(), Decimal("0")).quantize(CENT)
    out["total"] = (out["assembly"] + out["jlc_parts"]).quantize(CENT)
    out["jlc_parts"] = out["jlc_parts"].quantize(CENT)
    out["rows"] = rows
    out["ready"] = out["placed"] > 0 and out["todo"] == 0
    return out


def _refs(ln) -> list:
    from jlcpcb.services.assembly_files import split_refs
    refs = split_refs(ln.refs)
    return refs or [""] * int(max(Decimal(ln.qty_per or 0), 0))


def purchase(draft) -> dict:
    """Що купити й де → {jlc [...], global [...], own [...], my_parts [...]} (рядки для сторінки й файлів)."""
    from jlcpcb.models import JLCDraftLine as L
    my = my_parts_safe()
    out = {"jlc": [], "global": [], "own": [], "my_parts": []}
    for ln in draft.lines.all():
        if ln.skip or ln.source == L.SRC_NONE:
            continue
        r = line_view(ln, my)
        row = {"refs": ln.refs, "value": ln.value, "footprint": ln.footprint, "mpn": ln.mpn or r["p"].get("mpn", ""),
               "manufacturer": ln.manufacturer or r["p"].get("manufacturer", ""), "code": ln.part_code,
               "need": r["need"], "buy": r["buy"], "have": r["have"], "unit": r["unit"], "total": r["total"],
               "description": ln.description or r["p"].get("description", ""), "ext": ln.external or {},
               "line": ln.pk}
        if r["have"]:
            out["my_parts"].append(row)
        if ln.source == L.SRC_OWN:
            out["own"].append(row)
        elif ln.source == L.SRC_GLOBAL or (ln.match == L.MISSING and not ln.part_code):
            out["global"].append(row)
        elif r["buy"]:
            out["jlc"].append(row)
    return out


def to_mouser(draft, user) -> object:
    """«📦 Свої» позиції → оцінка BOM Mouser (кошик Mouser і чернетка закупівлі Minerva — там). → BomEstimate."""
    from jlcpcb.models import JLCDraftLine as L
    from suppliers.services import bom
    lines = []
    for ln in draft.lines.filter(source=L.SRC_OWN, skip=False):
        mpn = ln.mpn or (ln.external or {}).get("mpn") or (ln.part or {}).get("mpn") or ""
        lines.append({"mpn": mpn, "manufacturer": ln.manufacturer or (ln.part or {}).get("manufacturer", ""),
                      "qty_per": ln.qty_per, "refs": ln.refs, "mouser_hint": (ln.external or {}).get("mouser_pn", ""),
                      "description": " ".join(x for x in (ln.value, ln.footprint, ln.description) if x)[:300],
                      "sku": "", "skip": False, "note": f"🧭 JLCPCB: {draft}"[:300]})
    if not lines:
        raise PartsError("Немає позицій «📦 Свої / надішлемо» — виберіть їх у кроці «Компоненти».")
    try:
        return bom.create(user, f"JLCPCB {draft}"[:200], lines, source="file", source_name=f"JLC #{draft.pk}",
                          product=draft.product, project=draft.project, boards=str(boards(draft)))
    except bom.BomError as e:
        raise PartsError(str(e)) from e
