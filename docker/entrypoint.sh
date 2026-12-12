#!/bin/sh
# Container entrypoint.  `web` = the UI (gunicorn), `worker` = the build queue.
set -e

mkdir -p "$TWINEFORGE_DATA_DIR" "$GRADLE_USER_HOME" "$npm_config_cache" \
         "$BUILD_WORK_DIR" "$FILE_UPLOAD_TEMP_DIR"

# Gradle tuning for Cordova builds (daemon off so no idle JVM sits in RAM).
if [ ! -f "$GRADLE_USER_HOME/gradle.properties" ]; then
    cat > "$GRADLE_USER_HOME/gradle.properties" <<PROPS
org.gradle.daemon=false
org.gradle.jvmargs=${GRADLE_JVMARGS:--Xmx1536m -XX:MaxMetaspaceSize=512m}
org.gradle.parallel=false
org.gradle.caching=true
PROPS
fi

case "$1" in
    web)
        python manage.py upgrade_old_database
        python manage.py migrate --noinput
        python manage.py ensure_schedules
        exec gunicorn twineforge.wsgi:application \
            --bind 0.0.0.0:8000 \
            --workers "${WEB_WORKERS:-2}" \
            --timeout 600 \
            --access-logfile -
        ;;
    worker)
        # Wait for the web container to finish migrating the shared database.
        until python manage.py migrate --check > /dev/null 2>&1; do
            echo "worker: waiting for database migrations..."
            sleep 3
        done
        exec python manage.py qcluster
        ;;
    *)
        exec "$@"
        ;;
esac
