from django.core.management.base import BaseCommand

from converter.maintenance import prune_exports


class Command(BaseCommand):
    help = "Delete builds older than EXPORT_RETENTION_DAYS."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=None,
                            help="Override EXPORT_RETENTION_DAYS.")

    def handle(self, *args, **opts):
        summary = prune_exports(retention_days=opts["days"])
        self.stdout.write(self.style.SUCCESS(
            f"Pruned {summary['purged']} leftover build(s) (older than "
            f"{summary['retention_days']}d)."
        ))
