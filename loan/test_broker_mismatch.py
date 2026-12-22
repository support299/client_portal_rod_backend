"""A borrower (Sara) linked to one broker (Abe) whose GHL opportunity now names another (Ted)."""

from unittest import mock

from django.conf import settings
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User
from ghl.models import GHLContact, GHLOpportunity
from loan.models import SyncIssue
from loan.services import LoanService


def set_broker_email(opportunity, email):
    opportunity.custom_fields = [{"id": settings.GHL_BROKER_EMAIL_FIELD_ID, "fieldValue": email}]
    opportunity.save(update_fields=["custom_fields"])


@mock.patch("loan.services.DocumentService.request_defaults", lambda *args, **kwargs: None)
class BrokerMismatchTests(TestCase):
    @mock.patch("loan.services.DocumentService.request_defaults", lambda *args, **kwargs: None)
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        contact = GHLContact.objects.create(ghl_id="contact-sara", location_id="loc", email="sara@example.com")
        self.opportunity = GHLOpportunity.objects.create(
            opportunity_id="sara-1", location_id="loc", contact=contact, name="sara-1",
            pipeline_id=settings.LOAN_PIPELINE_ID,
            custom_fields=[{"id": settings.GHL_BROKER_EMAIL_FIELD_ID, "fieldValue": "abe@example.com"}],
        )
        self.loan = LoanService.ensure_loan(self.opportunity)
        self.sara = self.loan.borrower
        self.abe = User.objects.get(email="abe@example.com")

    def admin_client(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        return client

    def open_mismatches(self):
        return SyncIssue.objects.filter(kind=SyncIssue.Kind.BROKER_MISMATCH, resolved_at__isnull=True)

    def change_broker_in_ghl(self, email="ted@example.com"):
        set_broker_email(self.opportunity, email)
        LoanService.ensure_loan(self.opportunity)  # what the webhook does

    def test_no_issue_while_ghl_and_the_link_agree(self):
        self.assertEqual(self.sara.broker_id, self.abe.pk)
        self.assertFalse(self.open_mismatches().exists())

    def test_a_different_broker_in_ghl_is_flagged_and_the_old_one_kept(self):
        self.change_broker_in_ghl()
        self.sara.refresh_from_db()
        self.assertEqual(self.sara.broker_id, self.abe.pk)
        issue = self.open_mismatches().get()
        self.assertEqual(issue.loan_id, self.loan.pk)
        self.assertIn("ted@example.com", issue.message)
        self.assertIn("abe@example.com", issue.message)
        self.assertFalse(User.objects.filter(email="ted@example.com").exists())

    def test_link_brokers_flags_it_too(self):
        set_broker_email(self.opportunity, "ted@example.com")
        self.assertEqual(LoanService.link_brokers(), 0)
        self.assertTrue(self.open_mismatches().exists())

    def test_the_issue_closes_when_ghl_names_the_linked_broker_again(self):
        self.change_broker_in_ghl()
        self.change_broker_in_ghl("ABE@example.com")
        self.assertFalse(self.open_mismatches().exists())

    def test_the_issue_closes_when_ghl_clears_the_broker(self):
        self.change_broker_in_ghl()
        self.change_broker_in_ghl("")
        self.assertFalse(self.open_mismatches().exists())

    def test_the_issue_is_listed_with_the_switch(self):
        self.change_broker_in_ghl()
        issues = self.admin_client().get("/api/loans/sync-issues/").json()
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["kind"], "broker_mismatch")
        self.assertEqual(issues[0]["broker_switch"]["current_broker"], "abe@example.com")
        self.assertEqual(issues[0]["broker_switch"]["new_broker_email"], "ted@example.com")

    def test_switch_links_the_new_broker_and_resolves_the_issue(self):
        self.change_broker_in_ghl()
        issue = self.open_mismatches().get()
        response = self.admin_client().post(f"/api/loans/sync-issues/{issue.pk}/switch-broker/")
        self.assertEqual(response.status_code, 200)
        ted = User.objects.get(email="ted@example.com")
        self.assertEqual(ted.role, User.Role.BROKER)
        self.sara.refresh_from_db()
        self.assertEqual(self.sara.broker_id, ted.pk)
        self.assertFalse(self.open_mismatches().exists())

    def test_switch_is_refused_and_the_old_broker_kept_when_the_email_is_a_staff_login(self):
        self.change_broker_in_ghl()
        issue = self.open_mismatches().get()
        User.objects.create_user(email="ted@example.com", role=User.Role.LOAN_OFFICER)
        response = self.admin_client().post(f"/api/loans/sync-issues/{issue.pk}/switch-broker/")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Loan Officer", response.json()["detail"])
        self.sara.refresh_from_db()
        self.assertEqual(self.sara.broker_id, self.abe.pk)
        self.assertTrue(self.open_mismatches().exists())

    def test_only_an_open_mismatch_can_be_switched(self):
        self.change_broker_in_ghl()
        issue = self.open_mismatches().get()
        self.admin_client().post(f"/api/loans/sync-issues/{issue.pk}/resolve/")
        response = self.admin_client().post(f"/api/loans/sync-issues/{issue.pk}/switch-broker/")
        self.assertEqual(response.status_code, 400)

    def test_only_an_admin_can_switch(self):
        self.change_broker_in_ghl()
        issue = self.open_mismatches().get()
        client = APIClient()
        client.force_authenticate(self.sara)
        self.assertEqual(client.post(f"/api/loans/sync-issues/{issue.pk}/switch-broker/").status_code, 403)
