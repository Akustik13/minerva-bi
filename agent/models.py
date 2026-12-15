"""🤖 Агент Minerva — доручення («на такі листи відповідай так»), завдання («знайди й внеси …») і журнал.

Логіка — agent/mail.py (листи), agent/tasks.py + agent/tools.py (завдання), рівні ризику дій — agent/risk.py.
Доручення належить скриньці (пошта — лише власника), завдання — людині, що його дала: бачить і змінює лише вона.
"""
import datetime

from django.conf import settings
from django.db import models


TASK_MODELS = [
    ('claude-opus-5-5', 'Claude Opus 5.5 — найточніше · $4 / $20 за 1 млн токенів'),
    ('claude-sonnet-5-5', 'Claude Sonnet 5.5 — швидко й якісно · $2 / $10'),
    ('claude-haiku-5-5', 'Claude Haiku 5.5 — найдешевше · $0.10 / $0.50'),
]
DEFAULT_MODEL = 'claude-haiku-5-5'      # за замовчуванням — найдешевша; для складних даташитів людина вибирає Opus


class AgentRule(models.Model):
    """Доручення агенту на нові листи скриньки, що підходять під умови. Вид mail_reply — відповідь за інструкцією
    (чернетка або, якщо дозволено, надіслати самому); mail_task — 🧩 завдання агенту з кожного такого листа
    (трек-номер у замовлення, закупівля з листа постачальника …): пропозиції застосовуєте ви ✓, а з auto_apply
    трек-номер і кур’єра в порожнє поле замовлення та трек-номер посилки закупівлі агент вносить сам."""
    MAIL_REPLY, MAIL_TASK, MAIL_CUSTOMER, MAIL_FORWARD = 'mail_reply', 'mail_task', 'mail_customer', 'mail_forward'
    MAIL_MARK = 'mail_mark'
    KINDS = [(MAIL_REPLY, '✉️ Відповідати на такі листи'),
             (MAIL_CUSTOMER, '📨 Писати клієнту замовлення (трек-номер з листа)'),
             (MAIL_FORWARD, '📤 Пересилати такі листи (з вкладеннями, без AI)'),
             (MAIL_MARK, '❗ Позначати такі листи важливими (без AI)'),
             (MAIL_TASK, '🧩 Завдання агенту з кожного такого листа')]
    IMPORTANCE = [('important', '❗ Важливо'), ('urgent', '‼️ Дуже важливо')]
    NO_INSTRUCTION = (MAIL_MARK,)          # інструкція необов’язкова: лише примітка в повідомленні
    DRAFT, SEND = 'draft', 'send'
    MODES = [(DRAFT, '📝 Лише чернетка — ви перевіряєте й надсилаєте'),
             (SEND, '✉️ Надсилати самому — через кілька хвилин, можна скасувати')]

    kind = models.CharField('Що робить', max_length=20, choices=KINDS, default=MAIL_REPLY)
    name = models.CharField('Назва', max_length=200)
    enabled = models.BooleanField('Увімкнено', default=True)
    account = models.ForeignKey('email_assistant.EmailAccount', on_delete=models.CASCADE,
                                related_name='agent_rules', verbose_name='Скринька')
    senders = models.TextField(
        'Від кого', blank=True, default='',
        help_text='По одному в рядку: адреса (anna@firma.de), @домен (з піддоменами) або частина домену. '
                  'Підходить будь-який рядок.')
    subject_words = models.TextField(
        'Тема містить', blank=True, default='',
        help_text='По одному в рядку; підходить будь-який (без різниці великі / малі літери).')
    body_words = models.TextField(
        'Текст листа містить', blank=True, default='',
        help_text='По одному в рядку, лише новий текст листа (без цитати); підходить будь-який.')
    category = models.ForeignKey('email_assistant.MailCategory', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='+', verbose_name='Своя категорія листа')
    instruction = models.TextField(
        'Що робити — інструкція агенту', blank=True, default='',
        help_text='Відповідь: що написати, чим підтвердити, коли не відповідати (факти — лише з Minerva й листа, '
                  'чого немає — [уточнити] і чернетка). Завдання: що зробити з листом — напр. «знайди номер '
                  'замовлення й трек-номер і внеси трек-номер у замовлення».')
    auto_apply = models.BooleanField(
        '✓ Трек-номер вносити самому', default=False,
        help_text='Лише «🧩 Завдання агенту»: трек-номер і кур’єра — у замовлення, де поле ще порожнє, і трек-номер '
                  'посилки до наявної закупівлі. Решту пропозицій (статус, нова закупівля, прихід…) застосовуєте ви ✓.')
    auto_purchase = models.BooleanField(
        '✓ Закупівлю вносити самому', default=False,
        help_text='Лише «🧩 Завдання агенту»: нову закупівлю (PO) з листа постачальника — одразу, без ✓, якщо закупівлі '
                  'з тим самим трек-номером чи номером замовлення постачальника ще немає. У звіті — що внесено, з '
                  'посиланням; виправити можна в самій закупівлі.')
    task_model = models.CharField('Модель AI завдання', max_length=40, choices=TASK_MODELS, default=DEFAULT_MODEL)
    task_budget_usd = models.DecimalField('Найбільше на одне завдання, $', max_digits=6, decimal_places=2,
                                          default=0.5)
    # 🔔 Звіт про зроблене — «🧩 Завдання агенту» (agent/notify.py `rule_report`)
    REPORT_RESULT, REPORT_ALWAYS = 'result', 'always'
    REPORT_WHEN = [(REPORT_RESULT, 'коли є що: пропозиції, внесене самому або помилка'),
                   (REPORT_ALWAYS, 'після кожного листа — і коли агент нічого не знайшов')]
    report_email = models.BooleanField('✉️ Звіт на пошту', default=True)
    report_telegram = models.BooleanField('💬 Звіт у Telegram', default=True)
    report_to = models.TextField(
        'Кому звіт (пошта)', blank=True, default='',
        help_text='Адреси по одній у рядку або через кому. Порожньо — вам (email з профілю, інакше ваша скринька).')
    report_chats = models.TextField(
        'Telegram-чати звіту', blank=True, default='',
        help_text='Chat ID по одному в рядку: особистий чат людини з ботом або група, куди доданий бот. Порожньо — ваш '
                  'Telegram ID з «Мої налаштування». Бот — «Налаштування → Сповіщення».')
    report_when = models.CharField('Коли надсилати звіт', max_length=10, choices=REPORT_WHEN, default=REPORT_RESULT)
    mode = models.CharField('Режим', max_length=10, choices=MODES, default=DRAFT)
    forward_to = models.TextField(
        'Кому переслати', blank=True, default='',
        help_text='«📤 Пересилати такі листи»: адреси по одній у рядку (або через кому). Над пересланим листом — '
                  'текст з «Що робити», вкладення — усі (без логотипів підпису).')
    cc = models.TextField(
        'Копія (CC)', blank=True, default='',
        help_text='Адреси по одній у рядку (або через кому) — у копію кожного листа агента: відповіді й листа клієнту.')
    SIGN_FULL, SIGN_LINE, SIGN_OFF = 'signature', 'line', 'off'
    SIGNS = [(SIGN_FULL, '✍️ Підпис AI-помічника — ім’я, чий помічник, фірма, як зв’язатися з вами'),
             (SIGN_LINE, 'Лише рядок наприкінці «Цей лист написав наш AI-помічник»'),
             (SIGN_OFF, 'Без позначки — лист як від вас')]
    ai_sign = models.CharField(
        '🤖 Підпис AI-помічника в листі', max_length=10, choices=SIGNS, default=SIGN_FULL,
        help_text='Відповіді й листи клієнту замовлення: отримувач бачить, що лист написав ваш AI-помічник. Підпис — '
                  'мовою листа, після тексту; підпис скриньки (ваше ім’я, фірма, адреса) — під ним, як завжди.')
    ai_sign_name = models.CharField('Ім’я AI-помічника', max_length=60, blank=True, default='Minerva')
    ai_sign_text = models.TextField(
        'Свій текст підпису', blank=True, default='',
        help_text='Порожньо — стандартний мовою листа (німецька, англійська, українська). Свій — однаковий для всіх '
                  'листів; можна вставити {assistant} (ім’я помічника), {owner} (ваше ім’я), {company} (фірма).')
    REPEAT_NEVER = 999
    REPEAT = [(0, 'на кожен новий такий лист'), (1, 'не частіше ніж раз на день'), (3, 'не частіше ніж раз на 3 дні'),
              (7, 'не частіше ніж раз на тиждень'), (14, 'не частіше ніж раз на 14 днів'),
              (REPEAT_NEVER, 'не писати вдруге')]
    repeat_days = models.PositiveSmallIntegerField(
        '🔁 Повторно про те саме замовлення', choices=REPEAT, default=1,
        help_text='«📨 Писати клієнту замовлення»: прийшов новий такий лист (UPS «Reminder», «Final Reminder»), а '
                  'клієнту про це замовлення вже писали — агент пише ще раз як повторне нагадування (знає дату й текст '
                  'попереднього листа). Чернетка, яку ви ще не надіслали, — друга не створюється.')
    importance = models.CharField(
        'Позначка', max_length=10, choices=IMPORTANCE, default='important',
        help_text='«❗ Позначати такі листи»: ❗ Важливо або ‼️ Дуже важливо — у списку листів і в папці «⭐ Важливі». '
                  'Позначку, яку ви змінили вручну, доручення не перебиває.')
    notify = models.BooleanField(
        '🔔 Одразу повідомити мене', default=False,
        help_text='«❗ Позначати такі листи»: щойно такий лист прийде — лист і Telegram власнику скриньки (тема, від '
                  'кого, початок тексту, примітка з «Що робити»).')
    # ❗ / 📬 / ⏰ — як галочки форми «Написати» (email_assistant/followups.py): у чернетку й запланований лист агента
    REMIND_DAYS = [(0, '— не нагадувати'), (1, '1 день'), (2, '2 дні'), (3, '3 дні'), (5, '5 днів'), (7, '7 днів'),
                   (14, '14 днів')]
    REMIND_UNTIL = [('reaction', 'немає ні підтвердження прочитання, ні відповіді'), ('reply', 'немає відповіді')]
    opt_important = models.BooleanField(
        '❗ Важливо', default=False,
        help_text='Листи агента (відповідь, клієнту замовлення, пересилання) — з позначкою «важливо» для отримувача.')
    opt_receipt = models.BooleanField(
        '📬 Запит на прочитання', default=False,
        help_text='Листи агента просять підтвердження прочитання; коли воно прийде — «📬 прочитано» біля листа.')
    remind_days = models.PositiveSmallIntegerField(
        '⏰ Нагадати, якщо немає реакції через', default=0, choices=REMIND_DAYS,
        help_text='Немає реакції за стільки днів після відправки — лист і Telegram вам: потрібне ручне втручання. '
                  'Як «⏰ Нагадати, якщо немає реакції» у «Написати».')
    remind_until = models.CharField('Нагадати, якщо', max_length=10, choices=REMIND_UNTIL, default='reaction')
    send_delay_minutes = models.PositiveSmallIntegerField(
        'Надсилати через, хв', default=15,
        help_text='Режим «Надсилати самому»: лист стає в «⏳ Заплановані», до відправки можна скасувати.')
    daily_limit = models.PositiveSmallIntegerField(
        'Найбільше листів на день', default=20,
        help_text='Відповідь: понад це — лише чернетки (режим «Надсилати самому»). Завдання: понад це за день — '
                  'листи пропускаються.')
    example_message = models.ForeignKey('email_assistant.EmailMessage', null=True, blank=True,
                                        on_delete=models.SET_NULL, related_name='+',
                                        verbose_name='Створено з листа')
    seen_pk = models.BigIntegerField(
        default=0, help_text='Листи скриньки з більшим номером агент ще не перевіряв (раніші — не чіпає)')
    streak = models.PositiveIntegerField(
        'Поспіль без змін', default=0,
        help_text='Скільки чернеток агента поспіль ви надіслали без правок (скидається правкою чи видаленням)')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+', verbose_name='Створив')
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Змінено', auto_now=True)

    class Meta:
        verbose_name = 'Доручення агента'
        verbose_name_plural = '🤖 Доручення агента'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    def lines(self, field) -> list:
        return [ln.strip().lower() for ln in (getattr(self, field) or '').splitlines() if ln.strip()]

    @property
    def has_conditions(self) -> bool:
        return bool(self.lines('senders') or self.lines('subject_words') or self.lines('body_words')
                    or self.category_id)


class AgentRun(models.Model):
    """Один лист за одним дорученням: що агент вирішив і зробив, а потім — що зробили ви з його чернеткою."""
    QUEUED, RUNNING, DRAFTED, SCHEDULED, SKIPPED, FAILED = 'queued', 'running', 'drafted', 'scheduled', 'skipped', 'failed'
    TASKED, MARKED = 'tasked', 'marked'
    STATUSES = [
        (QUEUED, '⏳ У черзі'),
        (RUNNING, '⚙️ Готує'),
        (DRAFTED, '📝 Чернетка готова'),
        (SCHEDULED, '✉️ Заплановано надіслати'),
        (TASKED, '🧩 Завдання агенту'),
        (MARKED, '❗ Позначено'),
        (SKIPPED, '↷ Пропущено'),
        (FAILED, '⚠️ Помилка'),
    ]
    SENT_SAME, SENT_EDITED, DISCARDED = 'sent_same', 'sent_edited', 'discarded'
    OUTCOMES = [
        ('', '—'),
        (SENT_SAME, '✓ Надіслано без змін'),
        (SENT_EDITED, '✏️ Надіслано з правками'),
        (DISCARDED, '🗑 Чернетку видалено'),
    ]

    rule = models.ForeignKey(AgentRule, on_delete=models.CASCADE, related_name='runs', verbose_name='Доручення')
    message = models.ForeignKey('email_assistant.EmailMessage', on_delete=models.CASCADE, related_name='agent_runs',
                                verbose_name='Лист')
    status = models.CharField('Стан', max_length=12, choices=STATUSES, default=QUEUED, db_index=True)
    reason = models.CharField('Чому / примітка', max_length=500, blank=True, default='')
    reply = models.TextField('Відповідь агента', blank=True, default='')
    model = models.CharField('Модель', max_length=80, blank=True, default='')
    draft = models.ForeignKey('email_assistant.EmailDraft', null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='+', verbose_name='Чернетка')
    scheduled = models.ForeignKey('email_assistant.ScheduledEmail', null=True, blank=True,
                                  on_delete=models.SET_NULL, related_name='+', verbose_name='Запланований лист')
    task = models.ForeignKey('AgentTask', null=True, blank=True, on_delete=models.SET_NULL,
                             related_name='mail_runs', verbose_name='Завдання агенту')
    order = models.ForeignKey('sales.SalesOrder', null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='+', verbose_name='Замовлення',
                              help_text='«📨 Писати клієнту замовлення»: замовлення, знайдене за трек-номером листа')
    outcome = models.CharField('Що зробили ви', max_length=12, choices=OUTCOMES, blank=True, default='')
    retried_at = models.DateTimeField(
        '↻ Обробити ще раз', null=True, blank=True,
        help_text='Коли людина запустила лист повторно (пропущений чи з помилкою) — тоді й давній лист обробляється')
    created_at = models.DateTimeField('Коли', auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Робота агента'
        verbose_name_plural = '📜 Журнал агента'
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['rule', 'message'], name='agent_run_once_per_mail')]

    def __str__(self):
        return f'{self.rule} · {self.message_id}'


class AgentLetter(models.Model):
    """🤖 Лист, який написав агент і який пішов (Message-ID) — за ним пошта показує «🤖 агент» біля листа:
    у списку, у гілці, у відкритому листі. Записує agent/letters.py, коли лист справді надіслано."""
    SENT, DRAFT, EDITED = 'sent', 'draft', 'edited'
    HOW = [(SENT, 'агент надіслав сам'), (DRAFT, 'чернетку агента ви надіслали без змін'),
           (EDITED, 'чернетку агента ви надіслали зі змінами')]

    account = models.ForeignKey('email_assistant.EmailAccount', on_delete=models.CASCADE, related_name='+',
                                verbose_name='Скринька')
    message_id = models.CharField('Message-ID', max_length=500, blank=True, default='', db_index=True)
    scheduled = models.ForeignKey('email_assistant.ScheduledEmail', null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name='+', verbose_name='Запланований лист',
                                  help_text='Чернетку агента відклали «⏰ Пізніше» — Message-ID з’явиться, коли піде')
    run = models.ForeignKey(AgentRun, null=True, blank=True, on_delete=models.SET_NULL, related_name='letters',
                            verbose_name='Доручення — робота')
    task = models.ForeignKey('AgentTask', null=True, blank=True, on_delete=models.SET_NULL, related_name='letters',
                             verbose_name='Завдання агенту')
    how = models.CharField('Як пішов', max_length=10, choices=HOW, default=SENT)
    created_at = models.DateTimeField('Коли', auto_now_add=True)

    class Meta:
        verbose_name = 'Лист агента'
        verbose_name_plural = 'Листи агента'
        ordering = ['-created_at']

    def __str__(self):
        return self.message_id or f'#{self.pk}'


class AgentSchedule(models.Model):
    """⏰ Регулярне завдання агенту: «щодня о 8:00 перевір, що не відправлено й чому», «зранку — що прийшло в пошту,
    що важливе, що на сьогодні» … За розкладом — нове AgentTask з цією інструкцією, підсумок — звіт листом і в
    Telegram власнику (agent/schedules.py, agent/notify.py)."""
    WEEKDAYS = [(0, 'Пн'), (1, 'Вт'), (2, 'Ср'), (3, 'Чт'), (4, 'Пт'), (5, 'Сб'), (6, 'Нд')]

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='agent_schedules',
                              verbose_name='Чиє')
    name = models.CharField('Назва', max_length=200)
    enabled = models.BooleanField('Увімкнено', default=True)
    instruction = models.TextField(
        'Що зробити й про що звітувати',
        help_text='Своїми словами, як завдання агенту. Агент виконує його за розкладом і надсилає вам підсумок — звіт.')
    time = models.TimeField('О котрій', default=datetime.time(8, 0), help_text='За часом Берліна.')
    days = models.JSONField('Дні тижня', default=list, blank=True,
                            help_text='0 — понеділок … 6 — неділя; порожньо — щодня.')
    model = models.CharField('Модель AI', max_length=40, choices=TASK_MODELS, default=DEFAULT_MODEL)
    budget_usd = models.DecimalField('Найбільше на один запуск, $', max_digits=6, decimal_places=2, default=0.3)
    notify_email = models.BooleanField('✉️ Звіт на пошту', default=True)
    notify_telegram = models.BooleanField(
        '💬 Звіт у Telegram', default=True,
        help_text='На Telegram ID з «Мої налаштування» (бот — «Налаштування → Сповіщення»).')
    last_run_at = models.DateTimeField('Останній запуск', null=True, blank=True)
    created_at = models.DateTimeField('Створено', auto_now_add=True)

    class Meta:
        verbose_name = 'Регулярне завдання агенту'
        verbose_name_plural = '⏰ Регулярні завдання агенту'
        ordering = ['time', 'name']

    def __str__(self):
        return self.name


class AgentTask(models.Model):
    """Завдання агенту словами людини: «знайди вагу в даташитах і внеси», «знайди даташити й надішли на …».
    Агент читає товари й даташити (agent/tools.py) і лише ПРОПОНУЄ зміни (AgentProposal) — застосовує людина."""
    QUEUED, RUNNING, REVIEW, DONE, FAILED, CANCELLED = 'queued', 'running', 'review', 'done', 'failed', 'cancelled'
    STATUSES = [
        (QUEUED, '⏳ У черзі'),
        (RUNNING, '⚙️ Агент працює'),
        (REVIEW, '👀 Чекає вашої перевірки'),
        (DONE, '✅ Готово'),
        (FAILED, '⚠️ Помилка'),
        (CANCELLED, '✕ Зупинено'),
    ]
    MODELS = TASK_MODELS

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='agent_tasks',
                              verbose_name='Хто дав завдання')
    title = models.CharField('Завдання', max_length=200)
    instruction = models.TextField('Що зробити')
    mail_to = models.TextField(
        'Кому надсилати листи', blank=True, default='',
        help_text='Необов’язково. Якщо завдання — написати лист: адреси по одній у рядку або через кому. Агент пише саме '
                  'їм (лист — лише на адреси звідси або з тексту завдання); ви перевіряєте й надсилаєте.')
    mail_cc = models.TextField(
        'Копія (CC)', blank=True, default='',
        help_text='Необов’язково: адреси в копію кожного листа завдання (на сторінці перевірки можна змінити).')
    schedule = models.ForeignKey('AgentSchedule', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='tasks', verbose_name='Регулярне завдання',
                                 help_text='Запуск регулярного завдання за розкладом — звіт іде вам листом і в Telegram')
    quiet = models.BooleanField('🔕 Без повідомлень', default=False,
                                help_text='Пробний запуск («🧪 Спробувати без звіту»): результат — лише на сторінці '
                                          'завдання, звіт нікуди не надсилається')
    products = models.ManyToManyField('inventory.Product', blank=True, related_name='+', verbose_name='Товари')
    message = models.ForeignKey('email_assistant.EmailMessage', null=True, blank=True, on_delete=models.SET_NULL,
                                related_name='agent_tasks', verbose_name='Лист',
                                help_text='Завдання з листа: агент читає цей лист і його вкладення (лише своя скринька)')
    api_key = models.ForeignKey('api.APIKey', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
                                verbose_name='Ключ API (MCP)',
                                help_text='Пропозиції зовнішнього агента через MCP (agent/mcp.py)')
    mcp_session = models.CharField(max_length=80, blank=True, default='', db_index=True,
                                   help_text='Сесія MCP (Mcp-Session-Id) або «day:<дата>» без сесії')
    each_product = models.BooleanField(
        'Окремо для кожного товару', default=False,
        help_text='Агент проходить вибрані товари по одному (для сотень товарів). Лист у цьому режимі не готує.')
    web = models.BooleanField('Можна шукати в інтернеті', default=False,
                              help_text='Пошук на сайтах виробників, коли в Minerva даних немає (дорожче).')
    model = models.CharField('Модель AI', max_length=40, choices=MODELS, default=DEFAULT_MODEL)
    budget_usd = models.DecimalField('Найбільше витратити, $', max_digits=8, decimal_places=2, default=2,
                                     help_text='Досягнуто — агент зупиняється, знайдене лишається.')
    status = models.CharField('Стан', max_length=12, choices=STATUSES, default=QUEUED, db_index=True)
    done_products = models.JSONField(default=list, blank=True, help_text='pk товарів, які агент уже пройшов')
    summary = models.TextField('Що зробив агент', blank=True, default='')
    error = models.CharField('Помилка', max_length=500, blank=True, default='')
    log = models.JSONField(default=list, blank=True, help_text='Кроки агента: [{at, text}]')
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    web_searches = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField('Витрачено, $', max_digits=8, decimal_places=4, default=0)
    attempts = models.PositiveSmallIntegerField(default=0, help_text='Скільки разів роботу продовжено після перерви')
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Завдання агенту'
        verbose_name_plural = '🤖 Завдання агенту'
        ordering = ['-created_at']

    def __str__(self):
        return self.title


class AgentProposal(models.Model):
    """Що агент пропонує змінити: поле товару, технічний параметр або лист. Застосовує лише людина (✓)."""
    FIELD, ATTRIBUTE, MAIL = 'field', 'attribute', 'mail'
    STOCK_IN, PRODUCT, EVENT = 'stock_in', 'product', 'event'
    SHOP, DK_PRICES, DK_LEAD = 'shop', 'dk_prices', 'dk_lead'
    SHIPMENT, ORDER = 'shipment', 'order'
    PURCHASE, PARCEL = 'purchase', 'parcel'
    OFFER = 'offer'
    CRM_NOTE, MOMENT, WORKTIME, DK_REPLY = 'crm_note', 'moment', 'worktime', 'dk_reply'   # agent/toolsets.py
    PACKAGING, PACK_MERGE = 'packaging', 'pack_merge'                                     # agent/tools_packaging.py
    RFQ = 'rfq'                                       # agent/tools_rfq.py, tools_rfq_mail.py — дія в data.action
    FILE = 'file'                                     # agent/tools_files.py — 📎 файл до замовлення / проєкту / клієнта
    SUPPLIER, CARD = 'supplier', 'card'               # agent/tools_suppliers.py, tools_cards.py — дія в data.action
    PROJECT = 'project'                               # agent/tools_projects_manage.py — дія в data.action
    MOUSER = 'mouser'                                 # agent/tools_mouser.py — оцінка BOM, кошик, замовлення Mouser
    JLC = 'jlcpcb'                                    # agent/tools_jlc.py — чернетка JLCPCB, деталі, «Звідки», порівняння
    PNUMBER = 'pnumber'                               # agent/tools_numbers.py — взяти / змінити номер продукції
    KINDS = [(FIELD, 'Поле товару'), (ATTRIBUTE, 'Технічний параметр'), (MAIL, 'Лист'),
             (STOCK_IN, '📦 Прихід на склад'), (PRODUCT, '🆕 Новий товар'), (EVENT, '📅 Подія в календарі'),
             (SHOP, '🏪 Інтернет-магазин'), (DK_PRICES, '💲 Ціни на DigiKey'), (DK_LEAD, '⏱ Строк на DigiKey'),
             (SHIPMENT, '🚚 Чернетка відправлення'), (ORDER, '🧾 Зміна замовлення'),
             (PURCHASE, '🛒 Закупівля'), (PARCEL, '📥 Посилка до нас'), (OFFER, '📝 Чернетка Angebot'),
             (CRM_NOTE, '👤 Нотатка клієнту CRM'), (MOMENT, '📌 Момент проєкту'),
             (WORKTIME, '⏱ Час в askDANTE'), (DK_REPLY, '💬 Відповідь покупцю DigiKey'),
             (PACKAGING, '📦 Коробка'), (PACK_MERGE, '📦 Злити коробки'), (RFQ, '📨 Запит постачальникам'),
             (FILE, '📎 Файл у Minerva'), (SUPPLIER, '🏭 Постачальник'), (CARD, '🪪 Візитка / флаєр'),
             (PROJECT, '📁 Проєкт'), (MOUSER, '🧮 Mouser · BOM'), (JLC, '🧭 JLCPCB'),
             (PNUMBER, '🔢 Номер продукції')]
    PENDING, APPLIED, REJECTED, FAILED = 'pending', 'applied', 'rejected', 'failed'
    STATUSES = [(PENDING, '👀 Чекає'), (APPLIED, '✓ Застосовано'), (REJECTED, '✕ Відхилено'),
                (FAILED, '⚠️ Не вдалося')]

    task = models.ForeignKey(AgentTask, on_delete=models.CASCADE, related_name='proposals', verbose_name='Завдання')
    kind = models.CharField('Що', max_length=10, choices=KINDS)
    product = models.ForeignKey('inventory.Product', null=True, blank=True, on_delete=models.CASCADE,
                                related_name='+', verbose_name='Товар')
    field = models.CharField('Поле / параметр', max_length=200, blank=True, default='')
    old_value = models.TextField('Було', blank=True, default='')
    new_value = models.TextField('Стане', blank=True, default='')
    evidence = models.TextField('Підстава (цитата)', blank=True, default='')
    source = models.CharField('Звідки', max_length=500, blank=True, default='')
    confidence = models.CharField('Впевненість', max_length=10, blank=True, default='')
    mail_to = models.CharField('Кому', max_length=500, blank=True, default='')
    mail_subject = models.CharField('Тема', max_length=500, blank=True, default='')
    mail_body = models.TextField('Текст листа', blank=True, default='')
    mail_attach = models.JSONField(default=list, blank=True, help_text='Артикули, чиї даташити додати до листа')
    data = models.JSONField(default=dict, blank=True,
                            help_text='Прихід: {sku, qty, location, reference}; новий товар: {sku, name, manufacturer, '
                                      'category}; подія: {title, type, start, end, all_day, description}')
    status = models.CharField('Стан', max_length=10, choices=STATUSES, default=PENDING, db_index=True)
    error = models.CharField('Помилка', max_length=500, blank=True, default='')
    result_url = models.CharField(max_length=300, blank=True, default='', help_text='Чернетка / запланований лист')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Пропозиція агента'
        verbose_name_plural = 'Пропозиції агента'
        ordering = ['product__sku', 'pk']

    def __str__(self):
        return f'{self.get_kind_display()}: {self.field or self.mail_subject}'


def _agent_file_path(instance, filename):
    """MEDIA_ROOT/agent_files/<uuid>/<назва> — /media/ цю теку не віддає нікому (tabele/media.py NOBODY): файл бачить
    лише власник через agent/files.py (MCP, REST API, сторінка перевірки)."""
    import uuid
    from email_assistant.attachments import safe_name
    return f'agent_files/{uuid.uuid4().hex}/{safe_name(filename)}'


class AgentFile(models.Model):
    """📎 Файл, який зовнішній агент (MCP / REST API) передав у Minerva — вкласти в лист, покласти до замовлення,
    проєкту чи клієнта. Посилання для агента — «upload:<pk>»; бачить і використовує лише власник (людина ключа).
    Лежить `KEEP_DAYS` (agent/files.py), пропозиція з ним подовжує строк; потім cron agent_runs прибирає."""
    MCP, API, LINK, URL = 'mcp', 'api', 'link', 'url'
    SOURCES = [(MCP, 'MCP (інструмент upload_file)'), (API, 'REST API'), (LINK, 'Посилання для вивантаження'),
               (URL, 'З адреси в інтернеті')]

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+',
                              verbose_name='Чий файл')
    api_key = models.ForeignKey('api.APIKey', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
                                verbose_name='Ключ API')
    name = models.CharField('Назва', max_length=255)
    content_type = models.CharField('Тип', max_length=100, blank=True, default='')
    size = models.PositiveIntegerField('Розмір, байт', default=0)
    sha256 = models.CharField(max_length=64, blank=True, default='')
    file = models.FileField(upload_to=_agent_file_path, max_length=300)
    source = models.CharField('Звідки', max_length=8, choices=SOURCES, default=MCP)
    url = models.CharField('Адреса', max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField('Прибрати після', db_index=True)

    class Meta:
        verbose_name = 'Файл від агента'
        verbose_name_plural = 'Файли від агента'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    @property
    def ref(self) -> str:
        return f'upload:{self.pk}'
