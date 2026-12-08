"""
suppliers/services/jlc_parts.py — 🟩 JLCPCB для оцінки BOM: деталі зі складу JLCPCB (бібліотека для монтажу) тим самим
шляхом, що в майстрі нового замовлення JLCPCB — jlcpcb.services.parts_api.Client (пошук сайту jlcpcb.com за MPN /
словом, Open API за C-номером; кеш і пауза між запитами — там); ✋ вибір деталі спільний з майстром
(jlcpcb.JLCPartChoice — bom.match / bom.choose).

  Client(api=None)    — той самий інтерфейс, що suppliers.services.mouser.Client для bom.py і mouser_alt.py:
                        search_numbers(numbers, exact=True) (C-номер — Open API / сайт, MPN — пошук сайту; MPN, якого
                        немає на складі JLCPCB, — ще раз серед тих, що JLCPCB докупить: presale «buy», як «🌍» майстра),
                        search_keyword(text, limit) (🔁 аналоги за параметрами; на складі мало — ще й ті, що JLCPCB
                        докупить);
  part(p)             — деталь JLCPCB (parts_api.normalize) → словник деталі оцінки як mouser.part(): "mouser_pn" —
                        C-номер, "package" — «Basic · 0603», "library", "prefer" (Basic / Preferred — 0, Extended — 1:
                        Extended при монтажі коштує ще плату за завантаження котушки, JLCConfig.pcba_extended_fee),
                        "presale" — на складі JLCPCB немає, але JLCPCB докупить (передзамовлення), "obsolete" — JLCPCB
                        не продає (знято з виробництва / isBuyComponent = 0), "replacement" — заміна, яку радить сам
                        JLCPCB (C-номер, перевіряє 🔁);
  ready() / missing() — увімкнено «Пошук деталей на сайті JLCPCB» («⚙️ Налаштування JLCPCB»).

Ціни — у USD, як на jlcpcb.com, для монтажу на JLCPCB. Аналоги для позицій без деталі, без MPN («Resistor 4,7k 0402»)
і для деталей, яких JLCPCB не продає, bom.start шукає сам одразу після пошуку (platforms.info → auto_alt;
mouser_alt.find_many). Global Sourcing (деталі інших дистриб'юторів через JLCPCB) у пошуку сайту немає — ціни лише на
jlcpcb.com; для них — оцінки Mouser / DigiKey і «⚖️ Порівняти платформи».
"""
from __future__ import annotations

from jlcpcb.services import part_images
from suppliers.services.mouser import MouserError, norm

LIB_LABELS = {"basic": "Basic", "extended": "Extended", "preferred": "Preferred"}
SEARCH_SIZE = 30
KEYWORD_MAX = 50
KEYWORD_ENOUGH = 3              # стільки деталей на складі — передзамовлення не шукаємо
PARAMS_MAX = 30


def _https(url) -> str:
    url = str(url or "").strip()
    url = "https:" + url if url.startswith("//") else url
    return url if url[:8].lower() == "https://" else ""


def part(p: dict) -> dict:
    """Деталь JLCPCB (parts_api.normalize) → словник деталі оцінки BOM."""
    code = str(p.get("code") or "").upper()
    lib = str(p.get("library") or "")
    pkg = str(p.get("package") or "").strip()
    desc = str(p.get("description") or "").strip()
    if pkg and pkg.lower() not in desc.lower():
        desc = f"{desc} {pkg}".strip()
    stock = max(int(p.get("stock") or 0), 0)
    buyable = bool(p.get("buyable", True))
    params = {}
    for k, v in (p.get("attributes") or {}).items():
        k, v = str(k).strip(), str(v).strip()
        if k and v and v != "-" and len(params) < PARAMS_MAX:
            params[k] = v[:120]
    return {
        "platform": "jlcpcb", "mouser_pn": code, "pn": code,
        "mpn": str(p.get("mpn") or "").strip(), "manufacturer": str(p.get("manufacturer") or "").strip(),
        "description": desc[:300], "category": str(p.get("category") or "").strip(),
        "stock": stock, "availability": f"{stock} In Stock", "on_order": [],
        "min": max(int(p.get("min") or 1), 1), "mult": 1, "max": 0,
        "lead_time": "", "lead_days": None,
        "lifecycle": str(p.get("no_buy") or "").strip()[:120], "obsolete": not buyable and not stock,
        "replacement": str(p.get("alternative") or "").strip().upper(),
        "url": _https(p.get("url")), "datasheet": _https(p.get("datasheet")), "image": part_images.existing(code),
        "image_src": p.get("image_src") or "", "image_at": p.get("image_at"),     # 🖼 → part_images.fill
        "rohs": "", "reel": False, "package": " · ".join(x for x in (LIB_LABELS.get(lib, ""), pkg) if x),
        "library": lib, "prefer": 0 if lib in ("basic", "preferred") else 1,
        "presale": not stock and buyable, "marketplace": False, "seller": "",
        "restriction": str(p.get("no_buy") or "").strip()[:200] if not buyable else "",
        "breaks": [[int(q), str(price)] for q, price in (p.get("breaks") or [])],
        "currency": str(p.get("currency") or "USD").upper()[:3], "hts": {}, "params": params,
    }


def fill_images(parts: list) -> list:
    """🖼 Фото для деталей, які показуємо / зберігаємо (🔁 заміни, 🔎 пошук) — part_images.fill."""
    return part_images.fill(parts)


def backfill_estimate(estimate, report=None) -> int:
    """🖼 Фото деталям оцінки, у яких його немає (знайдені за C-номером через Open API JLCPCB) — після пошуку."""
    lines = [ln for ln in estimate.lines.all() if (ln.part or {}).get("mouser_pn")]
    before = {ln.pk: ((ln.part or {}).get("image"), [c.get("image") for c in ln.candidates or []]) for ln in lines}
    got = part_images.backfill([ln.part for ln in lines] + [c for ln in lines for c in ln.candidates or []
                                                            if isinstance(c, dict)], report=report)
    for ln in lines:
        if before[ln.pk] != ((ln.part or {}).get("image"), [c.get("image") for c in ln.candidates or []]):
            ln.save(update_fields=["part", "candidates"])
    return got


def _alive(parts: list) -> list:
    """Без деталей, яких JLCPCB не продає і немає на складі, — якщо є що інше."""
    live = [p for p in parts if not p["obsolete"]]
    return live or parts


def ready() -> bool:
    from jlcpcb.models import JLCConfig
    return bool(JLCConfig.get().parts_site_search)


MISSING = "вимкнено «Пошук деталей на сайті JLCPCB» — «⚙️ Налаштування JLCPCB»"


class Client:
    platform = "jlcpcb"

    def __init__(self, api=None):
        if api is None:
            from jlcpcb.services.parts_api import Client as PartsClient
            api = PartsClient()
        self.api = api
        self.progress = None                 # bom.match: report(текст) — сайт JLCPCB відповідає раз на секунду

    def _call(self, fn, *args, **kw):
        from jlcpcb.services.parts_api import PartsAPIError
        try:
            return fn(*args, **kw)
        except PartsAPIError as e:
            if not getattr(self.api, "site_enabled", True):
                raise MouserError(f"JLCPCB: {MISSING}.", code="no_key") from e
            raise MouserError(str(e)[:300], code="network", retryable=True) from e

    def search_numbers(self, numbers, exact=True) -> list:
        """Деталі за номерами: C-номер — деталь JLCPCB, інше — MPN (пошук сайту; exact — точний збіг MPN)."""
        from jlcpcb.services.parts_api import CODE_RE
        out, seen = [], set()
        codes = []
        for n in numbers:
            n = str(n or "").strip()
            if CODE_RE.match(n):
                codes.append(n.upper())
        if codes:
            out += [part(p) for p in self._call(self.api.details, sorted(set(codes)))]
        todo = len({norm(n) for n in numbers if n and not CODE_RE.match(str(n).strip())})
        for n in numbers:
            n = str(n or "").strip()
            k = norm(n)
            if not (3 <= len(n) <= 60) or CODE_RE.match(n) or k in seen:
                continue
            seen.add(k)
            if self.progress and todo > 5 and len(seen) % 5 == 0:
                self.progress(f"🟩 JLCPCB: {len(seen)} / {todo} номерів")
            mine = self._mpn(n, k, exact, "")
            if not any(p["stock"] for p in mine):         # 🌍 на складі JLCPCB немає — чи докупить JLCPCB
                mine += self._mpn(n, k, exact, "buy")
            out += _alive(mine)
        uniq, keys = [], set()
        for p in out:
            if p["mouser_pn"] and p["mouser_pn"] not in keys:
                keys.add(p["mouser_pn"])
                uniq.append(p)
        return part_images.fill(uniq)                     # 🖼 за номерами — кілька деталей: фото одразу

    def _mpn(self, n, k, exact, presale) -> list:
        found = [part(p) for p in self._call(self.api.search, n, size=SEARCH_SIZE, presale=presale)]
        return [p for p in found if norm(p["mpn"]) == k or (not exact and norm(p["mpn"]).startswith(k))]

    def search_keyword(self, text, limit=20) -> list:
        text = " ".join(str(text or "").split())[:120]
        if not text:
            return []
        size = max(1, min(int(limit or 20), KEYWORD_MAX))
        rows = _alive([part(p) for p in self._call(self.api.search, text, size=size)])
        if sum(1 for p in rows if p["stock"]) < KEYWORD_ENOUGH:
            have = {p["mouser_pn"] for p in rows}
            rows += [p for p in _alive([part(p) for p in self._call(self.api.search, text, size=size, presale="buy")])
                     if p["mouser_pn"] not in have]
        return rows
