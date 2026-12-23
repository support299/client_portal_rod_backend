import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import BooleanField, Exists, ExpressionWrapper, F, OuterRef, Q, Subquery, Value
from django.http import Http404
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.generics import ListAPIView, RetrieveUpdateAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import SAFE_METHODS, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import PasswordLink
from accounts.services import PasswordLinkSendError, send_password_link
from accounts.views import IsStaffMember
from ghl.models import GHLPipelineStage, GHLUser
from ghl.outbound import update_opportunity_in_ghl
from ghl.services import GHLAPIError
from ghl.views import visible_opportunities

from .models import Loan, LoanAccessRequest, LoanOfficer
from .serializers import (
    BorrowerLoanSerializer, BrokerLoanSerializer, LoanDetailSerializer, LoanSerializer, LoanUpdateSerializer,
)
from .services import LoanConversionError, LoanService

logger = logging.getLogger(__name__)


def visible_loans(user):
    """Admins see every loan, borrowers their own loans, brokers their clients' loans,
    other staff the loans assigned to them. Draw specialists also see every loan in the
    Post Closing stage (settings.POST_CLOSING_STAGE_ID). Staff also see loans they were
    granted access to (LoanAccessRequest, approved); whether they may change them is
    loan_write_allowed's call."""
    ghl_assignee = GHLUser.objects.filter(
        user_id=OuterRef("opportunity__assigned_to"), account__isnull=False,
    ).values("account")[:1]
    qs = (
        Loan.objects.filter(is_deleted=False)
        .select_related("borrower", "opportunity__contact", "opportunity__stage")
        # borrower__password_links: for the borrower's password_status, without a query per loan
        .prefetch_related("officer_assignments__officer__ghl_user", "borrower__password_links")
        .annotate(ghl_assignee_id=Subquery(ghl_assignee))
    )
    # can_write: the same answer as loan_write_allowed, computed in the list query itself
    # (correlated subqueries, no extra round trips) so serializers can report read_only per row.
    if user.is_app_admin or user.is_portal_user:
        qs = qs.annotate(can_write=Value(True, output_field=BooleanField()))
    if user.is_app_admin:
        return qs
    if user.role == user.Role.BORROWER:
        return qs.filter(borrower=user)
    if user.role == user.Role.BROKER:
        # Their clients' loans, and their own if they were a borrower before becoming a broker.
        return qs.filter(Q(borrower__broker=user) | Q(borrower=user))
    grants = LoanAccessRequest.grants_for(user).filter(loan=OuterRef("pk"))
    can_write = Exists(LoanOfficer.objects.filter(loan=OuterRef("pk"), officer=user, is_deleted=False))
    if user.role == user.Role.DRAW_SPECIALIST:
        can_write |= Q(opportunity__pipeline_stage_id=settings.POST_CLOSING_STAGE_ID)
    access = can_write | Exists(grants)
    can_write |= Exists(grants.filter(level=LoanAccessRequest.Level.WRITE))
    return qs.filter(access).annotate(can_write=ExpressionWrapper(can_write, output_field=BooleanField()))


def loan_write_allowed(user, loan):
    """Whether the user may change the loan (edit it, upload, note, draw, chat, task).

    Portal users keep their own trims elsewhere; admins, the loan's officers, draw specialists
    on a Post Closing loan and write-level grantees may; read-level grantees may only look.
    A loan from visible_loans carries the answer as `can_write`; others are checked here.
    """
    if user.is_portal_user or user.is_app_admin:
        return True
    if hasattr(loan, "can_write"):
        return bool(loan.can_write)
    if loan.officer_assignments.filter(officer=user, is_deleted=False).exists():
        return True
    if user.role == user.Role.DRAW_SPECIALIST and loan.opportunity.pipeline_stage_id == settings.POST_CLOSING_STAGE_ID:
        return True
    return LoanAccessRequest.grants_for(user).filter(loan=loan, level=LoanAccessRequest.Level.WRITE).exists()


class CanWriteLoan(BasePermission):
    """For views with a `loan` attribute (LoanScopedMixin): reads pass, writes need loan_write_allowed."""

    message = "You have read-only access to this loan."

    def has_permission(self, request, view):
        return request.method in SAFE_METHODS or loan_write_allowed(request.user, view.loan)


class LoanAccessRequired(APIException):
    """403 for staff opening a loan they can see exists but aren't on; the body tells the
    frontend to offer a Request access form."""

    status_code = status.HTTP_403_FORBIDDEN
    default_code = "loan_access_required"

    def __init__(self, payload):
        # Keep the payload as is (ids stay numbers); APIException would turn every value into a string.
        self.detail = payload


def loan_or_access_required(user, pk):
    """The loan if the user can see it. Otherwise 404 for portal users and missing/deleted
    loans, and 403 loan_access_required for staff, with the loan's id, number and name and
    their pending request id (if any) in the body."""
    loan = visible_loans(user).filter(pk=pk).first()
    if loan is not None:
        return loan
    if user.is_portal_user:
        raise Http404
    target = Loan.objects.filter(pk=pk, is_deleted=False).select_related("opportunity").first()
    if target is None:
        raise Http404
    pending = (
        LoanAccessRequest.objects.filter(
            loan=target, requester=user, status=LoanAccessRequest.Status.PENDING, is_deleted=False,
        ).values_list("pk", flat=True).first()
    )
    raise LoanAccessRequired({
        "detail": "You don't have access to this loan.",
        "code": "loan_access_required",
        "loan": {"id": target.pk, "loan_number": target.loan_number, "name": str(target)},
        "pending_request": pending,
    })


def loan_read_serializer(user, detail=False):
    """Portal users get a trimmed loan without internal CRM fields (brokers also see who the
    client is); staff viewing one loan get its full detail."""
    if user.role == user.Role.BROKER:
        return BrokerLoanSerializer
    if user.role == user.Role.BORROWER:
        return BorrowerLoanSerializer
    return LoanDetailSerializer if detail else LoanSerializer


def loan_stages():
    """The loan pipeline's stages in order."""
    stages = GHLPipelineStage.objects.filter(pipeline_id=settings.LOAN_PIPELINE_ID).order_by("position")
    return [{"id": s.stage_id, "name": s.name.strip(), "position": s.position} for s in stages]


class LoanPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class LoanFromOpportunityView(APIView):
    """Convert a GHL opportunity into a Loan, creating the contact's borrower login if needed.

    Allowed for admins, and for the staff user the opportunity is assigned to.
    Body: opportunity_id (the GHL opportunity id).
    """

    permission_classes = [IsStaffMember]

    def post(self, request):
        opportunity_id = request.data.get("opportunity_id")
        if not opportunity_id:
            return Response({"error": "opportunity_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        opportunity = (
            visible_opportunities(request.user).select_related("contact", "stage")
            .filter(opportunity_id=opportunity_id).first()
        )
        if opportunity is None:
            return Response({"error": "opportunity not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            loan, borrower_created = LoanService.create_from_opportunity(opportunity, created_by=request.user)
        except LoanConversionError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            # Two concurrent clicks: the unique opportunity link rejects the second.
            return Response({"error": "A loan has already been created for this opportunity."},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {"borrower_created": borrower_created, "loan": LoanSerializer(loan).data},
            status=status.HTTP_201_CREATED,
        )


class LoanStagesView(APIView):
    """The loan pipeline's stages in order; a loan's `status` is one of these ids."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(loan_stages())


class LoanListView(ListAPIView):
    """List loans: admins see all, borrowers their own, other staff those assigned to them.

    Query params (all optional): status (a stage id from LoanStagesView), opportunity_status
    (open/won/lost/abandoned; comma-separated for several, e.g. open,won), borrower, broker (a user
    id: their clients' loans), loan_officer, search (loan name / borrower email), page, page_size.
    """

    pagination_class = LoanPagination
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        return loan_read_serializer(self.request.user)

    def get_queryset(self):
        params = self.request.query_params
        qs = visible_loans(self.request.user)
        if params.get("status"):
            qs = qs.filter(opportunity__pipeline_stage_id=params["status"])
        # The deal's GHL status; lets the list leave out lost/abandoned deals
        opp_statuses = [s.strip() for s in params.get("opportunity_status", "").split(",") if s.strip()]
        if opp_statuses:
            qs = qs.filter(opportunity__status__in=opp_statuses)
        if params.get("borrower"):
            qs = qs.filter(borrower=params["borrower"])
        if params.get("broker"):
            qs = qs.filter(Q(borrower__broker=params["broker"]) | Q(borrower=params["broker"]))
        if params.get("loan_officer"):
            qs = qs.filter(officer_assignments__officer=params["loan_officer"], officer_assignments__is_deleted=False)
        search = params.get("search", "").strip()
        if search:
            qs = qs.filter(
                Q(opportunity__name__icontains=search) | Q(borrower__email__icontains=search)
                | Q(loan_number__icontains=search)
            )
        # Newest GHL deal first (opportunity creation date); loans without one go last.
        return qs.order_by(F("opportunity__date_added").desc(nulls_last=True), "-created_at", "-id")


class LoanInviteBorrowerView(APIView):
    """POST emails the loan's borrower a link to set their password (staff on the loan, and admins).

    Only for borrowers who haven't set a password yet: 400 otherwise. Sends the same set-password
    email as the login page (see accounts.services.send_password_link), and 429 if one went out
    within PasswordLink.RESEND_COOLDOWN. 502 if the email couldn't be sent.
    """

    permission_classes = [IsStaffMember]

    def post(self, request, pk):
        loan = loan_or_access_required(request.user, pk)
        if not loan_write_allowed(request.user, loan):
            raise PermissionDenied(CanWriteLoan.message)
        borrower = loan.borrower
        if not borrower.is_active:
            return Response({"detail": "This borrower's account is inactive."}, status=status.HTTP_400_BAD_REQUEST)
        if borrower.has_usable_password():
            return Response(
                {"detail": "This borrower has already set a password."}, status=status.HTTP_400_BAD_REQUEST,
            )
        if PasswordLink.recently_sent(borrower):
            return Response(
                {"detail": "A link was just sent. Wait a minute before sending another."},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        try:
            send_password_link(borrower, PasswordLink.Purpose.SET, created_by=request.user)
        except PasswordLinkSendError:
            logger.exception("Could not send set-password link to borrower %s", borrower.pk)
            return Response({"detail": "Could not send the email. Try again."}, status=status.HTTP_502_BAD_GATEWAY)
        logger.info("Set-password link for borrower %s sent by user %s (loan %s)", borrower.pk, request.user.pk, loan.pk)
        return Response({"detail": f"Invitation sent to {borrower.email}."})


class LoanDetailView(RetrieveUpdateAPIView):
    """Get (GET) or edit (PATCH partial, PUT full) one loan.

    Portal users get a 404 for loans they can't see (see visible_loans); staff get a 403 with
    code loan_access_required so they can ask for access. Borrowers and read-level grantees are
    read-only; non-admin staff can't change the officers.
    Editable: loan_officers (the team), main_officer (a team member with a GHL user, who becomes
    the opportunity's assigned user in GHL), and name / loan_amount / expected_close_date.
    main_officer and the last three belong to the GHL opportunity, so they are pushed to GHL
    (502 if GHL rejects the change; nothing is saved then).
    """

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            return [IsAuthenticated()]
        return [IsStaffMember()]

    def get_queryset(self):
        return visible_loans(self.request.user)

    def get_object(self):
        loan = loan_or_access_required(self.request.user, self.kwargs["pk"])
        if self.request.method not in SAFE_METHODS and not loan_write_allowed(self.request.user, loan):
            raise PermissionDenied(CanWriteLoan.message)
        self.check_object_permissions(self.request, loan)
        return loan

    def get_serializer_class(self):
        if self.request.method in ("PUT", "PATCH"):
            return LoanUpdateSerializer
        return loan_read_serializer(self.request.user, detail=True)

    def update(self, request, *args, **kwargs):
        try:
            return super().update(request, *args, **kwargs)
        except GHLAPIError as exc:
            return Response({"error": f"GHL rejected the update: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)

    @transaction.atomic
    def perform_update(self, serializer):
        data = dict(serializer.validated_data)
        shared = {}
        for field, local in (("name", "name"), ("loan_amount", "monetary_value"),
                             ("expected_close_date", "expected_close_date")):
            if field in data:
                shared[local] = data.pop(field)
        officers = data.pop("loan_officers", None)
        main = data.pop("main_officer", None)
        serializer.validated_data.clear()
        serializer.validated_data.update(data)
        serializer.save()
        loan = serializer.instance
        if main is not None and main.ghl_user.user_id != loan.opportunity.assigned_to:
            shared["assigned_to"] = main.ghl_user.user_id
            loan.ghl_assignee_id = main.pk  # set_officers and the response see the new assignee
        if officers is not None:
            LoanService.set_officers(loan, officers, actor=self.request.user)
        elif main is not None:
            LoanService.add_ghl_assignee(loan, actor=self.request.user)
        if shared:
            update_opportunity_in_ghl(serializer.instance.opportunity, triggered_by=self.request.user, **shared)
