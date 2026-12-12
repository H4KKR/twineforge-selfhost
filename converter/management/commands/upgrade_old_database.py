"""
Bring a database made by an early self-hosted release up to date.

Those releases created extra tables and columns that TwineForge no longer uses,
through a longer chain of migrations. This drops whatever the current models don't
define and marks the single current migration as applied. Builds and the Android
signing key password are kept, and the database is backed up first.

Runs automatically before `migrate` (see docker/entrypoint.sh). It does nothing on
a new or already upgraded database.
"""
import sqlite3

from django.apps import apps
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder

CURRENT = "0001_selfhosted"


class Command(BaseCommand):
    help = "Upgrade a database made by an early self-hosted release."

    def handle(self, *args, **opts):
        recorder = MigrationRecorder(connection)
        if not recorder.has_table():
            return  # brand new database
        applied = recorder.migration_qs.filter(app="converter")
        if not applied.exists() or applied.filter(name=CURRENT).exists():
            return

        db_path = settings.DATABASES["default"]["NAME"]
        backup = f"{db_path}.before-upgrade"
        source, target = sqlite3.connect(db_path), sqlite3.connect(backup)
        with target:
            source.backup(target)
        source.close()
        target.close()

        models = {m._meta.db_table: m for m in apps.get_app_config("converter").get_models()}
        quote = connection.ops.quote_name
        with transaction.atomic(), connection.cursor() as cursor:
            for table in connection.introspection.table_names(cursor):
                if not table.startswith("converter_"):
                    continue
                if table not in models:
                    cursor.execute(f"DROP TABLE {quote(table)}")
                    continue
                wanted = {f.column for f in models[table]._meta.local_concrete_fields}
                present = {c.name for c in
                           connection.introspection.get_table_description(cursor, table)}
                if wanted - present:
                    raise RuntimeError(f"{table} is missing {sorted(wanted - present)}; "
                                       "this database is too old to upgrade.")
                extra = present - wanted
                # SQLite can't drop a column while an index still uses it.
                constraints = connection.introspection.get_constraints(cursor, table)
                for name, info in constraints.items():
                    if info["index"] and not info["unique"] and extra & set(info["columns"]):
                        cursor.execute(f"DROP INDEX {quote(name)}")
                for column in sorted(extra):
                    cursor.execute(f"ALTER TABLE {quote(table)} DROP COLUMN {quote(column)}")
            applied.delete()
            recorder.record_applied("converter", CURRENT)

        call_command("remove_stale_contenttypes", interactive=False, verbosity=0)
        self.stdout.write(self.style.SUCCESS(
            f"Upgraded the database. A backup of the old one is at {backup}"))
