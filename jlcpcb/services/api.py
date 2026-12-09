"""
jlcpcb/services/api.py — JLCPCB Open API client

Base URL:  https://open.jlcpcb.com
Auth:      JOP scheme (single Authorization header)
  Authorization: JOP appid="...",accesskey="...",timestamp="...",nonce="...",signature="..."
  string-to-sign = "METHOD\n{uri_with_query}\n{timestamp_seconds}\n{nonce}\n{body}\n"
  signature      = base64(HMAC-SHA256(secret_key, string_to_sign))

PCB endpoints (per official docs):
  POST /overseas/openapi/pcb/order/detail              — {"batchNum":"W202501..."} → order info
  POST /overseas/openapi/pcb/pageBatchInfoByOrderType  — paginated batch list by date range
  POST /overseas/openapi/pcb/wip/get                   — {"orderUUID":"..."} → WIP progress
  POST /overseas/openapi/pcb/audit/get                 — {"key":"..."} → Gerber pre-review
  GET  /overseas/openapi/pcb/getSteelPriceConfig       — health check (GET, no params)

Gerber / ordering workflow (офіційна документація — локально API_marketplace/JLCAPI, коротко — jlcpcb/JLCPCB_API.md):
  POST /overseas/openapi/pcb/uploadGerber   — multipart: meta={} + file (.zip/.rar) → fileKey; підпис — по meta
  POST /overseas/openapi/pcb/calculate      — ціна, доставка, строки, опції + gerberTop/gerberBottom
  POST /overseas/openapi/pcb/create         — справжнє замовлення (оплата — на сайті JLCPCB)
  POST /overseas/openapi/pcb/getAvailablePlateBrandAndTg      — бренд матеріалу + TG
  POST /overseas/openapi/pcb/getImpedanceTemplateSettingList  — шаблони стекапу
  POST /overseas/openapi/pcb/v2/order/detail  — деталі V2: expressNo (трек-номер), orderAccessId
  POST /overseas/openapi/pcb/pagePcbOrderInfo — замовлення сторінками (expressNo кожного)
  POST /overseas/openapi/pcb/repeatOrder      — повторне замовлення → newBatchNum
  POST /overseas/openapi/pcb/cancelOrder      — скасування партії

Response structure for order/detail:
  data.orderItem[0].pcbItem.orderStatus  ← INTEGER (0-5), not string!
  0=Cancelled, 1=Pending Review, 2=Awaiting Confirmation,
  3=Confirmed, 4=Submitted to factory (In Production), 5=Shipped
"""
import base64
import hashlib
import hmac
import json
import logging
import secrets
import string
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

# ── Status mapping ─────────────────────────────────────────────────────────────

_STATUS_PRIORITY = {
    'ordered':       0,
    'reviewed':      1,
    'in_production': 2,
    'manufactured':  3,
    'shipped':       4,
    'delivered':     5,
    'cancelled':     99,
}

# JLCPCB API orderStatus is an INTEGER (from official docs):
# 0=Cancelled, 1=Pending Review, 2=Awaiting Confirmation,
# 3=Confirmed, 4=Submitted to factory, 5=Shipped
# Note: "delivered" has no API status — use deliveryTime field or manual update
JLC_INT_STATUS_MAP = {
    0: 'cancelled',
    1: 'ordered',        # Pending Review
    2: 'reviewed',       # Awaiting Confirmation
    3: 'reviewed',       # Confirmed
    4: 'in_production',  # Submitted to factory
    5: 'shipped',
}


class JLCAPIError(Exception):
    """Помилка JLCPCB API. code — код JLCPCB (2108, 2603…) або HTTP, якщо відомий; trace — J-Trace-ID відповіді
    (для підтримки JLCPCB)."""

    def __init__(self, message='', code=None, trace=''):
        super().__init__(message)
        self.code = code
        self.trace = trace or ''


def status_can_advance(current: str, new: str) -> bool:
    return _STATUS_PRIORITY.get(new, 0) > _STATUS_PRIORITY.get(current, 0)


def status_moves(current: str, new: str) -> bool:
    """Чи змінювати статус замовлення: уперед — так; було «Скасовано», а позиції ще в роботі — так (виправлення:
    раніше статус брався з першої позиції, і скасований через файл прототип «скасовував» усе замовлення)."""
    if status_can_advance(current, new):
        return True
    return current == 'cancelled' and bool(new) and new != 'cancelled'


def combine_statuses(statuses) -> str:
    """Статус замовлення з кількох позицій: усі скасовані — «cancelled»; інакше — найменш просунутий серед
    нескасованих (замовлення не «відправлене», поки не відправлено все). Порожньо — ''."""
    sts = [s for s in statuses if s]
    if not sts:
        return ''
    live = [s for s in sts if s != 'cancelled']
    if not live:
        return 'cancelled'
    return min(live, key=lambda s: _STATUS_PRIORITY.get(s, 0))


def _live(pcb: dict) -> bool:
    return str(pcb.get('orderStatus')) != '0'          # 0 — скасовано в JLCPCB


def raw_status(raw: dict) -> str:
    """Статус замовлення з усіх позицій відповіді API (orderItem → pcbItem) — combine_statuses."""
    sts = [map_jlc_status(it['pcbItem'].get('orderStatus'))
           for it in (raw.get('orderItem') or []) if (it.get('pcbItem') or {}).get('orderStatus') is not None]
    return combine_statuses(sts) or map_jlc_status(extract_pcb_item(raw).get('orderStatus'))


def revive_cancelled() -> list:
    """Замовлення «Скасовано», у яких є нескасована позиція (статус був з першої позиції) — статус з позицій.
    Без API: позиції вже записані синхронізацією. Повертає [(замовлення, новий статус)]."""
    from jlcpcb.models import JLCOrder
    out = []
    qs = JLCOrder.objects.filter(local_status=JLCOrder.LocalStatus.CANCELLED, lines__isnull=False).distinct()
    for order in qs.prefetch_related('lines'):
        new = combine_statuses([ln.status_key for ln in order.lines.all()])
        if new and new != 'cancelled':
            JLCOrder.objects.filter(pk=order.pk, local_status=JLCOrder.LocalStatus.CANCELLED).update(
                local_status=new)
            order.local_status = new
            logger.info('JLC %s: cancelled → %s (status from all lines)', order.jlc_order_id, new)
            out.append((order, new))
    return out


def map_jlc_status(status_int) -> str:
    """Map API integer orderStatus to local_status. Accepts int or string int."""
    if status_int is None:
        return 'ordered'
    try:
        return JLC_INT_STATUS_MAP.get(int(status_int), 'ordered')
    except (TypeError, ValueError):
        logger.warning('Unexpected JLCPCB orderStatus value: %r', status_int)
        return 'ordered'


def extract_pcb_item(raw: dict) -> dict:
    """
    Navigate nested order/detail response to find pcbItem.
    orderType: 0=batch PCB, 1=prototype/sample PCB, 3=Stencil
    Returns pcbItem dict or {}.
    """
    items = [i for i in (raw.get('orderItem') or []) if isinstance(i, dict)]
    # Prefer a live item (not cancelled in JLCPCB), then prototype (1) before batch (0), skip stencil (3):
    # a prototype cancelled for a file problem must not stand for a running batch of the same order
    for only_live in (True, False):
        for order_type in (1, 0):
            for item in items:
                if item.get('orderType') == order_type:
                    pcb = item.get('pcbItem') or {}
                    if pcb and (_live(pcb) or not only_live):
                        return pcb
    # Final fallback: any pcbItem
    for item in items:
        pcb = item.get('pcbItem')
        if pcb:
            return pcb
    return {}


# ── Gerber image extraction ───────────────────────────────────────────────────

# Known field names that JLCPCB API may use for board preview images in pcbItem
_GERBER_TOP_FIELDS    = ('gerberTop', 'gerberTopUrl', 'topImageUrl', 'topImage', 'pcbTopImageUrl')
_GERBER_BOTTOM_FIELDS = ('gerberBottom', 'gerberBottomUrl', 'bottomImageUrl', 'bottomImage', 'pcbBottomImageUrl')


def _extract_gerber_images(pcb: dict, raw: dict) -> None:
    """
    Try to extract gerber preview image URLs from pcbItem and write into raw.
    Preserves previously-stored Gerber-flow images (won't overwrite if API has none).
    """
    top = next((pcb.get(f) for f in _GERBER_TOP_FIELDS if pcb.get(f)), None)
    bot = next((pcb.get(f) for f in _GERBER_BOTTOM_FIELDS if pcb.get(f)), None)
    # Also check root-level response fields (some endpoints return them at top level)
    if not top:
        top = next((raw.get(f) for f in _GERBER_TOP_FIELDS if raw.get(f)), None)
    if not bot:
        bot = next((raw.get(f) for f in _GERBER_BOTTOM_FIELDS if raw.get(f)), None)
    if top:
        raw['gerber_top'] = top
    if bot:
        raw['gerber_bottom'] = bot


# ── Дані замовлення: V1 + V2, збережене Minerva не губиться ───────────────────

# Ключі raw_data, які додає Minerva (не з відповіді order/detail): оновлення з JLCPCB їх не стирає
KEEP_RAW_KEYS = ('gerber_top', 'gerber_bottom', 'previews', 'previews_try', 'pcb_param', 'pcb_values', 'audit_notes',
                 'order_uuid', '_order_uuid', 'production_steps', 'reorder_of', 'reordered', 'created_in_minerva',
                 'quote', 'dhl_events', 'dhl_status', 'dhl_status_desc', 'dhl_origin', 'dhl_dest',
                 'dhl_updated_at', 'v2', 'v2_at', 'own_gerbers')


def merge_raw(old, new: dict) -> dict:
    """Нова відповідь JLCPCB + те, що Minerva зберегла раніше (картинки Gerber, вибір параметрів, V2…)."""
    out = dict(new or {})
    if isinstance(old, dict):
        for k in KEEP_RAW_KEYS:
            if k in old and out.get(k) in (None, '', [], {}):
                out[k] = old[k]
    return out


def fetch_order_raw(client, batch: str, old_raw=None) -> dict:
    """V1 order/detail (статуси позицій) + V2 (трек-номер expressNo, orderAccessId, параметри й опції,
    gerberFileUrl) разом. V2 недоступний — лишається попередній V2 і причина в v2_error."""
    raw = merge_raw(old_raw, client.get_pcb_order(batch))
    try:
        v2 = client.get_pcb_order_v2(batch)
    except JLCAPIError as e:
        raw['v2_error'] = str(e)[:300]
        return raw
    if isinstance(v2, dict) and v2:
        raw['v2'] = v2
        raw['v2_at'] = timezone.now().isoformat(timespec='seconds')
        raw.pop('v2_error', None)
    return raw


def v2_orders(raw) -> list:
    """Замовлення плат партії з V2: [{orderAccessId, orderCode, gerberName, stencilCounts, orderStatus, …}]."""
    v2 = (raw or {}).get('v2') if isinstance(raw, dict) else None
    items = (v2 or {}).get('pcbOrderInfoDataList') if isinstance(v2, dict) else None
    return [x for x in (items or []) if isinstance(x, dict)]


def access_ids(raw) -> list:
    """orderAccessId кожного замовлення плати партії (для WIP, повторного замовлення, скасування)."""
    return [x['orderAccessId'] for x in v2_orders(raw) if x.get('orderAccessId')]


# ── Product matching ──────────────────────────────────────────────────────────

def find_product_for_jlc_name(jlc_name: str):
    """
    Match JLC order description → Product in catalog.

    JLC Gerber name: AN120202-01H_2L_FR4_0.8x160x77.5mm_
    Product SKU:     AN120202-01H
    Strategy: prefix before first '_' = SKU candidate.

    Returns (Product | None, match_type: str)
    """
    from inventory.models import Product
    from jlcpcb.models import JLCProductMapping

    if not jlc_name:
        return None, 'unmatched'

    # 1. Manual mapping table (always wins)
    mapping = JLCProductMapping.objects.filter(
        Q(jlc_reference__iexact=jlc_name) |
        Q(jlc_reference__iexact=jlc_name.split('_')[0])
    ).select_related('product').first()
    if mapping:
        return mapping.product, 'mapping'

    # 2. Prefix before first underscore
    prefix = jlc_name.split('_')[0].strip()
    if prefix:
        product = Product.objects.filter(sku__iexact=prefix).first()
        if product:
            return product, 'auto_prefix'
        product = Product.objects.filter(sku_short__iexact=prefix).first()
        if product:
            return product, 'auto_prefix'

    # 3. Any active product SKU that is a prefix of the JLC name
    jlc_upper = jlc_name.upper()
    for p in Product.objects.filter(is_active=True).only('pk', 'sku'):
        if p.sku and jlc_upper.startswith(p.sku.upper()):
            return p, 'auto_startswith'

    return None, 'unmatched'


# ── Inventory receipt ─────────────────────────────────────────────────────────

def receive_into_inventory(jlc_order, location_code: str = None, performed_by=None):
    """Застаріле: оприбуткування — jlcpcb/services/purchase.receive (через закупівлю, усі позиції).
    Лишено для старих викликів; повертає [(артикул, к-сть)]."""
    from jlcpcb.services import purchase
    return purchase.receive(jlc_order, user=performed_by)


def _old_receive_into_inventory(jlc_order, location_code: str = None, performed_by=None):
    """(Старе, не використовується.) Create InventoryTransaction(Incoming). Idempotent via external_key."""
    from decimal import Decimal
    from inventory.models import InventoryTransaction, Location
    from jlcpcb.models import JLCConfig

    if not jlc_order.product_id:
        logger.warning('JLCOrder %s: no product linked, skip receipt', jlc_order.jlc_order_id)
        return None

    cfg = JLCConfig.get()
    loc_code = location_code or cfg.default_location or 'MAIN'
    location, _ = Location.objects.get_or_create(code=loc_code, defaults={'name': loc_code})

    ext_key = f'jlc-{jlc_order.jlc_order_id}-recv'
    if InventoryTransaction.objects.filter(external_key=ext_key).exists():
        return None

    qty = jlc_order.quantity - float(jlc_order.received_qty)
    if qty <= 0:
        return None

    tx = InventoryTransaction.objects.create(
        tx_type=InventoryTransaction.TxType.INCOMING,
        product=jlc_order.product,
        location=location,
        qty=Decimal(str(qty)),
        ref_doc=f'JLC-{jlc_order.jlc_order_id}',
        external_key=ext_key,
        performed_by=performed_by,
    )
    jlc_order.received_qty = Decimal(str(jlc_order.quantity))
    jlc_order.save(update_fields=['received_qty', 'updated_at'])
    return tx


def receive_line_into_inventory(line, location_code: str = None, performed_by=None):
    """Застаріле: одна позиція — jlcpcb/services/purchase.receive(order, line=…). Повертає [(артикул, к-сть)]."""
    from jlcpcb.services import purchase
    return purchase.receive(line.order, user=performed_by, line=line)


def _old_receive_line_into_inventory(line, location_code: str = None, performed_by=None):
    """(Старе, не використовується.) Receive a single JLCOrderLine into inventory."""
    from decimal import Decimal
    from inventory.models import InventoryTransaction, Location
    from jlcpcb.models import JLCConfig

    if not line.product_id:
        return None

    cfg = JLCConfig.get()
    loc_code = location_code or cfg.default_location or 'MAIN'
    location, _ = Location.objects.get_or_create(code=loc_code, defaults={'name': loc_code})

    ext_key = f'jlc-{line.order.jlc_order_id}-line-{line.pk}'
    if InventoryTransaction.objects.filter(external_key=ext_key).exists():
        return None

    qty = line.quantity - float(line.received_qty)
    if qty <= 0:
        return None

    tx = InventoryTransaction.objects.create(
        tx_type=InventoryTransaction.TxType.INCOMING,
        product=line.product,
        location=location,
        qty=Decimal(str(qty)),
        ref_doc=f'JLC-{line.order.jlc_order_id}',
        external_key=ext_key,
        performed_by=performed_by,
    )
    line.received_qty = Decimal(str(line.quantity))
    line.save(update_fields=['received_qty'])
    return tx


# ── API Client ────────────────────────────────────────────────────────────────

_NONCE_CHARS = string.ascii_letters + string.digits


class JLCAPIClient:
    """
    JLCPCB Open API client (overseas portal).

    Base URL: https://open.jlcpcb.com
    Auth: JOP scheme — single Authorization header
      Authorization: JOP appid="...",accesskey="...",timestamp="...",nonce="...",signature="..."
      string-to-sign: "METHOD\n{path+query}\n{ts_seconds}\n{nonce}\n{body}\n"
      signature:      base64(HMAC-SHA256(secret_key, string_to_sign))

    Повний перелік адрес, полів і кодів помилок — jlcpcb/JLCPCB_API.md (коротко, своїми словами);
    офіційні PDF — локально API_marketplace/JLCAPI (у git не йдуть).

    Замовлення: партія (batchNum, «W2026…» — номер на сторінці My Orders) з одним або кількома замовленнями
    (orderAccessId — шифр з V2, передається як є). Список партій — pageBatchInfoByOrderType, деталі — order/detail
    (V1) і v2/order/detail (V2: expressNo — трек-номер, orderAccessId, Gerber), хід виробництва — wip/get.
    Нове замовлення: uploadGerber → audit/get → calculate → create (оплата — на сайті JLCPCB, autoPayType не
    надсилається). Повтор — repeatOrder, скасування — cancelOrder.
    """

    BASE_URL = 'https://open.jlcpcb.com'

    # PCB endpoints (per official docs)
    EP_PCB_CONFIG     = '/overseas/openapi/pcb/getSteelPriceConfig'          # GET — health check
    EP_PCB_DETAIL     = '/overseas/openapi/pcb/order/detail'                 # POST {"batchNum":"..."}
    EP_PCB_BATCH_LIST = '/overseas/openapi/pcb/pageBatchInfoByOrderType'     # POST — paginated order list
    EP_PCB_WIP        = '/overseas/openapi/pcb/wip/get'                      # POST {"orderUUID":"..."}
    EP_PCB_AUDIT      = '/overseas/openapi/pcb/audit/get'                    # POST {"key":"..."} Gerber review

    # Gerber / ordering endpoints
    EP_PCB_UPLOAD_GERBER = '/overseas/openapi/pcb/uploadGerber'              # POST multipart → fileKey
    EP_PCB_CALCULATE     = '/overseas/openapi/pcb/calculate'                 # POST JSON → price + gerber images
    EP_PCB_CREATE        = '/overseas/openapi/pcb/create'                    # POST JSON → orderId/batchNum
    EP_PCB_PLATE_BRANDS  = '/overseas/openapi/pcb/getAvailablePlateBrandAndTg'        # POST → бренд + TG
    EP_PCB_IMPEDANCE     = '/overseas/openapi/pcb/getImpedanceTemplateSettingList'    # POST → шаблони стекапу

    # Документація 2026 (API_marketplace/JLCAPI): V2 деталі (трек-номер expressNo, orderAccessId), повтор, скасування
    EP_PCB_DETAIL_V2  = '/overseas/openapi/pcb/v2/order/detail'      # POST {"batchNum"} → expressNo, pcbOrderInfoDataList
    EP_PCB_ORDER_PAGE = '/overseas/openapi/pcb/pagePcbOrderInfo'     # POST сторінками → expressNo кожного замовлення
    EP_PCB_REPEAT     = '/overseas/openapi/pcb/repeatOrder'          # POST → newBatchNum
    EP_PCB_CANCEL     = '/overseas/openapi/pcb/cancelOrder'          # POST → true

    # Always-authorized endpoint (JPay balance) — used to verify credentials
    EP_JPAY_BALANCE = '/overseas/openapi/jpay/customerJpayAccount/getAccountDetail'  # GET

    def __init__(self, app_id: str, access_key: str, secret_key: str):
        self.app_id     = app_id
        self.access_key = access_key
        self.secret_key = secret_key

    # ── Auth ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _nonce() -> str:
        return ''.join(secrets.choice(_NONCE_CHARS) for _ in range(32))

    def _sign(self, method: str, path: str, query: str,
              body_str: str, timestamp: int, nonce: str) -> str:
        canonical = f'{path}?{query}' if query else path
        sts = f'{method.upper()}\n{canonical}\n{timestamp}\n{nonce}\n{body_str}\n'
        digest = hmac.new(
            self.secret_key.encode('utf-8'),
            sts.encode('utf-8'),
            hashlib.sha256,
        ).digest()
        return base64.b64encode(digest).decode('ascii')

    def _authorization(self, method: str, path: str,
                       query: str = '', body_str: str = '') -> str:
        ts    = int(time.time())
        nonce = self._nonce()
        sig   = self._sign(method, path, query, body_str, ts, nonce)
        return (
            f'JOP appid="{self.app_id}",'
            f'accesskey="{self.access_key}",'
            f'timestamp="{ts}",'
            f'nonce="{nonce}",'
            f'signature="{sig}"'
        )

    # ── HTTP ──────────────────────────────────────────────────────────────────

    def _request(self, method: str, path: str,
                 params: Optional[dict] = None,
                 body: Optional[dict] = None,
                 timeout: int = 15) -> dict:
        query    = ''
        url      = self.BASE_URL + path
        if params:
            query = urllib.parse.urlencode(params)
            url   = f'{url}?{query}'

        body_str = json.dumps(body, ensure_ascii=False) if body else ''
        data     = body_str.encode('utf-8') if body_str else None

        headers = {
            'Authorization': self._authorization(method, path, query, body_str),
            'Content-Type':  'application/json',
            'Accept':        'application/json',
        }
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        return self._send(req, timeout, 'Request failed')

    @staticmethod
    def _send(req, timeout: int, what: str):
        """Надіслати підготовлений запит і розібрати відповідь JLCPCB {code, message, data}."""
        trace = ''
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                trace = resp.headers.get('J-Trace-ID', '') if resp.headers else ''
                raw = resp.read().decode('utf-8')
        except urllib.error.HTTPError as e:
            body_err = e.read().decode('utf-8', errors='replace')
            trace = e.headers.get('J-Trace-ID', '') if e.headers else ''
            raise JLCAPIError(f'HTTP {e.code} {e.reason} — {body_err[:400]}', code=e.code, trace=trace) from e
        except urllib.error.URLError as e:
            raise JLCAPIError(f'Connection error: {e.reason}') from e
        except Exception as e:
            raise JLCAPIError(f'{what}: {e}') from e

        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            raise JLCAPIError(f'Invalid JSON response: {raw[:200]}', trace=trace)

        if isinstance(result, dict):
            code = result.get('code', 0)
            if code not in (0, 200, '0', '200'):
                msg = result.get('message') or result.get('msg') or str(result)
                try:
                    num = int(code)
                except (TypeError, ValueError):
                    num = code
                raise JLCAPIError(f'API error {code}: {msg}', code=num, trace=trace)
            return result.get('data', result)

        return result

    # Підпис не прийнято (1001 «Invalid token», 401) — лише тоді пробуємо старий спосіб завантаження
    _AUTH_CODES = (401, 1001, '401', '1001')

    def _upload_multipart(self, path: str, file_data: bytes,
                          file_name: str, timeout: int = 120, meta: str = '{}') -> dict:
        """
        POST multipart/form-data: поле `meta` (JSON) + файл `file`.
        За документацією JLCPCB («API Request Signature»): для завантаження файлу тілом підпису є meta JSON;
        офіційний SDK шле meta={} і файл. Якщо JLCPCB не прийняв підпис — один повтор старим способом
        (порожнє тіло підпису + поле fileName), яким Minerva завантажувала раніше.
        """
        try:
            return self._post_multipart(path, file_data, file_name, timeout, meta=meta)
        except JLCAPIError as e:
            if e.code not in self._AUTH_CODES:
                raise
            logger.warning('JLC upload %s: signature with meta refused (%s) — retry the old way', path, e)
            return self._post_multipart(path, file_data, file_name, timeout, meta=None)

    def _post_multipart(self, path, file_data, file_name, timeout, meta=None):
        boundary = 'JLCGerber' + secrets.token_hex(16)
        safe_name = (file_name or 'gerber.zip').replace('"', '').replace('\r', '').replace('\n', '')
        parts = []
        if meta is not None:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="meta"\r\n\r\n{meta}\r\n')
        else:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="fileName"\r\n\r\n{safe_name}\r\n')
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n')
        body_bytes = ''.join(parts).encode('utf-8') + file_data + f'\r\n--{boundary}--\r\n'.encode('utf-8')
        headers = {
            'Authorization': self._authorization('POST', path, '', meta if meta is not None else ''),
            'Content-Type':  f'multipart/form-data; boundary={boundary}',
            'Accept':        'application/json',
        }
        req = urllib.request.Request(self.BASE_URL + path, data=body_bytes, headers=headers, method='POST')
        return self._send(req, timeout, 'Upload failed')

    # ── Public methods ────────────────────────────────────────────────────────

    def test_connection(self) -> dict:
        """
        Test credentials using two probes:
        1. JPay balance endpoint — always authorized, verifies auth/credentials
        2. PCB config endpoint — verifies PCB API is authorized
        Returns {'ok': bool, 'message': str}
        """
        if not self.app_id:
            return {'ok': False, 'message': 'App ID не заповнено.'}
        if not self.access_key:
            return {'ok': False, 'message': 'Access Key не заповнено.'}
        if not self.secret_key:
            return {
                'ok': False,
                'message': (
                    '⚠️ Secret Key / Tokenization Key не заповнено.\n'
                    'Знайдіть його на Developer Portal → App Setting → Tokenization Key.\n'
                    'Натисни "Generate" якщо він ще не згенерований.'
                ),
            }

        lines = []

        # Probe 1: JPay balance — verifies credentials regardless of PCB auth
        try:
            raw = self._request('GET', self.EP_JPAY_BALANCE, timeout=12)
            jpay_status = raw.get('jpayAccountStatus', -1)
            balance     = raw.get('accountBalance')
            frozen      = raw.get('freezeAmount')
            customer    = raw.get('customerCode', '')
            if jpay_status == 1:
                balance_str = f'{balance:.2f} USD' if balance is not None else '0.00 USD'
                frozen_str  = f'{frozen:.2f}' if frozen else '0.00'
                lines.append(
                    f'✅ Авторизація працює — JPay активовано\n'
                    f'   Клієнт: {customer} | Баланс: {balance_str} | Заморожено: {frozen_str}'
                )
            else:
                lines.append(
                    f'✅ Авторизація працює — JPay не активовано\n'
                    f'   Клієнт: {customer} | Щоб побачити баланс: активуй JPay рахунок на сайті JLCPCB'
                )
            auth_ok = True
        except JLCAPIError as e:
            err = str(e)
            if '401' in err or '403' in err or 'Unauthorized' in err or 'sign' in err.lower():
                lines.append(f'❌ Помилка авторизації: {err[:200]}')
                lines.append('   → Перевір App ID, Access Key та Tokenization Key.')
                return {'ok': False, 'message': '\n'.join(lines)}
            lines.append(f'⚠️ JPay endpoint: {err[:150]}')
            auth_ok = False

        # Probe 2: PCB config — verifies PCB API is authorized
        try:
            self._request('GET', self.EP_PCB_CONFIG, timeout=12)
            lines.append('✅ PCB API авторизовано — синхронізація доступна!')
            return {'ok': True, 'message': '\n'.join(lines)}
        except JLCAPIError as e:
            err = str(e)
            if '403' in err:
                # 403 = credentials OK, but PCB API not yet approved (still Reviewing)
                lines.append('⏳ PCB API ще на розгляді (403 — недостатньо прав).')
                lines.append('   Зайди на Developer Portal → Permission Setting →')
                lines.append('   зачекай поки статус PCB зміниться з "Reviewing" на "Active".')
                lines.append('')
                lines.append('Ключі правильні. Як тільки JLCPCB схвалить — все запрацює.')
                return {'ok': True, 'message': '\n'.join(lines)}
            elif '404' in err:
                lines.append('⚠️ PCB API — endpoint не знайдено (404).')
                lines.append('   Зайди на Developer Portal → Requestable APIs →')
                lines.append('   подай заявки на PCB APIs → зачекай підтвердження.')
                if auth_ok:
                    lines.append('Ключі правильні — щойно PCB API схвалять, все запрацює.')
                return {'ok': False, 'message': '\n'.join(lines)}
            elif '401' in err:
                lines.append(f'❌ Помилка авторизації PCB (401): {err[:150]}')
                lines.append('   Перевір App ID, Access Key та Tokenization Key.')
                return {'ok': False, 'message': '\n'.join(lines)}
            else:
                lines.append(f'⚠️ PCB API: {err[:150]}')
                return {'ok': auth_ok, 'message': '\n'.join(lines)}

    def get_pcb_order(self, batch_number: str) -> dict:
        """
        Get PCB order detail by batch number.
        Batch number format: W2025040800001 (visible in JLCPCB Order History).
        Returns the raw data dict (contains orderItem list with pcbItem nested inside).
        Use extract_pcb_item(raw) to get the PCB-specific fields.
        """
        return self._request('POST', self.EP_PCB_DETAIL,
                              body={'batchNum': batch_number})

    def get_pcb_batch_list(self, date_from: str, date_to: str,
                           page: int = 1, page_size: int = 50,
                           order_type: str = 'order_pcb') -> dict:
        """
        Paginated list of PCB batch numbers in a date range.
        date_from / date_to: 'yyyy-MM-dd HH:mm:ss'
        order_type: 'order_pcb' (PCB orders) or 'order_steel' (stencil orders) — per API docs.
        Returns raw data dict with 'list', 'total', 'pages'.
        """
        return self._request('POST', self.EP_PCB_BATCH_LIST, body={
            'pageNum':         page,
            'pageSize':        min(page_size, 50),
            'orderType':       order_type,
            'createTimeStart': date_from,
            'createTimeEnd':   date_to,
        })

    def get_all_pcb_batch_numbers(self, date_from: str, date_to: str) -> list:
        """
        Fetch all batch numbers (PCB + stencil) in the given date range.
        Returns list of (batchNum, orderId_or_None) tuples so callers can
        capture orderId for WIP queries without a separate API call.
        Paginates using the 'pages' field from the API response.
        """
        seen  = set()
        items_out = []

        for otype in ('order_pcb', 'order_steel'):
            page = 1
            while True:
                try:
                    result = self.get_pcb_batch_list(date_from, date_to,
                                                     page=page, order_type=otype)
                except JLCAPIError as e:
                    logger.warning('pageBatchInfoByOrderType orderType=%s page=%s: %s',
                                   otype, page, e)
                    break
                if not isinstance(result, dict):
                    logger.warning('pageBatchInfoByOrderType unexpected result type=%s',
                                   type(result).__name__)
                    break
                items       = result.get('list') or []
                total_pages = result.get('pages') or 1
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    n = item.get('batchNum')
                    if n and n not in seen:
                        seen.add(n)
                        # orderId (UUID) may be present in list items — capture for WIP
                        oid = item.get('orderId') or item.get('orderUUID') or None
                        items_out.append((n, oid))
                if not items or page >= total_pages:
                    break
                page += 1

        return items_out

    def get_pcb_wip(self, order_uuid: str) -> tuple:
        """
        Get PCB production progress (WIP stages) by orderUUID.
        Returns (stages_list, raw_data) where raw_data is the full API 'data' field.
        stages_list may be empty if API returned null/empty/unknown structure.
        """
        import logging as _log
        _logger = _log.getLogger(__name__)
        raw_data = self._request('POST', self.EP_PCB_WIP,
                                 body={'orderUUID': order_uuid})
        _logger.info('WIP raw_data type=%s value=%s', type(raw_data).__name__,
                     str(raw_data)[:500])

        stages = []
        if isinstance(raw_data, list):
            stages = raw_data
        elif isinstance(raw_data, dict):
            # Try common wrapper field names
            for key in ('processList', 'wipList', 'list', 'stages',
                        'wip', 'data', 'items', 'records'):
                v = raw_data.get(key)
                if isinstance(v, list):
                    stages = v
                    break

        return stages, raw_data

    def download_file(self, relative_url: str, timeout: int = 60) -> tuple:
        """
        Download a file from JLCPCB API using authenticated GET.
        relative_url: e.g. '/file/download?uuid=abc&businessType=example'
        Returns (bytes_content, content_type, suggested_filename).
        """
        parsed   = urllib.parse.urlparse(relative_url)
        path     = parsed.path          # e.g. '/file/download'
        query    = parsed.query         # e.g. 'uuid=abc&businessType=example'
        full_url = self.BASE_URL + path + (f'?{query}' if query else '')

        # Content-Type обов'язковий для КОЖНОГО запиту JLCPCB, і для GET без тіла: без нього 400
        # «The request content-type cannot be empty» (так падало «🖼 Картинки плат» і 🔁 повторне замовлення).
        headers = {
            'Authorization': self._authorization('GET', path, query, ''),
            'Content-Type':  'application/json',
            'Accept':        '*/*',
        }
        req = urllib.request.Request(full_url, headers=headers, method='GET')
        trace = ''
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content      = resp.read()
                content_type = resp.headers.get('Content-Type', 'application/octet-stream')
                disp         = resp.headers.get('Content-Disposition', '')
                trace        = resp.headers.get('J-Trace-ID', '')
        except urllib.error.HTTPError as e:
            body_err = e.read().decode('utf-8', errors='replace')
            trace = e.headers.get('J-Trace-ID', '') if e.headers else ''
            raise JLCAPIError(f'HTTP {e.code} — {body_err[:300]}', code=e.code, trace=trace) from e
        except urllib.error.URLError as e:
            raise JLCAPIError(f'Connection error: {e.reason}') from e
        except Exception as e:  # noqa: BLE001 — тайм-аут під час читання, обрив з'єднання
            raise JLCAPIError(f'Download failed: {e}') from e

        # Відмова JLCPCB з кодом 200 — JSON {code, success, message} замість файлу: це помилка, не Gerber
        if 'json' in (content_type or '').lower() or content[:1] == b'{':
            try:
                result = json.loads(content.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                result = None
            if isinstance(result, dict) and ('code' in result or 'success' in result):
                code = result.get('code', 200)
                if result.get('success') is False or code not in (0, 200, '0', '200'):
                    msg = result.get('message') or result.get('msg') or str(result)[:200]
                    try:
                        code = int(code)
                    except (TypeError, ValueError):
                        pass
                    raise JLCAPIError(f'API error {code}: {msg}', code=code, trace=trace)

        # Extract filename from Content-Disposition or fallback to uuid
        filename = ''
        if 'filename=' in disp:
            filename = disp.split('filename=')[-1].strip().strip('"\'')
        if not filename:
            params = urllib.parse.parse_qs(query)
            uid = params.get('uuid', ['file'])[0][:16]
            ext = '.zip' if 'zip' in content_type else '.bin'
            filename = f'jlcpcb_{uid}{ext}'

        return content, content_type, filename

    def get_order_files(self, batch_num: str) -> list:
        """
        Fetch fresh order detail and extract all downloadable file URLs.
        Returns list of dicts: [{name, url, field}] sorted by priority.
        Pre-signed URLs from JLCPCB expire in ~1-4h after the API call.
        """
        # Human-readable labels for known pcbItem / orderItem URL fields
        _LABELS = {
            'orderFileUrl':      'Gerber ZIP',
            'bomFileUrl':        'BOM файл',
            'cplFileUrl':        'CPL / Pick & Place',
            'smtFileUrl':        'SMT файл',
            'sldFileUrl':        'SLD файл',
            'gerberFileUrl':     'Gerber ZIP',
            'pcbFileUrl':        'PCB файл',
            'productionFileUrl': 'Виробничий файл',
            'assemblyFileUrl':   'Складальний файл',
            'configFileUrl':     'Конфігурація',
            'reportFileUrl':     'Звіт',
            'testFileUrl':       'Тест-файл',
        }
        raw = self.get_pcb_order(batch_num)
        seen_urls: set = set()
        files: list = []

        def _add(field: str, url, source_label: str = '') -> None:
            if not isinstance(url, str) or not url:
                return
            # Accept both absolute (https://...) and relative (/file/download?...)
            is_relative = url.startswith('/')
            if not url.startswith('http') and not is_relative:
                return
            if url in seen_urls:
                return
            seen_urls.add(url)
            label = _LABELS.get(field) or field
            if source_label:
                label = f'{label} ({source_label})'
            files.append({'name': label, 'url': url, 'field': field,
                          'needs_proxy': is_relative})

        # Scan orderItem → pcbItem and top-level fields
        for item in (raw.get('orderItem') or []):
            order_type = item.get('orderType', '')
            src = f'тип {order_type}' if order_type != '' else ''
            pcb = item.get('pcbItem') or {}
            # Scan all *Url fields in pcbItem
            for k, v in pcb.items():
                if k.endswith(('Url', 'URL', 'url')) and isinstance(v, str) and v.startswith('http'):
                    _add(k, v, src)
            # Also scan top-level item fields
            for k, v in item.items():
                if k.endswith(('Url', 'URL', 'url')) and isinstance(v, str) and v.startswith('http'):
                    _add(k, v, src)

        # Scan root-level of raw response too
        for k, v in raw.items():
            if k.endswith(('Url', 'URL', 'url')) and isinstance(v, str) and v.startswith('http'):
                _add(k, v)

        return files

    # ── Gerber / ordering workflow ────────────────────────────────────────────

    def upload_gerber(self, file_path: str, file_name: Optional[str] = None) -> str:
        """
        Upload a Gerber .zip or .rar file.
        Returns fileKey string (links upload → quotation → order).

        Error codes:
          2001 — file verification error (invalid Gerber content)
          2002 — file size exceeds limit
        """
        import os
        if not file_name:
            file_name = os.path.basename(file_path)
        with open(file_path, 'rb') as fh:
            file_data = fh.read()
        return self.upload_gerber_bytes(file_data, file_name)

    def upload_gerber_bytes(self, file_data: bytes, file_name: str) -> str:
        """Те саме, що upload_gerber, з байтів (Gerber, забраний з замовлення JLCPCB, перевірка зв'язку)."""
        result = self._upload_multipart(self.EP_PCB_UPLOAD_GERBER, file_data, file_name or 'gerber.zip')
        if isinstance(result, str) and result:
            return result
        # data may be the fileKey string directly or a dict with a key field
        if isinstance(result, dict):
            key = result.get('fileKey') or result.get('key') or result.get('data')
            if key:
                return key
        raise JLCAPIError(f'uploadGerber: unexpected response shape: {result!r}')

    def get_pcb_audit(self, file_key: str, language: int = 0) -> dict:
        """
        Перевірка Gerber (audit/get): stencilLayer, setWidth / setLength, minLineWidth, smallestHole,
        technologyDiscernRecordResult {red, blue, green, yellow}, gerberTop / gerberBottom (картинки), url.
        language: 0 English. Поки JLCPCB ще перевіряє — помилка 2501.
        """
        return self._request('POST', self.EP_PCB_AUDIT, body={'key': file_key, 'language': language})

    def calculate_quote(self, file_key: str, pcb_param: dict,
                        achieve_date: int = 120,
                        country: str = 'DE',
                        post_code: str = '',
                        shipping_method: Optional[str] = None,
                        order_type: int = 1,
                        city: str = '',
                        customer_type: str = '') -> dict:
        """
        Get price quotation for a Gerber upload.

        pcb_param fields (PcbOrderCraftData):
          layer, width, length, qty, thickness,
          pcbColor (0=green,1=red,2=yellow,3=blue,4=white,5=black,6=purple),
          surfaceFinish (0=HASL lead,1=HASL leadfree,2=ENIG),
          copperWeight, goldFinger, panelFlag, flyingProbeTest,
          impedanceFlag, plateType, viaCovering, ...

        achieve_date: build time in hours (e.g. 24, 48, 120)
        country: ISO-2 ship-to country (affects freight options)

        Returns dict with (розбір — jlcpcb/services/calc.py):
          priceWithoutFreight, orderTotalWeight,
          pcbCostInfo: {totalFee, projectFee, spellFee, testsFee, ...},
          shipList:    [{options (код доставки для create), showOptions, cost, day, tariffMoney}, ...],
          achieveDateList: [{achieveName, achieveDate (год), achieveChecked, achievePrice}, ...],
          serviceConfigInfoList: [{serviceConfigCode, serviceConfigShow, configOptionInfoList}],
          gerberTop / gerberBottom: картинки плати (посилання JLCPCB)
        """
        body: dict = {
            'orderType':   order_type,
            'fileKey':     file_key,
            'achieveDate': achieve_date,
            'country':     country,
            'pcbParam':    pcb_param,
        }
        if post_code:
            body['postCode'] = post_code
        if city:
            body['city'] = city
        if customer_type in ('person', 'company'):
            body['customerOrderType'] = customer_type
        if shipping_method:
            body['shippingMethod'] = shipping_method
        return self._request('POST', self.EP_PCB_CALCULATE, body=body, timeout=30)

    def create_pcb_order(self, file_key: str, pcb_param: dict,
                         shipping_address: dict, shipping_method: str,
                         achieve_date: Optional[int] = None,
                         order_type: int = 1,
                         tax_vat_number: str = '',
                         batch_num: Optional[str] = None,
                         billing_address: Optional[dict] = None) -> dict:
        """
        Place a PCB order.
        WARNING: This charges the JLCPCB account and creates a real production order.

        shipping_address (OrderAddressData):
          firstName, lastName, companyName, streetAddress, addressLine2,
          city, country, province, postalCode, cellOrMobileNumber

        Returns: {orderId, orderType, orderDate, batchNum}

        Error codes:
          2500 — fileKey not found (re-upload required)
          2501 — no audit result yet (call get_pcb_audit first)
          2000–5006 — various validation / payment errors
        """
        body: dict = {
            'orderType':          order_type,
            'fileKey':            file_key,
            'pcbParam':           pcb_param,
            'shippingAddress':    shipping_address,
            'shippingMethod':     shipping_method,
            'billingAddressFlag': 1 if billing_address else 0,   # 0 — рахунок на адресу доставки
            'taxOrVATNumber':     tax_vat_number or '',
        }
        if billing_address:
            body['billingAddress'] = billing_address
        if achieve_date is not None:
            body['achieveDate'] = achieve_date
        if batch_num is not None:
            body['batchNum'] = batch_num
        # autoPayType навмисно не надсилається: оплата — людина на сайті JLCPCB
        return self._request('POST', self.EP_PCB_CREATE, body=body, timeout=30)

    @staticmethod
    def _as_list(result) -> list:
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            return result.get('list') or result.get('data') or []
        return []

    def get_plate_brands(self, layer: int = 2, thickness: float = 1.6, copper: float = 1,
                         inner_copper: Optional[float] = None, plate_type: int = 1,
                         castellated: bool = False, finish: str = 'LeadFree HASL-RoHS',
                         order_type: int = 1) -> list:
        """Бренд матеріалу + TG, доступні для цих параметрів (POST getAvailablePlateBrandAndTg).
        order_type: 1 — прототип, 0 — серія. finish — adornPut: 'HASL(with lead)', 'LeadFree HASL-RoHS',
        'ENIG-RoHS', 'osp'. → [{orderPlateBrand, orderPlateBrandModel, tagValue}]."""
        body = {'stencilLayer': int(layer), 'orderType': int(order_type), 'stencilPly': thickness,
                'cuprumThickness': copper, 'plateType': int(plate_type), 'halfHoleFlag': bool(castellated),
                'adornPut': finish}
        if layer and int(layer) > 2:
            body['insideCuprumThickness'] = inner_copper or 0.5
        return self._as_list(self._request('POST', self.EP_PCB_PLATE_BRANDS, body=body))

    def get_impedance_templates(self, layer: int = 4, thickness: float = 1.6, copper: float = 1,
                                inner_copper: float = 0.5, plate_type: int = 1,
                                delamination: Optional[bool] = None) -> list:
        """Шаблони стекапу (POST getImpedanceTemplateSettingList) для шарів / товщини / міді / матеріалу.
        → [{templateName, impedanceTemplateCode, stencilLayer, stencilPly, expeditedFlag, enableFlag,
            iaminationList [{iaminationType 1 мідь / 2 препрег / 3 ядро, content}]}]."""
        body = {'stencilLayer': int(layer), 'stencilPly': thickness, 'cuprumThickness': copper,
                'insideCuprumThickness': inner_copper, 'plateType': int(plate_type)}
        if delamination is not None:
            body['delamination'] = bool(delamination)
        return self._as_list(self._request('POST', self.EP_PCB_IMPEDANCE, body=body))

    def get_pcb_order_v2(self, batch_number: str) -> dict:
        """Деталі партії V2: expressNo (трек-номер), batchChargeWeight, shippingMethod, orderAddress,
        pcbOrderInfoDataList [{orderAccessId, orderCode, gerberName, stencilCounts, orderStatus, adornColor,
        adornPut, serviceConfigVos, pcbOrderFeeInfo…}], steelOrderAggInfoList."""
        return self._request('POST', self.EP_PCB_DETAIL_V2, body={'batchNum': batch_number})

    def get_pcb_order_page(self, batch_num: str = '', order_access_id: str = '',
                           date_from: str = '', date_to: str = '', page: int = 1, page_size: int = 50) -> dict:
        """Замовлення PCB сторінками (pagePcbOrderInfo): у кожного expressNo, chargeWeight, orderAccessId.
        Без batchNum і orderAccessId потрібні date_from / date_to ('yyyy-MM-dd HH:mm:ss')."""
        body = {'pageNum': page, 'pageSize': min(int(page_size), 50)}
        if batch_num:
            body['batchNum'] = batch_num
        if order_access_id:
            body['orderAccessId'] = order_access_id
        if date_from:
            body['createTimeStart'] = date_from
        if date_to:
            body['createTimeEnd'] = date_to
        return self._request('POST', self.EP_PCB_ORDER_PAGE, body=body)

    def repeat_order(self, batch_num: str, items: list, shipping_address: dict, shipping_method: str,
                     tax_vat_number: str = '', billing_address: Optional[dict] = None) -> dict:
        """Повторне замовлення (repeatOrder): items [{orderType 'PCB', orderAccessId, pcbStencilCount}] — до 10;
        orderAccessId — як віддав V2 (шифр, передається без змін). → {newBatchNum, successCount, failCount,
        resultList [{originalOrderAccessId, status, successFlag, errorMessage}]}."""
        body = {
            'batchNum': batch_num,
            'repeatOrderList': items[:10],
            'shippingAddress': shipping_address,
            'billingAddressFlag': 1 if billing_address else 0,
            'shippingMethod': shipping_method,
        }
        if billing_address:
            body['billingAddress'] = billing_address
        if tax_vat_number:
            body['taxOrVATNumber'] = tax_vat_number[:32]
        return self._request('POST', self.EP_PCB_REPEAT, body=body, timeout=30)

    def cancel_order(self, batch_num: str, access_ids: list) -> bool:
        """Скасувати замовлення партії (cancelOrder): або всі, або нічого; лише «на перевірці», «чекає оплати»,
        «оплачено»."""
        res = self._request('POST', self.EP_PCB_CANCEL, body={
            'batchNum': batch_num, 'orders': [{'orderAccessId': a} for a in access_ids]})
        return res is True or res == 'true'

    def refresh_order(self, jlc_order) -> dict:
        """
        Fetch latest data for a JLCOrder. Returns raw data dict.
        Caller should use extract_pcb_item(raw) to get orderStatus (int) etc.
        """
        batch = jlc_order.jlc_order_number or jlc_order.jlc_order_id
        if not batch:
            raise JLCAPIError('Batch number (jlc_order_number) not set on this order.')
        return fetch_order_raw(self, batch, jlc_order.raw_data)

    @classmethod
    def from_config(cls) -> 'JLCAPIClient':
        """Instantiate from saved JLCConfig."""
        from jlcpcb.models import JLCConfig
        cfg = JLCConfig.get()
        return cls(
            app_id=cfg.app_id,
            access_key=cfg.access_key,
            secret_key=cfg.secret_key,
        )


# ── urllib.parse needed for URL quoting ──────────────────────────────────────
import urllib.parse  # noqa: E402 (imported here to keep at top of section)
