"""
Background APK build task, dispatched with django_q.tasks.async_task.

Pipeline for one job:

  1. Resolve + verify the uploaded file (must live under MEDIA_ROOT).
  2. Stage a `www/` directory:
       .html  -> becomes www/index.html
       .zip   -> safely extracted (zip-slip + zip-bomb guarded); must contain an
                 index.html, or exactly one .html file which is renamed to index.html.
  4. Package:
       APK_BUILD_MODE="cordova"   real APK via Apache Cordova + Android SDK
       APK_BUILD_MODE="dev-stub"  clearly-labelled placeholder (dev machines only)
  5. Store the APK on the job (served as the download on the job page) and also
     copy it to MEDIA_ROOT/apks/<job_id>.apk.

All external commands run as ARGUMENT LISTS with no shell, under a timeout, with
stdout/stderr captured into the job log. User-controlled strings (filenames,
app name) are argv entries or escaped text - never interpolated into a shell.
The package id is regex-validated at the form/API boundary AND re-checked here.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from django.conf import settings
from django.core.files import File

from .models import ConversionJob

PACKAGE_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

# Injected into the Windows build's index.html ONLY for kiosk mode. NW.js's
# `fullscreen`/`kiosk` flags on Windows only use the WORK AREA (screen minus the
# taskbar), so the taskbar stays visible. The reliable fix is to size a borderless
# (frame:false) window to the FULL physical screen bounds and keep it on top -
# classic "borderless fullscreen". We also call enterKioskMode() for the input
# lock, and re-assert the bounds a few times in case NW.js snaps back to the work
# area. No-op anywhere `nw` is absent (e.g. the Android WebView).
_KIOSK_ENFORCER = """
<!-- TwineForge kiosk enforcer (Windows) -->
<script id="twineforge-kiosk">
(function () {
  function nwKiosk() {
    try { if (typeof nw !== 'undefined' && nw.Window) { nw.Window.get().enterKioskMode(); } } catch (e) {}
  }
  function realFullscreen() {
    // HTML5 fullscreen is Chromium's TRUE fullscreen and covers the Windows
    // taskbar (NW.js's own kiosk/fullscreen can leave it visible). The browser
    // needs a user gesture the first time, so this is also bound to first input.
    try {
      if (!document.fullscreenElement && !document.webkitFullscreenElement) {
        var el = document.documentElement;
        var req = el.requestFullscreen || el.webkitRequestFullscreen;
        if (req) { req.call(el); }
      }
    } catch (e) {}
  }
  function enforce() { nwKiosk(); realFullscreen(); }
  // Try at startup (Chromium's --kiosk arg should already be fullscreen)...
  if (document.readyState === 'complete') { enforce(); }
  else { window.addEventListener('load', enforce); }
  // ...and guarantee true fullscreen on the very first user interaction.
  ['pointerdown', 'mousedown', 'keydown', 'touchstart', 'click'].forEach(function (ev) {
    window.addEventListener(ev, enforce, true);
  });
  // Re-assert if we ever drop out of fullscreen.
  document.addEventListener('fullscreenchange', function () {
    if (!document.fullscreenElement) { setTimeout(realFullscreen, 60); }
  });
})();
</script>
"""


class BuildError(Exception):
    """A build failure with a user-visible explanation."""


# --------------------------------------------------------------------------- #
#  Staging helpers
# --------------------------------------------------------------------------- #

def _assert_under_media_root(path: Path) -> Path:
    media_root = Path(settings.MEDIA_ROOT).resolve()
    resolved = path.resolve()
    if media_root != resolved and media_root not in resolved.parents:
        raise BuildError("Refusing to process a file outside MEDIA_ROOT.")
    if not resolved.is_file():
        raise BuildError(f"Source file is missing: {resolved}")
    return resolved


def _safe_extract_zip(zip_path: Path, dest: Path, log: list[str]) -> None:
    """Extract with defenses: no absolute paths, no '..', member/size caps,
    and per-file byte counting so a lying zip header can't smuggle a bomb."""
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > settings.MAX_ZIP_MEMBERS:
            raise BuildError(f"Zip has too many files (>{settings.MAX_ZIP_MEMBERS}).")

        declared = sum(i.file_size for i in infos)
        if declared > settings.MAX_UNPACKED_BYTES:
            raise BuildError("Zip unpacks too large "
                             f"(limit {settings.MAX_UNPACKED_BYTES // (1024*1024)} MB).")

        written_total = 0
        for info in infos:
            name = info.filename
            parts = Path(name)
            if parts.is_absolute() or ".." in parts.parts:
                raise BuildError(f"Unsafe path in zip: {name!r}")

            target = (dest / parts).resolve()
            if dest != target and dest not in target.parents:
                raise BuildError(f"Unsafe path in zip: {name!r}")

            if name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    written_total += len(chunk)
                    if written_total > settings.MAX_UNPACKED_BYTES:
                        raise BuildError("Zip unpacked past the size limit - aborted.")
                    out.write(chunk)
        log.append(f"extracted {len(infos)} entries, {written_total} bytes")


def _stage_www(source: Path, is_zip: bool, work: Path, log: list[str]) -> Path:
    """Produce work/www with an index.html entry point."""
    www = work / "www"
    www.mkdir(parents=True, exist_ok=True)

    if not is_zip:
        shutil.copyfile(source, www / "index.html")
        log.append(f"staged single html as index.html ({source.name})")
        return www

    _safe_extract_zip(source, www, log)

    # Common case: everything zipped inside one top-level folder - unwrap it.
    entries = [p for p in www.iterdir()]
    if len(entries) == 1 and entries[0].is_dir():
        inner = entries[0]
        for child in inner.iterdir():
            shutil.move(str(child), str(www / child.name))
        inner.rmdir()
        log.append(f"unwrapped top-level folder {inner.name!r}")

    if (www / "index.html").is_file():
        return www

    html_files = sorted(www.rglob("*.html")) + sorted(www.rglob("*.htm"))
    if len(html_files) == 1:
        shutil.copyfile(html_files[0], www / "index.html")
        log.append(f"renamed {html_files[0].relative_to(www)} -> index.html")
        return www

    raise BuildError(
        "Couldn't find the game's entry point. Include an index.html in your zip, "
        "or zip exactly one .html file alongside your assets."
    )


def _insert_before_body(index: Path, snippet: str) -> None:
    """Insert an HTML snippet just before </body> (or append if there's none)."""
    text = index.read_text(encoding="utf-8", errors="replace")
    at = text.lower().rfind("</body>")
    if at == -1:
        text = text + snippet
    else:
        text = text[:at] + snippet + text[at:]
    index.write_text(text, encoding="utf-8")


def _run(cmd: list[str], cwd: Path, log: list[str]) -> None:
    log.append(f"$ {' '.join(cmd)}")
    completed = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=settings.BUILD_TIMEOUT_SECONDS,
        check=False,  # never through a shell; argv only
    )
    if completed.stdout:
        log.append(completed.stdout.strip())
    if completed.stderr:
        log.append("[stderr] " + completed.stderr.strip())
    if completed.returncode != 0:
        raise BuildError(f"Command failed (exit {completed.returncode}): {cmd[0]}")


def _ensure_keystore(user) -> dict:
    """Return this user's persistent Android upload keystore, generating it once
    (with keytool) if needed. Kept outside MEDIA_ROOT; reused for every build so
    Play accepts their updates (same upload key)."""
    ksdir = Path(settings.ANDROID_KEYSTORE_DIR)
    ksdir.mkdir(parents=True, exist_ok=True)
    path = ksdir / f"{user.id}.jks"
    profile = user.profile
    if path.is_file() and profile.keystore_password:
        return {"path": path, "alias": "upload", "password": profile.keystore_password}

    import secrets
    pw = secrets.token_urlsafe(18)
    java_home = os.environ.get("JAVA_HOME")
    keytool = str(Path(java_home) / "bin" / "keytool") if java_home else (shutil.which("keytool") or "keytool")
    dname = f"CN=TwineForge user {user.id}, O=TwineForge, C=US"
    completed = subprocess.run(
        [keytool, "-genkeypair", "-v", "-keystore", str(path), "-alias", "upload",
         "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
         "-storepass", pw, "-keypass", pw, "-dname", dname],
        capture_output=True, text=True, timeout=180, check=False)
    if completed.returncode != 0 or not path.is_file():
        raise BuildError("Could not create the signing key (keytool). "
                         f"{(completed.stderr or '').strip()[:200]}")
    profile.keystore_password = pw
    profile.save(update_fields=["keystore_password"])
    log_ok = f"generated upload keystore for user {user.id}"  # noqa: F841 (kept for clarity)
    return {"path": path, "alias": "upload", "password": pw}


def _write_build_json(app_dir: Path, keystore: dict) -> None:
    cfg = {"android": {"release": {
        "keystore": str(keystore["path"]),
        "storePassword": keystore["password"],
        "alias": keystore["alias"],
        "password": keystore["password"],
        "keystoreType": "jks",
    }}}
    (app_dir / "build.json").write_text(json.dumps(cfg), encoding="utf-8")


def _package_cordova(www: Path, app_name: str, package_id: str,
                     work: Path, log: list[str], icon_path: Path | None = None,
                     fullscreen: bool = False, icon_style: str = "full",
                     splash_path: Path | None = None,
                     playstore: bool = False, keystore: dict | None = None) -> dict[str, Path]:
    """Wrap www/ in a Cordova Android project and build the Android artifact(s).

    Returns a dict of the artifacts produced: ``{"apk": ...}`` for a normal
    installable build, or ``{"aab": ..., "apk": ...}`` for a Google Play export
    (the store bundle plus a companion sideloadable APK).

    Requires on the server: Node.js + cordova, JDK 17, Android SDK
    (ANDROID_HOME set, platform + build-tools installed), Gradle.
    See the README's 'Ubuntu from scratch' section.
    """
    cordova = settings.CORDOVA_BIN
    if shutil.which(cordova) is None:
        raise BuildError(
            f"'{cordova}' not found on PATH. Install the Android toolchain "
            "(see README: Ubuntu from scratch) or set APK_BUILD_MODE=dev-stub "
            "for local development."
        )
    if not os.environ.get("ANDROID_HOME") and not os.environ.get("ANDROID_SDK_ROOT"):
        raise BuildError("ANDROID_HOME is not set for the worker process - "
                         "the Android SDK is required to build APKs.")

    app_dir = work / "app"
    # app name / package id are argv entries - no shell, no interpolation.
    _run([cordova, "create", str(app_dir), package_id, app_name], cwd=work, log=log)

    # Replace the template web app with the staged game.
    shutil.rmtree(app_dir / "www", ignore_errors=True)
    shutil.copytree(www, app_dir / "www")

    # Immersive fullscreen (hide status + navigation bars) is a config.xml
    # preference - set it before the platform is prepared.
    if fullscreen:
        _set_cordova_preference(app_dir, "Fullscreen", "true", log)

    _run([cordova, "platform", "add", "android"], cwd=app_dir, log=log)
    _run([cordova, "prepare", "android"], cwd=app_dir, log=log)

    # Overwrite icons/splash AFTER the last prepare (so it can't reset them) and
    # BEFORE compile - then compile only (never re-prepares).
    if icon_path is not None:
        _apply_android_icon(app_dir, icon_path, log, style=icon_style)
    if splash_path is not None:
        _apply_android_splash(app_dir, splash_path, log)

    outputs = app_dir / "platforms" / "android" / "app" / "build" / "outputs"

    if playstore:
        # Google Play export: the signed release bundle (.aab) to upload, PLUS an
        # installable debug .apk so the developer can sideload and test the very
        # same game before submitting it.
        if not keystore:
            raise BuildError("Play Store build requires a signing keystore.")
        _write_build_json(app_dir, keystore)
        _run([cordova, "compile", "android", "--release", "--buildConfig=build.json",
              "--", "--packageType=bundle"], cwd=app_dir, log=log)
        aabs = glob.glob(str(outputs / "**" / "*.aab"), recursive=True)
        if not aabs:
            raise BuildError("Release build produced no .aab bundle.")
        aab = Path(sorted(aabs)[0])
        log.append(f"built signed Play bundle {aab.name} ({aab.stat().st_size} bytes)")

        # Companion installable APK (debug-signed) for sideloading / testing.
        _run([cordova, "compile", "android"], cwd=app_dir, log=log)
        apks = glob.glob(str(outputs / "apk" / "**" / "*.apk"), recursive=True)
        if not apks:
            raise BuildError("Release bundle built, but no companion test .apk was produced.")
        apk = Path(sorted(apks)[0])
        log.append(f"built companion test APK {apk.name} ({apk.stat().st_size} bytes)")
        return {"aab": aab, "apk": apk}

    # Debug build: signed with the debug key, directly installable for testing.
    _run([cordova, "compile", "android"], cwd=app_dir, log=log)
    apks = glob.glob(str(outputs / "**" / "*.apk"), recursive=True)
    if not apks:
        raise BuildError("Cordova reported success but produced no .apk.")
    apk = Path(sorted(apks)[0])
    log.append(f"built {apk.name} ({apk.stat().st_size} bytes)")
    return {"apk": apk}


def _package_dev_stub(www: Path, app_name: str, package_id: str,
                      work: Path, log: list[str]) -> Path:
    """DEV ONLY: zip the staged web app into a file named .apk so the whole
    upload -> queue -> download flow can be exercised without the Android SDK.
    The archive is loudly labelled as not installable."""
    stub = work / "output.apk"
    note = work / "NOT-A-REAL-APK.txt"
    note.write_text(
        "TwineForge DEV-STUB build.\n"
        f"app_name:   {app_name}\npackage_id: {package_id}\n"
        "This archive contains the prepared web app but is NOT an installable\n"
        "Android package. Set APK_BUILD_MODE=cordova on a server with the\n"
        "Android toolchain to produce real APKs.\n"
    )
    with zipfile.ZipFile(stub, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(note, "NOT-A-REAL-APK.txt")
        for path in www.rglob("*"):
            if path.is_file():
                zf.write(path, str(Path("www") / path.relative_to(www)))
    log.append("dev-stub package written (NOT an installable APK)")
    return stub


def _set_cordova_preference(app_dir: Path, name: str, value: str, log: list[str]) -> None:
    """Set/replace a <preference> in config.xml (before the platform is prepared)."""
    config = app_dir / "config.xml"
    try:
        text = config.read_text(encoding="utf-8")
        pref = f'<preference name="{name}" value="{value}" />'
        if re.search(rf'<preference\s+name="{re.escape(name)}"', text):
            text = re.sub(rf'<preference\s+name="{re.escape(name)}"[^>]*/>', pref, text)
        elif "</widget>" in text:
            text = text.replace("</widget>", f"    {pref}\n</widget>")
        else:
            return
        config.write_text(text, encoding="utf-8")
        log.append(f"android preference {name}={value}")
    except OSError as exc:
        log.append(f"[warn] could not set preference {name}: {exc}")


def _android_res_dir(app_dir: Path) -> Path | None:
    for cand in (app_dir / "platforms" / "android" / "app" / "src" / "main" / "res",
                 app_dir / "platforms" / "android" / "res"):
        if cand.is_dir():
            return cand
    return None


def _icon_bg_color(src) -> tuple:
    """A solid adaptive-icon background: the icon's own corner colour if opaque,
    else white."""
    try:
        px = src.getpixel((1, 1))
        if isinstance(px, (tuple, list)) and len(px) >= 4 and px[3] > 200:
            return (px[0], px[1], px[2], 255)
    except Exception:
        pass
    return (255, 255, 255, 255)


def _apply_android_icon(app_dir: Path, icon_path: Path, log: list[str], style: str = "full") -> None:
    """Apply the user's PNG as the Android launcher icon (after `cordova prepare`,
    before `cordova compile`).

      style="full"     -> overwrite the legacy square icons and drop the adaptive
                          definitions, so the whole image shows on every version.
      style="adaptive" -> keep Android's adaptive (rounded/masked) icon, using the
                          image as the foreground on a solid background.
    """
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover
        log.append(f"[warn] Pillow unavailable - android icon not applied: {exc}")
        return
    res = _android_res_dir(app_dir)
    if res is None:
        log.append("[warn] android res/ not found - icon not applied")
        return
    try:
        src = Image.open(icon_path).convert("RGBA")
    except Exception as exc:
        log.append(f"[warn] could not read icon image - icon not applied: {exc}")
        return

    densities = {"ldpi": 36, "mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
    # Legacy square icons - used on Android < 8, and everywhere in "full" style.
    n = 0
    for dens, sz in densities.items():
        d = res / f"mipmap-{dens}"
        if not d.is_dir():
            continue
        legacy = src.resize((sz, sz), Image.LANCZOS)
        for name in ("ic_launcher.png", "ic_launcher_round.png"):
            legacy.save(d / name, "PNG")
            n += 1

    if style == "adaptive":
        bg = _icon_bg_color(src)
        for dens, sz in densities.items():
            v26 = res / f"mipmap-{dens}-v26"
            if not v26.is_dir():
                continue
            fsz = round(sz * 108 / 48)  # adaptive icons are 108dp
            fg = Image.new("RGBA", (fsz, fsz), (0, 0, 0, 0))
            logo = src.resize((round(fsz * 0.72), round(fsz * 0.72)), Image.LANCZOS)
            off = (fsz - logo.width) // 2
            fg.paste(logo, (off, off), logo)
            fg.save(v26 / "ic_launcher_foreground.png", "PNG")
            fg.save(v26 / "ic_launcher_monochrome.png", "PNG")  # themed-icon (API 33+)
            Image.new("RGBA", (fsz, fsz), bg).save(v26 / "ic_launcher_background.png", "PNG")
        log.append(f"applied custom android icon - adaptive ({n} legacy PNGs + adaptive fg/bg)")
    else:  # full
        removed = 0
        for xml in res.glob("mipmap-*/ic_launcher*.xml"):
            try:
                xml.unlink()
                removed += 1
            except OSError:
                pass
        log.append(f"applied custom android icon - full square ({n} PNGs, {removed} adaptive XMLs removed)")


def _apply_android_splash(app_dir: Path, splash_path: Path, log: list[str]) -> None:
    """Replace the Android-12 launch (splash) icon drawable with the user's image.
    Shown briefly, centred (and circle-masked by the splash theme), at launch."""
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover
        log.append(f"[warn] Pillow unavailable - splash not applied: {exc}")
        return
    res = _android_res_dir(app_dir)
    if res is None:
        log.append("[warn] android res/ not found - splash not applied")
        return
    try:
        img = Image.open(splash_path).convert("RGBA")
    except Exception as exc:
        log.append(f"[warn] could not read splash image - splash not applied: {exc}")
        return
    if max(img.size) > 960:
        img.thumbnail((960, 960), Image.LANCZOS)

    # Remove the default vector drawable(s), then drop our PNG under the same
    # resource name so the theme's windowSplashScreenAnimatedIcon resolves to it.
    removed = 0
    for xml in res.glob("drawable*/ic_cdv_splashscreen.xml"):
        try:
            xml.unlink()
            removed += 1
        except OSError:
            pass
    nod = res / "drawable-nodpi"
    nod.mkdir(parents=True, exist_ok=True)
    img.save(nod / "ic_cdv_splashscreen.png", "PNG")
    log.append(f"applied custom splash screen (replaced {removed} default drawable)")


# --------------------------------------------------------------------------- #
#  Windows (.exe) via a prebuilt NW.js runtime
# --------------------------------------------------------------------------- #

def _safe_stem(app_name: str) -> str:
    """A Windows-safe filename stem derived from the app name."""
    stem = "".join(c for c in app_name if c.isalnum() or c in " -_").strip()
    return stem[:60] or "TwineGame"


def _slugish(name: str) -> str:
    s = "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")
    return s[:40] or "twine-game"


def _copy_runtime(runtime: Path, dest: Path, log: list[str]) -> None:
    """Clone the NW.js runtime into dest. Hard-links each file when possible
    (same filesystem) so the ~500 MB runtime costs almost no time or disk."""
    try:
        shutil.copytree(runtime, dest, copy_function=os.link)
        log.append("staged NW.js runtime (hard-linked)")
    except OSError:
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(runtime, dest)
        log.append("staged NW.js runtime (copied)")


_NSI_TEMPLATE = """\
SetCompressor zlib
SilentInstall silent
RequestExecutionLevel user
Name "{name}"
OutFile "{outfile}"
{icon_line}
Section
  InitPluginsDir
  SetOutPath "$PLUGINSDIR\\app"
  File /r "payload/*"
  ExecWait '"$PLUGINSDIR\\app\\game.exe"'
SectionEnd
"""

# A classic per-user installer (no admin/UAC): installs the app folder into
# %LOCALAPPDATA%, adds Start Menu + Desktop shortcuts and an Add/Remove-Programs
# entry, and writes an uninstaller. Raw string so Windows backslash paths stay
# literal; {fields} are filled by .format().
_NSI_INSTALLER_TEMPLATE = r"""
SetCompressor zlib
RequestExecutionLevel user
Name "{name}"
OutFile "{outfile}"
InstallDir "$LOCALAPPDATA\{safedir}"
{icon_line}
ShowInstDetails show
ShowUninstDetails show

Page directory
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Section "Install"
  SetOutPath "$INSTDIR"
  File /r "payload/*"
  CreateDirectory "$SMPROGRAMS\{name}"
  CreateShortcut "$SMPROGRAMS\{name}\{name}.lnk" "$INSTDIR\game.exe"
  CreateShortcut "$DESKTOP\{name}.lnk" "$INSTDIR\game.exe"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateShortcut "$SMPROGRAMS\{name}\Uninstall {name}.lnk" "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\{safedir}" "DisplayName" "{name}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\{safedir}" "DisplayIcon" "$INSTDIR\game.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\{safedir}" "UninstallString" "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\{safedir}" "NoModify" "1"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\{safedir}" "NoRepair" "1"
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\{name}.lnk"
  Delete "$SMPROGRAMS\{name}\{name}.lnk"
  Delete "$SMPROGRAMS\{name}\Uninstall {name}.lnk"
  RMDir "$SMPROGRAMS\{name}"
  RMDir /r "$INSTDIR"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\{safedir}"
SectionEnd
"""


def _nwjs_window(app_name: str, opts: dict | None) -> dict:
    """Build the NW.js `window` manifest from user-chosen options, defensively
    clamped. Modes: windowed (sized, optionally resizable), fullscreen, kiosk."""
    opts = opts or {}
    win = {"title": app_name, "toolbar": False, "position": "center"}
    mode = opts.get("mode", "windowed")
    if mode == "kiosk":
        # Borderless (no title bar -> no min/close) + NW.js kiosk. The taskbar is
        # covered by the top-level chromium-args "--kiosk" (set in _package_windows)
        # and, as a fallback, the injected enforcer's HTML5 requestFullscreen (true
        # Chromium fullscreen). No width/height/resizable.
        win["frame"] = False
        win["kiosk"] = True
        return win
    if mode == "fullscreen":
        win["fullscreen"] = True
    # Initial size + resizability (also the size shown when leaving fullscreen).
    try:
        w = int(opts.get("width") or 1024)
        h = int(opts.get("height") or 720)
    except (TypeError, ValueError):
        w, h = 1024, 720
    win["width"] = max(200, min(w, 7680))
    win["height"] = max(200, min(h, 4320))
    win["resizable"] = bool(opts.get("resizable", True))
    return win


def _package_windows(www: Path, app_name: str, work: Path, log: list[str],
                     icon_path: Path | None = None, window_opts: dict | None = None,
                     formats: set[str] | None = None,
                     steam: dict | None = None) -> dict[str, Path]:
    """Produce the requested Windows download format(s) from ONE staged NW.js app.

    ``formats`` is any subset of:
      * ``"exe"``          self-running single .exe (silent unpack to temp -> run)
      * ``"winzip"``       the raw app folder zipped (best for Steam / itch.io)
      * ``"wininstaller"`` a classic per-user installer .exe (shortcuts + uninstaller)

    Returns ``{kind: Path}`` for each format that built. Formats are produced
    independently: one failing is logged and skipped, and only an empty result
    (nothing built at all) raises.
    """
    formats = set(formats or {"exe"})
    mode = settings.EXE_BUILD_MODE
    if mode == "dev-stub":
        return _package_windows_stub(www, app_name, work, log, formats)
    if mode != "nwjs":
        raise BuildError(f"Unknown EXE_BUILD_MODE: {mode!r}")

    runtime = Path(settings.NWJS_RUNTIME_DIR)
    if not (runtime.is_dir() and (runtime / "nw.exe").is_file()):
        raise BuildError(
            "NW.js runtime not found (NWJS_RUNTIME_DIR). Install it "
            "(bash ops/install_runtimes.sh) or set EXE_BUILD_MODE=dev-stub."
        )
    need_nsis = bool(formats & {"exe", "wininstaller"})
    if need_nsis and shutil.which(settings.MAKENSIS_BIN) is None:
        raise BuildError("NSIS 'makensis' not found - `apt install nsis` or set "
                         "EXE_BUILD_MODE=dev-stub.")

    # ---- Stage the app payload once; all formats are packaged from it. ----
    payload = work / "payload"
    _copy_runtime(runtime, payload, log)

    # Inject the staged game (kiosk enforcer may be added); toolbar:false
    # => a clean app window, not a browser.
    shutil.copytree(www, payload / "www")
    # Kiosk needs a runtime enforcer in the Windows copy only (kept out of the APK).
    if (window_opts or {}).get("mode") == "kiosk":
        _insert_before_body(payload / "www" / "index.html", _KIOSK_ENFORCER)
        log.append("injected kiosk enforcer (runtime enterKioskMode)")
    window = _nwjs_window(app_name, window_opts)
    manifest = {
        "name": _slugish(app_name),
        "main": "www/index.html",
        "window": window,
    }
    if (window_opts or {}).get("mode") == "kiosk":
        # Chromium's OWN kiosk switch = true fullscreen that covers the Windows
        # taskbar (NW.js's manifest "kiosk" alone can leave it visible). This is
        # the primary taskbar-cover; the injected enforcer's HTML5 fullscreen is
        # the belt-and-braces fallback.
        manifest["chromium-args"] = "--kiosk"
    if "width" in window:
        log.append(f"window: mode={(window_opts or {}).get('mode', 'windowed')} "
                   f"size={window['width']}x{window['height']} resizable={window['resizable']}")
    else:
        # Kiosk: no fixed size in the manifest, the window fills the screen.
        log.append("window: mode=kiosk (locked fullscreen, sized to the display)")
    if icon_path is not None:
        shutil.copyfile(icon_path, payload / "icon.png")
        manifest["window"]["icon"] = "icon.png"
        log.append("applied custom window icon (windows)")
    (payload / "package.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")

    # The launcher NW.js runs (internal name; the visible name is the outer file).
    (payload / "nw.exe").rename(payload / "game.exe")

    # Optional: give the packaged .exe(s) the user's icon (PNG -> multi-size ICO).
    icon_line = ""
    if icon_path is not None:
        ico = _png_to_ico(icon_path, work, log)
        if ico is not None:
            icon_line = f'Icon "{ico.name}"'
            # Embed it into game.exe so Windows shows it in the TASKBAR (the
            # manifest window.icon alone doesn't reliably set the taskbar icon).
            _embed_exe_icon(payload / "game.exe", ico, log)

    steam = steam or {}
    builders = {
        "exe": lambda: _win_portable_exe(work, app_name, icon_line, log),
        "wininstaller": lambda: _win_installer_exe(work, app_name, icon_line, log),
        "winzip": lambda: _win_portable_zip(payload, work, app_name, log),
        "steamkit": lambda: _win_steam_kit(payload, work, app_name,
                                           steam.get("app_id", ""), steam.get("depot_id", ""), log),
    }
    out: dict[str, Path] = {}
    # Deterministic order so logs read consistently.
    for kind in ("exe", "wininstaller", "winzip", "steamkit"):
        if kind not in formats:
            continue
        try:
            out[kind] = builders[kind]()
        except (BuildError, subprocess.TimeoutExpired) as exc:
            log.append(f"[warn] Windows '{kind}' format failed: {exc}")
    if not out:
        raise BuildError("No Windows format could be produced.")
    return out


_STEAM_APP_VDF = '''"AppBuild"
{{
\t"AppID" "{app_id}"
\t"Desc" "{desc}"
\t"ContentRoot" "..\\\\content\\\\"
\t"BuildOutput" "..\\\\output\\\\"
\t"Depots"
\t{{
\t\t"{depot_id}" "depot_build.vdf"
\t}}
}}
'''

_STEAM_DEPOT_VDF = '''"DepotBuild"
{{
\t"DepotID" "{depot_id}"
\t"ContentRoot" "..\\\\content\\\\"
\t"FileMapping"
\t{{
\t\t"LocalPath" "*"
\t\t"DepotPath" "."
\t\t"recursive" "1"
\t}}
}}
'''

_STEAM_UPLOAD_BAT = '''@echo off
REM TwineForge Steam upload kit. Put steamcmd.exe (from the Steamworks SDK,
REM tools\\ContentBuilder\\builder\\) next to this file, then run this script.
REM Replace YOUR_STEAM_LOGIN with your Steam partner account name.
steamcmd.exe +login YOUR_STEAM_LOGIN +run_app_build "%~dp0scripts\\app_build.vdf" +quit
pause
'''

_STEAM_UPLOAD_SH = '''#!/usr/bin/env bash
# TwineForge Steam upload kit. Put steamcmd (from the Steamworks SDK) on your PATH
# or next to this file, then run this script. Replace YOUR_STEAM_LOGIN.
here="$(cd "$(dirname "$0")" && pwd)"
steamcmd +login YOUR_STEAM_LOGIN +run_app_build "$here/scripts/app_build.vdf" +quit
'''

_STEAM_README = '''TwineForge Steam upload kit for "{app_name}"

Everything needed to upload your game to Steam with SteamPipe is here, except two
things only you can provide:

  1) steamcmd.exe - download the Steamworks SDK from https://partner.steamgames.com/
     and copy steamcmd.exe (from tools/ContentBuilder/builder/) next to this README.
  2) Your Steam partner login, plus your App ID and Depot ID from the Steamworks
     dashboard.

STEPS
  1. Create your app in the Steamworks dashboard; note its App ID and Depot ID.
  2. App ID / Depot ID in the scripts below are: {ids_note}
     If they say YOUR_APP_ID / YOUR_DEPOT_ID, open scripts/app_build.vdf and
     scripts/depot_build.vdf and replace them.
  3. Put steamcmd.exe in this folder.
  4. Open upload.bat (Windows) or run ./upload.sh, and replace YOUR_STEAM_LOGIN
     with your account name. Log in when asked (Steam Guard code the first time).
  5. In the Steamworks dashboard: SteamPipe > Builds, set the new build live.

Your game files are already staged in content/. Nothing here is uploaded anywhere
until YOU run the script with YOUR login. TwineForge never sees your Steam account.
'''


def _win_steam_kit(payload: Path, work: Path, app_name: str, app_id: str,
                   depot_id: str, log: list[str]) -> Path:
    """A self-contained SteamPipe upload kit: the game staged under content/, the
    VDF build scripts, upload.bat/.sh, and a README. The creator adds steamcmd.exe
    and their login and runs it locally - TwineForge never handles Steam creds."""
    app_id = "".join(c for c in (app_id or "") if c.isdigit()) or "YOUR_APP_ID"
    depot_id = "".join(c for c in (depot_id or "") if c.isdigit()) or "YOUR_DEPOT_ID"
    ids_note = f"App ID {app_id}, Depot ID {depot_id}" if app_id[0].isdigit() else \
               "placeholders (you must fill them in)"
    out = work / (_safe_stem(app_name) + "-steam-upload-kit.zip")
    root = "SteamUploadKit"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        # game content
        for p in sorted(payload.rglob("*")):
            if p.is_file():
                zf.writestr(f"{root}/content/{p.relative_to(payload)}", p.read_bytes())
        # build scripts
        zf.writestr(f"{root}/scripts/app_build.vdf",
                    _STEAM_APP_VDF.format(app_id=app_id, depot_id=depot_id,
                                          desc=f"{app_name} build"))
        zf.writestr(f"{root}/scripts/depot_build.vdf",
                    _STEAM_DEPOT_VDF.format(depot_id=depot_id))
        zf.writestr(f"{root}/upload.bat", _STEAM_UPLOAD_BAT)
        zf.writestr(f"{root}/upload.sh", _STEAM_UPLOAD_SH)
        zf.writestr(f"{root}/README.txt",
                    _STEAM_README.format(app_name=app_name, ids_note=ids_note))
    if not out.is_file():
        raise BuildError("Failed to write the Steam upload kit.")
    log.append(f"built Steam upload kit {out.name} ({out.stat().st_size} bytes)")
    return out


def _nsis_compile(work: Path, nsi_text: str, nsi_name: str, out_name: str,
                  log: list[str], label: str) -> Path:
    (work / nsi_name).write_text(nsi_text, encoding="utf-8")
    _run([settings.MAKENSIS_BIN, "-V2", nsi_name], cwd=work, log=log)
    out = work / out_name
    if not out.is_file():
        raise BuildError(f"NSIS reported success but produced no {label}.")
    log.append(f"built Windows {label} {out.name} ({out.stat().st_size} bytes)")
    return out


def _win_portable_exe(work: Path, app_name: str, icon_line: str, log: list[str]) -> Path:
    out_name = _safe_stem(app_name) + ".exe"
    nsi = _NSI_TEMPLATE.format(name=_nsis_escape(app_name), outfile=out_name, icon_line=icon_line)
    return _nsis_compile(work, nsi, "portable.nsi", out_name, log, "portable .exe")


def _win_installer_exe(work: Path, app_name: str, icon_line: str, log: list[str]) -> Path:
    out_name = _safe_stem(app_name) + "-Setup.exe"
    nsi = _NSI_INSTALLER_TEMPLATE.format(
        name=_nsis_escape(app_name), outfile=out_name, icon_line=icon_line,
        safedir=_safe_stem(app_name),
    )
    return _nsis_compile(work, nsi, "installer.nsi", out_name, log, "installer .exe")


def _win_portable_zip(payload: Path, work: Path, app_name: str, log: list[str]) -> Path:
    """Zip the raw app folder under a single top-level <App>/ directory. This is
    the Steam / itch.io friendly format: extract and run game.exe, no install."""
    out = work / (_safe_stem(app_name) + "-portable.zip")
    top = _safe_stem(app_name)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for p in sorted(payload.rglob("*")):
            if p.is_file():
                zf.write(p, str(Path(top) / p.relative_to(payload)))
    if not out.is_file():
        raise BuildError("Failed to write the portable .zip.")
    log.append(f"built Windows portable .zip {out.name} ({out.stat().st_size} bytes)")
    return out


def _nsis_escape(s: str) -> str:
    # Keep the NSIS `Name` string harmless (strip quotes/$/backslash/newlines).
    return "".join(c for c in s if c not in '"$\\\r\n')[:80] or "TwineForge App"


def _embed_exe_icon(exe: Path, ico: Path, log: list[str]) -> None:
    """Embed the icon into game.exe so Windows shows it in Explorer AND the taskbar.
    NW.js's window.icon alone does not reliably set the Windows taskbar icon (the
    running process uses the exe's embedded icon). Uses the bundled pure-JS resedit
    tool (no wine needed). Best-effort: a failure just leaves the default icon."""
    script = Path(settings.BASE_DIR) / "ops" / "winicon" / "set-icon.js"
    if not (script.is_file() and shutil.which("node")):
        log.append("[warn] winicon tool or node missing; skipping taskbar-icon embed")
        return
    try:
        # CRITICAL: game.exe is a HARD LINK to the shared NW.js runtime nw.exe
        # (see _copy_runtime, which links for speed). resedit rewrites the file in
        # place, which would mutate the runtime for every future build. Break the
        # link first by replacing game.exe with a standalone copy.
        tmp = exe.parent / (exe.name + ".standalone")
        shutil.copyfile(exe, tmp)
        os.replace(tmp, exe)
        _run(["node", str(script), str(exe), str(ico)], cwd=exe.parent, log=log)
        log.append("embedded app icon into game.exe (Windows taskbar icon)")
    except (BuildError, subprocess.TimeoutExpired, OSError) as exc:
        log.append(f"[warn] could not embed exe icon: {exc}")


def _png_to_ico(png: Path, work: Path, log: list[str]) -> Path | None:
    """Convert the uploaded PNG to a multi-resolution .ico for the exe icon.
    Returns None (and logs) if it can't - the build still succeeds without it."""
    try:
        from PIL import Image
        ico = work / "app.ico"
        img = Image.open(png).convert("RGBA")
        img.save(ico, format="ICO",
                 sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return ico
    except Exception as exc:
        log.append(f"[warn] could not build exe icon from png: {exc}")
        return None


def _package_windows_stub(www: Path, app_name: str, work: Path, log: list[str],
                          formats: set[str] | None = None) -> dict[str, Path]:
    """DEV ONLY: labelled placeholder(s) so the flow can be exercised without the
    NW.js runtime. Produces one stub file per requested format."""
    formats = set(formats or {"exe"})
    ext = {"exe": ".exe", "wininstaller": "-Setup.exe", "winzip": "-portable.zip"}
    note = work / "NOT-A-REAL-EXE.txt"
    note.write_text(
        "TwineForge DEV-STUB Windows build.\n"
        f"app_name: {app_name}\n"
        "This is NOT a runnable Windows program. Install the NW.js runtime and\n"
        "set EXE_BUILD_MODE=nwjs to produce real Windows files.\n"
    )
    out: dict[str, Path] = {}
    for kind in formats:
        stub = work / (_safe_stem(app_name) + ext[kind])
        with zipfile.ZipFile(stub, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(note, "NOT-A-REAL-EXE.txt")
            for path in www.rglob("*"):
                if path.is_file():
                    zf.write(path, str(Path("www") / path.relative_to(www)))
        out[kind] = stub
        log.append(f"dev-stub Windows '{kind}' package written (NOT runnable)")
    return out


# --------------------------------------------------------------------------- #
#  The task
# --------------------------------------------------------------------------- #

def build_apk_task(job_id=None, *, upload_file_path=None, app_name=None,
                   package_id=None, output_dir=None, is_zip=None):
    """
    django-q entry point.

    Preferred: build_apk_task(job_id=<ConversionJob uuid>) - everything else is
    read from the job, and status/log/apk are recorded on it.

    Also accepts the detached kwarg form (upload_file_path/app_name/package_id/
    output_dir/is_zip) for compatibility with scripted dispatch; in that mode it
    returns the path of the built APK.
    """
    if job_id is not None:
        return _build_for_job(str(job_id))

    # Detached mode ---------------------------------------------------------
    log: list[str] = []
    if not upload_file_path or not output_dir:
        raise BuildError("Detached mode needs upload_file_path and output_dir.")
    app_name = _clean_app_name(app_name or "My Twine Game")
    package_id = _clean_package_id(package_id or "com.twine.game")
    source = _assert_under_media_root(Path(upload_file_path))
    if is_zip is None:
        is_zip = source.suffix.lower() == ".zip"

    Path(settings.BUILD_WORK_DIR).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="twineforge-", dir=settings.BUILD_WORK_DIR))
    try:
        www = _stage_www(source, is_zip, work, log)
        apk = _package(www, app_name, package_id, work, log)["apk"]
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        final = out_dir / apk.name
        shutil.copyfile(apk, final)
        return str(final)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _package(www, app_name, package_id, work, log, icon_path=None, fullscreen=False,
             icon_style="full", splash_path=None, playstore=False, keystore=None) -> dict[str, Path]:
    """Build the Android artifact(s); returns a dict keyed by kind ("apk"/"aab")."""
    mode = settings.APK_BUILD_MODE
    if mode == "cordova":
        return _package_cordova(www, app_name, package_id, work, log,
                                icon_path=icon_path, fullscreen=fullscreen,
                                icon_style=icon_style, splash_path=splash_path,
                                playstore=playstore, keystore=keystore)
    if mode == "dev-stub":
        return {"apk": _package_dev_stub(www, app_name, package_id, work, log)}
    raise BuildError(f"Unknown APK_BUILD_MODE: {mode!r}")


def _assert_icon(path: Path) -> Path:
    """Icon must live under MEDIA_ROOT and be an allowed type."""
    p = _assert_under_media_root(path)
    if p.suffix.lower() not in settings.ALLOWED_ICON_EXTENSIONS:
        raise BuildError("App icon must be a .png file.")
    return p


def _clean_app_name(name: str) -> str:
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    if not (1 <= len(name) <= 80):
        raise BuildError("App name must be 1-80 printable characters.")
    return name


def _clean_package_id(pid: str) -> str:
    pid = pid.strip()
    if not PACKAGE_ID_RE.match(pid) or len(pid) > 150:
        raise BuildError(
            "Package id must look like com.example.mygame "
            "(lowercase letters, digits, underscores, at least two dot-separated parts)."
        )
    return pid


def _build_for_job(job_id: str):
    job = ConversionJob.objects.get(pk=job_id)
    log: list[str] = [f"== TwineForge build {job.id} =="]
    job.status = ConversionJob.Status.PROCESSING
    job.save(update_fields=["status", "updated_at"])

    # Stage on real disk (not the small /tmp tmpfs) so the NW.js runtime fits and
    # can be hard-linked in.
    Path(settings.BUILD_WORK_DIR).mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="twineforge-", dir=settings.BUILD_WORK_DIR))
    save_fields = ["status", "log", "updated_at"]
    try:
        app_name = _clean_app_name(job.app_name)
        source = _assert_under_media_root(Path(job.source_file.path))
        is_zip = source.suffix.lower() == ".zip"

        icon_path = None
        if job.app_icon:
            try:
                icon_path = _assert_icon(Path(job.app_icon.path))
            except BuildError as exc:
                log.append(f"[warn] ignoring app icon: {exc}")

        log.append(f"source: {source.name} (zip={is_zip}) app='{app_name}' "
                   f"target={job.target_platform} "
                   f"icon={'yes' if icon_path else 'no'}")

        # Stage once; every target is packaged from this www/.
        www = _stage_www(source, is_zip, work, log)

        built: list[str] = []
        errors: list[str] = []

        if job.wants_android:
            kind = "Play bundle (.aab)" if job.android_playstore else "Android (.apk)"
            log.append(f"--- {kind} ---")
            try:
                package_id = _clean_package_id(job.package_id)
                # Resolve the splash source: the app icon, an uploaded image, or none.
                splash_path = None
                if job.splash_mode == "logo":
                    splash_path = icon_path
                elif job.splash_mode == "custom" and job.splash_image:
                    try:
                        splash_path = _assert_icon(Path(job.splash_image.path))
                    except BuildError as exc:
                        log.append(f"[warn] ignoring splash image: {exc}")
                keystore = _ensure_keystore(job.user) if job.android_playstore else None
                artifacts = _package(www, app_name, package_id, work, log,
                                     icon_path=icon_path, fullscreen=job.android_fullscreen,
                                     icon_style=job.icon_style, splash_path=splash_path,
                                     playstore=job.android_playstore, keystore=keystore)
                # A Play Store export yields BOTH the store bundle (.aab) and a
                # companion installable .apk; a normal build yields just the .apk.
                if "aab" in artifacts:
                    with artifacts["aab"].open("rb") as fh:
                        job.aab_file.save(f"{job.id}.aab", File(fh), save=False)
                    save_fields.append("aab_file")
                    built.append("aab")
                    log.append(f"output: {job.aab_file.name}")
                if "apk" in artifacts:
                    with artifacts["apk"].open("rb") as fh:
                        job.apk_file.save(f"{job.id}.apk", File(fh), save=False)
                    save_fields.append("apk_file")
                    built.append("apk")
                    log.append(f"output: {job.apk_file.name}")
            except (BuildError, subprocess.TimeoutExpired) as exc:
                errors.append("aab" if job.android_playstore else "apk")
                log.append(f"ANDROID FAILED: {exc}")

        if job.wants_windows:
            log.append("--- Windows app ---")
            # kind -> (job field, saved-file extension)
            win_map = {
                "exe": ("exe_file", ".exe"),
                "winzip": ("win_zip_file", ".zip"),
                "wininstaller": ("win_installer_file", ".exe"),
                "steamkit": ("steam_kit_file", ".zip"),
            }
            formats = set()
            if job.win_portable_exe:
                formats.add("exe")
            if job.win_portable_zip:
                formats.add("winzip")
            if job.win_installer:
                formats.add("wininstaller")
            if job.destination == ConversionJob.Destination.STEAM:
                # Steam gets a self-contained upload kit (the game folder + VDF +
                # scripts); no separate portable .exe/.zip.
                formats = {"steamkit"}
            if not formats:
                formats.add("exe")  # safety net; the form requires >=1
            try:
                window_opts = {
                    "mode": job.window_mode,
                    "width": job.window_width,
                    "height": job.window_height,
                    "resizable": job.window_resizable,
                }
                artifacts = _package_windows(www, app_name, work, log, icon_path=icon_path,
                                             window_opts=window_opts, formats=formats,
                                             steam={"app_id": job.steam_app_id,
                                                    "depot_id": job.steam_depot_id})
                for kind, art in artifacts.items():
                    field_name, ext = win_map[kind]
                    with art.open("rb") as fh:
                        getattr(job, field_name).save(f"{job.id}-{kind}{ext}", File(fh), save=False)
                    save_fields.append(field_name)
                    built.append(kind)
                    log.append(f"output: {getattr(job, field_name).name}")
                for kind in formats - set(artifacts):
                    errors.append(kind)
            except (BuildError, subprocess.TimeoutExpired) as exc:
                errors.extend(formats)
                log.append(f"WINDOWS FAILED: {exc}")

        if built:
            job.status = ConversionJob.Status.COMPLETE
            # Remember what we produced even after the files are downloaded &
            # deleted, so the job page stays coherent.
            job.built_outputs = ",".join(built)
            save_fields.append("built_outputs")
            if errors:
                log.append(f"NOTE: {', '.join(errors)} target(s) failed - see above; "
                           "the successful download(s) are attached.")
        else:
            job.status = ConversionJob.Status.FAILED
    except ConversionJob.DoesNotExist:
        raise
    except BuildError as exc:
        job.status = ConversionJob.Status.FAILED
        log.append(f"FAILED: {exc}")
    except Exception as exc:  # keep the job record honest on unexpected errors
        job.status = ConversionJob.Status.FAILED
        log.append(f"FAILED (unexpected): {exc.__class__.__name__}: {exc}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        # Drop the uploaded inputs once the build ends (success or failure).
        # The outputs stay until the build is deleted or pruned.
        for _field in ("source_file", "app_icon", "splash_image"):
            _f = getattr(job, _field, None)
            if _f:
                try:
                    _f.delete(save=False)
                    save_fields.append(_field)
                except Exception:
                    log.append(f"[warn] could not delete input {_field}")
        job.log = "\n".join(log)
        job.save(update_fields=list(dict.fromkeys(save_fields)))

    return job.status
