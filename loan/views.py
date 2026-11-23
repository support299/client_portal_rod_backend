from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from rest_framework import status
from rest_framework.generics import ListAPIView, RetrieveUpdateAPIView
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.views import IsStaffMember
from ghl.models import GHLPipelineStage, GHLUser
from ghl.outbound import update_opportunity_in_ghl
from ghl.services import GHLAPIError
from ghl.views import visible_opportunities

from .models import Loan, LoanOfficer
from .serializers import (
    BorrowerLoanSerializer, BrokerLoanSerializer, LoanDetailSerializer, LoanSerializer, LoanUpdateSerializer,
)
from .services import LoanConversionError, LoanService


def visible_loans(user):
    """Admins see every loan, borrowers their own loans, brokers their clients' loans,
    other staff the loans assigned to them. Draw specialists also see every loan in the
    Post Closing stage (settings.POST_CLOSING_STAGE_ID)."""
    ghl_assignee = GHLUser.objects.filter(
        user_id=OuterRef("opportunity__assigned_to"), account__isnull=False,
    ).values("account")[:1]
    qs = (
        Loan.objects.filter(is_deleted=False)
        .select_related("borrower", "opportunity__contact", "opportunity__stage")
        .prefetch_related("officer_assignments__officer__ghl_user")
        .annotate(ghl_assignee_id=Subquery(ghl_assignee))
    )
    if user.is_app_admin:
        return qs
    if user.role == user.Role.BORROWER:
        return qs.filter(borrower=user)
    if user.role == user.Role.BROKER:
        return qs.filter(borrower__broker=user)
    access = Exists(LoanOfficer.objects.filter(loan=OuterRef("pk"), officer=user, is_deleted=False))
    if user.role == user.Role.DRAW_SPECIALIST:
        access |= Q(opportunity__pipeline_stage_id=settings.POST_CLOSING_STAGE_ID)
    return qs.filter(access)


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
    (open/won/lost/abandoned; comma-separated for several, e.g. open,won), borrower, loan_officer,
    search (loan name / borrower email), page, page_size.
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
        if params.get("loan_officer"):
            qs = qs.filter(officer_assignments__officer=params["loan_officer"], officer_assignments__is_deleted=False)
        search = params.get("search", "").strip()
        if search:
            qs = qs.filter(Q(opportunity__name__icontains=search) | Q(borrower__email__icontains=search))
        return qs.order_by("-created_at", "-id")


class LoanDetailView(RetrieveUpdateAPIView):
    """Get (GET) or edit (PATCH partial, PUT full) one loan.

    Anyone gets a 404 for loans they can't see (see visible_loans). Borrowers are read-only;
    non-admin staff can't change the officers.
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
