# TwineForge (self-hosted)

**Turn your Twine story into a real Windows or Android app, on your own computer.**

Upload the `.html` file Twine exports (or a `.zip` of your game folder), pick where
you want to publish, and download a finished app. It runs in Docker, with no account
or login, and adds no branding to your games.

![The Builds page, listing three finished games](docs/builds.png)

## What you get

| Publishing to | Files TwineForge builds |
|---|---|
| Quick test | Windows `.exe` and Android `.apk` |
| itch.io, GameJolt | Your choice of Windows `.exe`, Windows `.zip` and Android `.apk` |
| Steam | An upload kit: your game plus ready-made SteamPipe scripts |
| Google Play | A signed `.aab`, plus an `.apk` to test on your phone |
| Samsung Galaxy Store | Android `.apk` |

You can also set the app icon, the window size and mode, Android fullscreen, and a
splash screen. A built-in guide covers the publishing steps for each store.

## Install

You need:

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Windows, macOS)
  or [Docker Engine](https://docs.docker.com/engine/install/) with Compose 2.24 or newer (Linux)
- An Intel or AMD 64-bit computer. ARM, including Apple Silicon, is untested.
- About 6 GB of free disk space and 4 GB of RAM

### Option 1: download one file

Save [`docker-compose.standalone.yml`](https://raw.githubusercontent.com/h4kkr/twineforge-selfhost/main/docker-compose.standalone.yml)
into an empty folder, open a terminal there, and run:

```bash
docker compose -f docker-compose.standalone.yml up -d --build
```

### Option 2: clone the repository

```bash
git clone https://github.com/h4kkr/twineforge-selfhost.git
cd twineforge-selfhost
docker compose up -d --build
```

Then open **<http://localhost:8000>**.

The first start takes several minutes, because Docker downloads the Android and
Windows build tools. Building the image accepts the
[Android SDK license](https://developer.android.com/studio/terms) on your behalf, so
read it first.

## Use it

1. Click **New build** and choose your game file.
2. Name your game and pick where you're publishing.
3. Click **Forge it**. The page updates itself and shows the downloads when they're ready.

Most builds take a minute or two. The first Android build takes longer, because it
downloads about 1 GB of extra tools.

![A finished Steam build with its download button and publishing steps](docs/build.png)

### Back up your Google Play signing key

Your first Google Play build creates a signing key. You need that same key for every
update to your app. Download it from the **Signing key** page, and keep the file and
its password somewhere safe.

## Open it from other devices

By default, only the computer running TwineForge can open it. To use it from anywhere
on your local network, create a file named `.env` next to the compose file:

```ini
TWINEFORGE_BIND=0.0.0.0
TWINEFORGE_PORT=28417
```

Run the same `docker compose` command again, then open `http://YOUR-COMPUTER-IP:28417`.

> **Warning:** TwineForge has no login. Anyone who can reach it can use it, delete
> builds, and download your signing key. Never forward its port on your router or run
> it this way on a server with a public IP address. Docker's published ports can also
> bypass firewall tools such as `ufw`.

## Settings

All settings are optional and go in the same `.env` file.
[`.env.example`](.env.example) lists more of them.

| Setting | Default | What it does |
|---|---|---|
| `TWINEFORGE_BIND` | `127.0.0.1` | Who can connect. `0.0.0.0` allows your network. |
| `TWINEFORGE_PORT` | `8000` | The port to open in your browser |
| `QCLUSTER_WORKERS` | `1` | How many builds run at once. Allow about 2 GB of RAM each. |
| `EXPORT_RETENTION_DAYS` | `30` | Deletes builds after this many days. `0` keeps them forever. |
| `MAX_UPLOAD_BYTES` | `838860800` | Largest upload, in bytes (800 MB) |

## Update, stop or remove

If you used Option 1, add `-f docker-compose.standalone.yml` after `docker compose` in
each command below.

| To do this | Run |
|---|---|
| Update | `git pull` (Option 2 only), then `docker compose up -d --build` |
| Stop | `docker compose down` |
| See what went wrong | `docker compose logs` |
| Remove it **and delete all builds and your signing key** | `docker compose down -v` |

Updating and stopping keep your builds and signing key.

## Privacy

Your game files are processed and stored on your own machine. TwineForge uses the
internet to download build tools, and its pages load their fonts from Google Fonts.

## Build from a script

<details>
<summary>Start builds with the HTTP API</summary>

```bash
curl -s -c jar -o /dev/null http://localhost:8000/upload/
TOKEN=$(awk '/csrftoken/{print $7}' jar)
curl -b jar -H "X-CSRFToken: $TOKEN" \
     -F game_file=@MyStory.html \
     -F app_name="My Story" \
     -F package_id=com.example.mystory \
     -F target_platform=both \
     http://localhost:8000/api/build/
```

`target_platform` is `windows`, `android` or `both`. The reply includes a `status_url`.
Poll it until `status` is `complete`, then use the download links it returns.

For a Windows installer, which the web form doesn't offer, add `-F win_installer=true`.

</details>

## How it works

One Docker image runs as two containers. `web` serves the pages (Django), and `worker`
runs the builds. Android apps are made with Apache Cordova and the Android SDK. Windows
apps are made with NW.js and NSIS.

## Trademarks

TwineForge is not affiliated with or endorsed by Twine, Valve, Google, Samsung, itch.io
or GameJolt. Their names and logos belong to their owners.
