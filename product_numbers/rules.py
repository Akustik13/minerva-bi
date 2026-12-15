"""Підбір номера без AI: слова довідників («Слова для підбору») і частоти в тексті.

«BLE AoA анкер, тестова плата» → тип TB (тестова плата) і TM (анкер), частота 24 (ble, aoa); «антена LoRa 868 для
Muster GmbH» → AN, 08, клієнт Muster GmbH. Розробник — той, хто питає (прив'язаний до людини в довіднику).
Опечатки («тесстова») — схожість слів (difflib) для слів від 5 літер.
"""
from __future__ import annotations

import difflib
import re
from decimal import Decimal

from .models import Application, NumberCustomer, ProductNumber, ProductType

WORD_RE = re.compile(r"[0-9a-zа-яіїєґ'ʼ.+/-]+", re.I)
FREQ_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(ghz|mhz|khz|ггц|мгц|кгц)", re.I)
BARE_FREQ = {"433": Decimal(433), "868": Decimal(868), "915": Decimal(915), "2400": Decimal(2400),
             "2.4": Decimal(2400), "2.45": Decimal(2450), "5.8": Decimal(5800), "5.9": Decimal(5900),
             "13.56": Decimal("13.56"), "1575": Decimal(1575), "1.575": Decimal(1575)}
UNIT = {"ghz": Decimal(1000), "ггц": Decimal(1000), "mhz": Decimal(1), "мгц": Decimal(1),
        "khz": Decimal("0.001"), "кгц": Decimal("0.001")}
FUZZY = 0.82
SIMILAR_MAX = 25


def _norm(text) -> str:
    return " ".join(WORD_RE.findall(str(text or "").lower().replace("ʼ", "'")))


def _words(keywords) -> list:
    return [w.strip().lower() for w in str(keywords or "").replace(";", ",").split(",") if w.strip()]


def _hit(word, text, tokens) -> str:
    """Чи є слово-ключ у тексті: фраза — підрядком; слово — так само, з початку слова або схоже (опечатка)."""
    if " " in word or "/" in word or "-" in word:
        return "exact" if word in text else ""
    if word in tokens:
        return "exact"
    if len(word) >= 4 and any(t.startswith(word) for t in tokens):
        return "prefix"
    if len(word) >= 5:
        for t in tokens:
            if len(t) >= 5 and difflib.SequenceMatcher(None, word, t).ratio() >= FUZZY:
                return "fuzzy"
    return ""


def _score(obj, text, tokens) -> tuple:
    """(бали, слово) для одного запису довідника за його назвою й словами."""
    best, why = 0, ""
    words = _words(obj.keywords) + [obj.name.lower()]
    for w in words:
        kind = _hit(w, text, tokens)
        if not kind:
            continue
        pts = {"exact": 10, "prefix": 7, "fuzzy": 5}[kind] + min(len(w), 20) / 4
        if pts > best:
            best, why = pts, w
    return best, why


def frequencies(text) -> list:
    """Частоти в тексті, МГц: «868 MHz», «2.4 GHz», «433» (відомі числа без одиниці)."""
    out = []
    low = str(text or "").lower().replace(",", ".")
    for m in FREQ_RE.finditer(low):
        try:
            out.append(Decimal(m.group(1)) * UNIT[m.group(2).lower()])
        except Exception:  # noqa: BLE001
            pass
    for token in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])", low):
        if token in BARE_FREQ and BARE_FREQ[token] not in out:
            out.append(BARE_FREQ[token])
    return out


def guess(text, user=None) -> dict:
    """{types: [{code, name, score, why}], applications: […], creator, customer} — найкращі першими."""
    from .services import creator_for
    text_n = _norm(text)
    tokens = set(text_n.split())
    types = []
    for t in ProductType.objects.filter(is_active=True):
        s, why = _score(t, text_n, tokens)
        if s:
            types.append({"code": t.code, "name": t.name, "score": round(s, 1), "why": why})
    apps = []
    freqs = frequencies(text)
    for a in Application.objects.filter(is_active=True):
        s, why = _score(a, text_n, tokens)
        if a.band_from_mhz is not None and a.band_to_mhz is not None:
            for f in freqs:
                if a.band_from_mhz <= f <= a.band_to_mhz:
                    width = float(a.band_to_mhz - a.band_from_mhz) or 1.0
                    pts = 12 + max(0.0, 6 - min(6.0, width / 20))    # вужчий діапазон — точніше
                    if pts > s:
                        s, why = pts, f"{f.normalize():f} МГц"
        if s:
            apps.append({"code": a.code, "name": a.name, "score": round(s, 1), "why": why})
    types.sort(key=lambda x: -x["score"])
    apps.sort(key=lambda x: -x["score"])
    me = creator_for(user)
    customer = None
    for c in NumberCustomer.objects.filter(is_active=True):
        name = c.name.lower()
        if len(name) >= 3 and re.search(r"(?<![0-9a-zа-я])" + re.escape(name) + r"(?![0-9a-zа-я])", text_n):
            customer = {"id": c.pk, "name": c.name, "code": c.code}
            break
    return {"types": types[:5], "applications": apps[:5], "creator": me.code if me else "",
            "creator_name": me.name if me else "", "customer": customer, "frequencies": [float(f) for f in freqs]}


def similar(text, guessed=None, limit=SIMILAR_MAX) -> list:
    """Схожі наявні номери: спільні слова в описі + та сама група тип / частота, що вгадали. → [ProductNumber]."""
    tokens = [t for t in _norm(text).split() if len(t) >= 3 and not t.isdigit()][:12]
    qs = ProductNumber.objects.select_related("type", "application", "creator", "customer")
    scored = {}
    for t in tokens:
        for o in qs.filter(description__icontains=t)[:60]:
            scored[o.pk] = (scored.get(o.pk, (0, o))[0] + 2, o)
    if guessed:
        for ty in guessed.get("types", [])[:2]:
            for ap in guessed.get("applications", [])[:2]:
                for o in qs.filter(base__startswith=ty["code"] + ap["code"]).order_by("-base")[:15]:
                    scored[o.pk] = (scored.get(o.pk, (0, o))[0] + 3, o)
    return [o for _, o in sorted(scored.values(), key=lambda x: (-x[0], x[1].base))[:limit]]
