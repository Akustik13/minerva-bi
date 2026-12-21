from django.urls import path, include
from rest_framework.routers import DefaultRouter

from . import accounts, agent_tools, files, mcp, media, packaging, payments, purchases, search, site_admin
from . import product_numbers as pnum
from . import shop_data as sd
from . import shop_portal as sp
from . import projects as proj
from . import suppliers as sup
from .views import (
    SalesOrderViewSet, ProductViewSet, CustomerViewSet, StockViewSet, MovementViewSet,
    LocationViewSet, CategoryViewSet, ShipmentViewSet, WebhookViewSet, ShopProductViewSet, ShopShippingView,
    ShopAssistantView, ping,
)

from . import knowledge_views as kv
from . import meetings_views as mv

router = DefaultRouter()
router.register("stock",           StockViewSet,      basename="stock")
router.register("stock-movements", MovementViewSet,   basename="stock-movement")
router.register("locations",       LocationViewSet,   basename="location")
router.register("categories",      CategoryViewSet,   basename="category")
router.register("shop/products",   ShopProductViewSet, basename="shop-product")
router.register("products",        ProductViewSet,    basename="product")
router.register("orders",          SalesOrderViewSet, basename="order")
router.register("shipments",       ShipmentViewSet,   basename="shipment")
router.register("customers",       CustomerViewSet,   basename="customer")
router.register("webhooks",        WebhookViewSet,    basename="webhook")
router.register("purchase-orders", purchases.PurchaseOrderViewSet, basename="purchase-order")
router.register("packaging",       packaging.PackagingViewSet, basename="packaging")

account_urls = [
    path("",                  accounts.StatusView.as_view(),      name="api-account-status"),
    path("register/",         accounts.RegisterView.as_view(),    name="api-account-register"),
    path("resend/",           accounts.ResendView.as_view(),      name="api-account-resend"),
    path("verify/",           accounts.VerifyView.as_view(),      name="api-account-verify"),
    path("login/",            accounts.LoginView.as_view(),       name="api-account-login"),
    path("logout/",           accounts.LogoutView.as_view(),      name="api-account-logout"),
    path("password/forgot/",  accounts.ForgotView.as_view(),      name="api-account-forgot"),
    path("password/reset/",   accounts.ResetView.as_view(),       name="api-account-reset"),
    path("me/",               accounts.MeView.as_view(),          name="api-account-me"),
    path("me/password/",      accounts.PasswordView.as_view(),    name="api-account-password"),
    path("me/orders/",        accounts.OrdersView.as_view(),      name="api-account-orders"),
    path("me/orders/<str:number>/", accounts.OrderDetailView.as_view(), name="api-account-order"),
    path("me/orders/<str:number>/pay/", accounts.OrderPayView.as_view(), name="api-account-order-pay"),
    path("me/orders/<str:number>/documents/<str:name>/", accounts.OrderDocumentView.as_view(),
         name="api-account-order-document"),
    path("me/cart/",          accounts.CartView.as_view(),        name="api-account-cart"),
]

urlpatterns = [
    path("ping/", ping, name="api-ping"),
    path("shop/shipping/", ShopShippingView.as_view(), name="api-shop-shipping"),
    path("shop/assistant/", ShopAssistantView.as_view(), name="api-shop-assistant"),
    path("shop/staff/login/", site_admin.StaffLoginView.as_view(), name="api-shop-staff-login"),
    path("shop/site-events/", site_admin.SiteEventView.as_view(), name="api-shop-site-events"),
    path("shop/pair/", site_admin.PairView.as_view(), name="api-shop-pair"),
    path("shop/site-mail/", site_admin.SiteMailView.as_view(), name="api-shop-site-mail"),
    path("shop/search/assist/", search.ShopSearchAssistView.as_view(), name="api-shop-search-assist"),
    path("shop/account/", include(account_urls)),
    # 👥 Покупці, замовлення й статистика магазину — лише читання, право shop:read (api/shop_data.py)
    path("shop/shops/", sd.ShopsView.as_view(), name="api-shop-shops"),
    path("shop/customers/", sd.ShopCustomersView.as_view(), name="api-shop-customers"),
    path("shop/customers/<str:ref>/orders/", sd.ShopCustomerOrdersView.as_view(), name="api-shop-customer-orders"),
    path("shop/customers/<str:ref>/", sd.ShopCustomerView.as_view(), name="api-shop-customer"),
    path("shop/orders/", sd.ShopOrdersView.as_view(), name="api-shop-orders"),
    path("shop/orders/<str:number>/documents/versions/<str:version_id>/", sd.ShopOrderDocumentVersionView.as_view(),
         name="api-shop-order-document-version"),
    path("shop/orders/<str:number>/documents/<str:name>/", sd.ShopOrderDocumentView.as_view(),
         name="api-shop-order-document"),
    path("shop/orders/<str:number>/", sd.ShopOrderView.as_view(), name="api-shop-order"),
    path("shop/stats/", sd.ShopStatsView.as_view(), name="api-shop-stats"),
    # 🏪 Портал магазину на сайті (/marketplace/) — ключ сайту + X-Staff-Token співробітника (api/shop_portal.py)
    path("shop/portal/", sp.PortalSummaryView.as_view(), name="api-shop-portal"),
    path("shop/portal/orders/", sp.PortalOrdersView.as_view(), name="api-shop-portal-orders"),
    path("shop/portal/orders/<str:number>/documents/<str:name>/", sp.PortalOrderDocumentView.as_view(),
         name="api-shop-portal-order-document"),
    path("shop/portal/orders/<str:number>/<str:do>/", sp.PortalOrderActionView.as_view(),
         name="api-shop-portal-order-action"),
    path("shop/portal/orders/<str:number>/", sp.PortalOrderView.as_view(), name="api-shop-portal-order"),
    path("shop/portal/intake/", sp.PortalIntakeView.as_view(), name="api-shop-portal-intake"),
    path("shop/portal/customers/", sp.PortalCustomersView.as_view(), name="api-shop-portal-customers"),
    path("shop/portal/customers/<str:ref>/", sp.PortalCustomerView.as_view(), name="api-shop-portal-customer"),
    path("shop/portal/products/", sp.PortalProductsView.as_view(), name="api-shop-portal-products"),
    path("shop/portal/stats/", sp.PortalStatsView.as_view(), name="api-shop-portal-stats"),
    path("shop/portal/publish/", sp.PortalPublishView.as_view(), name="api-shop-portal-publish"),
    path("shop/portal/publish/form/", sp.PortalPublishFormView.as_view(), name="api-shop-portal-publish-form"),
    path("shop/portal/publish/settings/", sp.PortalPublishSettingsView.as_view(),
         name="api-shop-portal-publish-settings"),
    path("shop/portal/publish/<int:pk>/", sp.PortalPublishItemView.as_view(), name="api-shop-portal-publish-item"),
    path("shop/portal/publish/<int:pk>/<str:do>/", sp.PortalPublishActionView.as_view(),
         name="api-shop-portal-publish-action"),
    path("shop/media/status/", media.MediaStatusView.as_view(), name="api-shop-media-status"),
    path("shop/media/<str:sha>/", media.MediaFileView.as_view(), name="api-shop-media-file"),
    path("shop/payments/", payments.PaymentsStatusView.as_view(), name="api-payments-status"),
    path("shop/payments/stripe/checkout/", payments.StripeCheckoutView.as_view(), name="api-stripe-checkout"),
    path("shop/payments/stripe/sync/", payments.StripeSyncView.as_view(), name="api-stripe-sync"),
    path("payments/stripe/webhook/<slug:slug>/", payments.StripeWebhookView.as_view(), name="api-stripe-webhook"),
    # База знань для RAG (api/schemas/knowledge)
    path("knowledge/changes/", kv.ChangesView.as_view(), name="knowledge-changes"),
    path("knowledge/documents/<str:document_id>/", kv.DocumentView.as_view(), name="knowledge-document"),
    path("knowledge/documents/<str:document_id>/attachments/<int:index>/", kv.AttachmentView.as_view(),
         name="knowledge-attachment"),
    path("knowledge/manifest/snapshots/", kv.SnapshotCreateView.as_view(), name="knowledge-snapshots"),
    path("knowledge/manifest/snapshots/<uuid:snapshot_id>/", kv.SnapshotPageView.as_view(),
         name="knowledge-snapshot"),
    path("knowledge/status/", kv.StatusView.as_view(), name="knowledge-status"),
    path("knowledge/summary/", kv.SummaryView.as_view(), name="knowledge-summary"),
    # 🧬 Саморозвиток — побажання (evolve:read) і виконавець Claude Code на ПК (evolve:write) — evolve/api.py
    path("evolve/", include("evolve.api_urls")),
    # 🎙 Наради — лише вікно запису на RAG-ПК (ключ meetings:write; логіка — meetings/services.py, README розділ 13)
    path("meetings/redeem/", mv.MeetingRedeemView.as_view(), name="meetings-redeem"),
    path("meetings/view/", mv.MeetingViewRedeemView.as_view(), name="meetings-view"),
    path("meetings/sync/", mv.MeetingSyncView.as_view(), name="meetings-sync"),
    path("meetings/ping/", mv.MeetingPingView.as_view(), name="meetings-ping"),
    path("meetings/<int:meeting_id>/status/", mv.MeetingStatusView.as_view(), name="meetings-status"),
    path("meetings/<int:meeting_id>/transcript/", mv.MeetingTranscriptView.as_view(), name="meetings-transcript"),
    path("meetings/<int:meeting_id>/moments/", mv.MeetingMomentsView.as_view(), name="meetings-moments"),
    path("files/", files.FilesView.as_view(), name="agent-files"),                 # 📎 файли агента (api/files.py)
    path("files/download/", files.FileDownloadView.as_view(), name="agent-file-download"),
    path("files/text/", files.FileTextView.as_view(), name="agent-file-text"),
    path("files/link/<str:token>/", files.FileLinkView.as_view(), name="agent-file-link"),
    path("files/upload/<str:token>/", files.FileUploadLinkView.as_view(), name="agent-file-upload-link"),
    path("rag/datasheets/", files.RagDatasheetsView.as_view(), name="rag-datasheets"),   # 🔎 RAG-ПК
    path("rag/history/", files.RagHistoryView.as_view(), name="rag-history"),
    # 🏭 Постачальники, 🪪 візитки, 📨 запити (RFQ) — читання від імені людини ключа (api/suppliers.py)
    path("suppliers/", sup.SuppliersView.as_view(), name="agent-suppliers"),
    path("suppliers/filters/", sup.SupplierFiltersView.as_view(), name="agent-supplier-filters"),
    path("suppliers/cards/", sup.CardsView.as_view(), name="agent-supplier-cards"),
    path("suppliers/cards/stats/", sup.CardStatsView.as_view(), name="agent-supplier-card-stats"),
    path("suppliers/cards/<int:pk>/", sup.CardDetailView.as_view(), name="agent-supplier-card"),
    path("suppliers/<int:pk>/", sup.SupplierDetailView.as_view(), name="agent-supplier"),
    path("supplier-requests/", sup.RequestsView.as_view(), name="agent-supplier-requests"),
    path("supplier-requests/form/", sup.RequestFormView.as_view(), name="agent-supplier-request-form"),
    path("supplier-requests/<str:ref>/table/", sup.RequestTableView.as_view(), name="agent-supplier-request-table"),
    path("supplier-requests/<str:ref>/", sup.RequestDetailView.as_view(), name="agent-supplier-request"),
    # 📁 Проєкти — читання, план у форматі обміну, файл плану (api/projects.py); зміни — /agent/tools/propose_project…
    path("projects/", proj.ProjectsView.as_view(), name="agent-projects"),
    path("projects/form/", proj.ProjectFormView.as_view(), name="agent-project-form"),
    path("projects/<str:ref>/plan/", proj.ProjectPlanView.as_view(), name="agent-project-plan"),
    path("projects/<str:ref>/export/", proj.ProjectExportView.as_view(), name="agent-project-export"),
    path("projects/<str:ref>/", proj.ProjectDetailView.as_view(), name="agent-project"),
    # 🔢 Номери продукції — реєстр, довідка за номером, наступний вільний, підбір, видача (api/product_numbers.py)
    path("product-numbers/", pnum.ProductNumbersView.as_view(), name="product-numbers"),
    path("product-numbers/next/", pnum.ProductNumberNextView.as_view(), name="product-numbers-next"),
    path("product-numbers/dictionaries/", pnum.ProductNumberDictionariesView.as_view(),
         name="product-numbers-dictionaries"),
    path("product-numbers/suggest/", pnum.ProductNumberSuggestView.as_view(), name="product-numbers-suggest"),
    path("product-numbers/<str:ref>/", pnum.ProductNumberDetailView.as_view(), name="product-number"),
    # 🤖 інструменти агента (MCP) звичайним REST (api/agent_tools.py)
    path("agent/tools/", agent_tools.AgentToolsView.as_view(), name="agent-tools"),
    path("agent/tools/<str:name>/", agent_tools.AgentToolCallView.as_view(), name="agent-tool-call"),
    path("mcp/", mcp.MCPView.as_view(), name="mcp"),
    path("mcp", mcp.MCPView.as_view(), name="mcp_no_slash"),   # клієнти, де адресу вписано без «/» у кінці   # 🤖 MCP-сервер для зовнішніх агентів (agent/mcp.py)
    path("", include(router.urls)),
]
