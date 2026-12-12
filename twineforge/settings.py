"""
Django settings for TwineForge.

Values that matter for deployment are pulled from environment variables so the
same code runs unchanged on your laptop and on the Ubuntu server. See
.env.example for the full list. Never commit a real .env file.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env(key, default=None):
    return os.environ.get(key, default)


def env_bool(key, default=False):
    return env(key, str(default)).lower() in ("1", "true", "yes", "on")


# --- Data directory ----------------------------------------------------------
# Everything that must survive a container rebuild lives here (database, builds,
# signing keys, the generated secret key). Mount it as a Docker volume.
DATA_DIR = Path(env("TWINEFORGE_DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)


def _secret_key():
    """Use DJANGO_SECRET_KEY if given, else generate one once and keep it in DATA_DIR."""
    if env("DJANGO_SECRET_KEY"):
        return env("DJANGO_SECRET_KEY")
    path = DATA_DIR / "secret_key"
    if not path.exists():
        import secrets
        path.write_text(secrets.token_urlsafe(50))
        path.chmod(0o600)
    return path.read_text().strip()


# --- Core security -----------------------------------------------------------
SECRET_KEY = _secret_key()
DEBUG = env_bool("DJANGO_DEBUG", False)
# Self-hosted: reachable by whatever host/IP you point at it. There is no login,
# so restrict access with the published port binding instead (see README).
ALLOWED_HOSTS = [h.strip() for h in env("DJANGO_ALLOWED_HOSTS", "*").split(",") if h.strip()]
CSRF_TRUSTED_ORIGINS = [o.strip() for o in env("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]

# Only turn these on if you put TwineForge behind your own HTTPS reverse proxy.
if env_bool("BEHIND_HTTPS_PROXY", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# --- Applications ------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_q",
    "converter",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    # No login: every request is the single local owner account.
    "converter.middleware.LocalUserMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "twineforge.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "twineforge.wsgi.application"

# --- Database ----------------------------------------------------------------
# SQLite in DATA_DIR. The web and worker containers share it; WAL + a busy
# timeout keep them from tripping over each other.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA_DIR / "db.sqlite3",
        "OPTIONS": {
            "timeout": 30,
            "transaction_mode": "IMMEDIATE",
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
        },
    }
}

# --- I18N --------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# --- Static & media ----------------------------------------------------------
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"  # filled by collectstatic at image build
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# Uploads and finished builds. Never served directly; downloads go through a view.
MEDIA_URL = "/media/"
MEDIA_ROOT = env("DJANGO_MEDIA_ROOT", str(DATA_DIR / "media"))

FILE_UPLOAD_PERMISSIONS = 0o644
FILE_UPLOAD_DIRECTORY_PERMISSIONS = 0o755

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Upload limits -----------------------------------------------------------
# Reject oversized uploads (checked in forms.validate_game_file). Big media-heavy
# games are fine. Behind a reverse proxy, raise its body-size limit to match.
MAX_UPLOAD_BYTES = int(env("MAX_UPLOAD_BYTES", str(800 * 1024 * 1024)))  # 800 MB
# Only *non-file* POST data is held in memory; keep this modest and independent of
# the file size limit - uploaded files stream to disk, they don't count here.
DATA_UPLOAD_MAX_MEMORY_SIZE = int(env("DATA_UPLOAD_MAX_MEMORY_SIZE", str(25 * 1024 * 1024)))
# CRITICAL: large uploads spill to a temp file - it MUST be on real disk, not the
# RAM-backed /tmp tmpfs (default), or a big upload exhausts memory and crashes the
# worker. Point it at the same on-disk area as builds.
FILE_UPLOAD_TEMP_DIR = env("FILE_UPLOAD_TEMP_DIR", "/var/tmp/twineforge-uploads")
# A single exported story page, or a zip of the whole game (html + assets).
ALLOWED_UPLOAD_EXTENSIONS = {".html", ".htm", ".zip"}

# --- Conversion pipeline -----------------------------------------------------
# Hard ceiling so a stuck build can't pin the worker forever.
BUILD_TIMEOUT_SECONDS = int(env("BUILD_TIMEOUT_SECONDS", "1800"))  # 30 min (first Cordova build is slow)

# How the final packaging step runs (see converter/tasks.py):
#   "cordova"   -> real APK via Apache Cordova + Android SDK (production)
#   "dev-stub"  -> zips the prepared web app into a clearly-labelled placeholder
#                  so the whole flow can be exercised without the Android toolchain
APK_BUILD_MODE = env("APK_BUILD_MODE", "cordova")
CORDOVA_BIN = env("CORDOVA_BIN", "cordova")

# Per-user Android signing keystores for Play Store bundles (.aab). Kept OUTSIDE
# MEDIA_ROOT so nginx never serves them; downloaded only via an authed view.
ANDROID_KEYSTORE_DIR = env("ANDROID_KEYSTORE_DIR", str(DATA_DIR / "keystores"))

# Windows packaging via a prebuilt NW.js runtime (no compiler needed):
#   "nwjs"      -> a standalone desktop app: the game dropped into the NW.js
#                  runtime, delivered as a .zip (extract, run <App>.exe).
#   "dev-stub"  -> clearly-labelled placeholder zip (no runtime needed).
EXE_BUILD_MODE = env("EXE_BUILD_MODE", "nwjs")
# The extracted NW.js win-x64 runtime directory (contains nw.exe). See README.
NWJS_RUNTIME_DIR = env("NWJS_RUNTIME_DIR", "/opt/runtimes/nwjs-win-x64")
# NSIS compiler (`apt install nsis`) - wraps the app into one self-running .exe.
MAKENSIS_BIN = env("MAKENSIS_BIN", "makensis")

# Builds stage hundreds of MB (NW.js runtime); keep the work dir on real disk,
# NOT the small /tmp tmpfs, and on the SAME filesystem as the runtime so the
# runtime can be hard-linked in (near-zero cost) instead of copied.
BUILD_WORK_DIR = env("BUILD_WORK_DIR", "/var/tmp/twineforge-builds")

# App-icon upload (optional, applies to both APK and EXE). PNG keeps alpha.
ALLOWED_ICON_EXTENSIONS = {".png"}
MAX_ICON_BYTES = int(env("MAX_ICON_BYTES", str(2 * 1024 * 1024)))  # 2 MB

# Zip-upload safety limits (guards against zip bombs / absurd archives)
MAX_ZIP_MEMBERS = int(env("MAX_ZIP_MEMBERS", "20000"))
MAX_UNPACKED_BYTES = int(env("MAX_UNPACKED_BYTES", str(2 * 1024 * 1024 * 1024)))  # 2 GB

# --- Background queue (django-q2) ---------------------------------------------
# ORM broker: no Redis needed, the database is the queue. Run the worker with:
#   python manage.py qcluster
Q_CLUSTER = {
    "name": "twineforge",
    "workers": int(env("QCLUSTER_WORKERS", "1")),
    "recycle": 50,
    "timeout": BUILD_TIMEOUT_SECONDS,
    "retry": BUILD_TIMEOUT_SECONDS + 120,  # must exceed timeout
    "max_attempts": 1,
    "orm": "default",
    # QCLUSTER_SYNC=1 runs tasks inline (no worker process) - dev/tests only.
    "sync": env_bool("QCLUSTER_SYNC", False),
}

# --- Build retention -----------------------------------------------------------
# Finished builds are kept (and can be downloaded again) until you delete them
# on the Builds page. A daily sweep also removes builds older than this many
# days; set 0 to keep them forever.
EXPORT_RETENTION_DAYS = int(env("EXPORT_RETENTION_DAYS", "30"))
