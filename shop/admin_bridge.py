"""🔁 Обмін даними з сайтом магазину — адмінка (логіка — shop/bridge.py, shop/doc_versions.py).

- картка магазину: блок «🔁 Обмін даними з сайтом» — стан перемикачів і замовлення, що чекають перевірки
  (`shop_status`); хто відповідає за документи — поля `duty_<вид>` форми (shop/admin_payments.ShopForm);
- картка замовлення: «🔁 Сайт магазину — документи, оплата, перевірка» (`order_panel`) і дії
  `…/salesorder/<pk>/shop-bridge/` (`order_action`, POST JSON, право змінювати замовлення): хто відповідає за
  документ (з журналом аудиту), яку версію бачить покупець, стан версії, «✓ Розібрано» для пункту перевірки.
"""
from __future__ import annotations

import json

from django.http import JsonResponse
from django.utils import timezone
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe

from . import bridge, doc_versions

SWITCHES = [
    ("bridge_fields", "🔁 Додаткові поля замовлення"),
    ("bridge_documents", "📄 Документи з версіями"),
    ("bridge_backchannel", "📮 Квитанції сайту про надіслане"),
    ("bridge_events", "🔔 Події оплати й документів"),
]
DUTY_TEXT = {"": "як було", "minerva": "Minerva", "webshop": "сайт"}
STATE_TEXT = {"draft": "чернетка", "issued": "чинна", "replaced": "замінена", "cancelled": "скасована"}
SOURCE_TEXT = {"minerva": "Minerva", "webshop": "сайт"}
REVIEW_SHOW = 10
DERIVED_TEXT = {
    "refund": "Оплату повернено (Stripe) — сайт бачить її як незавершену.",
    "stripe_amount": "Сума або валюта оплати Stripe не збігається з замовленням — «оплачено о» не передається.",
    "double_payment": "Кілька оплат Stripe за одне замовлення.",
    "no_payment_proof": "«Оплачено» без доказу: немає оплати Stripe і дня переказу.",
    "no_handover_proof": "«Відправлено», але немає посилки, переданої перевізнику.",
    "over_shipped": "У посилках більше, ніж замовлено.",
    "handover_time_missing": "Усе відправлено, але не в кожної посилки є час передачі перевізнику.",
}


def _t(value) -> str:
    return escape(str(value if value is not None else ""))


# ── Картка магазину ──────────────────────────────────────────────────────────

def shop_status(shop) -> str:
    """Що зараз діє, вебхук сайту й замовлення з пунктами «на перевірку»."""
    if shop is None or not shop.pk:
        return "—"
    from .models import ShopOrder
    on = [label for name, label in SWITCHES if getattr(shop, name, False)]
    parts = [format_html("<div><b>Увімкнено:</b> {}</div>",
                         ", ".join(on) if on else "нічого — сайт отримує все як раніше")]
    duty = shop.doc_duty if isinstance(shop.doc_duty, dict) else {}
    if duty:
        names = dict(shop.DUTY_KINDS)
        parts.append(format_html("<div><b>Відповідальність для нових замовлень:</b> {}</div>", ", ".join(
            f"{names.get(k, k)} — {DUTY_TEXT.get(v, v)}" for k, v in duty.items())))
    if shop.bridge_events:
        from api.webhooks import hook_shop
        from api.models import Webhook
        hooks = [h for h in Webhook.objects.filter(is_active=True) if hook_shop(h) == shop]
        parts.append(format_html("<div><b>Події:</b> {}</div>",
                                 f"вебхуків сайту — {len(hooks)}" if hooks else
                                 "⚠️ у сайту немає активного вебхука — події нікуди не підуть"))
    review = (ShopOrder.objects.filter(shop=shop).exclude(review=[]).exclude(review__isnull=True)
              .select_related("order").order_by("-pk"))
    n = review.count()
    if n:
        links = format_html_join(", ", '<a href="/admin/sales/salesorder/{}/change/#shop-bridge" translate="no">{}</a>',
                                 ((r.order_id, r.order.order_number) for r in review[:REVIEW_SHOW]))
        parts.append(format_html("<div>⚠️ <b>На перевірку — замовлень {}:</b> {}{}</div>", n, links,
                                 " …" if n > REVIEW_SHOW else ""))
    parts.append(mark_safe(
        "<div style='color:var(--text-muted,#9aafbe);margin-top:4px'>Увімкнення нічого не надсилає заднім "
        "числом: події й нові поля — лише для змін після цього. Вимкнути — зняти галочку; дані, які вже "
        "записано, лишаються.</div>"))
    return mark_safe("".join(str(p) for p in parts))


# ── Картка замовлення ────────────────────────────────────────────────────────

_CSS = """<style>
.sbp{font-size:13px;line-height:1.45}.sbp table{border-collapse:collapse;width:100%;margin:4px 0 10px}
.sbp th,.sbp td{padding:4px 6px;border-bottom:1px solid var(--border-strong,#2a3f52);text-align:left;vertical-align:top}
.sbp th{font-size:11px;color:var(--text-muted,#9aafbe);font-weight:600}
.sbp .sbp-h{font-weight:700;margin:10px 0 4px}.sbp .sbp-dim{color:var(--text-muted,#9aafbe);font-size:12px}
.sbp .sbp-warn{border-left:3px solid #e6a23c;padding:4px 8px;margin:4px 0;background:rgba(230,162,60,.08)}
.sbp button{font-size:11px;padding:3px 8px;cursor:pointer}.sbp select{font-size:12px}
.sbp .sbp-on{color:#4caf50;font-weight:700}
</style>"""

_JS = """<script>(function(){
var box=document.currentScript.parentNode;
function post(data,btn){
  var tok=(document.querySelector('[name=csrfmiddlewaretoken]')||{}).value||'';
  if(btn)btn.disabled=true;
  fetch(box.dataset.url,{method:'POST',credentials:'same-origin',
    headers:{'Content-Type':'application/json','X-CSRFToken':tok},body:JSON.stringify(data)})
  .then(function(r){return r.json().then(function(j){return [r.ok,j];});})
  .then(function(x){if(x[0]){location.hash='shop-bridge';location.reload();}
    else{alert(x[1].message||x[1].error||'Помилка');if(btn)btn.disabled=false;}})
  .catch(function(){alert('Мережа недоступна');if(btn)btn.disabled=false;});
}
box.addEventListener('click',function(e){
  var b=e.target.closest('button[data-sbp]');if(!b)return;e.preventDefault();
  if(b.dataset.confirm&&!confirm(b.dataset.confirm))return;
  post({action:b.dataset.sbp,version:b.dataset.version||'',document:b.dataset.document||'',code:b.dataset.code||''},b);
});
box.addEventListener('change',function(e){
  var s=e.target.closest('select[data-sbp]');if(!s)return;
  if(s.dataset.confirm&&!confirm(s.dataset.confirm)){s.value=s.dataset.was;return;}
  post({action:s.dataset.sbp,kind:s.dataset.kind||'',version:s.dataset.version||'',value:s.value},null);
});
})();</script>"""


def _dt(value) -> str:
    if not value:
        return "—"
    if hasattr(value, "tzinfo"):
        return timezone.localtime(value).strftime("%d.%m.%Y %H:%M")
    return value.strftime("%d.%m.%Y")


def _review_html(info, editable) -> str:
    items = info.review if isinstance(info.review, list) else []
    if not items:
        return ""
    rows = []
    for it in items:
        code = str(it.get("code", "")) if isinstance(it, dict) else ""
        text = str(it.get("text", it)) if isinstance(it, dict) else str(it)
        btn = (format_html(' <button type="button" data-sbp="review_done" data-code="{}">✓ Розібрано</button>', code)
               if editable and code else "")
        rows.append(format_html('<div class="sbp-warn">⚠️ {}{}</div>', text, btn))
    return format_html('<div class="sbp-h">На перевірку</div>{}', mark_safe("".join(str(r) for r in rows)))


def _summary_html(order, info) -> str:
    pay = bridge.payment_state(order, info)
    ship = bridge.shipping_state(order)
    lines = [
        format_html("<div><b>Номер на сайті:</b> <span translate='no'>{}</span> · <b>Your Reference:</b> "
                    "<span translate='no'>{}</span></div>", info.site_ref or "—", order.customer_ref or "—"),
        format_html("<div><b>Оплата:</b> {} · <b>оплачено:</b> {} · <b>день оплати:</b> {}{}</div>",
                    order.get_payment_status_display() if hasattr(order, "get_payment_status_display")
                    else order.payment_status or "—",
                    _dt(pay.get("paid_at")), _dt(info.payment_date),
                    f" ({info.payment_date_source})" if info.payment_date and info.payment_date_source else ""),
    ]
    derived = list(pay.get("payment_review") or []) + list(ship.get("review") or [])
    for code in dict.fromkeys(derived):
        lines.append(format_html('<div class="sbp-warn">⚠️ {}</div>', DERIVED_TEXT.get(code, code)))
    complete = ship.get("complete")
    lines.append(format_html(
        "<div><b>Відправка:</b> {}{}</div>",
        {True: "уся (передано перевізнику)", False: "ще не вся", None: "не підтверджено часом передачі"}[complete],
        format_html(" · остання передача {}", _dt(ship.get("last_handover"))) if ship.get("last_handover") else ""))
    return mark_safe("".join(str(x) for x in lines))


def _duty_html(order, info, editable) -> str:
    from .models import Shop
    duty = info.duty if isinstance(info.duty, dict) else {}
    rows = []
    for kind, label in Shop.DUTY_KINDS:
        value = str(duty.get(kind) or "")
        if editable:
            opts = format_html_join("", '<option value="{}"{}>{}</option>',
                                    ((v, " selected" if v == value else "", t) for v, t in DUTY_TEXT.items()))
            cell = format_html(
                '<select data-sbp="duty" data-kind="{}" data-was="{}" data-confirm="{}">{}</select>', kind, value,
                f"Змінити, хто відповідає за «{label}» цього замовлення? Зміна записується в журнал.", opts)
        else:
            cell = DUTY_TEXT.get(value, value)
        rows.append(format_html("<tr><td>{}</td><td>{}</td></tr>", label, cell))
    return format_html(
        '<div class="sbp-h">Хто відповідає за документи цього замовлення</div>'
        '<div class="sbp-dim">Знімок налаштувань магазину на момент замовлення. Minerva сама не створює й не '
        'надсилає те, за що відповідає сайт.</div><table><tr><th>Документ</th><th>Відповідає</th></tr>{}</table>',
        mark_safe("".join(str(r) for r in rows)))


def _docs_html(order, shop, editable) -> str:
    from .models import OrderDocumentVersion as V
    if not doc_versions.enabled(shop):
        return format_html('<div class="sbp-h">Документи</div><div class="sbp-dim">{}</div>',
                           "Версії документів для сайту в цьому магазині вимкнено — сайт і кабінет бачать файли "
                           "теки замовлення, як раніше.")
    try:
        docs = doc_versions.sync(order)
    except doc_versions.Unreadable as e:
        return format_html('<div class="sbp-warn">Теку замовлення не прочитано: {}</div>', str(e)[:200])
    if not docs:
        return format_html('<div class="sbp-h">Документи</div><div class="sbp-dim">{}</div>',
                           "PDF документів (OC, PI, CI, PL) у теці замовлення ще немає.")
    blocks = []
    for doc in sorted(docs, key=lambda d: (doc_versions.KIND_ORDER.get(d.kind, 9), d.number)):
        shown = doc_versions.visible(doc)
        rows = []
        for v in sorted(doc.versions.all(), key=lambda v: (v.created_at, v.pk)):
            sends = len(doc_versions.history(order, v))
            mark = format_html('<span class="sbp-on" title="Цю версію бачить покупець">👁</span> ') if (
                shown is not None and shown.pk == v.pk) else ""
            actions = ""
            if editable:
                state_opts = format_html_join("", '<option value="{}"{}>{}</option>',
                                              ((k, " selected" if k == v.state else "", t)
                                               for k, t in STATE_TEXT.items()))
                actions = format_html(
                    '<select data-sbp="state" data-version="{}" data-was="{}" data-confirm="{}">{}</select>',
                    v.uid, v.state, "Змінити стан цієї версії? Зміна записується в журнал.", state_opts)
                if v.state == V.ISSUED and not (shown is not None and shown.pk == v.pk):
                    actions = format_html(
                        '{} <button type="button" data-sbp="release" data-version="{}" data-document="{}" '
                        'data-confirm="{}">👁 Показувати покупцю</button>', actions, v.uid, doc.uid,
                        "Покупець і сайт бачитимуть саме цю версію документа.")
            rows.append(format_html(
                "<tr><td>{}<span translate='no'>{}</span>{}</td><td>{}</td><td>{}</td><td translate='no'>{}</td>"
                "<td>{}</td><td>{}</td><td>{}</td></tr>",
                mark, v.name, "" if v.in_folder else format_html(" <span class='sbp-dim'>(немає в теці)</span>"),
                STATE_TEXT.get(v.state, v.state), SOURCE_TEXT.get(v.source, v.source), v.sha256[:12],
                _dt(v.created_at), sends or "—", actions or ""))
        choose = format_html(' <span class="sbp-warn" style="display:inline">кілька чинних версій — виберіть, '
                             'яку бачить покупець</span>') if doc_versions.needs_choice(doc) else ""
        auto = ""
        if editable and doc.released_id:
            auto = format_html(' <button type="button" data-sbp="release" data-document="{}">↺ За правилом</button>',
                               doc.uid)
        blocks.append(format_html(
            '<div class="sbp-h"><span translate="no">{} {}</span>{}{}</div><table><tr><th>Файл</th><th>Стан</th>'
            '<th>Звідки</th><th>SHA-256</th><th>Записано</th><th>Надсилань</th><th></th></tr>{}</table>',
            doc.kind, doc.number or "", choose, auto, mark_safe("".join(str(r) for r in rows))))
    return mark_safe("".join(str(b) for b in blocks))


def order_panel(order, editable: bool = True) -> str:
    info = bridge.info_of(order)
    if info is None:
        return "—"
    shop = info.shop
    body = [
        mark_safe(_CSS),
        _review_html(info, editable),
        _summary_html(order, info),
        _duty_html(order, info, editable),
        _docs_html(order, shop, editable),
    ]
    if editable:
        body.append(mark_safe(_JS))
    return format_html('<div class="sbp" id="shop-bridge" data-url="/admin/sales/salesorder/{}/shop-bridge/">{}</div>',
                       order.pk, mark_safe("".join(str(b) for b in body)))


def order_action(request, order) -> JsonResponse:
    """POST JSON {action: duty | release | state | review_done, …} — право змінювати замовлення перевіряє адмінка."""
    from .models import OrderDocument, OrderDocumentVersion as V, ShopOrder
    info = bridge.info_of(order)
    if info is None:
        return JsonResponse({"code": "not_shop", "message": "Це не замовлення інтернет-магазину."}, status=404)
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"code": "bad_json", "message": "Некоректний запит."}, status=400)
    action = data.get("action")
    try:
        if action == "duty":
            bridge.set_duty(info, str(data.get("kind") or ""), str(data.get("value") or ""), request.user)
        elif action in ("release", "state"):
            v = None
            if data.get("version"):
                v = V.objects.filter(uid=str(data["version"]), document__order=order).select_related("document").first()
                if v is None:
                    return JsonResponse({"code": "not_found", "message": "Версію не знайдено."}, status=404)
            if action == "state":
                if v is None:
                    return JsonResponse({"code": "not_found", "message": "Версію не знайдено."}, status=404)
                doc_versions.set_state(v, str(data.get("value") or ""), request.user)
            else:
                doc = v.document if v is not None else OrderDocument.objects.filter(
                    uid=str(data.get("document") or ""), order=order).first()
                if doc is None:
                    return JsonResponse({"code": "not_found", "message": "Документ не знайдено."}, status=404)
                doc_versions.release(doc, v, request.user)
        elif action == "review_done":
            code = str(data.get("code") or "")
            items = [it for it in (info.review or []) if not (isinstance(it, dict) and it.get("code") == code)]
            ShopOrder.objects.filter(pk=info.pk).update(review=items)
            from core.models import AuditLog
            from django.contrib.contenttypes.models import ContentType
            AuditLog.objects.create(user=request.user, action=AuditLog.Action.UPDATE,
                                    content_type=ContentType.objects.get_for_model(ShopOrder),
                                    object_id=str(info.pk), object_repr=str(order)[:200],
                                    extra={"review_done": code})
        else:
            return JsonResponse({"code": "bad_action", "message": "Невідома дія."}, status=400)
    except (bridge.BridgeError, doc_versions.DocError) as e:
        return JsonResponse(e.body(), status=e.status)
    return JsonResponse({"ok": True})
