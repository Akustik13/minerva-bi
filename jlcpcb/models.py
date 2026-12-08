from decimal import Decimal
from django.db import models
from django.utils import timezone


class JLCConfig(models.Model):
    """Singleton — JLCPCB API credentials + sync + notification settings."""

    # ── Credentials ──────────────────────────────────────────────────────────
    app_id      = models.CharField('App ID', max_length=200, blank=True, default='',
                                   help_text='JLCPCB Developer Portal → App ID (числовий, наприклад 614741474579288066)')
    access_key  = models.CharField('Access Key', max_length=500, blank=True, default='',
                                   help_text='JLCPCB Developer Portal → Access Key')
    secret_key  = models.CharField('Secret Key / Tokenization Key', max_length=500, blank=True, default='',
                                   help_text='JLCPCB Developer Portal → Secret Key або Tokenization Key')
    use_sandbox = models.BooleanField('Sandbox режим', default=False,
                                      help_text='Тестовий режим (якщо JLCPCB надав sandbox endpoint)')

    # ── Connection log ────────────────────────────────────────────────────────
    connection_log = models.TextField('Лог підключення', blank=True, default='',
                                      help_text='Результат останнього тесту / синхронізації')

    # ── Sync ─────────────────────────────────────────────────────────────────
    sync_enabled         = models.BooleanField('Авто-синхронізація', default=False,
                                               help_text='Автоматично оновлювати статуси замовлень з JLCPCB API')
    sync_interval_hours  = models.PositiveSmallIntegerField('Інтервал (годин)', default=4,
                                                            help_text='Рекомендовано: 2–8 год')
    sync_days_back       = models.PositiveSmallIntegerField(
        'Період пошуку нових замовлень (днів)', default=30,
        help_text='Скільки днів назад шукати нові замовлення при синхронізації. '
                  'Рекомендовано: 30–90 днів. Більше = повільніше.',
    )
    last_synced_at       = models.DateTimeField('Остання синхронізація', null=True, blank=True)

    # ── Inventory integration ─────────────────────────────────────────────────
    auto_receive_on_delivered = models.BooleanField(
        'Авто-прийом на склад при доставці', default=True,
        help_text='Автоматично створювати транзакцію Incoming при статусі "Доставлено". '
                  'Вимкніть для ручного підтвердження через кнопку в адміні.',
    )
    # 🟩 куди приймаються плати (jlcpcb/services/boards.location): порожньо — склад типу «Плати (PCB)», якщо є
    default_location = models.CharField(
        '📍 Склад для плат', max_length=50, blank=True, default='',
        help_text='Код складу, на який приймаються плати JLCPCB. Порожньо — автоматично: перший склад типу '
                  '«Плати (PCB)», а без нього — як звичайна закупівля (готовий товар — основний склад, '
                  'компонент — туди, де він уже лежить).',
    )

    # ── Notifications ─────────────────────────────────────────────────────────
    notify_on_shipped       = models.BooleanField('Сповіщення: відправлено', default=True)
    notify_on_status_change = models.BooleanField('Сповіщення: будь-яка зміна статусу', default=True)
    notify_on_delivered     = models.BooleanField('Сповіщення: доставлено', default=True)
    notify_telegram         = models.BooleanField('Telegram', default=True)
    telegram_personal_chat_id = models.CharField(
        'Telegram Personal Chat ID', max_length=50, blank=True, default='',
        help_text=(
            'Особистий Chat ID для JLCPCB сповіщень (наприклад: 123456789). '
            'Отримайте у @userinfobot в Telegram. '
            'Якщо порожньо — використовується Chat ID з загальних налаштувань (канал).'
        ),
    )
    notify_email            = models.BooleanField('Email', default=False)
    # Кілька адрес «a@x.de, b@y.com» — поле з чипами й «＋ З акаунтів» (core/email_list.py)
    notify_email_to         = models.TextField(
        'Кому (email)', blank=True, default='',
        help_text='Порожньо — адреси «Отримувачі (To)» з «Налаштування → Сповіщення»',
    )
    notify_email_cc         = models.TextField(
        'Копія (CC)', blank=True, default='',
        help_text='Ці адреси теж отримають лист — у копії',
    )

    # ── 🧭 Нове замовлення по кроках: деталі й монтаж ──────────────────────
    parts_site_search = models.BooleanField(
        'Пошук деталей на сайті JLCPCB', default=True,
        help_text='Пошук за словом / MPN і заміни — тим самим пошуком, що на jlcpcb.com/parts (без ключа, '
                  'неофіційний: JLCPCB може його змінити). Вимкнено — деталі лише за C-номером (Open API).',
    )
    pcba_setup_fee = models.DecimalField(
        'Монтаж: підготовка (setup), USD', max_digits=8, decimal_places=2, default=Decimal('8.00'),
        help_text='Разова плата за монтаж замовлення (Economic PCBA). Ціни JLCPCB змінюються — звіряйте з jlcpcb.com.',
    )
    pcba_stencil_fee = models.DecimalField('Монтаж: трафарет, USD', max_digits=8, decimal_places=2,
                                           default=Decimal('1.50'))
    pcba_extended_fee = models.DecimalField(
        'Монтаж: за кожну позицію Extended, USD', max_digits=8, decimal_places=2, default=Decimal('3.00'),
        help_text='Basic і Preferred — без цієї плати.',
    )
    pcba_joint_price = models.DecimalField('Монтаж: за паяну точку, USD', max_digits=8, decimal_places=5,
                                           default=Decimal('0.00170'))

    class Meta:
        verbose_name        = 'Налаштування JLCPCB'
        verbose_name_plural = '⚙️ Налаштування JLCPCB'

    def __str__(self):
        return 'Налаштування JLCPCB'

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class JLCOrder(models.Model):
    """Замовлення JLCPCB — виробництво PCB/PCBA/Stencil."""

    class OrderType(models.TextChoices):
        PCB     = 'pcb',     'PCB'
        PCBA    = 'pcba',    'PCBA (складання)'
        STENCIL = 'stencil', 'Stencil'
        THREE_D = '3d',      '3D Printing'
        OTHER   = 'other',   'Інше'

    class LocalStatus(models.TextChoices):
        ORDERED       = 'ordered',       'Замовлено'
        REVIEWED      = 'reviewed',      'Перевірено JLC'
        IN_PRODUCTION = 'in_production', 'У виробництві'
        MANUFACTURED  = 'manufactured',  'Виготовлено'
        SHIPPED       = 'shipped',       'Відправлено'
        DELIVERED     = 'delivered',     'Доставлено'
        CANCELLED     = 'cancelled',     'Скасовано'

    class MappingStatus(models.TextChoices):
        UNMATCHED  = 'unmatched',  'Не прив\'язано'
        MATCHED    = 'matched',    'Прив\'язано'
        TRACK_ONLY = 'track_only', 'Тільки трекінг'
        IGNORED    = 'ignored',    'Ігнорувати'

    # ── JLC дані ──────────────────────────────────────────────────────────────
    jlc_order_id     = models.CharField('ID замовлення JLC', max_length=100, unique=True,
                                        help_text='Унікальний ID з системи JLCPCB')
    jlc_order_number = models.CharField('Номер замовлення', max_length=100, blank=True, default='')
    order_type       = models.CharField('Тип', max_length=20,
                                        choices=OrderType.choices, default=OrderType.PCB)
    description      = models.CharField(
        'Опис/назва JLC', max_length=500, blank=True, default='',
        help_text='Назва з JLC, наприклад: AN120202-01H_2L_FR4_0.8x160x77.5mm_'
    )
    quantity = models.PositiveIntegerField('Кількість (шт)', default=1)

    # ── Статус ────────────────────────────────────────────────────────────────
    jlc_status   = models.CharField('Статус JLC (raw)', max_length=100, blank=True, default='',
                                    help_text='Оригінальний статус від JLCPCB API')
    local_status = models.CharField('Статус', max_length=20,
                                    choices=LocalStatus.choices, default=LocalStatus.ORDERED,
                                    db_index=True)

    # ── Доставка ──────────────────────────────────────────────────────────────
    tracking_number  = models.CharField('Трекінг номер', max_length=255, blank=True, default='')
    tracking_carrier = models.CharField('Перевізник', max_length=100, blank=True, default='',
                                        help_text='DHL, UPS, FedEx тощо')
    tracking_url     = models.URLField('URL трекінгу', blank=True, default='')

    # ── Дати ─────────────────────────────────────────────────────────────────
    order_date     = models.DateField('Дата замовлення', default=timezone.now)
    shipped_date   = models.DateField('Дата відправлення', null=True, blank=True)
    delivered_date = models.DateField('Дата доставки', null=True, blank=True)
    expected_date  = models.DateField('Очікувана дата', null=True, blank=True)

    # ── Фінанси ───────────────────────────────────────────────────────────────
    unit_price  = models.DecimalField('Ціна за шт', max_digits=12, decimal_places=2,
                                      null=True, blank=True)
    total_price = models.DecimalField('Загальна вартість', max_digits=12, decimal_places=2,
                                      null=True, blank=True)
    currency    = models.CharField('Валюта', max_length=3, default='USD')

    # ── Прив'язка до товару ───────────────────────────────────────────────────
    product = models.ForeignKey(
        'inventory.Product', on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name='Товар на складі',
        related_name='jlc_orders',
        help_text='Продукт у каталозі складу, що відповідає цьому замовленню',
    )
    mapping_status   = models.CharField('Прив\'язка', max_length=20,
                                        choices=MappingStatus.choices,
                                        default=MappingStatus.UNMATCHED, db_index=True)
    auto_matched_sku = models.CharField('Авто-знайдений SKU', max_length=255, blank=True, default='',
                                        help_text='SKU знайдений автоматично при матчингу')

    # ── Склад ─────────────────────────────────────────────────────────────────
    purchase_order = models.ForeignKey(
        'inventory.PurchaseOrder', on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name='Замовлення на закупівлю (PO)',
        related_name='jlc_orders',
    )
    received_qty = models.DecimalField('Отримано на склад (шт)', max_digits=12, decimal_places=3,
                                       default=Decimal('0'))

    # ── Сповіщення ────────────────────────────────────────────────────────────
    last_notified_status = models.CharField('Останній сповіщений статус', max_length=20,
                                            blank=True, default='')

    # ── Технічні поля ─────────────────────────────────────────────────────────
    file_names = models.TextField(
        'Всі файли замовлення', blank=True, default='',
        help_text='Імена файлів з усіх позицій замовлення (через \\n). Використовується для пошуку.',
    )
    raw_data   = models.JSONField('Дані API (JSON)', default=dict, blank=True)
    notes      = models.TextField('Нотатки', blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = 'Замовлення JLCPCB'
        verbose_name_plural = 'Замовлення JLCPCB'
        ordering            = ['-order_date', '-created_at']

    def __str__(self):
        desc = self.description[:40] if self.description else self.get_order_type_display()
        return f'{self.jlc_order_id} — {desc}'

    def is_active(self):
        return self.local_status not in (self.LocalStatus.DELIVERED, self.LocalStatus.CANCELLED)


class JLCOrderLine(models.Model):
    """Per-file line item within a JLCPCB batch order."""

    order        = models.ForeignKey(JLCOrder, on_delete=models.CASCADE, related_name='lines')
    file_name    = models.CharField('Файл', max_length=500, db_index=True)
    produce_code = models.CharField('Код виробництва', max_length=100, blank=True, default='')
    quantity     = models.PositiveIntegerField('К-сть', default=1)
    price        = models.DecimalField('Ціна (USD)', max_digits=12, decimal_places=2,
                                       null=True, blank=True)
    status_key   = models.CharField('Статус JLC', max_length=30, blank=True, default='')
    product      = models.ForeignKey(
        'inventory.Product', on_delete=models.SET_NULL,
        null=True, blank=True, verbose_name='Товар', related_name='jlc_lines',
    )
    received_qty  = models.DecimalField('Отримано (шт)', max_digits=12, decimal_places=3,
                                        default=Decimal('0'))
    order_date    = models.DateField('Дата замовлення', null=True, blank=True)
    expected_date = models.DateField('ETA доставки', null=True, blank=True)

    class Meta:
        verbose_name        = 'Позиція замовлення JLCPCB'
        verbose_name_plural = 'Позиції замовлень JLCPCB'
        unique_together     = [('order', 'file_name')]
        ordering            = ['pk']

    def __str__(self):
        return f'{self.order.jlc_order_number} / {self.file_name[:40]}'

    @property
    def is_received(self):
        return float(self.received_qty) >= self.quantity


class JLCProductMapping(models.Model):
    """Таблиця відповідностей: JLC reference/назва → Product на складі."""

    jlc_reference = models.CharField(
        'Назва/reference JLC', max_length=500, unique=True,
        help_text='Повна або часткова назва замовлення з JLCPCB '
                  '(наприклад: AN120202-01H або AN120202-01H_2L_FR4_...)',
    )
    product = models.ForeignKey(
        'inventory.Product', on_delete=models.CASCADE,
        verbose_name='Товар на складі',
        related_name='jlc_mappings',
    )
    match_type = models.CharField(
        'Тип матчу', max_length=20,
        choices=[('auto', 'Авто'), ('manual', 'Вручну')],
        default='manual',
    )
    notes      = models.CharField('Нотатки', max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = 'Прив\'язка JLC → Товар'
        verbose_name_plural = 'Прив\'язки JLC → Товар'
        ordering            = ['jlc_reference']

    def __str__(self):
        return f'{self.jlc_reference} → {self.product.sku}'


# ── 🧭 Нове замовлення JLCPCB по кроках (плата / плата з монтажем) ─────────────

def _draft_upload(instance, filename):
    import os
    from django.utils.text import get_valid_filename
    return f'jlcpcb/drafts/{instance.pk or "new"}/{get_valid_filename(os.path.basename(filename))[:120]}'


class JLCDraft(models.Model):
    """Чернетка замовлення в JLCPCB: Gerber → параметри плати → (монтаж: BOM + координати) → компоненти →
    кошик компонентів → ціна → замовлення (оплата — на сайті JLCPCB). Логіка — jlcpcb/services/wizard.py."""

    STEPS = (
        ('gerber',   '1. Gerber'),
        ('pcb',      '2. Плата'),
        ('assembly', '3. Монтаж'),
        ('parts',    '4. Компоненти'),
        ('cart',     '5. Закупівля компонентів'),
        ('price',    '6. Ціна й доставка'),
        ('order',    '7. Замовлення'),
    )
    DRAFT, ORDERED, CANCELLED = 'draft', 'ordered', 'cancelled'
    STATUSES = ((DRAFT, 'Чернетка'), (ORDERED, 'Замовлено'), (CANCELLED, 'Скасовано'))
    SIDES = (('top', 'Верх (Top)'), ('bottom', 'Низ (Bottom)'), ('both', 'Обидві сторони'))

    owner   = models.ForeignKey('auth.User', null=True, blank=True, on_delete=models.SET_NULL,
                                related_name='jlc_drafts', verbose_name='Хто готує')
    name    = models.CharField('Назва', max_length=200, blank=True, default='')
    status  = models.CharField('Стан', max_length=10, choices=STATUSES, default=DRAFT)
    step    = models.CharField('Крок', max_length=10, choices=STEPS, default='gerber')
    product = models.ForeignKey('inventory.Product', null=True, blank=True, on_delete=models.SET_NULL,
                                related_name='jlc_drafts', verbose_name='Товар (плата / виріб)')
    project = models.ForeignKey('projects.Project', null=True, blank=True, on_delete=models.SET_NULL,
                                related_name='jlc_drafts', verbose_name='Проєкт')

    # 1. Gerber
    gerber_file = models.FileField('Gerber (.zip / .rar)', upload_to=_draft_upload, blank=True, max_length=300)
    gerber_name = models.CharField('Файл Gerber', max_length=255, blank=True, default='')
    file_key    = models.CharField('fileKey JLCPCB', max_length=200, blank=True, default='')
    file_key_at = models.DateTimeField('fileKey отримано', null=True, blank=True)
    audit       = models.JSONField('Перевірка Gerber (JLCPCB)', default=dict, blank=True)

    # 2. Плата
    pcb_param    = models.JSONField('Параметри плати (pcbParam)', default=dict, blank=True)
    achieve_date = models.PositiveIntegerField('Строк виготовлення, год', null=True, blank=True)

    # 3. Монтаж
    assembly      = models.BooleanField('З монтажем (PCBA)', default=False)
    assembly_qty  = models.PositiveIntegerField('Змонтувати плат', null=True, blank=True)
    assembly_side = models.CharField('Сторона монтажу', max_length=6, choices=SIDES, default='top')
    assembly_param = models.JSONField('Параметри монтажу', default=dict, blank=True)
    bom_file  = models.FileField('BOM', upload_to=_draft_upload, blank=True, max_length=300)
    bom_name  = models.CharField('Файл BOM', max_length=255, blank=True, default='')
    bom_columns = models.JSONField('Колонки BOM', default=dict, blank=True)
    cpl_file  = models.FileField('Координати (CPL)', upload_to=_draft_upload, blank=True, max_length=300)
    cpl_name  = models.CharField('Файл координат', max_length=255, blank=True, default='')
    placements = models.JSONField('Координати', default=list, blank=True)
    cpl_check  = models.JSONField('Звірка BOM ↔ координати', default=dict, blank=True)
    bom_key    = models.CharField('Файл BOM у JLCPCB', max_length=200, blank=True, default='')
    cpl_key    = models.CharField('Файл координат у JLCPCB', max_length=200, blank=True, default='')

    # 6. Ціна й доставка
    country   = models.CharField('Країна доставки', max_length=2, blank=True, default='DE')
    post_code = models.CharField('Індекс', max_length=20, blank=True, default='')
    quote     = models.JSONField('Ціна (як відповів JLCPCB)', default=dict, blank=True)
    quoted_at = models.DateTimeField('Ціну пораховано', null=True, blank=True)
    shipping_method = models.CharField('Доставка', max_length=100, blank=True, default='')
    address   = models.JSONField('Адреса доставки', default=dict, blank=True)

    # 7. Замовлення
    order      = models.ForeignKey(JLCOrder, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='drafts', verbose_name='Замовлення JLCPCB')
    ordered_at = models.DateTimeField('Замовлено', null=True, blank=True)
    result     = models.JSONField('Відповідь JLCPCB на замовлення', default=dict, blank=True)
    error      = models.CharField('Помилка', max_length=500, blank=True, default='')
    notes      = models.TextField('Примітки', blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = 'Нове замовлення JLCPCB (чернетка)'
        verbose_name_plural = 'Нові замовлення JLCPCB (чернетки)'
        ordering            = ['-updated_at']

    def __str__(self):
        return self.name or self.gerber_name or f'Чернетка #{self.pk}'


class JLCDraftLine(models.Model):
    """Позиція BOM монтажу: що в файлі → деталь JLCPCB (C-номер), наявність, ціна, заміна, де купити."""

    PENDING, FOUND, LOW, MISSING, CHOSEN, CHECK = 'pending', 'found', 'low', 'missing', 'chosen', 'check'
    MATCHES = ((PENDING, '⏳ Ще не шукали'), (FOUND, '✓ Є в JLCPCB'), (LOW, '⚠️ Мало на складі JLCPCB'),
               (MISSING, '✗ Немає в JLCPCB'), (CHOSEN, '✋ Вибрано'), (CHECK, '❔ Заміна — перевірте'))
    SRC_JLC, SRC_GLOBAL, SRC_OWN, SRC_NONE = 'jlc', 'global', 'own', 'none'
    SOURCES = ((SRC_JLC, '🏭 Склад JLCPCB'), (SRC_GLOBAL, '🌍 Global Sourcing (замовити на сайті JLCPCB)'),
               (SRC_OWN, '📦 Свої / надішлемо в JLCPCB (напр. з Mouser)'), (SRC_NONE, '— Не ставити'))

    draft    = models.ForeignKey(JLCDraft, on_delete=models.CASCADE, related_name='lines')
    position = models.PositiveIntegerField('№', default=0)
    refs     = models.TextField('Позначення', blank=True, default='')
    value    = models.CharField('Comment / номінал', max_length=200, blank=True, default='')
    footprint = models.CharField('Корпус', max_length=120, blank=True, default='')
    lcsc_hint = models.CharField('C-номер з BOM', max_length=20, blank=True, default='')
    mpn      = models.CharField('MPN', max_length=120, blank=True, default='')
    manufacturer = models.CharField('Виробник', max_length=120, blank=True, default='')
    description = models.CharField('Опис', max_length=300, blank=True, default='')
    qty_per  = models.DecimalField('На 1 плату', max_digits=12, decimal_places=3, default=1)
    skip     = models.BooleanField('Не ставити (DNP)', default=False)
    match    = models.CharField('Підбір', max_length=10, choices=MATCHES, default=PENDING)
    part_code = models.CharField('Деталь JLCPCB (C-номер)', max_length=20, blank=True, default='')
    part     = models.JSONField('Деталь (знімок JLCPCB)', default=dict, blank=True)
    candidates = models.JSONField('Інші варіанти / заміни', default=list, blank=True)
    source   = models.CharField('Звідки деталь', max_length=6, choices=SOURCES, default=SRC_JLC)
    external = models.JSONField('Деталь поза JLCPCB (Mouser)', default=dict, blank=True)
    note     = models.CharField('Примітка', max_length=300, blank=True, default='')

    class Meta:
        verbose_name        = 'Позиція BOM (JLCPCB)'
        verbose_name_plural = 'Позиції BOM (JLCPCB)'
        ordering            = ['draft', 'position', 'pk']

    def __str__(self):
        return f'{self.refs[:40]} {self.value}'.strip()


class JLCPartChoice(models.Model):
    """Людина вибрала деталь JLCPCB для позиції BOM — наступного разу той самий MPN / номінал+корпус → той самий
    C-номер (як MouserChoice)."""

    key       = models.CharField('Ключ (MPN або номінал|корпус)', max_length=200, unique=True)
    label     = models.CharField('Що в BOM', max_length=200, blank=True, default='')
    part_code = models.CharField('C-номер', max_length=20)
    user      = models.ForeignKey('auth.User', null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name='+', verbose_name='Хто вибрав')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = 'Вибір деталі JLCPCB'
        verbose_name_plural = 'Вибір деталей JLCPCB'

    def __str__(self):
        return f'{self.label or self.key} → {self.part_code}'
