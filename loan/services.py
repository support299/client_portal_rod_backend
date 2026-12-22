import logging
import mimetypes
import os

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from chats.models import Message
from chats.services import ChatService
from ghl.models import GHLOpportunity, GHLUser
from ghl.services import GHLAPIError, GHLService, MediaService
from notifications.models import Notification
from notifications.services import NotificationService, loan_officer_ids

from .models import DocumentRequest, DocumentType, Loan, LoanDocument, LoanNumberCounter, LoanOfficer, SyncIssue

logger = logging.getLogger(__name__)


class LoanConversionError(Exception):
    def __init__(self, message, kind=""):
        super().__init__(message)
        self.kind = kind  # a SyncIssue.Kind, when the failure is worth tracking


class LoanService:
    CONVERSION_KINDS = [SyncIssue.Kind.NO_CONTACT, SyncIssue.Kind.NO_CONTACT_EMAIL,
                        SyncIssue.Kind.CONTACT_EMAIL_CONFLICT]

    @staticmethod
    def record_issue(kind, opportunity, message, loan=None):
        """Open a SyncIssue for the opportunity, or refresh the one already open."""
        SyncIssue.objects.update_or_create(
            opportunity_id=opportunity.opportunity_id, kind=kind, resolved_at__isnull=True,
            defaults={"message": message, "loan": loan},
        )

    @staticmethod
    def resolve_issues(opportunity, kinds):
        SyncIssue.objects.filter(
            opportunity_id=opportunity.opportunity_id, kind__in=kinds, resolved_at__isnull=True,
        ).update(resolved_at=timezone.now())

    @staticmethod
    def get_or_create_borrower(contact):
        """Return (user, created) for the contact's borrower login, matched by email."""
        User = get_user_model()
        email = (contact.email or "").strip()
        if not email:
            raise LoanConversionError(
                "The opportunity's contact has no email, so no borrower login can be created.",
                SyncIssue.Kind.NO_CONTACT_EMAIL,
            )

        user = User.objects.filter(email__iexact=email).first()
        if user:
            # A broker can have loans of their own; staff logins can't.
            if not user.is_portal_user:
                raise LoanConversionError(
                    f"{email} already belongs to a {user.get_role_display()} login.",
                    SyncIssue.Kind.CONTACT_EMAIL_CONFLICT,
                )
            return user, False

        # No password: the borrower can't log in until one is set (e.g. via an invite/reset flow).
        user = User.objects.create_user(
            email=email,
            first_name=contact.first_name,
            last_name=contact.last_name,
            phone=(contact.phone or "")[:20],
            role=User.Role.BORROWER,
        )
        return user, True

    @staticmethod
    def custom_field_text(opportunity, field_id):
        """The text value of one of the opportunity's custom fields, or "" when missing or blank."""
        for field in opportunity.custom_fields or []:
            if field.get("id") == field_id:
                value = field.get("fieldValue", field.get("fieldValueString"))
                return value.strip() if isinstance(value, str) else ""
        return ""

    @staticmethod
    def broker_email(opportunity):
        """The broker's email from the opportunity's broker custom field, or "" when blank."""
        return LoanService.custom_field_text(opportunity, settings.GHL_BROKER_EMAIL_FIELD_ID)

    BROKER_KINDS = [SyncIssue.Kind.BROKER_EMAIL_CONFLICT, SyncIssue.Kind.BROKER_MISMATCH]

    @staticmethod
    def link_broker(opportunity, borrower):
        """Make the opportunity's broker (by email) the borrower's broker, creating the broker login
        if needed. Returns the broker or None.

        A borrower who already has a different broker keeps it, and a BROKER_MISMATCH issue is
        opened so an admin can decide (see SyncIssueSwitchBrokerView).
        """
        email = LoanService.broker_email(opportunity)
        User = get_user_model()
        # No broker named, or the borrower is named as their own broker.
        if not email or email.lower() == borrower.email.lower():
            LoanService.resolve_issues(opportunity, LoanService.BROKER_KINDS)
            return None

        # Problems are reported even when this borrower can't be linked right now, or an admin
        # would never see that the named person needs to be made a broker.
        broker = User.objects.filter(email__iexact=email).first()
        problems = []
        if broker is not None and broker.role != User.Role.BROKER:
            problems.append(f"{email} is named as broker, but that login is a {broker.get_role_display()}.")
        if borrower.role != User.Role.BORROWER:
            problems.append(
                f"{email} can't be linked as broker because this loan's borrower, {borrower.email}, "
                f"is a {borrower.get_role_display()}. Make {borrower.email} a borrower first."
            )
        if problems:
            message = " ".join(problems)
            logger.warning("Opportunity %s: %s", opportunity.opportunity_id, message)
            LoanService.record_issue(
                SyncIssue.Kind.BROKER_EMAIL_CONFLICT, opportunity, message,
                loan=Loan.objects.filter(opportunity=opportunity).first(),
            )
            # The conflict has to be fixed first; a mismatch on top of it would only repeat it.
            LoanService.resolve_issues(opportunity, [SyncIssue.Kind.BROKER_MISMATCH])
            return None

        LoanService.resolve_issues(opportunity, [SyncIssue.Kind.BROKER_EMAIL_CONFLICT])
        # A borrower who already has a broker keeps it; a different one named in GHL is flagged.
        if borrower.broker_id:
            current = borrower.broker
            if current.email.lower() == email.lower():
                LoanService.resolve_issues(opportunity, [SyncIssue.Kind.BROKER_MISMATCH])
            else:
                message = (
                    f"GHL names {email} as broker, but this loan's borrower, {borrower.email}, "
                    f"is linked to {current.email}."
                )
                logger.info("Opportunity %s: %s", opportunity.opportunity_id, message)
                LoanService.record_issue(
                    SyncIssue.Kind.BROKER_MISMATCH, opportunity, message,
                    loan=Loan.objects.filter(opportunity=opportunity).first(),
                )
            return None
        LoanService.resolve_issues(opportunity, [SyncIssue.Kind.BROKER_MISMATCH])
        if broker is None:
            name = LoanService.custom_field_text(opportunity, settings.GHL_BROKER_NAME_FIELD_ID)
            first_name, _, last_name = " ".join(name.split()).partition(" ")
            phone = LoanService.custom_field_text(opportunity, settings.GHL_BROKER_PHONE_FIELD_ID)
            broker = User.objects.create_user(
                email=email,
                first_name=first_name[:150],
                last_name=last_name[:150],
                phone=phone[:20],
                role=User.Role.BROKER,
            )
        borrower.broker = broker
        borrower.save(update_fields=["broker", "updated_at"])
        return broker

    @staticmethod
    def next_loan_number(year=None):
        """The next LN-<year>-<nnnn> number, locking the year's counter row.

        Call inside a transaction: the lock is held until it commits, so two loans created at
        once can't get the same number.
        """
        year = year or timezone.now().year
        counter, _ = LoanNumberCounter.objects.select_for_update().get_or_create(year=year)
        counter.last += 1
        counter.save(update_fields=["last"])
        return Loan.format_number(year, counter.last)

    @staticmethod
    @transaction.atomic
    def set_officers(loan, officers, actor=None):
        """Replace the loan's officers with `officers` (users), keeping existing assignments' order.

        The GHL assignee always stays on (see add_ghl_assignee); to remove them, reassign in GHL.
        Officers who are new on the loan are notified.
        """
        wanted = list(dict.fromkeys(u.pk for u in officers))
        if loan.ghl_assignee_id and loan.ghl_assignee_id not in wanted:
            wanted.append(loan.ghl_assignee_id)
        active = loan.officer_assignments.filter(is_deleted=False)
        active.exclude(officer_id__in=wanted).update(is_deleted=True)
        existing = set(active.values_list("officer_id", flat=True))
        added = [pk for pk in wanted if pk not in existing]
        LoanOfficer.objects.bulk_create([LoanOfficer(loan=loan, officer_id=pk) for pk in added])
        NotificationService.notify(
            added, Notification.Kind.LOAN_ASSIGNED, f"You were added to {loan}", loan=loan, actor=actor,
        )

    @staticmethod
    def add_ghl_assignee(loan, actor=None):
        """Add the opportunity's GHL assigned user to the loan's officers, if they have a login,
        and notify them when they're new on the loan.

        Officers already on the loan are kept, including a previous GHL assignee.
        """
        assignee_id = loan.ghl_assignee_id
        if not assignee_id or loan.officer_assignments.filter(officer_id=assignee_id, is_deleted=False).exists():
            return
        LoanOfficer.objects.bulk_create([LoanOfficer(loan=loan, officer_id=assignee_id)], ignore_conflicts=True)
        NotificationService.notify(
            [assignee_id], Notification.Kind.LOAN_ASSIGNED, f"You were added to {loan}", loan=loan, actor=actor,
        )

    @staticmethod
    def link_brokers():
        """link_broker for every loan (after a sync): borrowers without a broker get the one named
        in GHL, and those linked to a different broker get a BROKER_MISMATCH issue.

        Returns the number of borrowers linked.
        """
        loans = Loan.objects.filter(is_deleted=False).select_related("opportunity", "borrower")
        linked = 0
        for loan in loans:
            # An earlier loan of the same borrower may have just linked them.
            loan.borrower.refresh_from_db(fields=["broker"])
            if LoanService.link_broker(loan.opportunity, loan.borrower):
                linked += 1
        return linked

    @staticmethod
    def add_ghl_assignees():
        """add_ghl_assignee for every loan (after a sync, or once a GHL user gets linked to a login).

        Returns the number of officers added.
        """
        assignee = GHLUser.objects.filter(
            user_id=OuterRef("opportunity__assigned_to"), account__isnull=False,
        ).values("account")[:1]
        on_loan = LoanOfficer.objects.filter(loan=OuterRef("pk"), officer=OuterRef("assignee_id"), is_deleted=False)
        missing = (
            Loan.objects.filter(is_deleted=False)
            .annotate(assignee_id=Subquery(assignee))
            .filter(assignee_id__isnull=False)
            .exclude(Exists(on_loan))
            .values_list("pk", "assignee_id")
        )
        added = LoanOfficer.objects.bulk_create(
            [LoanOfficer(loan_id=pk, officer_id=officer) for pk, officer in missing], ignore_conflicts=True,
        )
        return len(added)

    @staticmethod
    @transaction.atomic
    def create_from_opportunity(opportunity, created_by=None):
        """Create a Loan (and the borrower login if needed) from a GHL opportunity.

        Returns (loan, borrower_created).
        """
        if Loan.objects.filter(opportunity=opportunity).exists():
            raise LoanConversionError("A loan has already been created for this opportunity.")
        if opportunity.pipeline_id != settings.LOAN_PIPELINE_ID:
            raise LoanConversionError("Only opportunities in the loan pipeline can be converted to loans.")
        if opportunity.contact is None:
            raise LoanConversionError("The opportunity has no contact.", SyncIssue.Kind.NO_CONTACT)

        borrower, borrower_created = LoanService.get_or_create_borrower(opportunity.contact)
        LoanService.link_broker(opportunity, borrower)
        loan = Loan.objects.create(
            opportunity=opportunity,
            borrower=borrower,
            loan_number=LoanService.next_loan_number(),
            created_by=created_by,
        )
        LoanService.add_ghl_assignee(loan, actor=created_by)
        DocumentService.request_defaults(loan, requested_by=created_by)
        # Imported from loan.tasks here, since loan.tasks imports this module.
        from .tasks import import_survey_documents
        # After commit, so the task finds the loan and a slow survey app never holds the transaction.
        transaction.on_commit(lambda: import_survey_documents.delay(loan.pk))
        return loan, borrower_created

    @staticmethod
    def ensure_loan(opportunity):
        """Create the loan for a loan-pipeline opportunity, if it doesn't have one yet.

        Every opportunity in settings.LOAN_PIPELINE_ID is a loan, so this runs automatically
        (webhook, backfill). An existing loan gets the opportunity's current GHL assignee added
        to its officers instead. Returns the new loan, or None if nothing was created.
        Raises LoanConversionError when the contact can't get a borrower login.
        """
        if opportunity.pipeline_id != settings.LOAN_PIPELINE_ID:
            return None
        existing = Loan.objects.filter(opportunity=opportunity).first()
        if existing:
            LoanService.add_ghl_assignee(existing)
            LoanService.link_broker(opportunity, existing.borrower)
            LoanService.resolve_issues(opportunity, LoanService.CONVERSION_KINDS)
            return None
        try:
            loan, _ = LoanService.create_from_opportunity(opportunity)
        except IntegrityError:
            # Created concurrently (e.g. two webhooks for the same opportunity).
            return None
        except LoanConversionError as exc:
            # Recorded here, outside create_from_opportunity's transaction, which has rolled back.
            if exc.kind:
                LoanService.record_issue(exc.kind, opportunity, str(exc))
            raise
        LoanService.resolve_issues(opportunity, LoanService.CONVERSION_KINDS)
        return loan

    @staticmethod
    def ensure_pipeline_loans():
        """Create loans for every loan-pipeline opportunity that doesn't have one.

        Returns (created loans, [(opportunity, reason), ...] for the ones skipped).
        """
        opportunities = (
            GHLOpportunity.objects.filter(pipeline_id=settings.LOAN_PIPELINE_ID, loan__isnull=True)
            .select_related("contact")
            .order_by("date_added")
        )
        created, skipped = [], []
        for opportunity in opportunities:
            try:
                loan = LoanService.ensure_loan(opportunity)
            except LoanConversionError as exc:
                logger.info("No loan for opportunity %s: %s", opportunity.opportunity_id, exc)
                skipped.append((opportunity, str(exc)))
                continue
            if loan:
                created.append(loan)
        return created, skipped

    @staticmethod
    def stage_snapshot(opportunity_ids):
        """{opportunity_id: stage name} for the opportunities that have a loan, as currently stored.

        Take it before saving opportunities from GHL, then pass it to announce_stage_changes.
        """
        rows = (
            GHLOpportunity.objects.filter(opportunity_id__in=opportunity_ids, loan__isnull=False)
            .values_list("opportunity_id", "stage__name")
        )
        return {opportunity_id: (name or "").strip() for opportunity_id, name in rows}

    @staticmethod
    def announce_stage_changes(before, actor=None):
        """Post a system message in each loan's chat whose stage differs from `before`.

        before: {opportunity_id: old stage name} from stage_snapshot. actor is the staff user who
        moved it in the app; None when the change came from GHL.
        """
        if not before:
            return
        loans = (
            Loan.objects.filter(opportunity_id__in=before, is_deleted=False)
            .select_related("opportunity__stage")
        )
        for loan in loans:
            old = before[loan.opportunity_id]
            new = (loan.opportunity.stage.name if loan.opportunity.stage else "").strip()
            if new == old:
                continue
            # Borrowers read this chat, so never show a staff email: name, or just "Staff".
            who = f"{actor.get_full_name() or 'Staff'} moved" if actor else "Moved"
            text = f"{who} the loan to {new or 'no stage'}" + (f" (from {old})" if old else "")
            ChatService.send_message(ChatService.ensure_loan_chat(loan), None, text, kind=Message.Kind.SYSTEM)


class SurveyAPIError(Exception):
    pass


class SurveyService:
    """Files borrowers uploaded in the survey app (settings.SURVEY_API_BASE_URL) for an opportunity.

    The files are already in GHL media, so only their metadata is stored, as the loan's
    LoanDocuments keyed by ghl_media_id: importing again updates them instead of adding copies.
    """

    REVIEW_STATUSES = {
        "accepted": LoanDocument.ReviewStatus.ACCEPTED,
        "rejected": LoanDocument.ReviewStatus.REJECTED,
    }

    @staticmethod
    def fetch(opportunity_id):
        """The survey app's data for an opportunity, or None if it has none."""
        if not settings.EXTERNAL_API_SECRET_KEY:
            raise SurveyAPIError("EXTERNAL_API_SECRET_KEY is not set.")
        url = f"{settings.SURVEY_API_BASE_URL.rstrip('/')}/opportunities/{opportunity_id}/"
        try:
            resp = requests.get(
                url, headers={"X-API-Key": settings.EXTERNAL_API_SECRET_KEY, "Accept": "application/json"},
                timeout=30,
            )
        except requests.RequestException as exc:
            raise SurveyAPIError(f"Survey request for {opportunity_id} failed: {exc}") from exc
        if resp.status_code == 404:
            return None
        if not resp.ok:
            raise SurveyAPIError(f"Survey returned {resp.status_code} for {opportunity_id}: {resp.text[:500]}")
        return resp.json()

    @staticmethod
    def import_documents(loan):
        """Store the files uploaded in the survey app for the loan's opportunity. Returns how many were saved."""
        data = SurveyService.fetch(loan.opportunity_id) or {}
        doc_request = data.get("document_request") or {}
        location_id = (doc_request.get("ghl_account") or {}).get("location_id") or loan.opportunity.location_id
        saved = 0
        for requested in doc_request.get("requested_documents") or []:
            for upload in requested.get("uploads") or []:
                if SurveyService.save_upload(loan, upload, location_id, requested.get("document") or {}):
                    saved += 1
        return saved

    @staticmethod
    def save_upload(loan, upload, location_id, requested_document):
        """Create or update the LoanDocument for one survey upload; False if it has no GHL file.

        A file already stored from elsewhere (app, chat, GHL) is only linked to the loan if it has none.
        """
        media_id, url = upload.get("ghl_file_id"), upload.get("file_url")
        if not media_id or not url:
            logger.info("Survey upload %s on loan %s has no GHL file; skipped", upload.get("id"), loan.pk)
            return False
        name = (upload.get("file_name") or os.path.basename(url))[:255]
        reviewed_at = upload.get("accepted_at") or upload.get("rejected_at")
        fields = {
            "loan": loan,
            "location_id": location_id,
            "url": url,
            "name": name,
            "content_type": mimetypes.guess_type(name)[0] or "",
            "review_status": SurveyService.REVIEW_STATUSES.get(
                upload.get("status"), LoanDocument.ReviewStatus.UNREVIEWED,
            ),
            "reviewed_at": parse_datetime(reviewed_at) if reviewed_at else None,
            "uploaded_at": parse_datetime(upload.get("uploaded_at") or "") or timezone.now(),
            # The requested document it was uploaded for, e.g. "AML CRBO".
            "raw": {**upload, "requested_document": requested_document},
        }
        existing = LoanDocument.objects.filter(ghl_media_id=media_id).first()
        if existing is None:
            try:
                LoanDocument.objects.create(
                    ghl_media_id=media_id, direction=LoanDocument.Direction.BORROWER_UPLOAD,
                    origin=LoanDocument.Origin.SURVEY, **fields,
                )
            except IntegrityError:
                # Saved concurrently by another import of the same loan.
                pass
        elif existing.origin == LoanDocument.Origin.SURVEY:
            for field, value in fields.items():
                setattr(existing, field, value)
            existing.save()
        elif existing.loan_id is None:
            existing.loan = loan
            existing.save(update_fields=["loan", "synced_at"])
        return True


class DocumentError(Exception):
    pass


class DocumentService:
    """Loan documents: the files live in the location's GHL media (see MediaService), metadata here."""

    MAX_UPLOAD_SIZE = 25 * 1024 * 1024
    # Media name prefix for blank forms, which belong to a document type rather than a loan.
    TEMPLATE_PREFIX = "template"

    @staticmethod
    def push_to_ghl(location_id, file, prefix, user=None):
        """Upload an UploadedFile to the location's GHL media; returns the LoanDocument fields for it.

        Call it outside a transaction: the upload can take a while, if saving fails afterwards
        the file just stays in GHL media, and the GHLOutboundLog row (user as triggered_by)
        survives a failed request.
        """
        token = GHLService.token_for_location(location_id)
        data = MediaService.upload(token, file, file.name, file.content_type, prefix, triggered_by=user)
        file_id = data.get("fileId") or data.get("_id")
        if not file_id or not data.get("url"):
            raise GHLAPIError(200, {"error": "GHL stored the file but returned no id or url", "response": data})
        return {
            "ghl_media_id": file_id,
            "ghl_folder_id": token.media_folder_id or "",
            "location_id": location_id,
            "url": data["url"],
            "name": os.path.basename(file.name)[:255],
            "content_type": (file.content_type or "")[:100],
            "size": file.size,
            "raw": data,
            "uploaded_at": timezone.now(),
        }

    @staticmethod
    def upload(loan, file, user, doc_request=None, document_type=None,
               direction=LoanDocument.Direction.BORROWER_UPLOAD, visible_to_borrower=True,
               origin=LoanDocument.Origin.APP, draw=None):
        """Store a file for a loan, optionally for one of its draws. A borrower file sent against a
        request puts the request in review.
        """
        fields = DocumentService.push_to_ghl(loan.opportunity.location_id, file, loan.opportunity_id, user)
        with transaction.atomic():
            document = LoanDocument.objects.create(
                loan=loan,
                request=doc_request,
                draw=draw,
                document_type=document_type or (doc_request.document_type if doc_request else None),
                direction=direction,
                visible_to_borrower=visible_to_borrower,
                origin=origin,
                uploaded_by=user,
                **fields,
            )
            if doc_request is not None and direction == LoanDocument.Direction.BORROWER_UPLOAD:
                doc_request.status = DocumentRequest.Status.PENDING_REVIEW
                doc_request.save(update_fields=["status", "updated_at"])
            # Files sent in chat already show up as unread messages.
            if direction == LoanDocument.Direction.BORROWER_UPLOAD and origin != LoanDocument.Origin.CHAT:
                DocumentService.notify_upload(document, user)
        return document

    @staticmethod
    def notify_upload(document, user):
        """Tell the loan's officers a borrower file came in (for a request, a draw, or neither)."""
        if document.draw_id:
            target, data = f"Draw #{document.draw.number}", {"draw": document.draw_id}
        elif document.request_id:
            target, data = f'"{document.request.name}"', {"document_request": document.request_id}
        else:
            target, data = None, {}
        NotificationService.notify(
            loan_officer_ids(document.loan), Notification.Kind.DOCUMENT_UPLOADED,
            f"New file{f' for {target}' if target else ''}: {document.name}",
            f"Uploaded on {document.loan}", loan=document.loan, actor=user,
            data={**data, "document": document.pk},
        )

    @staticmethod
    def upload_template(file, user=None):
        """Push a document type's blank form to GHL media; pass the result to set_template."""
        location_id = (
            GHLOpportunity.objects.filter(pipeline_id=settings.LOAN_PIPELINE_ID)
            .values_list("location_id", flat=True).first()
        )
        if not location_id:
            raise DocumentError("No GHL location has the loan pipeline yet; sync GHL first.")
        return DocumentService.push_to_ghl(location_id, file, DocumentService.TEMPLATE_PREFIX, user)

    @staticmethod
    @transaction.atomic
    def set_template(document_type, fields, user):
        """Make an uploaded blank form (from upload_template) the type's template.

        The form is a LoanDocument with no loan, shared by every request of the type; an old
        template keeps its row, since earlier requests still point at it.
        """
        LoanDocument.objects.create(
            document_type=document_type,
            direction=LoanDocument.Direction.LENDER_SHARE,
            origin=LoanDocument.Origin.APP,
            uploaded_by=user,
            **fields,
        )
        document_type.template_ghl_media_id = fields["ghl_media_id"]
        document_type.template_name = fields["name"]
        document_type.save(update_fields=["template_ghl_media_id", "template_name"])

    @staticmethod
    def request_message(doc_request):
        lines = [f"Document requested: {doc_request.name}"]
        if doc_request.description:
            lines.append(doc_request.description)
        if doc_request.kind == DocumentType.Kind.FILL_FORM:
            lines.append("Fill in the shared form and upload it.")
        if doc_request.due_date:
            lines.append(f"Due {doc_request.due_date:%b %d, %Y}")
        return "\n".join(lines)

    @staticmethod
    def create_request(loan, requested_by, name, document_type=None, kind=None, description="",
                       due_date=None, source=DocumentRequest.Source.MANUAL, form_file=None):
        """Ask the borrower for a document and post the request in the loan chat.

        A fill_form request shares form_file if given, else the type's template.
        """
        kind = kind or (document_type.kind if document_type else DocumentType.Kind.UPLOAD)
        form = None
        if form_file is not None:
            form = DocumentService.upload(loan, form_file, requested_by, document_type=document_type,
                                          direction=LoanDocument.Direction.LENDER_SHARE)
        elif kind == DocumentType.Kind.FILL_FORM and document_type and document_type.template_ghl_media_id:
            form = LoanDocument.objects.filter(ghl_media_id=document_type.template_ghl_media_id).first()
        with transaction.atomic():
            doc_request = DocumentRequest.objects.create(
                loan=loan,
                document_type=document_type,
                name=name,
                description=description,
                kind=kind,
                form_document=form,
                source=source,
                due_date=due_date,
                requested_by=requested_by,
            )
            ChatService.send_message(
                ChatService.ensure_loan_chat(loan), requested_by,
                DocumentService.request_message(doc_request), kind=Message.Kind.DOCUMENT_REQUEST,
                document_request=doc_request,
            )
            # The checklist requested when a loan is created would flood the borrower; they see it
            # in their documents and the loan chat instead.
            if source != DocumentRequest.Source.CHECKLIST:
                NotificationService.notify(
                    [loan.borrower_id], Notification.Kind.DOCUMENT_REQUESTED,
                    f"Document requested: {name}", description, loan=loan, actor=requested_by,
                    data={"document_request": doc_request.pk},
                )
        return doc_request

    @staticmethod
    def request_defaults(loan, requested_by=None):
        """Request every active default document type (the checklist) for a new loan."""
        for document_type in DocumentType.objects.filter(is_default=True, is_active=True):
            DocumentService.create_request(
                loan, requested_by, document_type.name, document_type=document_type,
                description=document_type.description, source=DocumentRequest.Source.CHECKLIST,
            )

    @staticmethod
    @transaction.atomic
    def review(document, review_status, user, note=None):
        """Accept or reject a file; its request follows (accepted: uploaded, rejected: needs revision)."""
        reviewed = review_status != LoanDocument.ReviewStatus.UNREVIEWED
        document.review_status = review_status
        document.reviewed_by = user if reviewed else None
        document.reviewed_at = timezone.now() if reviewed else None
        document.save(update_fields=["review_status", "reviewed_by", "reviewed_at"])
        if reviewed and document.loan_id and document.visible_to_borrower:
            accepted = review_status == LoanDocument.ReviewStatus.ACCEPTED
            NotificationService.notify(
                [document.loan.borrower_id], Notification.Kind.DOCUMENT_REVIEWED,
                f'{"Accepted" if accepted else "Not accepted"}: {document.name}', note or "",
                loan=document.loan, actor=user,
                data={"document": document.pk, "document_request": document.request_id,
                      "draw": document.draw_id, "review_status": review_status},
            )
        doc_request = document.request
        if doc_request is None or not reviewed:
            if review_status == LoanDocument.ReviewStatus.REJECTED:
                DocumentService.post_rejection(document, user, note)
            return
        doc_request.status = (
            DocumentRequest.Status.UPLOADED if review_status == LoanDocument.ReviewStatus.ACCEPTED
            else DocumentRequest.Status.NEEDS_REVISION
        )
        doc_request.reviewed_by = user
        doc_request.reviewed_at = document.reviewed_at
        if note is not None:
            doc_request.reviewer_note = note
        doc_request.save(update_fields=["status", "reviewed_by", "reviewed_at", "reviewer_note", "updated_at"])
        if review_status == LoanDocument.ReviewStatus.REJECTED:
            # After the request is updated, so its chat card shows "needs revision" and the note.
            DocumentService.post_rejection(document, user, note)

    @staticmethod
    def post_rejection(document, reviewer, note=None):
        """Tell the borrower in the loan chat that one of their files wasn't accepted, and why.

        For a file sent against a request, the message is posted as that request's card (the
        request's chat message moves to it), so the borrower can upload a new version right from
        it. Internal files and files with no loan (e.g. a shared blank form) are skipped.
        """
        if document.loan_id is None or not document.visible_to_borrower:
            return
        doc_request = document.request
        lines = [
            f'Your file "{document.name}"'
            + (f' for "{doc_request.name}"' if doc_request else "")
            + " was not accepted."
        ]
        if note:
            lines.append(f"Reason: {note}")
        lines.append("Please upload a new version." if doc_request else "Please send a corrected file.")
        chat = ChatService.ensure_loan_chat(document.loan)
        if doc_request is None:
            ChatService.send_message(chat, reviewer, "\n".join(lines))
        else:
            ChatService.send_message(
                chat, reviewer, "\n".join(lines), kind=Message.Kind.DOCUMENT_REQUEST, document_request=doc_request,
            )

    @staticmethod
    @transaction.atomic
    def delete(document):
        """Hide a file (it stays in GHL media); a request left with no files goes back to requested."""
        document.is_deleted = True
        document.save(update_fields=["is_deleted"])
        doc_request = document.request
        if (doc_request and doc_request.status == DocumentRequest.Status.PENDING_REVIEW
                and not doc_request.documents.filter(is_deleted=False).exists()):
            doc_request.status = DocumentRequest.Status.REQUESTED
            doc_request.save(update_fields=["status", "updated_at"])
