import logging

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.views import IsAppAdmin
from ghl.models import GHLOpportunity

from .models import Loan, SyncIssue
from .serializers import SyncIssueSerializer
from .services import LoanService

logger = logging.getLogger(__name__)


class SyncIssueListView(ListAPIView):
    """GET sync problems (a GHL opportunity that couldn't become a loan, a broker email that
    couldn't be linked), newest first: the Sync issues tab. Admins only, since an issue can
    exist before any loan does.

    Query params (optional): status = open (default), resolved or all; q, matched against the
    message and opportunity id.
    """

    permission_classes = [IsAppAdmin]
    serializer_class = SyncIssueSerializer

    def get_queryset(self):
        qs = SyncIssue.objects.select_related("loan__borrower__broker")
        status = self.request.query_params.get("status", "open")
        if status == "open":
            qs = qs.filter(resolved_at__isnull=True)
        elif status == "resolved":
            qs = qs.filter(resolved_at__isnull=False)
        q = self.request.query_params.get("q", "").strip()
        if q:
            qs = qs.filter(Q(message__icontains=q) | Q(opportunity_id__icontains=q))
        return qs

    def get_serializer_context(self):
        context = super().get_serializer_context()
        # The serializer is built for the whole list, so look the opportunities up once.
        ids = {issue.opportunity_id for issue in self.get_queryset()}
        context["opportunities"] = {
            o.opportunity_id: o
            for o in GHLOpportunity.objects.filter(opportunity_id__in=ids).only(
                "opportunity_id", "name", "custom_fields",
            )
        }
        return context


class SyncIssueResolveView(APIView):
    """POST marks an open issue resolved by hand (a later sync that no longer hits it does this
    too, and opens it again if the problem comes back)."""

    permission_classes = [IsAppAdmin]

    def post(self, request, pk):
        issue = get_object_or_404(SyncIssue, pk=pk)
        if issue.resolved_at is None:
            issue.resolved_at = timezone.now()
            issue.save(update_fields=["resolved_at", "updated_at"])
        return Response(SyncIssueSerializer(issue).data)


class SyncIssueSwitchBrokerView(APIView):
    """POST, for an open broker mismatch: link the loan's borrower to the broker GHL names instead
    of their current one (creating that broker's login if needed). The old broker loses access
    to all of the borrower's loans."""

    permission_classes = [IsAppAdmin]

    def post(self, request, pk):
        with transaction.atomic():
            issue = get_object_or_404(SyncIssue.objects.select_for_update(), pk=pk)
            if issue.kind != SyncIssue.Kind.BROKER_MISMATCH or issue.resolved_at:
                return Response(
                    {"detail": "Only an open broker mismatch can be switched."}, status=status.HTTP_400_BAD_REQUEST,
                )
            opportunity = GHLOpportunity.objects.filter(opportunity_id=issue.opportunity_id).first()
            loan = Loan.objects.select_related("borrower__broker").filter(opportunity_id=issue.opportunity_id).first()
            if opportunity is None or loan is None:
                return Response(
                    {"detail": "This opportunity has no loan any more."}, status=status.HTTP_400_BAD_REQUEST,
                )
            borrower = loan.borrower
            previous = borrower.broker
            borrower.broker = None
            borrower.save(update_fields=["broker", "updated_at"])
            broker = LoanService.link_broker(opportunity, borrower)
            if broker is None:
                # GHL changed since the issue was found (e.g. the email is now a staff login): keep
                # the old broker and report why.
                conflict = SyncIssue.objects.filter(
                    opportunity_id=issue.opportunity_id, kind=SyncIssue.Kind.BROKER_EMAIL_CONFLICT,
                    resolved_at__isnull=True,
                ).first()
                transaction.set_rollback(True)
                return Response(
                    {"detail": conflict.message if conflict else "GHL no longer names a broker that can be linked."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        logger.info(
            "Borrower %s switched from broker %s to %s by user %s (sync issue %s)",
            borrower.pk, previous.pk if previous else None, broker.pk, request.user.pk, issue.pk,
        )
        issue.refresh_from_db()
        return Response(SyncIssueSerializer(issue).data)
