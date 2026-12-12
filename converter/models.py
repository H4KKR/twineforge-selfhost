import uuid

from django.conf import settings
from django.contrib.auth.models import User
from django.db import models


class Profile(models.Model):
    """Per-user settings. Created automatically for every new user."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")
    # Password for this user's persistent Android upload keystore (auto-generated).
    keystore_password = models.CharField(max_length=64, blank=True, default="")

    def __str__(self):
        return f"Profile<{self.user.username}>"


def upload_path(instance, filename):
    # Namespace uploads per user and per job so filenames can never collide or
    # traverse out of MEDIA_ROOT.
    return f"uploads/{instance.user_id}/{instance.id}/{filename}"


class ConversionJob(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"

    class Target(models.TextChoices):
        ANDROID = "android", "Android (.apk)"
        WINDOWS = "windows", "Windows (.exe)"
        BOTH = "both", "Both (.apk + .exe)"

    class WindowMode(models.TextChoices):
        WINDOWED = "windowed", "Windowed"
        FULLSCREEN = "fullscreen", "Fullscreen"
        KIOSK = "kiosk", "Kiosk (locked fullscreen)"

    class IconStyle(models.TextChoices):
        FULL = "full", "Full square"
        ADAPTIVE = "adaptive", "Adaptive (rounded)"

    class SplashMode(models.TextChoices):
        OFF = "off", "None (default)"
        LOGO = "logo", "Use the app icon"
        CUSTOM = "custom", "Custom image"

    class Destination(models.TextChoices):
        TEST = "test", "Quick test"
        ITCH = "itch", "itch.io"
        STEAM = "steam", "Steam"
        GOOGLEPLAY = "googleplay", "Google Play"
        SAMSUNG = "samsung", "Samsung Galaxy Store"
        GAMEJOLT = "gamejolt", "GameJolt"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="jobs")
    source_file = models.FileField(upload_to=upload_path)
    apk_file = models.FileField(upload_to=upload_path, null=True, blank=True)
    aab_file = models.FileField(upload_to=upload_path, null=True, blank=True)  # signed Play Store bundle
    exe_file = models.FileField(upload_to=upload_path, null=True, blank=True)  # self-running single .exe
    win_zip_file = models.FileField(upload_to=upload_path, null=True, blank=True)       # portable app folder .zip
    win_installer_file = models.FileField(upload_to=upload_path, null=True, blank=True)  # NSIS installer .exe
    steam_kit_file = models.FileField(upload_to=upload_path, null=True, blank=True)      # SteamPipe upload kit .zip

    # Optional custom app icon (PNG). Applied to whichever targets are built.
    app_icon = models.FileField(upload_to=upload_path, null=True, blank=True)

    # Where the creator is publishing this build. Drives the format preset at
    # upload time and the post-build coaching shown on the job page.
    destination = models.CharField(max_length=12, choices=Destination.choices, default=Destination.TEST)
    # Optional SteamPipe identifiers, baked into the generated Steam upload kit.
    steam_app_id = models.CharField(max_length=20, blank=True, default="")
    steam_depot_id = models.CharField(max_length=20, blank=True, default="")

    # Which output(s) to build (computed from the destination + format picks).
    target_platform = models.CharField(max_length=8, choices=Target.choices, default=Target.ANDROID)

    # Windows (.exe) window options - how the desktop app opens (ignored for .apk).
    window_mode = models.CharField(max_length=12, choices=WindowMode.choices, default=WindowMode.WINDOWED)
    window_width = models.PositiveIntegerField(default=1024)
    window_height = models.PositiveIntegerField(default=720)
    window_resizable = models.BooleanField(default=True)

    # Which Windows download format(s) to produce. Independent (any combination;
    # at least one when Windows is a target): exe = the self-running single file;
    # zip = the raw app folder (best for Steam / itch.io); installer = a classic
    # setup .exe with Start Menu shortcut + uninstaller.
    win_portable_exe = models.BooleanField(default=True)
    win_portable_zip = models.BooleanField(default=False)
    win_installer = models.BooleanField(default=False)

    # Android (.apk) display: hide the status + navigation bars (immersive fullscreen).
    android_fullscreen = models.BooleanField(default=False)
    # Build a signed release .aab for Google Play instead of a debug .apk.
    android_playstore = models.BooleanField(default=False)
    # Android launcher icon style + optional launch (splash) screen.
    icon_style = models.CharField(max_length=10, choices=IconStyle.choices, default=IconStyle.FULL)
    splash_mode = models.CharField(max_length=10, choices=SplashMode.choices, default=SplashMode.OFF)
    splash_image = models.FileField(upload_to=upload_path, null=True, blank=True)

    # Android packaging metadata (validated in forms.py before it reaches the build)
    app_name = models.CharField(max_length=80, default="My Twine Game")
    package_id = models.CharField(max_length=150, default="com.twine.game")

    # django-q task id, so the queue entry can be traced
    task_id = models.CharField(max_length=64, blank=True, default="")

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    log = models.TextField(blank=True, default="")

    # Which outputs were successfully produced (CSV of apk/aab/exe/winzip/
    # wininstaller/steamkit). Recorded at build time so the job page stays coherent
    # even if the files are later removed from disk.
    built_outputs = models.CharField(max_length=64, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Job<{self.id}> {self.status}"

    @property
    def wants_android(self):
        return self.target_platform in (self.Target.ANDROID, self.Target.BOTH)

    @property
    def wants_windows(self):
        return self.target_platform in (self.Target.WINDOWS, self.Target.BOTH)

    @property
    def built_list(self):
        return [x for x in self.built_outputs.split(",") if x]

    @property
    def built_apk(self):
        return "apk" in self.built_list

    @property
    def built_aab(self):
        return "aab" in self.built_list

    @property
    def built_exe(self):
        return "exe" in self.built_list

    @property
    def built_winzip(self):
        return "winzip" in self.built_list

    @property
    def built_wininstaller(self):
        return "wininstaller" in self.built_list

    @property
    def built_steamkit(self):
        return "steamkit" in self.built_list

    @property
    def all_collected(self):
        """A finished build whose produced files have all been downloaded and
        removed - nothing left to host."""
        return bool(self.status == self.Status.COMPLETE and self.built_outputs
                    and not self.apk_file and not self.aab_file and not self.exe_file
                    and not self.win_zip_file and not self.win_installer_file
                    and not self.steam_kit_file)
