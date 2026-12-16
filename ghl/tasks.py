import logging
from datetime import timedelta

from celery import shared_task
from loan.services import LoanService
from loan.tasks import import_all_survey_documents

from .client import GHLAuthError, get_access_token
from .models import GHLToken
from .services import (
    AccountLinkService, ContactService, GHLAPIError, GHLService, MediaService, OpportunityService, UserService,
)

logger = logging.getLogger(__name__)

# A margin larger than any token lifetime, so get_access_token always refreshes.
FORCE_REFRESH = timedelta.max


@shared_task
def refresh_all_ghl_tokens():
    """Queue a refresh for every stored GHL token."""
    token_ids = list(GHLToken.objects.values_list('pk', flat=True))
    for token_id in token_ids:
        refresh_ghl_token.delay(token_id)
    logger.info('Queued refresh for %d GHL token(s)', len(token_ids))
    return len(token_ids)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def refresh_ghl_token(self, token_id):
    try:
        token = GHLToken.objects.get(pk=token_id)
    except GHLToken.DoesNotExist:
        return
    try:
        get_access_token(token, margin=FORCE_REFRESH)
    except GHLAuthError as exc:
        logger.warning('GHL token refresh failed for %s: %s', token, exc)
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def sync_ghl_location(self, location_id):
    """Sync users, contacts, then opportunities (and any missing pipeline stages) for one location.

    Afterwards every loan-pipeline assignee without a login gets one (see
    AccountLinkService.create_assignee_accounts), every loan-pipeline opportunity without a loan
    gets one (see LoanService.ensure_pipeline_loans), every loan gets its GHL assignee among
    its officers (see LoanService.add_ghl_assignees), and the location's loans get the files
    uploaded for them in the survey app (see SurveyService.import_documents).
    """
    try:
        users = UserService.sync(location_id)
        contacts = ContactService.sync(location_id)
        opportunities = OpportunityService.sync(location_id)
    except (GHLAuthError, GHLAPIError) as exc:
        logger.warning('GHL sync failed for location %s: %s', location_id, exc)
        raise self.retry(exc=exc)
    accounts = AccountLinkService.create_assignee_accounts()
    loans, skipped = LoanService.ensure_pipeline_loans()
    # Picks up GHL reassignments, and GHL users who only now got linked to a login.
    LoanService.add_ghl_assignees()
    # Borrowers of existing loans get the broker named on their opportunity.
    LoanService.link_brokers()
    # One task per loan, so a slow or failing survey app doesn't hold up or undo the sync.
    import_all_survey_documents.delay(location_id)
    # Find (or create) the documents folder now, so the first upload doesn't have to. A failure
    # here (e.g. the app lacks the media scopes) mustn't undo the sync; uploads try again.
    try:
        media_folder = MediaService.ensure_folder(GHLService.token_for_location(location_id))
    except (GHLAuthError, GHLAPIError, GHLToken.DoesNotExist) as exc:
        logger.warning('No media folder for location %s: %s', location_id, exc)
        media_folder = None
    logger.info('Synced %d user(s), %d contact(s) and %d opportunity(ies) for location %s; '
                'created %d login(s), %d loan(s), skipped %d; media folder %s',
                users, contacts, opportunities, location_id, len(accounts), len(loans), len(skipped),
                media_folder)
    return {'users': users, 'contacts': contacts, 'opportunities': opportunities,
            'accounts_created': len(accounts), 'loans_created': len(loans), 'loans_skipped': len(skipped),
            'media_folder': media_folder}


@shared_task
def sync_all_ghl_users():
    """Queue a user sync for every connected GHL location."""
    location_ids = list(
        GHLToken.objects.filter(user_type='Location')
        .exclude(location_id='')
        .values_list('location_id', flat=True)
        .distinct()
    )
    for location_id in location_ids:
        sync_ghl_users.delay(location_id)
    logger.info('Queued user sync for %d GHL location(s)', len(location_ids))
    return len(location_ids)


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def sync_ghl_users(self, location_id):
    try:
        count = UserService.sync(location_id)
    except (GHLAuthError, GHLAPIError) as exc:
        logger.warning('GHL user sync failed for location %s: %s', location_id, exc)
        raise self.retry(exc=exc)
    logger.info('Synced %d user(s) for location %s', count, location_id)
    return count
