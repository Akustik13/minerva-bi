"""
jlcpcb/services/calc.py — відповідь JLCPCB «Online Quotation» (POST /pcb/calculate) людською мовою.

Поля — за документацією JLCPCB (локально API_marketplace/JLCAPI, коротко — jlcpcb/JLCPCB_API.md):
  priceWithoutFreight, orderTotalWeight, pcbCostInfo {stencilFee, projectFee, … totalFee, weight, chargeWeight},
  shipList [{options — код доставки (його треба передати в create), showOptions, cost, day, tariffMoney}],
  achieveDateList [{achieveName, achieveDate — години, achieveChecked "checked", achievePrice}],
  serviceConfigInfoList [{serviceConfigCode, serviceConfigShow, configOptionInfoList [{configOptionShow,
  defaultOption}]}], serviceConfigFeeInfo [{serviceConfigCode, serviceConfigShow, serviceFee, configOptionShow}],
  gerberTop / gerberBottom.
Старі назви (shippingMethod, freightCost, deliveryDays, fee) теж читаються — про запас.

  parse(raw) → {price, weight, charge_weight, total_fee, costs [{key, label, amount}], ships [{method, name,
                price, days, tax}], builds [{hours, name, price, checked}], services [{code, name, group, show,
                options [{value, default}]}], service_fees [{code, name, option, fee}], top, bottom}
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from jlcpcb.services.pcb_options import COST_LABELS, SERVICE_NAMES


def money(v):
    try:
        return Decimal(str(v)).quantize(Decimal("0.01")) if v not in (None, "") else None
    except (InvalidOperation, ValueError):
        return None


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _first(d: dict, *keys):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def _ships(raw: dict) -> list:
    out = []
    for s in raw.get("shipList") or []:
        if not isinstance(s, dict):
            continue
        method = _s(_first(s, "options", "shippingMethod", "shipMethod"))
        if not method:
            continue
        out.append({"method": method[:100],
                    "name": _s(_first(s, "showOptions", "shippingMethodName", "options"))[:120],
                    "price": str(money(_first(s, "cost", "freightCost", "price")) or ""),
                    "days": _s(_first(s, "day", "deliveryDays", "deliveryTime"))[:40],
                    "tax": str(money(_first(s, "tariffMoney", "tax")) or "")})
    return out


def _builds(raw: dict) -> list:
    out = []
    for a in raw.get("achieveDateList") or []:
        if not isinstance(a, dict) or a.get("achieveDate") in (None, ""):
            continue
        try:
            hours = int(float(a["achieveDate"]))
        except (TypeError, ValueError):
            continue
        out.append({"hours": hours, "name": _s(a.get("achieveName"))[:60] or f"{hours} год",
                    "price": str(money(_first(a, "achievePrice", "fee")) or "0.00"),
                    "fee": str(money(_first(a, "achievePrice", "fee")) or "0.00"),
                    "checked": _s(a.get("achieveChecked")).lower() == "checked"})
    return out


def _costs(raw: dict) -> tuple:
    cost = raw.get("pcbCostInfo") if isinstance(raw.get("pcbCostInfo"), dict) else {}
    rows = []
    for k, v in cost.items():
        if k in ("weight", "totalFee", "chargeWeight", "specialFlag", "originStencilMoney", "dummyMoney"):
            continue
        amount = money(v)
        if amount is not None and amount != 0:
            rows.append({"key": k, "label": COST_LABELS.get(k) or f"Інше ({k})", "amount": str(amount)})
    rows.sort(key=lambda r: (r["key"] != "stencilFee", r["label"]))
    return rows, money(cost.get("totalFee")), cost.get("chargeWeight")


def _services(raw: dict) -> list:
    out = []
    for s in raw.get("serviceConfigInfoList") or []:
        if not isinstance(s, dict) or not s.get("serviceConfigCode"):
            continue
        code = _s(s["serviceConfigCode"])[:20]
        opts = []
        for o in s.get("configOptionInfoList") or []:
            if isinstance(o, dict) and _s(o.get("configOptionShow")):
                opts.append({"value": _s(o["configOptionShow"])[:120], "default": bool(o.get("defaultOption"))})
        if not opts:
            continue
        name, group = SERVICE_NAMES.get(code, (_s(s.get("serviceConfigShow")) or code, "more"))
        out.append({"code": code, "name": name, "group": group, "show": _s(s.get("serviceConfigShow"))[:80] or code,
                    "options": opts})
    return out


def _service_fees(raw: dict) -> list:
    out = []
    for f in raw.get("serviceConfigFeeInfo") or []:
        if not isinstance(f, dict):
            continue
        fee = money(f.get("serviceFee"))
        if fee is None or fee == 0:
            continue
        code = _s(f.get("serviceConfigCode"))
        out.append({"code": code, "name": SERVICE_NAMES.get(code, (_s(f.get("serviceConfigShow")) or code,))[0],
                    "option": _s(f.get("configOptionShow") or f.get("configOptionName")), "fee": str(fee)})
    return out


def parse(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    costs, total_fee, charge_weight = _costs(raw)
    return {
        "price": str(money(raw.get("priceWithoutFreight")) or ""),
        "weight": raw.get("orderTotalWeight"),          # грами (документація JLCPCB: Total weight (g))
        "charge_weight": charge_weight,
        "total_fee": str(total_fee or ""),
        "costs": costs,
        "ships": _ships(raw),
        "builds": _builds(raw),
        "services": _services(raw),
        "service_fees": _service_fees(raw),
        "top": _s(raw.get("gerberTop")),
        "bottom": _s(raw.get("gerberBottom")),
    }
