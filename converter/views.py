import logging
import os

from django.conf import settings
from django.contrib import messages
from django.forms import ValidationError
from django.core.exceptions import SuspiciousOperation
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.text import get_valid_filename
from django.views.decorators.http import require_POST
from django_q.tasks import async_task

from .forms import UploadForm, validate_app_icon, validate_game_file, validate_package_id
from .maintenance import purge_job
from .models import ConversionJob

log = logging.getLogger(__name__)


def home(request):
    """Self-hosted dashboard: every build on this machine, newest first."""
    jobs = ConversionJob.objects.filter(user=request.user)
    return render(request, "converter/home.html", {
        "jobs": jobs,
        "retention_days": settings.EXPORT_RETENTION_DAYS,
    })


def guide(request):
    """Public 'how to publish' guide: how to get a finished TwineForge build onto
    Steam, Google Play and itch.io. The home-page store logos deep-link to its
    sections (#steam / #google-play / #itch)."""
    return render(request, "converter/guide.html")


def _destination_build_spec(dest, picks):
    """Map a publishing destination (+ format picks for itch/gamejolt) to the
    low-level build flags. picks = dict(win_exe, win_zip, apk)."""
    win_exe = win_zip = win_installer = playstore = apk = False
    if dest == "test":
        win_exe = True
        apk = True
    elif dest in ("itch", "gamejolt"):
        win_exe = bool(picks.get("win_exe"))
        win_zip = bool(picks.get("win_zip"))
        apk = bool(picks.get("apk"))
    elif dest == "steam":
        pass  # target=windows below; _build_for_job forces the steamkit format
    elif dest == "googleplay":
        playstore = True  # signed .aab + companion .apk
    elif dest == "samsung":
        apk = True
    wants_windows = win_exe or win_zip or win_installer or dest == "steam"
    wants_android = apk or playstore
    target = "both" if (wants_windows and wants_android) else (
        "windows" if wants_windows else "android")
    return {
        "target_platform": target,
        "android_playstore": playstore,
        "win_portable_exe": win_exe,
        "win_portable_zip": win_zip,
        "win_installer": win_installer,
    }


def upload(request):
    """Accept a .html or .zip plus app metadata and queue the build."""
    if request.method == "POST":
        form = UploadForm(request.POST, request.FILES)
        if form.is_valid():
            dest = form.cleaned_data["destination"]
            spec = _destination_build_spec(dest, {
                "win_exe": form.cleaned_data["pick_win_exe"],
                "win_zip": form.cleaned_data["pick_win_zip"],
                "apk": form.cleaned_data["pick_apk"],
            })
            job = ConversionJob.objects.create(
                user=request.user,
                source_file=form.cleaned_data["game_file"],
                app_name=form.cleaned_data["app_name"],
                package_id=form.cleaned_data["package_id"],
                destination=dest,
                steam_app_id=form.cleaned_data["steam_app_id"],
                steam_depot_id=form.cleaned_data["steam_depot_id"],
                target_platform=spec["target_platform"],
                android_playstore=spec["android_playstore"],
                win_portable_exe=spec["win_portable_exe"],
                win_portable_zip=spec["win_portable_zip"],
                win_installer=spec["win_installer"],
                app_icon=form.cleaned_data.get("app_icon"),
                window_mode=form.cleaned_data["window_mode"],
                window_width=form.cleaned_data["window_width"],
                window_height=form.cleaned_data["window_height"],
                window_resizable=form.cleaned_data["window_resizable"],
                android_fullscreen=form.cleaned_data["android_fullscreen"],
                icon_style=form.cleaned_data["icon_style"],
                splash_mode=form.cleaned_data["splash_mode"],
                splash_image=form.cleaned_data.get("splash_image"),
            )
            _queue_build(job)
            messages.success(request, "Build queued.")
            return redirect("job_detail", job_id=job.id)
    else:
        form = UploadForm()
    return render(request, "converter/upload.html", {"form": form})


def _queue_build(job):
    """Dispatch the background build. Returns instantly; the qcluster worker
    (python manage.py qcluster) picks it up."""
    task_id = async_task("converter.tasks.build_apk_task", job_id=str(job.id))
    job.task_id = task_id or ""
    job.save(update_fields=["task_id", "updated_at"])
    return task_id


def job_detail(request, job_id):
    job = get_object_or_404(ConversionJob, pk=job_id, user=request.user)
    in_progress = job.status in (ConversionJob.Status.PENDING, ConversionJob.Status.PROCESSING)
    return render(request, "converter/job_detail.html", {"job": job, "in_progress": in_progress})


def signing_key(request):
    """The Android upload key used for Google Play (.aab) builds."""
    path = os.path.join(settings.ANDROID_KEYSTORE_DIR, f"{request.user.id}.jks")
    return render(request, "converter/signing_key.html", {
        "has_key": os.path.isfile(path),
        "profile": request.user.profile,
    })


@require_POST
def delete_job(request, job_id):
    job = get_object_or_404(ConversionJob, pk=job_id, user=request.user)
    if job.status in (ConversionJob.Status.PENDING, ConversionJob.Status.PROCESSING):
        messages.error(request, "That build is still running; delete it once it finishes.")
        return redirect("job_detail", job_id=job.id)
    name = job.app_name
    purge_job(job)
    messages.success(request, f"Deleted the build of \u201c{name}\u201d and its files.")
    return redirect("home")


def download_keystore(request):
    """Stream the user's Android upload keystore (never served via /media/).
    They must keep this file + its password to publish updates on Google Play."""
    path = os.path.join(settings.ANDROID_KEYSTORE_DIR, f"{request.user.id}.jks")
    if not os.path.isfile(path):
        raise Http404()
    return FileResponse(open(path, "rb"), as_attachment=True,
                        filename="twineforge-upload-key.jks")


# Downloadable build outputs: url kind -> (model field, fallback extension).
_DOWNLOAD_KINDS = {
    "apk": ("apk_file", ".apk"),
    "aab": ("aab_file", ".aab"),
    "exe": ("exe_file", ".exe"),
    "winzip": ("win_zip_file", ".zip"),
    "wininstaller": ("win_installer_file", ".exe"),
    "steamkit": ("steam_kit_file", ".zip"),
}


def download_build(request, job_id, kind):
    """Stream a finished build. Files are kept after download (self-hosted), so
    they can be fetched again until the build is deleted or pruned."""
    job = get_object_or_404(ConversionJob, pk=job_id, user=request.user)
    spec = _DOWNLOAD_KINDS.get(kind)
    if not spec:
        raise Http404()
    field_name, fallback_ext = spec
    field = getattr(job, field_name)
    if not field:
        raise Http404()
    try:
        path = field.path
    except (ValueError, SuspiciousOperation):
        raise Http404()
    if not os.path.exists(path):
        messages.error(request, "That file is no longer on disk. Start a new build if you need it again.")
        return redirect("job_detail", job_id=job.id)

    ext = os.path.splitext(field.name)[1] or fallback_ext
    download_name = f"{get_valid_filename(job.app_name) or 'app'}{ext}"
    return FileResponse(open(path, "rb"), as_attachment=True, filename=download_name)


def job_status(request, job_id):
    """Small JSON endpoint the job page (or any client) can poll. Download
    urls are null until (and unless) that file has been built."""
    job = get_object_or_404(ConversionJob, pk=job_id, user=request.user)

    def _dl(field, kind):
        return reverse("download_build", args=[job.id, kind]) if field else None

    return JsonResponse({
        "job_id": str(job.id),
        "status": job.status,
        "target": job.target_platform,
        "apk_url": _dl(job.apk_file, "apk"),
        "aab_url": _dl(job.aab_file, "aab"),
        "exe_url": _dl(job.exe_file, "exe"),
        "win_zip_url": _dl(job.win_zip_file, "winzip"),
        "win_installer_url": _dl(job.win_installer_file, "wininstaller"),
        "steam_kit_url": _dl(job.steam_kit_file, "steamkit"),
        "detail_url": reverse("job_detail", args=[job.id]),
    })


def trigger_build(request):
    """JSON build API (adapted from the provided snippet).

    POST multipart form:
        game_file   .html or .zip          (required)
        app_name    display name           (default "My Twine Game")
        package_id  e.g. com.twine.game    (default "com.twine.game")

    Returns the queued task id plus URLs to poll status and fetch the APK.

    Deliberate changes from the snippet:
      * CSRF protection is kept ON so a random website open in your browser
        can't submit builds to your local TwineForge. Send the csrftoken with
        the request; see the README for a curl example.
      * The file is stored on a ConversionJob (per-user, per-job directory)
        instead of a shared uploads/ folder, so the same status page, download
        link, and admin views cover API builds too.
    """
    if request.method != "POST" or not request.FILES.get("game_file"):
        return JsonResponse({"error": "POST a multipart form with a game_file (.html or .zip)."},
                            status=400)

    game_file = request.FILES["game_file"]
    app_name = request.POST.get("app_name", "My Twine Game").strip() or "My Twine Game"
    package_id = request.POST.get("package_id", "com.twine.game").strip() or "com.twine.game"
    target = request.POST.get("target_platform", ConversionJob.Target.ANDROID)
    if target not in ConversionJob.Target.values:
        return JsonResponse({"error": f"target_platform must be one of "
                                      f"{ConversionJob.Target.values}."}, status=400)
    icon = request.FILES.get("app_icon")

    win_mode = request.POST.get("window_mode", ConversionJob.WindowMode.WINDOWED)
    if win_mode not in ConversionJob.WindowMode.values:
        return JsonResponse({"error": f"window_mode must be one of "
                                      f"{ConversionJob.WindowMode.values}."}, status=400)

    def _int(name, default, lo, hi):
        try:
            return max(lo, min(int(request.POST.get(name, default)), hi))
        except (TypeError, ValueError):
            return default

    try:
        validate_game_file(game_file)
        validate_package_id(package_id)
        if icon:
            validate_app_icon(icon)
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=400)

    job = ConversionJob.objects.create(
        user=request.user,
        source_file=game_file,   # model storage namespaces it per user + job
        app_name=app_name[:80],
        package_id=package_id,
        destination=(request.POST.get("destination") if request.POST.get("destination") in ConversionJob.Destination.values else "test"),
        steam_app_id=request.POST.get("steam_app_id", "")[:20],
        steam_depot_id=request.POST.get("steam_depot_id", "")[:20],
        target_platform=target,
        app_icon=icon,
        window_mode=win_mode,
        window_width=_int("window_width", 1024, 320, 7680),
        window_height=_int("window_height", 720, 240, 4320),
        window_resizable=request.POST.get("window_resizable", "true").lower() in ("1", "true", "yes", "on"),
        win_portable_exe=request.POST.get("win_portable_exe", "true").lower() in ("1", "true", "yes", "on"),
        win_portable_zip=request.POST.get("win_portable_zip", "false").lower() in ("1", "true", "yes", "on"),
        win_installer=request.POST.get("win_installer", "false").lower() in ("1", "true", "yes", "on"),
        android_fullscreen=request.POST.get("android_fullscreen", "false").lower() in ("1", "true", "yes", "on"),
        android_playstore=request.POST.get("android_playstore", "false").lower() in ("1", "true", "yes", "on"),
        icon_style=(request.POST.get("icon_style") if request.POST.get("icon_style") in ConversionJob.IconStyle.values else "full"),
        splash_mode=(request.POST.get("splash_mode") if request.POST.get("splash_mode") in ConversionJob.SplashMode.values else "off"),
        splash_image=request.FILES.get("splash_image"),
    )
    task_id = _queue_build(job)

    return JsonResponse({
        "status": "queued",
        "task_id": task_id,
        "job_id": str(job.id),
        "target": job.target_platform,
        "status_url": reverse("job_status", args=[job.id]),
        "message": "Your app is in the build queue. Poll status_url; apk_url/exe_url appear when complete.",
    })
