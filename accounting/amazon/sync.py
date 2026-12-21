"""🛒 Покупки Amazon Business → PDF рахунків → витрата в Pleo → прикріплений чек. Лише тут, без дублів логіки.

Прохід (`run`, cron `amazon_invoices --if-due` і «▶ Забрати зараз»):
1. нові покупки — раз на `interval_minutes` (з перекриттям OVERLAP_DAYS, без дублів за transaction_id);
2. рахунки — кожна покупка має `docs` (запит Document API на пару замовлення × відправка): new → requested →
   done / retry (через RETRY_HOURS, до MAX_TRIES) / none; за прохід — небагато запитів (ліміти Amazon);
3. Pleo — покупки з рахунком і станом «чекає»: витрати по картці з Pleo за період → `pleo.match` → бронювання
   рядка (wait → sending) → Enrichment API; відповіді немає — «невідомо», повтору наосліп немає.
Поки є незроблені рахунки — `due` повертає True щохвилини, інакше — за інтервалом.
"""
from __future__ import annotations

import hashlib
import re
import threading
from datetime import datetime, time, timedelta

from django.core.files.base import ContentFile
from django.db import close_old_connections
from django.db.models import Count, Q
from django.utils import timezone

from . import client as amz
from . import pleo as pl
from .client import AmazonError
from .pleo import PleoError

STALE_MINUTES = 15
OVERLAP_DAYS = 7
FIRST_DAYS = 30
MAX_DOCS = 6                 # запитів рахунку на одну покупку (пар замовлення × відправка)
REPORTS_PER_RUN = 6          # createReport — 0,1/с із запасом 15
DOWNLOADS_PER_RUN = 6        # getReportDocument — так само
POLLS_PER_RUN = 40
RETRY_HOURS = 12
MAX_TRIES = 6
REQUESTED_STALE_HOURS = 24   # звіт Amazon «готується» довше — запитати заново
SENDING_STALE_MINUTES = 30
PLEO_PER_RUN = 60
BACKGROUND = True            # тести — False

NEW, REQUESTED, RETRY, DONE, NONE = "new", "requested", "retry", "done", "none"


def _models():
    from accounting.models import AmazonInvoiceFile, AmazonPleoSettings, AmazonPurchase
    return AmazonPleoSettings, AmazonPurchase, AmazonInvoiceFile


# ── коли запускати ───────────────────────────────────────────────────────────

def fetch_due(s, now) -> bool:
    return not s.last_fetch_at or now - s.last_fetch_at >= timedelta(minutes=max(15, s.interval_minutes or 60))


def _doc_due(d: dict, now) -> bool:
    st = d.get("state")
    if st in (NEW, REQUESTED):
        return True
    if st == RETRY:
        at = _parse(d.get("at"))
        return at is None or now - at >= timedelta(hours=RETRY_HOURS)
    return False


def invoice_work(now=None) -> bool:
    _, AmazonPurchase, _ = _models()
    now = now or timezone.now()
    for docs in AmazonPurchase.objects.filter(invoice_state__in=["new", "wait"]).values_list("docs", flat=True)[:300]:
        if any(_doc_due(d, now) for d in docs or [] if isinstance(d, dict)):
            return True
    return False


def due(s, now=None) -> bool:
    now = now or timezone.now()
    if not (s.amazon_enabled and s.amazon_ready):
        return False
    return fetch_due(s, now) or invoice_work(now)


# ── прохід ───────────────────────────────────────────────────────────────────

def run(force: bool = False, session=None) -> dict | None:
    """Один прохід з бронюванням. None — не час або вже йде."""
    AmazonPleoSettings, _, _ = _models()
    s = AmazonPleoSettings.get()
    now = timezone.now()
    if not force and not due(s, now):
        return None
    claimed = AmazonPleoSettings.objects.filter(pk=1).filter(
        Q(started_at__isnull=True) | Q(started_at__lt=now - timedelta(minutes=STALE_MINUTES))
    ).update(started_at=now)
    if not claimed:
        return None
    result, notes, ok = {}, [], True
    try:
        if not s.amazon_ready:
            notes.append("Amazon: не вписано ключі")
            ok = False
        else:
            api = amz.Client.from_settings(s, session=session)
            if force or fetch_due(s, now):
                try:
                    got = fetch_purchases(s, api, now)
                    result["purchases"] = got
                    notes.append(f"покупок нових {got['new']}, отримано {got['seen']}")
                    AmazonPleoSettings.objects.filter(pk=1).update(last_fetch_at=timezone.now())
                except AmazonError as e:
                    notes.append(str(e))
                    ok = False
            try:
                inv = invoices(api, now)
                result["invoices"] = inv
                if inv["requested"] or inv["files"] or inv["failed"]:
                    notes.append(f"рахунків запитано {inv['requested']}, PDF отримано {inv['files']}"
                                 + (f", не вдалося {inv['failed']}" if inv["failed"] else ""))
                if inv.get("stopped"):
                    notes.append(inv["stopped"])
            except AmazonError as e:
                notes.append(str(e))
                ok = False
        if s.pleo_enabled:
            if not s.pleo_ready:
                notes.append("Pleo: не вписано ключ")
                ok = False
            else:
                try:
                    res = to_pleo(s, pl.Client.from_settings(s, session=session), now)
                    result["pleo"] = res
                    if res["sent"] or res["other"]:
                        notes.append(f"Pleo: прикріплено {res['sent']}" + (f", інше {res['other']}" if res["other"] else ""))
                except PleoError as e:
                    notes.append(str(e))
                    ok = False
    except Exception as e:  # noqa: BLE001 — збій не ламає cron
        notes.append(f"Збій: {type(e).__name__}")
        ok = False
    note = "; ".join(notes) or "нічого нового"
    AmazonPleoSettings.objects.filter(pk=1).update(started_at=None, last_run_at=timezone.now(), last_ok=ok,
                                                   last_note=note[:500])
    result["ok"], result["note"] = ok, note
    return result


def start() -> bool:
    """«▶ Забрати зараз» — у фоні. False — уже йде."""
    AmazonPleoSettings, _, _ = _models()
    s = AmazonPleoSettings.get()
    now = timezone.now()
    if s.started_at and now - s.started_at < timedelta(minutes=STALE_MINUTES):
        return False
    if not BACKGROUND:
        run(force=True)
        return True

    def work():
        try:
            run(force=True)
        finally:
            close_old_connections()

    threading.Thread(target=work, daemon=True, name="amazon-invoices").start()
    return True


# ── 1. покупки ───────────────────────────────────────────────────────────────

def initial_pleo(p: dict, s) -> tuple[str, str]:
    _, AmazonPurchase, _ = _models()
    if p["kind"] != AmazonPurchase.CHARGE:
        return AmazonPurchase.P_NA, "повернення — у Pleo не надсилається"
    if not p["card_last4"]:
        return AmazonPurchase.P_NA, f"оплата не карткою ({p['payment'] or 'невідомо'})"
    cards = s.card_list()
    if cards and p["card_last4"] not in cards:
        return AmazonPurchase.P_NA, f"картка …{p['card_last4']} — не з Pleo"
    return AmazonPurchase.P_WAIT, ""


def fetch_purchases(s, api, now) -> dict:
    AmazonPleoSettings, AmazonPurchase, _ = _models()
    if s.synced_until:
        start = s.synced_until - timedelta(days=OVERLAP_DAYS)
    elif s.amazon_since:
        start = timezone.make_aware(datetime.combine(s.amazon_since, time.min))
    else:
        start = now - timedelta(days=FIRST_DAYS)
    rows = []
    for a, b in amz.windows(start, now):
        rows.extend(api.transactions(a, b))
    new = updated = 0
    for t in rows:
        p = amz.parse(t)
        if not p:
            continue
        pairs = p.pop("pairs")
        obj = AmazonPurchase.objects.filter(transaction_id=p["transaction_id"]).first()
        if obj:
            fields = {k: p[k] for k in ("amount", "currency", "payment", "card_last4", "buyer", "seller", "title",
                                        "order_ids", "invoice_number")}
            if any(getattr(obj, k) != v for k, v in fields.items()) or obj.raw != t:
                AmazonPurchase.objects.filter(pk=obj.pk).update(raw=t, **fields)
                updated += 1
            if not obj.docs and pairs and obj.invoice_state == AmazonPurchase.INV_NONE:
                AmazonPurchase.objects.filter(pk=obj.pk).update(docs=_new_docs(pairs), invoice_state="new",
                                                                invoice_note="")
            continue
        state, note = initial_pleo(p, s)
        docs = _new_docs(pairs)
        AmazonPurchase.objects.create(
            raw=t, docs=docs, invoice_state="new" if docs else AmazonPurchase.INV_NONE,
            invoice_note="" if docs else "Amazon не назвав замовлення — рахунок не запитується",
            pleo_state=state, pleo_note=note, pleo_since=p["date"], **p)
        new += 1
    AmazonPleoSettings.objects.filter(pk=1).update(synced_until=now)
    return {"seen": len(rows), "new": new, "updated": updated}


def _new_docs(pairs) -> list[dict]:
    return [{"order": o, "shipment": sh, "state": NEW, "tries": 0} for o, sh in pairs[:MAX_DOCS]]


# ── 2. рахунки ───────────────────────────────────────────────────────────────

def _parse(text):
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return dt if timezone.is_aware(dt) else timezone.make_aware(dt)


def _fail(d: dict, note: str, now) -> None:
    d["tries"] = int(d.get("tries") or 0) + 1
    d["note"] = note[:200]
    d["at"] = now.isoformat()
    d["state"] = NONE if d["tries"] >= MAX_TRIES else RETRY
    d.pop("report", None)


def summary_state(docs: list[dict], has_files: bool) -> str:
    states = [d.get("state") for d in docs]
    if not docs:
        return "done" if has_files else "none"
    if any(st in (NEW, REQUESTED, RETRY) for st in states):
        return "wait" if (has_files or any(st != NEW for st in states)) else "new"
    return "done" if has_files else "none"


_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def save_files(purchase, files: list[tuple[str, bytes]], d: dict) -> int:
    _, AmazonPurchase, AmazonInvoiceFile = _models()
    kind = AmazonInvoiceFile.INVOICE if purchase.kind == AmazonPurchase.CHARGE else AmazonInvoiceFile.CREDIT
    saved = 0
    for i, (name, pdf) in enumerate(files, 1):
        digest = hashlib.sha256(pdf).hexdigest()
        if AmazonInvoiceFile.objects.filter(purchase=purchase, sha256=digest).exists():
            continue
        base = _SAFE.sub("_", name.rsplit(".", 1)[0]).strip("._")[:60] or "invoice"
        prefix = _SAFE.sub("_", f"{d.get('order', '')}_{d.get('shipment', '')}").strip("_")[:60]
        fname = f"{prefix}_{base}.pdf" if prefix and prefix not in base else f"{base}.pdf"
        f = AmazonInvoiceFile(purchase=purchase, name=fname, kind=kind, sha256=digest, size=len(pdf))
        f.file.save(fname, ContentFile(pdf), save=True)
        saved += 1
    return saved


def invoices(api, now) -> dict:
    _, AmazonPurchase, _ = _models()
    out = {"requested": 0, "files": 0, "failed": 0, "polled": 0, "stopped": ""}
    stop_create = stop_doc = False
    for p in AmazonPurchase.objects.filter(invoice_state__in=["new", "wait"]).order_by("date", "pk")[:300]:
        docs = [dict(d) for d in p.docs or [] if isinstance(d, dict)]
        if not any(_doc_due(d, now) for d in docs):
            continue
        changed = False
        for d in docs:
            st = d.get("state")
            if st == REQUESTED:
                if out["polled"] >= POLLS_PER_RUN:
                    continue
                out["polled"] += 1
                try:
                    rep = api.report(d.get("report", ""))
                except AmazonError as e:
                    if e.throttled:
                        out["stopped"] = str(e)
                        return out | _save_docs(p, docs, changed)
                    _fail(d, str(e), now)
                    out["failed"] += 1
                    changed = True
                    continue
                status = str(rep.get("processingStatus") or "")
                if status == amz.DONE:
                    doc_id = str(rep.get("reportDocumentId") or "")
                    if not doc_id:
                        _fail(d, "Amazon зібрав звіт без документа", now)
                        out["failed"] += 1
                        changed = True
                        continue
                    if stop_doc or out["files"] >= DOWNLOADS_PER_RUN:
                        continue
                    try:
                        files = api.document(doc_id)
                    except AmazonError as e:
                        if e.throttled:
                            stop_doc = True
                            out["stopped"] = str(e)
                            continue
                        _fail(d, str(e), now)
                        out["failed"] += 1
                        changed = True
                        continue
                    out["files"] += save_files(p, files, d)
                    d.update(state=DONE, at=now.isoformat(), note="")
                    d.pop("report", None)
                    changed = True
                elif status in (amz.FATAL, amz.CANCELLED):
                    _fail(d, f"Amazon не зібрав рахунок ({status}) — можливо, ще не виставлено", now)
                    out["failed"] += 1
                    changed = True
                else:
                    at = _parse(d.get("at"))
                    if at and now - at > timedelta(hours=REQUESTED_STALE_HOURS):
                        _fail(d, "Amazon готував рахунок понад добу — запитаємо заново", now)
                        changed = True
            elif _doc_due(d, now):            # new або retry, час настав
                if stop_create or out["requested"] >= REPORTS_PER_RUN:
                    continue
                try:
                    d["report"] = api.create_report(d.get("order", ""), d.get("shipment", ""),
                                                    "Invoice" if p.kind == AmazonPurchase.CHARGE else "Credits")
                except AmazonError as e:
                    if e.throttled:
                        stop_create = True
                        out["stopped"] = str(e)
                        continue
                    _fail(d, str(e), now)
                    out["failed"] += 1
                    changed = True
                    continue
                d.update(state=REQUESTED, at=now.isoformat())
                out["requested"] += 1
                changed = True
        _save_docs(p, docs, changed)
    return out


def _save_docs(p, docs, changed) -> dict:
    if changed:
        _, AmazonPurchase, _ = _models()
        has_files = p.files.exists()
        state = summary_state(docs, has_files)
        notes = [d.get("note") for d in docs if d.get("note") and d.get("state") in (RETRY, NONE)]
        AmazonPurchase.objects.filter(pk=p.pk).update(docs=docs, invoice_state=state,
                                                      invoice_note=(notes[-1] if notes else "")[:300],
                                                      updated_at=timezone.now())
    return {}


# ── 3. Pleo ──────────────────────────────────────────────────────────────────

def to_pleo(s, api, now) -> dict:
    AmazonPleoSettings, AmazonPurchase, _ = _models()
    P = AmazonPurchase
    out = {"sent": 0, "other": 0, "checked": 0}
    P.objects.filter(pleo_state=P.P_SENDING, updated_at__lt=now - timedelta(minutes=SENDING_STALE_MINUTES)).update(
        pleo_state=P.P_ERROR, pleo_note="Невідомо, чи Pleo отримав чек: перевірте витрату в Pleo "
                                        "(Minerva не повторює наосліп).")
    todo = list(P.objects.filter(pleo_state=P.P_WAIT, invoice_state=P.INV_DONE).order_by("date", "pk")[:PLEO_PER_RUN])
    cards = s.card_list()
    ready = []
    for p in todo:
        if cards and p.card_last4 not in cards:
            P.objects.filter(pk=p.pk, pleo_state=P.P_WAIT).update(
                pleo_state=P.P_NA, pleo_note=f"картка …{p.card_last4} — не з Pleo")
            continue
        ready.append(p)
    if not ready:
        return out
    if not api.company_id:
        api.ensure_company()
        AmazonPleoSettings.objects.filter(pk=1).update(pleo_company_id=api.company_id)
    days = max(0, s.pleo_days or 0)
    start = min(p.date for p in ready) - timedelta(days=days + 1)
    end = min(now + timedelta(days=1), max(p.date for p in ready) + timedelta(days=days + 1))
    entries = [v for v in (pl.entry_view(e) for e in api.card_purchases(start, end)) if v]
    used = set(P.objects.exclude(pleo_entry_id="").values_list("pleo_entry_id", flat=True))
    wait = timedelta(days=max(1, s.pleo_wait_days or 14))
    for p in ready:
        out["checked"] += 1
        entry, why = pl.match(p, entries, days=days, used=used)
        if entry is None:
            if why == "витрата в Pleo вже має чек":
                P.objects.filter(pk=p.pk, pleo_state=P.P_WAIT).update(pleo_state=P.P_HAS, pleo_note=why)
            elif why:
                P.objects.filter(pk=p.pk, pleo_state=P.P_WAIT).update(pleo_state=P.P_NOT_FOUND, pleo_note=why)
            elif now - (p.pleo_since or p.date) > wait:
                P.objects.filter(pk=p.pk, pleo_state=P.P_WAIT).update(
                    pleo_state=P.P_NOT_FOUND,
                    pleo_note=f"за {wait.days} дн. витрати Amazon на {p.amount} {p.currency} у Pleo не знайдено")
            else:
                P.objects.filter(pk=p.pk).update(pleo_note="витрату в Pleo ще не знайдено")
            continue
        if not P.objects.filter(pk=p.pk, pleo_state=P.P_WAIT).update(
                pleo_state=P.P_SENDING, pleo_entry_id=entry["id"], pleo_merchant=entry["merchant"][:120],
                updated_at=timezone.now()):
            continue
        used.add(entry["id"])
        files = []
        for f in p.files.all():
            with f.file.open("rb") as fh:
                files.append(fh.read())
        try:
            res = api.enrich(minors=entry["minors"], currency=entry["currency"], last4=p.card_last4,
                             merchant=entry["merchant"], performed_at=entry["at_text"], files=files)
        except PleoError as e:
            if e.status == 429:
                P.objects.filter(pk=p.pk).update(pleo_state=P.P_WAIT, pleo_entry_id="", pleo_note=str(e)[:300])
                break
            note = ("Невідомо, чи Pleo отримав чек: перевірте витрату в Pleo. " if e.unknown else "") + str(e)
            P.objects.filter(pk=p.pk).update(pleo_state=P.P_ERROR, pleo_note=note[:300])
            out["other"] += 1
            continue
        status = res["status"]
        upd = {"pleo_sent_at": timezone.now(), "pleo_note": res.get("message", "")}
        if status == pl.UPLOADED:
            upd.update(pleo_state=P.P_SENT, pleo_entry_id=res.get("entry") or entry["id"])
            out["sent"] += 1
        elif status == pl.ACCEPTED:
            upd.update(pleo_state=P.P_ACCEPTED, pleo_note="Pleo прийняв чек і зіставить його сам")
            out["other"] += 1
        elif status == pl.INBOX:
            upd.update(pleo_state=P.P_INBOX, pleo_entry_id="",
                       pleo_note="Pleo не зіставив — чек у Receipt Inbox людини з карткою")
            out["other"] += 1
        else:
            upd.update(pleo_state=P.P_UNRESOLVED, pleo_entry_id="",
                       pleo_note=(res.get("message") or "Pleo не знайшов картку чи людину")[:300])
            out["other"] += 1
        P.objects.filter(pk=p.pk).update(**upd)
    return out


# ── ручні дії (адмінка) ──────────────────────────────────────────────────────

def request_again(qs) -> int:
    n = 0
    for p in qs:
        docs = [dict(d, state=NEW, tries=0, note="") for d in p.docs or [] if isinstance(d, dict)]
        for d in docs:
            d.pop("report", None)
        if not docs:
            continue
        type(p).objects.filter(pk=p.pk).update(docs=docs, invoice_state="wait" if p.files.exists() else "new",
                                               invoice_note="")
        n += 1
    return n


def pleo_again(qs) -> int:
    _, P, _ = _models()
    return qs.exclude(pleo_state__in=[P.P_SENT, P.P_ACCEPTED, P.P_SENDING, P.P_INBOX]).update(
        pleo_state=P.P_WAIT, pleo_note="", pleo_entry_id="", pleo_since=timezone.now())


def pleo_skip(qs) -> int:
    _, P, _ = _models()
    return qs.exclude(pleo_state__in=[P.P_SENT, P.P_ACCEPTED, P.P_SENDING, P.P_INBOX]).update(
        pleo_state=P.P_SKIP, pleo_note="людина: не надсилати")


# ── стан для сторінок ────────────────────────────────────────────────────────

def counts() -> dict:
    _, P, _ = _models()
    inv = dict(P.objects.order_by().values_list("invoice_state").annotate(n=Count("pk")))
    pleo = dict(P.objects.order_by().values_list("pleo_state").annotate(n=Count("pk")))
    return {"total": sum(inv.values()), "invoice": inv, "pleo": pleo}


# ── перевірка зв'язку (кнопки в налаштуваннях) ───────────────────────────────

def check_amazon(api) -> dict:
    try:
        api.token()
    except AmazonError as e:
        return {"name": "Amazon Business", "ok": False, "text": str(e)}
    now = timezone.now()
    try:
        rows = api.transactions(now - timedelta(days=7), now)
    except AmazonError as e:
        return {"name": "Amazon Business", "ok": False, "text": "вхід ✓, покупки — ні: " + str(e)}
    return {"name": "Amazon Business", "ok": True, "text": f"вхід ✓, покупок за 7 днів: {len(rows)}"}


def check_pleo(api) -> dict:
    try:
        company = api.ensure_company()
        now = timezone.now()
        rows = api.card_purchases(now - timedelta(days=30), now)
    except PleoError as e:
        return {"name": "Pleo", "ok": False, "text": str(e)}
    amazon = sum(1 for r in rows if pl.is_amazon(((r.get("merchant") or {}).get("name") or "")))
    return {"name": "Pleo", "ok": True, "company": company,
            "text": f"компанія {company[:8]}…, витрат по картці за 30 днів: {len(rows)}, з них Amazon: {amazon}"}
