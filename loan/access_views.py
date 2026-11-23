from django.db.models import Exists, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import ListAPIView, ListCreateAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.views import IsStaffMember

from .access_services import LoanAccessError, LoanAccessService
from .models import Loan, LoanAccessRequest, LoanOfficer
from .serializers import (
    LoanAccessDecisionSerializer, LoanAccessLevelSerializer, LoanAccessRequestCreateSerializer,
    LoanAccessRequestSerializer, LoanSearchResultSerializer,
)
from .views import LoanPagination, visible_loans


class AccessErrorMixin:
    def handle_exception(self, exc):
        if isinstance(exc, LoanAccessError):
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return super().handle_exception(exc)


def my_pending(user):
    return LoanAccessRequest.objects.filter(
        loan=OuterRef("pk"), requester=user, status=LoanAccessRequest.Status.PENDING, is_deleted=False,
    ).values("pk")[:1]


def access_requests_for(user):
    """Requests the user may see: admins all; others their own and those on loans they're an officer on."""
    qs = LoanAccessRequest.objects.filter(is_deleted=False).select_related(
        "loan__opportunity", "loan__borrower", "requester", "decided_by", "revoked_by",
    )
    if user.is_app_admin:
        return qs
    officer = LoanOfficer.objects.filter(loan=OuterRef("loan"), officer=user, is_deleted=False)
    return qs.filter(Q(requester=user) | Exists(officer))


class LoanSearchView(ListAPIView):
    """GET (staff) every loan, seen or not, to find one to ask access for.

    Query params: search (loan number, loan name, borrower name or email), page, page_size.
    Each row says whether you already have access (and at what level) and your pending
    request's id, if any.
    """

    permission_classes = [IsStaffMember]
    pagination_class = LoanPagination
    serializer_class = LoanSearchResultSerializer

    def get_queryset(self):
        user = self.request.user
        granted = LoanAccessRequest.grants_for(user).filter(loan=OuterRef("pk")).values("level")[:1]
        qs = (
            Loan.objects.filter(is_deleted=False)
            .select_related("borrower", "opportunity__stage")
            .prefetch_related("officer_assignments__officer")
            .annotate(
                has_access=Exists(visible_loans(user).values("pk").filter(pk=OuterRef("pk"))),
                granted_level=Subquery(granted),
                pending_request=Subquery(my_pending(user)),
            )
        )
        search = self.request.query_params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(loan_number__icontains=search) | Q(opportunity__name__icontains=search)
                | Q(borrower__email__icontains=search) | Q(borrower__first_name__icontains=search)
                | Q(borrower__last_name__icontains=search)
            )
        return qs.order_by("-created_at", "-id")


class LoanAccessRequestListCreateView(AccessErrorMixin, ListCreateAPIView):
    """GET access requests you asked for or may decide (admins: all); POST asks for access.

    GET query params (optional): status (pending/approved/denied/revoked), mine=true (only yours).
    POST body: loan, level (read, the default, or write), message (optional).
    400 if you already have that access or a request is already waiting.
    """

    permission_classes = [IsStaffMember]

    def get_serializer_class(self):
        return LoanAccessRequestCreateSerializer if self.request.method == "POST" else LoanAccessRequestSerializer

    def get_queryset(self):
        params = self.request.query_params
        qs = access_requests_for(self.request.user)
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("mine") == "true":
            qs = qs.filter(requester=self.request.user)
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        request_ = LoanAccessService.request_access(
            data["loan"], request.user, level=data["level"], message=data["message"],
        )
        request_ = access_requests_for(request.user).get(pk=request_.pk)
        return Response(
            LoanAccessRequestSerializer(request_, context={"request": request}).data, status=status.HTTP_201_CREATED,
        )


class LoanAccessRequestDetailView(AccessErrorMixin, APIView):
    """GET one request; PATCH {level} changes an approved grant's level (officers/admins);
    DELETE cancels a pending request (the requester) or revokes an approved grant
    (officers/admins, optional note in the body).
    """

    permission_classes = [IsStaffMember]

    def get_object(self, request, pk):
        return get_object_or_404(access_requests_for(request.user), pk=pk)

    def serialize(self, request, request_):
        request_ = access_requests_for(request.user).get(pk=request_.pk)
        return Response(LoanAccessRequestSerializer(request_, context={"request": request}).data)

    def get(self, request, pk):
        return self.serialize(request, self.get_object(request, pk))

    def patch(self, request, pk):
        request_ = self.get_object(request, pk)
        if not LoanAccessService.can_decide(request.user, request_.loan):
            raise PermissionDenied("Only the loan's officers or an admin can change the access level.")
        serializer = LoanAccessLevelSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        LoanAccessService.set_level(request_, request.user, serializer.validated_data["level"])
        return self.serialize(request, request_)

    def delete(self, request, pk):
        request_ = self.get_object(request, pk)
        if request_.status == LoanAccessRequest.Status.PENDING:
            if request_.requester_id != request.user.pk:
                raise PermissionDenied("Only the requester can cancel a pending request.")
            LoanAccessService.cancel(request_)
            return Response(status=status.HTTP_204_NO_CONTENT)
        if not LoanAccessService.can_decide(request.user, request_.loan):
            raise PermissionDenied("Only the loan's officers or an admin can revoke access.")
        LoanAccessService.revoke(request_, request.user, note=str(request.data.get("note", "") or ""))
        return self.serialize(request, request_)


class LoanAccessRequestDecideView(AccessErrorMixin, APIView):
    """POST (the loan's officers or an admin) approve or deny a pending request.

    Body: decision (approve/deny), level (approve only; defaults to what was asked), note.
    400 once decided.
    """

    permission_classes = [IsStaffMember]

    def post(self, request, pk):
        request_ = get_object_or_404(access_requests_for(request.user), pk=pk)
        if not LoanAccessService.can_decide(request.user, request_.loan):
            raise PermissionDenied("Only the loan's officers or an admin can decide this request.")
        serializer = LoanAccessDecisionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        LoanAccessService.decide(
            request_, request.user, approve=data["decision"] == "approve", level=data.get("level"),
            note=data["note"],
        )
        request_ = access_requests_for(request.user).get(pk=request_.pk)
        return Response(LoanAccessRequestSerializer(request_, context={"request": request}).data)
