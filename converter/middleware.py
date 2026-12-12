"""Single-user, no-login mode for self-hosted TwineForge.

Every request is treated as the one local owner account, which is created on
first use. There are no passwords and no sign-up: whoever can reach the web UI
can use it, so keep the port on localhost / your LAN (see README).
"""
from django.contrib.auth import get_user_model
from django.utils.functional import SimpleLazyObject

LOCAL_USERNAME = "local"


def get_local_user():
    User = get_user_model()
    user, created = User.objects.get_or_create(
        username=LOCAL_USERNAME,
        defaults={"is_staff": True, "is_superuser": True},
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=["password"])
    return user


class LocalUserMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.user = SimpleLazyObject(get_local_user)
        return self.get_response(request)
