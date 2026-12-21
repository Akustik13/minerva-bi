from pathlib import Path
import os
import tempfile

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "dev-secret")
DEBUG = os.getenv("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = ['*']
# ALLOWED_HOSTS = [h.strip() for h in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]
LABELS_DIR = BASE_DIR / 'media' / 'labels'

# Кеш: "default" — у пам'яті кожного процесу (як раніше); "shared" (core.shared_cache) — спільний для обох процесів
# gunicorn: завдання RAG і відповіді AI в пошуку сайту, блокування входу в адмінку сайту. Файли в тимчасовій теці
# контейнера — після перезапуску порожньо.
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "shared": {"BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
               "LOCATION": os.path.join(tempfile.gettempdir(), "minerva-shared-cache"),
               "OPTIONS": {"MAX_ENTRIES": 5000}},
}


# DigiKey OAuth redirect URI (override для локального тестування)
# Приклад: DIGIKEY_OAUTH_REDIRECT_URI=http://localhost:8000/bots/digikey/oauth-callback/
DIGIKEY_OAUTH_REDIRECT_URI = os.getenv("DIGIKEY_OAUTH_REDIRECT_URI", "")

CSRF_TRUSTED_ORIGINS = [
    'https://sevskiy.minerva-bi.com',
    'https://akustik.synology.me',
    'https://akustik.synology.me:81',
    'http://192.168.2.123:8000',
]

# Synology reverse proxy — щоб Django знав що він за HTTPS проксі
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    # ── Ядро системи ────────────────────────────────
    'core',             # 🔐 AuditLog + Ролі + Модулі

    # ── Ваші додатки (порядок = порядок у sidebar) ──
    'config',           # ⚙️ Конфігурація системи
    'crm',              # 👥 CRM
    'strategy',         # 🎯 Стратегії CRM
    'accounting',       # 💰 Бухгалтерія
    'sales',            # 🛒 Sales
    'shipping',         # 🚚 Доставка
    'inventory',        # 📦 Управління складом
    'shop',             # 🏪 Інтернет-магазин (ціни, асортимент сайту)
    'dashboard',        # 📊 Dashboard
    'tasks',            # 📋 Задачі та нагадування
    'autoimport',       # 🔄 Авто-імпорт по розкладу
    'ai_assistant',     # 🏛️ Minerva AI
    'email_assistant',  # 📧 Email Асистент
    'projects',         # 📁 Проєкти з пошти (після email_assistant: сигнали після прив'язки до CRM)
    'offers',           # 📝 Angebote — комерційні пропозиції
    'rag_assistant',    # 📚 Помічник по продукції + база знань для RAG (ПІСЛЯ email_assistant і projects:
                        #    сигнал журналу бачить уже категорію, клієнта й проєкти листа)
    'calendar_app',     # 📅 Календар
    'worktime',         # ⏱ Робочий час — askDANTE (прийшов / пішов, проєкти)
    'agent',            # 🤖 Агент Minerva — доручення («на такі листи відповідай так»), після email_assistant
    'suppliers',        # 🏭 Постачальники: категорії, контакти, візитки, аналіз, запити (RFQ) — після email_assistant і projects
    'meetings',         # 🎙 Наради — запис на RAG-ПК, розшифровка й ключові моменти (після projects, crm, calendar_app)
    'product_numbers',  # 🔢 Номери продукції — реєстр номерів плат і виробів у розробці (після projects)
    'bots',             # 🤖 Боти та AI
    'jlcpcb',           # 🔬 JLCPCB виробництво
    'documents',        # 📄 Документи
    'faq',              # ❓ FAQ та підтримка
    'guide',            # 📚 Гід по Minerva (docs/guide/, без моделей)
    'evolve',           # 🧬 Саморозвиток Minerva — побажання від LLM → завдання (MD) → Claude Code на гілці
    'labels_app',       # 🏷️ Етикетки
    'backup',           # 💾 Резервне копіювання
    'scraper_hub',      # 📥 Scraper рахунків (JLCPCB, UPS)
    # ── REST API ──
    'rest_framework',
    'rest_framework.authtoken',
    'django_filters',
    'api',
    # ── Sites ──
    'django.contrib.sites',
]

SITE_ID = 1

_MIDDLEWARE_BASE = [
    "api.middleware.APICorsMiddleware",   # CORS тільки для /api/v1/ (ключ у заголовку, без cookie)
    "api.middleware.APIRequestLogMiddleware",  # журнал запитів ключів API (api/key_limits.py)
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "core.middleware.UserLanguageMiddleware",
    "core.middleware.AuditMiddleware",
    "core.middleware.ModuleAccessMiddleware",
    "accounting.confirmations.gate.AccountingGateMiddleware",   # пароль бухгалтерії (accounting/confirmations)
    "config.middleware.OnboardingMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
# Whitenoise — тільки production (DEBUG=False), щоб не гальмувати локальний dev
if not DEBUG:
    _MIDDLEWARE_BASE.insert(2, "whitenoise.middleware.WhiteNoiseMiddleware")
# gzip — першим (стискає готову сторінку): HTML пошти й замовлень 0,7–2 МБ → у 10–15 разів менше (core/gzip.py)
MIDDLEWARE = ["core.gzip.PageGZipMiddleware"] + _MIDDLEWARE_BASE

ROOT_URLCONF = "tabele.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": [
            "django.template.context_processors.debug",
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
            "django.template.context_processors.i18n",
            "core.context_processors.user_modules",
            "core.context_processors.language_context",
            "core.context_processors.ui_context",
            "core.context_processors.public_registration",
        ]},
    }
]

WSGI_APPLICATION = "tabele.wsgi.application"

if os.getenv("DB_HOST"):
    # Production (Docker / Synology) — PostgreSQL
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("DB_NAME", "tabele"),
            "USER": os.getenv("DB_USER", "tabele"),
            "PASSWORD": os.getenv("DB_PASSWORD", "tabele"),
            "HOST": os.getenv("DB_HOST", "localhost"),
            "PORT": os.getenv("DB_PORT", "5432"),
        }
    }
else:
    # Local dev без PostgreSQL — SQLite
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "uk"
TIME_ZONE = "Europe/Berlin"
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ('uk', 'Українська'),
    ('en', 'English'),
    ('de', 'Deutsch'),
    ('ru', 'Русский'),
]

LOCALE_PATHS = [
    BASE_DIR / 'locale',
]

STATIC_URL  = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
if not DEBUG:
    STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
MEDIA_URL   = "/media/"
MEDIA_ROOT  = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTHENTICATION_BACKENDS = [
    "core.auth_backend.EmailOrUsernameBackend",
]

# ── Email ─────────────────────────────────────────────────────────────────────
# Console backend: лист з'явиться в docker logs, не на реальний email.
# Для реального SMTP — налаштуй NotificationSettings в адмін-панелі,
# або встанови EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
# та EMAIL_HOST / EMAIL_PORT / EMAIL_HOST_USER / EMAIL_HOST_PASSWORD через env.
EMAIL_BACKEND = 'config.email_backend.NotificationSettingsEmailBackend'

# Самореєстрація нових фірм (/register/, tabele/views.py) — лише для сайту продажу Minerva. На робочій установці
# всі акаунти в одній базі: зареєстрований сторонній бачив би дані цієї фірми. Тому за замовчуванням вимкнено;
# увімкнено — реєстрація лише підтверджує email, доступ відкриває адміністратор вручну.
PUBLIC_REGISTRATION = os.getenv("MINERVA_PUBLIC_REGISTRATION", "0") == "1"
# 🔌 OAuth для MCP-сервера (api/oauth.py: Claude.ai «Custom connector», ChatGPT…); 0 — вимкнути
MCP_OAUTH = os.getenv("MINERVA_MCP_OAUTH", "1") != "0"
DEFAULT_FROM_EMAIL = 'Minerva BI <noreply@minerva-bi.local>'
PASSWORD_RESET_TIMEOUT = 259200  # 3 дні

# ── Локальний шлях для збереження документів замовлень ──────────────────────
# Файли зберігаються: LOCAL_DOCS_BASE_PATH / {source} / {DD.MM.YYYY} / {order_number} /
LOCAL_DOCS_BASE_PATH = os.getenv(
    "LOCAL_DOCS_BASE_PATH",
    r"C:\Users\prymv\Documents\projekt\Post und Zoll"
)

# ── Резервне копіювання ───────────────────────────────────────────────────────
BACKUP_DIR = os.getenv(
    "BACKUP_DIR",
    str(BASE_DIR / "backups")
)
# Ім'я Docker-контейнера з PostgreSQL (для `docker exec pg_dump`)
# Перевірити: docker ps --filter name=db
BACKUP_DB_CONTAINER = os.getenv("BACKUP_DB_CONTAINER", "tabele_mvp-db-1")
# Повний шлях до docker.exe (Django-процес може не бачити docker у PATH)
BACKUP_DOCKER_EXE = os.getenv(
    "BACKUP_DOCKER_EXE",
    r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
)

# ── Logging ──────────────────────────────────────────────────────────────────
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'simple': {'format': '[%(levelname)s] %(name)s: %(message)s'},
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'WARNING',
    },
    'loggers': {
        'django': {'handlers': ['console'], 'level': 'INFO', 'propagate': False},
        # Minerva apps — show errors in console
        'email_assistant': {'handlers': ['console'], 'level': 'DEBUG' if DEBUG else 'WARNING', 'propagate': False},
        'bots':            {'handlers': ['console'], 'level': 'WARNING', 'propagate': False},
        'ai_assistant':    {'handlers': ['console'], 'level': 'WARNING', 'propagate': False},
    },
}

# ── Django REST Framework ─────────────────────────────────────────────────────
# Журнал запитів ключів API (📜 Журнал API) — скільки днів зберігати (manage.py api_log_cleanup)
API_LOG_DAYS = int(os.getenv("API_LOG_DAYS", "60"))

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "api.authentication.APIKeyAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "api.permissions.HasAPIKeyScope",
    ],
    "DEFAULT_PAGINATION_CLASS": "api.pagination.APIPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.OrderingFilter",
    ],
    "DEFAULT_RENDERER_CLASSES": (
        [
            "api.renderers.KeyJSONRenderer",
            "rest_framework.renderers.BrowsableAPIRenderer",
        ]
        if DEBUG
        else ["api.renderers.KeyJSONRenderer"]   # JSON з обмеженнями ключа (поля, записів за добу)
    ),
    "DEFAULT_THROTTLE_CLASSES": ["api.throttling.APIKeyRateThrottle", "api.throttling.APIKeyQuotaThrottle"],
    "DEFAULT_THROTTLE_RATES": {"apikey": os.getenv("API_RATE_LIMIT", "120/min"),
                               "knowledge": os.getenv("KNOWLEDGE_RATE_LIMIT", "600/min"),
                               "meetings": os.getenv("MEETINGS_RATE_LIMIT", "300/min")},
    "COERCE_DECIMAL_TO_STRING": False,
}

# База знань для RAG: стале позначення цього середовища/БД (напр. sevskiy-prod, dev-claude).
# Без нього маршрути /api/v1/knowledge/ відповідають 503 instance_not_configured.
MINERVA_INSTANCE_ID = os.getenv("MINERVA_INSTANCE_ID", "")
# «📂 Джерела знань»: де Minerva може читати папки (крім knowledge_sources у проєкті й у MEDIA) — змонтовані в Docker
# шляхи через кому, напр. MINERVA_KNOWLEDGE_ROOTS=/knowledge (rag_assistant/knowledge_sources.py)
KNOWLEDGE_SOURCE_ROOTS = [p.strip() for p in os.getenv("MINERVA_KNOWLEDGE_ROOTS", "").replace(";", ",").split(",")
                          if p.strip()]

# Хуки ModuleAccessMiddleware {розділ: функція}: розділ відкривається (і видно в меню), якщо хук повернув True
# (права на базу знань — rag_assistant/access.py)
MODULE_ACCESS_HOOKS = {"rag_assistant": "rag_assistant.access.module_access",
                       "api": "api.access.module_access"}   # «API ключі» — тим, хто має 🔑 чи 🔌

# Звідки приймати X-Real-IP / X-Forwarded-For (core.utils.client_ip): наш зворотний проксі — DSM на тому самому NAS
# і мережі Docker. Запит напряму на порт Minerva з інших адрес — лише REMOTE_ADDR (заголовки підробляються).
TRUSTED_PROXIES = [n.strip() for n in os.getenv(
    "MINERVA_TRUSTED_PROXIES",
    "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7").replace(";", ",").split(",") if n.strip()]
