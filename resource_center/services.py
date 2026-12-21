"""Google Drive links for the Resource Center.

We store only the link, which must be shared as "Anyone with the link". From its file id we
build the URLs the portal needs (an embeddable preview, a download, the page in Drive), and when
a link is saved we open it once to read the file's name.
"""
import html
import logging
import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlparse

import requests

from .models import Resource

logger = logging.getLogger(__name__)

DRIVE_HOSTS = {"drive.google.com", "docs.google.com"}

# /file/d/<id>/view, /document/d/<id>/edit, /spreadsheets/u/0/d/<id>/..., etc.
PATH_RE = re.compile(r"/(file|document|spreadsheets|presentation)/(?:u/\d+/)?d/([\w-]{10,})")
FILE_ID_RE = re.compile(r"^[\w-]{10,}$")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
TITLE_SUFFIX_RE = re.compile(r"\s+-\s+Google (?:Drive|Docs|Sheets|Slides)\s*$")

# What a native Google file downloads as
EXPORT_FORMATS = {
    Resource.Kind.DOCUMENT: "pdf",
    Resource.Kind.SPREADSHEET: "xlsx",
    Resource.Kind.PRESENTATION: "pdf",
}

FILE_TYPES = {
    "pdf": "PDF",
    "doc": "Word",
    "docx": "Word",
    "rtf": "Word",
    "xls": "Excel",
    "xlsx": "Excel",
    "csv": "CSV",
    "xml": "XML",
    "ppt": "PowerPoint",
    "pptx": "PowerPoint",
    "txt": "Text",
    "png": "Image",
    "jpg": "Image",
    "jpeg": "Image",
    "gif": "Image",
    "webp": "Image",
    "mp4": "Video",
    "mov": "Video",
}

FETCH_TIMEOUT = 10
# Drive serves a sign-in redirect, not the file page, to clients it doesn't recognise as browsers
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}


def parse_drive_url(url):
    """Return (kind, file_id) for a link to one Drive file or Google Doc/Sheet/Slides.

    Raises ValueError, with a message for the admin, for anything else (folders, forms, other sites).
    """
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in DRIVE_HOSTS:
        raise ValueError("Paste a Google Drive or Google Docs link.")
    if "/folders/" in parsed.path:
        raise ValueError("This is a folder link. Share a link to one file instead.")
    if parsed.path.startswith("/forms/"):
        raise ValueError("Google Forms links aren't supported yet. Share a Drive file or Doc instead.")

    match = PATH_RE.search(parsed.path)
    if match:
        return match.group(1), match.group(2)

    # drive.google.com/open?id=<id> and drive.google.com/uc?id=<id>&export=download
    file_id = (parse_qs(parsed.query).get("id") or [""])[0]
    if host == "drive.google.com" and FILE_ID_RE.match(file_id):
        return Resource.Kind.FILE, file_id
    raise ValueError("Couldn't find a file in this link. Use the link from Drive's Share > Copy link.")


def open_url(kind, file_id):
    """The file's page in Drive / Docs."""
    if kind == Resource.Kind.FILE:
        return f"https://drive.google.com/file/d/{file_id}/view"
    return f"https://docs.google.com/{kind}/d/{file_id}/edit"


def preview_url(kind, file_id):
    """A viewer that can be shown in an iframe (PDF, Word, Excel, XML, images, Docs, ...)."""
    if kind == Resource.Kind.FILE:
        return f"https://drive.google.com/file/d/{file_id}/preview"
    return f"https://docs.google.com/{kind}/d/{file_id}/preview"


def download_url(kind, file_id):
    """Downloads the file; a native Google file is exported (see EXPORT_FORMATS)."""
    if kind == Resource.Kind.FILE:
        return f"https://drive.google.com/uc?export=download&id={file_id}"
    return f"https://docs.google.com/{kind}/d/{file_id}/export?format={EXPORT_FORMATS[kind]}"


def file_type_label(kind, file_name):
    """A short label for the borrower: PDF, Word, Excel, XML, Google Doc, ..."""
    if kind != Resource.Kind.FILE:
        return Resource.Kind(kind).label
    ext = PurePosixPath(file_name or "").suffix.lstrip(".").lower()
    return FILE_TYPES.get(ext, ext.upper() if ext else "File")


def fetch_file_name(kind, file_id):
    """The file's name as Drive shows it (its page title), or "" when it can't be read.

    Best effort, never raises: a resource still saves without it, showing the type as "File"
    and needing a title from the admin.
    """
    try:
        resp = requests.get(open_url(kind, file_id), headers=BROWSER_HEADERS, timeout=FETCH_TIMEOUT)
    except requests.RequestException:
        logger.warning("Couldn't read the Drive file name for %s %s", kind, file_id, exc_info=True)
        return ""
    if resp.status_code != 200 or (urlparse(resp.url).hostname or "").endswith("accounts.google.com"):
        return ""

    match = TITLE_RE.search(resp.text)
    name = TITLE_SUFFIX_RE.sub("", html.unescape(match.group(1)).strip()) if match else ""
    if name in ("Google Drive", "Google Docs", "Google Sheets", "Google Slides"):
        name = ""
    return name[:255]
