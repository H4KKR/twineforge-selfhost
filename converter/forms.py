import os
import re

from django import forms
from django.conf import settings

PACKAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


def validate_game_file(f):
    """Shared by the web form and the JSON API."""
    if f.size > settings.MAX_UPLOAD_BYTES:
        limit_mb = settings.MAX_UPLOAD_BYTES // (1024 * 1024)
        raise forms.ValidationError(f"That file is too big. The limit is {limit_mb} MB.")
    ext = os.path.splitext(f.name)[1].lower()
    if ext not in settings.ALLOWED_UPLOAD_EXTENSIONS:
        raise forms.ValidationError(
            "Upload a single exported .html story, or a .zip containing your "
            "game (index.html plus assets)."
        )
    return f


def validate_package_id(value):
    if not PACKAGE_ID_RE.match(value):
        raise forms.ValidationError(
            "Use a reverse-domain id like com.example.mygame, lowercase letters, "
            "digits and underscores, with at least two dot-separated parts."
        )
    return value


def validate_app_icon(f):
    """Shared icon validation (web form + API)."""
    if f.size > settings.MAX_ICON_BYTES:
        limit_mb = settings.MAX_ICON_BYTES // (1024 * 1024)
        raise forms.ValidationError(f"That icon is too big. The limit is {limit_mb} MB.")
    ext = os.path.splitext(f.name)[1].lower()
    if ext not in settings.ALLOWED_ICON_EXTENSIONS:
        raise forms.ValidationError("The app icon must be a .png file.")
    return f


# Imported here to avoid a models import at module load in forms; the choices are
# stable strings so we mirror them for the form's radio widget.
TARGET_CHOICES = [
    ("android", "Android (.apk)"),
    ("windows", "Windows (.exe)"),
    ("both", "Both (.apk + .exe)"),
]

WINDOW_MODE_CHOICES = [
    ("windowed", "Windowed (opens in a resizable window)"),
    ("fullscreen", "Fullscreen (fills the screen, exitable)"),
    ("kiosk", "Kiosk (locked fullscreen, no exit/minimise)"),
]

ICON_STYLE_CHOICES = [
    ("full", "Full square (your whole image)"),
    ("adaptive", "Adaptive (modern rounded/masked)"),
]

SPLASH_MODE_CHOICES = [
    ("off", "None (no custom launch screen)"),
    ("logo", "Use the app icon"),
    ("custom", "Custom image"),
]


class UploadForm(forms.Form):
    game_file = forms.FileField(
        label="Your game",
        help_text="A single exported .html, or a .zip of your whole game folder.",
        validators=[validate_game_file],
        widget=forms.ClearableFileInput(attrs={"accept": ".html,.htm,.zip"}),
    )
    destination = forms.ChoiceField(
        label="Where are you publishing?",
        choices=[
            ("test", "Quick test"),
            ("itch", "itch.io"),
            ("steam", "Steam"),
            ("googleplay", "Google Play"),
            ("samsung", "Samsung Galaxy Store"),
            ("gamejolt", "GameJolt"),
        ],
        initial="test",
        widget=forms.RadioSelect,
    )
    app_name = forms.CharField(
        label="App name",
        max_length=80,
        initial="My Twine Game",
        help_text="Shown under the icon / in the window title.",
        widget=forms.TextInput(attrs={"placeholder": "My Twine Game"}),
    )
    package_id = forms.CharField(
        label="Package id",
        max_length=150,
        initial="com.twine.game",
        help_text="Android's unique id, e.g. com.yourname.yourgame.",
        validators=[validate_package_id],
        widget=forms.TextInput(attrs={"placeholder": "com.yourname.yourgame"}),
    )
    # Format picks for the itch.io / GameJolt tabs (any combination).
    pick_win_exe = forms.BooleanField(
        label="Windows: self-running app (.exe)", required=False, initial=True)
    pick_win_zip = forms.BooleanField(
        label="Windows: portable folder (.zip)", required=False, initial=False)
    pick_apk = forms.BooleanField(
        label="Android app (.apk)", required=False, initial=False)
    # Optional SteamPipe ids for the Steam upload kit.
    steam_app_id = forms.CharField(
        label="Steam App ID (optional)", max_length=20, required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 480 (fill later if unknown)"}))
    steam_depot_id = forms.CharField(
        label="Steam Depot ID (optional)", max_length=20, required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 481"}))
    android_fullscreen = forms.BooleanField(
        label="Fullscreen: hide the status & navigation bars",
        required=False, initial=False,
    )
    app_icon = forms.FileField(
        label="App icon (optional)",
        required=False,
        help_text="A square .png used as the app icon and window icon.",
        validators=[validate_app_icon],
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,.png"}),
    )
    # --- Windows app window options (ignored for Android) ---
    window_mode = forms.ChoiceField(
        label="Window mode",
        choices=WINDOW_MODE_CHOICES,
        initial="fullscreen",
        required=False,
        widget=forms.RadioSelect,
    )
    window_width = forms.IntegerField(
        label="Width (px)",
        min_value=320, max_value=7680, initial=1024, required=False,
        widget=forms.NumberInput(attrs={"step": 1}),
    )
    window_height = forms.IntegerField(
        label="Height (px)",
        min_value=240, max_value=4320, initial=720, required=False,
        widget=forms.NumberInput(attrs={"step": 1}),
    )
    window_resizable = forms.BooleanField(
        label="Let players resize the window",
        required=False, initial=True,
    )
    # --- Android icon style + splash (ignored for Windows) ---
    icon_style = forms.ChoiceField(
        label="Android icon style",
        choices=ICON_STYLE_CHOICES, initial="full", required=False,
        widget=forms.RadioSelect,
    )
    splash_mode = forms.ChoiceField(
        label="Android launch (splash) screen",
        choices=SPLASH_MODE_CHOICES, initial="off", required=False,
        widget=forms.RadioSelect,
    )
    splash_image = forms.FileField(
        label="Splash image (.png)",
        required=False,
        help_text="Shown briefly, centred, when the app launches.",
        validators=[validate_app_icon],
        widget=forms.ClearableFileInput(attrs={"accept": "image/png,.png"}),
    )

    def clean_app_name(self):
        name = "".join(ch for ch in self.cleaned_data["app_name"] if ch.isprintable()).strip()
        if not name:
            raise forms.ValidationError("Give your app a name.")
        return name

    def clean_window_mode(self):
        return self.cleaned_data.get("window_mode") or "fullscreen"

    def clean_window_width(self):
        return self.cleaned_data.get("window_width") or 1024

    def clean_window_height(self):
        return self.cleaned_data.get("window_height") or 720

    def clean_icon_style(self):
        return self.cleaned_data.get("icon_style") or "full"

    def clean_splash_mode(self):
        return self.cleaned_data.get("splash_mode") or "off"

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("splash_mode")
        if mode == "custom" and not cleaned.get("splash_image"):
            self.add_error("splash_image",
                           "Upload a .png for the splash, or pick a different splash option.")
        if mode == "logo" and not cleaned.get("app_icon"):
            self.add_error("splash_mode",
                           "Upload an app icon to use as the splash, or choose 'Custom image'.")
        # itch.io / GameJolt need at least one format picked.
        if cleaned.get("destination") in ("itch", "gamejolt") and not (
            cleaned.get("pick_win_exe") or cleaned.get("pick_win_zip") or cleaned.get("pick_apk")
        ):
            self.add_error("pick_win_exe",
                           "Pick at least one format (Windows .exe, Windows .zip, or Android .apk).")
        return cleaned
