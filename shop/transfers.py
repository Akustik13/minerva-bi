"""💶 Перекази за замовленнями сайту (Vorkasse, Rechnung) — Minerva сама забирає з сайту, які перекази він розпізнав.

Сайт (скрипт на хостингу) раз на 30 хв читає надходження на рахунок за 30 днів і лишає лише ті, де в призначенні рівно
один номер замовлення PO-…: номер, дата, сума в центах, відбиток запису. Імен платників і рахунків там немає. Сам сайт
звіряє їх лише із замовленнями свого «документообігу» (оформленими після його запуску) — старіші замовлення оплачені,
але в Minerva лишаються «Не оплачено». Тому Minerva забирає ці записи сама (POST api/shop/payment-check.php, підпис
секретом вебхука сайту — як confirmations.php) і звіряє з УСІМА своїми замовленнями магазину:

- сума збіглась (один переказ або кілька разом), замовлення з передоплатою / рахунком, не оплачене й не скасоване,
  переказ не раніший за замовлення → «Оплачено» (референс FINTS-…, як ставить сайт) — далі правило магазину
  «Після оплати — статус» (shop/paid_status.py: «Отримано» → «В обробці»), сповіщення команді «team_transfer»;
- інакше (сума інша, замовлення скасоване / уже оплачене й переказ зайвий, номера немає, переказ раніший, інший спосіб
  оплати) → «⚠️ Перевірте»: сповіщення «team_transfer_check» і рішення людини в картці замовлення / «💶 Перекази»;
- стан читання надходжень на сайті (коли востаннє вдалося, чи чекає підтвердження) — у картці магазину, сповіщення,
  коли перевірка на сайті зупинилась або сайт не відповідає.
Кожен запис — `ShopTransfer` (один на відбиток), тож повторний запуск нічого не дублює.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
from urllib.parse import urlsplit

import requests
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

ENDPOINT = "payment-check.php"
HOOK_TAIL = "/api/shop/webhook.php"
TIMEOUT = 30
INTERVAL_MINUTES = 30
READER_STALE_HOURS = 6      # сайт не читав надходження довше — «зупинилось»
SELF_HEALING = ("reader_configuration_error", "reader_error")   # збої читання, які сайт пробує сам ще раз
FETCH_ALERT_HOURS = 6       # Minerva не може дістати сайт довше — сповіщення (лише якщо колись уже вдавалось)
MAX_BOOKINGS = 1000
PAY_METHODS = ("prepayment", "invoice")
REF_PREFIX = "FINTS-"       # як ставить сайт (shop_doc_sync_order) — той самий запис, той самий референс
LOCK_KEY = "shop-transfers-run"
LOCK_SECONDS = 300

ORDER_RE = re.compile(r"^PO-\d{1,12}-\d{1,6}$")
ID_RE = re.compile(r"^[a-f0-9]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CUR_RE = re.compile(r"^[A-Z]{3}$")

READER_TEXT = {
    "ok": "✓ читає надходження",
    "authorization_required": "⚠️ чекає підтвердження входу на рахунок (BestSign) — потрібна людина з доступом до сайту",
    "configuration_error": "⚠️ налаштування читання на сайті неповні або помилкові",
    "bank_rejected": "⚠️ вхід на рахунок відхилено — сайт більше не пробує сам",
    "error": "⚠️ помилка під час читання",
}
# Примітка рядка (мовою Minerva) і сповіщення команді (мова команди магазину: de / en)
NOTES = {
    "paid_auto": "Сума збіглася — Minerva позначила «Оплачено».",
    "paid_site": "Сайт уже сам позначив оплату.",
    "paid_before": "Замовлення вже було позначене оплаченим.",
    "less": "Надійшло {paid}, а замовлення на {expected} — менше.",
    "more": "Надійшло {paid}, а замовлення на {expected} — більше (оплачено двічі?).",
    "double": "Замовлення вже оплачене онлайн (Stripe), а надійшов ще й переказ {paid} — оплачено двічі?",
    "cancelled": "Замовлення скасоване — можливо, гроші треба повернути.",
    "method": "Спосіб оплати замовлення — «{method}», а надійшов переказ.",
    "vat": "Для замовлення невідома ставка ПДВ — суму не перевірити.",
    "currency": "Переказ у {currency}, а замовлення в {order_currency}.",
    "early": "Переказ від {date} — раніше, ніж замовлення ({order_date}).",
    "unknown": "Замовлення з таким номером у Minerva немає.",
}
TEAM = {
    "less": {"de": "{number}: eingegangen {paid}, erwartet {expected}",
             "en": "{number}: received {paid}, expected {expected}"},
    "more": {"de": "{number}: eingegangen {paid}, mehr als erwartet ({expected})",
             "en": "{number}: received {paid}, more than expected ({expected})"},
    "double": {"de": "{number}: bereits online bezahlt (Stripe), zusätzlich Überweisung {paid}",
               "en": "{number}: already paid online (Stripe), plus a transfer of {paid}"},
    "cancelled": {"de": "{number}: Überweisung {paid} für eine stornierte Bestellung",
                  "en": "{number}: transfer {paid} for a cancelled order"},
    "method": {"de": "{number}: Überweisung {paid}, Zahlungsart der Bestellung: {method}",
               "en": "{number}: transfer {paid}, payment method of the order: {method}"},
    "vat": {"de": "{number}: Überweisung {paid}, MwSt.-Satz der Bestellung unbekannt",
            "en": "{number}: transfer {paid}, VAT rate of the order unknown"},
    "currency": {"de": "{number}: Überweisung in {currency}, Bestellung in {order_currency}",
                 "en": "{number}: transfer in {currency}, order in {order_currency}"},
    "early": {"de": "{number}: Überweisung vom {date} ist älter als die Bestellung ({order_date})",
              "en": "{number}: transfer of {date} is older than the order ({order_date})"},
    "unknown": {"de": "{number}: Überweisung {paid} — Bestellnummer in Minerva nicht gefunden",
                "en": "{number}: transfer {paid} — order number not found in Minerva"},
    "fetch": {"de": "Website {site}: Zahlungsabgleich nicht erreichbar",
              "en": "Website {site}: payment check not reachable"},
    "reader_off": {"de": "Website {site}: Lesen der Zahlungseingänge ist ausgeschaltet",
                   "en": "Website {site}: reading incoming payments is switched off"},
    "reader_stale": {"de": "Website {site}: Zahlungseingänge seit {hours} Std. nicht gelesen",
                     "en": "Website {site}: incoming payments not read for {hours} h"},
    "reader_authorization_required": {"de": "Website {site}: Freigabe für den Kontozugriff erforderlich",
                                      "en": "Website {site}: account access needs approval"},
    "reader_configuration_error": {"de": "Website {site}: Einstellungen zum Lesen der Zahlungseingänge prüfen",
                                   "en": "Website {site}: check the settings for reading incoming payments"},
    "reader_bank_rejected": {"de": "Website {site}: Anmeldung zum Konto abgewiesen",
                             "en": "Website {site}: account sign-in rejected"},
    "reader_error": {"de": "Website {site}: Fehler beim Lesen der Zahlungseingänge",
                     "en": "Website {site}: error while reading incoming payments"},
}


class CheckError(Exception):
    pass


class TransferError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


# ── Сайт ─────────────────────────────────────────────────────────────────────

def site_hooks(shop) -> list:
    """Активні вебхуки сайту цього магазину (…/api/shop/webhook.php) — без повторів адреси."""
    from api.models import Webhook
    from api.webhooks import hook_shop
    out, seen = [], set()
    for h in Webhook.objects.filter(is_active=True).order_by("pk"):
        if not h.url.rstrip("/").endswith(HOOK_TAIL):
            continue
        owner = hook_shop(h)
        url = endpoint(h)
        if owner is None or owner.pk != shop.pk or url in seen:
            continue
        seen.add(url)
        out.append(h)
    return out


def endpoint(hook, name: str = ENDPOINT) -> str:
    url = hook.url.rstrip("/")
    return url[: -len("webhook.php")] + name


def host_of(url: str) -> str:
    return urlsplit(url).netloc or url


def site_request(hook, name: str, payload: dict, stream: bool = False):
    """Підписаний POST до файлу сайту api/shop/<name> (як confirmations.php): → requests.Response з кодом 200 або
    іншим, крім 401 / 404 / переадресації (для них — CheckError зі зрозумілим текстом)."""
    from api.webhooks import sign, unsafe_target
    url = endpoint(hook, name)
    if not url.startswith(("https://", "http://")):
        raise CheckError("Некоректна адреса сайту.")
    why = unsafe_target(url, allow_private=True)
    if why:
        raise CheckError(why)
    body = json.dumps(payload, separators=(",", ":"))
    try:
        r = requests.post(url, data=body.encode("ascii"), timeout=TIMEOUT, allow_redirects=False, stream=stream,
                          headers={"Content-Type": "application/json", "X-Minerva-Signature": sign(hook.secret, body),
                                   "User-Agent": "Minerva"})
    except requests.RequestException as e:
        raise CheckError(f"Сайт не відповів ({type(e).__name__}).")
    if r.status_code == 401:
        raise CheckError("Сайт не прийняв підпис: секрет вебхука в Minerva і на сайті різний.")
    if r.status_code == 404:
        raise CheckError(f"На сайті ще немає api/shop/{name} — файл не залито.")
    if 300 <= r.status_code < 400:
        raise CheckError(f"Сайт переадресовує запит ({r.status_code}) — перевірте адресу вебхука (www?).")
    return r


def _post(hook) -> dict:
    r = site_request(hook, ENDPOINT, {"action": "status"})
    try:
        data = r.json()
    except ValueError:
        raise CheckError(f"Сайт відповів не JSON (HTTP {r.status_code}).")
    if r.status_code != 200 or not isinstance(data, dict) or not data.get("ok"):
        raise CheckError(f"Сайт відмовив (HTTP {r.status_code}).")
    return data


def _short(v, n=40) -> str:
    return str(v)[:n] if isinstance(v, str) else ""


def _state(entry) -> dict:
    entry = entry if isinstance(entry, dict) else {}
    out = {k: _short(entry.get(k)) for k in ("state", "checked", "success") if isinstance(entry.get(k), str)}
    out.update({k: entry[k] for k in ("recognized", "ok", "error") if isinstance(entry.get(k), int)})
    return out


def clean(data: dict) -> dict:
    """Відповідь сайту → лише перевірені поля. Записи з неправильним номером, датою, сумою, валютою чи відбитком
    відкидаються."""
    flags = data.get("flags") if isinstance(data.get("flags"), dict) else {}
    bookings = []
    for t in data.get("bookings") if isinstance(data.get("bookings"), list) else []:
        if not isinstance(t, dict):
            continue
        number = str(t.get("order") or "").upper()
        day, cents = str(t.get("date") or ""), t.get("cents")
        cur, bid = str(t.get("currency") or "").upper(), str(t.get("id") or "")
        if (not ORDER_RE.match(number) or not DATE_RE.match(day) or isinstance(cents, bool)
                or not isinstance(cents, int) or cents <= 0 or not CUR_RE.match(cur) or not ID_RE.match(bid)):
            continue
        try:
            when = date.fromisoformat(day)
        except ValueError:
            continue
        bookings.append({"order": number, "date": when, "cents": cents, "currency": cur, "id": bid})
        if len(bookings) >= MAX_BOOKINGS:
            break
    names = ("workflow_enabled", "sync_enabled", "reader_enabled", "documents_enabled")
    return {"flags": {k: bool(flags.get(k)) for k in names if k in flags},
            "reader": _state(data.get("reader")), "sync": _state(data.get("sync")),
            "bookings_at": _short(data.get("bookings_at")) or None, "bookings": bookings}


# ── Запуск ───────────────────────────────────────────────────────────────────

def _when(text) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return d if timezone.is_aware(d) else d.replace(tzinfo=dt_tz.utc)


def due(shop, now=None) -> bool:
    now = now or timezone.now()
    last = _when((shop.transfer_check or {}).get("at"))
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
            if not force and not due(shop, now):
                continue
            if not site_hooks(shop):
                continue
            out.append((shop, check_shop(shop, now=now)))
        return out
    finally:
        cache.delete(LOCK_KEY)


def check_shop(shop, now=None) -> dict:
    """Забрати з кожного сайту магазину розпізнані перекази й стан перевірки, звірити, повідомити."""
    from .models import Shop
    now = now or timezone.now()
    prev = shop.transfer_check if isinstance(shop.transfer_check, dict) else {}
    prev_sites = prev.get("sites") if isinstance(prev.get("sites"), dict) else {}
    sites, bookings = {}, {}
    for hook in site_hooks(shop):
        url = endpoint(hook)
        host = host_of(url)
        old = prev_sites.get(host) if isinstance(prev_sites.get(host), dict) else {}
        entry = {"at": now.isoformat(), "url": url, "last_ok": old.get("last_ok")}
        try:
            data = clean(_post(hook))
        except CheckError as e:
            entry.update(ok=False, error=str(e)[:300], failing_since=old.get("failing_since") or now.isoformat(),
                         flags=old.get("flags") or {}, reader=old.get("reader") or {}, sync=old.get("sync") or {},
                         bookings_at=old.get("bookings_at"), count=old.get("count", 0))
        else:
            entry.update(ok=True, error="", last_ok=now.isoformat(), failing_since=None, flags=data["flags"],
                         reader=data["reader"], sync=data["sync"], bookings_at=data["bookings_at"],
                         count=len(data["bookings"]))
            for b in data["bookings"]:
                bookings.setdefault(b["id"], dict(b, site=host))
        sites[host] = entry
    result = apply_bookings(shop, list(bookings.values()), now=now)
    alerts = _site_alerts(shop, sites, prev.get("alerts") if isinstance(prev.get("alerts"), dict) else {}, now)
    result["sites"] = len(sites)
    result["errors"] = sum(1 for e in sites.values() if not e.get("ok"))
    state = {"at": now.isoformat(), "sites": sites, "alerts": alerts,
             "last": {k: result[k] for k in ("new", "paid", "review") if k in result}}
    Shop.objects.filter(pk=shop.pk).update(transfer_check=state)
    shop.transfer_check = state
    return result


# ── Звірка ───────────────────────────────────────────────────────────────────

def find_order(shop, number: str):
    from sales.models import SalesOrder
    return (SalesOrder.objects.filter(order_number__iexact=number)
            .filter(Q(shop_info__shop=shop) | Q(source=shop.slug)).order_by("pk").first())


def order_amount(order) -> tuple[Decimal | None, str]:
    """(брутто замовлення, валюта) — так само, як сума онлайн-оплати (нетто + доставка + ПДВ); None — без ставки ПДВ."""
    from .payments import PaymentError
    from .payments import order_amount as amount
    try:
        gross, currency, _items = amount(order)
    except PaymentError:
        return None, (order.currency or "EUR").upper()
    except Exception:  # noqa: BLE001 — немає shop_info тощо
        return None, (order.currency or "EUR").upper()
    return gross, currency


def money(amount, currency: str, lang: str = "uk") -> str:
    from .payments import _money_text
    return _money_text(Decimal(amount), currency, "de" if lang in ("de", "uk") else "en")


def _day(d) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def apply_bookings(shop, bookings: list, now=None) -> dict:
    """Нові записи → ShopTransfer; кожне замовлення з новими або ще не вирішеними записами звіряється заново."""
    from .models import ShopTransfer
    now = now or timezone.now()
    first = not ShopTransfer.objects.filter(shop=shop).exists()
    numbers, new = set(), 0
    for b in bookings:
        try:
            with transaction.atomic():
                _obj, created = ShopTransfer.objects.get_or_create(
                    shop=shop, booking_id=b["id"],
                    defaults={"site": b.get("site", "")[:200], "order_number": b["order"], "booked_on": b["date"],
                              "amount": Decimal(b["cents"]) / 100, "currency": b["currency"],
                              "state": ShopTransfer.REVIEW})
        except IntegrityError:   # паралельний запуск уже записав
            continue
        if created:
            new += 1
            numbers.add(b["order"])
    numbers |= set(ShopTransfer.objects.filter(shop=shop, state__in=ShopTransfer.OPEN)
                   .values_list("order_number", flat=True))
    stats = {"new": new, "paid": 0, "review": 0, "known": 0}
    for number in sorted(numbers):
        try:
            outcome = evaluate(shop, number, quiet=first, now=now)
        except Exception as e:  # noqa: BLE001 — одне замовлення не зупиняє решту
            logger.warning("Shop transfers %s %s: %s", shop.slug, number, e)
            continue
        stats[outcome] = stats.get(outcome, 0) + 1
    return stats


def evaluate(shop, number: str, quiet: bool = False, now=None) -> str:
    """Звірити записи одного номера. → paid / review / known (уже оплачено) / none."""
    from .models import ShopTransfer
    now = now or timezone.now()
    rows = list(ShopTransfer.objects.filter(shop=shop, order_number=number)
                .exclude(state=ShopTransfer.DISMISSED).order_by("booked_on", "pk"))
    pending = [r for r in rows if r.state in ShopTransfer.OPEN]
    if not pending:
        return "none"
    order = find_order(shop, number)
    lang = shop.team_lang if shop.team_lang in ("de", "en") else "de"
    if order is None:
        _set(pending, ShopTransfer.UNKNOWN, NOTES["unknown"], None, None)
        for r in pending:
            _alert_row(shop, r, "unknown", lang, number=number, paid=money(r.amount, r.currency, lang))
        return "review"
    expected, currency = order_amount(order)
    total = sum((r.amount for r in rows), Decimal("0"))
    paid_text = money(total, rows[0].currency, lang)
    ctx = {"number": order.order_number, "paid": paid_text,
           "expected": money(expected, currency, lang) if expected is not None else "—"}
    problem = None
    if order.status == "cancelled":
        problem = ("cancelled", {})
    elif order.payment_status == "paid":
        from .models import ShopPayment
        if order.shop_payments.filter(status=ShopPayment.PAID).exists():
            problem = ("double", {})
        elif expected is not None and total > expected:
            problem = ("more", {})
        else:
            site = (order.payment_reference or "").startswith(REF_PREFIX)
            _set(pending, ShopTransfer.PAID_BEFORE, NOTES["paid_site" if site else "paid_before"], order, expected)
            if site:      # сайт позначив оплату цим переказом — день зарахування відомий
                _payment_date(order, rows)
            if not quiet:
                _paid_notice(shop, order, pending, lang)
            return "known"
    elif order.payment_method not in PAY_METHODS:
        problem = ("method", {"method": order.get_payment_method_display() or "—"})
    elif expected is None:
        problem = ("vat", {})
    elif any(r.currency != currency for r in rows):
        problem = ("currency", {"currency": rows[0].currency, "order_currency": currency})
    elif order.order_date and any(r.booked_on < order.order_date for r in rows):
        early = min(r.booked_on for r in rows)
        problem = ("early", {"date": _day(early), "order_date": _day(order.order_date)})
    elif total == expected:
        if _mark_paid(order, REF_PREFIX + pending[0].booking_id[:40]):
            _set(pending, ShopTransfer.PAID_AUTO, NOTES["paid_auto"], order, expected)
            _payment_date(order, rows)
            _paid_notice(shop, order, rows, lang)
            return "paid"
        return evaluate(shop, number, quiet=quiet, now=now) if _changed_meanwhile(order) else "none"
    elif total < expected:
        problem = ("less", {})
    else:
        problem = ("more", {})
    code, extra = problem
    note_ctx = dict(ctx, paid=money(total, rows[0].currency), **extra,
                    expected=money(expected, currency) if expected is not None else "—")
    _set(pending, ShopTransfer.REVIEW, NOTES[code].format(**note_ctx), order, expected)
    for r in pending:
        _alert_row(shop, r, code, lang, **dict(ctx, **extra))
    return "review"


def _payment_date(order, rows) -> None:
    from .bridge import transfer_paid
    try:
        transfer_paid(order, rows)
    except Exception:  # noqa: BLE001 — день оплати не головне: позначка «оплачено» вже є
        logger.exception("Shop transfer: payment date for %s", order.order_number)


def _changed_meanwhile(order) -> bool:
    """Позначити не вдалося: хтось паралельно оплатив / скасував — тоді звірити ще раз (уже з новим станом)."""
    from sales.models import SalesOrder
    now = SalesOrder.objects.filter(pk=order.pk).values_list("payment_status", "status").first()
    return bool(now) and (now[0] == "paid" or now[1] == "cancelled")


def _set(rows, state, note, order, expected):
    from .models import ShopTransfer
    ShopTransfer.objects.filter(pk__in=[r.pk for r in rows]).update(
        state=state, note=note[:300], order=order, expected=expected, updated_at=timezone.now())
    for r in rows:
        r.state, r.note, r.order, r.expected = state, note[:300], order, expected


def _mark_paid(order, ref: str) -> bool:
    """«Оплачено» без людини (як PATCH сайту): лише поле оплати; правило «Після оплати — статус» — сигналом."""
    from sales.models import SalesOrder
    with transaction.atomic():
        o = SalesOrder.objects.select_for_update().filter(pk=order.pk).first()
        if o is None or o.payment_status == "paid" or o.status == "cancelled":
            return False
        o.payment_status, o.payment_reference = "paid", ref[:128]
        o.save(update_fields=["payment_status", "payment_reference"])
    logger.info("Shop transfer: order %s paid (%s)", o.order_number, ref)
    order.payment_status, order.payment_reference = "paid", ref[:128]
    return True


# ── Сповіщення ───────────────────────────────────────────────────────────────

def minerva_link(path: str) -> str:
    try:
        from config.models import SystemSettings
        s = SystemSettings.objects.filter(pk=1).first()
        if s is not None and s.site_domain:
            return s.site_url.rstrip("/") + path
    except Exception:  # noqa: BLE001
        pass
    return ""


def _claim(rows) -> list:
    """Рядки, про які ще не повідомляли (атомарно — паралельний запуск не повторить)."""
    from .models import ShopTransfer
    out = []
    for r in rows:
        if ShopTransfer.objects.filter(pk=r.pk, notified_at__isnull=True).update(notified_at=timezone.now()):
            out.append(r)
    return out


def _paid_notice(shop, order, rows, lang):
    from django.urls import reverse
    from .mail import notify_team
    fresh = _claim(rows)
    if not fresh:
        return
    total = sum((r.amount for r in rows), Decimal("0"))
    days = ", ".join(sorted({_day(r.booked_on) for r in rows}))
    notify_team(shop, "team_transfer", number=order.order_number, amount=money(total, rows[0].currency, lang),
                customer=order.client or order.email or "—", date=days,
                url=minerva_link(reverse("admin:sales_salesorder_change", args=[order.pk])))


def _alert_row(shop, row, code, lang, **ctx):
    from django.urls import reverse
    from .mail import notify_team
    if not _claim([row]):
        return
    problem = TEAM[code][lang].format(**{k: str(v) for k, v in ctx.items()})
    path = (reverse("admin:sales_salesorder_change", args=[row.order_id]) if row.order_id
            else reverse("admin:shop_shoptransfer_changelist") + "?state__exact=" + row.state)
    notify_team(shop, "team_transfer_check", problem=problem, details=minerva_link(path) or path)


def site_problem(entry: dict, now) -> tuple[str, dict] | None:
    """(код, дані) проблеми сайту або None. Не відповідає — лише якщо колись уже відповідав і довше FETCH_ALERT_HOURS."""
    if not entry.get("ok"):
        since = _when(entry.get("failing_since"))
        if entry.get("last_ok") and since and now - since >= timedelta(hours=FETCH_ALERT_HOURS):
            return "fetch", {}
        return None
    if entry.get("flags", {}).get("reader_enabled") is False:
        return "reader_off", {}
    reader = entry.get("reader") or {}
    state = reader.get("state") or ""
    if state and state != "ok":
        return ("reader_" + state if ("reader_" + state) in TEAM else "reader_error"), {}
    success = _when(reader.get("success"))
    if reader and success and now - success >= timedelta(hours=READER_STALE_HOURS):
        return "reader_stale", {"hours": int((now - success).total_seconds() // 3600)}
    return None


def _read_recently(entry: dict, now) -> bool:
    """Останнє вдале читання надходжень на сайті — менше ніж READER_STALE_HOURS тому."""
    success = _when((entry.get("reader") or {}).get("success"))
    return bool(success and now - success < timedelta(hours=READER_STALE_HOURS))


def _site_alerts(shop, sites: dict, alerts: dict, now) -> dict:
    """Сповіщення про проблему сайту — раз, поки вона триває; минула — можна повідомити знову, якщо повториться.
    Сайт тимчасово не відповів — чи минула проблема, невідомо: уже надіслане про нього лишається в силі (інакше той
    самий лист прийшов би вдруге). Збій читання (SELF_HEALING), який сайт пробує сам ще раз, — лише коли вдалого
    читання немає понад READER_STALE_HOURS."""
    from django.urls import reverse
    from .mail import notify_team
    lang = shop.team_lang if shop.team_lang in ("de", "en") else "de"
    active = {}
    for host, entry in sites.items():
        if not entry.get("ok"):
            active.update({k: v for k, v in alerts.items() if k.startswith(f"{host}:")})
        p = site_problem(entry, now)
        if p is None or p[0] in SELF_HEALING and _read_recently(entry, now):
            continue
        code, extra = p
        key = f"{host}:{code}"
        active[key] = alerts.get(key) or now.isoformat()
        if key not in alerts:
            path = reverse("admin:shop_shop_change", args=[shop.pk]) + "#transfers"
            try:
                notify_team(shop, "team_transfer_check", problem=TEAM[code][lang].format(site=host, **extra),
                            details=(entry.get("error") or "") + "\n" + (minerva_link(path) or path))
            except Exception as e:  # noqa: BLE001
                logger.warning("Shop transfers alert %s: %s", key, e)
    return active


# ── Рішення людини ───────────────────────────────────────────────────────────

def can_settle(user) -> bool:
    return bool(user and user.is_active and user.has_perm("sales.change_salesorder"))


def settle_label(row) -> str:
    """Що зробить «✓» для рядка: оплатити замовлення або лише позначити розібраним."""
    o = row.order
    if o is not None and o.payment_status != "paid" and o.status != "cancelled":
        return "✓ Прийняти як оплачено"
    return "✓ Розібрано"


def accept(row, user, request=None) -> str:
    """«✓ Прийняти як оплачено» (замовлення не оплачене й не скасоване — «Оплачено» від імені людини, з її правами,
    як «💶 Оплачено» в порталі) або «✓ Розібрано». Усі нерозібрані рядки цього номера → «Прийнято вручну»."""
    from .intake import PortalError, save_order
    from .models import ShopTransfer
    if not can_settle(user):
        raise TransferError("Немає права змінювати замовлення.", 403)
    if row.state not in ShopTransfer.OPEN:
        raise TransferError("Цей переказ уже розібрано.", 409)
    o = row.order
    paid = False
    if o is not None and o.payment_status != "paid" and o.status != "cancelled":
        try:
            save_order(user, o.pk, {"payment_status": "paid", "payment_reference": REF_PREFIX + row.booking_id[:40]},
                       request=request)
        except PortalError as e:
            raise TransferError(e.message, e.status)
        paid = True
        _payment_date(o, list(ShopTransfer.objects.filter(shop=row.shop, order_number=row.order_number,
                                                    state__in=ShopTransfer.OPEN)) or [row])
    ShopTransfer.objects.filter(shop=row.shop, order_number=row.order_number, state__in=ShopTransfer.OPEN).update(
        state=ShopTransfer.ACCEPTED, decided_by=user, decided_at=timezone.now(), updated_at=timezone.now())
    return f"Замовлення {o.order_number} — «Оплачено»." if paid else f"Переказ {row.order_number} позначено розібраним."


def dismiss(row, user) -> str:
    """«✕ Не оплата цього замовлення» — запис не рахується; решта записів номера звіряються знову."""
    from .models import ShopTransfer
    if not can_settle(user):
        raise TransferError("Немає права змінювати замовлення.", 403)
    if row.state not in ShopTransfer.OPEN:
        raise TransferError("Цей переказ уже розібрано.", 409)
    ShopTransfer.objects.filter(pk=row.pk).update(state=ShopTransfer.DISMISSED, decided_by=user,
                                                  decided_at=timezone.now(), updated_at=timezone.now())
    evaluate(row.shop, row.order_number)
    return f"Переказ {money(row.amount, row.currency)} від {_day(row.booked_on)} більше не рахується до {row.order_number}."


# ── Показ ────────────────────────────────────────────────────────────────────

def order_rows(order) -> list:
    """Записи переказів замовлення для картки (без «не оплата цього замовлення»)."""
    from .models import ShopTransfer
    return list(ShopTransfer.objects.filter(order=order).exclude(state=ShopTransfer.DISMISSED)
                .order_by("booked_on", "pk"))


def site_lines(shop, now=None) -> list[dict]:
    """Стан кожного сайту для картки магазину: [{host, ok, text, problem, at, …}]."""
    now = now or timezone.now()
    st = shop.transfer_check if isinstance(shop.transfer_check, dict) else {}
    out = []
    for host, e in (st.get("sites") or {}).items():
        if not isinstance(e, dict):
            continue
        reader = e.get("reader") or {}
        state = reader.get("state") or ""
        flags = e.get("flags") or {}
        line = {"host": host, "ok": bool(e.get("ok")), "error": e.get("error") or "",
                "at": _when(e.get("at")), "last_ok": _when(e.get("last_ok")),
                "reader": READER_TEXT.get(state, "⚠️ " + state if state else "—"),
                "reader_ok": state == "ok", "reader_success": _when(reader.get("success")),
                "reader_off": flags.get("reader_enabled") is False,
                "site_sync": flags.get("sync_enabled") is not False and flags.get("workflow_enabled") is not False,
                "count": e.get("count", 0), "problem": None}
        p = site_problem(e, now)
        if p is not None:
            code, extra = p
            if code == "fetch":
                line["problem"] = f"Minerva не може дістати сайт уже понад {FETCH_ALERT_HOURS} год."
            if code == "reader_stale":
                line["reader"] = f"⚠️ не читав надходження вже {extra['hours']} год"
                line["reader_ok"] = False
            if code == "reader_off":
                line["reader"] = "⚠️ на сайті вимкнено читання надходжень"
                line["reader_ok"] = False
        out.append(line)
    return out
