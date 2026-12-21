from django.urls import path

from . import views

app_name = "resource_center"

urlpatterns = [
    path("", views.ResourceListView.as_view(), name="resource_list"),
    path("<int:pk>/", views.ResourceDetailView.as_view(), name="resource_detail"),
]
