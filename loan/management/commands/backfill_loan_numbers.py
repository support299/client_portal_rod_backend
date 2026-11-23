from django.core.management.base import BaseCommand
from django.db import transaction

from loan.models import Loan, LoanNumberCounter


class Command(BaseCommand):
    help = (
        "Give every loan without a loan_number one (LN-<year>-<nnnn>), in creation order per year, "
        "and move each year's counter past the numbers handed out. Safe to run again."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        counters = {c.year: c for c in LoanNumberCounter.objects.select_for_update()}
        unnumbered = Loan.objects.filter(loan_number__isnull=True).order_by("created_at", "id")
        numbered = 0
        for loan in unnumbered:
            year = loan.created_at.year
            counter = counters.get(year)
            if counter is None:
                counter = counters[year] = LoanNumberCounter.objects.create(year=year)
            counter.last += 1
            loan.loan_number = Loan.format_number(year, counter.last)
            loan.save(update_fields=["loan_number"])
            numbered += 1
        for counter in counters.values():
            counter.save(update_fields=["last"])
        self.stdout.write(self.style.SUCCESS(f"Numbered {numbered} loan(s)."))
