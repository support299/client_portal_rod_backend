"""Emails about loan exceptions, sent through a GHL inbound webhook.

An exception is emailed once it has been left untouched for COOLDOWN after it was created, so
quick fixes, deletions and resolutions happen before anyone is mailed. While it stays pending,
it's emailed again every REMINDER_EVERY.
"""

import logging
from datetime import timedelta

import requests
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape

from accounts.models import User
from ghl.client import GHLAuthError
from ghl.models import GHLToken
from ghl.services import ContactService, GHLAPIError

from .models import ExceptionRecipient, LoanException

logger = logging.getLogger(__name__)

COOLDOWN = timedelta(minutes=10)
REMINDER_EVERY = timedelta(days=7)


def due_exceptions(now):
    """Pending exceptions that need their first email or a reminder, oldest first."""
    new = Q(notified_at__isnull=True, updated_at__lte=now - COOLDOWN)
    reminder = Q(notified_at__lte=now - REMINDER_EVERY)
    return list(
        LoanException.objects
        .filter(new | reminder, is_deleted=False, loan__is_deleted=False, status=LoanException.Status.PENDING)
        .select_related("author", "loan__opportunity")
        .order_by("created_at", "id")
    )


def subject_for(new_count, reminder_count):
    def plural(count):
        return "" if count == 1 else "s"

    if new_count and reminder_count:
        return f"{new_count} new and {reminder_count} still pending loan exceptions"
    if reminder_count:
        return f"Reminder: {reminder_count} loan exception{plural(reminder_count)} still pending"
    return f"{new_count} new loan exception{plural(new_count)}"


def build_payload(email, exceptions):
    now = timezone.now()
    base_url = settings.FRONTEND_URL.rstrip("/")
    items = []
    for exception in exceptions:
        loan = exception.loan
        name = str(loan)
        if loan.loan_number and loan.loan_number != name:
            name = f"{loan.loan_number} · {name}"
        items.append({
            "loan": name,
            "exception": exception.body,
            "added_by": (exception.author.get_full_name() or exception.author.email)
            if exception.author else "Former user",
            "added_on": timezone.localtime(exception.created_at).strftime("%b %d, %Y"),
            "link": f"{base_url}/admin/loans/{loan.pk}#exceptions",
            "is_reminder": exception.notified_at is not None,
            "days_pending": (now - exception.created_at).days,
        })

    new = [i for i in items if not i["is_reminder"]]
    reminders = [i for i in items if i["is_reminder"]]

    # Inline styles: email clients ignore stylesheets
    font = "font-family:Arial,Helvetica,sans-serif"

    def section(title, rows):
        if not rows:
            return ""
        html = ""
        # A heading only helps when the mail has both kinds
        if new and reminders:
            html = f'<p style="{font};font-size:16px;font-weight:bold;color:#0f172a;margin:20px 0 8px">{title}</p>'
        # The link is per loan, so it also keeps two loans with the same name apart
        by_loan = {}
        for i in rows:
            by_loan.setdefault(i["link"], []).append(i)
        for link, loan_rows in by_loan.items():
            link = escape(link)
            html += (
                f'<p style="{font};margin:0 0 8px">'
                f'<a href="{link}" style="font-size:15px;font-weight:bold;color:#047857">'
                f'{escape(loan_rows[0]["loan"])}</a></p>'
                '<div style="border-left:3px solid #e2e8f0;padding-left:12px">'
            )
            for i in loan_rows:
                age = f' · pending {i["days_pending"]} days' if i["is_reminder"] else ""
                html += (
                    f'<p style="{font};margin:0 0 12px;line-height:1.5">'
                    f'<span style="font-size:14px;color:#1e293b">'
                    f'{escape(i["exception"]).replace(chr(10), "<br>")}</span><br>'
                    f'<span style="font-size:12px;color:#64748b">'
                    f'Added by {escape(i["added_by"])} on {i["added_on"]}{age}</span></p>'
                )
            html += (
                '</div>'
                f'<p style="{font};margin:4px 0 24px">'
                f'<a href="{link}" style="display:inline-block;background-color:#059669;color:#ffffff;'
                'font-size:12px;font-weight:bold;text-decoration:none;padding:6px 12px;border-radius:5px">'
                'View exceptions</a></p>'
            )
        return html

    def plural(count, word):
        return f"{count} {word}{'' if count == 1 else 's'}"

    loans = plural(len({i["link"] for i in items}), "loan")
    if new and reminders:
        summary = f"{plural(len(items), 'exception')} on {loans}: {len(new)} new, {len(reminders)} still pending"
    elif reminders:
        verb = "is" if len(reminders) == 1 else "are"
        summary = f"{plural(len(reminders), 'exception')} on {loans} {verb} still pending:"
    else:
        summary = f"{plural(len(new), 'new exception')} on {loans}:"
    intro = f'<p style="{font};font-size:14px;color:#334155;margin:0 0 16px">{summary}</p>'

    body_html = intro + section("New exceptions", new) + section("Still pending", reminders)
    # No gap under the last button: the GHL template's closing line comes right after
    before, gap, after = body_html.rpartition("margin:4px 0 24px")
    if gap:
        body_html = f"{before}margin:4px 0 0{after}"

    return {
        "email": email,
        "subject": subject_for(len(new), len(reminders)),
        "count": len(items),
        "body_html": body_html,
        "exceptions": items,
    }


def send_email(email, exceptions):
    # The GHL workflow emails a contact, so one with this address has to exist first
    ContactService.ensure_for_user(User(email=email))
    resp = requests.post(
        settings.EXCEPTION_EMAIL_WEBHOOK_URL, json=build_payload(email, exceptions), timeout=30,
    )
    resp.raise_for_status()


def send_due():
    """Email the exceptions that are due to every saved address. Run by Celery beat every 10 minutes.

    Returns the number of emails sent. One recipient failing doesn't stop the others; if every
    recipient fails, nothing is marked as sent and the next run tries again.
    """
    if not settings.EXCEPTION_EMAIL_WEBHOOK_URL:
        logger.warning("EXCEPTION_EMAIL_WEBHOOK_URL is not set; exception emails are off")
        return 0

    now = timezone.now()
    exceptions = due_exceptions(now)
    if not exceptions:
        return 0

    sent = 0
    for email in ExceptionRecipient.objects.values_list("email", flat=True):
        try:
            send_email(email, exceptions)
        except (GHLAPIError, GHLAuthError, GHLToken.DoesNotExist, requests.RequestException):
            logger.exception("Could not send the exceptions email to %s", email)
        else:
            sent += 1

    if sent:
        # update() leaves updated_at alone, so this doesn't look like an edit
        LoanException.objects.filter(pk__in=[e.pk for e in exceptions]).update(notified_at=now)
        logger.info("Sent %d email(s) for %d exception(s)", sent, len(exceptions))
    return sent
