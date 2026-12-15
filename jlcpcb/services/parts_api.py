"""
jlcpcb/services/parts_api.py — звідки Minerva бере деталі JLCPCB (бібліотека для монтажу).

Що дає JLCPCB (перевірено 08.12.2026, див. docs/guide/…/jlcpcb-new-order.md):
  • офіційний Open API (ті самі ключі, що для плат; JLCPCB вмикає розділ «Components» окремо для застосунку):
      POST /overseas/openapi/component/getComponentDetailByCode {"componentCodes": [...]} — деталь за C-номером:
           ціна за кількістю, склад, Basic / Extended, кількість паяних точок, параметри, даташит;
      POST /overseas/openapi/component/getPrivateComponentLibrary {currentPage, pageSize ≤ 30} — «My Parts»:
           що вже лежить у JLCPCB для нас (куплене з їхнього складу, через Global Sourcing, надіслане нами);
    пошуку за словом / MPN, монтажу (BOM / CPL), кошика, Global Sourcing і замін в Open API немає;
  • пошук на сайті jlcpcb.com (той самий, що на сторінці Parts; без ключа, неофіційний — JLCPCB може його змінити):
      POST https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList
           {keyword, currentPage, pageSize} → data.componentPageInfo.list — склад, ціни, Basic / Extended /
           Preferred, виробник, корпус, параметри, підказка заміни JLCPCB (componentAlternativesCode);
    вмикається в «⚙️ Налаштування JLCPCB» → «Пошук деталей на сайті JLCPCB» (JLCConfig.parts_site_search).

  Client.details(codes)   — деталі за C-номерами: Open API, а без дозволу «Components» (403) — пошук сайту за номером;
  Client.search(q, size, presale) — пошук за словом / MPN / C-номером (сайт); presale «stock» — лише на складі
                            JLCPCB, «buy» — немає на складі, але JLCPCB докупить (передзамовлення / Global Sourcing);
                            вимкнено — PartsAPIError з поясненням;
  Client.my_parts()       — «My Parts» {C-номер: {jlc, global, consigned, idle, total}} (кеш 30 хв);
  normalize(raw, source)  — будь-яка з відповідей → словник деталі Minerva (jlcpcb/services/parts.py).
Кеш пошуку — core.shared_cache, SEARCH_TTL; між запитами до сайту — щонайменше SITE_INTERVAL.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

from jlcpcb.services.api import JLCAPIClient, JLCAPIError

logger = logging.getLogger(__name__)

EP_DETAIL = "/overseas/openapi/component/getComponentDetailByCode"
EP_PRIVATE = "/overseas/openapi/component/getPrivateComponentLibrary"
SITE_SEARCH = "https://jlcpcb.com/api/overseas-pcb-order/v1/shoppingCart/smtGood/selectSmtComponentList"
SITE_PART = "https://jlcpcb.com/partdetail/"
SITE_TIMEOUT = 20
SITE_INTERVAL = 1.0          # с між запитами до сайту (усі процеси)
SEARCH_TTL = 6 * 3600
DETAIL_TTL = 6 * 3600
MY_PARTS_TTL = 30 * 60
DETAIL_BATCH = 100
SITE_PAGE_MAX = 50
PRESALE = ("stock", "buy")     # на складі JLCPCB / немає, але JLCPCB докупить
PRIVATE_PAGE = 30
PRIVATE_PAGES_MAX = 40
USER_AGENT = "Mozilla/5.0 (Minerva ERP; JLCPCB parts lookup)"
CODE_RE = re.compile(r"^C\d{1,9}$", re.I)
LIB = {"base": "basic", "basic": "basic", "expand": "extended", "extended": "extended", "preferred": "preferred"}


class PartsAPIError(Exception):
    pass


def _dec(v):
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def _int(v) -> int:
    try:
        return int(float(str(v).replace(",", "").strip()))
    except (TypeError, ValueError):
        return 0


def _clean_html(s) -> str:
    return re.sub(r"<[^>]+>", "", str(s or "")).strip()


def _breaks(rows, qty_key, price_key) -> list:
    out = []
    for r in rows or []:
        q, p = _int(r.get(qty_key)), _dec(r.get(price_key))
        if q and p is not None:
            out.append([q, str(p)])
    out.sort(key=lambda x: x[0])
    return out


def _estimate(v) -> str:
    """estimateDate сайту JLCPCB (коли деталь очікують на складі) → «20.12.2026»; немає — ''."""
    if v in (None, "", 0):
        return ""
    if isinstance(v, (int, float)) or str(v).isdigit():
        n = int(v)
        n = n // 1000 if n > 10 ** 11 else n
        try:
            return time.strftime("%d.%m.%Y", time.localtime(n))
        except (OverflowError, OSError, ValueError):
            return ""
    s = str(v).strip()[:10]
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s[8:10]}.{s[5:7]}.{s[0:4]}"
    return s


def normalize(raw: dict, source: str = "jlc") -> dict:
    """Офіційна відповідь (componentModel, priceRanges…) або сайту (componentModelEn, componentPrices…) → деталь."""
    if not isinstance(raw, dict):
        return {}
    code = str(raw.get("componentCode") or raw.get("lcscPart") or "").strip().upper()
    site = "componentModelEn" in raw or "componentPrices" in raw
    if site:
        attrs = {str(a.get("attribute_name_en") or ""): _clean_html(a.get("attribute_value_name"))
                 for a in raw.get("attributes") or [] if a.get("attribute_name_en")}
        breaks = _breaks(raw.get("componentPrices"), "startNumber", "productPrice")
        lib = LIB.get(str(raw.get("componentLibraryType") or "").lower(), "")
        if raw.get("preferredComponentFlag") and lib == "extended":
            lib = "preferred"
        url = SITE_PART + str(raw.get("urlSuffix") or "") if raw.get("urlSuffix") else ""
        out = {
            "code": code, "mpn": str(raw.get("componentModelEn") or "").strip(),
            "manufacturer": str(raw.get("componentBrandEn") or "").strip(),
            "description": _clean_html(raw.get("describe"))[:300],
            "package": str(raw.get("componentSpecificationEn") or "").strip(),
            "category": str(raw.get("firstSortName") or raw.get("componentTypeEn") or "").strip(),
            "library": lib, "stock": _int(raw.get("stockCount")), "breaks": breaks,
            "min": max(_int(raw.get("minPurchaseNum")), 1), "mult": 1,
            "loss": _int(raw.get("lossNumber")), "reel": _int(raw.get("encapsulationNumber")),
            "datasheet": str(raw.get("dataManualOfficialLink") or "").strip(),
            "lcsc_url": str(raw.get("lcscGoodsUrl") or "").strip(), "url": url,
            "alternative": str(raw.get("componentAlternativesCode") or "").strip().upper(),
            "joints": None, "attributes": attrs, "buyable": str(raw.get("isBuyComponent") or "1") == "1",
            "no_buy": str(raw.get("noBuyReason") or "").strip()[:200],
            "presale": _int(raw.get("canPresaleNumber")),
            # передзамовлення (деталі немає на складі): свої ступені ціни й мінімум; дата, коли JLCPCB її чекає
            "pre_breaks": _breaks(raw.get("buyComponentPrices"), "startNumber", "productPrice"),
            "pre_min": _int(raw.get("preMinPurchaseNum")), "estimate": _estimate(raw.get("estimateDate")),
            "jlc_source": str(raw.get("componentSource") or "").strip()[:20],
            # 🖼 підписане посилання сховища JLCPCB діє 30 хв — копія в Minerva: part_images.fill
            "image_src": str(raw.get("productBigImageAccessIdUrl") or raw.get("minImageAccessIdUrl") or "").strip(),
            "image_at": int(time.time()),
        }
    else:
        attrs = {str(a.get("parameterName") or ""): str(a.get("parameterValue") or "")
                 for a in raw.get("parameters") or [] if a.get("parameterName")}
        breaks = _breaks(raw.get("priceRanges"), "startQuantity", "unitPrice")
        out = {
            "code": code, "mpn": str(raw.get("componentModel") or "").strip(),
            "manufacturer": str(raw.get("componentBrand") or raw.get("manufacturer") or "").strip(),
            "description": str(raw.get("description") or "").strip()[:300],
            "package": str(raw.get("componentSpecification") or "").strip(),
            "category": str(raw.get("secondTypeName") or raw.get("firstTypeName") or "").strip(),
            "library": LIB.get(str(raw.get("libraryType") or "").lower(), ""), "stock": _int(raw.get("stockCount")),
            "breaks": breaks, "min": 1, "mult": 1, "loss": 0, "reel": 0,
            "datasheet": str(raw.get("datasheetUrl") or raw.get("dataManualUrl") or "").strip(),
            "lcsc_url": "", "url": SITE_PART + code if code else "", "alternative": "",
            "joints": _int(raw.get("solderJointCount")) or None, "attributes": attrs, "buyable": True, "no_buy": "",
            "presale": 0, "pre_breaks": [], "pre_min": 0, "estimate": "", "jlc_source": "",
        }
    out.update(source=source, currency="USD", supplier="JLCPCB" if source == "jlc" else "")
    return out


class Client:
    """Деталі JLCPCB. api — JLCAPIClient (тести підставляють свій), site — функція POST до сайту (тести — фейк)."""

    def __init__(self, api=None, site=None, site_enabled=None):
        from jlcpcb.models import JLCConfig
        cfg = JLCConfig.get()
        self.api = api if api is not None else (JLCAPIClient.from_config()
                                                if cfg.app_id and cfg.access_key and cfg.secret_key else None)
        self.site_enabled = cfg.parts_site_search if site_enabled is None else site_enabled
        self._site = site or _site_post
        self.official_ok = True          # стає False після 403 «Components» не дозволено

    # ── сайт ──
    def _site_search(self, keyword, page=1, size=30, presale="") -> list:
        from core.shared_cache import cache
        key = "jlc-site:" + hashlib.sha1(f"{keyword}|{page}|{size}|{presale}".encode()).hexdigest()
        hit = cache.get(key)
        if hit is not None:
            return hit
        body = {"keyword": keyword, "currentPage": page, "pageSize": size, "searchType": 2}
        if presale:
            body["presaleType"] = presale
        data = self._site(body)
        rows = ((data or {}).get("componentPageInfo") or {}).get("list") or []
        found = [normalize(r) for r in rows if isinstance(r, dict)]
        found = [p for p in found if p.get("code")]
        cache.set(key, found, SEARCH_TTL)
        return found

    def site_part(self, code) -> list:
        """Деталь за C-номером саме з пошуку сайту, без кешу (свіже посилання на фото — part_images.backfill)."""
        code = str(code or "").strip().upper()
        if not CODE_RE.match(code) or not self.site_enabled:
            return []
        data = self._site({"keyword": code, "currentPage": 1, "pageSize": 5, "searchType": 2})
        rows = ((data or {}).get("componentPageInfo") or {}).get("list") or []
        return [p for p in (normalize(r) for r in rows if isinstance(r, dict)) if p.get("code") == code]

    def search(self, q: str, size: int = 30, presale: str = "") -> list:
        q = " ".join(str(q or "").split())[:120]
        if not q:
            return []
        presale = presale if presale in PRESALE else ""
        if not self.site_enabled:
            if CODE_RE.match(q):
                return self.details([q])
            raise PartsAPIError("Пошук за словом / MPN у JLCPCB є лише на сайті jlcpcb.com — увімкніть «Пошук деталей "
                                "на сайті JLCPCB» у «⚙️ Налаштування JLCPCB». Без нього Minerva знаходить деталі "
                                "лише за C-номером.")
        return self._site_search(q, 1, min(max(int(size), 1), SITE_PAGE_MAX), presale)

    # ── офіційний API ──
    def details(self, codes) -> list:
        from core.shared_cache import cache
        codes = [c.strip().upper() for c in codes or [] if CODE_RE.match(str(c).strip())]
        out, missing = {}, []
        for c in dict.fromkeys(codes):
            hit = cache.get(f"jlc-part:{c}")
            if hit:
                out[c] = hit
            else:
                missing.append(c)
        if missing and self.api is not None and self.official_ok:
            for i in range(0, len(missing), DETAIL_BATCH):
                try:
                    data = self.api._request("POST", EP_DETAIL, body={"componentCodes": missing[i:i + DETAIL_BATCH]},
                                             timeout=30)
                except JLCAPIError as e:
                    if "403" in str(e) or "permission" in str(e).lower():
                        self.official_ok = False          # розділ «Components» ще не дозволено — далі сайтом
                        logger.info("JLC components API not allowed: %s", e)
                        break
                    raise PartsAPIError(f"JLCPCB: {e}") from e
                rows = data if isinstance(data, list) else (
                    (data or {}).get("componentDetailResponseVOList") or (data or {}).get("list") or [])
                for r in rows:
                    p = normalize(r)
                    if p.get("code"):
                        out[p["code"]] = p
        rest = [c for c in missing if c not in out]
        if rest and self.site_enabled:
            for c in rest[:40]:
                try:
                    for p in self._site_search(c, 1, 10):
                        if p["code"] == c:
                            prev = out.get(c)
                            out[c] = {**p, "joints": (prev or {}).get("joints")} if prev else p
                            break
                except PartsAPIError:
                    break
        # сайт знає виробника й Preferred, офіційний API — паяні точки: беремо, що є
        for c, p in out.items():
            cache.set(f"jlc-part:{c}", p, DETAIL_TTL)
        return [out[c] for c in codes if c in out]

    def my_parts(self) -> dict:
        """«My Parts» — {C-номер: {jlc, global, consigned, idle, total}}; без дозволу — {}."""
        from core.shared_cache import cache
        if self.api is None:
            return {}
        hit = cache.get("jlc-my-parts")
        if hit is not None:
            return hit
        out = {}
        try:
            for page in range(1, PRIVATE_PAGES_MAX + 1):
                data = self.api._request("POST", EP_PRIVATE, body={"currentPage": page, "pageSize": PRIVATE_PAGE},
                                         timeout=30)
                rows = data if isinstance(data, list) else ((data or {}).get("list") or (data or {}).get("records")
                                                            or (data or {}).get("componentList") or [])
                for r in rows:
                    code = str(r.get("componentCode") or "").upper()
                    if not code:
                        continue
                    n = {"jlc": _int(r.get("jlcpcbParts")), "global": _int(r.get("globalSourcingParts")),
                         "consigned": _int(r.get("consignedParts")), "idle": _int(r.get("idleStock")),
                         "mpn": str(r.get("componentModel") or "")}
                    n["total"] = n["jlc"] + n["global"] + n["consigned"]
                    out[code] = n
                if len(rows) < PRIVATE_PAGE:
                    break
        except JLCAPIError as e:
            logger.info("JLC my parts: %s", e)
            cache.set("jlc-my-parts", {}, 5 * 60)
            return {}
        cache.set("jlc-my-parts", out, MY_PARTS_TTL)
        return out


def _site_post(body: dict) -> dict:
    """Запит до пошуку сайту jlcpcb.com (лише ця фіксована адреса), не частіше SITE_INTERVAL."""
    from core.shared_cache import cache
    last = cache.get("jlc-site-last") or 0
    wait = SITE_INTERVAL - (time.time() - last)
    if 0 < wait <= SITE_INTERVAL:
        time.sleep(wait)
    cache.set("jlc-site-last", time.time(), 60)
    req = urllib.request.Request(SITE_SEARCH, data=json.dumps(body).encode("utf-8"), method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=SITE_TIMEOUT) as resp:
            raw = resp.read(4 * 1024 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise PartsAPIError(f"Пошук сайту JLCPCB: HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PartsAPIError(f"Пошук сайту JLCPCB недоступний: {getattr(e, 'reason', e)}") from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise PartsAPIError("Пошук сайту JLCPCB відповів не JSON — можливо, JLCPCB змінив сайт.") from e
    if str(data.get("code")) not in ("200", "0"):
        raise PartsAPIError(f"Пошук сайту JLCPCB: {data.get('message') or data.get('code')}")
    return data.get("data") or {}
