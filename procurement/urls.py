from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("open/<str:mode>/", views.open_card, name="open"),
    path("cards/<uuid:card_id>/", views.show_card, name="card"),
    path("cards/<uuid:card_id>/history/", views.history, name="history"),
    path("cards/<uuid:card_id>/preview/", views.preview_plan, name="preview"),
    path("cards/<uuid:card_id>/actions/<str:operation>/", views.action, name="action"),
    path("cards/<uuid:card_id>/releases/<int:body_id>/", views.release_variant, name="release_variant"),
]
handler404 = "procurement.views.not_found"
