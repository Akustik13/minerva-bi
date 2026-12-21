"""Розділ «Інтернет-магазин»: магазини, асортимент і ціни кожного магазину, масові дії."""
import json
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.db.models import Count, Q
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from inventory.admin import ProductShopFilter
from inventory.category_badges import CategoryValuesFilter
from inventory.services.stock import annotate_stock
from inventory.param_filters import ListingParamFilter, panel_context
from inventory.thumbs import ListingMediaFilter

from core.admin_actions import GroupedActionsMixin

from . import services
from .admin_lots import ListingLotForm, LotFilter, LotForm, apply_lot_form, listing_panel, lot_cell
from .admin_payments import ShopForm, stripe_tools
from .models import (ShippingZone, Shop, ShopListing, ShopPortalAction, ShopPriceTier, ShopProduct, ShopSearchQuery,
                     ShopSettings, ShopStaff)
from .countries import catalog as country_catalog, name as country_name
from .shipping import clean_overrides, delivery_label, parse_countries


# ── Налаштування цін (синглтон) ──────────────────────────────────────────────

class ShopSettingsForm(forms.ModelForm):
    """Курси й шаблон ступенів зберігаються як JSON; на сторінці — таблиці (shopsettings/change_form.html).
    Тут — перевірка значень, щоб у налаштування не потрапило сміття."""

    class Meta:
        model = ShopSettings
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "fx_rates" in self.fields:
            self.fields["fx_rates"].help_text = "Курс — скільки одиниць валюти магазину коштує 1 одиниця іншої валюти."
        if "price_breaks" in self.fields:
            self.fields["price_breaks"].help_text = "Ступінь 1 шт. — базова ціна; тут лише ступені від 2 шт."

    def clean_fx_rates(self):
        import re
        raw = self.cleaned_data.get("fx_rates") or {}
        if not isinstance(raw, dict):
            raise forms.ValidationError("Очікується список «валюта → курс».")
        out = {}
        for cur, rate in raw.items():
            cur = str(cur).strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", cur):
                raise forms.ValidationError(f"«{cur}»: код валюти з 3 латинських літер, напр. USD.")
            try:
                rate = Decimal(str(rate).replace(",", "."))
            except (InvalidOperation, ValueError):
                raise forms.ValidationError(f"{cur}: курс має бути числом.")
            if rate <= 0:
                raise forms.ValidationError(f"{cur}: курс має бути більше 0.")
            out[cur] = float(rate)
        return out

    def clean_price_breaks(self):
        try:
            return services.parse_price_breaks(self.cleaned_data.get("price_breaks") or [])
        except ValueError as e:
            raise forms.ValidationError(str(e))


@admin.register(ShopSettings)
class ShopSettingsAdmin(admin.ModelAdmin):
    form = ShopSettingsForm
    change_form_template = "admin/shop/shopsettings/change_form.html"
    fieldsets = [
        ("Ціноутворення", {"fields": ["default_markup", "rounding"]}),
        ("Курси валют (для базових цін)", {
            "fields": ["fx_rates"],
            "description": "Якщо базові ціни товару в іншій валюті, ніж магазин (напр. USD з DigiKey, а магазин EUR). "
                           "Після збереження позиції з базовими цінами перераховуються автоматично.",
        }),
        ("Шаблон ступенів цін (як на DigiKey)", {
            "fields": ["price_breaks", "price_breaks_preview"],
            "description": "Знижка у % від ціни за 1 шт. Застосовується дією «Згенерувати ступені цін» "
                           "в «Асортимент і ціни» і кнопкою «Знижки за шаблоном» у базових цінах товару. "
                           "Спільний для всіх магазинів.",
        }),
        ("🔢 Kundennummer і номери документів", {
            "fields": ["customer_number_start"],
            "description": "Кожен покупець веб-магазину (і гість) отримує Kundennummer з першим замовленням або "
                           "реєстрацією — одну на клієнта CRM, спільну для всіх магазинів. Номери документів "
                           "замовлень з сайту: PO-<Kundennummer>-001 (Bestellnummer), OC (Auftragsbestätigung), "
                           "CI (Rechnung), PI (Proforma), PL (Lieferschein) — окремий лічильник для кожного виду "
                           "й клієнта. Видані номери — «🔢 Kundennummern».",
        }),
    ]
    readonly_fields = ["price_breaks_preview"]

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        home = getattr(Shop.objects.filter(is_default=True).first(), "currency", None) or "EUR"
        extra_context = {**(extra_context or {}), "home_currency": home}
        return super().changeform_view(request, object_id, form_url, extra_context)

    def has_add_permission(self, request):
        return not ShopSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        return redirect(reverse("admin:shop_shopsettings_change", args=[ShopSettings.get().pk]))

    @admin.display(description="Приклад для ціни 100,00")
    def price_breaks_preview(self, obj):
        rows = [(1, "100,00", "—")]
        for step in sorted(obj.price_breaks or [], key=lambda s: int(s["min_qty"])):
            price = services.round_price(Decimal(100) * (100 - Decimal(str(step["discount"]))) / 100, obj.rounding)
            rows.append((step["min_qty"], f"{price:.2f}".replace(".", ","), f'−{step["discount"]} %'))
        body = format_html_join("", "<tr><td>{} шт.</td><td>{}</td><td>{}</td></tr>", rows)
        return format_html('<table style="min-width:280px"><tr><th>Кількість</th><th>Ціна/шт.</th>'
                           '<th>Знижка</th></tr>{}</table>', body)


# ── Магазини ─────────────────────────────────────────────────────────────────

class CountryPickerWidget(forms.Widget):
    """Країни зони — прихований JSON-список; редактор (регіони, галочки, винятки) малює JS у картці магазину
    (templates/admin/shop/shop/change_form.html)."""

    def format_value(self, value):
        if isinstance(value, (list, tuple)):
            return json.dumps(list(value))
        return value or "[]"

    def render(self, name, value, attrs=None, renderer=None):
        attrs = attrs or {}
        return format_html('<div class="ship-picker" data-field="{}"><input type="hidden" name="{}" id="{}" value="{}">'
                           '<div class="ship-picker-ui">⏳</div></div>',
                           name, name, attrs.get("id", "id_" + name), self.format_value(value))


class ShippingZoneForm(forms.ModelForm):
    countries = forms.CharField(label="Країни", widget=CountryPickerWidget, required=False)
    overrides = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = ShippingZone
        fields = ["name", "price", "free_shipping", "delivery_days_min", "delivery_days_max", "is_active",
                  "sort_order", "countries", "overrides"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.initial["overrides"] = json.dumps(self.instance.overrides or {})
        else:
            self.initial.setdefault("overrides", "{}")
        for f in ("delivery_days_min", "delivery_days_max"):
            self.fields[f].widget.attrs.update({"style": "width:5em", "min": 0, "max": 365})
        self.fields["sort_order"].widget.attrs.update({"style": "width:5em"})

    def clean_countries(self):
        raw = (self.cleaned_data.get("countries") or "").strip()
        try:  # редактор надсилає JSON; без JavaScript — текст «DE, AT, EU»
            value = json.loads(raw) if raw.startswith("[") else raw
            codes = parse_countries(value)
        except (ValueError, TypeError) as e:
            raise forms.ValidationError(str(e))
        if not codes:
            raise forms.ValidationError("Оберіть хоча б одну країну.")
        return codes

    def clean(self):
        d = super().clean()
        lo, hi = d.get("delivery_days_min"), d.get("delivery_days_max")
        if lo is not None and hi is not None and lo > hi:
            self.add_error("delivery_days_max", "«До» менше за «від».")
        try:
            raw = json.loads(d.get("overrides") or "{}")
            d["overrides"] = clean_overrides(raw, d.get("countries") or [])
        except ValueError as e:
            self.add_error(None, f"Винятки по країнах: {e}")
        return d


class ShippingZoneFormSet(forms.BaseInlineFormSet):
    """Країна може бути лише в одній активній зоні магазину."""

    def clean(self):
        super().clean()
        seen = {}
        for f in self.forms:
            d = getattr(f, "cleaned_data", None) or {}
            if not d or d.get("DELETE") or not d.get("is_active"):
                continue
            for c in d.get("countries") or []:
                if c in seen:
                    raise forms.ValidationError(f"{country_name(c)} є і в «{seen[c]}», і в «{d.get('name')}».")
                seen[c] = d.get("name")


class ShopStaffInline(admin.TabularInline):
    model = ShopStaff
    extra = 0
    autocomplete_fields = ["user"]
    fields = ["user", "role", "is_active", "last_site_login"]
    readonly_fields = ["last_site_login"]
    verbose_name = "Користувач з доступом до адмінки сайту"
    verbose_name_plural = ("👥 Доступ до адмінки сайту (/admin/ на сайті) — вхід логіном і паролем Minerva; "
                           "адміністратор — усі налаштування й ключі, менеджер — без ключів, перегляд — лише бачить")


class ShippingZoneInline(admin.StackedInline):
    model = ShippingZone
    form = ShippingZoneForm
    formset = ShippingZoneFormSet
    extra = 0
    readonly_fields = ["dk_code"]
    fieldsets = [(None, {"fields": [("name", "price", "free_shipping", "is_active"),
                                    ("delivery_days_min", "delivery_days_max", "sort_order", "dk_code"),
                                    "countries", "overrides"]})]
    verbose_name = "Зона доставки"
    verbose_name_plural = "🚚 Зони доставки — куди доставляємо, за скільки і як швидко (нетто)"


class CopyShopForm(forms.Form):
    name = forms.CharField(label="Назва нового магазину", max_length=100)
    slug = forms.CharField(
        label="Код (джерело замовлень)", max_length=32,
        validators=Shop._meta.get_field("slug").validators,
        help_text="Латиниця в нижньому регістрі, цифри, - і _. Записується в замовлення нового сайту як «Джерело».")
    url = forms.URLField(label="Адреса сайту", required=False, help_text="Можна вказати пізніше в картці магазину.")
    listings = forms.BooleanField(label="Асортимент і ціни (зі ступенями)", required=False, initial=True)
    zones = forms.BooleanField(label="Зони доставки", required=False, initial=True)
    templates = forms.BooleanField(label="Шаблони листів покупцям", required=False, initial=True)

    def clean_slug(self):
        slug = self.cleaned_data["slug"].strip()
        if Shop.objects.filter(slug=slug).exists():
            raise forms.ValidationError("Такий код уже є — оберіть інший.")
        return slug


@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ["name", "roadmap_list_col", "slug", "is_default", "is_active", "currency", "listings_col",
                    "shipping_col", "orders_col", "keys_col", "review_col"]
    list_editable = ["is_active"]
    ordering = ["-is_default", "name"]  # з annotate(Count) Meta.ordering не діє
    form = ShopForm
    readonly_fields = ["created_at", "roadmap_col", "search_col", "keys_col", "connection_col", "zones_tools",
                       "accounts_tools",
                       "mail_tools", "mail_map_col", "order_flow_col", "intake_col", "publish_col",
                       "site_mail_col",
                       "stripe_col", "transfers_col", "site_docs_col", "bridge_col",
                       "assistant_col", "assistant_test_col", "site_admin_col"]
    inlines = [ShippingZoneInline, ShopStaffInline]
    autocomplete_fields = ["intake_notify", "intake_handover", "publish_notify"]
    actions = ["action_copy", "action_default_zones", "action_import_dk_zones"]
    fieldsets = [
        ("🧭 Підключення магазину — що зроблено і що далі", {
            "fields": ["roadmap_col"],
            "description": "Кроки від назви до першого замовлення: ✓ готово, ! працює, але варто поправити, "
                           "номер — ще не зроблено. «Зробити ↓» веде до потрібного поля на цій сторінці.",
        }),
        (None, {"fields": ["name", "public_name", "slug", "url", "currency", "is_active", "is_default", "is_test",
                           "test_affects_stock", "media_enabled", "notes"]}),
        ("🔎 Пошук на сайті", {
            "classes": ["collapse"],
            "fields": ["search_assist", "search_ai_model", "search_ai_daily_limit", "search_col"],
            "description": "Підказки під полем пошуку на сайті. Будь-який збій — сайт шукає як звичайно; на сайті "
                           "підказки можна вимкнути в /admin/ → «Магазин».<ul style='margin:6px 0 0 18px'>"
                           "<li><b>Правила</b> — без AI, безкоштовно: частота, роз'єм і стандарт у запиті, схожі "
                           "товари, кабелі, наступник, «часто купують разом».</li>"
                           "<li><b>AI-підказки Claude</b> — Minerva питає Claude з каталогом магазину ключем Anthropic "
                           "з «Minerva AI → Налаштування». Платно (рахунок у Claude Console), з денним лімітом; "
                           "витрати — нижче.</li>"
                           "<li><b>AI-підказки RAG</b> — Minerva до Anthropic не звертається: запит іде до нашого RAG "
                           "(адреса й ключ — «📚 Помічник по продукції»), відповідь за даташитами за 5–20 с. Платно чи ні, "
                           "вирішує модель на RAG-ПК (RAG Documents → Налаштування): <b>ollama</b> (qwen2.5:7b) — "
                           "локально й безкоштовно; <b>anthropic / openai</b> — платить RAG своїм ключем. Чим RAG "
                           "відповідав востаннє — рядок «RAG відповідає» нижче.</li>"
                           "<li><b>Claude і RAG разом</b> — обидва блоки, щоб порівняти; блок Claude платний завжди."
                           "</li></ul>",
        }),
        ("🚚 Доставка", {
            "fields": ["free_shipping_enabled", "free_shipping_threshold", "zones_tools"],
            "description": "Куди доставляємо — зони внизу сторінки. Зона — правило (ціна, термін доставки, "
                           "безкоштовна доставка) для своїх країн; країни вибираються списком по регіонах (ЄС, "
                           "Європа, Азія, Африка …), окрема країна може мати виняток — свою ціну чи термін (⚙). "
                           "Замовити можуть лише покупці з країн зон; без зон сайт використовує власні налаштування. "
                           "Швидкий старт: «🌍 Створити базові зони» або «⬇️ Імпортувати з DigiKey».",
        }),
        ("✉️ Пошта магазину", {
            # mail_reply_to … site_order_confirmation — керує таблиця «Хто що кому шле» (рядки форми JS ховає)
            "fields": ["mail_map_col", "mail_from_name", "mail_footer", "team_lang", "mail_tools", "site_mail_col",
                       "mail_reply_to", "team_emails", "mail_welcome", "team_notify_registration",
                       "team_notify_telegram", "team_telegram", "site_order_confirmation"],
            "description": "Усі листи магазину в одній таблиці: ① з якої скриньки йде кожна група листів, ② листи "
                           "покупцю і ③ листи команді — хто надсилає (Minerva чи сайт), від якої адреси, кому, копія "
                           "й прихована копія. Скриньку магазину додайте в Minerva як акаунт пошти (Email → Акаунти): "
                           "тоді відповіді покупців потрапляють у пошту Minerva й прив'язуються до клієнта в CRM.",
        }),
        ("👤 Особистий кабінет покупців", {
            "fields": ["accounts_enabled", "accounts_tools"],
            "description": "Реєстрація з підтвердженням email, вхід, скидання пароля, статус замовлень і кошик "
                           "на сайті. Акаунти зберігаються лише в Minerva; сайт тримає тільки ключ сесії в cookie. "
                           "Ключу сайту додайте права «Акаунти покупців — читання» і «— запис». "
                           "Листи покупцям надсилає Minerva — з «✉️ Пошта магазину» вище.",
        }),
        ("🚦 Шлях замовлення — хто що рухає", {
            "fields": ["order_flow_col", "shipped_on"],
            "description": "Статуси замовлення з сайту за вашими налаштуваннями: хто переводить далі і що тоді "
                           "відбувається. Тут же — коли замовлення стає «Відправлено»; решта — за посиланнями в рядках.",
        }),
        ("📥 Прийом замовлень — портал сайту /marketplace/", {
            "fields": ["intake_mode", "intake_hours", "intake_ship", "intake_ship_mail", "intake_notify",
                       "intake_handover", "intake_col"],
            "description": "Як на порталі продавця DigiKey: нове замовлення спершу приймають («✓ Прийняти» — "
                           "«В обробці», «✕ Відхилити» — «Скасовано»), потім відправляють з трек-номером. У порталі "
                           "сайту це роблять люди з «👥 Доступ до адмінки сайту» (адміністратор, менеджер) з правом "
                           "змінювати замовлення в Minerva — тим самим шляхом, що картка замовлення (склад, CRM, "
                           "сповіщення, історія). Ці ж налаштування адміністратор сайту бачить і змінює в порталі.",
        }),
        ("⬆️ Публікація товарів — портал сайту /marketplace/", {
            "fields": ["publish_mode", "publish_notify", "publish_col"],
            "description": "Як «Products» на порталі продавця DigiKey: команда магазину в порталі сайту пропонує новий "
                           "товар або зміну наявного (назва, параметри, фото, даташит, ціна й ступені, лот, "
                           "видимість). Пропонує адміністратор і менеджер сайту, публікує — адміністратор сайту в "
                           "порталі або хтось у Minerva («⬆️ Товари з порталу»); запис — з правами цієї людини на "
                           "товари й асортимент магазину.",
        }),
        ("💳 Способи оплати на сайті", {
            "fields": ["payment_methods", "payment_default", "invoice_auto_send", "paid_order_status"],
            "description": "Які способи оплати бачить покупець у касі. Minerva також перевіряє вибір у кожному "
                           "замовленні: вимкнений спосіб не приймається.",
        }),
        ("💶 Перекази за замовленнями (Vorkasse, Rechnung)", {
            "fields": ["transfers_col"],
            "description": "Сайт сам читає надходження на рахунок і розпізнає перекази з номером замовлення в "
                           "призначенні. Minerva кожні 30 хв забирає з сайту ці записи (номер, дата, сума — без імен і "
                           "рахунків) і звіряє з усіма замовленнями магазину: сума збіглась — «Оплачено» і далі правило "
                           "«Після оплати — статус»; сума інша, замовлення скасоване чи номера немає — сповіщення "
                           "команді й кнопки в картці замовлення. На сайті потрібен файл api/shop/payment-check.php.",
        }),
        ("🔁 Обмін даними з сайтом (Datenaustausch)", {
            "classes": ["collapse"],
            "fields": ["bridge_fields", "bridge_documents", "bridge_backchannel", "bridge_events",
                       ("duty_OC", "duty_CI"), ("duty_copy", "duty_reminder"), ("duty_prepay", "duty_team"),
                       "bridge_col"],
            "description": "Розширений обмін із сайтом: номер замовлення клієнта, повторні замовлення без дублів, "
                           "суми, оплата й відправка з доказами, митні дані позицій, версії документів, квитанції "
                           "сайту про надіслане й події. Кожен перемикач — окремо для цього магазину; вимкнено — "
                           "сайт отримує все як раніше. «Хто відповідає» записується в кожне нове замовлення: "
                           "Minerva сама не створює й не надсилає документ, за який відповідає сайт. Опис полів — "
                           "<a href='/guide/shop/site-bridge/'>📚 Гід → «Обмін даними з сайтом»</a>.",
        }),
        ("📄 Документи з сайту (Bestellbestätigung, Rechnung)", {
            "fields": ["site_docs_col"],
            "description": "Документи, які сайт сам формує й надсилає покупцю, Minerva кожні 30 хв забирає й кладе PDF "
                           "у теку замовлення: їх видно в картці замовлення, у порталі магазину й у кабінеті "
                           "покупця. На сайті потрібен файл api/shop/order-documents.php.",
        }),
        ("💳 Оплата Stripe", {
            "fields": ["stripe_secret_key", "stripe_webhook_secret", "stripe_clear", "stripe_publishable_key",
                       "stripe_embedded", "stripe_poll_minutes", "stripe_col"],
            "description": "Щоб покупці бачили Stripe, відмітьте «Онлайн через Stripe» у способах оплати вище. "
                           "Покупець обирає на сайті «Kreditkarte / Online (Stripe)» і платить на сторінці Stripe Checkout; "
                           "суму рахує Minerva (нетто + доставка + ПДВ). Після оплати Stripe повідомляє Minerva "
                           "(вебхук) — замовлення стає «Оплачено». Способи оплати (картки, Apple/Google Pay, SEPA, Klarna …) "
                           "вмикаються в Stripe → Settings → Payment methods. Спершу перевірте в тестовому режимі (sk_test_…).",
        }),
        ("🤖 Помічник Minerva на сайті", {
            "fields": ["assistant_mode", "assistant_backend", "assistant_url", "assistant_key", "assistant_clear",
                       "assistant_col", "assistant_test_col"],
            "description": "Кнопка «Minerva» (чат з відповідями з даташитів і каталогу) на сайті магазину. "
                           "«Вимкнено» — кнопки на сайті немає; «Увімкнено» — є. Відповіді: «RAG API» — той самий "
                           "сервіс і ключ, що в «Помічник по продукції» (Minerva AI → ⚙️ Налаштування помічника), "
                           "працює з будь-якого хостингу, поля адреси й ключа нижче тоді не потрібні; «Веб-міст» — "
                           "адреса й ключ нижче (порожні — з private/minerva-config.php), лише з локальної мережі. "
                           "Сайт перевіряє раз на хвилину; що він бачить — «🔌 Перевірити зв'язок із сайтом» нижче.",
        }),
        ("🌐 Адмінка сайту", {
            "fields": ["site_admin_col"],
            "description": "На сайті — сторінка /admin/: ключі, паролі, оплата, пошта, магазин без перенесення файлів. "
                           "Хто має доступ — таблиця «👥 Доступ до адмінки сайту» внизу. Новий сайт підключається "
                           "кодом: Minerva сама видає йому ключ API й налаштовує вебхук.",
        }),
        ("Підключення", {"fields": ["keys_col", "connection_col"],
                         "description": "Сайт підключається ключем API, який видає лише Minerva: Адмін → REST API → "
                                        "API Токени → поле «Магазин». На сайті ключ лежить у private/shop-config.php "
                                        "('minerva_token')."}),
    ]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "mail_sender":
            from email_assistant.models import EmailAccount
            kwargs["queryset"] = EmailAccount.objects.filter(is_active=True).select_related("user")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "invoice_auto_send" in form.base_fields:   # налаштування рахунків — лише з правом на них
            form.base_fields["invoice_auto_send"].disabled = not request.user.has_perm("sales.change_invoicesettings")
        widget = form.base_fields.get("mail_sender") and form.base_fields["mail_sender"].widget
        if widget is not None:  # акаунти пошти створюються в розділі «Email», не звідси
            widget.can_add_related = widget.can_change_related = widget.can_delete_related = False
            widget.can_view_related = False
        return form

    @admin.display(description="Зараз")
    def bridge_col(self, obj):
        from .admin_bridge import shop_status
        return shop_status(obj)

    @admin.display(description="Стан Stripe")
    def stripe_col(self, obj):
        return stripe_tools(obj)

    @admin.display(description="Стан")
    def transfers_col(self, obj):
        from .admin_transfers import card_html
        return card_html(obj)

    @admin.display(description="Стан")
    def site_docs_col(self, obj):
        from .admin_site_documents import card_html
        return card_html(obj)

    def _stripe_check_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        from . import payments
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        try:
            self.message_user(request, payments.check_key(shop))
        except payments.PaymentError as e:
            self.message_user(request, f"❌ {e.message}", messages.ERROR)
        return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))

    @admin.display(description="Стан")
    def accounts_tools(self, obj):
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        from .admin_accounts import account_status
        st = account_status(obj)
        n = obj.customers.count()
        pending = obj.customers.filter(email_verified_at__isnull=True).count()
        no_scope, links = st["missing"], st["links"]
        return format_html(
            '<div><a href="{}">Акаунтів: {}</a>{}</div>'
            '<div style="margin-top:4px">Сторінка кабінету: {}</div>'
            '{}{}',
            reverse("admin:shop_shopcustomer_changelist") + f"?shop__id__exact={obj.pk}", n,
            f" · очікують підтвердження: {pending}" if pending else "",
            format_html_join(" · ", '<a href="{}" target="_blank" rel="noopener">{}</a>',
                             ((u, lang) for lang, u in links.items())) if links
            else "ще невідома (заповниться з першого запиту сайту)",
            format_html('<div style="margin-top:4px;background:#fff3e0;color:#6d3500;border-left:3px solid #ef6c00;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">⚠ Ключам без прав «Акаунти покупців»: {}</div>',
                        ", ".join(no_scope)) if no_scope else "",
            format_html('<div style="margin-top:4px;background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">⚠ {}</div>', st["link_error"]) if st["link_error"] else "")

    @admin.display(description="Кроки")
    def roadmap_col(self, obj):
        """Дорожня карта підключення (shop/onboarding.py)."""
        if not obj or not obj.pk:
            return "Спершу збережіть магазин — тоді тут з'являться кроки підключення й підказки."
        from django.template.loader import render_to_string
        from . import onboarding
        items = onboarding.steps(obj)
        s = onboarding.summary(items)
        return render_to_string("admin/shop/shop/roadmap.html", {
            "steps": items, "sum": s, "pct": round(100 * s["passed"] / s["required"]) if s["required"] else 100})

    @admin.display(description="Підключення")
    def roadmap_list_col(self, obj):
        from . import onboarding
        s = onboarding.summary(onboarding.steps(obj))
        url = reverse("admin:shop_shop_change", args=[obj.pk])
        test = format_html(' <span title="Тестовий магазин — окрема нумерація TEST-…">🧪</span>') if obj.is_test else ""
        if s["complete"]:
            return format_html('<a href="{}" style="color:#7bc67b">✅ працює</a>{}{}', url,
                               format_html(' <span style="color:#f0b35a">· ! {}</span>', s["warnings"])
                               if s["warnings"] else "", test)
        return format_html('<a href="{}" style="background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">⛔ критичних {}</a>{}<div class="help">далі: {}</div>', url,
                           s["critical"], test, s["next"]["title"] if s["next"] else "—")

    @admin.display(description="Стан і витрати")
    def search_col(self, obj):
        """Режим, готовність AI, токени за сьогодні й загалом, найчастіші запити без результатів."""
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        from . import search_assist
        from .models import ShopSearchQuery
        u = search_assist.usage(obj)
        total = u.get("total") or {}
        problem = search_assist.ai_ready(obj) if obj.search_assist in obj.SEARCH_WITH_AI else ""
        rag_problem = search_assist.rag_ready(obj) if obj.search_assist in obj.SEARCH_WITH_RAG else ""
        rag_model = search_assist.rag_model_text(obj)
        rag_paid = rag_model and search_assist.rag_is_local(obj) is False
        rag_line = lambda d: (f"завдань {d.get('rag_calls', 0)} · з кешу {d.get('rag_cached', 0)} · "  # noqa: E731
                              f"RAG зайнятий {d.get('rag_busy', 0)} · зупинено покинутих {d.get('rag_cancelled', 0)} · "
                              f"запасний пошук по даташитах {d.get('rag_fallback', 0)} · "
                              f"помилок {d.get('rag_errors', 0)}")
        line = lambda d: (f"викликів {d.get('calls', 0)} · з кешу {d.get('cached', 0)} · помилок {d.get('errors', 0)} · "  # noqa: E731
                          f"витрачено ≈ {search_assist.spent(d)} · "
                          f"токенів: вхід {d.get('input', 0)}, з кешу промпту {d.get('cache_read', 0)}, "
                          f"запис у кеш {d.get('cache_write', 0)}, відповідь {d.get('output', 0)}")
        zero = list(ShopSearchQuery.objects.filter(shop=obj, zero_results__gt=0).order_by("-zero_results", "-last_at")
                    .values_list("query", "zero_results")[:8])
        report = reverse("admin:shop_shopsearchquery_changelist") + f"?shop__id__exact={obj.pk}"
        return format_html(
            '{}{}<div>AI сьогодні: {} з {}</div><div style="opacity:.8">AI загалом: {}</div>'
            '<div style="opacity:.65;font-size:.9em">≈ за цінами Anthropic API для моделі, що відповіла, без ПДВ; '
            'точна сума за всі AI-функції Minerva — Claude Console → Usage / Cost. RAG-підказки токенів Anthropic '
            'не витрачають.</div>'
            '<div style="margin-top:6px">RAG сьогодні: {} з {}</div><div style="opacity:.8">RAG загалом: {}</div>{}{}'
            '<div style="margin-top:6px">Шукали й не знайшли: {}</div><div style="margin-top:6px"><a href="{}">'
            '🔎 Усі запити на сайті →</a></div>',
            format_html('<div style="background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">⚠ AI: {}</div>', problem) if problem else "",
            format_html('<div style="background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">⚠ RAG: {}</div>', rag_problem) if rag_problem else "",
            line(u), obj.search_ai_daily_limit, line(total),
            rag_line(u), obj.search_ai_daily_limit, rag_line(total),
            format_html('<div style="{}">{}</div>', "background:#fff3e0;color:#6d3500;border-left:3px solid #ef6c00;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5" if rag_paid else "", rag_model)
            if rag_model else "",
            format_html(
                '<div style="margin-top:6px"><button type="button" class="button" data-url="{}" onclick="'
                "var b=this,s=b.nextElementSibling,t=document.querySelector('[name=csrfmiddlewaretoken]');"
                "s.style.cssText='';s.textContent='Запитую RAG-ПК…';"
                "fetch(b.dataset.url,{{method:'POST',credentials:'same-origin',headers:{{'X-CSRFToken':t?t.value:''}}}})"
                ".then(function(r){{return r.json()}}).then(function(d){{s.textContent=d.text;"
                "s.style.cssText=d.ok?(d.local?'background:#e8f5e9;color:#1b5e20;border-left:3px solid #2e7d32;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5':'background:#fff3e0;color:#6d3500;border-left:3px solid #ef6c00;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5'):'background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5'}})"
                ".catch(function(){{s.textContent='Немає відповіді від Minerva';s.style.cssText='background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5'}})"
                '">🔄 Запитати RAG-ПК, яка модель зараз</button> <span></span> '
                '<a href="{}#rag-pc" style="margin-left:8px">🖥 RAG-ПК: що зараз робить →</a></div>',
                reverse("admin:shop_shop_rag_model", args=[obj.pk]),
                reverse("admin:rag_assistant_ragsettings_change", args=[1])),
            format_html_join(", ", "«{}» ×{}", zero) if zero else "—", report)

    @admin.display(description="Хто що кому шле")
    def mail_map_col(self, obj):
        """Карта пошти магазину (shop/mail_map.py): скриньки, кожен лист — хто, від кого, кому, копії."""
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        from . import mail_map
        return mail_map.render(obj)

    @admin.display(description="Шлях замовлення")
    def order_flow_col(self, obj):
        """Статуси замовлення з сайту — хто рухає й що тоді відбувається (shop/order_flow.py, лише читання)."""
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        from . import order_flow
        return order_flow.render(obj)

    @admin.display(description="Останні дії в порталі")
    def intake_col(self, obj):
        """Хто що зробив із замовленнями в порталі сайту (ShopPortalAction) і адреса порталу."""
        from django.utils import timezone
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        acts = list(obj.portal_actions.select_related("order")[:8])
        url = (obj.url or "").rstrip("/")
        head = format_html('Портал: <a href="{0}/marketplace/" target="_blank" rel="noopener">{0}/marketplace/</a>',
                           url) if url.startswith("https://") else "Портал — на сайті магазину: /marketplace/"
        if not acts:
            return format_html("{}<br>Ще ніхто нічого не робив у порталі.", head)
        rows = format_html_join("", "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>", (
            (f"{timezone.localtime(a.at):%d.%m %H:%M}", a.order.order_number, a.get_action_display(),
             a.user_name or "—", (a.text or "")[:80]) for a in acts))
        more = reverse("admin:shop_shopportalaction_changelist") + f"?shop__id__exact={obj.pk}"
        return format_html('{}<table class="of-table" style="margin-top:6px">{}</table>'
                           '<div style="margin-top:4px"><a href="{}">Усі дії →</a></div>', head, rows, more)

    @admin.display(description="Пропозиції з порталу")
    def publish_col(self, obj):
        """Останні пропозиції товарів з порталу сайту (shop/portal_products.py) і скільки чекає перевірки."""
        from django.utils import timezone
        from .models import ShopProductRequest as R
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        reqs = list(R.objects.filter(shop=obj).exclude(status=R.DRAFT)[:8])
        url = reverse("admin:shop_shopproductrequest_changelist") + f"?shop__id__exact={obj.pk}"
        pending = R.objects.filter(shop=obj, status=R.PENDING).count()
        head = format_html('<a href="{}&status__exact=pending"><b>⏳ На перевірці: {}</b></a>', url, pending)
        if not reqs:
            return format_html("{}<br>Ще ніхто нічого не пропонував у порталі.", head)
        rows = format_html_join("", '<tr><td>{}</td><td><a href="{}" translate="no">{}</a></td><td>{}</td>'
                                    '<td>{}</td><td translate="no">{}</td></tr>', (
            (f"{timezone.localtime(r.created_at):%d.%m %H:%M}",
             reverse("admin:shop_shopproductrequest_change", args=[r.pk]), r.sku, r.get_kind_display(),
             r.get_status_display(), r.created_by_name or "—") for r in reqs))
        return format_html('{}<table class="of-table" style="margin-top:6px">{}</table>'
                           '<div style="margin-top:4px"><a href="{}">Усі пропозиції →</a></div>', head, rows, url)

    @admin.display(description="Пошта сайтів")
    def site_mail_col(self, obj):
        """Що фактично використовує кожен сайт для своїх листів (звіт сайту + налаштування Minerva)."""
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime
        from . import mail, site_mail
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        acc = site_mail.sender_account(obj)
        from_minerva = obj.site_mail_managed and acc is not None
        team = mail.addresses(obj.team_emails)
        rows = []
        for host, r in (obj.site_mail_reports or {}).items():
            at = parse_datetime(r.get("at") or "")
            if from_minerva:
                uses = f"скринька Minerva {acc.email_address} ({acc.smtp_host})"
                notify, confirm = (", ".join(team) if team else (r.get("notify") or "—")), obj.site_order_confirmation
            else:
                uses = (f"файли сайту: {r.get('from') or '—'} ({r.get('host') or 'SMTP не задано'}"
                        + ("" if r.get("password") else ", без пароля") + ")")
                notify, confirm = r.get("notify") or "—", r.get("confirmation")
            rows.append((host, uses, notify, "так" if confirm else "ні", r.get("recipient") or "—",
                         "так" if site_mail.supports_letters(r) else "ні — старі файли сайту",
                         f"{timezone.localtime(at):%d.%m %H:%M}" if at else "—"))
        warn = site_mail.problem(obj)
        table = format_html(
            '<table style="font-size:12px"><tr><th>Сайт</th><th>Листи йдуть з</th><th>Сповіщення про замовлення</th>'
            '<th>Підтвердження покупцю</th><th>Контактна форма → </th><th>Копії кожного листа</th><th>Звіт</th></tr>'
            '{}</table>',
            format_html_join("", "<tr>" + "<td>{}</td>" * 7 + "</tr>", rows)) if rows else format_html(
            '<div class="help">{}</div>', "Сайти ще не звітували про пошту (звіт — разом із запитом налаштувань, "
                                         "раз на хвилину, коли на сайті щось надсилається або перевіряють зв'язок).")
        return format_html('{}{}', format_html('<div style="background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5;margin-bottom:6px">⚠ {}</div>', warn)
                           if warn else "", table)

    @admin.display(description="Перевірка")
    def mail_tools(self, obj):
        """Сервер листів Minerva, тестовий лист з кожної скриньки, шаблони."""
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        from . import mail
        return format_html(
            '<div>{} <span translate="no">{}</span></div>'
            '<div style="margin-top:8px"><button type="submit" class="button" formaction="{}" formnovalidate>'
            '✉️ Надіслати тестовий лист собі</button> <a class="button" href="{}">📝 Шаблони листів</a> '
            '<a class="button" href="{}">➕ Додати скриньку в Minerva</a> '
            '<span class="help">з кожної різної скриньки ① — по листу; незбережені зміни на сторінці не '
            'зберігаються</span></div>',
            "Кабінет покупця — через:", mail.describe_sender(obj),
            reverse("admin:shop_shop_test_mail", args=[obj.pk]),
            reverse("admin:shop_shopmailtemplate_changelist") + f"?shop__id__exact={obj.pk}",
            reverse("admin:email_assistant_emailaccount_add"))

    @admin.display(description="Зараз")
    def assistant_col(self, obj):
        """Налаштування Minerva + що фактично використовує кожен сайт (з його звіту) + видалення файлу на сайтах."""
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime
        from . import assistant
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        rows = []
        for host, report in (obj.assistant_sites or {}).items():
            eff = assistant.effective(obj, report)
            kind = "RAG API" if eff["backend"] == Shop.ASSISTANT_RAG_API else "веб-міст"
            at = parse_datetime(report.get("at") or "")
            rows.append((
                host, "кнопка є" if eff["on"] and eff["endpoint"] and eff["key_from"] else "кнопки немає",
                f"{kind} {eff['endpoint'] or '— адреси немає'}", eff["url_from"], eff["key_from"] or "немає",
                (("є" + (", вимкнено" if not report.get("file_enabled") else "")
                  + (f" · {report.get('file_url')}" if report.get("file_url") else "")) if report.get("file") else "немає"),
                f"{timezone.localtime(at):%d.%m %H:%M}" if at else "—"))
        table = format_html(
            '<table style="margin-top:6px;font-size:12px"><tr><th>Сайт</th><th>Стан</th><th>Звертається до</th>'
            '<th>Адреса з</th><th>Ключ з</th><th>private/minerva-config.php</th><th>Звіт</th></tr>{}</table>',
            format_html_join("", "<tr>" + "<td>{}</td>" * 7 + "</tr>", rows)) if rows else format_html(
            '<div class="help" style="margin-top:6px">{}</div>', "Сайти ще не звітували (звіт — разом із запитом "
            "налаштувань, коли на сторінці магазину відкривають чат або перевіряють зв'язок).")
        has_file = any(r.get("file") for r in (obj.assistant_sites or {}).values())
        if obj.assistant_remove_file:
            action = format_html('<div style="margin-top:6px;background:#fff3e0;color:#6d3500;border-left:3px solid #ef6c00;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">{}</div>',
                                 "🗑 Видалення файлу заплановано — сайти виконають його протягом хвилини.")
        elif has_file:
            reason = assistant.can_remove_file(obj)
            action = format_html(
                '<div style="margin-top:6px"><button type="submit" class="button" formaction="{}" formnovalidate {}'
                ' onclick="return confirm(&#39;Видалити private/minerva-config.php на сайтах? Адреса й ключ чату '
                'лишаться тільки в Minerva.&#39;)">🗑 Видалити private/minerva-config.php на сайтах</button> '
                '<span class="help">{}</span></div>',
                reverse("admin:shop_shop_assistant_remove_file", args=[obj.pk]), "disabled" if reason else "",
                reason or "адреса й ключ чату лишаться тільки в Minerva · незбережені зміни на сторінці не зберігаються")
        else:
            action = ""
        return format_html('<div><strong>{}</strong></div>{}{}', assistant.describe(obj), table, action)

    @admin.display(description="Сайт")
    def site_admin_col(self, obj):
        """Код підключення сайту, хто має доступ, останні події адмінки сайту (shop/site_admin.py)."""
        from django.utils import timezone
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        staff = [s for s in obj.staff.select_related("user") if s.is_active]
        events = list(obj.site_events.all()[:12])
        labels = {"login": "вхід", "login_failed": "невдалий вхід", "settings": "змінено налаштування",
                  "pair": "підключено кодом", "logout": "вихід", "test": "перевірка",
                  "limits_reset": "скинуто блокування спроб",   # сайт /admin/ → «🚦 Блокування»
                  "portal_login": "вхід у портал магазину", "portal_login_failed": "невдалий вхід у портал",
                  "portal_intake": "змінено прийом замовлень (портал)"}
        rows = format_html_join("", "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>", (
            (f"{timezone.localtime(e.at):%d.%m %H:%M}", e.site or "—", e.user or "—", labels.get(e.action, e.action),
             ", ".join((e.details or {}).get("fields") or []) or "") for e in events))
        return format_html(
            '<div>Доступ мають: {}</div>'
            '<div style="margin-top:8px"><button type="submit" class="button" formaction="{}" formnovalidate>'
            '🔗 Підключити сайт (код)</button> <span class="help">одноразовий код на {} хв: на сайті /admin/ → '
            '«Підключити до Minerva»; незбережені зміни на сторінці не зберігаються</span></div>{}',
            format_html_join(", ", "{} <span style='opacity:.7'>({})</span>",
                             ((s.user.get_full_name() or s.user.get_username(), s.get_role_display().split(" —")[0])
                              for s in staff)) if staff else "нікого — додайте внизу «👥 Доступ до адмінки сайту»",
            reverse("admin:shop_shop_pair_code", args=[obj.pk]), 30,
            format_html('<table style="margin-top:10px;font-size:12px"><tr><th>Коли</th><th>Сайт</th><th>Хто</th>'
                        '<th>Дія</th><th>Поля</th></tr>{}</table>', rows) if events else "")

    def _pair_code_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        from django.utils import timezone
        from . import site_admin
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        code, until = site_admin.new_pairing(shop, request.user)
        self.message_user(request, format_html(
            "🔗 Код підключення сайту: <code style='font-size:18px;letter-spacing:2px;user-select:all'>{}</code> — "
            "дійсний до {} (один раз). На сайті відкрийте /admin/ → «Підключити до Minerva», вкажіть адресу Minerva {} "
            "і цей код. Сайт отримає новий ключ API й вебхук; попередній ключ, виданий цьому сайту кодом, вимкнеться.",
            code, f"{timezone.localtime(until):%H:%M}", request.build_absolute_uri("/").rstrip("/")), messages.WARNING)
        return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))

    @admin.display(description="Перевірка RAG")
    def assistant_test_col(self, obj):
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        return format_html(
            '<div id="shop-ragtest" data-url="{}">'
            '<input type="text" id="shop-ragtest-q" size="50" maxlength="500" placeholder="Тестове запитання (необов’язково)"'
            ' value="Welche Antennen gibt es für 868 MHz?"> '
            '<button type="button" class="button" id="shop-ragtest-run">🧪 Перевірити RAG</button> '
            '<span class="help">Minerva сама звертається до RAG, яким користуються сайти (збережені налаштування); '
            'із запитанням — чекає відповідь до 45 с.</span><div id="shop-ragtest-out" style="margin-top:8px"></div></div>',
            reverse("admin:shop_shop_assistant_test", args=[obj.pk]))

    def _assistant_remove_file_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        from . import assistant
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        reason = assistant.can_remove_file(shop)
        if reason:
            self.message_user(request, reason, messages.ERROR)
        else:
            Shop.objects.filter(pk=shop.pk).update(assistant_remove_file=True)
            self.message_user(request, "Заплановано: сайти видалять private/minerva-config.php при наступному запиті "
                                       "налаштувань (протягом хвилини). Стан — у таблиці «Зараз».")
        return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))

    def _assistant_test_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.http import JsonResponse
        from django.shortcuts import get_object_or_404
        from . import assistant
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        return JsonResponse(assistant.test_rag(shop, request.POST.get("question", "")))

    @admin.display(description="Перевірка зв'язку")
    def connection_col(self, obj):
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        # результат малює JS у change_form.html; адреса — з поля «Адреса сайту», навіть ще не збережена
        return format_html(
            '<div id="shop-conn" data-url="{}">'
            '<button type="button" class="button" id="shop-conn-run">🔌 Перевірити зв\'язок із сайтом</button> '
            '<span class="help">Minerva звертається до сайту (каталог, вебхук), сайт — до Minerva своїм ключем. '
            'Адреса — з поля «Адреса сайту», можна перевірити й незбережену (напр. тестовий домен).</span>'
            '<div id="shop-conn-out" style="margin-top:8px"></div></div>',
            reverse("admin:shop_shop_connection_check", args=[obj.pk]))

    def _connection_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.http import JsonResponse
        from django.shortcuts import get_object_or_404
        from . import connection
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        return JsonResponse(connection.check(shop, request.POST.get("url")))

    def _test_mail_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        from . import mail
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        to = (request.user.email or "").strip()
        if not to:
            self.message_user(request, "У вашого користувача Minerva не задано email.", messages.ERROR)
            return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))
        senders = {}   # From → що з неї йде: одна скринька — один тестовий лист
        labels = {"account": "кабінет", "notices": "Willkommen / оплати", "team": "команді"}
        for purpose in labels:
            try:
                senders.setdefault(mail.smtp_settings(shop, purpose)["from"], []).append(purpose)
            except mail.MailNotConfigured as e:
                self.message_user(request, f"Лист не надіслано: {e}", messages.ERROR)
                return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))
        for sender, purposes in senders.items():
            what = ", ".join(labels[p] for p in purposes)
            try:
                mail.send(shop, to, "test", "de", purpose=purposes[0])
                self.message_user(request, f"Тестовий лист надіслано на {to} від {sender} ({what}; "
                                           f"{mail.describe_sender(shop, purposes[0])}).")
            except Exception as e:
                self.message_user(request, f"Лист від {sender} ({what}) не надіслано: {e}", messages.ERROR)
        return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))

    def render_change_form(self, request, context, *args, **kwargs):
        context["ship_catalog"] = country_catalog()  # редактор країн зон (json_script у change_form.html)
        obj = kwargs.get("obj") or context.get("original")
        if obj is not None and obj.pk:
            from . import copying
            left = copying.pending(obj)
            context["shop_copy"] = {
                "url": reverse("admin:shop_shop_copy", args=[obj.pk]),
                "review": left, "pairs": list(zip(left, copying.labels(obj, left))), "source": obj.copied_from,
                "done_url": reverse("admin:shop_shop_review_done", args=[obj.pk]),
            }
        return super().render_change_form(request, context, *args, **kwargs)

    def _audit_bridge(self, request, obj):
        """🔁 Зміна перемикачів обміну або відповідальності за документи — у журнал аудиту (було → стало)."""
        if not obj.pk:
            return
        names = ["bridge_fields", "bridge_documents", "bridge_backchannel", "bridge_events", "doc_duty"]
        old = Shop.objects.filter(pk=obj.pk).values(*names).first() or {}
        before = {k: old.get(k) for k in names}
        after = {k: getattr(obj, k) for k in names}
        if before == after:
            return
        from core.models import AuditLog
        from django.contrib.contenttypes.models import ContentType
        AuditLog.objects.create(user=request.user, action=AuditLog.Action.SETTINGS,
                                content_type=ContentType.objects.get_for_model(Shop), object_id=str(obj.pk),
                                object_repr=str(obj)[:200], extra={"site_bridge": {"before": before, "after": after}})

    def save_model(self, request, obj, form, change):
        self._audit_bridge(request, obj)
        field = form.fields.get("invoice_auto_send")
        if field is not None and not field.disabled and "invoice_auto_send" in form.cleaned_data:
            from sales.models_invoice import InvoiceSettings   # спільне для всіх магазинів (🧾 Рахунки)
            InvoiceSettings.get()
            InvoiceSettings.objects.filter(pk=1).update(auto_send=bool(form.cleaned_data["invoice_auto_send"]))
        if change and any(k.startswith("route_") for k in request.POST):   # меню «З якої адреси» в «Що звідки йде»
            from . import mail_map
            mail_map.save_routes(obj, request.POST)
        super().save_model(request, obj, form, change)
        if obj.review_fields:   # копія: змінені поля більше не підсвічуються
            from . import copying
            copying.refresh(obj)

    # ── Копія магазину (shop/copying.py) ─────────────────────────────────
    @admin.display(description="Налаштування")
    def review_col(self, obj):
        from . import copying
        left = copying.pending(obj) if obj.review_fields else []
        if not left:
            return format_html('<span style="opacity:.45">{}</span>', "—")
        return format_html('<span style="background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5" title="{}">⚠ змінити: {}</span>',
                           ", ".join(copying.labels(obj, left)), len(left))

    @admin.action(description="📋 Копіювати магазин (без ключів)")
    def action_copy(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, "Виберіть один магазин для копіювання.", messages.WARNING)
            return None
        return redirect(reverse("admin:shop_shop_copy", args=[queryset.first().pk]))

    def _copy_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        from . import copying
        src = get_object_or_404(Shop, pk=pk)
        if not (self.has_add_permission(request) and self.has_view_permission(request, src)):
            raise PermissionDenied
        if request.method == "POST":
            form = CopyShopForm(request.POST)
            if form.is_valid():
                d = form.cleaned_data
                new = copying.copy_shop(src, d["name"], d["slug"], d["url"], listings=d["listings"],
                                        zones=d["zones"], templates=d["templates"])
                left = copying.labels(new, copying.pending(new))
                self.message_user(request, f"Створено копію «{new.name}» (вимкнена). "
                                           + (f"Змініть поля, підсвічені червоним: {', '.join(left)}." if left else ""),
                                  messages.WARNING if left else messages.SUCCESS)
                return redirect(reverse("admin:shop_shop_change", args=[new.pk]))
        else:
            form = CopyShopForm(initial=copying.suggest(src))
        return render(request, "admin/shop/shop/copy.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta, "title": f"Копіювати «{src.name}»",
            "src": src, "form": form, "summary": copying.summary(src),
        })

    def _review_done_view(self, request, pk):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        Shop.objects.filter(pk=shop.pk).update(review_fields={})
        self.message_user(request, "Позначено як перевірене — поля більше не підсвічуються.")
        return redirect(reverse("admin:shop_shop_change", args=[shop.pk]))

    @admin.display(description="Доставка")
    def shipping_col(self, obj):
        zones = [z for z in obj.shipping_zones.all() if z.is_active]
        if not zones:
            return format_html('<span style="color:#9e9e9e">{}</span>', "не задано")
        free = (f", безкоштовно від {obj.free_shipping_threshold:.2f}"
                if obj.free_shipping_enabled and obj.free_shipping_threshold is not None else "")
        return f"{len(zones)} зон{free}"

    @admin.action(description="🌍 Створити базові зони доставки")
    def action_default_zones(self, request, queryset):
        from .shipping import create_default_zones
        for shop in queryset:
            n = create_default_zones(shop)
            self.message_user(request, f"«{shop}»: створено зон: {n}. Ціни й терміни можна змінити в зонах внизу картки; "
                                       "безкоштовна доставка — галочка в блоці «🚚 Доставка» (поріг уже вписано).")

    @admin.action(description="⬇️ Зони доставки з DigiKey")
    def action_import_dk_zones(self, request, queryset):
        from bots.services.dk_marketplace import fetch_shipping_rates
        from .shipping import import_digikey_zones
        try:
            rates = fetch_shipping_rates()
        except Exception as e:
            self.message_user(request, f"DigiKey: {e}", messages.ERROR)
            return
        if not rates:
            self.message_user(request, "DigiKey не повернув регіонів доставки (в оферах немає shippingRates).",
                              messages.WARNING)
            return
        for shop in queryset:
            created, updated = import_digikey_zones(shop, rates)
            self.message_user(request, f"«{shop}»: зон з DigiKey створено {created}, оновлено {updated}. "
                                       "Перевірте ціни — DigiKey дає лише мінімальну ціну доставки регіону.")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("shipping_zones").annotate(
            _n=Count("listings", distinct=True),
            _vis=Count("listings", filter=Q(listings__is_visible=True), distinct=True))

    @admin.display(description="Асортимент")
    def listings_col(self, obj):
        url = reverse("admin:shop_shoplisting_changelist") + f"?shop__id__exact={obj.pk}"
        return format_html('<a href="{}">{} показується / {} усього</a>', url, obj._vis, obj._n)

    @admin.display(description="Замовлення")
    def orders_col(self, obj):
        return format_html('<a href="{}?source={}">замовлення «{}» →</a>',
                           reverse("admin:sales_salesorder_changelist"), obj.slug, obj.slug)

    @admin.display(description="Ключі API")
    def keys_col(self, obj):
        if not obj or not obj.pk:
            return "—"
        keys = services.keys_for_shop(obj)
        link = lambda k: reverse("admin:api_apikey_change", args=[k.pk])  # noqa: E731
        bound = [(k, m) for k, m in keys if m != services.KEY_DEFAULT]
        loose = [k for k, m in keys if m == services.KEY_DEFAULT]
        from core.secrets import mask
        if bound:
            main = format_html_join(", ", '<a href="{}">{}</a> <code style="opacity:.75">{}</code> '
                                          '<span style="opacity:.7">({})</span>', (
                (link(k), k.name, mask(k.key), "прив'язаний" if m == services.KEY_LINKED else f"за джерелом «{obj.slug}»")
                for k, m in bound))
        else:
            main = format_html('прив\'язаних немає — у ключі сайту оберіть поле «Магазин» = «{}» '
                               '(<a href="{}">ключі API</a>)', obj.name, reverse("admin:api_apikey_changelist"))
        if not loose:
            return main
        return format_html(
            '{}<div style="opacity:.65;margin-top:4px;font-size:12px">Без прив\'язки (поле «Магазин» порожнє), '
            'тому працюють з магазином за замовчуванням: {}</div>',
            main, format_html_join(", ", '<a href="{}">{}</a>', ((link(k), k.name) for k in loose)))

    # ── Кнопки зон доставки в картці магазину ───────────────────────────
    @admin.display(description="Регіони")
    def zones_tools(self, obj):
        if not obj or not obj.pk:
            return "Спершу збережіть магазин."
        n = obj.shipping_zones.count()
        # formaction: кнопка надсилає основну форму (з CSRF-токеном) на окрему адресу
        return format_html(
            '<span style="margin-right:10px">{}</span>'
            '<button type="submit" class="button" formaction="{}" formnovalidate>🌍 Створити базові зони</button> '
            '<button type="submit" class="button" formaction="{}" formnovalidate>⬇️ Імпортувати з DigiKey</button>'
            '<div class="help" style="margin-top:6px">Базові: Deutschland 6,90 (1–2 дн.) · Europa 17,00 (3–6) · USA 25,00 (2–4) · '
            'Welt 42,00 € (3–7) — нетто, за зразком правил на DigiKey, терміни орієнтовні. Наявні зони не змінюються. '
            'Незбережені зміни на цій сторінці не зберігаються.</div>',
            f"Зон: {n}." if n else "Зон ще немає.",
            reverse("admin:shop_shop_default_zones", args=[obj.pk]),
            reverse("admin:shop_shop_dk_zones", args=[obj.pk]))

    def get_urls(self):
        from django.urls import path
        return [
            path("<int:pk>/default-zones/", self.admin_site.admin_view(self._default_zones_view),
                 name="shop_shop_default_zones"),
            path("<int:pk>/dk-zones/", self.admin_site.admin_view(self._dk_zones_view),
                 name="shop_shop_dk_zones"),
            path("<int:pk>/test-mail/", self.admin_site.admin_view(self._test_mail_view),
                 name="shop_shop_test_mail"),
            path("<int:pk>/stripe-check/", self.admin_site.admin_view(self._stripe_check_view),
                 name="shop_shop_stripe_check"),
            path("<int:pk>/connection-check/", self.admin_site.admin_view(self._connection_view),
                 name="shop_shop_connection_check"),
            path("<int:pk>/copy/", self.admin_site.admin_view(self._copy_view), name="shop_shop_copy"),
            path("<int:pk>/pair-code/", self.admin_site.admin_view(self._pair_code_view), name="shop_shop_pair_code"),
            path("<int:pk>/assistant-remove-file/", self.admin_site.admin_view(self._assistant_remove_file_view),
                 name="shop_shop_assistant_remove_file"),
            path("<int:pk>/assistant-test/", self.admin_site.admin_view(self._assistant_test_view),
                 name="shop_shop_assistant_test"),
            path("<int:pk>/review-done/", self.admin_site.admin_view(self._review_done_view),
                 name="shop_shop_review_done"),
            path("<int:pk>/rag-model/", self.admin_site.admin_view(self._rag_model_view), name="shop_shop_rag_model"),
            path("<int:pk>/mail-preview/", self.admin_site.admin_view(self._mail_preview_view),
                 name="shop_shop_mail_preview"),
        ] + super().get_urls()

    def _mail_preview_view(self, request, pk):
        """POST → JSON «👁 Приклад» листа (shop/mail_preview.py): від кого, кому, копії, тема, текст. Значення таблиці
        зі сторінки (ще не збережені) — лише людині з правом змінювати магазин; нічого не зберігає й не надсилає."""
        from django.core.exceptions import PermissionDenied
        from django.http import JsonResponse
        from django.shortcuts import get_object_or_404
        from . import mail_preview
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_view_permission(request, shop):
            raise PermissionDenied
        p = request.POST
        shop_now, errors = mail_preview.apply_form(shop, p if self.has_change_permission(request, shop) else None)
        try:
            data = mail_preview.preview(shop_now, p.get("pv_letter", ""), p.get("pv_lang") or "de",
                                        p.get("pv_method") or "prepayment", p.get("pv_variant") or "")
        except mail_preview.PreviewError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)
        data["notes"] = [f"Неправильна адреса в копії — у прикладі не врахована: {e}" for e in errors] + data["notes"]
        if mail_preview.unsaved(shop, shop_now):
            data["notes"].insert(0, "Показано зі змінами на сторінці, які ще не збережено (кнопка «Зберегти» внизу).")
        return JsonResponse({"ok": True, **data})

    def _rag_model_view(self, request, pk):
        """POST → JSON: яка модель зараз відповідає на RAG-ПК (search_assist.rag_now)."""
        from django.core.exceptions import PermissionDenied
        from django.http import JsonResponse
        from django.shortcuts import get_object_or_404
        from . import search_assist
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        return JsonResponse(search_assist.rag_now(shop))

    def _zones_view(self, request, pk, run):
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import get_object_or_404
        shop = get_object_or_404(Shop, pk=pk)
        if request.method != "POST" or not self.has_change_permission(request, shop):
            raise PermissionDenied
        run(request, Shop.objects.filter(pk=shop.pk))
        return redirect(reverse("admin:shop_shop_change", args=[shop.pk]) + "#shipping_zones-group")

    def _default_zones_view(self, request, pk):
        return self._zones_view(request, pk, self.action_default_zones)

    def _dk_zones_view(self, request, pk):
        return self._zones_view(request, pk, self.action_import_dk_zones)


# ── Масові дії: форми ────────────────────────────────────────────────────────

class PercentForm(forms.Form):
    percent = forms.DecimalField(label="Зміна ціни, %", max_digits=7, decimal_places=2,
                                 help_text="Напр. 5 = +5 %, −10 = знижка 10 %")
    scale_tiers = forms.BooleanField(label="Змінити й ступені цін на той самий %", required=False, initial=True)


class SetPriceForm(forms.Form):
    price = forms.DecimalField(label="Нова ціна (нетто), за 1 шт.", max_digits=18, decimal_places=4,
                               min_value=Decimal("0"))
    regenerate = forms.BooleanField(label="Перегенерувати ступені цін за шаблоном", required=False, initial=True)


class MarkupForm(forms.Form):
    markup = forms.DecimalField(label="Націнка на закупівельну ціну, %", max_digits=7, decimal_places=2,
                                help_text="100 % = закупівля × 2")
    regenerate = forms.BooleanField(label="Одразу перегенерувати ступені цін за шаблоном", required=False,
                                    initial=True)


class TiersForm(forms.Form):
    schedule = forms.CharField(
        label="Ступені (кількість: знижка %)", widget=forms.Textarea(attrs={"rows": 7, "cols": 40}),
        help_text="По одному на рядок, напр. «10: 5». Порожньо — лише ціна за 1 шт.", required=False,
    )

    def clean_schedule(self):
        rows = []
        for line in self.cleaned_data["schedule"].splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                qty, disc = [x.strip().replace(",", ".").rstrip("%") for x in line.split(":", 1)]
                qty, disc = int(qty), Decimal(disc)
            except (ValueError, InvalidOperation):
                raise forms.ValidationError(f"Не розумію рядок «{line}». Формат: 100: 12")
            if qty < 2 or not (0 <= disc < 100):
                raise forms.ValidationError(f"«{line}»: кількість ≥ 2, знижка 0–99 %")
            rows.append({"min_qty": qty, "discount": float(disc)})
        return rows


class CopyForm(forms.Form):
    target = forms.ModelChoiceField(label="У магазин", queryset=Shop.objects.all())
    factor = forms.DecimalField(label="Коефіцієнт цін", max_digits=7, decimal_places=4, initial=Decimal("1"),
                                help_text="1 = ті самі ціни, 1.15 = на 15 % дорожче, 0.9 = на 10 % дешевше")
    with_tiers = forms.BooleanField(label="Копіювати ступені цін", required=False, initial=True)
    overwrite = forms.BooleanField(label="Перезаписати позиції, що вже є в цільовому магазині", required=False)


def _in_days(n):
    from datetime import timedelta
    from django.utils import timezone
    return timezone.localdate() + timedelta(days=n)


class OfferForm(forms.Form):
    percent = forms.DecimalField(label="Знижка, %", max_digits=5, decimal_places=2, min_value=Decimal("1"),
                                 max_value=Decimal("90"), initial=Decimal("10"),
                                 help_text="Діє на ціну за 1 шт. і на всі ступені цін")
    until = forms.DateField(label="Акція до (включно)", required=False, widget=forms.DateInput(attrs={"type": "date"}),
                            help_text="Порожньо — без кінцевої дати (знімається дією «Зняти акцію»)")


class NewForm(forms.Form):
    days = forms.IntegerField(label="Новинка, днів", min_value=1, max_value=730, initial=60,
                              help_text="Стільки днів товар має бейдж «Neu» і стоїть угорі каталогу")


class BasePriceForm(forms.Form):
    factor = forms.DecimalField(label="% від базової ціни", max_digits=7, decimal_places=2, initial=Decimal("100"),
                                min_value=Decimal("1"),
                                help_text="100 = як базова ціна, 95 = на 5 % дешевше, 110 = на 10 % дорожче")


class AddToShopForm(forms.Form):
    shop = forms.ModelChoiceField(label="Магазин", queryset=Shop.objects.all())
    visible = forms.BooleanField(label="Одразу показувати", required=False, initial=True,
                                 help_text="Сховані в цьому магазині товари теж знову стануть видимими.")
    price_source = forms.ChoiceField(label="Ціна", choices=[
        ("sale", "«Ціна продажу» товару (можна змінити пізніше)"),
        ("markup", "Закупівля + націнка з налаштувань"),
        ("base", "Базові ціни товару зі ступенями (оновлюються автоматично)"),
    ], initial="sale", widget=forms.RadioSelect,
        help_text="Лише для нових позицій — ціни товарів, що вже є в магазині, не змінюються.")
    with_tiers = forms.BooleanField(label="Згенерувати ступені цін за шаблоном", required=False, initial=True)


def publish_action(modeladmin, request, queryset, title="Опублікувати в інтернет-магазині"):
    """Масова дія товарів (каталог магазину, список товарів складу): форма AddToShopForm → shop/publish.py —
    позиції, видимість, а фото й даташити одразу на сайт."""
    from . import publish

    def apply(qs, d):
        res = publish.publish(d["shop"], qs, d["visible"], d["price_source"], d["with_tiers"],
                              by=request.user.get_username())
        return publish.message(d["shop"], res)
    default = Shop.objects.filter(is_default=True).first()
    return FormActionMixin._form_action(modeladmin, request, queryset, AddToShopForm, title, apply,
                                        initial={"shop": default.pk if default else None, "price_source": "base"})


class FormActionMixin:
    def _form_action(self, request, queryset, form_class, title, apply, initial=None):
        """Проміжна сторінка з формою для масової дії."""
        if "apply" in request.POST:
            form = form_class(request.POST)
            if form.is_valid():
                self.message_user(request, apply(queryset, form.cleaned_data))
                return None
        else:
            form = form_class(initial=initial)
        meta = self.model._meta
        return render(request, "admin/shop/action_form.html", {
            **self.admin_site.each_context(request),
            "title": title, "form": form, "queryset": queryset[:30], "count": queryset.count(),
            "action": request.POST.get("action"), "opts": meta,
            "selected": request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME),
            "back_url": reverse(f"admin:{meta.app_label}_{meta.model_name}_changelist"),
            "back_label": meta.verbose_name_plural,
        })


# ── Асортимент і ціни ────────────────────────────────────────────────────────

class PriceStateFilter(admin.SimpleListFilter):
    title = "Ціна"
    parameter_name = "price_state"

    def lookups(self, request, model_admin):
        return [("missing", "Без ціни (за запитом)"), ("own", "Власна ціна магазину"),
                ("sale", "Ціна продажу товару"), ("tiers", "Є ступені цін"), ("notiers", "Без ступенів")]

    def queryset(self, request, qs):
        v = self.value()
        if v == "missing":
            return qs.filter(price__isnull=True, product__sale_price__isnull=True)
        if v == "own":
            return qs.filter(price__isnull=False)
        if v == "sale":
            return qs.filter(price__isnull=True, product__sale_price__isnull=False)
        if v == "tiers":
            return qs.annotate(_n=Count("tiers")).filter(_n__gt=0)
        if v == "notiers":
            return qs.annotate(_n=Count("tiers")).filter(_n=0)
        return qs


class PromoFilter(admin.SimpleListFilter):
    title = "Акції і новинки"
    parameter_name = "promo"

    def lookups(self, request, model_admin):
        return [("offer", "🏷 Діє акція"), ("new", "🆕 Новинки"), ("expired", "Акція закінчилась")]

    def queryset(self, request, qs):
        from django.utils import timezone
        today = timezone.localdate()
        active = Q(discount_percent__gt=0) & (Q(discount_until__isnull=True) | Q(discount_until__gte=today))
        if self.value() == "offer":
            return qs.filter(active)
        if self.value() == "new":
            return qs.filter(new_until__gte=today)
        if self.value() == "expired":
            return qs.filter(discount_percent__gt=0, discount_until__lt=today)
        return qs


class LifecycleFilter(admin.SimpleListFilter):
    """Життєвий цикл з урахуванням магазину (власний статус позиції або статус товару)."""
    title = "Життєвий цикл"
    parameter_name = "life"

    def lookups(self, request, model_admin):
        return [("active", "Активний"), ("nrnd", "NRND"), ("discontinued", "Знято з виробництва (EOL)"),
                ("own", "Свій статус у магазині")]

    def queryset(self, request, qs):
        v = self.value()
        if v == "own":
            return qs.exclude(lifecycle_status="")
        if v:
            return qs.filter(Q(lifecycle_status=v) | Q(lifecycle_status="", product__lifecycle_status=v))
        return qs


class ShopLifecycleForm(forms.Form):
    status = forms.ChoiceField(label="Статус у цьому магазині", widget=forms.RadioSelect,
                               choices=ShopListing._meta.get_field("lifecycle_status").choices)
    set_successor = forms.BooleanField(label="Змінити заміну", required=False, initial=True)
    successor = forms.ModelChoiceField(label="Заміна в цьому магазині", required=False,
                                       queryset=ShopProduct.objects.filter(is_active=True).order_by("sku"),
                                       help_text="Порожньо — заміна з картки товару")


class ShopFilter(admin.SimpleListFilter):
    """Фільтр за магазином — видно завжди (стандартний ховається, коли магазин лише один)."""
    title = "Магазин"
    parameter_name = "shop__id__exact"

    def lookups(self, request, model_admin):
        return [(str(s.pk), s.name) for s in Shop.objects.all()]

    def queryset(self, request, qs):
        return qs.filter(shop_id=self.value()) if self.value() else qs


class StockFilter(admin.SimpleListFilter):
    title = "Наявність"
    parameter_name = "stock"

    def lookups(self, request, model_admin):
        return [("in", "Є на складі"), ("out", "Немає на складі")]

    def queryset(self, request, qs):
        if self.value() in ("in", "out"):
            from inventory.models import Product
            cond = {"_available__gt": 0} if self.value() == "in" else {"_available__lte": 0}
            ids = annotate_stock(Product.objects.all()).filter(**cond).values("pk")
            return qs.filter(product__in=ids)
        return qs


class ShopPriceTierInline(admin.TabularInline):
    model = ShopPriceTier
    extra = 1
    fields = ["min_qty", "unit_price"]
    verbose_name = "Ступінь ціни"
    verbose_name_plural = "💶 Ступені цін за кількістю (1 шт. = ціна позиції)"


@admin.register(ShopListing)
class ShopListingAdmin(GroupedActionsMixin, FormActionMixin, admin.ModelAdmin):
    form = ListingLotForm
    list_display = ["sku_col", "media_col", "name_col", "shop", "is_visible", "price", "promo_col", "source_col",
                    "sale_price_col", "purchase_col", "margin_col", "tiers_col", "lot_col", "available_col"]
    list_display_links = ["sku_col"]
    list_editable = ["is_visible", "price"]
    list_filter = [ShopFilter, "is_visible", PromoFilter, LifecycleFilter, "price_source", PriceStateFilter, LotFilter,
                   StockFilter, ("product__category", CategoryValuesFilter), ListingMediaFilter,
                   ListingParamFilter]   # параметри — останнім
    search_fields = ["product__sku", "product__name", "product__name_export", "product__manufacturer"]
    list_select_related = ["shop", "product"]
    list_per_page = 100
    ordering = ["shop", "product__sku"]
    raw_id_fields = ["product"]
    inlines = [ShopPriceTierInline]
    fields = ["shop", "product", "is_visible", "price", "price_source", "price_factor",
              ("discount_percent", "discount_until"), "new_until", ("lifecycle_status", "successor"),
              ("min_qty", "qty_step", "qty_choices"), "lot_preview",
              "breaks_preview", "base_prices_preview"]
    autocomplete_fields = ["successor"]
    readonly_fields = ["lot_preview", "breaks_preview", "base_prices_preview"]
    actions = ["action_show", "action_hide", "action_set_price", "action_adjust", "action_markup",
               "action_offer", "action_offer_clear", "action_new", "action_new_clear", "action_lifecycle",
               "action_base", "action_manual",
               "action_tiers_default", "action_tiers_custom", "action_tiers_clear", "action_lot",
               "action_reset_to_sale", "action_round", "action_copy", "delete_selected"]
    # Групи у випадаючому меню «Дія» (optgroup); дії поза групами — в «Інше»
    ACTION_GROUPS = [
        ("👁 Видимість", ["action_show", "action_hide"]),
        ("💶 Ціна", ["action_set_price", "action_adjust", "action_markup", "action_base", "action_manual",
                    "action_reset_to_sale", "action_round"]),
        ("📊 Ступені цін", ["action_tiers_default", "action_tiers_custom", "action_tiers_clear"]),
        ("📦 Лот і кількості", ["action_lot"]),
        ("🏷 Акції та новинки", ["action_offer", "action_offer_clear", "action_new", "action_new_clear"]),
        ("♻️ Статус", ["action_lifecycle"]),
        ("📋 Інше", ["action_copy", "delete_selected"]),
    ]

    def save_model(self, request, obj, form, change):
        """Ручна зміна ціни від'єднує позицію від базових цін; % або перемикання — перерахунок."""
        changed = set(form.changed_data) if form else set()
        if (change and obj.price_source == ShopListing.PRICE_BASE and "price" in changed
                and "price_source" not in changed):
            obj.price_source = ShopListing.PRICE_MANUAL
            self.message_user(request, f"{obj.product.sku}: ціну змінено вручну — позицію від'єднано від базових цін.",
                              messages.INFO)
        super().save_model(request, obj, form, change)
        if obj.price_source == ShopListing.PRICE_BASE and changed & {"price_source", "price_factor"}:
            res = services.apply_base_prices(obj)
            if res == "no_prices":
                self.message_user(request, f"{obj.product.sku}: у товару немає базових цін.", messages.WARNING)
            elif res == "no_rate":
                self.message_user(request, f"{obj.product.sku}: немає курсу {obj.product.base_price_currency} → "
                                           f"{obj.shop.currency} («Налаштування цін» → «Курси валют»).", messages.WARNING)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if obj.price_source == ShopListing.PRICE_BASE and any(fs.has_changed() for fs in formsets):
            services.use_manual_prices([obj])  # ступені змінено вручну
            self.message_user(request, f"{obj.product.sku}: ступені змінено вручну — позицію від'єднано від базових цін.",
                              messages.INFO)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("tiers", "product__shop_media")

    def changelist_view(self, request, extra_context=None):
        self._stock = None  # залишки рахуються один раз на сторінку
        self._media_sites = None  # що вже забрали сайти — один раз на сторінку
        # Вкладки магазинів над списком: видно, з яким магазином зараз працюємо
        current = request.GET.get("shop__id__exact", "")
        base = reverse("admin:shop_shoplisting_changelist")
        shops = Shop.objects.annotate(_n=Count("listings")).order_by("-is_default", "name")
        tabs = [{"label": "Усі магазини", "url": base, "count": sum(s._n for s in shops), "active": not current}]
        tabs += [{"label": s.name + (" ★" if s.is_default else ""), "url": f"{base}?shop__id__exact={s.pk}",
                  "count": s._n, "active": current == str(s.pk)} for s in shops]
        extra_context = {**(extra_context or {}), "shop_tabs": tabs}
        response = super().changelist_view(request, extra_context)
        if getattr(response, "context_data", None) and response.context_data.get("cl") is not None:
            response.context_data.update(panel_context(request, response.context_data["cl"], "product__category"))
        return response

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields + (["shop", "product"] if obj else [])

    # ── Колонки ──────────────────────────────────────────────────────────────
    @admin.display(description="SKU", ordering="product__sku")
    def sku_col(self, obj):
        return obj.product.sku

    @admin.display(description="🖼")
    def media_col(self, obj):
        """Мініатюра й 📄 товару + 🌐 — чи забрав сайт цього магазину фото / даташит з Minerva."""
        from inventory.thumbs import cell
        from .admin_media import listing_marker, sites_state
        if getattr(self, "_media_sites", None) is None:
            self._media_sites = sites_state()
        return cell(obj.product, listing_marker(obj, *self._media_sites))

    @admin.display(description="Назва", ordering="product__name")
    def name_col(self, obj):
        return (obj.product.name or "")[:45]

    @admin.display(description="Позначки")
    def promo_col(self, obj):
        parts = []
        pct = services.offer_percent(obj)
        if pct is not None:
            until = f" до {obj.discount_until:%d.%m}" if obj.discount_until else ""
            parts.append(format_html('<span title="Sonderangebot" style="padding:1px 6px;border-radius:8px;'
                                     'background:#e65100;color:#fff">−{} %{}</span>', f"{pct.normalize():f}", until))
        elif obj.discount_percent and obj.discount_percent > 0:
            parts.append(format_html('<span style="opacity:.6">акція закінчилась {}</span>',
                                     f"{obj.discount_until:%d.%m}" if obj.discount_until else ""))
        life = obj.effective_lifecycle
        own = bool(obj.lifecycle_status)
        if life != "active":
            parts.append(format_html('<span title="{}" style="padding:1px 6px;border-radius:8px;background:{};color:{}">{}{}</span>',
                                     "Лише в цьому магазині" if own else "Статус товару на складі (усі магазини)",
                                     "#f5b400" if life == "nrnd" else "#616161", "#222" if life == "nrnd" else "#fff",
                                     "NRND" if life == "nrnd" else "EOL", " ·🏬" if own else ""))
        elif own and obj.product.lifecycle_status != "active":
            parts.append(format_html('<span title="{}" style="opacity:.75">{}</span>',
                                     "На складі інший статус, у цьому магазині — активний", "активний ·🏬"))
        if services.is_new(obj):
            parts.append(format_html('<span title="Neu до {}" style="padding:1px 6px;border-radius:8px;'
                                     'background:#2e7d32;color:#fff">NEU</span>', f"{obj.new_until:%d.%m.%Y}"))
        return format_html_join(" ", "{}", ((p,) for p in parts)) if parts else "—"

    @admin.display(description="Джерело", ordering="price_source")
    def source_col(self, obj):
        if obj.price_source == ShopListing.PRICE_BASE:
            pct = "" if obj.price_factor == 100 else f" {obj.price_factor.normalize():f} %"
            return format_html('<span title="Ціна і ступені з базових цін товару" style="padding:1px 6px;'
                               'border-radius:8px;background:#1565c0;color:#fff">базові{}</span>', pct)
        return "вручну"

    @admin.display(description="Базові ціни товару")
    def base_prices_preview(self, obj):
        if not obj or not obj.pk:
            return "—"
        tiers = services.base_tiers(obj.product)
        if not tiers:
            return "Немає — задайте в картці товару (Склад → Товари → «💰 Базові ціни»)."
        cur, shop_cur = obj.product.base_price_currency, obj.shop.currency
        rate = services.fx_rate(cur, shop_cur) if cur != shop_cur else None
        if rate is not None:   # колонка «≈ у валюті магазину» — щоб було видно, звідки різниця
            body = format_html_join("", "<tr><td>від {} шт.</td><td>{} {}</td><td>≈ {} {}</td></tr>", (
                (q, f"{p:.2f}", cur, f"{p * rate:.2f}", shop_cur) for q, p in tiers))
            head = format_html("<tr><th>Кількість</th><th>Ціна/шт.</th><th>≈ у {}</th></tr>", shop_cur)
        else:
            body = format_html_join("", "<tr><td>від {} шт.</td><td>{} {}</td></tr>",
                                    ((q, f"{p:.2f}", cur) for q, p in tiers))
            head = format_html("<tr><th>Кількість</th><th>Ціна/шт.</th></tr>")
        rate_note = self._rate_note(obj)
        return format_html('<table>{}{}</table>'
                           '<div style="margin-top:4px;font-size:12px">{}</div>'
                           '<div style="margin-top:2px;opacity:.7;font-size:12px">{}</div>',
                           head, body, rate_note or "", obj.product.base_prices_source or "")

    @admin.display(description="Ціна продажу")
    def sale_price_col(self, obj):
        return f"{obj.product.sale_price:.2f}" if obj.product.sale_price is not None else "—"

    @admin.display(description="Закупівля")
    def purchase_col(self, obj):
        return f"{obj.product.purchase_price:.2f}" if obj.product.purchase_price else "—"

    @admin.display(description="Маржа")
    def margin_col(self, obj):
        price, cost = obj.effective_price, obj.product.purchase_price
        if not price or not cost:
            return "—"
        pct = (Decimal(price) - Decimal(cost)) / Decimal(price) * 100
        color = "#43a047" if pct >= 30 else "#fb8c00" if pct >= 10 else "#e53935"
        return format_html('<span style="color:{}">{} %</span>', color, f"{pct:.0f}")

    @admin.display(description="Ступені цін")
    def tiers_col(self, obj):
        tiers = sorted(obj.tiers.all(), key=lambda t: t.min_qty)
        if not tiers:
            return "—"
        return ", ".join(f"{t.min_qty}+: {t.unit_price:.2f}" for t in tiers[:4]) + (" …" if len(tiers) > 4 else "")

    @admin.display(description="Лот")
    def lot_col(self, obj):
        return lot_cell(obj)

    @admin.display(description="Що може замовити покупець")
    def lot_preview(self, obj):
        return listing_panel(obj)

    @admin.display(description="На складі")
    def available_col(self, obj):
        if getattr(self, "_stock", None) is None:
            from inventory.models import Product
            self._stock = dict(annotate_stock(Product.objects.all()).values_list("pk", "_available"))
        v = self._stock.get(obj.product_id) or 0
        return format_html('<span style="color:{}">{}</span>', "#43a047" if v > 0 else "#9e9e9e", f"{v:g}")

    # ── Пояснення, звідки ціна (курс валюти, %, округлення) ─────────────────
    @staticmethod
    def _num(v):
        return f"{v:.4f}".rstrip("0").rstrip(".").replace(".", ",")

    def _rate_note(self, obj):
        """«1 USD = 0,86 EUR» + посилання на курси; None — валюта та сама."""
        cur, shop_cur = obj.product.base_price_currency, obj.shop.currency
        if (cur or "").upper() == (shop_cur or "").upper():
            return None
        url = reverse("admin:shop_shopsettings_change", args=[ShopSettings.get().pk])
        rate = services.fx_rate(cur, shop_cur)
        if rate is None:
            return format_html('<span style="background:#ffebee;color:#8e1b1b;border-left:3px solid #d32f2f;border-radius:4px;padding:2px 8px;display:inline-block;line-height:1.5">⚠ Немає курсу {} → {}</span> — '
                               '<a href="{}">задати в «Налаштування цін → Курси валют»</a>', cur, shop_cur, url)
        return format_html('курс 1 {} = {} {} (<a href="{}">змінити курс</a>)', cur, self._num(rate), shop_cur, url)

    def _origin_note(self, obj):
        origin = services.price_origin(obj)
        st = ShopSettings.get()
        rounding = st.get_rounding_display()
        if obj.price_source == ShopListing.PRICE_BASE or origin == "base":
            how = ("Розраховано з базових цін товару" if obj.price_source == ShopListing.PRICE_BASE
                   else "У позиції немає своєї ціни й «Ціни продажу» — взято базові ціни товару"
                        + (" (ступені нижче не використовуються)" if obj.tiers.exists() else ""))
            parts = [how]
            rate = self._rate_note(obj)
            if rate:
                parts.append(rate)
            if obj.price_source == ShopListing.PRICE_BASE and obj.price_factor != 100:
                parts.append(f"× {self._num(obj.price_factor)} %")
            parts.append(f"округлення «{rounding}»")
            return format_html_join(" · ", "{}", ((x,) for x in parts))
        if origin == "sale_price":
            return "Ціна = «Ціна продажу» з картки товару (ступені — з цієї позиції)."
        return "Ціна задана в цій позиції вручну."

    @admin.display(description="Ціни, як бачить покупець")
    def breaks_preview(self, obj):
        if not obj or not obj.pk:
            return "—"
        rows = services.price_breaks(obj)
        if not rows:
            return "Ціна не задана — на сайті «Ціна за запитом»"
        note = format_html('<div style="margin-top:6px;font-size:12px;opacity:.85">{} Валюта магазину: {}.</div>',
                           self._origin_note(obj), obj.shop.currency)
        from .lots import rule_for
        exact = bool(rule_for(obj).choices)     # «лише ці кількості» — рядок на кількість, не «від»

        def qty(q):
            return f"{q} шт." if exact else f"від {q} шт."
        info = services.offer_info(obj)
        if info:
            regular = {r["min_qty"]: r["unit_price"] for r in info["regular_price_breaks"]}
            body = format_html_join("", "<tr><td>{}</td><td><s>{}</s></td><td><b>{}</b></td></tr>", (
                (qty(r["min_qty"]), f'{regular[r["min_qty"]]:.2f}', f'{r["unit_price"]:.2f}') for r in rows))
            return format_html("<table><tr><th>Кількість</th><th>Звичайна</th><th>Акція −{} %</th></tr>{}</table>{}",
                               f"{info['percent'].normalize():f}", body, note)
        body = format_html_join("", "<tr><td>{}</td><td>{} {}</td></tr>",
                                ((qty(r["min_qty"]), f'{r["unit_price"]:.2f}', obj.shop.currency) for r in rows))
        return format_html("<table><tr><th>Кількість</th><th>Ціна/шт. нетто</th></tr>{}</table>{}", body, note)

    # ── Дії ──────────────────────────────────────────────────────────────────
    @admin.action(description="🏪 Показувати в магазині")
    def action_show(self, request, queryset):
        self.message_user(request, f"Показується: {services.set_visibility(queryset, True)}")

    @admin.action(description="🚫 Сховати в магазині")
    def action_hide(self, request, queryset):
        self.message_user(request, f"Сховано: {services.set_visibility(queryset, False)}")

    @admin.action(description="💶 Встановити однакову ціну…")
    def action_set_price(self, request, queryset):
        return self._form_action(request, queryset, SetPriceForm, "Встановити ціну для вибраних позицій",
            lambda qs, d: f"Ціну {d['price']:.2f} встановлено для "
                          f"{services.set_price(qs, d['price'], regenerate_tiers=d['regenerate'])} позицій")

    @admin.action(description="📈 Змінити ціни на ± %%")
    def action_adjust(self, request, queryset):
        return self._form_action(request, queryset, PercentForm, "Змінити ціни на відсоток",
            lambda qs, d: f"Ціни змінено на {d['percent']} %: "
                          f"{services.adjust_prices(qs, d['percent'], scale_tiers=d['scale_tiers'])} позицій")

    @admin.action(description="🧮 Ціна = закупівля + націнка…")
    def action_markup(self, request, queryset):
        def apply(qs, d):
            n, skipped = services.price_from_purchase(qs, d["markup"])
            if d["regenerate"]:
                services.generate_tiers(qs.filter(product__purchase_price__isnull=False))
            if skipped:
                messages.warning(request, "Без закупівельної ціни (не змінено): " + ", ".join(skipped[:20]))
            return f"Ціну розраховано від закупівлі (+{d['markup']} %): {n} позицій"
        return self._form_action(request, queryset, MarkupForm, "Ціна від закупівельної ціни", apply,
                                 initial={"markup": ShopSettings.get().default_markup})

    @admin.action(description="🏷 Акція: знижка %% до дати…")
    def action_offer(self, request, queryset):
        return self._form_action(request, queryset, OfferForm, "Акція (Sonderangebot) для вибраних позицій",
            lambda qs, d: f"Акція −{d['percent']:g} %" + (f" до {d['until']:%d.%m.%Y}" if d["until"] else "") +
                          f": {services.set_offer(qs, d['percent'], d['until'])} позицій",
            initial={"until": _in_days(30)})

    @admin.action(description="♻️ Життєвий цикл лише в цьому магазині…")
    def action_lifecycle(self, request, queryset):
        def apply(qs, d):
            n = 0
            for l in qs:
                l.lifecycle_status = d["status"]
                fields = ["lifecycle_status", "updated_at"]
                if d["set_successor"]:
                    succ = d["successor"]
                    l.successor_id = succ.pk if succ and succ.pk != l.product_id else None
                    fields.append("successor")
                l.save(update_fields=fields)
                n += 1
            label = dict(ShopListing._meta.get_field("lifecycle_status").choices)[d["status"]]
            return f"Життєвий цикл у магазині «{label}»: {n} позицій (склад не змінено)"
        return self._form_action(request, queryset, ShopLifecycleForm,
                                 "Життєвий цикл лише в цьому магазині (склад не змінюється)", apply,
                                 initial={"status": ""})

    @admin.action(description="✖ Зняти акцію")
    def action_offer_clear(self, request, queryset):
        self.message_user(request, f"Акцію знято: {services.set_offer(queryset, 0)} позицій")

    @admin.action(description="🆕 Позначити як новинку…")
    def action_new(self, request, queryset):
        return self._form_action(request, queryset, NewForm, "Новинки: бейдж «Neu» і місце вгорі каталогу",
            lambda qs, d: f"Новинка до {_in_days(d['days']):%d.%m.%Y}: "
                          f"{services.set_new(qs, _in_days(d['days']))} позицій")

    @admin.action(description="✖ Зняти позначку «новинка»")
    def action_new_clear(self, request, queryset):
        self.message_user(request, f"Позначку знято: {services.set_new(queryset, None)} позицій")

    @admin.action(description="🔗 Базові ціни товару (зі ступенями, автоматично)…")
    def action_base(self, request, queryset):
        def apply(qs, d):
            n, missing, no_rate = services.use_base_prices(qs.select_related("product", "shop"), d["factor"])
            if missing:
                messages.warning(request, "Без базових цін (не змінено): " + ", ".join(missing[:20]) +
                                 (" …" if len(missing) > 20 else ""))
            if no_rate:
                messages.warning(request, "Немає курсу валюти («Налаштування цін» → «Курси валют»), не змінено: " +
                                 ", ".join(no_rate[:20]) + (" …" if len(no_rate) > 20 else ""))
            return f"Базові ціни ({d['factor']:g} %): {n} позицій. Далі оновлюються разом з базовими цінами товару."
        return self._form_action(request, queryset, BasePriceForm, "Базові ціни товару", apply)

    @admin.action(description="✋ Ціни вручну (від'єднати від базових цін)")
    def action_manual(self, request, queryset):
        self.message_user(request, f"Від'єднано від базових цін: {services.use_manual_prices(queryset)} "
                                   "(поточні ціни залишились)")

    @admin.action(description="💶 Згенерувати ступені цін (шаблон з налаштувань)")
    def action_tiers_default(self, request, queryset):
        self.message_user(request, f"Ступені цін створено для {services.generate_tiers(queryset)} позицій")

    @admin.action(description="💶 Згенерувати ступені цін (свій шаблон)…")
    def action_tiers_custom(self, request, queryset):
        current = "\n".join(f'{s["min_qty"]}: {s["discount"]:g}' for s in ShopSettings.get().price_breaks or [])
        return self._form_action(request, queryset, TiersForm, "Ступені цін за кількістю",
            lambda qs, d: f"Ступені цін створено для {services.generate_tiers(qs, d['schedule'])} позицій",
            initial={"schedule": current})

    @admin.action(description="🧹 Видалити ступені цін")
    def action_tiers_clear(self, request, queryset):
        self.message_user(request, f"Видалено ступенів: {services.clear_tiers(queryset)}")

    @admin.action(description="📦 Мін. замовлення / крок / лише ці кількості…", permissions=["change"])
    def action_lot(self, request, queryset):
        return self._form_action(request, queryset, LotForm, "Лот для вибраних позицій",
            lambda qs, d: f"Лот змінено: {apply_lot_form(qs, d)} позицій")

    @admin.action(description="↩️ Ціна = ціна продажу товару")
    def action_reset_to_sale(self, request, queryset):
        self.message_user(request, f"Власну ціну скинуто: {services.reset_to_sale_price(queryset)}")

    @admin.action(description="🔢 Округлити ціни (правило з налаштувань)")
    def action_round(self, request, queryset):
        self.message_user(request, f"Округлено: {services.round_all(queryset)} позицій")

    @admin.action(description="📋 Скопіювати в інший магазин…")
    def action_copy(self, request, queryset):
        def apply(qs, d):
            n, skipped = services.copy_listings(qs.select_related("product"), d["target"], d["factor"],
                                                d["with_tiers"], d["overwrite"])
            return f"Скопійовано в «{d['target']}»: {n}, пропущено (вже є): {skipped}"
        return self._form_action(request, queryset, CopyForm, "Скопіювати позиції в інший магазин", apply)


# ── Каталог → додати в магазин ───────────────────────────────────────────────

@admin.register(ShopProduct)
class ShopProductAdmin(FormActionMixin, admin.ModelAdmin):
    list_display = ["sku", "name_col", "category_col", "sale_price", "purchase_price", "shops_col"]
    list_display_links = None
    list_filter = [("category", CategoryValuesFilter), ProductShopFilter, "kind", "is_active"]
    search_fields = ["sku", "sku_short", "name", "name_export", "manufacturer"]
    list_per_page = 100
    ordering = ["category", "sku"]
    actions = ["action_add_to_shop"]

    def has_add_permission(self, request):
        return False  # товари створюються у «Складі»

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        from inventory.category_badges import annotate
        qs = super().get_queryset(request).prefetch_related("shop_listings__shop").select_related("dk_listing")
        return annotate(qs)   # бейдж «Категорія» — без запиту на рядок

    @admin.display(description="Назва", ordering="name")
    def name_col(self, obj):
        return (obj.name or "")[:50]

    @admin.display(description="Категорія", ordering="category")
    def category_col(self, obj):
        from inventory.category_badges import column
        return column(obj)

    @admin.display(description="У магазинах")
    def shops_col(self, obj):
        from .badges import badges, dk_listing
        return badges(obj.shop_listings.all(), dk=dk_listing(obj))

    @admin.action(description="➕ Додати в магазин…")
    def action_add_to_shop(self, request, queryset):
        return publish_action(self, request, queryset, "Додати товари в магазин")   # + фото й дані одразу на сайт


from . import admin_accounts  # noqa: E402,F401  — акаунти покупців (особистий кабінет)
from . import admin_templates  # noqa: E402,F401  — шаблони листів
from . import admin_media  # noqa: E402,F401  — фото й даташити для сайту
from . import admin_search  # noqa: E402,F401  — 🔎 хто що шукав на сайті
from . import admin_portal_products  # noqa: E402,F401  — ⬆️ товари з порталу сайту
from . import admin_transfers  # noqa: E402,F401  — 💶 перекази за замовленнями сайту
from . import admin_site_documents  # noqa: E402,F401  — 📄 документи, які сайт надіслав покупцю



class _ZeroResultsFilter(admin.SimpleListFilter):
    title = "Результати"
    parameter_name = "zero"

    def lookups(self, request, model_admin):
        return [("1", "Шукали й не знайшли"), ("0", "Знаходили")]

    def queryset(self, request, queryset):
        if self.value() == "1":
            return queryset.filter(zero_results__gt=0)
        if self.value() == "0":
            return queryset.filter(zero_results=0)
        return queryset


@admin.register(ShopPortalAction)
class ShopPortalActionAdmin(admin.ModelAdmin):
    """📥 Що зробили із замовленнями в порталі магазину на сайті (shop/intake.py) — лише перегляд."""
    list_display = ["at", "shop", "order_col", "action", "user_name", "text_col"]
    list_filter = ["shop", "action"]
    search_fields = ["order__order_number", "user_name", "text"]
    date_hierarchy = "at"
    list_select_related = ["shop", "order"]
    readonly_fields = ["shop", "order", "user", "user_name", "at", "action", "text", "details"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description="Замовлення", ordering="order__order_number")
    def order_col(self, obj):
        return format_html('<a href="{}">{}</a>', reverse("admin:sales_salesorder_change", args=[obj.order_id]),
                           obj.order.order_number)

    @admin.display(description="Текст")
    def text_col(self, obj):
        return (obj.text or "")[:120]


@admin.register(ShopSearchQuery)
class ShopSearchQueryAdmin(admin.ModelAdmin):
    """Що шукають на сайтах магазинів (shop/search_assist.py): запит і лічильники + «Хто шукав» (ShopSearchEvent —
    покупці з кабінетом і анонімні гості дня), «📊 Статистика пошуку» (shop/search_stats.py)."""
    list_display = ["query", "shop", "searches", "zero_results", "last_results", "who_col", "last_at"]
    list_filter = ["shop", _ZeroResultsFilter]
    search_fields = ["query"]
    ordering = ["-searches"]
    readonly_fields = ["shop", "query", "searches", "zero_results", "last_results", "first_at", "last_at"]
    change_list_template = "admin/shop/shopsearchquery/change_list.html"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def get_urls(self):
        from django.urls import path
        return [path("stats/", self.admin_site.admin_view(self.stats_view), name="shop_shopsearchquery_stats")] \
            + super().get_urls()

    def get_changelist_instance(self, request):
        """«Хто шукав» — одним запитом для рядків сторінки."""
        cl = super().get_changelist_instance(request)
        from .search_stats import who_counts
        self._who = who_counts((r.shop_id, r.query) for r in cl.result_list)
        return cl

    @admin.display(description="Хто шукав")
    def who_col(self, obj):
        acc, guests = getattr(self, "_who", {}).get((obj.shop_id, obj.query), (0, 0))
        if not acc and not guests:
            return "—"
        from urllib.parse import urlencode
        url = reverse("admin:shop_shopsearchevent_changelist") + "?" + urlencode(
            {"shop__id__exact": obj.shop_id, "query": obj.query})
        bits = ([f"👤 {acc}"] if acc else []) + ([f"гостей {guests}"] if guests else [])
        return format_html('<a href="{}" title="Хто й коли шукав це">{}</a>', url, " · ".join(bits))

    def stats_view(self, request):
        """📊 Статистика пошуку: період, магазин — лише перегляд (shop/search_stats.py)."""
        from django.core.exceptions import PermissionDenied
        from django.template.response import TemplateResponse
        from .search_stats import PERIODS, stats
        if not self.has_view_permission(request):
            raise PermissionDenied
        shops = list(Shop.objects.order_by("-is_default", "name"))
        sid = request.GET.get("shop")
        shop = next((s for s in shops if str(s.pk) == sid), shops[0] if shops else None)
        try:
            days = int(request.GET.get("days") or 30)
        except ValueError:
            days = 30
        data = stats(shop, days) if shop is not None else None
        return TemplateResponse(request, "admin/shop/shopsearchquery/stats.html", {
            **self.admin_site.each_context(request), "title": "📊 Статистика пошуку на сайті", "opts": self.model._meta,
            "shops": shops, "shop": shop, "data": data, "periods": PERIODS,
            "can_people": request.user.has_perm("shop.view_shopcustomer"),
            "events_url": reverse("admin:shop_shopsearchevent_changelist"),
        })
