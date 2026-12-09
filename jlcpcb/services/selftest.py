"""
jlcpcb/services/selftest.py — «🧪 Перевірка замовлення плати» (налаштування JLCPCB): увесь шлях замовлення плати
через Open API, крім самого замовлення. Нічого не замовляє й не платить.

  1. ключі (JLCPCB API налаштовано);
  2. uploadGerber — маленька плата Minerva (2 шари, 50 × 40 мм, 2 контакти й 2 отвори);
  3. audit/get — JLCPCB прочитав файл (шари, розмір, зауваги);
  4. calculate — ціна, строки, доставка в країну з налаштувань (DE за замовчуванням);
  5. getAvailablePlateBrandAndTg — матеріали для цих параметрів.

  run(client=None, country=None) → [{"name", "ok", "detail"}]; перший невдалий крок зупиняє решту.
"""
from __future__ import annotations

import io
import zipfile

SAMPLE_NAME = "minerva_selftest.zip"

_HEAD = "%FSLAX46Y46*%\n%MOMM*%\n"
_OUTLINE = _HEAD + ("%ADD10C,0.100000*%\nD10*\nX0Y0D02*\nX50000000Y0D01*\nX50000000Y40000000D01*\n"
                    "X0Y40000000D01*\nX0Y0D01*\nM02*\n")
_PADS = _HEAD + "%ADD11R,2.000000X2.000000*%\nD11*\nX10000000Y10000000D03*\nX40000000Y30000000D03*\nM02*\n"
_DRILL = "M48\nMETRIC,TZ\nT1C0.800\n%\nT1\nX10.000Y10.000\nX40.000Y30.000\nT0\nM30\n"


def sample_gerber() -> bytes:
    """ZIP з Gerber RS-274X і свердлінням: плата 50 × 40 мм, 2 шари."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("minerva.GKO", _OUTLINE)
        z.writestr("minerva.GTL", _PADS)
        z.writestr("minerva.GBL", _PADS)
        z.writestr("minerva.GTS", _PADS)
        z.writestr("minerva.GBS", _PADS)
        z.writestr("minerva.DRL", _DRILL)
    return buf.getvalue()


def run(client=None, country=None) -> list:
    from jlcpcb.services import calc, jlc_errors, pcb_options, wizard
    from jlcpcb.services.api import JLCAPIError

    steps = []

    def step(name, ok, detail=""):
        steps.append({"name": name, "ok": ok, "detail": detail})
        return ok

    client = client or wizard.client_or_none()
    if not step("Ключі JLCPCB API", client is not None,
                "налаштовано" if client else "впишіть App ID, Access Key і Secret Key"):
        return steps
    try:
        key = client.upload_gerber_bytes(sample_gerber(), SAMPLE_NAME)
    except JLCAPIError as e:
        step("Завантаження Gerber (uploadGerber)", False, jlc_errors.text(e))
        return steps
    if not step("Завантаження Gerber (uploadGerber)", bool(key), "fileKey отримано" if key else "без fileKey"):
        return steps
    audit = wizard.audit(client, key)
    if audit.get("error"):
        step("Перевірка Gerber (audit)", False, audit["error"])
        return steps
    found = pcb_options.from_audit(audit)
    notes = pcb_options.audit_notes(audit)
    detail = ", ".join(f"{k} {v}" for k, v in found.items()) or "JLCPCB не віддав шари й розмір"
    if notes.get("red"):
        detail += f" · помилок: {len(notes['red'])}"
    if audit.get("gerberTop") or audit.get("gerberBottom"):
        detail += " · картинки плати є"
    step("Перевірка Gerber (audit)", True, detail)
    values, _ = pcb_options.parse({"layer": 2, "width": 50, "length": 40, "qty": 5, **found})
    pcb, errors = pcb_options.clean(values)
    if errors:
        step("Ціна (calculate)", False, " ".join(errors))
        return steps
    try:
        raw = client.calculate_quote(file_key=key, pcb_param=pcb, achieve_date=120,
                                     country=(country or "DE").upper()[:2])
    except JLCAPIError as e:
        step("Ціна (calculate)", False, jlc_errors.text(e))
        return steps
    c = calc.parse(raw)
    ships = ", ".join(f"{s['name'] or s['method']} ${s['price']}" for s in c["ships"][:3])
    builds = ", ".join(b["name"] for b in c["builds"][:4])
    if not step("Ціна (calculate)", bool(c["price"]),
                f"5 плат ${c['price'] or '—'} · строки: {builds or '—'} · доставка: {ships or 'немає'}"):
        return steps
    if not c["ships"]:
        step("Доставка", False, "JLCPCB не віддав жодного способу доставки в цю країну — замовлення не вийде")
        return steps
    try:
        plates = client.get_plate_brands(**pcb_options.plate_brand_args(values))
        step("Матеріали (getAvailablePlateBrandAndTg)", True, f"варіантів: {len(plates or [])}")
    except JLCAPIError as e:                         # не зупиняє замовлення — лише список матеріалів
        step("Матеріали (getAvailablePlateBrandAndTg)", False, jlc_errors.text(e))
    return steps
