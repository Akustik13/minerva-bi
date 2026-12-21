"""Адмінка онлайн-оплат (Stripe): налаштування в картці магазину, список оплат (логіка — shop/payments.py)."""
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from . import payments
from .models import Shop, ShopPayment

STRIPE_EVENTS = ["checkout.session.completed", "checkout.session.async_payment_succeeded",
                 "checkout.session.async_payment_failed", "checkout.session.expired", "charge.refunded"]


DUTY_CHOICES = [("", "— як було —"), ("minerva", "Minerva"), ("webshop", "Сайт магазину")]


def _valid(validator, value) -> bool:
    try:
        validator(value)
        return True
    except forms.ValidationError:
        return False


class ShopForm(forms.ModelForm):
    """Ключі Stripe — як паролі: збережене значення не показується, порожнє поле його не змінює."""
    stripe_secret_key = forms.CharField(
        label="Stripe: секретний ключ", required=False, max_length=255,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password", "size": 60}),
        help_text="sk_test_… (тестовий режим) або sk_live_… / обмежений rk_live_…. Порожньо — залишити збережений. "
                  "Ключ зберігається лише в Minerva, сайт його не бачить.")
    stripe_webhook_secret = forms.CharField(
        label="Stripe: секрет вебхука", required=False, max_length=255,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password", "size": 60}),
        help_text="whsec_… (Stripe → Developers → Webhooks → endpoint → Signing secret). Порожньо — залишити збережений.")
    stripe_clear = forms.BooleanField(label="Видалити збережені ключі Stripe", required=False)
    assistant_key = forms.CharField(
        label="Ключ помічника", required=False, max_length=255,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password", "size": 60}),
        help_text="Ключ сайту для RAG (X-Minerva-Bridge). Порожньо — залишити збережений; без збереженого — ключ "
                  "з private/minerva-config.php сайту. Передається лише серверу сайту ключем, прив'язаним до магазину.")
    assistant_clear = forms.BooleanField(label="Видалити збережений ключ помічника", required=False)
    payment_methods = forms.MultipleChoiceField(
        label="Показувати в касі", required=False, choices=Shop.PAYMENT_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        help_text="Що покупець бачить на сайті. Stripe — лише з ключем (блок «💳 Оплата Stripe» нижче). "
                  "Банківські реквізити для передоплати й строк оплати рахунку — у shop-config.php сайту. "
                  "Накладений платіж (Nachnahme) каса сайту покаже після оновлення сайту (клас оплати «cod»); "
                  "до того сайт його просто пропускає.")
    invoice_auto_send = forms.BooleanField(
        label="🧾 Надсилати рахунок покупцю автоматично", required=False,
        help_text="Для замовлень з інтернет-магазину (спільне для всіх магазинів): Vorkasse, рахунок і Nachnahme — "
                  "одразу після замовлення, Stripe — після оплати; рахунок PDF листом з пошти магазину. Тестовий лист "
                  "і журнал — <a href=\"/rechnungen/#auto\">🧾 Рахунки → «✉️ Рахунок покупцю автоматично»</a>.")
    payment_default = forms.ChoiceField(
        label="Вибрано за замовчуванням", required=False, choices=[("", "— перший зі списку —")] + Shop.PAYMENT_CHOICES)
    # 🔁 хто відповідає за документ нових замовлень сайту (Shop.doc_duty) — по одному полю на вид
    duty_OC = forms.ChoiceField(label="Bestellbestätigung (OC)", required=False, choices=DUTY_CHOICES)
    duty_CI = forms.ChoiceField(label="Rechnung (CI)", required=False, choices=DUTY_CHOICES)
    duty_copy = forms.ChoiceField(label="Копія рахунку для бухгалтерії", required=False, choices=DUTY_CHOICES)
    duty_reminder = forms.ChoiceField(label="Нагадування про оплату", required=False, choices=DUTY_CHOICES)
    duty_prepay = forms.ChoiceField(label="Підтвердження передоплати", required=False, choices=DUTY_CHOICES)
    duty_team = forms.ChoiceField(label="Лист команді про нове замовлення", required=False, choices=DUTY_CHOICES)

    class Meta:
        model = Shop
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from core.secrets import placeholder
        for name in ("stripe_secret_key", "stripe_webhook_secret", "assistant_key"):   # що збережено — замасковано
            if name in self.fields:
                self.fields[name].widget.attrs["placeholder"] = placeholder(getattr(self.instance, name, ""))
        methods = list(getattr(self.instance, "payment_methods", None) or [])
        # self.initial, а не field.initial: значення з бази ([] — ще не налаштовано) мають пріоритет над field.initial
        if "payment_methods" in self.fields:
            # ще не налаштовано: як зараз на сайті (передоплата, рахунок + Stripe, якщо був увімкнений)
            self.initial["payment_methods"] = methods or (
                ["prepayment", "invoice"] + (["stripe"] if getattr(self.instance, "stripe_enabled", False) else []))
        if "payment_default" in self.fields and methods:
            self.initial["payment_default"] = methods[0]
        duty = getattr(self.instance, "doc_duty", None) or {}
        for kind, _ in Shop.DUTY_KINDS:
            if f"duty_{kind}" in self.fields:
                self.initial[f"duty_{kind}"] = duty.get(kind, "") if isinstance(duty, dict) else ""
        if "invoice_auto_send" in self.fields:
            try:
                from sales.models_invoice import InvoiceSettings
                self.initial["invoice_auto_send"] = InvoiceSettings.get().auto_send
            except Exception:  # noqa: BLE001 — без рахунків (sales) — без перемикача
                self.fields.pop("invoice_auto_send")

    def _keep(self, name, prefixes, hint):
        value = (self.cleaned_data.get(name) or "").strip()
        if not value:
            return getattr(self.instance, name, "") if self.instance and self.instance.pk else ""
        if not value.startswith(prefixes):
            raise forms.ValidationError(hint)
        return value

    def clean_stripe_secret_key(self):
        return self._keep("stripe_secret_key", ("sk_", "rk_"),
                          "Потрібен секретний ключ sk_… або обмежений rk_… (pk_… — публічний, тут не підходить).")

    def clean_stripe_webhook_secret(self):
        return self._keep("stripe_webhook_secret", ("whsec_",), "Секрет вебхука починається з whsec_….")

    def clean_assistant_key(self):
        value = (self.cleaned_data.get("assistant_key") or "").strip()   # порожньо — залишити збережений
        return value or (self.instance.assistant_key if self.instance and self.instance.pk else "")

    def _clean_addresses(self, name):
        from django.core.validators import validate_email
        from .mail import addresses
        items = addresses(self.cleaned_data.get(name))
        bad = [a for a in items if not _valid(validate_email, a)]
        if bad:
            raise forms.ValidationError(f"Некоректні адреси: {', '.join(bad)}")
        return ", ".join(items)

    def clean_team_emails(self):
        return self._clean_addresses("team_emails")

    def clean_assistant_url(self):
        from .assistant import check_url
        url = (self.cleaned_data.get("assistant_url") or "").strip().rstrip("/")
        error = check_url(url)
        if error:
            raise forms.ValidationError(error)
        return url

    def _clean_letter_copies(self):
        """Копії листів з таблиці «Хто що кому шле» (поля mlc__<лист> / mlb__<лист> поза формою моделі; таблиця
        ставить mail_letters_form=1) → instance.mail_letters; немає таблиці на сторінці — без змін."""
        if self.data.get("mail_letters_form") != "1":
            return
        from .mail import clean_copies, copies_from_post
        letters, errors = clean_copies(copies_from_post(self.data))
        for e in errors:
            self.add_error(None, e)
        if not errors:
            self.instance.mail_letters = letters

    def _clean_duty(self):
        """Поля duty_<вид> → instance.doc_duty (лише коли вони є у формі; порожнє — «як було»)."""
        if not any(f"duty_{k}" in self.fields for k, _ in Shop.DUTY_KINDS):
            return
        from .bridge import clean_duty
        self.instance.doc_duty = clean_duty({k: self.cleaned_data.get(f"duty_{k}") for k, _ in Shop.DUTY_KINDS})

    def clean(self):
        d = super().clean()
        self._clean_letter_copies()
        self._clean_duty()
        if "payment_methods" not in self.fields:
            return d
        if d.get("stripe_clear"):
            d["stripe_secret_key"] = d["stripe_webhook_secret"] = ""
        if d.get("assistant_clear"):
            d["assistant_key"] = ""
        order = [m for m, _ in Shop.PAYMENT_CHOICES]
        methods = sorted(d.get("payment_methods") or [], key=order.index)
        default = d.get("payment_default") or ""
        if default and default not in methods:
            self.add_error("payment_default", "Цей спосіб не відмічено в «Показувати в касі».")
        elif default:
            methods = [default] + [m for m in methods if m != default]
        if not methods:
            self.add_error("payment_methods", "Оберіть хоча б один спосіб оплати.")
        if "stripe" in methods and not d.get("stripe_secret_key"):
            self.add_error("payment_methods", "Для Stripe потрібен секретний ключ (блок «💳 Оплата Stripe»).")
        d["payment_methods"] = methods
        return d


def stripe_tools(shop: Shop) -> str:
    """Стан Stripe у картці магазину: ключі, режим, адреса вебхука, перевірка."""
    if not shop or not shop.pk:
        return "Спершу збережіть магазин."
    def tail(v):
        return f"задано (…{v[-4:]})" if v else format_html('<span style="color:#e57373">{}</span>', "не задано")
    mode = payments.key_mode(shop.stripe_secret_key)
    mode_html = (format_html('<span style="color:#ffb74d">тестовий режим</span> — гроші не списуються, '
                             'картка 4242 4242 4242 4242') if mode == "test"
                 else format_html('<span style="color:#81c784">бойовий режим</span>') if mode == "live" else "—")
    path = payments.webhook_path(shop)
    last = ShopPayment.objects.filter(shop=shop).order_by("-created_at").first()
    problem = payments.embedded_problem(shop)
    embedded = (format_html('<span style="color:#81c784">{}</span>', "діє — форма Stripe на сторінці сайту (Kasse)")
                if not problem else format_html("{} — {}", "ні, перехід на сторінку Stripe",
                                                problem if problem != "вимкнено" else "галочка «Оплата на сторінці сайту»"))
    return format_html(
        '<div>Секретний ключ: {} · секрет вебхука: {} · {}</div>'
        '<div style="margin-top:6px">Оплата на сторінці сайту: {}</div>'
        '<div style="margin-top:6px">Адреса вебхука для Stripe (Developers → Webhooks → Add endpoint): '
        '<code id="stripe-hook-{}">{}</code>'
        '<script>(function(){{var c=document.getElementById("stripe-hook-{}");if(c)c.textContent=location.origin+c.textContent;}})();</script>'
        '<div class="help">Події: {}</div></div>'
        '<div style="margin-top:6px">Остання оплата: {}</div>'
        '<div style="margin-top:6px">Перевірка оплат: {}</div>'
        '<div style="margin-top:8px"><button type="submit" class="button" formaction="{}" formnovalidate>'
        '🔌 Перевірити ключ Stripe</button> '
        '<button type="submit" class="button" formaction="{}" formnovalidate>🔄 Перевірити незавершені оплати зараз</button> '
        '<span class="help">незбережені зміни на сторінці не зберігаються</span></div>',
        tail(shop.stripe_secret_key), tail(shop.stripe_webhook_secret), mode_html, embedded,
        shop.pk, path, shop.pk, ", ".join(STRIPE_EVENTS),
        format_html('<a href="{}">{} · {} {} · {}</a>', reverse("admin:shop_shoppayment_change", args=[last.pk]),
                    timezone.localtime(last.created_at).strftime("%d.%m.%Y %H:%M"), last.amount, last.currency,
                    last.get_status_display()) if last else "ще немає",
        payments.poll_state(shop),
        reverse("admin:shop_shop_stripe_check", args=[shop.pk]),
        reverse("admin:shop_shoppayment_check_open") + f"?shop={shop.pk}")


ORDERS_LIMIT = 50
OPEN_PAYMENT = ("unpaid", "pending", "failed")
ONLINE_PAY = ("stripe", "paypal")        # стан оплати приходить сам — вручну лише з підтвердженням


def pay_states() -> list:
    """Стани оплати для швидкої зміни в блоці (без «—»)."""
    from sales.models import SalesOrder
    return [(k, label) for k, label in SalesOrder.PAYMENT_STATUS_CHOICES if k]


def set_payment_status(request, pk: int, value: str, expect: str) -> str:
    """«🧾 Замовлення з сайту: оплата» → новий стан оплати замовлення магазину тим самим шляхом, що картка замовлення
    (shop.intake.save_order: блокування, право, форма поля → save_model: правило «після оплати», рахунок, сповіщення,
    історія). `expect` — стан, який людина бачила (інший зараз — PortalError 409). «Оплачено» — ще й рядок у журналі
    порталу (`ShopPortalAction` paid: портал бачить, хто й коли; строк прийняття — від оплати). → текст повідомлення."""
    from sales.models import SalesOrder
    from .intake import PortalError, _log, save_order
    states = dict(pay_states())
    if value not in states:
        raise PortalError(400, "bad_state", "Невідомий стан оплати.")
    o = get_object_or_404(SalesOrder.objects.exclude(document_type="QUOTE"), pk=pk)
    shop = Shop.objects.filter(slug=o.source).first()
    if shop is None:
        raise PortalError(404, "not_shop", "Це не замовлення з сайту магазину.")
    old = o.get_payment_status_display() if o.payment_status else "—"
    if o.payment_status == value:
        return f"{o.order_number}: уже «{states[value]}»."
    was_paid = o.payment_status == "paid"
    o, _held = save_order(request.user, o.pk, {"payment_status": value}, request=request,
                          stale=lambda obj: (obj.payment_status or "") != (expect or ""))
    if value == "paid" and not was_paid:
        _log(shop, o, request.user, "paid", (o.get_payment_method_display() if o.payment_method else ""),
             {"via": "minerva"})
    return f"{o.order_number}: стан оплати «{old}» → «{states[value]}»."


def shop_orders_overview(request) -> dict | None:
    """Блок «🧾 Замовлення з сайту: оплата» над онлайн-оплатами: кожне замовлення магазину — спосіб і стан оплати
    (Vorkasse / Rechnung теж, а не лише Stripe), сума до оплати брутто, остання спроба Stripe. `?orders=all` — усі,
    інакше не оплачені (крім скасованих). Лише з правом бачити замовлення."""
    if not request.user.has_perm("sales.view_salesorder"):
        return None
    from sales.models import SalesOrder
    from sales.payment_info import COLORS, payment
    from .models import ShopOrder
    mode = "all" if request.GET.get("orders") == "all" else "open"
    slugs = list(Shop.objects.values_list("slug", flat=True))
    qs = (SalesOrder.objects.filter(source__in=slugs).exclude(document_type="QUOTE")
          .prefetch_related("shop_payments").order_by("-order_date", "-pk"))
    open_qs = qs.filter(payment_status__in=OPEN_PAYMENT).exclude(status="cancelled")
    orders = list((qs if mode == "all" else open_qs)[:ORDERS_LIMIT])
    rates = dict(ShopOrder.objects.filter(order__in=orders).values_list("order_id", "vat_rate"))
    rows = []
    for o in orders:
        pay, rate = payment(o), rates.get(o.pk)
        net = payments._money(o.total_price) + payments._money(o.shipping_cost)
        gross = net + payments._money(net * rate / 100) if rate is not None else None
        attempt = max(o.shop_payments.all(), key=lambda p: p.pk, default=None)
        rows.append({"order": o, "url": reverse("admin:sales_salesorder_change", args=[o.pk]), "pay": pay,
                     "color": COLORS[pay["tone"]] if pay else COLORS["muted"],
                     "amount": f"{gross:.2f} {(o.currency or 'EUR').upper()}" if gross is not None
                     else f"{payments._money(o.total_price):.2f} {o.currency or ''} нетто",
                     "stripe": attempt.get_status_display() if attempt else ""})
    base = reverse("admin:sales_salesorder_changelist")
    can_pay = request.user.has_perm("sales.change_salesorder")
    return {"rows": rows, "mode": mode, "open_count": open_qs.count(), "total": qs.count(), "limit": ORDERS_LIMIT,
            "orders_url": f"{base}?from_shop=1", "open_url": f"{base}?from_shop=1&pay=open",
            "can_pay": can_pay, "states": pay_states() if can_pay else [], "online": ONLINE_PAY,
            "back": "?orders=all" if mode == "all" else ""}


def _attach_customers(payments_, user):
    """payment._crm — клієнт CRM замовлення (ключ CRM, потім email; два запити на всю сторінку), _crm_open — чи
    відкриє людина його картку."""
    from crm.models import Customer
    orders = [p.order for p in payments_]
    keys = {o.customer_key for o in orders if o.customer_key}
    emails = {o.email.lower() for o in orders if o.email}
    by_key = {c.external_key: c for c in Customer.objects.filter(external_key__in=keys)} if keys else {}
    by_email = {}
    if emails:
        for c in Customer.objects.filter(email__in=list(emails)).order_by("pk"):
            by_email.setdefault((c.email or "").lower(), c)
    can_open = bool(user is not None and user.has_perm("crm.view_customer"))
    for p in payments_:
        o = p.order
        p._crm = by_key.get(o.customer_key) or by_email.get((o.email or "").lower())
        p._crm_open = can_open


@admin.register(ShopPayment)
class ShopPaymentAdmin(admin.ModelAdmin):
    list_display = ["created_at", "order_link", "customer_col", "shop", "amount_col", "status_col", "livemode", "paid_at",
                    "stripe_link"]
    list_filter = ["status", "shop", "livemode"]
    search_fields = ["order__order_number", "session_id", "payment_intent", "order__email", "order__client",
                     "order__contact_name"]
    list_select_related = ["order", "shop"]
    actions = ["action_sync"]
    readonly_fields = ["order_link", "customer_col", "shop", "provider", "session_id", "payment_intent", "url", "amount",
                       "currency", "status", "livemode", "last_event", "expires_at", "paid_at", "created_at",
                       "updated_at", "stripe_link"]
    fields = readonly_fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False  # лише перегляд: стан оплати змінюють Stripe (вебхук) або дія «Оновити стан зі Stripe»

    @admin.display(description="Замовлення", ordering="order__order_number")
    def order_link(self, obj):
        return format_html('<a href="{}">{}</a>', reverse("admin:sales_salesorder_change", args=[obj.order_id]),
                           obj.order.order_number)

    def get_changelist_instance(self, request):
        """Клієнти CRM рядків — одним запитом на сторінку (як `SalesOrder.crm_customer`: ключ CRM, потім email)."""
        cl = super().get_changelist_instance(request)
        _attach_customers(cl.result_list, request.user)
        return cl

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            _attach_customers([obj], request.user)
        return obj

    @admin.display(description="Клієнт", ordering="order__client")
    def customer_col(self, obj):
        o = obj.order
        who = o.client or o.contact_name or o.email or "—"
        sub = [x for x in (o.contact_name if o.client and o.contact_name != o.client else "", o.email) if x]
        customer, can_open = getattr(obj, "_crm", None), getattr(obj, "_crm_open", False)
        head = (format_html('<a href="{}" translate="no">{}</a>', reverse("admin:crm_customer_change", args=[customer.pk]),
                            who) if customer is not None and can_open else format_html('<span translate="no">{}</span>', who))
        if not sub:
            return head
        return format_html('{}<div style="font-size:12px;opacity:.75" translate="no">{}</div>', head, " · ".join(sub))

    @admin.display(description="Сума", ordering="amount")
    def amount_col(self, obj):
        return f"{obj.amount:.2f} {obj.currency}"

    @admin.display(description="Статус", ordering="status")
    def status_col(self, obj):
        color = {"paid": "#81c784", "refunded": "#90a4ae", "failed": "#e57373", "expired": "#9e9e9e"}.get(obj.status, "#ffb74d")
        return format_html('<span style="color:{}">{}</span>', color, obj.get_status_display())

    @admin.display(description="Stripe")
    def stripe_link(self, obj):
        return format_html('<a href="{}" target="_blank" rel="noopener">відкрити ↗</a>', payments.dashboard_url(obj))

    # ── Перевірка незавершених оплат: усі / магазин / клієнт CRM / акаунт покупця ──
    def get_urls(self):
        view = self.admin_site.admin_view
        return [
            path("check-open/", view(self._check_open_view), name="shop_shoppayment_check_open"),
            path("check-crm/<int:pk>/", view(self._check_crm_view), name="shop_shoppayment_check_crm"),
            path("check-account/<int:pk>/", view(self._check_account_view), name="shop_shoppayment_check_account"),
            path("order-pay/<int:pk>/", view(self._order_pay_view), name="shop_shoppayment_order_pay"),
        ] + super().get_urls()

    def _guard(self, request):
        if request.method != "POST" or not self.has_view_permission(request):
            raise PermissionDenied

    def _check_open_view(self, request):
        self._guard(request)
        qs = ShopPayment.objects.all()
        if request.GET.get("shop"):
            qs = qs.filter(shop_id=request.GET["shop"])
        self.message_user(request, payments.stats_text(payments.check_payments(qs)))
        return redirect(request.META.get("HTTP_REFERER") or reverse("admin:shop_shoppayment_changelist"))

    def _order_pay_view(self, request, pk):
        """POST {payment_status | state, expect, back}: швидка зміна стану оплати з блоку «🧾 Замовлення з сайту»."""
        from .intake import PortalError
        if request.method != "POST":
            raise PermissionDenied
        if not request.user.has_perm("sales.change_salesorder"):
            raise PermissionDenied
        value = request.POST.get("payment_status") or request.POST.get("state") or ""
        try:
            self.message_user(request, set_payment_status(request, pk, value, request.POST.get("expect", "")))
        except PortalError as e:
            self.message_user(request, e.message, messages.ERROR)
        back = "?orders=all" if request.POST.get("back") == "?orders=all" else ""   # лише вкладка блоку
        return redirect(reverse("admin:shop_shoppayment_changelist") + back)

    def _check_crm_view(self, request, pk):
        from crm.models import Customer
        self._guard(request)
        customer = get_object_or_404(Customer, pk=pk)
        self.message_user(request, f"{customer}: " + payments.stats_text(
            payments.check_orders(payments.customer_orders(customer))))
        return redirect(reverse("admin:crm_customer_change", args=[pk]))

    def _check_account_view(self, request, pk):
        from .models import ShopCustomer
        self._guard(request)
        account = get_object_or_404(ShopCustomer, pk=pk)
        self.message_user(request, f"{account.email}: " + payments.stats_text(
            payments.check_orders(account.orders.values_list("order_id", flat=True))))
        return redirect(reverse("admin:shop_shopcustomer_change", args=[pk]))

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["poll_states"] = [(s, payments.poll_state(s)) for s in Shop.objects.exclude(stripe_secret_key="")]
        extra_context["open_count"] = payments.unfinished().count()
        extra_context["shop_orders"] = shop_orders_overview(request)
        if "orders" in request.GET:    # перемикач блоку замовлень — не фільтр списку оплат (Django відкинув би його)
            query = request.GET.copy()
            query.pop("orders")
            request.GET = query
            request.META["QUERY_STRING"] = query.urlencode()
        return super().changelist_view(request, extra_context)

    @admin.action(description="🔄 Оновити стан зі Stripe")
    def action_sync(self, request, queryset):
        done = 0
        for p in queryset.select_related("shop", "order"):
            try:
                payments.sync(p)
                done += 1
            except payments.PaymentError as e:
                self.message_user(request, f"{p.order}: {e.message}", messages.ERROR)
        if done:
            self.message_user(request, f"Оновлено зі Stripe: {done}.")
