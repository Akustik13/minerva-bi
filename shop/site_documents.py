"""📄 Документи з сайту → тека замовлення Minerva.

Сайт сам формує й надсилає покупцю Bestellbestätigung (OC-…) і Rechnung (CI-…, ZUGFeRD) — документообіг сайту
(private/runtime/shop-documents). Minerva кожні 30 хв забирає надіслані PDF через api/shop/order-documents.php
(лише читання, підпис секретом вебхука — як payment-check.php):
  {"action": "list"}               → {"ok", "version", "time", "documents": [{order, minerva_id, kind, number,
                                      filename, title, receipt, sent_at, sha256, size, latest}, …]}
  {"action": "file", "sha256": …}  → сам PDF (лише документ, надісланий покупцю).
PDF лягає в media/orders/<джерело>/<номер>/ — його бачать картка замовлення, портал /marketplace/ і кабінет
покупця (shop.accounts.order_documents). Остання надіслана версія — під назвою сайту, попередні —
«Ersetzt_<дата>_<назва>». Той самий вміст удруге не з'являється; файл, який людина видалила з теки, Minerva не
повертає (запис лишається «у теці»).
"""
import hashlib
import logging
import os
import re
from datetime import datetime, timedelta, timezone as dt_tz

from django.utils import timezone

from .transfers import CheckError, endpoint, find_order, host_of, site_hooks, site_request

logger = logging.getLogger(__name__)

ENDPOINT = "order-documents.php"
INTERVAL_MINUTES = 30
MAX_PDF = 12 * 1024 * 1024        # як SHOP_DOC_MAX_PDF на сайті
MAX_DOCS = 2000
MAX_FETCH = 40                    # PDF за один запуск на сайт — решта наступного разу
LOCK_KEY = "shop-site-documents-run"
LOCK_SECONDS = 600
OLD_PREFIX = "Ersetzt_"           # попередні надіслані версії: не схожі на назви документів кабінету

NUMBER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SHA_RE = re.compile(r"^[a-f0-9]{64}$")
RECEIPT_RE = re.compile(r"^[a-f0-9]{16,64}$")
NAME_RE = re.compile(r"^[^/\\\x00-\x1f]{1,146}\.pdf$", re.I)   # далі — safe_name, як для вкладень листів
KINDS = ("confirmation", "invoice")


def _when(text) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return d if timezone.is_aware(d) else d.replace(tzinfo=dt_tz.utc)


def _text(v, n) -> str:
    return v.strip()[:n] if isinstance(v, str) else ""


def clean(data: dict) -> list[dict]:
    """Перелік документів сайту без сміття: лише відомі види, номери, назви PDF, відбитки й розміри."""
    out, seen = [], set()
    for d in (data.get("documents") if isinstance(data.get("documents"), list) else [])[:MAX_DOCS]:
        if not isinstance(d, dict):
            continue
        number, kind = _text(d.get("order"), 64), d.get("kind")
        receipt, sha = _text(d.get("receipt"), 64), _text(d.get("sha256"), 64)
        name, size = _text(d.get("filename"), 150), d.get("size")
        mid = d.get("minerva_id")
        mid = str(mid) if isinstance(mid, (int, str)) and str(mid).isdigit() else ""
        if (not NUMBER_RE.match(number) or kind not in KINDS or not RECEIPT_RE.match(receipt)
                or not SHA_RE.match(sha) or not NAME_RE.match(name) or os.path.basename(name) != name
                or not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_PDF
                or receipt in seen):
            continue
        seen.add(receipt)
        out.append({"order": number, "minerva_id": mid, "kind": kind, "number": _text(d.get("number"), 64),
                    "filename": name, "receipt": receipt, "sent_at": _when(d.get("sent_at")), "sha256": sha,
                    "size": size, "latest": d.get("latest") is True})
    return out


def _list(hook) -> list[dict]:
    r = site_request(hook, ENDPOINT, {"action": "list"})
    try:
        data = r.json()
    except ValueError:
        raise CheckError(f"Сайт відповів не JSON (HTTP {r.status_code}).")
    if r.status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
        raise CheckError(f"Сайт відмовив (HTTP {r.status_code}).")
    return clean(data)


def _fetch(hook, sha: str) -> bytes:
    """PDF з сайту: лише якщо це справді той документ (відбиток, початок %PDF, розмір)."""
    r = site_request(hook, ENDPOINT, {"action": "file", "sha256": sha}, stream=True)
    try:
        if r.status_code != 200:
            raise CheckError(f"Сайт не віддав файл (HTTP {r.status_code}).")
        data = b""
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) > MAX_PDF:
                raise CheckError("Файл завеликий.")
    finally:
        r.close()
    if not data.startswith(b"%PDF") or hashlib.sha256(data).hexdigest() != sha:
        raise CheckError("Файл з сайту не збігся з відбитком документа.")
    return data


# ── Запуск ───────────────────────────────────────────────────────────────────

def due(shop, now=None) -> bool:
    now = now or timezone.now()
    last = _when((shop.documents_check or {}).get("at"))
    return last is None or now - last >= timedelta(minutes=INTERVAL_MINUTES)


def run(force: bool = False, now=None) -> list:
    """Усі магазини з підключеним сайтом (cron — лише коли настав час). → [(магазин, підсумок)]."""
    from core.shared_cache import cache
    from .models import Shop
    now = now or timezone.now()
    if not cache.add(LOCK_KEY, now.isoformat(), LOCK_SECONDS):
        return []
    try:
        out = []
        for shop in Shop.objects.order_by("pk"):
            if (force or due(shop, now)) and site_hooks(shop):
                out.append((shop, check_shop(shop, now=now)))
        return out
    finally:
        cache.delete(LOCK_KEY)


def check_shop(shop, now=None) -> dict:
    """Забрати з кожного сайту магазину надіслані документи й покласти нові в теки замовлень."""
    from .models import Shop
    now = now or timezone.now()
    prev = shop.documents_check if isinstance(shop.documents_check, dict) else {}
    prev_sites = prev.get("sites") if isinstance(prev.get("sites"), dict) else {}
    sites, total = {}, {"new": 0, "saved": 0, "waiting": 0, "errors": 0}
    for hook in site_hooks(shop):
        url = endpoint(hook, ENDPOINT)
        host = host_of(url)
        old = prev_sites.get(host) if isinstance(prev_sites.get(host), dict) else {}
        entry = {"at": now.isoformat(), "url": url, "last_ok": old.get("last_ok"), "count": old.get("count", 0)}
        try:
            docs = _list(hook)
        except CheckError as e:
            entry.update(ok=False, error=str(e)[:300])
        else:
            stats = apply(shop, hook, host, docs)
            entry.update(ok=True, error="", last_ok=now.isoformat(), count=len(docs))
            for k in total:
                total[k] += stats.get(k, 0)
        sites[host] = entry
    total["sites"] = len(sites)
    total["site_errors"] = sum(1 for e in sites.values() if not e.get("ok"))
    state = {"at": now.isoformat(), "sites": sites, "last": total}
    Shop.objects.filter(pk=shop.pk).update(documents_check=state)
    shop.documents_check = state
    return total


def apply(shop, hook, host: str, docs: list[dict]) -> dict:
    """Нові квитанції → записи; кожен ще не збережений документ — у теку замовлення (найстаріші спершу)."""
    from django.db import IntegrityError, transaction
    from .models import ShopSiteDocument as D
    stats = {"new": 0, "saved": 0, "waiting": 0, "errors": 0}
    fetched = 0
    epoch = datetime(2000, 1, 1, tzinfo=dt_tz.utc)
    for d in sorted(docs, key=lambda x: (x["sent_at"] or epoch, x["receipt"])):
        try:
            with transaction.atomic():
                row, created = D.objects.get_or_create(
                    shop=shop, receipt_id=d["receipt"],
                    defaults={"site": host[:200], "order_number": d["order"], "kind": d["kind"],
                              "number": d["number"], "filename": d["filename"], "sent_at": d["sent_at"],
                              "sha256": d["sha256"], "size": d["size"], "latest": d["latest"],
                              "state": D.WAITING})
        except IntegrityError:          # паралельний запуск уже записав
            continue
        stats["new"] += int(created)
        if row.latest != d["latest"]:
            D.objects.filter(pk=row.pk).update(latest=d["latest"])
            row.latest = d["latest"]
        if row.state == D.SAVED:
            continue
        if fetched >= MAX_FETCH:
            continue
        try:
            outcome, did_fetch = save(row, hook, d)
        except CheckError as e:          # сайт не віддав файл або віддав не той
            _mark(row, D.ERROR, str(e))
            outcome, did_fetch = D.ERROR, True
        except Exception as e:  # noqa: BLE001 — один документ не зупиняє решту
            logger.warning("Shop documents %s %s: %s", shop.slug, d["receipt"], e)
            _mark(row, D.ERROR, f"Не вдалося зберегти: {type(e).__name__}.")
            outcome, did_fetch = D.ERROR, False
        fetched += int(did_fetch)
        stats["saved" if outcome == D.SAVED else "waiting" if outcome == D.WAITING else "errors"] += 1
    return stats


def _mark(row, state, note="", **fields):
    from .models import ShopSiteDocument as D
    fields.update(state=state, note=note[:300], updated_at=timezone.now())
    D.objects.filter(pk=row.pk).update(**fields)
    for k, v in fields.items():
        setattr(row, k, v)


def old_name(row, name: str) -> str:
    day = timezone.localtime(row.sent_at).date().isoformat() if row.sent_at else "alt"
    return f"{OLD_PREFIX}{day}_{name}"


def save(row, hook, d, data: bytes | None = None) -> tuple[str, bool]:
    """Один документ → тека замовлення. → (стан, чи завантажували файл з сайту). data — PDF, який сайт уже
    надіслав сам (зворотний канал shop/doc_versions.record_shop_send): тоді з сайту нічого не завантажується."""
    from email_assistant.attachment_docs import _folder_hashes, _unique, _write, order_dir, safe_name
    from .models import ShopSiteDocument as D
    order = find_order(row.shop, row.order_number)
    if order is None:
        _mark(row, D.WAITING, "Замовлення з таким номером у Minerva ще немає.")
        return D.WAITING, False
    if d["minerva_id"] and d["minerva_id"] != str(order.pk):
        _mark(row, D.ERROR, "Номер замовлення є в Minerva, але сайт вважає його іншим замовленням — перевірте.",
              order=order)
        return D.ERROR, False
    folder = order_dir(order)
    known = _folder_hashes(folder)
    if row.sha256 in known:             # уже лежить у теці (менеджер зберіг сам або інша квитанція того ж PDF)
        _mark(row, D.SAVED, "Такий файл уже був у теці замовлення.", order=order, saved_as=known[row.sha256])
        return D.SAVED, False
    if data is None:
        data = _fetch(hook, row.sha256)
    name = safe_name(row.filename)
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    if row.latest:
        target = name
        if (folder / name).exists():
            prev = (D.objects.filter(shop=row.shop, order=order, kind=row.kind, state=D.SAVED, saved_as=name)
                    .exclude(pk=row.pk).order_by("-sent_at", "-pk").first())
            if prev is not None and known.get(prev.sha256) == name:
                moved = _unique(folder, old_name(prev, name))
                os.replace(folder / name, folder / moved)
                _mark(prev, D.SAVED, "Замінено новішою версією.", saved_as=moved)
            else:
                target = _unique(folder, name)
    else:
        target = _unique(folder, old_name(row, name))
    _write(folder, target, data)
    if row.sent_at:
        try:
            stamp = row.sent_at.timestamp()
            os.utime(folder / target, (stamp, stamp))   # дата документа в картці й кабінеті — коли надіслано
        except OSError:
            pass
    _mark(row, D.SAVED, "", order=order, saved_as=target)
    from .doc_versions import touch
    touch(order)
    return D.SAVED, True


# ── Показ ────────────────────────────────────────────────────────────────────

def site_lines(shop) -> list[dict]:
    st = shop.documents_check if isinstance(shop.documents_check, dict) else {}
    out = []
    for host, e in (st.get("sites") or {}).items():
        if isinstance(e, dict):
            out.append({"host": host, "ok": bool(e.get("ok")), "error": e.get("error") or "",
                        "at": _when(e.get("at")), "last_ok": _when(e.get("last_ok")), "count": e.get("count", 0)})
    return out


def counts(shop) -> dict:
    from django.db.models import Count
    from .models import ShopSiteDocument as D
    return dict(D.objects.filter(shop=shop).values_list("state").annotate(n=Count("pk")).values_list("state", "n"))
