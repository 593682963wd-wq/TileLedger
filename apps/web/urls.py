"""职责：中文门店任务页面路由。"""

from django.urls import path

from apps.web import views

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("stores/switch/", views.switch_store, name="store-switch"),
    path("", views.dashboard, name="dashboard"),
    path("estimate/", views.estimate, name="estimate"),
    path("catalog/", views.catalog, name="catalog"),
    path("orders/", views.orders, name="orders"),
    path("orders/<uuid:object_id>/", views.order_detail, name="order-detail"),
    path("orders/<uuid:object_id>/customer/", views.order_detail, {"customer_copy": True}, name="customer-order"),
    path("warehouse/", views.warehouse, name="warehouse"),
    path("delivery/", views.delivery, name="delivery"),
    path("finance/", views.finance, name="finance"),
    path("reports/", views.reports, name="reports"),
    path("receipts/<uuid:command_id>/", views.receipt_lookup, name="receipt-lookup"),
    path("commands/<str:action>/", views.command_form, name="command-form"),
]
