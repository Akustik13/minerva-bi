from django.urls import path
from . import views, views_payments

app_name = "accounting"

urlpatterns = [
    path("invoice/<int:pk>/pdf/", views.invoice_pdf, name="invoice_pdf"),
    # 💳 Підтвердження оплат
    path("gate/", views_payments.gate_view, name="gate"),
    path("payments/", views_payments.index_view, name="payments"),
    path("payments/unlock/", views_payments.unlock_view, name="payments_unlock"),
    path("payments/lock/", views_payments.lock_view, name="payments_lock"),
    path("payments/fetch/", views_payments.fetch_view, name="payments_fetch"),
    path("payments/entry/<int:pk>/", views_payments.entry_view, name="payments_entry"),
    path("payments/analysis/", views_payments.analysis_view, name="payments_analysis"),
    path("payments/rules/", views_payments.rules_view, name="payments_rules"),
    path("payments/setup/", views_payments.setup_view, name="payments_setup"),
]
