"""职责：注册健康、动作回执与门店页面。"""

from django.urls import include, path

from apps.core import views

urlpatterns = [
    path("livez", views.livez, name="livez"),
    path("healthz", views.healthz, name="healthz"),
    path("api/commands/<str:action>/", views.command, name="api-command"),
    path("api/command-results/<uuid:command_id>/", views.command_result, name="command-result"),
    path("", include("apps.web.urls")),
]
