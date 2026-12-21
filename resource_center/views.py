from rest_framework.generics import ListCreateAPIView, RetrieveUpdateDestroyAPIView
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated

from .models import Resource
from .serializers import ResourceSerializer


class AdminWrites(BasePermission):
    message = "Only an admin can change resources."

    def has_permission(self, request, view):
        return request.method in SAFE_METHODS or request.user.is_app_admin


class ResourceQuerysetMixin:
    permission_classes = [IsAuthenticated, AdminWrites]
    serializer_class = ResourceSerializer

    def get_queryset(self):
        qs = Resource.objects.all()
        # Borrowers and brokers only ever see active resources; staff see all unless they ask
        if self.request.user.is_portal_user or self.request.query_params.get("active") == "true":
            qs = qs.filter(is_active=True)
        return qs


class ResourceListView(ResourceQuerysetMixin, ListCreateAPIView):
    """GET the Resource Center, ordered by category then position (everyone signed in; portal
    users get active ones only). POST adds one (admins). Query params: active=true (staff)."""

    pagination_class = None

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)


class ResourceDetailView(ResourceQuerysetMixin, RetrieveUpdateDestroyAPIView):
    """GET one resource; PATCH/PUT changes it; DELETE removes it (admins). To hide one but keep
    it, PATCH is_active=false."""
