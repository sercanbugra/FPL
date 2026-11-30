from django.urls import path
from . import views

urlpatterns = [
    path("", views.index, name="index"),
    path("api/myteam", views.api_myteam, name="api_myteam"),
    path("api/data", views.api_data, name="api_data"),
    path("api/suggestions", views.api_suggestions, name="api_suggestions"),
    path("api/forecast", views.api_forecast, name="api_forecast"),
    path("api/squad-builder", views.api_squad_builder, name="api_squad_builder"),
    path("api/table", views.api_table, name="api_table"),
    path("api/fixtures", views.api_fixtures, name="api_fixtures"),
    path("api/predictions", views.api_predictions, name="api_predictions"),
    path("api/h2h", views.api_h2h, name="api_h2h"),
    path("api/mini-league", views.api_mini_league, name="api_mini_league"),
    path("api/captaincy", views.api_captaincy, name="api_captaincy"),
    path("api/transfers", views.api_transfers, name="api_transfers"),
    path("api/player-summary/<int:player_id>", views.api_player_summary, name="api_player_summary"),
    path("api/pricechanges", views.api_pricechanges, name="api_pricechanges"),
    path("api/pricechanges_fpl", views.api_pricechanges_fpl, name="api_pricechanges_fpl"),
]
