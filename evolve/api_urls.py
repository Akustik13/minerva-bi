from django.urls import path

from . import api

urlpatterns = [
    path("wishes/", api.WishesView.as_view(), name="evolve-wishes"),
    path("runner/status/", api.StatusView.as_view(), name="evolve-runner-status"),
    path("runner/claim/", api.ClaimView.as_view(), name="evolve-runner-claim"),
    path("runner/sync/", api.SyncView.as_view(), name="evolve-runner-sync"),
    path("runner/<int:pk>/progress/", api.ProgressView.as_view(), name="evolve-runner-progress"),
    path("runner/analysis/<int:pk>/report/", api.AnalysisReportView.as_view(), name="evolve-runner-analysis"),
    path("runner/<int:pk>/report/", api.ReportView.as_view(), name="evolve-runner-report"),
]
