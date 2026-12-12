"""
Storage backstop for TwineForge exports.

Finished builds are kept so they can be downloaded again. prune_exports() runs
daily and purges any job older than EXPORT_RETENTION_DAYS (0 = keep forever).

A build's storage is its (already-removed) source, any produced output files,
legacy flat MEDIA_ROOT copies, and its per-job upload directory. purge_job()
removes all of them, then deletes the ConversionJob row.

Run on a schedule via django-q (see the ensure_schedules management command)
or by hand: `python manage.py prune_exports`.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from .models import ConversionJob

log = logging.getLogger(__name__)


def _remove_file(field) -> None:
    """Delete a FileField's underlying file if present (storage-safe, no error
    if it's already gone)."""
    if not field:
        return
    try:
        field.delete(save=False)
    except Exception:  # never let a missing file abort the whole prune
        log.warning("Could not delete file %r", getattr(field, "name", field), exc_info=True)


def purge_output(job_id, field_name) -> bool:
    """Delete one finished output file and clear its field - used after a confirmed
    complete download (see downloads_sweep). Idempotent and self-contained (it
    re-fetches the row); returns True if a file was actually removed."""
    job = ConversionJob.objects.filter(pk=job_id).first()
    if job is None:
        return False
    field = getattr(job, field_name, None)
    had_file = bool(field)
    if field:
        _remove_file(field)
    setattr(job, field_name, "")
    try:
        job.save(update_fields=[field_name, "updated_at"])
    except Exception:
        log.exception("purge_output could not save job %s (%s)", job_id, field_name)
    return had_file


def purge_job(job: ConversionJob) -> None:
    """Delete every artifact belonging to `job`, then the row itself."""
    _remove_file(job.source_file)
    _remove_file(job.apk_file)
    _remove_file(job.aab_file)
    _remove_file(job.exe_file)
    _remove_file(job.win_zip_file)
    _remove_file(job.win_installer_file)
    _remove_file(job.steam_kit_file)
    _remove_file(job.app_icon)
    _remove_file(job.splash_image)

    media_root = Path(settings.MEDIA_ROOT)

    # The flat output copies that tasks.py drops alongside the per-job files.
    for copy in (media_root / "apks" / f"{job.id}.apk",
                 media_root / "aabs" / f"{job.id}.aab",
                 media_root / "exes" / f"{job.id}.exe",
                 media_root / "exes" / f"{job.id}.zip"):
        try:
            copy.unlink(missing_ok=True)
        except OSError:
            log.warning("Could not delete %s", copy, exc_info=True)

    # The per-job upload directory: uploads/<user_id>/<job_id>/
    job_dir = media_root / "uploads" / str(job.user_id) / str(job.id)
    if job_dir.is_dir():
        shutil.rmtree(job_dir, ignore_errors=True)

    job.delete()


def prune_exports(retention_days: int | None = None) -> dict:
    """Purge every job older than `retention_days` (0 or less keeps them all).
    Returns a summary dict, also stored as the django-q task result."""
    retention_days = settings.EXPORT_RETENTION_DAYS if retention_days is None else retention_days
    if retention_days <= 0:
        # Self-hosted: 0 (or less) means "keep builds forever".
        return {"purged": 0, "retention_days": retention_days}
    cutoff = timezone.now() - timezone.timedelta(days=retention_days)

    purged = 0
    for pk in list(ConversionJob.objects.filter(created_at__lt=cutoff)
                   .values_list("pk", flat=True)):
        job = ConversionJob.objects.filter(pk=pk).first()
        if job is None:
            continue
        try:
            purge_job(job)
            purged += 1
        except Exception:
            log.exception("Failed to purge job %s", pk)

    summary = {"purged": purged, "retention_days": retention_days}
    log.info("prune_exports: %s", summary)
    return summary
