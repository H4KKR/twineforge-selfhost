"""
Runtime compatibility patches.

Django 5.1's ``template.context.BaseContext.__copy__`` uses ``copy(super())``,
which stopped working on Python 3.14 (copying a ``super`` object no longer
yields a settable instance) - it 500s any template that copies its context
(e.g. the admin changelist). This restores the original intent (a shallow copy
of the context with a fresh ``dicts`` list) in a 3.14-safe way.

Remove this once Django is upgraded to a version that officially supports
Python 3.14 (Django 6.0+).
"""
import sys

from django.template import context as _ctx


def _basecontext_copy(self):
    duplicate = self.__class__.__new__(self.__class__)
    duplicate.__dict__.update(self.__dict__)
    duplicate.dicts = self.dicts[:]
    return duplicate


def apply():
    """Apply the fix only if this Django/Python combination actually needs it -
    a no-op on Django 6.0+ (which copies contexts safely) and on Python < 3.14."""
    if sys.version_info < (3, 14):
        return
    from copy import copy
    from django.template import Context
    try:
        copy(Context())          # exercises BaseContext.__copy__
    except Exception:            # broken (Django 5.1 on 3.14) -> patch it
        _ctx.BaseContext.__copy__ = _basecontext_copy
