"""
python manage.py sync_jlc_orders [--force] [--match-only] [--batch-num W202501...]
                                  [--days N] [--skip-dhl]

Syncs JLCPCB PCB order statuses via the Open API, then checks DHL
tracking for shipped orders to detect real delivery.

Discovery:  POST /overseas/openapi/pcb/pageBatchInfoByOrderType
Status:     POST /overseas/openapi/pcb/order/detail
            Reads data.orderItem[0].pcbItem.orderStatus (integer 0-5).
DHL phase:  GET  api-eu.dhl.com/track/shipments
            For shipped JLC orders with tracking_number → detect 'delivered'.
"""
from django.core.management.base import BaseCommand
from django.utils import timezone


def _sync_order_lines(order, raw, find_product_for_jlc_name, map_jlc_status):
    """Create or update JLCOrderLine for every pcbItem in raw orderItem list."""
    from datetime import datetime
    from jlcpcb.models import JLCOrderLine

    for item in raw.get('orderItem', []):
        pcb = item.get('pcbItem') or {}
        fname = pcb.get('fileName', '')
        if not fname:
            continue

        st_key = map_jlc_status(pcb.get('orderStatus'))

        line_order_date = None
        raw_od = pcb.get('orderDate')
        if raw_od:
            try:
                line_order_date = datetime.strptime(raw_od[:10], '%Y-%m-%d').date()
            except (ValueError, TypeError):
                pass

        line_expected_date = None
        raw_dt = pcb.get('deliveryTime')
        if raw_dt:
            try:
                line_expected_date = datetime.strptime(raw_dt[:10], '%Y-%m-%d').date()
            except (ValueError, TypeError):
                pass

        line, created = JLCOrderLine.objects.get_or_create(
            order=order,
            file_name=fname,
            defaults={
                'produce_code':  pcb.get('produceCode', ''),
                'quantity':      pcb.get('count', 1) or 1,
                'price':         pcb.get('price'),
                'status_key':    st_key,
                'order_date':    line_order_date,
                'expected_date': line_expected_date,
            },
        )
        if not created:
            line.status_key    = st_key
            line.quantity      = pcb.get('count', 1) or 1
            line.price         = pcb.get('price')
            if line_expected_date:
                line.expected_date = line_expected_date
            line.save(update_fields=['status_key', 'quantity', 'price', 'expected_date'])

        # Auto-match product if not yet bound
        if created and not line.product_id and fname:
            product, _ = find_product_for_jlc_name(fname)
            if product:
                line.product = product
                line.save(update_fields=['product'])


class Command(BaseCommand):
    help = 'Sync JLCPCB order statuses, auto-match products, and check DHL delivery'

    def add_arguments(self, parser):
        parser.add_argument('--force', action='store_true',
                            help='Run even if sync interval has not elapsed')
        parser.add_argument('--match-only', action='store_true',
                            help='Only run product matching, skip API sync')
        parser.add_argument('--batch-num', type=str,
                            help='Sync a single order by JLCPCB batch number (e.g. W2025040800001)')
        parser.add_argument('--days', type=int, default=None,
                            help='How many days back to look for new orders (default: from JLCConfig.sync_days_back)')
        parser.add_argument('--skip-dhl', action='store_true',
                            help='Skip DHL tracking check phase')

    def handle(self, *args, **options):
        from datetime import timedelta, datetime
        from jlcpcb.models import JLCConfig, JLCOrder, JLCOrderLine
        from jlcpcb.services.api import (
            JLCAPIClient, JLCAPIError,
            find_product_for_jlc_name, map_jlc_status, raw_status, revive_cancelled, status_moves,
            receive_into_inventory, receive_line_into_inventory,
            extract_pcb_item, _extract_gerber_images, fetch_order_raw,
        )
        from jlcpcb.notifications import notify_jlc_status_change
        from jlcpcb.services import purchase, tracking

        cfg = JLCConfig.get()

        # ── Phase 0: Auto-match unmatched orders ──────────────────────────────
        unmatched = JLCOrder.objects.filter(mapping_status=JLCOrder.MappingStatus.UNMATCHED)
        matched_count = 0
        for order in unmatched:
            product, match_type = find_product_for_jlc_name(order.description or order.jlc_order_id)
            if product:
                order.product          = product
                order.mapping_status   = JLCOrder.MappingStatus.MATCHED
                order.auto_matched_sku = product.sku
                order.save(update_fields=['product', 'mapping_status', 'auto_matched_sku', 'updated_at'])
                matched_count += 1
                self.stdout.write(f'  Matched {order.jlc_order_id} → {product.sku} ({match_type})')

        if matched_count:
            self.stdout.write(self.style.SUCCESS(f'Auto-matched {matched_count} orders'))

        # «Скасовано», а позиції ще в роботі (статус колись брався з першої позиції) — статус з позицій;
        # тоді ж замовлення знову оновлюється з API і отримує закупівлю
        for order, new in revive_cancelled():
            self.stdout.write(self.style.SUCCESS(f'  {order.jlc_order_id}: cancelled → {new} (from its lines)'))

        if options['match_only']:
            self._check_dhl(cfg, options)
            return

        # ── Check if JLCPCB API sync should run ───────────────────────────────
        if not cfg.sync_enabled and not options['force']:
            self.stdout.write('Sync disabled in JLCConfig. Use --force to override.')
            self._check_dhl(cfg, options)
            return

        if not cfg.access_key:
            self.stdout.write(self.style.WARNING(
                'JLCPCB Access Key not configured. Enter credentials in JLCConfig admin.'
            ))
            self._check_dhl(cfg, options)
            return

        if not options['force'] and cfg.last_synced_at:
            elapsed_hours = (timezone.now() - cfg.last_synced_at).total_seconds() / 3600
            if elapsed_hours < cfg.sync_interval_hours:
                self.stdout.write(
                    f'JLCPCB sync interval not elapsed '
                    f'({elapsed_hours:.1f}h / {cfg.sync_interval_hours}h). '
                    'Use --force to skip.'
                )
                self._check_dhl(cfg, options)
                return

        client = JLCAPIClient.from_config()

        # ── Determine which batch numbers to sync ─────────────────────────────
        order_id_map: dict = {}   # batchNum → orderId (populated from batch list when available)
        if options['batch_num']:
            batch_nums_to_sync = [options['batch_num']]
            self.stdout.write(f'Syncing single batch: {options["batch_num"]}')
        else:
            days    = options['days'] or cfg.sync_days_back or 30
            fmt     = '%Y-%m-%d %H:%M:%S'
            date_to = timezone.now()

            # Discovery window: from last_synced_at (incremental) or full days (first/manual)
            if options['days'] or not cfg.last_synced_at:
                # Explicit --days or first-ever sync → full window
                date_from   = date_to - timedelta(days=days)
                window_desc = f'last {days} days'
            else:
                # Incremental: look back only to previous sync (+ 1h overlap)
                date_from   = cfg.last_synced_at - timedelta(hours=1)
                window_desc = f'since last sync ({date_from.strftime("%d.%m %H:%M")})'

            self.stdout.write(
                f'Fetching PCB batch list {window_desc} '
                f'({date_from.strftime(fmt)} → {date_to.strftime(fmt)})...'
            )
            try:
                # Returns list of (batchNum, orderId_or_None) tuples
                batch_pairs = client.get_all_pcb_batch_numbers(
                    date_from.strftime(fmt), date_to.strftime(fmt)
                )
            except JLCAPIError as e:
                self.stdout.write(self.style.ERROR(f'Failed to fetch batch list: {e}'))
                batch_pairs = []

            # Build orderId map from batch list (may be None for older orders)
            order_id_map = {b: oid for b, oid in batch_pairs}
            batch_nums_to_sync = list(order_id_map.keys())

            # Remove already-closed orders from discovery results (skip useless API calls)
            closed = set(JLCOrder.objects.filter(
                local_status__in=[JLCOrder.LocalStatus.DELIVERED, JLCOrder.LocalStatus.CANCELLED],
                jlc_order_number__in=batch_nums_to_sync,
            ).values_list('jlc_order_number', flat=True))
            if closed:
                batch_nums_to_sync = [b for b in batch_nums_to_sync if b not in closed]
                self.stdout.write(f'  Skipped {len(closed)} closed order(s) from discovery.')

            # Add active orders from DB (status refresh, regardless of age)
            existing_active = list(
                JLCOrder.objects.exclude(
                    local_status__in=[JLCOrder.LocalStatus.DELIVERED, JLCOrder.LocalStatus.CANCELLED]
                ).values_list('jlc_order_number', flat=True)
            )
            for b in existing_active:
                if b and b not in batch_nums_to_sync:
                    batch_nums_to_sync.append(b)
                    if b not in order_id_map:
                        order_id_map[b] = None

            self.stdout.write(f'Found {len(batch_nums_to_sync)} batch(es) to process.')

        if not batch_nums_to_sync:
            self.stdout.write('No orders to sync.')
            cfg.last_synced_at = timezone.now()
            cfg.save(update_fields=['last_synced_at'])
            self._check_dhl(cfg, options)
            return

        # ── Phase 1: Sync each JLCPCB batch ──────────────────────────────────
        created = 0
        updated = 0
        errors  = 0

        for batch in batch_nums_to_sync:
            if not batch:
                continue
            try:
                # V1 (статуси позицій) + V2 (трек-номер expressNo, orderAccessId); збережене Minerva лишається
                prev = JLCOrder.objects.filter(jlc_order_number=batch).values_list('raw_data', flat=True).first()
                raw = fetch_order_raw(client, batch, prev)
            except JLCAPIError as e:
                self.stdout.write(self.style.ERROR(f'  Error fetching {batch}: {e}'))
                errors += 1
                continue

            pcb = extract_pcb_item(raw)
            if not pcb:
                self.stdout.write(f'  {batch}: no pcbItem in response, skip')
                continue

            # Store orderId from the batch list response if available (enables WIP for synced orders).
            # JLCPCB /order/detail does NOT return orderId, but /pageBatchInfoByOrderType may.
            batch_order_id = order_id_map.get(batch)
            if batch_order_id and not raw.get('order_uuid'):
                raw['order_uuid'] = batch_order_id

            status_int      = pcb.get('orderStatus')
            new_status      = raw_status(raw)        # з усіх позицій: «Скасовано» — лише коли скасовано все
            file_name       = pcb.get('fileName', '')
            quantity        = pcb.get('count', 1) or 1
            delivery_time   = pcb.get('deliveryTime')
            price           = pcb.get('price')
            shipping_method = raw.get('shippingMethod', '')

            # Parse order_date from pcbItem.orderDate (actual JLCPCB order time)
            order_date = None
            raw_order_date = pcb.get('orderDate')
            if raw_order_date:
                try:
                    order_date = datetime.strptime(
                        raw_order_date[:10], '%Y-%m-%d'
                    ).date()
                except (ValueError, TypeError):
                    pass

            # Parse expected_date from deliveryTime field
            expected_date = None
            if delivery_time:
                try:
                    expected_date = datetime.strptime(
                        delivery_time[:10], '%Y-%m-%d'
                    ).date()
                except (ValueError, TypeError):
                    pass

            # Extract gerber preview images if available in pcbItem
            _extract_gerber_images(pcb, raw)

            # Collect all file names from all orderItems (for search)
            all_file_names = '\n'.join(
                item.get('pcbItem', {}).get('fileName', '')
                for item in raw.get('orderItem', [])
                if item.get('pcbItem', {}).get('fileName')
            )

            order, is_created = JLCOrder.objects.get_or_create(
                jlc_order_number=batch,
                defaults={
                    'jlc_order_id':    batch,
                    'local_status':    new_status,
                    'jlc_status':      str(status_int) if status_int is not None else '',
                    'description':     file_name,
                    'file_names':      all_file_names,
                    'quantity':        quantity,
                    'total_price':     price,
                    'order_date':      order_date or timezone.now().date(),
                    'expected_date':   expected_date,
                    'tracking_carrier': tracking.carrier_from(shipping_method),
                    'raw_data':        raw,
                },
            )

            # ── Sync per-file lines from all orderItems ───────────────────────
            _sync_order_lines(order, raw, find_product_for_jlc_name, map_jlc_status)
            # 📦 трек-номер: V2 expressNo, інакше поля V1, схожі на трек-номер
            if not order.tracking_number:
                found = tracking.find(raw)
                if found:
                    tracking.apply(order, found[0], found[1], 'JLCPCB API')
                    self.stdout.write(f'    📦 tracking {found[0]} ({found[1] or "?"})')

            if is_created:
                created += 1
                eta = f' ETA {expected_date}' if expected_date else ''
                self.stdout.write(f'  + {batch} ({file_name[:40]}) — {new_status}{eta}')
                if file_name:
                    product, match_type = find_product_for_jlc_name(file_name)
                    if product:
                        order.product          = product
                        order.mapping_status   = JLCOrder.MappingStatus.MATCHED
                        order.auto_matched_sku = product.sku
                        order.save(update_fields=['product', 'mapping_status', 'auto_matched_sku', 'updated_at'])
                        self.stdout.write(f'    → Matched {product.sku} ({match_type})')
                # Notify for newly discovered orders whose status was not yet sent
                if new_status not in ('cancelled',) and not order.last_notified_status:
                    notify_jlc_status_change(order, '', new_status)
            else:
                old_status = order.local_status

                # Manually-delivered orders are final — never let API roll them back.
                # Only update raw API data for audit, skip all status logic.
                if old_status == JLCOrder.LocalStatus.DELIVERED:
                    upd = ['raw_data', 'jlc_status', 'file_names', 'updated_at']
                    order.raw_data    = raw
                    order.jlc_status  = str(status_int) if status_int is not None else ''
                    order.file_names  = all_file_names
                    # Fix order_date if it was incorrectly set to sync time
                    if order_date and order.order_date != order_date:
                        order.order_date = order_date
                        upd.append('order_date')
                    order.save(update_fields=upd)
                    # Catch-up: delivered but not yet received (e.g. auto-receive was off at delivery time)
                    purchase.sync(order)
                    if cfg.auto_receive_on_delivered and purchase.has_open_stock_lines(order):
                        got = purchase.receive(order)
                        if got:
                            self.stdout.write(self.style.SUCCESS(f'  {batch}: catch-up auto-receive {got} → inventory'))
                    self.stdout.write(f'  {batch}: delivered (locked) — API says {new_status}, skip')
                    continue

                # Update fields if now available / fix wrong defaults
                update_fields = ['raw_data', 'jlc_status', 'description', 'file_names', 'updated_at']
                order.file_names = all_file_names
                if order_date and order.order_date != order_date:
                    order.order_date = order_date
                    update_fields.append('order_date')
                if expected_date and not order.expected_date:
                    order.expected_date = expected_date
                    update_fields.append('expected_date')
                if shipping_method and not order.tracking_carrier:
                    order.tracking_carrier = tracking.carrier_from(shipping_method, order.tracking_number)
                    update_fields.append('tracking_carrier')

                # Update description if blank and try auto-match
                if not order.description and file_name:
                    order.description = file_name
                    if order.mapping_status == JLCOrder.MappingStatus.UNMATCHED:
                        product, match_type = find_product_for_jlc_name(file_name)
                        if product:
                            order.product          = product
                            order.mapping_status   = JLCOrder.MappingStatus.MATCHED
                            order.auto_matched_sku = product.sku
                            update_fields += ['product', 'mapping_status', 'auto_matched_sku']
                            self.stdout.write(f'    → Matched {product.sku} ({match_type})')

                order.raw_data   = raw
                order.jlc_status = str(status_int) if status_int is not None else ''

                if status_moves(old_status, new_status):
                    # Status advanced → save + notify
                    order.local_status = new_status
                    if new_status == 'shipped' and not order.shipped_date:
                        order.shipped_date = timezone.now().date()
                    order.save()
                    updated += 1
                    eta = f' (ETA {expected_date})' if expected_date else ''
                    self.stdout.write(f'  {batch}: {old_status} → {new_status}{eta}')
                    notify_jlc_status_change(order, old_status, new_status)

                    if new_status == 'delivered':
                        purchase.on_delivered(order)
                else:
                    order.save(update_fields=update_fields)
                    # Status unchanged but never notified → send now
                    if (new_status not in ('cancelled',)
                            and order.last_notified_status != new_status):
                        self.stdout.write(f'  {batch}: sending missed notification ({new_status})')
                        notify_jlc_status_change(order, new_status, new_status)
                    else:
                        self.stdout.write(f'  {batch}: no change ({old_status})')

        cfg.last_synced_at = timezone.now()
        cfg.save(update_fields=['last_synced_at'])
        self.stdout.write(self.style.SUCCESS(
            f'JLCPCB sync complete. New: {created}, Updated: {updated}, Errors: {errors}'
        ))

        # 🧭 чернетки «по кроках», замовлені на сайті JLCPCB, — до своїх замовлень (за назвою файлу Gerber)
        try:
            from jlcpcb.services.wizard import auto_link
            linked = auto_link()
            if linked:
                self.stdout.write(self.style.SUCCESS(f'  Linked {linked} wizard draft(s) to their orders'))
        except Exception as e:  # noqa: BLE001 — прив'язка чернеток не зупиняє синхронізацію
            self.stdout.write(self.style.WARNING(f'  Draft auto-link failed: {e}'))

        # 🖼 картинки плати для замовлень без них — нові одразу, старі поступово (services/previews.auto)
        try:
            from jlcpcb.services import previews
            got = previews.auto(client)
            if got['ok'] or got['failed']:
                self.stdout.write(f'  Board pictures: saved {got["ok"]}, failed {got["failed"]}')
        except Exception as e:  # noqa: BLE001 — картинки не зупиняють синхронізацію
            self.stdout.write(self.style.WARNING(f'  Board pictures failed: {e}'))

        # ── Phase 1.5: WIP production progress for in-production orders ─────────
        self._check_wip(client)

        # ── Phase 2: DHL tracking for shipped orders ──────────────────────────
        self._check_dhl(cfg, options)

    # ─────────────────────────────────────────────────────────────────────────

    def _check_wip(self, client):
        """Fetch production step progress for all in-production orders."""
        from jlcpcb.models import JLCOrder
        from jlcpcb.services.api import JLCAPIError, access_ids

        in_prod = JLCOrder.objects.filter(local_status=JLCOrder.LocalStatus.IN_PRODUCTION)
        if not in_prod.exists():
            return

        self.stdout.write(f'  WIP progress: checking {in_prod.count()} in-production order(s)...')
        for order in in_prod:
            raw = order.raw_data if isinstance(order.raw_data, dict) else {}
            # orderUUID = ID замовлення плати: спершу orderAccessId з V2, потім збережений, номер партії, UUID файлу
            file_uuid  = raw.get('_order_uuid', '')
            batch_uuid = order.jlc_order_number or order.jlc_order_id
            uuids_to_try = list(dict.fromkeys(
                u for u in [*access_ids(raw), raw.get('order_uuid', ''), batch_uuid, file_uuid] if u))
            if not uuids_to_try:
                continue
            for order_uuid in uuids_to_try:
                try:
                    stages, _raw_wip = client.get_pcb_wip(order_uuid)
                    if isinstance(stages, list) and stages:
                        raw['production_steps'] = stages
                        order.raw_data = raw
                        order.save(update_fields=['raw_data', 'updated_at'])
                        self.stdout.write(
                            f'    {order.jlc_order_id}: {len(stages)} WIP step(s) saved'
                        )
                        break
                except JLCAPIError as e:
                    self.stdout.write(f'    {order.jlc_order_id}: WIP error — {e}')

    def _check_dhl(self, cfg, options):
        """
        Phase 2a — DHL tracking: for shipped orders with tracking_number, check DHL API.
        Phase 2b — Overdue detection: shipped orders where expected_date < today-3d
                   and no tracking → auto-mark delivered.
        """
        # 🛒 закупівлі Minerva для замовлень JLC (нові, відкриті; давно доставлені — історією) — щоразу,
        # навіть коли автосинхронізацію з API вимкнено
        from jlcpcb.services import purchase as _purchase
        st = _purchase.sync_all()
        if st['created'] or st['errors']:
            self.stdout.write(f'  Purchase orders: new {st["created"]}, updated {st["updated"]}, errors {st["errors"]}')
        # 📥 доставлено, поки авто-прийом був вимкнений (доставлені API-цикл більше не бере) — на склад
        for order, got in _purchase.catch_up():
            self.stdout.write(self.style.SUCCESS(f'  {order.jlc_order_id}: catch-up auto-receive {got} → inventory'))

        if options.get('skip_dhl'):
            return

        from datetime import timedelta
        from jlcpcb.models import JLCOrder
        from jlcpcb.services.api import receive_into_inventory
        from jlcpcb.notifications import notify_jlc_status_change

        from jlcpcb.services import purchase

        def _do_deliver(order, source: str):
            got = purchase.deliver(order, source=source)
            self.stdout.write(self.style.SUCCESS(f'    ✅ {order.jlc_order_id}: shipped → delivered ({source})'))
            if got:
                self.stdout.write(f'    📦 Auto-received {got} → inventory')

        # ── 2c: посилку вже доставлено (модуль доставки — UPS, DHL, FedEx…) — замовлення JLC теж «Доставлено» ──
        from shipping.models import Shipment
        for sh in (Shipment.objects.filter(jlc_order__local_status__in=[
                JLCOrder.LocalStatus.SHIPPED, JLCOrder.LocalStatus.MANUFACTURED, JLCOrder.LocalStatus.IN_PRODUCTION],
                status='delivered').select_related('jlc_order')):
            if sh.delivered_at and not sh.jlc_order.delivered_date:
                JLCOrder.objects.filter(pk=sh.jlc_order_id).update(delivered_date=sh.delivered_at.date())
                sh.jlc_order.delivered_date = sh.delivered_at.date()
            _do_deliver(sh.jlc_order, f'посилка #{sh.pk} доставлена')

        shipped = JLCOrder.objects.filter(local_status=JLCOrder.LocalStatus.SHIPPED)

        # ── 2a: DHL tracking ──────────────────────────────────────────────────
        dhl_api_key = self._get_dhl_api_key()
        shipped_dhl = shipped.exclude(tracking_number='').exclude(tracking_number__isnull=True)

        if dhl_api_key and shipped_dhl.exists():
            self.stdout.write(f'  DHL Tracking: checking {shipped_dhl.count()} order(s)...')
            from shipping.services.dhl_track import track as dhl_track
            for order in shipped_dhl:
                result = dhl_track(order.tracking_number, dhl_api_key)
                if result.get('error'):
                    self.stdout.write(f'    {order.jlc_order_id}: {result["error"]}')
                    continue
                dhl_status = result.get('status_code', '')
                self.stdout.write(
                    f'    {order.jlc_order_id} [{order.tracking_number}]: '
                    f'{result.get("status_icon","")} {result.get("status_label", dhl_status)}'
                )
                # Store DHL tracking events in raw_data for display in admin
                raw = order.raw_data if isinstance(order.raw_data, dict) else {}
                raw['dhl_events']     = result.get('events') or []
                raw['dhl_status']     = dhl_status
                raw['dhl_status_desc'] = result.get('status_desc', '')
                raw['dhl_origin']     = result.get('origin', '')
                raw['dhl_dest']       = result.get('destination', '')
                raw['dhl_updated_at'] = timezone.now().strftime('%Y-%m-%d %H:%M:%S')
                order.raw_data = raw
                if dhl_status == 'delivered':
                    _do_deliver(order, 'DHL confirmed')
                else:
                    order.save(update_fields=['raw_data', 'updated_at'])
        elif not dhl_api_key:
            self.stdout.write('  DHL Tracking: no api key — skip (set track_api_key on DHL Carrier)')

        # ── 2b: Overdue detection (no tracking, expected_date + 3 days < today) ─
        cutoff = timezone.now().date() - timedelta(days=3)
        overdue = shipped.filter(
            expected_date__isnull=False,
            expected_date__lt=cutoff,
        ).filter(
            tracking_number__isnull=True
        ) | shipped.filter(
            expected_date__isnull=False,
            expected_date__lt=cutoff,
            tracking_number='',
        )
        overdue = overdue.distinct()
        if overdue.exists():
            self.stdout.write(f'  Overdue (no tracking): {overdue.count()} order(s) past ETA+3d')
            for order in overdue:
                self.stdout.write(f'    {order.jlc_order_id}: ETA was {order.expected_date} — marking delivered')
                _do_deliver(order, f'ETA {order.expected_date} passed')

    def _get_dhl_api_key(self) -> str:  # noqa: D102
        """Get DHL Unified Tracking API key from Carrier config."""
        try:
            from shipping.models import Carrier
            carrier = Carrier.objects.filter(
                carrier_type='dhl',
                is_active=True,
            ).exclude(track_api_key='').exclude(track_api_key__isnull=True).first()
            return carrier.track_api_key if carrier else ''
        except Exception:
            return ''
