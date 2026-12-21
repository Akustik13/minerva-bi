import secrets
import uuid

from django.db import models
from django.utils import timezone

SCOPE_CHOICES = [
    ('orders:read',     'Замовлення — читання'),
    ('orders:write',    'Замовлення — запис'),
    ('products:read',   'Товари — читання'),
    ('products:write',  'Товари — запис'),
    ('customers:read',  'Клієнти — читання'),
    ('customers:write', 'Клієнти — запис'),
    ('stock:read',      'Склад — залишки, рухи, локації (читання)'),
    ('stock:write',     'Склад — прихід, списання, інвентаризація'),
    ('shipments:read',  'Доставка — відправлення і трекінг (читання)'),
    ('purchases:read',  'Закупівлі — замовлення постачальникам, трекінг, доставки (читання)'),
    ('purchases:write', 'Закупівлі — передати замовлення зовнішньої CRM, трекінг, «доставлено»'),
    ('packaging:read',  'Упаковка — читання'),
    ('packaging:write', 'Упаковка — запис'),
    ('product_numbers:read',  '🔢 Номери продукції — пошук, довідка за номером, наступний вільний, підбір'),
    ('product_numbers:write', '🔢 Номери продукції — взяти номер, змінити опис / стан'),
    ('accounts:read',   'Акаунти покупців магазину — кабінет, замовлення, кошик (читання)'),
    ('accounts:write',  'Акаунти покупців магазину — реєстрація, вхід, пароль, профіль, кошик'),
    ('shop:read',       'Інтернет-магазини — покупці, їхні дані й замовлення, статистика (читання; не для ключа сайту)'),
    ('webhooks:read',   'Вебхуки — перегляд'),
    ('webhooks:write',  'Вебхуки — створення / зміна / видалення'),
    ('agent:read',      'Агент (MCP) — товари, даташити, магазини, DigiKey (читання)'),
    ('agent:write',     'Агент (MCP) — пропонувати зміни: застосовує людина ✓ у «🧩 Завдання агенту»'),
    ('knowledge:read',  'База знань — стрічка листів для RAG (лише службовий ключ RAG, не магазин)'),
    ('knowledge:write', 'База знань — статуси індексації від RAG'),
    ('meetings:write',  '🎙 Наради — лише службовий ключ RAG-ПК (вікно запису: квиток, стан, розшифровка)'),
    ('evolve:read',     '🧬 Саморозвиток — переглянути й записати побажання до Minerva'),
    ('evolve:write',    '🧬 Саморозвиток — виконавець Claude Code на ПК: брати прийняті завдання й звітувати '
                        '(лише ключ адміністратора)'),
]

WEBHOOK_EVENTS = [
    ('stock.changed',        'Склад — змінився залишок товару'),
    ('order.created',        'Замовлення — створено'),
    ('order.status_changed', 'Замовлення — змінився статус'),
    ('shipment.updated',     'Доставка — статус або трекінг-номер'),
    ('purchase_order.updated', 'Закупівля — стан, трекінг, очікувана дата, доставка (лише якщо вибрано)'),
    ('order.payment_changed', 'Замовлення — оплата: оплачено, день оплати, повернення, конфлікт'),
    ('order.documents_changed', 'Замовлення — документи: версії, вибір для покупця, надсилання'),
]
# Сайту магазину — лише коли в магазині ввімкнено «Події оплати й документів на сайт» (Shop.bridge_events);
# іншим вебхукам — лише якщо вибрали саме їх (api/webhooks._payload_for).
BRIDGE_EVENTS = {'order.payment_changed', 'order.documents_changed'}

# Події лише для вебхуків, які вибрали саме їх: «усі події» (порожній список) їх не отримують —
# дані закупівель (постачальники, ціни) не йдуть на сайт магазину.
EXPLICIT_EVENTS = {'purchase_order.updated'}


class APIKey(models.Model):
    LOG_ALL, LOG_CHANGES, LOG_ERRORS, LOG_OFF = 'all', 'changes', 'errors', 'off'
    LOG_CHOICES = [
        (LOG_ALL, 'Усі запити'),
        (LOG_CHANGES, 'Лише зміни (POST / PATCH / DELETE) і помилки'),
        (LOG_ERRORS, 'Лише помилки й відмови'),
        (LOG_OFF, 'Не записувати'),
    ]

    name       = models.CharField('Назва', max_length=100)
    key        = models.CharField('Ключ', max_length=64, unique=True, editable=False)
    scopes     = models.JSONField('Права доступу', default=list)
    is_active  = models.BooleanField('Активний', default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used  = models.DateTimeField('Останнє використання', null=True, blank=True)
    expires_at = models.DateField('Дійсний до', null=True, blank=True)
    shop = models.ForeignKey(
        'shop.Shop', on_delete=models.SET_NULL, null=True, blank=True, related_name='api_keys',
        verbose_name='Магазин',
        help_text='Асортимент і ціни якого магазину бачить цей ключ (/shop/products/) і куди йдуть його замовлення. '
                  'Порожньо — магазин з кодом = «Джерело замовлень», інакше магазин за замовчуванням.',
    )
    default_source = models.CharField(
        'Джерело замовлень', max_length=32, blank=True, default='',
        help_text="Slug джерела (SalesSource) для замовлень, створених цим ключем, "
                  "якщо в запиті не вказано 'source'. Напр.: webshop",
    )

    # ── Обмеження й журнал (api/key_limits.py) ──
    allowed_ips = models.TextField(
        'Дозволені IP-адреси', blank=True, default='',
        help_text='Адреси або мережі через кому чи з нового рядка (203.0.113.5, 10.0.0.0/24). '
                  'Порожньо — з будь-якої адреси. З іншої адреси ключ не працює (401).')
    limit_minute = models.PositiveIntegerField(
        'Запитів за хвилину', null=True, blank=True,
        help_text='Порожньо — загальний ліміт сервера (API_RATE_LIMIT, зазвичай 120).')
    limit_hour = models.PositiveIntegerField('Запитів за годину', null=True, blank=True,
                                             help_text='Календарна година. Порожньо — без ліміту.')
    limit_day = models.PositiveIntegerField('Запитів за добу', null=True, blank=True,
                                            help_text='Календарна доба (Europe/Berlin). Порожньо — без ліміту.')
    items_per_day = models.PositiveIntegerField(
        'Різних записів за добу', null=True, blank=True,
        help_text='Скільки різних товарів / замовлень (за артикулом або номером) ключ може побачити за добу. '
                  'Уже переглянуті сьогодні — без обмежень, решта у списках приховується. Порожньо — без ліміту.')
    fields = models.TextField(
        'Лише ці поля у відповідях', blank=True, default='',
        help_text='Напр. «sku, available» — у списках і картках записів лишаться тільки ці поля. '
                  'Порожньо — усі поля.')
    log_mode = models.CharField('Журнал запитів', max_length=8, choices=LOG_CHOICES, default=LOG_ALL)
    agent_user = models.ForeignKey(
        'auth.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name='🤖 Агент (MCP) — від імені кого',
        help_text='Пропозиції зовнішнього агента (Claude Code, Claude Desktop…) стають завданням цієї людини в '
                  '«🧩 Завдання агенту» — вона перевіряє й застосовує ✓; її права діють і для читання. '
                  'Порожньо — MCP для ключа вимкнено.')
    # 🔒 Особистий ключ: повний ключ бачить і змінює лише власник; лише такий ключ (агент = власник) дає через MCP
    # особисте — пошту, календар, робочий час (agent/mcp.py personal_ok). Спільний — як раніше.
    owner = models.ForeignKey(
        'auth.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+', editable=False,
        verbose_name='Власник', help_text='Хто створив ключ.')
    private = models.BooleanField(
        '🔒 Лише я (особистий ключ)', default=False,
        help_text='Повний ключ бачить і змінює лише власник; інші бачать лише початок і кінець, вимкнути чи видалити '
                  'можуть (на випадок витоку). Лише особистий ключ з «🤖 Агент (MCP)» = власник дає агенту вашу пошту, '
                  'календар і робочий час. Не ставте для ключа сайту магазину, RAG чи інтеграцій — їх ведуть кілька '
                  'людей.')
    # 🔌 Підключення програми через OAuth (api/oauth.py): ключ створює Minerva після «Дозволити»; сам ключ не діє —
    # лише токени OAuth, що на нього посилаються. Вимкнути підключення — зняти «Активний».
    oauth_client = models.ForeignKey(
        'OAuthClient', null=True, blank=True, on_delete=models.CASCADE, related_name='keys', editable=False,
        verbose_name='🔌 Підключення OAuth')

    class Meta:
        verbose_name = 'API Ключ'
        verbose_name_plural = 'API Ключі'
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.key:
            self.key = secrets.token_hex(32)  # 64 hex chars
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

    def has_scope(self, scope):
        return scope in self.scopes

    def hidden_from(self, user) -> bool:
        """🔒 Особистий ключ іншої людини: повного ключа не показувати, змінювати й використовувати не можна."""
        return bool(self.private and (user is None or self.owner_id != user.pk))

    def personal_ok(self) -> bool:
        """Чи можна через цей ключ особисте (пошта, календар, робочий час): особистий ключ, агент — сам власник.
        🔌 OAuth — ще й лише якщо людина дозволила це у вікні «Дозволити» (токен ставить `oauth_personal`)."""
        if self.oauth_client_id and not getattr(self, 'oauth_personal', False):
            return False
        return bool(self.private and self.owner_id and self.agent_user_id == self.owner_id)

    @property
    def is_authenticated(self):
        return True

    @property
    def is_anonymous(self):
        return False


class OAuthClient(models.Model):
    """🔌 Програма, що підключається до MCP через OAuth (Claude.ai, Claude Code, ChatGPT…). Реєструється сама
    (RFC 7591, api/oauth.py); доступ дає людина у вікні «Дозволити» — кожне підключення стає 🔒 ключем API."""
    client_id = models.CharField('ID програми', max_length=64, unique=True, editable=False)
    secret_hash = models.CharField(max_length=64, blank=True, default='', editable=False)
    name = models.CharField('Назва (як програма себе назвала)', max_length=100)
    redirect_uris = models.JSONField('Адреси повернення', default=list)
    client_uri = models.CharField('Сайт програми', max_length=300, blank=True, default='')
    created_at = models.DateTimeField('Зареєстровано', auto_now_add=True)
    created_ip = models.CharField('З адреси', max_length=45, blank=True, default='')

    class Meta:
        verbose_name = '🔌 Програма OAuth (MCP)'
        verbose_name_plural = '🔌 Програми OAuth (MCP)'
        ordering = ['-created_at']

    def __str__(self):
        return self.name


class OAuthToken(models.Model):
    """Код дозволу, токен доступу й токен оновлення OAuth (api/oauth.py) — у базі лише SHA-256."""
    CODE, ACCESS, REFRESH = 'code', 'access', 'refresh'
    KINDS = [(CODE, 'Код дозволу'), (ACCESS, 'Токен доступу'), (REFRESH, 'Токен оновлення')]
    kind = models.CharField(max_length=8, choices=KINDS)
    token_hash = models.CharField(max_length=64, unique=True)
    client = models.ForeignKey(OAuthClient, on_delete=models.CASCADE, related_name='tokens')
    user = models.ForeignKey('auth.User', on_delete=models.CASCADE, related_name='+')
    api_key = models.ForeignKey(APIKey, null=True, blank=True, on_delete=models.CASCADE, related_name='oauth_tokens')
    scopes = models.JSONField(default=list)
    personal = models.BooleanField(default=False)          # дозволено пошту, календар, робочий час
    redirect_uri = models.CharField(max_length=500, blank=True, default='')
    code_challenge = models.CharField(max_length=128, blank=True, default='')
    resource = models.CharField(max_length=300, blank=True, default='')
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)  # код і токен оновлення — одноразові
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Токен OAuth'
        verbose_name_plural = 'Токени OAuth'


def _webhook_secret():
    return "whsec_" + secrets.token_hex(24)


class Webhook(models.Model):
    """Підписка зовнішньої системи (магазину) на події Minerva."""
    name       = models.CharField('Назва', max_length=100)
    url        = models.URLField('URL отримувача', max_length=500,
                                 help_text='HTTPS-адреса, куди Minerva надсилатиме POST з подією')
    secret     = models.CharField('Секрет підпису', max_length=80, default=_webhook_secret,
                                  help_text='Використовується для HMAC-SHA256 підпису (X-Minerva-Signature)')
    events     = models.JSONField('Події', default=list, blank=True,
                                  help_text='Порожньо = всі події')
    order_sources = models.CharField(
        'Тільки джерела замовлень', max_length=255, blank=True, default='',
        help_text='Через кому, напр.: webshop. Порожньо = замовлення з усіх джерел. '
                  'Стосується order.* і shipment.*',
    )
    is_active  = models.BooleanField('Активний', default=True)
    api_key    = models.ForeignKey(APIKey, on_delete=models.CASCADE, null=True, blank=True,
                                   related_name='webhooks', verbose_name='Створено ключем',
                                   help_text='Заповнюється, якщо вебхук зареєстровано через API')
    created_at = models.DateTimeField(auto_now_add=True)
    last_delivery_at     = models.DateTimeField('Остання доставка', null=True, blank=True)
    last_status_code     = models.PositiveSmallIntegerField('Останній HTTP-код', null=True, blank=True)
    consecutive_failures = models.PositiveIntegerField('Невдач поспіль', default=0)

    class Meta:
        verbose_name = 'Вебхук'
        verbose_name_plural = 'Вебхуки'
        ordering = ['name']

    def __str__(self):
        return self.name

    def wants(self, event, source=None):
        if not self.is_active:
            return False
        if self.events and event not in self.events and event != 'ping':
            return False
        if event in EXPLICIT_EVENTS and event not in (self.events or []):
            return False
        if source is not None and self.order_sources.strip():
            allowed = {s.strip() for s in self.order_sources.split(',') if s.strip()}
            return source in allowed
        return True


class WebhookDelivery(models.Model):
    """Одна спроба доставки події (з повторами)."""
    PENDING, SUCCESS, FAILED = 'pending', 'success', 'failed'
    STATUS_CHOICES = [(PENDING, 'Очікує'), (SUCCESS, 'Доставлено'), (FAILED, 'Помилка')]

    id         = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    webhook    = models.ForeignKey(Webhook, on_delete=models.CASCADE, related_name='deliveries')
    event      = models.CharField('Подія', max_length=50)
    payload    = models.JSONField('Дані')
    status     = models.CharField('Статус', max_length=10, choices=STATUS_CHOICES, default=PENDING)
    attempts   = models.PositiveSmallIntegerField('Спроб', default=0)
    response_code = models.PositiveSmallIntegerField('HTTP-код', null=True, blank=True)
    response_body = models.TextField('Відповідь / помилка', blank=True, default='')
    next_attempt_at = models.DateTimeField('Наступна спроба', default=timezone.now)
    created_at   = models.DateTimeField('Створено', auto_now_add=True)
    delivered_at = models.DateTimeField('Доставлено', null=True, blank=True)

    class Meta:
        verbose_name = 'Доставка вебхука'
        verbose_name_plural = 'Журнал вебхуків'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', 'next_attempt_at'])]

    def __str__(self):
        return f"{self.event} → {self.webhook}"


class APIRequestLog(models.Model):
    """Журнал запитів до /api/v1/: який ключ, з якої адреси, що робив, чим відповіли (api/key_limits.record)."""
    created_at = models.DateTimeField('Коли', auto_now_add=True, db_index=True)
    key = models.ForeignKey(APIKey, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name='request_logs', verbose_name='Ключ')
    key_name = models.CharField('Назва ключа', max_length=100, blank=True, default='')
    key_hint = models.CharField('Невідомий ключ', max_length=20, blank=True, default='',
                                help_text='Початок і кінець ключа, з яким не пустили')
    ip = models.GenericIPAddressField('IP-адреса', null=True, blank=True, db_index=True)
    method = models.CharField('Метод', max_length=8)
    path = models.CharField('Адреса', max_length=300)
    query = models.CharField('Параметри', max_length=500, blank=True, default='')
    view = models.CharField('Дія', max_length=100, blank=True, default='')
    scope = models.CharField('Право', max_length=40, blank=True, default='')
    status = models.PositiveSmallIntegerField('Відповідь', db_index=True)
    code = models.CharField('Код помилки', max_length=50, blank=True, default='')
    items = models.PositiveIntegerField('Записів', null=True, blank=True)
    objects_text = models.CharField('Артикули / номери', max_length=300, blank=True, default='')
    object_ids = models.JSONField(
        'Усі записи відповіді', default=list, blank=True,
        help_text='«sku:AMP-100», «order_number:WS-1001», «code:PO-12», «id:5» — кожен запис, який ключ отримав '
                  '(до 2000; більше — лише кількість у «Записів»)')
    result = models.JSONField(
        'Що змінилось', null=True, blank=True,
        help_text='Для POST / PATCH / PUT / DELETE: назви полів тіла запиту (без значень) і що відповіла Minerva — '
                  'номер, статус, рух складу')
    note = models.CharField('Примітка', max_length=300, blank=True, default='')
    duration_ms = models.PositiveIntegerField('мс', default=0)
    user_agent = models.CharField('Програма', max_length=200, blank=True, default='')

    class Meta:
        verbose_name = 'Запит API'
        verbose_name_plural = '📜 Журнал API'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['key', '-created_at'], name='api_log_key_time')]

    def __str__(self):
        return f'{self.method} {self.path} → {self.status}'
