"""
jlcpcb/admin_gerber.py — 🟩 «Нове PCB замовлення»: одна сторінка, як форма jlcpcb.com (/admin/jlcpcb/jlcorder/gerber/).

Під формою — та сама чернетка, що в «🧭 по кроках» (JLCDraft, jlcpcb/services/wizard.py): Gerber зберігається в
Minerva (JLCPCB забуває fileKey — файл завантажується знову сам), параметри — pcb_options (як у документації JLCPCB),
ціна — calculate (services/calc.py), картинки плати — копія в MEDIA (services/previews.py), замовлення —
wizard.place_order (один раз, оплата — на сайті JLCPCB). Незакінчена форма лишається чернеткою в «🧭 Чернетках».

Маршрути (JSON, POST з CSRF; права — розділ JLCPCB):
  gerber/                 — сторінка (?draft=<pk> — продовжити чернетку);
  gerber/upload/          — файл Gerber → чернетка → перевірка JLCPCB (шари, розмір, зауваги, картинки);
  gerber/<pk>/quote/      — {values, country, post_code, achieve_date, shipping_method} → ціна, строки, доставка,
                            опції JLCPCB для цих параметрів;
  gerber/<pk>/create/     — {values, address, shipping_method, achieve_date, vat, confirm} → замовлення в JLCPCB;
  gerber/materials/       — {values} → матеріали й TG, які JLCPCB пропонує для цих параметрів (кеш на добу);
  gerber/stackups/        — {values} → стекапи JLCPCB (кеш на добу);
  gerber/tips/            — GET: пояснення й малюнок до кожного варіанта (services/pcb_pictures.py) — для підказки
                            при наведенні; браузер бере раз (?v= — версія) і кешує.
"""
from __future__ import annotations

import hashlib
import json
import logging

from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.template.response import TemplateResponse
from django.urls import path, reverse

from .models import JLCConfig, JLCDraft, JLCOrder
from .services import jlc_errors, pcb_options, pcb_pictures, previews, wizard
from .services.api import JLCAPIError

logger = logging.getLogger(__name__)

CATALOG_TTL = 24 * 3600


def _json(request) -> dict:
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _fail(error, status=400, **extra):
    return JsonResponse({"ok": False, "error": str(error), **extra}, status=status)


def _cached(kind: str, args: dict, fn):
    from core.shared_cache import cache
    key = "jlc-%s-%s" % (kind, hashlib.sha1(json.dumps(args, sort_keys=True).encode()).hexdigest()[:16])
    hit = cache.get(key)
    if hit is not None:
        return hit
    value = fn()
    cache.set(key, value, CATALOG_TTL)
    return value


def materials_view_data(client, values: dict) -> list:
    """Матеріали (бренд + TG), які JLCPCB дозволяє для цих параметрів → [{tg, brand, model, label}]."""
    args = pcb_options.plate_brand_args(values)
    rows = _cached("plates", args, lambda: client.get_plate_brands(**args))
    out, seen = [], set()
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        tg = str(r.get("tagValue") or "").strip()
        brand = str(r.get("orderPlateBrand") or "").strip()
        model = str(r.get("orderPlateBrandModel") or "").strip()
        key = (tg, brand, model)
        if not tg or key in seen:
            continue
        seen.add(key)
        no_brand = brand.upper() in ("", "NO", "NONE")
        label = tg if no_brand else f"{brand} {model}".strip() + f" · {tg}"
        out.append({"tg": tg, "brand": "" if no_brand else brand, "model": model, "label": label,
                    "standard": pcb_options._standard("FT155", tg) and no_brand})
    out.sort(key=lambda m: (not m["standard"], m["brand"] != "", m["label"]))
    return out


def stackups_view_data(client, values: dict) -> list:
    """Стекапи JLCPCB для шарів / товщини / міді → [{code, name, layers [{type, content}], expedited}]."""
    args = pcb_options.stackup_args(values)
    rows = _cached("stackups", args, lambda: client.get_impedance_templates(**args))
    names = {1: "copper", 2: "prepreg", 3: "core"}
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("impedanceTemplateCode") or r.get("enableFlag") is False:
            continue
        layers = [{"type": names.get(int(x.get("iaminationType") or 0), "other"), "content": str(x.get("content") or "")}
                  for x in (r.get("iaminationList") or []) if isinstance(x, dict)]
        out.append({"code": str(r["impedanceTemplateCode"]), "name": str(r.get("templateName") or r["impedanceTemplateCode"]),
                    "layers": layers, "expedited": bool(r.get("expeditedFlag"))})
    return out


class GerberOrderMixin:
    """Підмішується в JLCOrderAdmin: сторінка й JSON-маршрути форми «Нове PCB замовлення»."""

    def gerber_urls(self):
        v = self.admin_site.admin_view
        return [
            path("gerber/", v(self.gerber_page_view), name="jlcpcb_gerber_page"),
            path("gerber/upload/", v(self.gerber_upload_view), name="jlcpcb_gerber_upload"),
            path("gerber/materials/", v(self.gerber_materials_view), name="jlcpcb_gerber_materials"),
            path("gerber/stackups/", v(self.gerber_stackups_view), name="jlcpcb_gerber_stackups"),
            path("gerber/tips/", v(self.gerber_tips_view, cacheable=True), name="jlcpcb_gerber_tips"),
            path("gerber/<int:draft>/quote/", v(self.gerber_quote_view), name="jlcpcb_gerber_quote"),
            path("gerber/<int:draft>/create/", v(self.gerber_order_view), name="jlcpcb_gerber_order"),
        ]

    # ── права ────────────────────────────────────────────────────────────────

    def _can_draft(self, request) -> bool:
        return request.user.has_perm("jlcpcb.add_jlcdraft") and request.user.has_perm("jlcpcb.change_jlcdraft")

    def _can_order(self, request) -> bool:
        return self._can_draft(request) and self.has_add_permission(request)

    def _form_draft(self, request, pk) -> JLCDraft:
        if request.method != "POST":
            raise PermissionDenied
        if not self._can_draft(request):
            raise PermissionDenied
        d = JLCDraft.objects.filter(pk=pk).first()
        if d is None:
            raise PermissionDenied
        return d

    # ── сторінка ─────────────────────────────────────────────────────────────

    def _option_rows(self, values: dict) -> list:
        groups = []
        for gid, gname in pcb_options.GROUPS:
            rows = []
            for o in pcb_options.OPTIONS:
                if o["group"] != gid:
                    continue
                value = values.get(o["key"], o["default"])
                rows.append({
                    "key": o["key"], "label": o["label"], "kind": o.get("kind", "pills"), "help": o.get("help", ""),
                    "learn": o.get("learn", ""), "when": o.get("when", ""), "value": value,
                    "service": (o.get("service") or ("", ""))[0], "max": o.get("max"),
                    "list": o.get("list") or (), "material": o["key"] in ("tg", "brand"),
                    "choices": [{"v": c[0], "label": c[1], "on": c[0] == value} for c in o.get("choices") or ()],
                })
            groups.append({"id": gid, "name": gname, "rows": rows})
        return groups

    def gerber_page_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        cfg = JLCConfig.get()
        d = None
        if request.GET.get("draft", "").isdigit():
            d = JLCDraft.objects.filter(pk=int(request.GET["draft"]), status=JLCDraft.DRAFT).first()
        values, _ = pcb_options.parse((d.pcb_param if d else None) or {})
        address = (d.address if d and d.address else None) or wizard.default_address()
        state = {
            "draft": d.pk if d else None, "name": d.gerber_name if d else "",
            "values": values, "previews": previews.for_draft(d) if d else {},
            "notes": pcb_options.audit_notes(d.audit) if d else {},
            "audit_error": (d.audit or {}).get("error", "") if d else "",
            "country": (d.country if d else "") or address.get("country") or "DE",
            "post_code": (d.post_code if d else "") or address.get("postalCode") or "",
            "achieve_date": d.achieve_date if d else None, "shipping_method": d.shipping_method if d else "",
            "address": {k: address.get(k) or "" for k in wizard.ADDRESS_FIELDS}, "vat": wizard.company_vat(),
            "urls": {"upload": reverse("admin:jlcpcb_gerber_upload"),
                     "materials": reverse("admin:jlcpcb_gerber_materials"),
                     "stackups": reverse("admin:jlcpcb_gerber_stackups"),
                     "tips": reverse("admin:jlcpcb_gerber_tips") + "?v=" + pcb_pictures.version(),
                     "quote": reverse("admin:jlcpcb_gerber_quote", args=[0]),
                     "create": reverse("admin:jlcpcb_gerber_order", args=[0]),
                     "draft": reverse("admin:jlcpcb_jlcdraft_change", args=[0])},
            "qty": list(pcb_options.QTY_CHOICES),
        }
        return TemplateResponse(request, "admin/jlcpcb/gerber_order.html", {
            **self.admin_site.each_context(request), "title": "Нове замовлення плати", "opts": JLCOrder._meta,
            "groups": self._option_rows(values), "state": state, "has_api_keys": bool(cfg.access_key and cfg.secret_key),
            "can_draft": self._can_draft(request), "can_order": self._can_order(request),
            "address_fields": [{"key": k, "label": wizard.ADDRESS_LABELS[k], "required": k in wizard.ADDRESS_REQUIRED,
                                "max": wizard.ADDRESS_LIMITS.get(k)} for k in wizard.ADDRESS_FIELDS],
            "wizard_url": reverse("admin:jlcpcb_jlcdraft_add"),
            "drafts_url": reverse("admin:jlcpcb_jlcdraft_changelist"),
            "orders_url": reverse("admin:jlcpcb_jlcorder_changelist"),
            "site_quote_url": wizard.SITE_QUOTE_URL,
        })

    # ── 1. Gerber ────────────────────────────────────────────────────────────

    def gerber_upload_view(self, request):
        if request.method != "POST":
            return _fail("POST", 405)
        if not self._can_draft(request):
            return _fail("Немає права створювати замовлення JLCPCB.", 403)
        upload = request.FILES.get("gerber")
        if not upload:
            return _fail("Виберіть файл Gerber (.zip / .rar).")
        d = None
        if str(request.POST.get("draft", "")).isdigit():
            d = JLCDraft.objects.filter(pk=int(request.POST["draft"]), status=JLCDraft.DRAFT).first()
        if d is None:
            d = wizard.new(request.user)
            d.notes = "🟩 Форма «Нове PCB замовлення»"
            d.save(update_fields=["notes", "updated_at"])
        try:
            res = wizard.set_gerber(d, upload)
        except wizard.WizardError as e:
            return _fail(e, draft=d.pk)
        d.refresh_from_db()
        values, _ = pcb_options.parse(d.pcb_param or {})
        return JsonResponse({"ok": True, "draft": d.pk, "name": d.gerber_name, "found": res["found"], "values": values,
                             "notes": pcb_options.audit_notes(d.audit), "audit_error": (d.audit or {}).get("error", ""),
                             "previews": previews.for_draft(d)})

    # ── 2–3. Ціна, строки, доставка ──────────────────────────────────────────

    def _apply(self, d: JLCDraft, data: dict) -> list:
        values = data.get("values") if isinstance(data.get("values"), dict) else {}
        errors = wizard.set_pcb(d, values)
        if errors:
            return errors
        d.refresh_from_db()
        if d.assembly:
            d.assembly = False
            d.save(update_fields=["assembly", "updated_at"])
        return []

    def gerber_quote_view(self, request, draft):
        d = self._form_draft(request, draft)
        data = _json(request)
        errors = self._apply(d, data)
        if errors:
            return _fail(" ".join(errors), errors=errors)
        if data.get("shipping_method"):
            d.shipping_method = str(data["shipping_method"])[:100]
            d.save(update_fields=["shipping_method", "updated_at"])
        try:
            wizard.quote(d, country=data.get("country") or None, post_code=data.get("post_code"),
                         achieve_date=data.get("achieve_date"))
        except wizard.WizardError as e:
            return _fail(e)
        d.refresh_from_db()
        q = d.quote or {}
        return JsonResponse({"ok": True, "quote": {k: q.get(k) for k in (
            "pcb", "weight", "charge_weight", "costs", "ships", "builds", "services", "service_fees")},
            "shipping_method": d.shipping_method, "achieve_date": d.achieve_date, "previews": previews.for_draft(d)})

    # ── 4. Замовлення ────────────────────────────────────────────────────────

    def gerber_order_view(self, request, draft):
        d = self._form_draft(request, draft)
        if not self._can_order(request):
            return _fail("Немає права створювати замовлення JLCPCB.", 403)
        data = _json(request)
        values = data.get("values") if isinstance(data.get("values"), dict) else {}
        asked, errors = pcb_options.clean(values)
        if errors:
            return _fail(" ".join(errors), errors=errors)
        priced, _ = pcb_options.clean(d.pcb_param or {})
        q = d.quote or {}
        if not q.get("pcb") or asked != priced:
            return _fail("Параметри змінились після розрахунку ціни — натисніть «💲 Порахувати ще раз».")
        method = str(data.get("shipping_method") or "")
        if q.get("ships") and method not in [s.get("method") for s in q["ships"]]:
            return _fail("Такої доставки немає в розрахунку JLCPCB — порахуйте ціну ще раз.")
        if data.get("achieve_date") not in (None, ""):
            try:
                achieve = int(data["achieve_date"])
            except (TypeError, ValueError):
                return _fail("Строк виготовлення — у годинах.")
            if achieve != (d.achieve_date or q.get("achieve_date")):
                return _fail("Строк виготовлення змінився після розрахунку ціни — порахуйте ціну ще раз.")
        address = data.get("address") if isinstance(data.get("address"), dict) else {}
        try:
            res = wizard.place_order(d, request.user, address, method, confirm=bool(data.get("confirm")),
                                     vat=data.get("vat"))
        except wizard.WizardError as e:
            return _fail(e)
        order = res["order"]
        return JsonResponse({"ok": True, "message": res["message"], "batch": order.jlc_order_number,
                             "order_url": reverse("admin:jlcpcb_jlcorder_change", args=[order.pk]),
                             "pay_url": wizard.PAY_URL})

    # ── Довідники JLCPCB ─────────────────────────────────────────────────────

    def _catalog(self, request, fn):
        if request.method != "POST":
            return _fail("POST", 405)
        if not self._can_draft(request):
            return _fail("Немає права.", 403)
        client = wizard.client_or_none()
        if client is None:
            return _fail("Немає ключів JLCPCB API.")
        values, _ = pcb_options.parse((_json(request).get("values") or {}))
        try:
            return JsonResponse({"ok": True, "items": fn(client, values)})
        except JLCAPIError as e:
            return _fail(jlc_errors.text(e))

    def gerber_materials_view(self, request):
        return self._catalog(request, materials_view_data)

    def gerber_tips_view(self, request):
        """Пояснення й малюнки варіантів — однакові для всіх, без даних замовлень; браузер кешує (?v= — версія)."""
        if not self.has_view_permission(request):
            raise PermissionDenied
        resp = JsonResponse(pcb_pictures.for_form(), json_dumps_params={"ensure_ascii": False})
        resp["Cache-Control"] = "private, max-age=86400"
        return resp

    def gerber_stackups_view(self, request):
        return self._catalog(request, stackups_view_data)
