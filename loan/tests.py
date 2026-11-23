from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from ghl.models import GHLContact, GHLOpportunity, GHLPipelineStage, GHLUser
from ghl.services import AccountLinkService

from chats.services import ChatService, visible_chats
from notifications.models import Notification
from notifications.services import loan_officer_ids

from .models import (
    DrawRequest, DrawRequestStatusChange, Loan, LoanAccessRequest, LoanDocument, LoanNote, LoanNumberCounter,
)
from .serializers import LoanSerializer
from .services import LoanService
from .views import visible_loans


@override_settings(LOAN_PIPELINE_ID="p1")
class GHLAssigneeTests(TestCase):
    def setUp(self):
        self.ghl_officer = User.objects.create_user(email="ghl@example.com", role=User.Role.LOAN_OFFICER)
        self.other = User.objects.create_user(email="other@example.com", role=User.Role.PROCESSOR)
        GHLUser.objects.create(user_id="u1", email="ghl@example.com", account=self.ghl_officer)
        contact = GHLContact.objects.create(ghl_id="c1", location_id="loc1", email="jane@example.com")
        self.opportunity = GHLOpportunity.objects.create(
            opportunity_id="opp1", location_id="loc1", contact=contact, pipeline_id="p1", assigned_to="u1",
        )
        self.loan, _ = LoanService.create_from_opportunity(self.opportunity)

    def officers(self):
        return LoanSerializer(visible_loans(self.ghl_officer).get(pk=self.loan.pk)).data["loan_officers"]

    def test_ghl_assignee_is_added_listed_first_and_flagged(self):
        LoanService.set_officers(self.loan, [self.other, self.ghl_officer])
        officers = self.officers()
        self.assertEqual([o["email"] for o in officers], ["ghl@example.com", "other@example.com"])
        self.assertEqual([o["is_ghl_assignee"] for o in officers], [True, False])

    def test_set_officers_keeps_ghl_assignee(self):
        LoanService.set_officers(self.loan, [self.other])
        self.assertEqual({o["email"] for o in self.officers()}, {"ghl@example.com", "other@example.com"})

    def test_reassignment_in_ghl_adds_new_assignee(self):
        GHLUser.objects.create(user_id="u2", email="other@example.com", account=self.other)
        GHLOpportunity.objects.filter(pk=self.opportunity.pk).update(assigned_to="u2")
        self.assertEqual(LoanService.add_ghl_assignees(), 1)
        self.assertEqual(LoanService.add_ghl_assignees(), 0)
        officers = LoanSerializer(visible_loans(self.other).get(pk=self.loan.pk)).data["loan_officers"]
        # The previous assignee stays on; the new one is first.
        self.assertEqual([o["email"] for o in officers], ["other@example.com", "ghl@example.com"])

    def patch_loan(self, user, payload):
        self.client.force_login(user)
        with mock.patch("loan.views.update_opportunity_in_ghl") as push:
            resp = self.client.patch(f"/api/loans/{self.loan.pk}/", payload, content_type="application/json")
        return resp, push

    def test_admin_makes_a_team_member_main_and_it_is_pushed_to_ghl(self):
        GHLUser.objects.create(user_id="u2", email="other@example.com", account=self.other)
        admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        resp, push = self.patch_loan(admin, {"loan_officers": [self.ghl_officer.pk], "main_officer": self.other.pk})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(push.call_args.kwargs["assigned_to"], "u2")
        officers = resp.json()["loan_officers"]
        self.assertEqual([(o["email"], o["is_ghl_assignee"]) for o in officers],
                         [("other@example.com", True), ("ghl@example.com", False)])

    def test_main_officer_needs_a_ghl_user(self):
        admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        resp, push = self.patch_loan(admin, {"main_officer": self.other.pk})
        self.assertEqual(resp.status_code, 400)
        push.assert_not_called()

    def test_sync_creates_logins_for_assignees_without_one(self):
        GHLUser.objects.create(user_id="u4", email="sam@example.com", first_name="Sam")
        GHLUser.objects.create(user_id="u5", email="jane@example.com")  # the borrower's email
        GHLUser.objects.create(user_id="u6", email="idle@example.com")  # assigned to nothing
        GHLOpportunity.objects.filter(pk=self.opportunity.pk).update(assigned_to="u4")
        GHLOpportunity.objects.create(opportunity_id="opp2", location_id="loc1", pipeline_id="p1", assigned_to="u5")
        created = AccountLinkService.create_assignee_accounts()
        self.assertEqual([u.email for u in created], ["sam@example.com"])
        self.assertTrue(self.loan.officer_assignments.filter(officer=created[0], is_deleted=False).exists())

    def test_linking_a_login_adds_them_to_their_ghl_loans(self):
        GHLUser.objects.create(user_id="u3", email="new@example.com")
        GHLOpportunity.objects.filter(pk=self.opportunity.pk).update(assigned_to="u3")
        new = User.objects.create_user(email="new@example.com", role=User.Role.CLOSER)
        self.assertTrue(self.loan.officer_assignments.filter(officer=new, is_deleted=False).exists())


@override_settings(LOAN_PIPELINE_ID="p1")
@mock.patch("ghl.services.CustomFieldService.names", return_value={"cf1": "Property type"})
class LoanPageTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        self.borrower_contact = GHLContact.objects.create(
            ghl_id="c1", location_id="loc1", email="jane@example.com", company_name="Jane LLC",
            custom_fields=[{"id": "cf1", "value": "SFH"}],
        )
        opportunity = GHLOpportunity.objects.create(
            opportunity_id="opp1", location_id="loc1", contact=self.borrower_contact, pipeline_id="p1",
        )
        self.loan, _ = LoanService.create_from_opportunity(opportunity)
        self.url = reverse("loan:loan_page", args=[self.loan.pk])
        self.client = APIClient()

    def add_records(self, count):
        start = self.loan.draws.count()
        for i in range(start, start + count):
            draw = DrawRequest.objects.create(loan=self.loan, number=i + 1, amount_requested=100, submitted_by=self.admin)
            DrawRequestStatusChange.objects.create(draw=draw, to_status="submitted", changed_by=self.admin)
            LoanDocument.objects.create(
                loan=self.loan, draw=draw, origin="app", ghl_media_id=f"m{i}", location_id="loc1",
                url="https://example.com/f", name=f"f{i}.pdf", uploaded_by=self.admin, uploaded_at=timezone.now(),
            )
            LoanNote.objects.create(loan=self.loan, body=f"note {i}", author=self.admin)

    def get_page(self):
        self.client.force_authenticate(self.admin)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_returns_every_section_with_named_contact_fields(self, _names):
        self.add_records(1)
        data = self.get_page()
        self.assertEqual(
            set(data),
            {"loan", "stages", "draws", "draw_summary", "document_requests", "documents", "document_types", "notes"},
        )
        contact = data["loan"]["contact_details"]
        self.assertEqual(contact["company_name"], "Jane LLC")
        self.assertEqual(contact["custom_fields"], [{"id": "cf1", "value": "SFH", "label": "Property type"}])
        self.assertEqual((len(data["draws"]), len(data["documents"]), len(data["notes"])), (1, 1, 1))

    def test_query_count_does_not_grow_with_records(self, _names):
        self.add_records(1)
        self.client.force_authenticate(self.admin)
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.url)
        self.add_records(4)
        with CaptureQueriesContext(connection) as many:
            self.client.get(self.url)
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))

    def test_borrowers_are_refused(self, _names):
        self.client.force_authenticate(self.loan.borrower)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_staff_not_on_the_loan_get_403_with_the_loan_to_request(self, _names):
        other = User.objects.create_user(email="other@example.com", role=User.Role.PROCESSOR)
        self.client.force_authenticate(other)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "loan_access_required")
        self.assertEqual(response.data["loan"]["id"], self.loan.pk)
        self.assertIsNone(response.data["pending_request"])

    def test_missing_loan_is_404_for_staff(self, _names):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(reverse("loan:loan_page", args=[self.loan.pk + 99])).status_code, 404)


@override_settings(LOAN_PIPELINE_ID="p1", POST_CLOSING_STAGE_ID="post-closing")
class DrawSpecialistAccessTests(TestCase):
    def setUp(self):
        self.draw = User.objects.create_user(email="draw@example.com", role=User.Role.DRAW_SPECIALIST)
        self.processor = User.objects.create_user(email="proc@example.com", role=User.Role.PROCESSOR)
        contact = GHLContact.objects.create(ghl_id="c1", location_id="loc1", email="jane@example.com")
        self.opportunity = GHLOpportunity.objects.create(
            opportunity_id="opp1", location_id="loc1", contact=contact, pipeline_id="p1",
            pipeline_stage_id="post-closing",
        )
        self.loan, _ = LoanService.create_from_opportunity(self.opportunity)

    def set_stage(self, stage_id):
        GHLOpportunity.objects.filter(pk=self.opportunity.pk).update(pipeline_stage_id=stage_id)

    def can_see(self, user):
        return visible_loans(user).filter(pk=self.loan.pk).exists()

    def test_draw_specialist_sees_post_closing_loans_without_being_assigned(self):
        self.assertTrue(self.can_see(self.draw))

    def test_draw_specialist_loses_access_when_loan_leaves_post_closing(self):
        self.set_stage("funded")
        self.assertFalse(self.can_see(self.draw))

    def test_draw_specialist_keeps_a_loan_they_are_assigned_to_in_any_stage(self):
        self.set_stage("funded")
        LoanService.set_officers(self.loan, [self.draw])
        self.assertTrue(self.can_see(self.draw))

    def test_other_staff_do_not_get_post_closing_access(self):
        self.assertFalse(self.can_see(self.processor))

    def test_loan_is_listed_once_when_assigned_and_in_post_closing(self):
        LoanService.set_officers(self.loan, [self.draw])
        self.assertEqual(visible_loans(self.draw).filter(pk=self.loan.pk).count(), 1)

    def test_draw_specialist_can_open_the_loan_through_the_api(self):
        client = APIClient()
        client.force_authenticate(self.draw)
        self.assertEqual(client.get(f"/api/loans/{self.loan.pk}/").status_code, 200)
        self.set_stage("funded")
        # Staff who can't see a loan that exists get told to ask for access instead of a 404
        self.assertEqual(client.get(f"/api/loans/{self.loan.pk}/").status_code, 403)


@override_settings(LOAN_PIPELINE_ID="p1", POST_CLOSING_STAGE_ID="post-closing")
class LoanAccessRequestTests(TestCase):
    """Staff ask for access to a loan they aren't on; its officers or an admin grant it."""

    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        self.officer = User.objects.create_user(email="officer@example.com", role=User.Role.LOAN_OFFICER)
        self.processor = User.objects.create_user(
            email="proc@example.com", role=User.Role.PROCESSOR, first_name="Pat", last_name="Processor",
        )
        self.stranger = User.objects.create_user(email="other@example.com", role=User.Role.CLOSER)
        contact = GHLContact.objects.create(ghl_id="c1", location_id="loc1", email="jane@example.com")
        # In Post Closing (by stage name), so that draws can be requested
        stage = GHLPipelineStage.objects.create(
            stage_id="post-closing", pipeline_id="p1", location_id="loc1", name="Post Closing",
        )
        opportunity = GHLOpportunity.objects.create(
            opportunity_id="opp1", location_id="loc1", contact=contact, pipeline_id="p1", name="123 Main St",
            pipeline_stage_id=stage.stage_id, stage=stage, monetary_value=100000,
        )
        self.loan, _ = LoanService.create_from_opportunity(opportunity)
        self.loan.holdback_amount = 1000
        self.loan.save(update_fields=["holdback_amount"])
        LoanService.set_officers(self.loan, [self.officer])
        Notification.objects.all().delete()
        self.client = APIClient()

    # Helpers

    def as_(self, user):
        self.client.force_authenticate(user)
        return self.client

    def request_access(self, user=None, level="read", **extra):
        return self.as_(user or self.processor).post(
            reverse("loan:access_request_list"), {"loan": self.loan.pk, "level": level, **extra}, format="json",
        )

    def decide(self, request_id, user=None, decision="approve", **extra):
        return self.as_(user or self.officer).post(
            reverse("loan:access_request_decide", args=[request_id]), {"decision": decision, **extra}, format="json",
        )

    def grant(self, level="read", requester=None):
        """A request by `requester` (the processor) approved by the officer at `level`."""
        request_id = self.request_access(requester, level=level).data["id"]
        self.decide(request_id, level=level)
        return LoanAccessRequest.objects.get(pk=request_id)

    def can_see(self, user):
        return visible_loans(user).filter(pk=self.loan.pk).exists()

    def kinds_for(self, user):
        return list(Notification.objects.filter(recipient=user).values_list("kind", flat=True))

    # Asking

    def test_staff_not_on_the_loan_get_403_with_the_loan_and_their_pending_request(self):
        response = self.as_(self.processor).get(reverse("loan:loan_detail", args=[self.loan.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "loan_access_required")
        self.assertEqual(response.data["loan"], {
            "id": self.loan.pk, "loan_number": self.loan.loan_number, "name": "123 Main St",
        })
        self.assertIsNone(response.data["pending_request"])

        request_id = self.request_access().data["id"]
        response = self.as_(self.processor).get(reverse("loan:loan_page", args=[self.loan.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["pending_request"], request_id)

    def test_portal_users_and_missing_loans_still_get_404(self):
        other_borrower = User.objects.create_user(email="b2@example.com", role=User.Role.BORROWER)
        self.assertEqual(self.as_(other_borrower).get(f"/api/loans/{self.loan.pk}/").status_code, 404)
        self.assertEqual(self.as_(self.processor).get(f"/api/loans/{self.loan.pk + 99}/").status_code, 404)

    def test_request_is_pending_and_notifies_the_officers_and_admins(self):
        response = self.request_access(message="Covering for Sam")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["status"], "pending")
        self.assertEqual(response.data["requested_level"], "read")
        self.assertTrue(response.data["is_mine"])
        self.assertFalse(response.data["can_decide"])
        self.assertEqual(self.kinds_for(self.officer), ["access_requested"])
        self.assertEqual(self.kinds_for(self.admin), ["access_requested"])
        self.assertEqual(self.kinds_for(self.processor), [])
        self.assertEqual(Notification.objects.get(recipient=self.officer).body, "Covering for Sam")

    def test_duplicate_and_needless_requests_are_refused(self):
        self.request_access()
        self.assertEqual(self.request_access().status_code, 400)
        self.assertIn("pending", self.request_access().data["error"])
        self.assertEqual(self.request_access(user=self.officer).status_code, 400)
        self.assertEqual(self.request_access(user=self.admin).status_code, 400)

    def test_borrowers_cannot_use_the_access_endpoints(self):
        self.assertEqual(self.request_access(user=self.loan.borrower).status_code, 403)
        self.assertEqual(self.as_(self.loan.borrower).get(reverse("loan:loan_search")).status_code, 403)

    # Deciding

    def test_officer_approval_makes_the_loan_and_its_chat_visible(self):
        request_id = self.request_access().data["id"]
        response = self.decide(request_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.data["status"], response.data["level"]), ("approved", "read"))
        self.assertTrue(self.can_see(self.processor))
        self.assertEqual(self.as_(self.processor).get(f"/api/loans/{self.loan.pk}/").status_code, 200)

        ChatService.ensure_loan_chats(self.processor)
        chat = self.loan.chat
        self.assertTrue(visible_chats(self.processor).filter(pk=chat.pk).exists())
        self.assertIn(self.processor.pk, ChatService.participant_ids(chat))
        # Observers aren't part of the team: no team notifications, and the Tasks page stays theirs
        self.assertNotIn(self.processor.pk, loan_officer_ids(self.loan))
        self.assertEqual(self.kinds_for(self.processor), ["access_granted"])

    def test_admin_can_decide_and_override_the_level(self):
        request_id = self.request_access(level="write").data["id"]
        response = self.decide(request_id, user=self.admin, level="read", note="Read for now")
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.data["requested_level"], response.data["level"]), ("write", "read"))
        self.assertEqual(response.data["decision_note"], "Read for now")

    def test_denial_notifies_and_lets_them_ask_again(self):
        request_id = self.request_access().data["id"]
        response = self.decide(request_id, decision="deny", note="Not yet")
        self.assertEqual(response.data["status"], "denied")
        self.assertFalse(self.can_see(self.processor))
        self.assertEqual(self.kinds_for(self.processor), ["access_denied"])
        self.assertEqual(self.request_access().status_code, 201)

    def test_only_the_loans_officers_or_admins_decide_and_only_once(self):
        request_id = self.request_access().data["id"]
        self.assertEqual(self.decide(request_id, user=self.stranger).status_code, 404)
        self.assertEqual(self.decide(request_id, user=self.processor).status_code, 403)
        self.assertEqual(self.decide(request_id).status_code, 200)
        self.assertEqual(self.decide(request_id).status_code, 400)

    # What a grant allows

    def write_attempts(self, user, document_request=True):
        """Responses to one attempt at each kind of change on the loan (document_request=False skips
        the one that would post to the loan chat and GHL)."""
        chat = ChatService.ensure_loan_chat(self.loan)
        client = self.as_(user)
        attempts = {
            "loan": client.patch(f"/api/loans/{self.loan.pk}/", {"holdback_amount": "500"}, format="json"),
            "note": client.post(reverse("loan:loan_note_list", args=[self.loan.pk]), {"body": "hi"}, format="json"),
            "draw": client.post(reverse("loan:draw_list", args=[self.loan.pk]), {"amount_requested": "100"}, format="json"),
            "message": client.post(reverse("chats:chat_messages", args=[chat.pk]), {"body": "hello"}, format="json"),
            "task": client.post(
                reverse("loan:staff_task_create"),
                {"title": "Call", "assigned_to_id": user.pk, "loan": self.loan.pk}, format="json",
            ),
        }
        if document_request:
            attempts["request"] = client.post(
                reverse("loan:document_request_list", args=[self.loan.pk]), {"name": "Bank statement"}, format="json",
            )
        return attempts

    def test_read_level_grantee_can_look_but_not_touch(self):
        self.grant("read")
        page = self.as_(self.processor).get(reverse("loan:loan_page", args=[self.loan.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.data["loan"]["read_only"])
        chat = self.as_(self.processor).get(reverse("chats:loan_chat", args=[self.loan.pk]))
        self.assertTrue(chat.data["read_only"])
        for name, response in self.write_attempts(self.processor).items():
            self.assertEqual(response.status_code, 403, f"{name}: {response.data}")

    def test_write_level_grantee_works_the_loan_like_an_officer(self):
        self.grant("write")
        page = self.as_(self.processor).get(reverse("loan:loan_page", args=[self.loan.pk]))
        self.assertFalse(page.data["loan"]["read_only"])
        for name, response in self.write_attempts(self.processor, document_request=False).items():
            self.assertIn(response.status_code, (200, 201), f"{name}: {response.data}")

    def test_level_can_be_changed_later_by_the_team(self):
        grant = self.grant("read")
        url = reverse("loan:access_request_detail", args=[grant.pk])
        self.assertEqual(self.as_(self.processor).patch(url, {"level": "write"}, format="json").status_code, 403)
        response = self.as_(self.officer).patch(url, {"level": "write"}, format="json")
        self.assertEqual((response.status_code, response.data["level"]), (200, "write"))
        self.assertFalse(self.as_(self.processor).get(f"/api/loans/{self.loan.pk}/").data["read_only"])

    def test_read_grantee_can_ask_for_write_and_approval_supersedes_the_old_grant(self):
        old = self.grant("read")
        self.assertEqual(self.request_access(level="read").status_code, 400)
        upgrade = self.request_access(level="write")
        self.assertEqual(upgrade.status_code, 201)
        self.decide(upgrade.data["id"])
        old.refresh_from_db()
        self.assertEqual(old.status, "revoked")
        self.assertEqual(LoanAccessRequest.grants_for(self.processor).get().level, "write")

    # Taking it back

    def test_requester_cancels_a_pending_request_but_not_a_grant(self):
        request_id = self.request_access().data["id"]
        url = reverse("loan:access_request_detail", args=[request_id])
        self.assertEqual(self.as_(self.stranger).delete(url).status_code, 404)
        self.assertEqual(self.as_(self.officer).delete(url).status_code, 403)
        self.assertEqual(self.as_(self.processor).delete(url).status_code, 204)
        self.assertEqual(self.request_access().status_code, 201)

        grant = self.grant("read", requester=self.stranger)
        response = self.as_(self.stranger).delete(reverse("loan:access_request_detail", args=[grant.pk]))
        self.assertEqual(response.status_code, 403)

    def test_officer_or_admin_revokes_a_grant(self):
        grant = self.grant("read")
        url = reverse("loan:access_request_detail", args=[grant.pk])
        response = self.as_(self.admin).delete(url, {"note": "Done covering"}, format="json")
        self.assertEqual((response.status_code, response.data["status"]), (200, "revoked"))
        self.assertFalse(self.can_see(self.processor))
        self.assertEqual(sorted(self.kinds_for(self.processor)), ["access_granted", "access_revoked"])
        self.assertEqual(self.as_(self.admin).delete(url).status_code, 400)

    # Finding loans and seeing requests

    def test_search_lists_every_loan_with_your_access_and_pending_request(self):
        request_id = self.request_access().data["id"]
        rows = self.as_(self.processor).get(reverse("loan:loan_search"), {"search": "main"}).data["results"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["loan_number"], row["has_access"], row["access_level"]), (self.loan.loan_number, False, None))
        self.assertEqual(row["pending_request"], request_id)
        self.assertEqual(row["officer_names"], ["officer@example.com"])

        rows = self.as_(self.officer).get(reverse("loan:loan_search"), {"search": self.loan.loan_number}).data["results"]
        self.assertEqual((rows[0]["has_access"], rows[0]["access_level"]), (True, "officer"))
        self.decide(request_id)
        rows = self.as_(self.processor).get(reverse("loan:loan_search")).data["results"]
        self.assertEqual((rows[0]["has_access"], rows[0]["access_level"], rows[0]["pending_request"]), (True, "read", None))

    def test_list_scopes(self):
        request_id = self.request_access().data["id"]
        url = reverse("loan:access_request_list")
        ids = lambda user, **params: [r["id"] for r in self.as_(user).get(url, params).data]
        self.assertEqual(ids(self.processor), [request_id])
        self.assertEqual(ids(self.officer), [request_id])
        self.assertEqual(ids(self.stranger), [])
        self.assertEqual(ids(self.admin), [request_id])
        self.assertEqual(ids(self.admin, mine="true"), [])
        self.assertEqual(ids(self.admin, status="approved"), [])
        self.assertTrue(self.as_(self.officer).get(url).data[0]["can_decide"])

    def test_pending_requests_show_up_as_tasks_for_deciders(self):
        request_id = self.request_access(message="Covering").data["id"]
        tasks_url = reverse("loan:task_list")
        open_for = lambda user, **params: [
            t for t in self.as_(user).get(tasks_url, params).data["open"] if t["type"] == "access_request"
        ]
        officer_task = open_for(self.officer)
        self.assertEqual(len(officer_task), 1)
        self.assertEqual(officer_task[0]["access_request"], request_id)
        self.assertEqual(officer_task[0]["requested_level"], "read")
        self.assertEqual(officer_task[0]["loan"]["loan_number"], self.loan.loan_number)
        self.assertEqual(len(open_for(self.admin)), 1)
        self.assertEqual(open_for(self.stranger), [])
        self.assertEqual(open_for(self.processor), [])

        self.decide(request_id)
        done = [t for t in self.as_(self.officer).get(tasks_url).data["done"] if t["type"] == "access_request"]
        self.assertEqual((done[0]["outcome"], done[0]["by"]), ("approved", "officer@example.com"))
        self.assertEqual(open_for(self.officer), [])


@override_settings(LOAN_PIPELINE_ID="p1")
class LoanNumberTests(TestCase):
    def make_loan(self, n):
        contact = GHLContact.objects.create(ghl_id=f"c{n}", location_id="loc1", email=f"b{n}@example.com")
        opportunity = GHLOpportunity.objects.create(
            opportunity_id=f"opp{n}", location_id="loc1", contact=contact, pipeline_id="p1",
        )
        return LoanService.create_from_opportunity(opportunity)[0]

    def test_new_loans_are_numbered_in_sequence_for_the_year(self):
        year = timezone.now().year
        first, second = self.make_loan(1), self.make_loan(2)
        self.assertEqual(first.loan_number, f"LN-{year}-0001")
        self.assertEqual(second.loan_number, f"LN-{year}-0002")
        self.assertEqual(LoanSerializer(first).data["loan_number"], first.loan_number)

    def test_backfill_numbers_older_loans_in_creation_order_and_search_finds_them(self):
        from django.core.management import call_command

        loans = [self.make_loan(1), self.make_loan(2)]
        # As it was before numbering existed: no numbers, no counters
        Loan.objects.update(loan_number=None)
        LoanNumberCounter.objects.all().delete()
        call_command("backfill_loan_numbers", verbosity=0)
        year = timezone.now().year
        self.assertEqual(
            [l.loan_number for l in Loan.objects.order_by("created_at", "id")], [f"LN-{year}-0001", f"LN-{year}-0002"],
        )
        third = self.make_loan(3)
        self.assertEqual(third.loan_number, f"LN-{year}-0003")

        admin = User.objects.create_user(email="admin@example.com", role=User.Role.ADMIN)
        client = APIClient()
        client.force_authenticate(admin)
        results = client.get("/api/loans/", {"search": f"LN-{year}-0002"}).data["results"]
        self.assertEqual([r["id"] for r in results], [loans[1].pk])
