from django.db import IntegrityError, transaction
from django.utils import timezone

from chats.services import admin_ids
from notifications.models import Notification
from notifications.services import NotificationService

from .models import LoanAccessRequest, LoanOfficer


class LoanAccessError(Exception):
    pass


def user_name(user):
    return user.get_full_name().strip() or user.email


class LoanAccessService:
    """Requests for access to a loan by staff who aren't on it, and the grants they become.

    Who may call what is the views' business; this class keeps the state machine
    (pending -> approved | denied; approved -> revoked) and the notifications.
    """

    Status = LoanAccessRequest.Status
    Level = LoanAccessRequest.Level

    @staticmethod
    def decider_ids(loan):
        """Who gets asked: the loan's active officers plus every admin."""
        officers = LoanOfficer.objects.filter(loan=loan, is_deleted=False).values_list("officer_id", flat=True)
        return set(officers) | admin_ids()

    @staticmethod
    def can_decide(user, loan):
        return user.is_app_admin or LoanOfficer.objects.filter(loan=loan, officer=user, is_deleted=False).exists()

    @staticmethod
    def active_grant(loan, user):
        return LoanAccessRequest.grants_for(user).filter(loan=loan).first()

    @staticmethod
    @transaction.atomic
    def request_access(loan, requester, level=Level.READ, message=""):
        """Open a pending request and tell the deciders.

        Refused when the requester already has that much access (an officer, admin, or a
        grantee at or above `level`), or already has a request waiting.
        """
        from .views import visible_loans  # views imports this app's models/services

        grant = LoanAccessService.active_grant(loan, requester)
        if grant is None and visible_loans(requester).filter(pk=loan.pk).exists():
            raise LoanAccessError("You already have access to this loan.")
        if grant is not None and (grant.level == LoanAccessService.Level.WRITE or level == grant.level):
            raise LoanAccessError("You already have that access to this loan.")
        pending = LoanAccessRequest.objects.filter(
            loan=loan, requester=requester, status=LoanAccessService.Status.PENDING, is_deleted=False,
        )
        if pending.exists():
            raise LoanAccessError("You already have a pending request for this loan.")
        try:
            with transaction.atomic():
                request_ = LoanAccessRequest.objects.create(
                    loan=loan, requester=requester, requested_level=level, level=level, message=message.strip(),
                )
        except IntegrityError:
            raise LoanAccessError("You already have a pending request for this loan.")

        NotificationService.notify(
            LoanAccessService.decider_ids(loan), Notification.Kind.ACCESS_REQUESTED,
            f"{user_name(requester)} requested {request_.get_requested_level_display().lower()} to {loan}",
            body=request_.message, loan=loan, actor=requester, data={"access_request": request_.pk},
        )
        return request_

    @staticmethod
    @transaction.atomic
    def decide(request_, actor, approve, level=None, note=""):
        """Approve (at `level`, default what was asked) or deny a pending request; tells the requester.

        Approving when the requester already holds a grant (an upgrade/downgrade request)
        revokes that older grant, so only one is active.
        """
        if request_.status != LoanAccessService.Status.PENDING:
            raise LoanAccessError("This request has already been decided.")
        request_.level = level or request_.requested_level
        request_.status = LoanAccessService.Status.APPROVED if approve else LoanAccessService.Status.DENIED
        request_.decided_by = actor
        request_.decided_at = timezone.now()
        request_.decision_note = note.strip()
        if approve:
            older = LoanAccessService.active_grant(request_.loan, request_.requester)
            if older is not None:
                older.status = LoanAccessService.Status.REVOKED
                older.revoked_by = actor
                older.revoked_at = request_.decided_at
                older.save(update_fields=["status", "revoked_by", "revoked_at", "updated_at"])
        request_.save(update_fields=["level", "status", "decided_by", "decided_at", "decision_note", "updated_at"])

        if approve:
            kind, title = Notification.Kind.ACCESS_GRANTED, (
                f"You were given {request_.get_level_display().lower()} to {request_.loan}"
            )
        else:
            kind, title = Notification.Kind.ACCESS_DENIED, f"Your access request for {request_.loan} was denied"
        NotificationService.notify(
            [request_.requester_id], kind, title, body=request_.decision_note, loan=request_.loan, actor=actor,
            data={"access_request": request_.pk},
        )
        return request_

    @staticmethod
    @transaction.atomic
    def set_level(request_, actor, level):
        """Change what an approved grant allows; tells the grantee."""
        if request_.status != LoanAccessService.Status.APPROVED:
            raise LoanAccessError("Only an approved grant's level can be changed.")
        if request_.level == level:
            return request_
        request_.level = level
        request_.save(update_fields=["level", "updated_at"])
        NotificationService.notify(
            [request_.requester_id], Notification.Kind.ACCESS_GRANTED,
            f"Your access to {request_.loan} is now {request_.get_level_display().lower()}",
            loan=request_.loan, actor=actor, data={"access_request": request_.pk},
        )
        return request_

    @staticmethod
    def cancel(request_):
        """The requester withdraws a pending request."""
        if request_.status != LoanAccessService.Status.PENDING:
            raise LoanAccessError("Only a pending request can be cancelled.")
        request_.is_deleted = True
        request_.save(update_fields=["is_deleted", "updated_at"])
        return request_

    @staticmethod
    @transaction.atomic
    def revoke(request_, actor, note=""):
        """Take an approved grant away; tells the former grantee."""
        if request_.status != LoanAccessService.Status.APPROVED:
            raise LoanAccessError("Only an approved grant can be revoked.")
        request_.status = LoanAccessService.Status.REVOKED
        request_.revoked_by = actor
        request_.revoked_at = timezone.now()
        if note.strip():
            request_.decision_note = note.strip()
        request_.save(update_fields=["status", "revoked_by", "revoked_at", "decision_note", "updated_at"])
        NotificationService.notify(
            [request_.requester_id], Notification.Kind.ACCESS_REVOKED,
            f"Your access to {request_.loan} was revoked", body=note.strip(), loan=request_.loan, actor=actor,
            data={"access_request": request_.pk},
        )
        return request_
