"""Serve protected media after the caller has checked access."""

import posixpath
from mimetypes import guess_type
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.db.models.fields.files import FieldFile
from django.http import FileResponse, HttpResponse, HttpResponseNotFound
from django.utils.http import content_disposition_header


def protected_media_response(media_file: FieldFile) -> FileResponse | HttpResponse:
    """Serve a media file after the view has authorized access."""
    prefix = settings.MEDIA_X_ACCEL_REDIRECT_PREFIX
    if not prefix:
        return FileResponse(media_file)

    if not media_file:
        return HttpResponseNotFound()

    try:
        file_path = Path(media_file.path).resolve()
        relative_path = file_path.relative_to(Path(settings.MEDIA_ROOT).resolve())
    except (SuspiciousFileOperation, ValueError):
        return HttpResponseNotFound()

    if not file_path.is_file():
        return HttpResponseNotFound()

    filename = Path(media_file.name).name
    content_type, encoding = guess_type(filename)
    # Match FileResponse for compressed files so browsers download them as-is.
    content_type = {
        'br': 'application/x-brotli',
        'bzip2': 'application/x-bzip',
        'compress': 'application/x-compress',
        'gzip': 'application/gzip',
        'xz': 'application/x-xz',
    }.get(encoding, content_type)
    return HttpResponse(
        content_type=content_type or 'application/octet-stream',
        headers={
            'X-Accel-Redirect': quote(posixpath.join(prefix, relative_path.as_posix())),
            'Content-Disposition': content_disposition_header(False, filename),
            'Cache-Control': 'private, no-store',
        },
    )
