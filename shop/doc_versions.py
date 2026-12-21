"""📄 Версії документів замовлення для сайту магазину (Shop.bridge_documents, Shop.bridge_backchannel).

Документ — вид (OC / CI / PL / PI) + номер одного замовлення, зі стабільним `uid` (document_id). Кожен різний вміст
PDF цього документа — окрема незмінна версія (`uid` = version_id, SHA-256 байтів, приватна копія в
MEDIA_ROOT/order_doc_versions/ — лише через API й адмінку, не через /media/). Версії знаходить `sync(order)` у теці
замовлення media/orders/<джерело>/<номер>/ (як і раніше — PDF з назвами документів; попередні версії сайту —
«Ersetzt_<дата>_<назва>»); файл, який перезаписали або видалили, лишається версією (in_folder = False).

Хто що бачить:
  картка магазину /shop/orders/{PO}/  — усі версії (documents_payload): document_id, version_id, sha256, source
                                         (minerva / webshop), state, customer_visible, send_history
  кабінет покупця                      — лише одна версія кожного документа (visible): вибрана людиною
                                         («📄 Документи для сайту» замовлення), інакше єдина видана, інакше та, що
                                         справді надіслана покупцю; кілька без вибору — нічого (чекає вибору)
  GET /shop/orders/{PO}/documents/versions/{version_id}/ — незмінний PDF версії

Сайт повідомляє про надіслане (record_shop_send, POST /orders/{id}/shop-documents/): власна Rechnung /
Bestellbestätigung сайту (квитанція або PDF) або вибраний PDF з Minerva (source=minerva, document_id, version_id).
Нічого не надсилає, не створює рахунків, не рухає склад і нічого не публікує.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone as dt_tz
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

STORE = "order_doc_versions"           # MEDIA_ROOT/order_doc_versions/<sha[:2]>/<sha>.pdf — tabele/media.NOBODY
MAX_PDF = 12 * 1024 * 1024             # як SHOP_DOC_MAX_PDF сайту
MAX_LIST = 60                          # сайт вибирає з не більше ніж 60 документів (без мовчазного обрізання)
MAX_BODY = 18 * 1024 * 1024            # PDF 12 МіБ у base64 (+33 %) + JSON
OLD_PREFIX = "Ersetzt_"
_OLD_RE = re.compile(r"^Ersetzt_(\d{4}-\d{2}-\d{2}|alt)_(.+)$")
SHA_RE = re.compile(r"^[a-f0-9]{64}$")
RECEIPT_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
NAME_RE = re.compile(r"^[^/\\\x00-\x1f]{1,146}\.pdf$", re.I)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SEND_KINDS = {"confirmation": "OC", "invoice": "CI"}
KIND_ORDER = {"OC": 0, "PI": 1, "CI": 2, "PL": 3}


class DocError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def body(self) -> dict:
        return {"detail": self.message, "code": self.code, **self.extra}


def enabled(shop) -> bool:
    return bool(shop is not None and shop.bridge_documents)


def touch(order) -> None:
    """У теці замовлення з'явився / змінився PDF (рахунок Minerva, документ із сайту, завантаження): одразу
    записати версію — так покупець і сайт бачать її з першого запиту, а сайт отримує order.documents_changed.
    Лише для магазинів з «Документами з версіями»; збій — тихо (запишеться при наступному читанні)."""
    from .bridge import shop_of
    try:
        if order is not None and enabled(shop_of(order)):
            sync(order)
    except Exception:  # noqa: BLE001
        logger.warning("doc_versions.touch failed for order %s", getattr(order, "pk", None), exc_info=True)


# ── Файли ────────────────────────────────────────────────────────────────────

def folder_of(order) -> Path:
    return Path(settings.MEDIA_ROOT) / "orders" / (order.source or "manual") / order.order_number


def store_path(sha: str) -> Path:
    return Path(settings.MEDIA_ROOT) / STORE / sha[:2] / f"{sha}.pdf"


def _hash_file(path: Path) -> tuple[str, int]:
    """(sha256, розмір) з кешем за шляхом, розміром і часом зміни — тека читається на кожен запит картки."""
    from core.shared_cache import cache
    st = path.stat()
    key = "docsha:" + hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8")).hexdigest()
    sha = cache.get(key)
    if not sha:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        sha = h.hexdigest()
        cache.set(key, sha, 30 * 86400)
    return sha, st.st_size


def _keep_copy(sha: str, src: Path | None = None, data: bytes | None = None) -> str:
    """Приватна незмінна копія версії (один файл на вміст). → шлях відносно MEDIA_ROOT."""
    target = store_path(sha)
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".{os.getpid()}.part")
        if data is None:
            with open(src, "rb") as fh:
                data = fh.read()
        if hashlib.sha256(data).hexdigest() != sha:       # файл змінився між хешем і копією — наступного разу
            return ""
        tmp.write_bytes(data)
        os.replace(tmp, target)
    return f"{STORE}/{sha[:2]}/{sha}.pdf"


def split_old(name: str) -> tuple[str, bool]:
    """«Ersetzt_2026-12-12_Rechnung_CI-1.pdf» → ("Rechnung_CI-1.pdf", True)."""
    m = _OLD_RE.match(name)
    return (m.group(2), True) if m else (name, False)


_NUMBER_NAME_RE = re.compile(r"^(?:TEST-)?(OC|PI|CI|PL)-[A-Za-z0-9]", re.I)


def kind_of(name: str) -> str:
    """Вид документа з назви файлу: як кабінет (accounts._doc_kind), а ще назва, що починається з номера
    документа («CI-31728-001.pdf» — так називає файл сайт)."""
    from .accounts import _doc_kind
    kind = _doc_kind(name)
    if kind:
        return kind
    m = _NUMBER_NAME_RE.match(name or "")
    return m.group(1).upper() if m else ""


def number_in(name: str, kind: str) -> str:
    """Номер документа з назви файлу: «Rechnung_CI-45678-003.pdf» → CI-45678-003 (і TEST-CI-0001)."""
    stem = name.rsplit(".", 1)[0]
    m = re.search(rf"(?:TEST-)?{kind}-[A-Za-z0-9][A-Za-z0-9-]{{0,40}}", stem)
    return m.group(0).rstrip("-") if m else ""


# ── Реєстр версій ────────────────────────────────────────────────────────────

class Unreadable(Exception):
    """Теку замовлення не прочитано — краще помилка, ніж «документів немає»."""


def _site_shas(order) -> set:
    from .models import OrderDocumentSend, ShopSiteDocument
    shas = set(ShopSiteDocument.objects.filter(order=order).values_list("sha256", flat=True))
    shas |= set(OrderDocumentSend.objects.filter(order=order, source="webshop").exclude(sha256="")
                .values_list("sha256", flat=True))
    return shas


def sync(order) -> list:
    """Знайти версії документів у теці замовлення (нові — з приватною копією). → документи з версіями.
    Unreadable — теку не прочитано."""
    from .models import OrderDocument, OrderDocumentVersion as V
    folder = folder_of(order)
    try:
        files = ([f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".pdf"]
                 if folder.is_dir() else [])
    except OSError as e:
        raise Unreadable(str(e)) from e
    numbers = {}
    try:
        numbers = dict(order.shop_info.doc_numbers or {})
    except Exception:  # noqa: BLE001 — замовлення без ShopOrder
        pass
    site = None
    seen = set()
    added = False
    for f in sorted(files, key=lambda p: p.name):
        base, old = split_old(f.name)
        kind = kind_of(base)
        if not kind:
            continue
        try:
            sha, size = _hash_file(f)
        except OSError as e:
            raise Unreadable(str(e)) from e
        number = number_in(base, kind) or numbers.get(kind, "")
        doc, _ = OrderDocument.objects.get_or_create(order=order, kind=kind, number=number[:64])
        v = V.objects.filter(document=doc, sha256=sha).first()
        if v is None:
            if site is None:
                site = _site_shas(order)
            stored = _keep_copy(sha, src=f)
            if not stored:
                continue
            try:
                with transaction.atomic():
                    v = V.objects.create(document=doc, sha256=sha, size=size, name=f.name[:200],
                                         original_name=base[:200],
                                         source=V.WEBSHOP if sha in site else V.MINERVA,
                                         state=V.REPLACED if old else V.ISSUED, stored=stored, in_folder=True)
                added = True
                # квитанції сайту без PDF (receipt) з тим самим SHA-256 — тепер належать цій версії
                from .models import OrderDocumentSend
                OrderDocumentSend.objects.filter(order=order, version__isnull=True, sha256=sha).update(version=v)
            except IntegrityError:
                v = V.objects.get(document=doc, sha256=sha)
        else:
            changes = {}
            if not v.in_folder or (v.name != f.name and v.pk not in seen):
                changes.update(in_folder=True, name=f.name[:200])
            if old and v.state == V.ISSUED:
                changes["state"] = V.REPLACED
            if changes:
                V.objects.filter(pk=v.pk).update(**changes, updated_at=timezone.now())
                added = added or "state" in changes
        seen.add(v.pk)
    gone = V.objects.filter(document__order=order, in_folder=True).exclude(pk__in=seen)
    gone.update(in_folder=False, updated_at=timezone.now())
    # перезаписаний файл (та сама назва, інший вміст) — попередня версія замінена
    for doc in OrderDocument.objects.filter(order=order):
        live = {v.original_name for v in doc.versions.all() if v.in_folder}
        if doc.versions.filter(in_folder=False, state=V.ISSUED, original_name__in=live).update(
                state=V.REPLACED, updated_at=timezone.now()):
            added = True
    if added:
        changed(order)
    return list(OrderDocument.objects.filter(order=order).prefetch_related("versions__sends")
                .select_related("released"))


# ── Хто що бачить ────────────────────────────────────────────────────────────

def _customer_sends(v) -> list:
    return [s for s in v.sends.all() if s.recipient_role == "customer" and s.state != "failed"]


def visible(doc):
    """Версія, яку бачить покупець: вибрана людиною → єдина видана → єдина справді надіслана покупцю; інакше None
    (кілька версій без вибору — «Keine automatische Auswahl nach Dateidatum»)."""
    from .models import OrderDocumentVersion as V
    if doc.released_id and doc.released and doc.released.state not in (V.CANCELLED, V.DRAFT):
        return doc.released
    issued = [v for v in doc.versions.all() if v.state == V.ISSUED]
    if len(issued) == 1:
        return issued[0]
    sent = [v for v in issued if _customer_sends(v)]
    return sent[0] if len(sent) == 1 else None


def needs_choice(doc) -> bool:
    from .models import OrderDocumentVersion as V
    return visible(doc) is None and sum(1 for v in doc.versions.all() if v.state == V.ISSUED) > 1


def _unique_names(docs) -> dict:
    """{pk версії: назва для сайту}: файл у теці — його назва; версія без файлу — «v<8 знаків ID>_<назва>»
    (сайт вибирає й завантажує за назвою — назви в переліку не повторюються)."""
    out, used = {}, set()
    versions = [v for d in docs for v in d.versions.all()]
    for v in sorted(versions, key=lambda v: (not v.in_folder, v.created_at, v.pk)):
        name = v.name if v.in_folder else f"v{str(v.uid)[:8]}_{v.original_name or v.name}"
        if name in used:
            name = f"v{str(v.uid)[:8]}_{v.original_name or v.name}"
        used.add(name)
        out[v.pk] = name
    return out


def history(order, v) -> list:
    """Надсилання версії: квитанції сайту (зворотний канал і документи, які Minerva забирає з сайту)."""
    from .models import ShopSiteDocument
    rows, seen = [], set()
    for s in sorted(v.sends.all(), key=lambda s: (s.sent_at or s.created_at, s.pk)):
        seen.add(s.receipt_id)
        rows.append({"receipt_id": s.receipt_id, "source": s.source, "recipient_role": s.recipient_role,
                     "channel": s.channel, "state": s.state, "sent_at": s.sent_at, "version_id": str(v.uid)})
    for d in ShopSiteDocument.objects.filter(order=order, sha256=v.sha256).order_by("sent_at", "pk"):
        if d.receipt_id in seen:
            continue
        rows.append({"receipt_id": d.receipt_id, "source": "webshop", "recipient_role": "customer",
                     "channel": "email", "state": "accepted", "sent_at": d.sent_at, "version_id": str(v.uid)})
    return rows


def documents_payload(order, info=None) -> dict:
    """documents[] картки магазину з версіями. → {"documents": [...], "documents_total", "documents_truncated"}."""
    from .numbering import KINDS
    docs = sync(order)
    names = _unique_names(docs)
    out = []
    for doc in sorted(docs, key=lambda d: (KIND_ORDER.get(d.kind, 9), d.number)):
        shown = visible(doc)
        for v in sorted(doc.versions.all(), key=lambda v: (v.created_at, v.pk)):
            sends = history(order, v)
            out.append({
                "kind": doc.kind, "title": KINDS.get(doc.kind, doc.kind), "name": names[v.pk],
                "original_name": v.original_name or v.name, "number": doc.number, "size": v.size,
                "date": timezone.localtime(v.created_at).date(),
                "document_id": str(doc.uid), "version_id": str(v.uid), "source": v.source, "sha256": v.sha256,
                "state": v.state, "in_folder": v.in_folder, "customer_visible": shown is not None and shown.pk == v.pk,
                "too_large": v.size > MAX_PDF,
                "send_history": sends, "send_history_state": "known" if sends else "unknown",
            })
    total = len(out)
    return {"documents": out[:MAX_LIST], "documents_total": total, "documents_truncated": total > MAX_LIST}


def customer_documents(order) -> list[dict]:
    """Кабінет покупця: лише одна вибрана версія кожного документа (форма — як shop.accounts.order_documents)."""
    from .numbering import KINDS
    docs = sync(order)
    names = _unique_names(docs)
    out = []
    for doc in sorted(docs, key=lambda d: (KIND_ORDER.get(d.kind, 9), d.number)):
        v = visible(doc)
        if v is None:
            continue
        out.append({"kind": doc.kind, "title": KINDS.get(doc.kind, doc.kind), "name": names[v.pk],
                    "number": doc.number, "size": v.size, "date": timezone.localtime(v.created_at).date(),
                    "_version": v})
    return out


def version_file(order, version_id: str) -> tuple[Path, str]:
    """(шлях до незмінного PDF, назва) версії цього замовлення; DocError 404."""
    from .models import OrderDocumentVersion as V
    if not UUID_RE.match(str(version_id or "").lower()):
        raise DocError(404, "version_not_found", "Версії документа немає.")
    sync(order)
    v = V.objects.filter(uid=str(version_id).lower(), document__order=order).select_related("document").first()
    if v is None:
        raise DocError(404, "version_not_found", "Версії документа немає.")
    path = Path(settings.MEDIA_ROOT) / v.stored if v.stored else None
    if path is None or not path.is_file():
        raise DocError(404, "version_missing", "Файл версії не знайдено.")
    return path, v.original_name or v.name


def file_by_name(order, name: str) -> Path | None:
    """Файл за назвою з documents[] (у теці або версія «v…_назва» з приватної копії); None — немає."""
    docs = sync(order)
    names = _unique_names(docs)
    for doc in docs:
        for v in doc.versions.all():
            if names.get(v.pk) == name:
                if v.in_folder and (folder_of(order) / v.name).is_file():
                    return folder_of(order) / v.name
                p = Path(settings.MEDIA_ROOT) / v.stored if v.stored else None
                return p if p and p.is_file() else None
    return None


# ── Дії людини ───────────────────────────────────────────────────────────────

def _audit(user, obj, extra: dict):
    try:
        from django.contrib.contenttypes.models import ContentType
        from core.models import AuditLog
        AuditLog.objects.create(user=user, action=AuditLog.Action.UPDATE,
                                content_type=ContentType.objects.get_for_model(type(obj)),
                                object_id=str(obj.pk), object_repr=str(obj)[:200], extra=extra)
    except Exception:  # noqa: BLE001
        logger.warning("doc versions audit failed")


def release(doc, version, user=None) -> None:
    """Показувати покупцю саме цю версію (None — правило за замовчуванням). Подія order.documents_changed."""
    from .models import OrderDocument, OrderDocumentVersion as V
    if version is not None and (version.document_id != doc.pk or version.state in (V.CANCELLED, V.DRAFT)):
        raise DocError(400, "bad_version", "Цю версію не можна показати покупцю.")
    before = str(doc.released.uid) if doc.released_id else None
    OrderDocument.objects.filter(pk=doc.pk).update(released=version, released_by=user,
                                                   released_at=timezone.now() if version else None)
    _audit(user, doc, {"released": {"before": before, "after": str(version.uid) if version else None}})
    changed(doc.order)


def set_state(version, state: str, user=None) -> None:
    from .models import OrderDocument, OrderDocumentVersion as V
    if state not in dict(V.STATES):
        raise DocError(400, "bad_state", "Невідомий стан.")
    before = version.state
    V.objects.filter(pk=version.pk).update(state=state, updated_at=timezone.now())
    if state in (V.CANCELLED, V.DRAFT):
        OrderDocument.objects.filter(pk=version.document_id, released=version).update(released=None)
    _audit(user, version, {"state": {"before": before, "after": state}})
    changed(version.document.order)


def changed(order) -> None:
    """Подія order.documents_changed (після commit; хто отримує — api/webhooks._payload_for: сайт магазину лише
    з «Подіями оплати й документів», інші вебхуки — якщо вибрали цю подію)."""
    from api.webhooks import documents_changed
    documents_changed(order.pk)


# ── Зворотний канал: сайт повідомляє про надіслане ───────────────────────────

def _when(text):
    try:
        d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return d if timezone.is_aware(d) else d.replace(tzinfo=dt_tz.utc)


def _txt(data, key, n) -> str:
    v = data.get(key)
    return v.strip()[:n] if isinstance(v, str) else ""


def _request_hash(clean: dict) -> str:
    raw = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clean_send(order, data: dict) -> dict:
    """Перевірка тіла зворотного каналу: 400 — формат, 409 — не те замовлення / номер."""
    if not isinstance(data, dict):
        raise DocError(400, "bad_body", "Очікується JSON-об'єкт.")
    info = getattr(order, "shop_info", None)
    receipt = _txt(data, "receipt_id", 64)
    if not RECEIPT_RE.match(receipt):
        raise DocError(400, "bad_receipt", "receipt_id: 8–64 знаки A–Z, a–z, 0–9, _ або -.")
    number = _txt(data, "order_number", 64)
    if number not in {order.order_number, getattr(info, "site_ref", "") or order.order_number}:
        raise DocError(409, "order_mismatch", "order_number не відповідає цьому замовленню.")
    kind = SEND_KINDS.get(_txt(data, "kind", 20))
    if not kind:
        raise DocError(400, "bad_kind", "kind: confirmation або invoice.")
    doc_number = _txt(data, "document_number", 64)
    if not re.match(rf"^(?:TEST-)?{kind}-[A-Za-z0-9][A-Za-z0-9-]*$", doc_number):
        raise DocError(409, "number_mismatch", f"document_number — номер {kind}-… цього виду документа.")
    issued = ((info.doc_numbers or {}).get(kind) if info is not None else "") or ""
    if issued and issued != doc_number:
        raise DocError(409, "number_mismatch", f"Замовленню вже видано {kind} з іншим номером.", issued=issued)
    sha = _txt(data, "sha256", 64).lower()
    if not SHA_RE.match(sha):
        raise DocError(400, "bad_sha256", "sha256: 64 знаки 0–9, a–f.")
    filename = _txt(data, "filename", 150)
    if filename and (not NAME_RE.match(filename) or os.path.basename(filename) != filename):
        raise DocError(400, "bad_filename", "filename: назва PDF без шляху.")
    sent_at = _when(data.get("sent_at"))
    if sent_at is None:
        raise DocError(400, "bad_sent_at", "sent_at: дата й час ISO 8601.")
    source = _txt(data, "source", 10) or "webshop"
    if source not in ("webshop", "minerva"):
        raise DocError(400, "bad_source", "source: webshop або minerva.")
    role = _txt(data, "recipient_role", 12) or "customer"
    if role not in ("customer", "accounting", "internal"):
        raise DocError(400, "bad_recipient_role", "recipient_role: customer, accounting або internal.")
    state = _txt(data, "state", 12) or "accepted"
    if state not in ("accepted", "delivered", "failed", "unknown"):
        raise DocError(400, "bad_state", "state: accepted, delivered, failed або unknown.")
    out = {"receipt_id": receipt, "order_number": number, "kind": kind, "document_number": doc_number,
           "revision": _txt(data, "revision", 64), "filename": filename, "sent_at": sent_at.isoformat(),
           "sha256": sha, "source": source, "recipient_role": role, "state": state,
           "document_id": _txt(data, "document_id", 40).lower(), "version_id": _txt(data, "version_id", 40).lower()}
    if source == "minerva" and "pdf_base64" in data:
        raise DocError(422, "pdf_not_allowed", "Для PDF з Minerva pdf_base64 не надсилається — лише ID версії.")
    if source == "webshop" and (out["document_id"] or out["version_id"]):
        raise DocError(400, "bad_ids", "document_id / version_id — лише для source=minerva.")
    return out


def _decode_pdf(raw, sha: str) -> bytes:
    """Строге декодування base64: розмір, початок %PDF, SHA-256. DocError 422."""
    if not isinstance(raw, str) or not raw:
        raise DocError(422, "bad_pdf", "pdf_base64 порожній.")
    if len(raw) > (MAX_PDF * 4) // 3 + 8:
        raise DocError(422, "pdf_too_large", "PDF більший за 12 МіБ.")
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise DocError(422, "bad_base64", "pdf_base64 — некоректний base64.")
    if len(data) > MAX_PDF:
        raise DocError(422, "pdf_too_large", "PDF більший за 12 МіБ.")
    if not data.startswith(b"%PDF"):
        raise DocError(422, "not_pdf", "Файл не PDF.")
    if hashlib.sha256(data).hexdigest() != sha:
        raise DocError(422, "sha256_mismatch", "SHA-256 не збігається з PDF.")
    return data


def _minerva_version(order, c: dict):
    """Версія Minerva, яку сайт надіслав: за version_id / document_id; без ID (старі файли) — лише якщо однозначно
    збігаються замовлення, номер, назва й SHA-256. Інакше DocError 409."""
    from .models import OrderDocumentVersion as V
    sync(order)
    qs = V.objects.filter(document__order=order).select_related("document")
    if c["version_id"]:
        v = qs.filter(uid=c["version_id"]).first() if UUID_RE.match(c["version_id"]) else None
        if v is None:
            raise DocError(409, "version_unknown", "Такої версії в цьому замовленні немає.")
        if c["document_id"] and str(v.document.uid) != c["document_id"]:
            raise DocError(409, "version_mismatch", "version_id належить іншому документу.")
    elif c["document_id"]:
        cand = [v for v in qs.filter(sha256=c["sha256"]) if str(v.document.uid) == c["document_id"]]
        if len(cand) != 1:
            raise DocError(409, "version_unknown", "Версію документа за document_id і SHA-256 не знайдено.")
        v = cand[0]
    else:
        cand = [v for v in qs.filter(sha256=c["sha256"])
                if v.document.number == c["document_number"]
                and c["filename"] in (v.name, v.original_name)]
        if len(cand) != 1:
            raise DocError(409, "version_ambiguous", "Файл не вдалося однозначно зіставити з версією Minerva "
                                                     "(замовлення, номер, назва, SHA-256).")
        v = cand[0]
    if v.sha256 != c["sha256"]:
        raise DocError(409, "sha256_mismatch", "SHA-256 не збігається з цією версією Minerva.")
    if v.document.kind != c["kind"] or (v.document.number and v.document.number != c["document_number"]):
        raise DocError(409, "number_mismatch", "Вид або номер документа не збігається з версією Minerva.")
    if v.source != V.MINERVA:
        raise DocError(409, "not_minerva_version", "Це копія документа сайту, а не версія Minerva.")
    return v


def _save_webshop_pdf(order, shop, c: dict, data: bytes) -> None:
    """PDF сайту — у теку замовлення як документ з сайту (та сама логіка, що shop/site_documents)."""
    from . import site_documents
    from .models import ShopSiteDocument as D
    try:
        with transaction.atomic():
            row, _ = D.objects.get_or_create(
                shop=shop, receipt_id=c["receipt_id"],
                defaults={"site": "api", "order_number": order.order_number, "order": order,
                          "kind": "confirmation" if c["kind"] == "OC" else "invoice",
                          "number": c["document_number"], "filename": c["filename"] or f"{c['document_number']}.pdf",
                          "sent_at": _when(c["sent_at"]), "sha256": c["sha256"], "size": len(data), "latest": True,
                          "state": D.WAITING})
    except IntegrityError:
        row = D.objects.get(shop=shop, receipt_id=c["receipt_id"])
    if row.state != D.SAVED:
        name = row.filename if kind_of(row.filename) == c["kind"] else (
            f"{'Auftragsbestaetigung' if c['kind'] == 'OC' else 'Rechnung'}_{c['document_number']}.pdf")
        d = {"minerva_id": str(order.pk), "filename": name, "latest": True}
        site_documents.save(row, None, d, data=data)


def record_shop_send(order, shop, data: dict) -> tuple[int, dict]:
    """POST /orders/{id}/shop-documents/ → (HTTP-статус, тіло). 201 — новий запис, 200 — та сама квитанція з тим
    самим вмістом; DocError: 400 / 409 / 422. Нічого не надсилає й рахунків не створює."""
    from .models import OrderDocumentSend as S, OrderDocumentVersion as V
    c = _clean_send(order, data)
    pdf_raw = data.get("pdf_base64") if isinstance(data, dict) else None
    req_hash = _request_hash(c)
    prev = S.objects.filter(order=order, receipt_id=c["receipt_id"]).select_related("version__document").first()
    if prev is not None:
        if prev.request_hash != req_hash:
            raise DocError(409, "receipt_conflict", "Квитанція з цим receipt_id уже записана з іншими даними.")
        return 200, _send_body(prev, created=False)
    version = None
    if c["source"] == "minerva":
        version = _minerva_version(order, c)
    else:
        if pdf_raw is not None:
            pdf = _decode_pdf(pdf_raw, c["sha256"])
            _keep_copy(c["sha256"], data=pdf)
            _save_webshop_pdf(order, shop, c, pdf)
        docs = sync(order)
        version = next((v for d in docs for v in d.versions.all() if v.sha256 == c["sha256"]), None)
        if version is not None and version.source != V.WEBSHOP:
            V.objects.filter(pk=version.pk).update(source=V.WEBSHOP)   # байти, які сайт сам сформував і надіслав
            version.source = V.WEBSHOP
    try:
        with transaction.atomic():
            row = S.objects.create(
                order=order, version=version, receipt_id=c["receipt_id"], kind=c["kind"],
                number=c["document_number"], filename=c["filename"], sha256=c["sha256"], revision=c["revision"],
                source=c["source"], recipient_role=c["recipient_role"], state=c["state"],
                sent_at=_when(c["sent_at"]), request_hash=req_hash)
    except IntegrityError:                 # паралельний повтор тієї самої квитанції
        row = S.objects.get(order=order, receipt_id=c["receipt_id"])
        if row.request_hash != req_hash:
            raise DocError(409, "receipt_conflict", "Квитанція з цим receipt_id уже записана з іншими даними.")
        return 200, _send_body(row, created=False)
    _maybe_mark_confirm_sent(order, row)
    changed(order)
    return 201, _send_body(row, created=True)


def _maybe_mark_confirm_sent(order, row) -> None:
    """Bestellbestätigung покупцю справді надіслано (квитанція сайту) → order_confirm_sent_at, якщо ще порожнє."""
    from sales.models import SalesOrder
    if row.kind == "OC" and row.recipient_role == "customer" and row.state in ("accepted", "delivered") and row.sent_at:
        SalesOrder.objects.filter(pk=order.pk, order_confirm_sent_at__isnull=True).update(
            order_confirm_sent_at=row.sent_at)


def _send_body(row, created: bool) -> dict:
    v = row.version
    return {"receipt_id": row.receipt_id, "sha256": row.sha256, "created": created,
            "order_number": row.order.order_number,
            "kind": row.kind, "document_number": row.number, "source": row.source,
            "recipient_role": row.recipient_role, "state": row.state, "sent_at": row.sent_at,
            "document_id": str(v.document.uid) if v else None, "version_id": str(v.uid) if v else None}
