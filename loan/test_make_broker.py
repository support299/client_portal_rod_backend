"""A borrower (John) who is named as another borrower's (Sara's) broker, and is made a broker."""

from unittest import mock

from django.conf import settings
from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import User
from chats.services import ChatService, visible_chats
from ghl.models import GHLContact, GHLOpportunity
from loan.models import SyncIssue
from loan.services import LoanService
from loan.views import visible_loans


@mock.patch("loan.services.DocumentService.request_defaults", lambda *args, **kwargs: None)
class MakeBrokerTests(TestCase):
    @mock.patch("loan.services.DocumentService.request_defaults", lambda *args, **kwargs: None)
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        self.john_loan = self.make_loan("john-1", "john@example.com")
        self.other_loan = self.make_loan("other-1", "other@example.com")
        self.sara_loan = self.make_loan("sara-1", "sara@example.com", broker_email="John@example.com")
        self.john = self.john_loan.borrower

    def make_loan(self, opportunity_id, email, broker_email=""):
        contact, _ = GHLContact.objects.get_or_create(
            ghl_id=f"contact-{email}", defaults={"location_id": "loc", "email": email},
        )
        fields = [{"id": settings.GHL_BROKER_EMAIL_FIELD_ID, "fieldValue": broker_email}] if broker_email else []
        opportunity = GHLOpportunity.objects.create(
            opportunity_id=opportunity_id, location_id="loc", contact=contact, name=opportunity_id,
            pipeline_id=settings.LOAN_PIPELINE_ID, custom_fields=fields,
        )
        return LoanService.ensure_loan(opportunity)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def promote(self):
        response = self.client_for(self.admin).post(f"/api/auth/users/{self.john.pk}/make-broker/")
        self.assertEqual(response.status_code, 200)
        self.john.refresh_from_db()

    def test_conflict_is_listed_with_the_user_to_promote(self):
        issues = self.client_for(self.admin).get("/api/loans/sync-issues/").json()
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["promotable_user"]["id"], self.john.pk)

    def test_before_promotion_john_sees_only_his_own_loan(self):
        self.assertEqual(set(visible_loans(self.john)), {self.john_loan})

    def test_only_an_admin_can_promote(self):
        response = self.client_for(self.john).post(f"/api/auth/users/{self.john.pk}/make-broker/")
        self.assertEqual(response.status_code, 403)

    def test_only_a_borrower_can_be_promoted(self):
        response = self.client_for(self.admin).post(f"/api/auth/users/{self.admin.pk}/make-broker/")
        self.assertEqual(response.status_code, 400)

    def test_promotion_links_sara_and_resolves_the_issue(self):
        self.promote()
        self.assertEqual(self.john.role, User.Role.BROKER)
        self.assertEqual(User.objects.get(email="sara@example.com").broker_id, self.john.pk)
        self.assertFalse(SyncIssue.objects.filter(resolved_at__isnull=True).exists())

    def test_john_sees_his_and_saras_loans_and_nobody_elses(self):
        self.promote()
        self.assertEqual(set(visible_loans(self.john)), {self.john_loan, self.sara_loan})
        client = self.client_for(self.john)
        self.assertEqual(client.get(f"/api/loans/{self.john_loan.pk}/").status_code, 200)
        self.assertEqual(client.get(f"/api/loans/{self.sara_loan.pk}/").status_code, 200)
        self.assertEqual(client.get(f"/api/loans/{self.other_loan.pk}/").status_code, 404)

    def test_john_sees_his_and_saras_chats_and_nobody_elses(self):
        self.promote()
        for loan in (self.john_loan, self.sara_loan, self.other_loan):
            ChatService.ensure_loan_chat(loan)
        self.assertEqual(
            {chat.loan_id for chat in visible_chats(self.john)}, {self.john_loan.pk, self.sara_loan.pk},
        )

    def test_john_keeps_his_ghl_contact(self):
        self.promote()
        self.assertEqual(GHLContact.objects.get(email="john@example.com").account_id, self.john.pk)

    def test_his_next_loan_is_created_and_he_is_not_his_own_broker(self):
        self.promote()
        loan = self.make_loan("john-2", "john@example.com", broker_email="john@example.com")
        self.assertIsNotNone(loan)
        self.assertEqual(loan.borrower_id, self.john.pk)
        self.john.refresh_from_db()
        self.assertIsNone(self.john.broker_id)

    def test_broker_can_be_made_a_borrower_again(self):
        self.promote()
        response = self.client_for(self.admin).patch(
            f"/api/auth/users/{self.john.pk}/", {"role": "borrower"}, format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.john.refresh_from_db()
        self.assertEqual(self.john.role, User.Role.BORROWER)
        self.assertIsNone(User.objects.get(email="sara@example.com").broker_id)
        # He keeps his own loan and his GHL contact, and loses Sara's loan.
        self.assertEqual(set(visible_loans(self.john)), {self.john_loan})
        self.assertEqual(GHLContact.objects.get(email="john@example.com").account_id, self.john.pk)
        client = self.client_for(self.john)
        self.assertEqual(client.get(f"/api/loans/{self.sara_loan.pk}/").status_code, 404)

    def test_only_an_admin_can_make_a_broker_a_borrower(self):
        self.promote()
        response = self.client_for(self.john).patch(
            f"/api/auth/users/{self.john.pk}/", {"role": "borrower"}, format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_new_broker_gets_name_and_phone_from_the_opportunity(self):
        contact = GHLContact.objects.create(ghl_id="contact-amy", location_id="loc", email="amy@example.com")
        opportunity = GHLOpportunity.objects.create(
            opportunity_id="amy-1", location_id="loc", contact=contact, name="amy-1",
            pipeline_id=settings.LOAN_PIPELINE_ID,
            custom_fields=[
                {"id": settings.GHL_BROKER_EMAIL_FIELD_ID, "fieldValue": "newbroker@example.com"},
                {"id": settings.GHL_BROKER_NAME_FIELD_ID, "fieldValue": "Test abhijith"},
                {"id": settings.GHL_BROKER_PHONE_FIELD_ID, "fieldValue": "+18018349"},
            ],
        )
        with mock.patch("loan.services.DocumentService.request_defaults"):
            loan = LoanService.ensure_loan(opportunity)
        broker = User.objects.get(email="newbroker@example.com")
        self.assertEqual(broker.role, User.Role.BROKER)
        self.assertEqual((broker.first_name, broker.last_name, broker.phone), ("Test", "abhijith", "+18018349"))
        self.assertEqual(loan.borrower.broker_id, broker.pk)

    def test_named_borrower_is_listed_even_when_the_loans_borrower_is_a_broker(self):
        client_user = User.objects.create_user(email="acrobatic@example.com", role=User.Role.BROKER)
        loan = self.make_loan("acrobatic-1", "acrobatic@example.com", broker_email="john@example.com")
        issues = self.client_for(self.admin).get("/api/loans/sync-issues/").json()
        issue = next(i for i in issues if i["opportunity_id"] == "acrobatic-1")
        self.assertEqual(issue["promotable_user"]["id"], self.john.pk)
        self.assertIn("Make acrobatic@example.com a borrower first", issue["message"])

        # Promoting John alone isn't enough: the issue stays until the loan's borrower is a borrower.
        self.promote()
        client_user.refresh_from_db()
        self.assertIsNone(client_user.broker_id)
        self.assertTrue(SyncIssue.objects.filter(opportunity_id="acrobatic-1", resolved_at__isnull=True).exists())

        client_user.role = User.Role.BORROWER
        client_user.save()
        LoanService.link_brokers()
        client_user.refresh_from_db()
        self.assertEqual(client_user.broker_id, self.john.pk)
        self.assertEqual(loan.borrower_id, client_user.pk)
        self.assertFalse(SyncIssue.objects.filter(opportunity_id="acrobatic-1", resolved_at__isnull=True).exists())

    def test_a_broker_with_own_loans_cannot_be_made_staff(self):
        self.promote()
        response = self.client_for(self.admin).patch(
            f"/api/auth/users/{self.john.pk}/", {"role": "loan_officer"}, format="json",
        )
        self.assertEqual(response.status_code, 400)
