# TwineForge, self-hosted edition.
#
# One image holds the web UI and the build toolchain:
#   - Android: Apache Cordova + JDK 17 + Android SDK (platform 36, build-tools 36)
#   - Windows: the NW.js win-x64 runtime + NSIS (makensis)
# docker-compose.yml runs it twice: once as the web app, once as the build worker.

FROM eclipse-temurin:17-jdk AS jdk
FROM node:20-trixie-slim AS node

FROM python:3.13-slim-trixie

ARG NWJS_VER=v0.113.0
ARG ANDROID_CMDLINE_TOOLS=11076708
ARG ANDROID_PLATFORM=android-36
ARG ANDROID_BUILD_TOOLS=36.0.0
ARG CORDOVA_VER=13.0.0

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    JAVA_HOME=/opt/java/openjdk \
    ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    NWJS_RUNTIME_DIR=/opt/runtimes/nwjs-win-x64 \
    TWINEFORGE_DATA_DIR=/data \
    GRADLE_USER_HOME=/cache/gradle \
    npm_config_cache=/cache/npm \
    BUILD_WORK_DIR=/var/tmp/twineforge-builds \
    FILE_UPLOAD_TEMP_DIR=/var/tmp/twineforge-uploads
ENV PATH=${JAVA_HOME}/bin:${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools:${PATH}

# System tools: NSIS for Windows .exe packaging, unzip/curl for fetching runtimes.
RUN apt-get update && apt-get install -y --no-install-recommends \
        nsis unzip curl ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=jdk /opt/java/openjdk /opt/java/openjdk
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version

# Cordova CLI (pinned to the version the hosted service uses).
RUN npm install -g --no-audit --no-fund cordova@${CORDOVA_VER} \
    && npm cache clean --force

# Android SDK.
RUN mkdir -p ${ANDROID_HOME}/cmdline-tools \
    && curl -fsSL -o /tmp/clt.zip \
       https://dl.google.com/android/repository/commandlinetools-linux-${ANDROID_CMDLINE_TOOLS}_latest.zip \
    && unzip -q /tmp/clt.zip -d ${ANDROID_HOME}/cmdline-tools \
    && mv ${ANDROID_HOME}/cmdline-tools/cmdline-tools ${ANDROID_HOME}/cmdline-tools/latest \
    && rm /tmp/clt.zip \
    && yes | sdkmanager --licenses > /dev/null \
    && sdkmanager "platforms;${ANDROID_PLATFORM}" "build-tools;${ANDROID_BUILD_TOOLS}" "platform-tools" > /dev/null

# Gradle: Cordova only uses it to generate each project's Gradle wrapper.
ARG GRADLE_VER=8.14.2
RUN curl -fsSL -o /tmp/gradle.zip https://services.gradle.org/distributions/gradle-${GRADLE_VER}-bin.zip \
    && unzip -q /tmp/gradle.zip -d /opt \
    && ln -s /opt/gradle-${GRADLE_VER}/bin/gradle /usr/local/bin/gradle \
    && rm /tmp/gradle.zip

# NW.js Windows runtime (wrapped around the game to make the .exe).
RUN mkdir -p /opt/runtimes \
    && curl -fsSL -o /tmp/nwjs.zip https://dl.nwjs.io/${NWJS_VER}/nwjs-${NWJS_VER}-win-x64.zip \
    && unzip -q /tmp/nwjs.zip -d /opt/runtimes \
    && mv /opt/runtimes/nwjs-${NWJS_VER}-win-x64 ${NWJS_RUNTIME_DIR} \
    && rm /tmp/nwjs.zip \
    && test -f ${NWJS_RUNTIME_DIR}/nw.exe

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Icon tool for Windows builds (embeds the app icon into game.exe).
COPY ops/winicon/package.json ops/winicon/package-lock.json ops/winicon/
RUN cd ops/winicon && npm ci --no-audit --no-fund && npm cache clean --force

COPY . .
RUN python manage.py collectstatic --noinput > /dev/null \
    && chmod +x docker/entrypoint.sh \
    && mkdir -p /data /cache ${BUILD_WORK_DIR} ${FILE_UPLOAD_TEMP_DIR}

VOLUME ["/data", "/cache"]
EXPOSE 8000

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["web"]
