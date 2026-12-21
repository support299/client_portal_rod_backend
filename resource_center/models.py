from django.conf import settings
from django.db import models


class Resource(models.Model):
    """A Google Drive file or Google Doc/Sheet/Slides that admins share with every portal user in
    the Resource Center. We keep only the link: the file stays in Drive (see services.py)."""

    class Kind(models.TextChoices):
        # Values match the path segment of the Drive / Docs URL
        FILE = "file", "Drive file"
        DOCUMENT = "document", "Google Doc"
        SPREADSHEET = "spreadsheets", "Google Sheet"
        PRESENTATION = "presentation", "Google Slides"

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=100, blank=True)

    url = models.URLField(max_length=1000)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.FILE)
    drive_file_id = models.CharField(max_length=200)
    # The name Drive shows for the file (e.g. "Draw guide.pdf"), read when the link is saved;
    # it gives the file type (PDF, Word, XML) and the default title
    file_name = models.CharField(max_length=255, blank=True)

    position = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["category", "position", "title"]

    def __str__(self):
        return self.title
