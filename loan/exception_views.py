from django.db.models import Q
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import (
    DestroyAPIView, ListAPIView, ListCreateAPIView, RetrieveUpdateDestroyAPIView,
)
from rest_framework.permissions import SAFE_METHODS, BasePermission

from accounts.views import IsStaffMember

from .document_views import LoanScopedMixin
from .models import ExceptionRecipient, LoanException
from .serializers import ExceptionRecipientSerializer, LoanExceptionSerializer
from .views import CanWriteLoan, visible_loans


def live_exceptions():
    return LoanException.objects.filter(is_deleted=False).select_related("author", "loan__opportunity")


class AdminWrites(BasePermission):
    message = "Only an admin can change this."

    def has_permission(self, request, view):
        return request.method in SAFE_METHODS or request.user.is_app_admin


class ExceptionRecipientListView(ListCreateAPIView):
    """GET the saved email addresses (staff); POST adds one (admins). POST body: email, name (optional)."""

    permission_classes = [IsStaffMember, AdminWrites]
    serializer_class = ExceptionRecipientSerializer
    queryset = ExceptionRecipient.objects.all()
    pagination_class = None


class ExceptionRecipientDetailView(DestroyAPIView):
    """DELETE a saved address (admins)."""

    permission_classes = [IsStaffMember, AdminWrites]
    queryset = ExceptionRecipient.objects.all()


class ExceptionListView(ListAPIView):
    """GET every exception on the loans the user can see (see visible_loans), newest first:
    the Exceptions tab. Staff only.

    Query params (optional): q, matched against the exception, loan name and loan number.
    """

    permission_classes = [IsStaffMember]
    serializer_class = LoanExceptionSerializer

    def get_queryset(self):
        qs = live_exceptions().filter(loan__in=visible_loans(self.request.user).values("pk"))
        q = self.request.query_params.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(body__icontains=q)
                | Q(loan__loan_number__icontains=q)
                | Q(loan__opportunity__name__icontains=q)
            )
        return qs


class LoanExceptionMixin(LoanScopedMixin):
    """Exceptions are internal, like notes: staff who can see the loan may read; read-level
    grantees can't write (see loan_write_allowed)."""

    permission_classes = [IsStaffMember, CanWriteLoan]
    serializer_class = LoanExceptionSerializer

    def get_queryset(self):
        return live_exceptions().filter(loan=self.loan)


class LoanExceptionListView(LoanExceptionMixin, ListCreateAPIView):
    """GET a loan's exceptions, newest first; POST adds one. POST body: body."""

    def perform_create(self, serializer):
        serializer.save(loan=self.loan, author=self.request.user)


class LoanExceptionDetailView(LoanExceptionMixin, RetrieveUpdateDestroyAPIView):
    """GET one exception; PATCH/PUT its body or status; DELETE removes it (soft delete).

    Only the exception's author or an admin may change or delete it.
    """

    def check_object_permissions(self, request, exception):
        super().check_object_permissions(request, exception)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not (
            request.user.is_app_admin or exception.author_id == request.user.pk
        ):
            raise PermissionDenied("Only the exception's author or an admin can change it.")

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.save(update_fields=["is_deleted", "updated_at"])
