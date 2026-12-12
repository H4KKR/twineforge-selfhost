from django.apps import AppConfig


class ConverterConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "converter"

    def ready(self):
        from . import signals  # noqa: F401  (registers post_save handler)
        from . import patches
        patches.apply()  # Python 3.14 template-context compat fix
