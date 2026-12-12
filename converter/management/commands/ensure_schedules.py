"""
Idempotently register TwineForge's recurring django-q schedule (old-build
pruning). Safe to run on every container start.

    python manage.py ensure_schedules
"""
from django.core.management.base import BaseCommand
from django.utils import timezone

PRUNE_SCHEDULE_NAME = "prune-exports-daily"
# Schedules that only existed on the hosted service; removed if present.
OBSOLETE = ("sweep-downloads", "daily-report")


class Command(BaseCommand):
    help = "Create/update the recurring django-q schedules (old-build pruning)."

    def handle(self, *args, **opts):
        from django_q.models import Schedule

        Schedule.objects.filter(name__in=OBSOLETE).delete()

        now = timezone.now()
        next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timezone.timedelta(days=1)

        sched, created = Schedule.objects.update_or_create(
            name=PRUNE_SCHEDULE_NAME,
            defaults={
                "func": "converter.maintenance.prune_exports",
                "schedule_type": Schedule.DAILY,
                "repeats": -1,
                "next_run": next_run,
            },
        )
        verb = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{verb} schedule '{sched.name}' -> {sched.func}."))
