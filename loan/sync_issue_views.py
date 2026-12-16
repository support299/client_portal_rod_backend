from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.views import IsAppAdmin
from ghl.models import GHLOpportunity

from .models import SyncIssue
from .serializers import SyncIssueSerializer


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
        qs = SyncIssue.objects.select_related("loan")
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
