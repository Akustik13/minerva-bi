"""🚦 Етапи постачальників — у кожного рівно один (inventory.Supplier.status), тож групи не перепліталися.

  Порядок роботи: 🌱 Нові → 🔍 Перевірити → ✉️ Написати → ⏳ Чекаємо відповідь → 💬 Відповіли → 🧪 Тестуємо →
  ✅ Працюємо; осторонь — ⏸ Не зараз, ✖ Не підходить (причина обов'язкова — Supplier.clean), ⛔ Не працювати.

  PIPELINE — етапи пошуку; label(key) / tone(key) — підпис і колір;
  set_stage(supplier, status, user, reason, note, next_step, next_date) — зміна вручну (дія списку «🚦 Етап…»);
  сигнал (suppliers/signals.py) після БУДЬ-ЯКОГО збереження з іншим етапом (картка, дія, MCP, REST, автоматика) —
      `stage_at` і подія історії SupplierEvent STAGE «🌱 Нові → ✉️ Написати: причина» (`event_text`); хто —
      `supplier._stage_user`, звідки — `supplier._stage_note` (ставлять адмінка й автоматика);
  on_rfq(recipient) — автоматично: надіслали запит → «⏳ Чекаємо відповідь», відповіли / дали ціну / відмовили →
      «💬 Відповіли» — лише з етапів до них (BEFORE_WAITING / BEFORE_REPLIED): рішення людини не перебиваємо;
  info(supplier, events) → {key, label, tone, reason, since, days, next_step, next_date, overdue, history} —
      список, картка постачальника, візитки; history(pks) — останні події етапів кількох постачальників одним запитом.
"""
from django.utils import timezone

HISTORY_MAX = 4
TONES = {"potential": "accent", "review": "warn", "contact": "warn", "waiting": "muted", "replied": "accent",
         "testing": "accent", "active": "ok", "paused": "muted", "rejected": "err", "blocked": "err"}


def _S():
    from inventory.models import Supplier
    return Supplier


def pipeline() -> tuple:
    S = _S()
    return (S.STATUS_REVIEW, S.STATUS_CONTACT, S.STATUS_WAITING, S.STATUS_REPLIED, S.STATUS_TESTING)


def label(key) -> str:
    return dict(_S().STATUS_CHOICES).get(key, key or "—")


def tone(key) -> str:
    return TONES.get(key, "muted")


def event_text(old, new, reason="", note="") -> str:
    text = f"{label(old)} → {label(new)}" if old else label(new)
    if reason:
        text += f": {reason}"
    if note:
        text += f" · {note}"
    return text[:1000]


def set_stage(supplier, status, user=None, reason="", note="", next_step=None, next_date=None) -> bool:
    """Етап вручну. «✖ Не підходить» без причини — ValueError. → True, якщо щось змінилось."""
    S = _S()
    if status not in dict(S.STATUS_CHOICES):
        raise ValueError("Невідомий етап")
    reason = " ".join(str(reason or "").split())[:300]
    if status == S.STATUS_REJECTED and not reason:
        raise ValueError("Напишіть коротко, чому не підходить.")
    fields = []
    if supplier.status != status:
        supplier.status = status
        fields.append("status")
    if reason != (supplier.stage_reason or "") and (reason or "status" in fields):
        supplier.stage_reason = reason
        fields.append("stage_reason")
    if next_step is not None and next_step != supplier.next_step:
        supplier.next_step = str(next_step)[:200]
        fields.append("next_step")
    if next_date is not None and next_date != supplier.next_date:
        supplier.next_date = next_date or None
        fields.append("next_date")
    if not fields:
        return False
    supplier._stage_user, supplier._stage_note = user, note
    supplier.save(update_fields=fields)
    return True


# ── 📨 автоматично з запитів (RFQ) ──

def on_rfq(recipient) -> bool:
    """Запит надіслали / на нього відповіли → етап постачальника, якщо він ще до цього кроку."""
    from suppliers.models import SupplierRequestRecipient as R
    S = _S()
    supplier = S.objects.filter(pk=recipient.supplier_id).first()
    if supplier is None:
        return False
    code = recipient.request.code if recipient.request_id else ""
    if recipient.state in (R.REPLIED, R.QUOTED, R.DECLINED):
        target, before, note = S.STATUS_REPLIED, (S.STATUS_POTENTIAL, S.STATUS_REVIEW, S.STATUS_CONTACT,
                                                  S.STATUS_WAITING), f"Minerva: відповіли на запит {code}"
    elif recipient.state in (R.SENT, R.SILENT):
        target, before, note = S.STATUS_WAITING, (S.STATUS_POTENTIAL, S.STATUS_REVIEW, S.STATUS_CONTACT), \
            f"Minerva: надіслали запит {code}"
    else:
        return False
    if supplier.status not in before:
        return False
    supplier.status = target
    supplier._stage_note = note.strip()
    supplier.save(update_fields=["status"])
    return True


# ── 🕘 історія етапів і коротко для списку / візиток ──

def history(pks) -> dict:
    """{pk постачальника: [останні події етапів, найновіші першими]} — одним запитом."""
    from suppliers.models import SupplierEvent
    out = {}
    pks = [pk for pk in pks if pk]
    if not pks:
        return out
    for ev in (SupplierEvent.objects.filter(supplier_id__in=pks, kind=SupplierEvent.STAGE)
               .select_related("user").order_by("-created_at", "-pk")):
        rows = out.setdefault(ev.supplier_id, [])
        if len(rows) < HISTORY_MAX:
            rows.append(ev)
    return out


def info(supplier, events=None) -> dict:
    """Етап коротко: підпис, колір, причина, з якого дня й скільки днів, наступний крок і історія переходів."""
    if events is None:
        events = history([supplier.pk]).get(supplier.pk, [])
    today = timezone.localdate()
    since = timezone.localtime(supplier.stage_at).date() if supplier.stage_at else None
    nd = supplier.next_date
    return {
        "key": supplier.status, "label": label(supplier.status), "tone": tone(supplier.status),
        "reason": supplier.stage_reason or "", "since": since, "days": (today - since).days if since else None,
        "next_step": supplier.next_step or "", "next_date": nd,
        "overdue": bool(nd and nd < today),
        "history": [{"at": timezone.localtime(ev.created_at), "text": ev.text,
                     "who": (ev.user.get_full_name() or ev.user.username) if ev.user_id and ev.user else ""}
                    for ev in events],
    }
