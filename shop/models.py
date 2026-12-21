"""
Інтернет-магазини: кілька магазинів (сайт, маркетплейс …), у кожного свій асортимент і ціни.

  Shop         — магазин; slug = джерело замовлень (SalesOrder.source); ключ API прив'язується до магазину
  ShopListing  — товар у конкретному магазині: видимість + ціна (порожньо = «Ціна продажу» товару)
  ShopPriceTier— ступінь ціни позиції за кількістю (як на DigiKey: від 10 / 100 … шт.)
  ShopSettings — шаблон ступенів, націнка, округлення (спільні для всіх магазинів)
  ShopCustomer — акаунт покупця (особистий кабінет на сайті) + токени листів, сесії
  ShopOrder    — замовлення з сайту: акаунт покупця, ставка ПДВ, платіжна адреса
  ShopPayment  — онлайн-оплата замовлення (Stripe Checkout): сесія, PaymentIntent, статус
  ProductMedia — фото / даташит товару для сайту: звідки взято (URL → файл Minerva), перевірена копія
  ShopMediaSite— що з цих файлів уже зберіг у себе сайт магазину (звіт сайту)
"""
import uuid
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from inventory.models import Product

DEFAULT_PRICE_BREAKS = [
    {"min_qty": 10, "discount": 5},
    {"min_qty": 25, "discount": 8},
    {"min_qty": 100, "discount": 12},
    {"min_qty": 250, "discount": 15},
    {"min_qty": 500, "discount": 18},
    {"min_qty": 1000, "discount": 22},
]


class ShopSettings(models.Model):
    """Налаштування цін — синглтон (pk=1)."""

    class Rounding(models.TextChoices):
        NONE   = "none", "Без округлення"
        CENT   = "0.01", "До 0,01"
        FIVE   = "0.05", "До 0,05"
        TEN    = "0.10", "До 0,10"
        HALF   = "0.50", "До 0,50"
        WHOLE  = "1.00", "До 1,00"
        NINETY = "x.90", "Закінчення ,90"
        NINE9  = "x.99", "Закінчення ,99"

    price_breaks = models.JSONField(
        "Шаблон ступенів цін", default=list, blank=True,
        help_text='Знижка від базової ціни (1 шт.) за кількістю, напр. '
                  '[{"min_qty": 10, "discount": 5}, {"min_qty": 100, "discount": 12}]',
    )
    default_markup = models.DecimalField(
        "Націнка за замовчуванням, %", max_digits=7, decimal_places=2, default=Decimal("100"),
        help_text="Для дії «Ціна = закупівля + націнка». 100 % = закупівельна ціна × 2.",
    )
    rounding = models.CharField("Округлення цін", max_length=8, choices=Rounding.choices,
                                default=Rounding.CENT)
    fx_rates = models.JSONField(
        "Курси валют", default=dict, blank=True,
        help_text='Для базових цін в іншій валюті: скільки одиниць валюти магазину за 1 одиницю, '
                  'напр. {"USD": 0.86} — 1 USD = 0,86 EUR.',
    )
    customer_number_start = models.PositiveIntegerField(
        "Kundennummer — перший номер", default=31728,
        help_text="Перший покупець веб-магазину отримує цей номер, кожен наступний — на одиницю більший. "
                  "Від нього номери документів: PO / OC / CI / PI / PL-<Kundennummer>-001 (shop/numbering.py).")

    class Meta:
        verbose_name = "Налаштування цін магазину"
        verbose_name_plural = "⚙️ Налаштування цін"

    def __str__(self):
        return "Налаштування цін магазину"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get(cls):
        obj, created = cls.objects.get_or_create(pk=1)
        if created and not obj.price_breaks:
            obj.price_breaks = DEFAULT_PRICE_BREAKS
            obj.save(update_fields=["price_breaks"])
        return obj


class Shop(models.Model):
    name = models.CharField("Назва", max_length=100)
    public_name = models.CharField(
        "Назва для покупців", max_length=100, blank=True, default="",
        help_text="Як магазин називається в листах покупцям і на сторінці оплати Stripe, напр. «Sevskiy GmbH». "
                  "Порожньо — «Ім'я відправника», інакше назва вище.",
    )
    slug = models.CharField(
        "Код (джерело замовлень)", max_length=32, unique=True,
        validators=[RegexValidator(r"^[a-z0-9][a-z0-9_-]*$", "Лише латиниця в нижньому регістрі, цифри, - і _")],
        help_text="Записується в замовлення як «Джерело» (напр. webshop) — за ним фільтруються продажі.",
    )
    currency = models.CharField("Валюта", max_length=3, default="EUR")
    is_active = models.BooleanField("Активний", default=True)
    is_default = models.BooleanField(
        "За замовчуванням", default=False,
        help_text="Для ключів API, не прив'язаних до магазину.",
    )
    url = models.URLField("Адреса сайту", blank=True, default="")
    notes = models.TextField("Нотатки", blank=True, default="")
    is_test = models.BooleanField(
        "🧪 Тестовий магазин", default=False,
        help_text="Окрема нумерація: замовлення TEST-PO-0001, документи TEST-OC / CI / PI / PL-0001, акаунти TEST-1 — "
                  "справжні номери й Kundennummern не витрачаються (shop/numbering.py).")
    test_affects_stock = models.BooleanField(
        "Тестові замовлення списують склад", default=False,
        help_text="Вимкнено — замовлення тестового магазину не бронюють і не списують товар і не потрапляють у "
                  "статистику продажів (affects_stock = ні).")
    test_counters = models.JSONField("Лічильники тестової нумерації", default=dict, blank=True,
                                     help_text='{"PO": 3, "OC": 1, "KN": 2} — останній номер кожного виду.')
    media_enabled = models.BooleanField(
        "Сайт отримує фото й даташити з Minerva", default=True,
        help_text="Окремо для кожного магазину; спільний перемикач — «🖼 Фото й даташити».")
    SEARCH_OFF, SEARCH_RULES, SEARCH_AI, SEARCH_RAG, SEARCH_AI_RAG = "off", "rules", "ai", "rag", "ai_rag"
    SEARCH_CHOICES = [
        (SEARCH_OFF, "Вимкнено — звичайний пошук"),
        (SEARCH_RULES, "Розумний пошук + підказки за правилами (без AI, безкоштовно)"),
        (SEARCH_AI, "Розумний пошук + правила + AI-підказки Claude (платно — ключ Anthropic у Minerva)"),
        (SEARCH_RAG, "Розумний пошук + правила + AI-підказки RAG (наш RAG; платно лише з хмарною моделлю в RAG)"),
        (SEARCH_AI_RAG, "Розумний пошук + правила + Claude і RAG разом (для порівняння; блок Claude платний)"),
    ]
    SEARCH_WITH_AI = {SEARCH_AI, SEARCH_AI_RAG}
    SEARCH_WITH_RAG = {SEARCH_RAG, SEARCH_AI_RAG}
    SEARCH_MODELS = [("claude-opus-5-5", "Claude Opus 5.5 — найкраща якість"),
                     ("claude-sonnet-5-5", "Claude Sonnet 5.5 — швидше й дешевше"),
                     ("claude-haiku-5-5", "Claude Haiku 5.5 — найшвидше й найдешевше")]
    search_assist = models.CharField(
        "Підказки в пошуку на сайті", max_length=10, choices=SEARCH_CHOICES, default=SEARCH_OFF,
        help_text="Розумний пошук розпізнає частоту, роз'єм і стандарт у запиті, показує схожі товари, "
                  "підходящі кабелі й «часто купують разом». AI-підказки — ще й рекомендації моделі з каталогу "
                  "магазину; RAG — рекомендації нашого RAG за даташитами (Minerva токенів не витрачає; платно лише "
                  "коли на RAG-ПК вибрано хмарну модель). Будь-який збій — сайт шукає як звичайно.")
    search_ai_model = models.CharField("AI-модель підказок", max_length=40, choices=SEARCH_MODELS,
                                       default="claude-opus-5-5")
    search_ai_daily_limit = models.PositiveIntegerField(
        "AI-підказок на добу (максимум)", default=200,
        help_text="Окремо для AI (Claude) і для RAG. Після ліміту сайт до кінця доби показує лише підказки за "
                  "правилами. Повторні запити — з кешу, у ліміт не входять.")
    search_ai_usage = models.JSONField("Витрати AI-підказок", default=dict, blank=True,
                                       help_text="Лічильники за сьогодні й загалом: виклики, кеш, токени.")
    free_shipping_enabled = models.BooleanField(
        "Безкоштовна доставка", default=False,
        help_text="Доставка безкоштовна, коли сума товарів (нетто) досягає порогу. Діє в регіонах, де це дозволено.",
    )
    free_shipping_threshold = models.DecimalField(
        "Безкоштовно від (нетто)", max_digits=12, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
    )
    # ── Особистий кабінет покупців (shop/accounts.py) ──
    accounts_enabled = models.BooleanField(
        "Особистий кабінет покупців", default=False,
        help_text="Реєстрація, вхід, статус замовлень і кошик у кабінеті на сайті. "
                  "Ключу сайту потрібні права «Акаунти покупців — читання / запис».",
    )
    mail_sender = models.ForeignKey(
        "email_assistant.EmailAccount", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", verbose_name="Відправник листів покупцям",
        help_text="Підтвердження реєстрації, скидання пароля. Порожньо — SMTP сповіщень Minerva "
                  "(Налаштування → Сповіщення). Копія в «Надісланих» не зберігається: у листах одноразові посилання.",
    )
    mail_routes = models.JSONField(
        "З якої скриньки — для інших листів", default=dict, blank=True,
        help_text="Вибирається в таблиці «Що звідки йде»: для «Willkommen» / оплат, команди й сайту — скринька або SMTP "
                  "сповіщень; не вибрано — як «Відправник листів покупцям».",
    )
    mail_from_name = models.CharField("Ім'я відправника", max_length=80, blank=True, default="",
                                      help_text="Напр. «Sevskiy Shop». Порожньо — назва магазину.")
    mail_footer = models.TextField("Підпис листів", blank=True, default="",
                                   help_text="Внизу кожного листа: компанія, адреса, контакти.")
    team_lang = models.CharField("Мова сповіщень команді", max_length=2, default="de",
                                 choices=[("de", "Deutsch"), ("en", "English")],
                                 help_text="«Оплату отримано» тощо — email і Telegram з «Налаштування → Сповіщення».")
    # ── Пошта магазину (shop/mail.py) ──
    mail_reply_to = models.EmailField(
        "Відповіді покупців — на адресу", blank=True, default="",
        help_text="Куди приходять відповіді на листи магазину (Reply-To). Порожньо — на адресу відправника.",
    )
    mail_letters = models.JSONField(
        "Копії листів", default=dict, blank=True,
        help_text="Кому ще йде кожен лист: копія (CC, адресу видно) і прихована копія (BCC; лише "
                  "листи покупцю). Задається в таблиці «Хто що кому шле»; листи з одноразовими посиланнями "
                  "(підтвердження, новий пароль, запрошення) не копіюються.",
    )
    team_emails = models.CharField(
        "Сповіщення команді — на адреси", max_length=1000, blank=True, default="",
        help_text="Через кому. Оплати, нові акаунти покупців, а з «Сайт надсилає листи з цієї ж скриньки» — і нові "
                  "замовлення з сайту. Порожньо — email з «Налаштування → Сповіщення» (замовлення — як на сайті).",
    )
    mail_welcome = models.BooleanField(
        "Лист «Ласкаво просимо» після підтвердження реєстрації", default=True,
        help_text="Також коли покупець уперше задає пароль за запрошенням менеджера.",
    )
    team_notify_registration = models.BooleanField("Команді: новий акаунт покупця", default=False)
    team_notify_telegram = models.BooleanField(
        "Команді — і в Telegram", default=True,
        help_text="Оплата отримана, новий акаунт покупця — ще й повідомленням у Telegram (бот — «Налаштування → "
                  "Сповіщення»).")
    team_telegram = models.CharField(
        "Telegram-чати команди", max_length=300, blank=True, default="",
        help_text="Chat ID через кому (група, канал @назва або особистий чат з ботом). Порожньо — основний чат "
                  "«Налаштування → Сповіщення».")
    # ── Пошта сайту з Minerva (shop/site_mail.py; сайт читає GET /api/v1/shop/site-mail/) ──
    site_mail_managed = models.BooleanField(
        "Сайт надсилає листи з цієї ж скриньки", default=False,
        help_text="Сайт бере SMTP, відправника й «Відповіді покупців» звідси (акаунт пошти вище) замість "
                  "private/contact-config.php і /admin/ → «Пошта». Перевіряє раз на хвилину.",
    )
    site_order_confirmation = models.BooleanField(
        "Сайт надсилає покупцю підтвердження замовлення", default=True,
        help_text="Діє разом з «Сайт надсилає листи з цієї ж скриньки». Сповіщення про нові замовлення з сайту "
                  "тоді йдуть на «Сповіщення команді — на адреси» (порожньо — як налаштовано на сайті).",
    )
    site_mail_reports = models.JSONField(
        "Звіти сайтів про пошту", default=dict, blank=True,
        help_text="{домен: {at, …}} — що в пошті сайту (без пароля), разом із запитом налаштувань.",
    )
    account_links = models.JSONField(
        "Сторінки кабінету на сайті", default=dict, blank=True,
        help_text="Заповнюється автоматично з запитів сайту: {мова: адреса}. Потрібні для листів з адмінки.",
    )
    account_link_error = models.CharField(
        "Відхилена адреса кабінету", max_length=400, blank=True, default="",
        help_text="Остання адреса сторінки кабінету від сайту, яку Minerva не прийняла (інший домен, ніж «Адреса сайту»).",
    )
    # ── Способи оплати на сайті ──
    payment_methods = models.JSONField(
        "Способи оплати на сайті", default=list, blank=True,
        help_text="Що бачить покупець у касі, у цьому порядку (перший — вибраний за замовчуванням): "
                  "prepayment, invoice, cod, stripe. Порожньо — як у налаштуваннях сайту (shop-config.php).",
    )
    # ── Оплачене замовлення → статус (shop/paid_status.py) ──
    paid_order_status = models.CharField(
        "Після оплати — статус замовлення", max_length=20, blank=True, default="processing",
        choices=[("processing", "В обробці"), ("", "Не змінювати")],
        help_text="Щойно замовлення з сайту стало «Оплачено» (Stripe або ви позначили оплату в картці), а статус ще "
                  "«Отримано», Minerva ставить «В обробці». Інші статуси (уже в обробці, відправлено, скасовано) не "
                  "змінюються. Склад не рухається: «Отримано» і «В обробці» тримають товар однаково.",
    )
    SHIPPED_PICKUP, SHIPPED_LABEL = "pickup", "label"
    shipped_on = models.CharField(
        "Коли замовлення стає «Відправлено»", max_length=10, default=SHIPPED_PICKUP,
        choices=[(SHIPPED_PICKUP, "Коли посилка «В дорозі» — перевізник забрав (трекінг) або «✅ Відправлено» "
                                  "вручну (як було)"),
                 (SHIPPED_LABEL, "Одразу, щойно створено етикетку (UPS, DHL, FedEx, Jumingo або трек-номер вручну)")],
        help_text="«Відправлено» бачить і покупець у кабінеті на сайті. Одразу після етикетки: замовлення з "
                  "«Отримано» чи «В обробці» стає «Відправлено» (дата відправлення — сьогодні); частинами — лише коли "
                  "в посилках усе. Склад — за режимом складу (у режимі «при відправці» товар списується тоді ж).",
    )
    # ── 📥 Прийом замовлень — портал сайту /marketplace/ (shop/intake.py) ──
    INTAKE_PORTAL, INTAKE_MINERVA, INTAKE_AUTO = "portal", "minerva", "auto"
    intake_mode = models.CharField(
        "Хто приймає нові замовлення", max_length=10, default=INTAKE_PORTAL,
        choices=[(INTAKE_PORTAL, "Команда в порталі сайту (/marketplace/) — «✓ Прийняти» / «✕ Відхилити», "
                                 "і як завжди в Minerva"),
                 (INTAKE_MINERVA, "Лише в Minerva — портал показує замовлення, але не змінює їх"),
                 (INTAKE_AUTO, "Ніхто — нове замовлення з сайту одразу стає «В обробці»")],
        help_text="Прийняти — замовлення з «Отримано» стає «В обробці» (як на порталі продавця DigiKey: спершу "
                  "підтвердити, потім відправити). Відхилити — «Скасовано» з причиною, товар повертається на склад. "
                  "Хто саме може натиснути — роль у «👥 Доступ до адмінки сайту» (адміністратор, менеджер) і право "
                  "змінювати замовлення в Minerva.",
    )
    intake_hours = models.PositiveSmallIntegerField(
        "Прийняти протягом, год", default=24,
        help_text="Довше — у порталі «⏰ Прострочено прийняття». 0 — без строку.",
    )
    INTAKE_SHIP_PORTAL, INTAKE_SHIP_MINERVA = "portal", "minerva"
    intake_ship = models.CharField(
        "Хто відправляє прийняте", max_length=10, default=INTAKE_SHIP_PORTAL,
        choices=[(INTAKE_SHIP_PORTAL, "Команда в порталі — «🚚 Відправлено» з трек-номером (і склад у Minerva, "
                                      "як завжди)"),
                 (INTAKE_SHIP_MINERVA, "Лише склад у Minerva (етикетки UPS / DHL, «📦 Відправка сьогодні») — "
                                       "портал показує трек-номер")],
    )
    intake_ship_mail = models.BooleanField(
        "Лист покупцю з трек-номером після «🚚 Відправлено» в порталі", default=True,
        help_text="Той самий лист, що «Надіслати клієнту» (шаблон — «Налаштування → Сповіщення»; там же лист "
                  "покупцям вимикається для всіх). У порталі галочку можна зняти для одного замовлення.",
    )
    intake_notify = models.ManyToManyField(
        "auth.User", blank=True, related_name="shop_intake_new", verbose_name="Кому повідомляти про нове замовлення",
        help_text="Лист і Telegram (Telegram ID у «Моїх налаштуваннях») з посиланням на замовлення в порталі.",
    )
    intake_handover = models.ManyToManyField(
        "auth.User", blank=True, related_name="shop_intake_handover",
        verbose_name="Кому передати прийняте замовлення (відправка)",
        help_text="Після «✓ Прийняти» (і після автоматичного прийняття) — лист і Telegram: що відправити й до "
                  "якого дня.",
    )
    # ── ⬆️ Публікація товарів — портал сайту /marketplace/ (shop/portal_products.py) ──
    PUBLISH_REVIEW, PUBLISH_DIRECT = "review", "direct"
    publish_mode = models.CharField(
        "Товари з порталу сайту", max_length=10, default=PUBLISH_REVIEW,
        choices=[(PUBLISH_REVIEW, "Кожна пропозиція чекає перевірки — «✓ Опублікувати» в Minerva або в порталі "
                                  "(адміністратор сайту)"),
                 (PUBLISH_DIRECT, "Адміністратор сайту публікує одразу; пропозиції менеджерів чекають перевірки")],
        help_text="Новий товар або зміна наявного (назва, параметри, фото, даташит, ціна й ступені, лот, видимість) "
                  "з порталу /marketplace/. Записується від імені людини, що опублікувала, і лише з її правами в "
                  "Minerva (додавати / змінювати товари й асортимент магазину).",
    )
    publish_notify = models.ManyToManyField(
        "auth.User", blank=True, related_name="shop_publish_review",
        verbose_name="Кому повідомляти про пропозиції товарів",
        help_text="Лист і Telegram, коли в порталі надіслали товар на перевірку. Порожньо — адміністраторам сайту "
                  "(«👥 Доступ до адмінки сайту»).",
    )
    # ── Онлайн-оплата Stripe (shop/payments.py) ──
    stripe_enabled = models.BooleanField(
        "Stripe у касі", default=False,
        help_text="Заповнюється автоматично: «stripe» у способах оплати.",
    )
    stripe_secret_key = models.CharField(
        "Stripe: секретний ключ", max_length=255, blank=True, default="",
        help_text="sk_test_… (тестовий режим) або sk_live_… / rk_live_… (обмежений ключ: права Checkout Sessions — запис, "
                  "Charges/PaymentIntents — читання). Зберігається лише в Minerva.",
    )
    stripe_webhook_secret = models.CharField(
        "Stripe: секрет вебхука", max_length=255, blank=True, default="",
        help_text="whsec_… — Stripe → Developers → Webhooks → ваш endpoint → Signing secret.",
    )
    stripe_publishable_key = models.CharField(
        "Stripe: публічний ключ", max_length=255, blank=True, default="",
        help_text="pk_test_… / pk_live_… — Stripe → Developers → API keys → Publishable key (того самого режиму, що й "
                  "секретний). Потрібен для оплати на сторінці сайту; не секрет — його бачить браузер покупця.",
    )
    stripe_embedded = models.BooleanField(
        "Оплата на сторінці сайту", default=False,
        help_text="Форма Stripe відкривається прямо на сторінці сайту (Kasse), без переходу на сторінку Stripe; після "
                  "оплати покупець лишається на сайті. Потрібен публічний ключ і сайт v022+. Вимкнено — перехід на "
                  "сторінку Stripe і назад.",
    )
    stripe_poll_minutes = models.PositiveSmallIntegerField(
        "Автоперевірка оплат, хв", default=15,
        help_text="Поки вебхук Stripe не працює, Minerva раз на стільки хвилин сама питає Stripe про незавершені "
                  "оплати (за 14 днів). 0 — вимкнено. Щойно приходять вебхуки, автоперевірка зупиняється — "
                  "лишаються кнопки «🔄 Перевірити оплати».",
    )
    stripe_poll_last_at = models.DateTimeField("Остання автоперевірка", null=True, blank=True)
    stripe_webhook_last_at = models.DateTimeField("Останній вебхук Stripe", null=True, blank=True)
    # ── Перекази за замовленнями: що розпізнав сайт (shop/transfers.py) ──
    transfer_check = models.JSONField(
        "Перекази: стан перевірки", default=dict, blank=True, editable=False,
        help_text="Що Minerva востаннє забрала з сайту: коли, чи вдало, стан читання надходжень на сайті "
                  "(shop/transfers.py).",
    )
    # ── Документи, які сайт надіслав покупцю (Bestellbestätigung, Rechnung): shop/site_documents.py ──
    documents_check = models.JSONField(
        "Документи з сайту: стан", default=dict, blank=True, editable=False,
        help_text="Коли Minerva востаннє забирала з сайту надіслані покупцям документи й чи вдало "
                  "(shop/site_documents.py).",
    )
    # ── Помічник Minerva на сайті (чат RAG; shop/assistant.py, сайт читає GET /api/v1/shop/assistant/) ──
    ASSISTANT_SITE, ASSISTANT_ON, ASSISTANT_OFF = "site", "on", "off"
    assistant_mode = models.CharField(
        "Помічник на сайті", max_length=4, default=ASSISTANT_SITE,
        choices=[(ASSISTANT_SITE, "Як налаштовано на сайті (private/minerva-config.php)"),
                 (ASSISTANT_ON, "Увімкнено — кнопка «Minerva» на сайті"),
                 (ASSISTANT_OFF, "Вимкнено — кнопки на сайті немає")],
        help_text="Сайт перевіряє налаштування раз на хвилину.",
    )
    ASSISTANT_BRIDGE, ASSISTANT_RAG_API = "bridge", "rag_api"
    assistant_backend = models.CharField(
        "Звідки відповіді", max_length=8, default=ASSISTANT_BRIDGE,
        choices=[(ASSISTANT_RAG_API, "RAG API — як «Помічник по продукції» Minerva (адреса й ключ з «⚙️ Налаштування "
                                     "помічника»; працює з будь-якого хостингу)"),
                 (ASSISTANT_BRIDGE, "Веб-міст RAG (адреса й ключ нижче або з private/minerva-config.php; "
                                    "лише з локальної мережі)")],
        help_text="RAG API — той самий публічний сервіс і ключ, що в Minerva; розмови зберігає сайт.",
    )
    assistant_url = models.CharField(
        "Адреса помічника (RAG)", max_length=255, blank=True, default="",
        help_text="Звідки сервер сайту бере відповіді чату: https://… або http:// лише до IP локальної мережі "
                  "(напр. http://192.168.2.68:8790). Порожньо — адреса з private/minerva-config.php сайту.",
    )
    assistant_key = models.CharField(
        "Ключ помічника", max_length=255, blank=True, default="",
        help_text="Ключ сайту для RAG (заголовок X-Minerva-Bridge). Порожньо — ключ з private/minerva-config.php сайту.",
    )
    assistant_sites = models.JSONField(
        "Звіти сайтів про помічника", default=dict, blank=True,
        help_text="{домен сайту: {at, file, file_enabled, file_url, file_key}} — сайт повідомляє, що в його "
                  "private/minerva-config.php (без ключа), разом із запитом налаштувань.",
    )
    assistant_remove_file = models.BooleanField(
        "Видалити private/minerva-config.php на сайтах", default=False,
        help_text="Сайт видаляє файл при наступному запиті налаштувань; знімається, коли сайти повідомили, що файлу немає.",
    )
    # ── Копія магазину (shop/copying.py) ──
    copied_from = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="copies",
        verbose_name="Скопійовано з",
    )
    review_fields = models.JSONField(
        "Змінити після копіювання", default=dict, blank=True,
        help_text="{поле: значення в момент копіювання}; поле підсвічене червоним, доки його не змінили.",
    )
    # ── 🔁 Обмін даними з сайтом (shop/bridge.py, shop/doc_versions.py) — кожне вмикається окремо, після тесту ──
    bridge_fields = models.BooleanField(
        "Додаткові поля замовлень", default=False,
        help_text="site_ref, customer_ref, totals, оплата (paid_at / payment_date), склад, повна відправка й дата "
                  "передачі посилок у /orders/ і картці магазину; той самий номер сайту з іншим вмістом — 409; PATCH "
                  "оплати з чужою / суперечливою оплатою — 409. Вимкнено — відповіді як раніше.",
    )
    bridge_documents = models.BooleanField(
        "Версії документів", default=False,
        help_text="У картці магазину — document_id, version_id, SHA-256, джерело, стан і історія надсилань; "
                  "версія PDF за ID; у кабінеті покупця — лише одна вибрана версія кожного документа.",
    )
    bridge_backchannel = models.BooleanField(
        "Сайт повідомляє про надіслані документи", default=False,
        help_text="POST /orders/{id}/shop-documents/: сайт надіслав покупцю свою Rechnung / Bestellbestätigung "
                  "(квитанція або PDF) чи вибраний PDF з Minerva. Нічого не надсилає й не створює рахунків.",
    )
    bridge_events = models.BooleanField(
        "Події оплати й документів на сайт", default=False,
        help_text="Вебхуки order.payment_changed і order.documents_changed сайту. Старі події не надсилаються.",
    )
    DUTY_KINDS = [("OC", "Bestellbestätigung (OC)"), ("CI", "Rechnung (CI)"),
                  ("copy", "Копія рахунку для бухгалтерії"), ("reminder", "Нагадування про оплату"),
                  ("prepay", "Підтвердження передоплати (Vorkasse)"), ("team", "Внутрішній лист про нове замовлення")]
    DUTY_MINERVA, DUTY_WEBSHOP = "minerva", "webshop"
    doc_duty = models.JSONField(
        "Хто відповідає за документи", default=dict, blank=True,
        help_text='{вид: "minerva" | "webshop"}; немає — як було. Записується в кожне нове замовлення сайту; '
                  "Minerva не створює й не надсилає автоматично те, за що відповідає сайт.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Магазин"
        verbose_name_plural = "🏬 Магазини"
        ordering = ["-is_default", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.free_shipping_enabled and self.free_shipping_threshold is None:
            raise ValidationError({"free_shipping_threshold": "Вкажіть поріг безкоштовної доставки."})

    PAYMENT_CHOICES = [("prepayment", "Передоплата (Vorkasse, переказ)"), ("invoice", "Рахунок (Kauf auf Rechnung)"),
                       ("cod", "Накладений платіж (Nachnahme) — оплата при отриманні, лише доставка в Німеччину"),
                       ("stripe", "Онлайн через Stripe (картки, Apple / Google Pay, SEPA …)")]

    def save(self, *args, **kwargs):
        if self.payment_methods:  # «Stripe у касі» = Stripe серед способів оплати (одне місце для налаштування)
            self.stripe_enabled = "stripe" in self.payment_methods
        super().save(*args, **kwargs)
        if self.is_default:
            Shop.objects.exclude(pk=self.pk).filter(is_default=True).update(is_default=False)
        # Код магазину — джерело замовлень: має бути в довіднику джерел (фільтри й назви в «Продажах»)
        from sales.models import SalesSource
        SalesSource.objects.get_or_create(slug=self.slug, defaults={"name": self.name})


class ShopListing(models.Model):
    """Товар у конкретному магазині."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="listings", verbose_name="Магазин")
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="shop_listings", verbose_name="Товар")
    is_visible = models.BooleanField("Показувати", default=True)
    price = models.DecimalField(
        "Ціна (нетто, 1 шт.)", max_digits=18, decimal_places=4, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Порожньо — «Ціна продажу» товару; без ціни на сайті «Ціна за запитом».",
    )
    PRICE_MANUAL, PRICE_BASE = "manual", "base"
    price_source = models.CharField(
        "Джерело ціни", max_length=10, default=PRICE_MANUAL,
        choices=[(PRICE_MANUAL, "Вручну"), (PRICE_BASE, "Базові ціни товару (автоматично)")],
        help_text="Базові ціни — ціна і ступені беруться з базових цін товару (склад) і оновлюються разом з ними.",
    )
    price_factor = models.DecimalField(
        "% від базової ціни", max_digits=7, decimal_places=2, default=Decimal("100"),
        validators=[MinValueValidator(Decimal("1"))],
        help_text="100 = як базова ціна, 95 = на 5 % дешевше.",
    )
    discount_percent = models.DecimalField(
        "Акція: знижка, %", max_digits=5, decimal_places=2, default=Decimal("0"),
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("90"))],
        help_text="Sonderangebot: знижка на ціну і всі ступені. 0 — без акції.",
    )
    discount_until = models.DateField(
        "Акція до (включно)", null=True, blank=True,
        help_text="Після цієї дати акція сама припиняється. Порожньо — без кінцевої дати.",
    )
    new_until = models.DateField(
        "Новинка до (включно)", null=True, blank=True,
        help_text="До цієї дати на сайті бейдж «Neu», товар показується вгорі каталогу.",
    )
    lifecycle_status = models.CharField(
        "Життєвий цикл у цьому магазині", max_length=16, blank=True, default="",
        choices=[("", "Як на складі"), ("active", "Активний"),
                 ("nrnd", "Не рекомендовано для нових розробок (NRND)"),
                 ("discontinued", "Знято з виробництва (EOL)")],
        help_text="«Як на складі» — статус товару (діє в усіх магазинах). Інше значення — лише для цього магазину.",
    )
    successor = models.ForeignKey(
        Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        verbose_name="Заміна в цьому магазині",
        help_text="Порожньо — рекомендована заміна з картки товару.",
    )
    # Лот у цьому магазині (shop/lots.py): хоч одне поле задано — своє правило, інакше — з картки товару
    min_qty = models.PositiveIntegerField(
        "Мін. замовлення, шт.", null=True, blank=True, validators=[MinValueValidator(1)],
        help_text="Менше покупець замовити не може; ціна за 1 шт. і ступені нижче на сайті не показуються. "
                  "Порожньо — як у картці товару; 1 — будь-яка кількість у цьому магазині.",
    )
    qty_step = models.PositiveIntegerField(
        "Крок, шт.", null=True, blank=True, validators=[MinValueValidator(1)],
        help_text="Від мінімуму кроками: мін. 1000 і крок 1000 → 1000, 2000, 3000… Порожньо або 1 — будь-яка кількість.",
    )
    qty_choices = models.JSONField(
        "Лише ці кількості", default=list, blank=True,
        help_text="Напр. «1000; 5000; 10000» — покупець вибирає одну з них (мінімум і крок тоді не діють).",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Позиція магазину"
        verbose_name_plural = "💶 Асортимент і ціни"
        ordering = ["shop", "product__sku"]
        constraints = [models.UniqueConstraint(fields=["shop", "product"], name="uniq_shop_listing")]

    def __str__(self):
        return f"{self.shop.slug}: {self.product.sku}"

    @property
    def effective_price(self):
        return self.price if self.price is not None else self.product.sale_price

    @property
    def effective_lifecycle(self) -> str:
        """Статус для магазину: власний (якщо задано) або статус товару на складі."""
        return self.lifecycle_status or self.product.lifecycle_status

    @property
    def effective_successor(self):
        return self.successor if self.successor_id else self.product.successor


class ShopPriceTier(models.Model):
    """Ціна за штуку від певної кількості (1 шт. = ціна позиції)."""
    listing    = models.ForeignKey(ShopListing, on_delete=models.CASCADE, related_name="tiers",
                                   verbose_name="Позиція")
    min_qty    = models.PositiveIntegerField("Від кількості, шт.", validators=[MinValueValidator(2)])
    unit_price = models.DecimalField("Ціна за шт. (нетто)", max_digits=18, decimal_places=4,
                                     validators=[MinValueValidator(Decimal("0"))])

    class Meta:
        verbose_name = "Ступінь ціни"
        verbose_name_plural = "Ступені цін"
        ordering = ["listing", "min_qty"]
        constraints = [models.UniqueConstraint(fields=["listing", "min_qty"], name="uniq_listing_tier_qty")]

    def __str__(self):
        return f"{self.listing}: від {self.min_qty} шт. — {self.unit_price}"


# Країни ЄС (ISO 3166-1 alpha-2) — розгортання токена «EU» у регіонах доставки
EU_COUNTRIES = ["AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR", "HR", "HU", "IE",
                "IT", "LT", "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK"]
REST_OF_WORLD = "*"


class ShippingZone(models.Model):
    """Регіон доставки магазину: країни, ціна доставки (нетто), участь у безкоштовній доставці."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="shipping_zones", verbose_name="Магазин")
    name = models.CharField("Назва зони", max_length=80, help_text="Напр. «Europa (Standard)» — видно покупцям у касі.")
    countries = models.JSONField(
        "Країни", default=list,
        help_text="Коди ISO через кому: DE, AT, CH. «EU» — усі країни ЄС, «*» — решта світу.",
    )
    price = models.DecimalField("Доставка (нетто)", max_digits=10, decimal_places=2, default=Decimal("0"),
                                validators=[MinValueValidator(Decimal("0"))])
    free_shipping = models.BooleanField("Діє безкоштовна доставка", default=True,
                                        help_text="Якщо в магазині увімкнено безкоштовну доставку від порогу.")
    delivery_days_min = models.PositiveSmallIntegerField(
        "Доставка від, роб. днів", null=True, blank=True, validators=[MaxValueValidator(365)],
        help_text="Термін доставки після відправлення (робочі дні) — покупець бачить його в касі.")
    delivery_days_max = models.PositiveSmallIntegerField(
        "Доставка до, роб. днів", null=True, blank=True, validators=[MaxValueValidator(365)])
    overrides = models.JSONField(
        "Винятки по країнах", default=dict, blank=True,
        help_text='Своя ціна / термін для окремих країн зони: {"CH": {"price": "25.00", "days_min": 4, "days_max": 7}}.')
    is_active = models.BooleanField("Активний", default=True)
    sort_order = models.PositiveSmallIntegerField("Порядок", default=0)
    dk_code = models.CharField("Код DigiKey", max_length=40, blank=True, default="",
                               help_text="Заповнюється при імпорті регіонів з DigiKey.")

    class Meta:
        verbose_name = "Зона доставки"
        verbose_name_plural = "🚚 Зони доставки"
        ordering = ["shop", "sort_order", "name"]

    def __str__(self):
        return f"{self.shop.slug}: {self.name}"

    @property
    def is_rest_of_world(self) -> bool:
        return REST_OF_WORLD in (self.countries or [])

    def clean(self):
        # Дублікати країн між регіонами перевіряє формсет в адмінці (ShippingZoneFormSet) —
        # так можна перенести країну з одного регіону в інший одним збереженням.
        from django.core.exceptions import ValidationError
        if not self.countries:
            raise ValidationError({"countries": "Вкажіть хоча б одну країну."})


class ShopProduct(Product):
    """Проксі товару: каталог для додавання товарів у магазини."""

    class Meta:
        proxy = True
        verbose_name = "Товар каталогу"
        verbose_name_plural = "📦 Каталог → додати в магазин"


class CustomerNumber(models.Model):
    """Kundennummer покупця веб-магазину — одна на клієнта CRM, спільна для всіх магазинів (shop/numbering.py).
    counters — останній номер документа кожного виду для цього клієнта: {"PO": 3, "OC": 1, …}."""
    number = models.PositiveIntegerField("Kundennummer", unique=True)
    crm_customer = models.OneToOneField("crm.Customer", on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name="shop_number", verbose_name="Клієнт CRM")
    counters = models.JSONField("Лічильники документів", default=dict, blank=True)
    created_at = models.DateTimeField("Видано", auto_now_add=True)

    class Meta:
        verbose_name = "Kundennummer"
        verbose_name_plural = "🔢 Kundennummern"
        ordering = ["-number"]

    def __str__(self):
        return str(self.number)


# ── Особистий кабінет покупців ───────────────────────────────────────────────
#
# Акаунти живуть лише в Minerva; сайт зберігає тільки випадковий ключ сесії в cookie (HttpOnly).
# Логіка — shop/accounts.py, API — api/accounts.py (/api/v1/shop/account/…).

class ShopCustomer(models.Model):
    """Акаунт покупця на сайті магазину. Пароль — лише хеш (як у користувачів Django)."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="customers", verbose_name="Магазин")
    email = models.EmailField("Email (логін)", max_length=254)
    password = models.CharField("Пароль (хеш)", max_length=128)
    is_active = models.BooleanField("Активний", default=True,
                                    help_text="Вимкнений акаунт не може увійти; замовлення залишаються.")
    email_verified_at = models.DateTimeField("Email підтверджено", null=True, blank=True)
    lang = models.CharField("Мова листів", max_length=2, default="de", choices=[("de", "Deutsch"), ("en", "English")])

    company = models.CharField("Компанія", max_length=160, blank=True, default="")
    name = models.CharField("Контактна особа", max_length=120, blank=True, default="")
    phone = models.CharField("Телефон", max_length=60, blank=True, default="")
    vat_id = models.CharField("VAT ID", max_length=30, blank=True, default="")
    street = models.CharField("Вулиця, будинок", max_length=200, blank=True, default="")
    zip = models.CharField("Індекс", max_length=20, blank=True, default="")
    city = models.CharField("Місто", max_length=100, blank=True, default="")
    country = models.CharField("Країна (ISO 2)", max_length=2, blank=True, default="")
    ship_separate = models.BooleanField("Інша адреса доставки", default=False)
    ship_company = models.CharField("Доставка: компанія", max_length=160, blank=True, default="")
    ship_name = models.CharField("Доставка: отримувач", max_length=120, blank=True, default="")
    ship_street = models.CharField("Доставка: вулиця", max_length=200, blank=True, default="")
    ship_zip = models.CharField("Доставка: індекс", max_length=20, blank=True, default="")
    ship_city = models.CharField("Доставка: місто", max_length=100, blank=True, default="")
    ship_country = models.CharField("Доставка: країна", max_length=2, blank=True, default="")
    ship_phone = models.CharField("Доставка: телефон", max_length=60, blank=True, default="")

    crm_customer = models.ForeignKey("crm.Customer", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="shop_accounts", verbose_name="Клієнт CRM")
    customer_number = models.ForeignKey(CustomerNumber, on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name="accounts", verbose_name="Kundennummer")
    test_number = models.PositiveIntegerField("Тестовий номер (TEST-N)", null=True, blank=True,
                                              help_text="Акаунт тестового магазину: замість справжньої Kundennummer.")
    payment_method = models.CharField("Спосіб оплати за замовчуванням", max_length=20, blank=True, default="",
                                      help_text="Каса сайту вибирає його першим («Als Standard speichern»).")
    claimed_orders = models.JSONField(
        "Замовлення до перенесення", default=list, blank=True,
        help_text="Номери замовлень, оформлених без входу, — після підтвердження email переходять у кабінет "
                  "(реєстрація зі сторінки «Дякуємо за замовлення»).")
    cart = models.JSONField("Кошик", default=dict, blank=True, help_text="{артикул: кількість}")
    cart_updated_at = models.DateTimeField("Кошик змінено", null=True, blank=True)

    failed_logins = models.PositiveSmallIntegerField("Невдалих входів поспіль", default=0)
    locked_until = models.DateTimeField("Вхід заблоковано до", null=True, blank=True)
    last_login_at = models.DateTimeField("Останній вхід", null=True, blank=True)
    last_mail_at = models.DateTimeField("Останній лист", null=True, blank=True)
    last_mail_error = models.CharField("Помилка останнього листа", max_length=255, blank=True, default="")
    created_at = models.DateTimeField("Зареєстровано", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        verbose_name = "Акаунт покупця"
        verbose_name_plural = "👤 Акаунти покупців"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["shop", "email"], name="shop_customer_unique_email")]

    def __str__(self):
        return f"{self.email} ({self.company or self.name or self.shop.slug})"

    @property
    def is_verified(self) -> bool:
        return self.email_verified_at is not None


class ShopCustomerToken(models.Model):
    """Одноразове посилання з листа: підтвердження email або скидання пароля. Зберігається лише хеш."""
    VERIFY, RESET = "verify", "reset"
    customer = models.ForeignKey(ShopCustomer, on_delete=models.CASCADE, related_name="tokens")
    kind = models.CharField(max_length=10, choices=[(VERIFY, "Підтвердження email"), (RESET, "Скидання пароля")])
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Посилання з листа"
        verbose_name_plural = "Посилання з листів"
        indexes = [models.Index(fields=["customer", "kind", "created_at"])]


class ShopCustomerSession(models.Model):
    """Вхід покупця на сайті. Сайт тримає ключ у cookie, Minerva — лише хеш."""
    customer = models.ForeignKey(ShopCustomer, on_delete=models.CASCADE, related_name="sessions")
    token_hash = models.CharField(max_length=64, unique=True)
    remember = models.BooleanField("Запам'ятати", default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        verbose_name = "Сесія покупця"
        verbose_name_plural = "Сесії покупців"


class ShopOrder(models.Model):
    """Замовлення або запит пропозиції, оформлені на сайті: акаунт покупця і дані для кабінету."""
    order = models.OneToOneField("sales.SalesOrder", on_delete=models.CASCADE, related_name="shop_info",
                                 verbose_name="Замовлення")
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="shop_orders", verbose_name="Магазин")
    customer = models.ForeignKey(ShopCustomer, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="orders", verbose_name="Акаунт покупця")
    vat_rate = models.DecimalField("ПДВ, %", max_digits=5, decimal_places=2, null=True, blank=True,
                                   help_text="Ставка, яку порахував сайт (0 — reverse charge / експорт).")
    billing = models.JSONField("Платіжна адреса", default=dict, blank=True)
    requested = models.JSONField("Запитані позиції поза каталогом", default=list, blank=True,
                                 help_text="Запит пропозиції: [{sku, qty}] артикулів, яких немає в Minerva.")
    lang = models.CharField("Мова", max_length=2, blank=True, default="")
    site_ref = models.CharField("Номер від сайту", max_length=64, blank=True, default="",
                                help_text="Номер, з яким сайт надіслав замовлення (повтор того самого — те саме "
                                          "замовлення); у Minerva замовлення отримує PO-<Kundennummer>-NNN.")
    doc_numbers = models.JSONField("Номери документів", default=dict, blank=True,
                                   help_text='Видані номери документів замовлення: {"OC": "OC-31728-001", …}.')
    # ── 🔁 Обмін даними з сайтом (shop/bridge.py) ──
    request_hash = models.CharField(
        "Відбиток вмісту з сайту", max_length=64, blank=True, default="",
        help_text="SHA-256 позицій, адрес і оплати першого запиту: повтор із тим самим номером сайту й іншим вмістом "
                  "— 409 (без ключів сесії).")
    payment_date = models.DateField(
        "День оплати (банк)", null=True, blank=True,
        help_text="День зарахування переказу (Vorkasse): з PATCH сайту або з розпізнаного переказу. Без доказу — "
                  "порожньо.")
    payment_date_source = models.CharField("Звідки день оплати", max_length=12, blank=True, default="")
    duty = models.JSONField(
        "Хто відповідає за документи", default=dict, blank=True,
        help_text="Знімок «Хто відповідає за документи» магазину в момент замовлення; змінюється лише явно (журнал).")
    review = models.JSONField(
        "На перевірку", default=list, blank=True,
        help_text="[{code, text, at}] — розбіжності, які людина має переглянути (Kundenreferenz, оплата, відправка).")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Замовлення з сайту"
        verbose_name_plural = "Замовлення з сайту"
        constraints = [models.UniqueConstraint(fields=["shop", "site_ref"], condition=~models.Q(site_ref=""),
                                               name="shop_order_unique_site_ref")]

    def __str__(self):
        return str(self.order)


class ShopPayment(models.Model):
    """Онлайн-оплата замовлення через Stripe Checkout (shop/payments.py). Одне замовлення — кілька спроб."""
    OPEN, PROCESSING, PAID, FAILED, EXPIRED, REFUNDED = "open", "processing", "paid", "failed", "expired", "refunded"
    STATUSES = [(OPEN, "Очікує оплати"), (PROCESSING, "Обробляється (SEPA тощо)"), (PAID, "Оплачено"),
                (FAILED, "Помилка оплати"), (EXPIRED, "Сесія закінчилась"), (REFUNDED, "Повернено")]

    order = models.ForeignKey("sales.SalesOrder", on_delete=models.CASCADE, related_name="shop_payments",
                              verbose_name="Замовлення")
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="payments", verbose_name="Магазин")
    provider = models.CharField("Платіжна система", max_length=20, default="stripe")
    session_id = models.CharField("Checkout Session", max_length=255, unique=True)
    payment_intent = models.CharField("PaymentIntent", max_length=255, blank=True, default="", db_index=True)
    url = models.URLField("Сторінка оплати", max_length=2000, blank=True, default="")
    amount = models.DecimalField("Сума", max_digits=12, decimal_places=2)
    currency = models.CharField("Валюта", max_length=3, default="EUR")
    status = models.CharField("Статус", max_length=12, choices=STATUSES, default=OPEN, db_index=True)
    livemode = models.BooleanField("Бойовий режим", default=False)
    last_event = models.CharField("Остання подія Stripe", max_length=80, blank=True, default="")
    expires_at = models.DateTimeField("Сесія дійсна до", null=True, blank=True)
    paid_at = models.DateTimeField("Оплачено", null=True, blank=True)
    ui_mode = models.CharField("Вигляд", max_length=20, default="hosted_page",
                               help_text="hosted_page — сторінка Stripe; embedded_page — форма на сторінці сайту.")
    client_secret = models.CharField("Ключ форми на сайті", max_length=300, blank=True, default="",
                                     help_text="client_secret сесії embedded_page — сайт відкриває нею форму Stripe.")
    notified_at = models.DateTimeField("Лист «оплату отримано»", null=True, blank=True,
                                       help_text="Покупцю надіслано підтвердження оплати (один раз).")
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        verbose_name = "Онлайн-оплата"
        verbose_name_plural = "💳 Онлайн-оплати"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.order} · {self.amount} {self.currency} · {self.get_status_display()}"


class ShopTransfer(models.Model):
    """💶 Переказ, який сайт розпізнав за номером замовлення в призначенні (shop/transfers.py). Сайт передає лише
    номер замовлення, дату, суму й відбиток запису — імен платників і рахунків тут немає."""
    PAID_AUTO, PAID_BEFORE, REVIEW, UNKNOWN, ACCEPTED, DISMISSED = (
        "paid_auto", "paid_before", "review", "unknown", "accepted", "dismissed")
    STATES = [(PAID_AUTO, "✓ Оплачено автоматично"), (PAID_BEFORE, "✓ Уже було оплачено"),
              (REVIEW, "⚠️ Перевірте"), (UNKNOWN, "❔ Немає такого замовлення"),
              (ACCEPTED, "✓ Прийнято вручну"), (DISMISSED, "✕ Не оплата цього замовлення")]
    OPEN = (REVIEW, UNKNOWN)

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="transfers", verbose_name="Магазин")
    booking_id = models.CharField("Відбиток запису", max_length=64)
    site = models.CharField("Сайт", max_length=200, blank=True, default="")
    order_number = models.CharField("Номер у призначенні", max_length=40, db_index=True)
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="shop_transfers", verbose_name="Замовлення")
    booked_on = models.DateField("Дата переказу")
    amount = models.DecimalField("Сума", max_digits=12, decimal_places=2)
    currency = models.CharField("Валюта", max_length=3, default="EUR")
    expected = models.DecimalField("Сума замовлення", max_digits=12, decimal_places=2, null=True, blank=True)
    state = models.CharField("Стан", max_length=12, choices=STATES, db_index=True)
    note = models.CharField("Примітка", max_length=300, blank=True, default="")
    notified_at = models.DateTimeField("Повідомлено команді", null=True, blank=True)
    decided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+", verbose_name="Вирішив")
    decided_at = models.DateTimeField("Вирішено", null=True, blank=True)
    created_at = models.DateTimeField("Отримано з сайту", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        verbose_name = "Переказ за замовленням"
        verbose_name_plural = "💶 Перекази за замовленнями"
        ordering = ["-booked_on", "-pk"]
        constraints = [models.UniqueConstraint(fields=["shop", "booking_id"], name="shop_transfer_unique")]

    def __str__(self):
        return f"{self.order_number} · {self.amount} {self.currency} · {self.booked_on:%d.%m.%Y}"


class ShopSiteDocument(models.Model):
    """📄 Документ, який сайт надіслав покупцю (Bestellbestätigung, Rechnung), — копія PDF у теці замовлення
    Minerva (shop/site_documents.py). Один запис на квитанцію надсилання сайту."""
    SAVED, WAITING, ERROR = "saved", "waiting", "error"
    STATES = [(SAVED, "✓ У теці замовлення"), (WAITING, "⏳ Замовлення ще немає в Minerva"), (ERROR, "⚠️ Помилка")]
    KINDS = [("confirmation", "Bestellbestätigung"), ("invoice", "Rechnung")]

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="site_documents", verbose_name="Магазин")
    receipt_id = models.CharField("Квитанція сайту", max_length=64)
    site = models.CharField("Сайт", max_length=200, blank=True, default="")
    order_number = models.CharField("Номер замовлення", max_length=64, db_index=True)
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="site_documents", verbose_name="Замовлення")
    kind = models.CharField("Документ", max_length=20, choices=KINDS)
    number = models.CharField("Номер документа", max_length=64, blank=True, default="")
    filename = models.CharField("Назва на сайті", max_length=200, blank=True, default="")
    sent_at = models.DateTimeField("Надіслано покупцю", null=True, blank=True)
    sha256 = models.CharField("SHA-256", max_length=64)
    size = models.PositiveIntegerField("Розмір, байт", default=0)
    latest = models.BooleanField("Остання версія", default=True)
    state = models.CharField("Стан", max_length=10, choices=STATES, db_index=True)
    saved_as = models.CharField("Файл у теці замовлення", max_length=200, blank=True, default="")
    note = models.CharField("Примітка", max_length=300, blank=True, default="")
    created_at = models.DateTimeField("Отримано з сайту", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        verbose_name = "Документ з сайту"
        verbose_name_plural = "📄 Документи з сайту"
        ordering = ["-sent_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["shop", "receipt_id"], name="shop_site_document_unique")]

    def __str__(self):
        return f"{self.order_number} · {self.get_kind_display()} {self.number}".strip()


class OrderDocument(models.Model):
    """📄 Документ замовлення (OC / CI / PL / PI з одним номером) зі стабільним ID для сайту (shop/doc_versions.py).
    Кожен різний вміст PDF — окрема версія; яку бачить покупець — `released`, інакше правило doc_versions.visible."""
    uid = models.UUIDField("ID документа", default=uuid.uuid4, unique=True, editable=False)
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.CASCADE, related_name="doc_registry",
                              verbose_name="Замовлення")
    kind = models.CharField("Вид", max_length=4)
    number = models.CharField("Номер", max_length=64, blank=True, default="")
    released = models.ForeignKey("OrderDocumentVersion", on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+", verbose_name="Показувати покупцю")
    released_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+", verbose_name="Вибрав")
    released_at = models.DateTimeField("Вибрано", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Документ замовлення"
        verbose_name_plural = "Документи замовлень"
        constraints = [models.UniqueConstraint(fields=["order", "kind", "number"], name="order_document_unique")]

    def __str__(self):
        return f"{self.order} · {self.kind} {self.number}".strip()


class OrderDocumentVersion(models.Model):
    """Одна незмінна версія документа: байти PDF (SHA-256), приватна копія, звідки (Minerva / сайт) і стан."""
    DRAFT, ISSUED, REPLACED, CANCELLED = "draft", "issued", "replaced", "cancelled"
    STATES = [(DRAFT, "Чернетка"), (ISSUED, "Видано"), (REPLACED, "Замінено"), (CANCELLED, "Скасовано")]
    MINERVA, WEBSHOP = "minerva", "webshop"
    SOURCES = [(MINERVA, "Minerva"), (WEBSHOP, "Сайт магазину")]

    uid = models.UUIDField("ID версії", default=uuid.uuid4, unique=True, editable=False)
    document = models.ForeignKey(OrderDocument, on_delete=models.CASCADE, related_name="versions",
                                 verbose_name="Документ")
    sha256 = models.CharField("SHA-256", max_length=64)
    size = models.PositiveIntegerField("Розмір, байт", default=0)
    name = models.CharField("Назва файлу", max_length=200)
    original_name = models.CharField("Початкова назва", max_length=200, blank=True, default="")
    source = models.CharField("Звідки", max_length=8, choices=SOURCES, default=MINERVA)
    state = models.CharField("Стан", max_length=10, choices=STATES, default=ISSUED)
    stored = models.CharField("Приватна копія", max_length=200, blank=True, default="",
                              help_text="Шлях у MEDIA_ROOT/order_doc_versions/ — байти версії не змінюються.")
    in_folder = models.BooleanField("Є в теці замовлення", default=True)
    created_at = models.DateTimeField("Знайдено", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)

    class Meta:
        verbose_name = "Версія документа"
        verbose_name_plural = "Версії документів"
        ordering = ["created_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["document", "sha256"], name="order_document_version_unique")]

    def __str__(self):
        return f"{self.document} · {self.name}"


class OrderDocumentSend(models.Model):
    """✉️ Надсилання документа: яка версія, звідки, кому (роль), коли, результат. Прийняття поштовим сервером —
    не доставка; невідома історія — state unknown."""
    CUSTOMER, ACCOUNTING, INTERNAL = "customer", "accounting", "internal"
    ROLES = [(CUSTOMER, "Покупець"), (ACCOUNTING, "Бухгалтерія"), (INTERNAL, "Внутрішній")]
    ACCEPTED, DELIVERED, FAILED, UNKNOWN = "accepted", "delivered", "failed", "unknown"
    RESULTS = [(ACCEPTED, "Прийнято поштовим сервером"), (DELIVERED, "Доставлено"), (FAILED, "Помилка"),
               (UNKNOWN, "Невідомо")]

    order = models.ForeignKey("sales.SalesOrder", on_delete=models.CASCADE, related_name="doc_sends",
                              verbose_name="Замовлення")
    version = models.ForeignKey(OrderDocumentVersion, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="sends", verbose_name="Версія")
    receipt_id = models.CharField("Квитанція", max_length=64)
    kind = models.CharField("Вид", max_length=4, blank=True, default="")
    number = models.CharField("Номер документа", max_length=64, blank=True, default="")
    filename = models.CharField("Назва файлу", max_length=200, blank=True, default="")
    sha256 = models.CharField("SHA-256", max_length=64, blank=True, default="")
    revision = models.CharField("Ревізія сайту", max_length=64, blank=True, default="")
    source = models.CharField("Хто надіслав", max_length=8, choices=OrderDocumentVersion.SOURCES)
    recipient_role = models.CharField("Кому", max_length=12, choices=ROLES, default=CUSTOMER)
    channel = models.CharField("Канал", max_length=12, default="email")
    state = models.CharField("Результат", max_length=10, choices=RESULTS, default=ACCEPTED)
    sent_at = models.DateTimeField("Надіслано", null=True, blank=True)
    request_hash = models.CharField("Відбиток запиту", max_length=64, blank=True, default="")
    created_at = models.DateTimeField("Записано", auto_now_add=True)

    class Meta:
        verbose_name = "Надсилання документа"
        verbose_name_plural = "Надсилання документів"
        ordering = ["sent_at", "pk"]
        constraints = [models.UniqueConstraint(fields=["order", "receipt_id"], name="order_document_send_unique")]

    def __str__(self):
        return f"{self.order} · {self.kind} {self.number} · {self.receipt_id}"


class ShopMailTemplate(models.Model):
    """Власний текст листа магазину (shop/mail.py). Немає активного шаблону — стандартний текст Minerva."""
    KINDS = [
        ("verify", "Підтвердження реєстрації"),
        ("exists", "Реєстрація на вже наявний email"),
        ("reset", "Скидання пароля"),
        ("changed", "Пароль змінено"),
        ("invite", "Запрошення (акаунт створив менеджер)"),
        ("deleted", "Акаунт видалено"),
        ("welcome", "Ласкаво просимо (акаунт підтверджено)"),
        ("paid", "Оплату отримано — покупцю"),
        ("team_paid", "Оплату отримано — команді (email / Telegram)"),
        ("team_registered", "Новий акаунт покупця — команді"),
        ("team_transfer", "Переказ отримано — команді (email / Telegram)"),
        ("team_transfer_check", "Переказ або перевірку оплат треба перевірити — команді"),
        ("test", "Тестовий лист"),
    ]
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="mail_templates", verbose_name="Магазин")
    kind = models.CharField("Лист", max_length=20, choices=KINDS)
    lang = models.CharField("Мова", max_length=2, choices=[("de", "Deutsch"), ("en", "English")])
    subject = models.CharField("Тема", max_length=200)
    greeting = models.CharField("Звертання", max_length=120, blank=True, default="",
                                help_text="Напр. «Guten Tag {name},». Без імені покупця частина « {name}» прибирається.")
    intro = models.TextField("Текст")
    button = models.CharField("Кнопка", max_length=60, blank=True, default="",
                              help_text="Підпис кнопки з посиланням (якщо лист його має).")
    outro = models.TextField("Завершення", blank=True, default="")
    is_active = models.BooleanField("Використовувати", default=True,
                                    help_text="Вимкнено — знову стандартний текст Minerva.")
    updated_at = models.DateTimeField("Змінено", auto_now=True)
    updated_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                   verbose_name="Хто змінив")

    class Meta:
        verbose_name = "Шаблон листа"
        verbose_name_plural = "✉️ Шаблони листів"
        ordering = ["shop", "kind", "lang"]
        constraints = [models.UniqueConstraint(fields=["shop", "kind", "lang"], name="shop_mail_template_unique")]

    def __str__(self):
        return f"{self.get_kind_display()} · {self.lang.upper()}"


class ShopMediaSettings(models.Model):
    """Фото й даташити з Minerva для сайтів — синглтон (pk=1), логіка — shop/media.py.
    Змінюється лише кнопками сторінки «🖼 Фото й даташити» (.update), тож фонова індексація і форма
    не затирають одна одну."""
    enabled = models.BooleanField(
        "Віддавати сайту фото й даташити з Minerva", default=False,
        help_text="Вимкнено — сайт показує лише власні файли; перевірити (проіндексувати) можна й до ввімкнення.")
    recheck_days = models.PositiveSmallIntegerField(
        "Повторно перевіряти посилання, днів", default=7, validators=[MaxValueValidator(365)],
        help_text="Вміст за посиланням може змінитися без зміни адреси. 0 — перевіряти лише нові й змінені.")
    run = models.JSONField("Стан індексації", default=dict, blank=True)
    auto_at = models.DateTimeField("Останній автоматичний прохід", null=True, blank=True)

    class Meta:
        verbose_name = "Налаштування фото й даташитів"
        verbose_name_plural = "Налаштування фото й даташитів"

    def __str__(self):
        return "Фото й даташити для сайту"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)


class ProductMedia(models.Model):
    """Фото або даташит товару для сайту. Порядок джерел: посилання (URL) → файл у картці товару Minerva;
    нічого придатного — сайт показує власний файл. Перевірена копія лежить у MEDIA_ROOT/shop_media/<sha256>.<ext>."""
    IMAGE, DATASHEET = "image", "datasheet"
    KINDS = [(IMAGE, "🖼 Фото"), (DATASHEET, "📄 Даташит")]
    PENDING, OK, FALLBACK, NONE, ERROR = "pending", "ok", "fallback", "none", "error"
    STATUSES = [
        (PENDING, "⏳ Чекає перевірки"),
        (OK, "✅ Готово"),
        (FALLBACK, "⚠ URL недоступний → файл Minerva"),
        (NONE, "— У Minerva немає"),
        (ERROR, "❌ Недоступно"),
    ]
    SOURCES = [("url", "Посилання (URL)"), ("file", "Файл Minerva")]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="shop_media", verbose_name="Товар")
    kind = models.CharField("Тип", max_length=10, choices=KINDS)
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=PENDING, db_index=True)
    source = models.CharField("Звідки взято", max_length=4, choices=SOURCES, blank=True, default="")
    stale = models.BooleanField(
        "Остання придатна копія", default=False,
        help_text="Джерело зараз недоступне, але не змінювалось — сайт отримує копію з попередньої перевірки.")
    inputs = models.CharField("Перевірені джерела", max_length=700, blank=True, default="",
                              help_text="Посилання й ім'я файлу на момент перевірки; зміна в картці → перевірити знову.")
    url_error = models.CharField("Помилка посилання", max_length=300, blank=True, default="")
    file_error = models.CharField("Помилка файлу", max_length=300, blank=True, default="")
    sha256 = models.CharField("SHA-256", max_length=64, blank=True, default="", db_index=True)
    size = models.PositiveIntegerField("Розмір, байт", null=True, blank=True)
    content_type = models.CharField("Тип вмісту", max_length=60, blank=True, default="")
    stored = models.CharField("Копія", max_length=200, blank=True, default="",
                              help_text="Шлях у MEDIA_ROOT (shop_media/<sha256>.<ext>).")
    checked_at = models.DateTimeField("Перевірено", null=True, blank=True)
    changed_at = models.DateTimeField("Вміст змінився", null=True, blank=True)

    class Meta:
        verbose_name = "Фото / даташит для сайту"
        verbose_name_plural = "🖼 Фото й даташити"
        ordering = ["product__sku", "kind"]
        constraints = [models.UniqueConstraint(fields=["product", "kind"], name="shop_product_media_unique")]

    def __str__(self):
        return f"{self.product.sku} · {self.get_kind_display()}"

    @property
    def usable(self) -> bool:
        """Є перевірена копія — сайт її отримує."""
        return bool(self.sha256 and self.stored)


class ShopMediaSite(models.Model):
    """Що з фото й даташитів уже є на сайті магазину — звіт сайту (POST /api/v1/shop/media/status/)."""
    shop = models.OneToOneField(Shop, on_delete=models.CASCADE, related_name="media_site", verbose_name="Магазин")
    reported_at = models.DateTimeField("Звіт сайту", null=True, blank=True)
    have = models.JSONField("Збережено на сайті (SHA-256)", default=list, blank=True)
    failed = models.JSONField("Помилки завантаження {SHA-256: текст}", default=dict, blank=True)
    sync_url = models.URLField("Адреса синхронізації сайту", blank=True, default="",
                               help_text="Сайт повідомляє її сам; лише на домені «Адреса сайту» магазину.")
    ping_at = models.DateTimeField("Minerva викликала синхронізацію", null=True, blank=True)
    ping_error = models.CharField("Помилка виклику", max_length=255, blank=True, default="")

    class Meta:
        verbose_name = "Фото й даташити на сайті"
        verbose_name_plural = "Фото й даташити на сайті"

    def __str__(self):
        return f"{self.shop} · фото й даташити"


# ── Адмінка сайту магазину (/admin/ на сайті; shop/site_admin.py) ─────────────────────────────────────────────

class ShopStaff(models.Model):
    """Хто з команди може входити в адмінку сайту магазину і з якою роллю (вхід — логіном і паролем Minerva)."""
    ROLE_ADMIN, ROLE_MANAGER, ROLE_VIEWER = "admin", "manager", "viewer"
    ROLES = [(ROLE_ADMIN, "Адміністратор сайту — усі налаштування, ключі й паролі"),
             (ROLE_MANAGER, "Менеджер магазину — налаштування без ключів і паролів"),
             (ROLE_VIEWER, "Перегляд — лише бачить налаштування")]
    # Що дозволено на сайті (сайт перевіряє за цим списком); orders.view — портал магазину /marketplace/
    # (shop/portal.py: що саме видно — ще й за правами людини в Minerva), orders.edit — прийняти / відхилити /
    # відправлено / оплачено / нотатка в порталі (shop/intake.py: ще й право змінювати замовлення в Minerva),
    # products.edit — запропонувати новий товар / зміну, products.publish — опублікувати / відхилити (shop/portal_products.py:
    # ще й права на товари й асортимент у Minerva)
    PERMISSIONS = {ROLE_ADMIN: ["settings.view", "settings.edit", "secrets.edit", "pair", "orders.view",
                                "orders.edit", "products.edit", "products.publish"],
                   ROLE_MANAGER: ["settings.view", "settings.edit", "orders.view", "orders.edit", "products.edit"],
                   ROLE_VIEWER: ["settings.view", "orders.view"]}
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="staff", verbose_name="Магазин")
    user = models.ForeignKey("auth.User", on_delete=models.CASCADE, related_name="shop_roles",
                             verbose_name="Користувач Minerva")
    role = models.CharField("Роль на сайті", max_length=10, choices=ROLES, default=ROLE_MANAGER)
    is_active = models.BooleanField("Доступ дозволено", default=True)
    last_site_login = models.DateTimeField("Останній вхід на сайт", null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Доступ до адмінки сайту"
        verbose_name_plural = "👥 Доступ до адмінки сайту"
        constraints = [models.UniqueConstraint(fields=["shop", "user"], name="shop_staff_unique")]

    def __str__(self):
        return f"{self.user} · {self.get_role_display()}"

    @property
    def permissions(self) -> list[str]:
        return list(self.PERMISSIONS.get(self.role, []))


class ShopPairing(models.Model):
    """Одноразовий код підключення сайту: сайт обмінює його на ключ API й секрет вебхука (без перенесення файлів)."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="pairings", verbose_name="Магазин")
    code_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField("Дійсний до")
    used_at = models.DateTimeField("Використано", null=True, blank=True)
    site_url = models.URLField("Сайт", blank=True, default="")
    api_key = models.ForeignKey("api.APIKey", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                verbose_name="Виданий ключ API")

    class Meta:
        verbose_name = "Код підключення сайту"
        verbose_name_plural = "Коди підключення сайту"


class ShopSiteEvent(models.Model):
    """Журнал адмінки сайту: вхід, зміни налаштувань (лише назви полів, без значень), підключення."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="site_events", verbose_name="Магазин")
    at = models.DateTimeField("Коли", auto_now_add=True)
    site = models.CharField("Сайт", max_length=120, blank=True, default="")
    user = models.CharField("Хто", max_length=150, blank=True, default="")
    action = models.CharField("Дія", max_length=40)
    details = models.JSONField("Подробиці", default=dict, blank=True)

    class Meta:
        verbose_name = "Подія адмінки сайту"
        verbose_name_plural = "Журнал адмінки сайту"
        ordering = ["-at"]

    def __str__(self):
        return f"{self.at:%d.%m.%Y %H:%M} · {self.site} · {self.user} · {self.action}"


class ShopPortalAction(models.Model):
    """Що зробили із замовленням у порталі магазину на сайті (/marketplace/, shop/intake.py) і автоматичний прийом:
    хто, коли, дія, текст (причина відхилення, трек-номер, нотатка). Не видаляється разом з журналом адмінки сайту."""
    ACCEPT, REJECT, SHIP, PAID, NOTE, AUTO = "accept", "reject", "ship", "paid", "note", "auto"
    ACTIONS = [(ACCEPT, "✓ Прийнято"), (REJECT, "✕ Відхилено"), (SHIP, "🚚 Відправлено"), (PAID, "💶 Оплачено"),
               (NOTE, "📝 Нотатка"), (AUTO, "🤖 Прийнято само")]
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="portal_actions", verbose_name="Магазин")
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.CASCADE, related_name="portal_actions",
                              verbose_name="Замовлення")
    user = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                             verbose_name="Хто")
    user_name = models.CharField("Ім'я", max_length=150, blank=True, default="")
    at = models.DateTimeField("Коли", auto_now_add=True)
    action = models.CharField("Дія", max_length=10, choices=ACTIONS)
    text = models.TextField("Текст", blank=True, default="")
    details = models.JSONField("Подробиці", default=dict, blank=True)

    class Meta:
        verbose_name = "Дія в порталі магазину"
        verbose_name_plural = "📥 Дії в порталі магазину"
        ordering = ["-at", "-pk"]

    def __str__(self):
        return f"{self.at:%d.%m.%Y %H:%M} · {self.order_id} · {self.get_action_display()}"


class ShopProductRequest(models.Model):
    """⬆️ Товар з порталу магазину (/marketplace/, shop/portal_products.py): новий товар, товар Minerva в магазин або зміна
    позиції — що запропонували (`data`, лише змінене), яким було в Minerva тоді (`before`), хто, коли, рішення."""
    NEW, ADD, CHANGE = "new", "add", "change"
    KINDS = [(NEW, "🆕 Новий товар"), (ADD, "➕ Товар Minerva в магазин"), (CHANGE, "✏️ Зміна")]
    DRAFT, PENDING, PUBLISHED, REJECTED, WITHDRAWN = "draft", "pending", "published", "rejected", "withdrawn"
    STATUSES = [(DRAFT, "📝 Чернетка"), (PENDING, "⏳ На перевірці"), (PUBLISHED, "✅ Опубліковано"),
                (REJECTED, "✕ Відхилено"), (WITHDRAWN, "↩ Відкликано")]
    OPEN = (DRAFT, PENDING)
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="product_requests", verbose_name="Магазин")
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                verbose_name="Товар")
    sku = models.CharField("Артикул", max_length=255, db_index=True)
    kind = models.CharField("Що", max_length=10, choices=KINDS, default=CHANGE)
    status = models.CharField("Стан", max_length=10, choices=STATUSES, default=DRAFT, db_index=True)
    data = models.JSONField("Запропоновано", default=dict, blank=True)
    before = models.JSONField("Було в Minerva", default=dict, blank=True)
    note = models.TextField("Коментар автора", blank=True, default="")
    decision_note = models.TextField("Рішення: коментар", blank=True, default="")
    result = models.JSONField("Що записано", default=dict, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                   verbose_name="Хто запропонував")
    created_by_name = models.CharField("Хто запропонував (ім'я)", max_length=150, blank=True, default="")
    created_at = models.DateTimeField("Створено", auto_now_add=True)
    updated_at = models.DateTimeField("Змінено", auto_now=True)
    submitted_at = models.DateTimeField("Надіслано на перевірку", null=True, blank=True)
    decided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                   verbose_name="Хто вирішив")
    decided_by_name = models.CharField("Хто вирішив (ім'я)", max_length=150, blank=True, default="")
    decided_at = models.DateTimeField("Коли вирішили", null=True, blank=True)
    decided_in = models.CharField("Де вирішили", max_length=10, blank=True, default="",
                                  choices=[("portal", "Портал сайту"), ("minerva", "Minerva")])

    class Meta:
        verbose_name = "Товар з порталу магазину"
        verbose_name_plural = "⬆️ Товари з порталу"
        ordering = ["-pk"]
        indexes = [models.Index(fields=["shop", "status"], name="shop_prodreq_shop_status")]

    def __str__(self):
        return f"№{self.pk} · {self.sku} · {self.get_status_display()}"


class ShopSearchQuery(models.Model):
    """Що шукають на сайті магазину (без персональних даних: лише текст запиту й лічильники)."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="search_queries", verbose_name="Магазин")
    query = models.CharField("Запит", max_length=100)
    searches = models.PositiveIntegerField("Пошуків", default=0)
    zero_results = models.PositiveIntegerField("Без результатів", default=0)
    last_results = models.PositiveIntegerField("Знайдено востаннє", default=0)
    first_at = models.DateTimeField("Вперше", auto_now_add=True)
    last_at = models.DateTimeField("Востаннє", auto_now=True)

    class Meta:
        verbose_name = "Пошук на сайті"
        verbose_name_plural = "🔎 Пошук на сайті"
        ordering = ["-last_at"]
        constraints = [models.UniqueConstraint(fields=["shop", "query"], name="shop_search_query_unique")]

    def __str__(self):
        return self.query


class ShopSearchEvent(models.Model):
    """Один пошук на сайті (shop/search_assist.record): що, скільки знайшов сайт, мова, коли, хто — покупець, що
    увійшов у кабінет (сайт передає X-Customer-Session), інакше анонімний гість (`visitor` — денний відбиток з
    заголовка X-Visitor, без особи). Тримаємо `search_assist.EVENT_DAYS` днів; статистика — shop/search_stats.py."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="search_events", verbose_name="Магазин")
    query = models.CharField("Запит", max_length=100, db_index=True)
    results = models.PositiveIntegerField("Знайдено", default=0)
    lang = models.CharField("Мова", max_length=8, blank=True, default="")
    customer = models.ForeignKey("ShopCustomer", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="search_events", verbose_name="Покупець (кабінет)")
    visitor = models.CharField("Гість", max_length=16, blank=True, default="", db_index=True,
                               help_text="Анонімний відбиток відвідувача на один день (сайт: хеш адреси й браузера "
                                         "з секретом сайту, щодня новий) — без IP, cookie й особи")
    created_at = models.DateTimeField("Коли", default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "Пошук покупця на сайті"
        verbose_name_plural = "🔎 Хто що шукав на сайті"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["shop", "created_at"], name="shop_search_event_time")]

    def __str__(self):
        return self.query
