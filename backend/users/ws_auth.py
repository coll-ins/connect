"""A WebSocket is authorised when it connects; these keep checking while it stays open."""
import time

from channels.db import database_sync_to_async
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.utils.crypto import constant_time_compare

# A revoked user is cut off at the next push after this many seconds, at most.
RECHECK_SECONDS = 5


def live_user(scope):
    """The user the socket's session belongs to right now, or None when the
    session is gone (logout), the password changed, or the account is inactive."""
    if 'session' not in scope:
        # Real sockets always carry one (AuthMiddlewareStack); a scope built by hand has
        # only its user, which can still be checked for being switched off.
        user = scope.get('user')
        return get_user_model().objects.filter(pk=user.pk, is_active=True).first() if getattr(user, 'pk', None) else None
    key = getattr(scope['session'], 'session_key', None)
    if not key:
        return None
    data = SessionStore(session_key=key)
    uid = data.get(SESSION_KEY)
    if uid is None:
        return None
    user = get_user_model().objects.filter(pk=uid, is_active=True).first()
    if user is None or not constant_time_compare(data.get(HASH_SESSION_KEY, ''), user.get_session_auth_hash()):
        return None
    return user


class RecheckedPush:
    """Mixin for a consumer with an async `_allowed(user)`: push() sends only while access still holds."""

    _checked_until = 0.0

    async def _still_allowed(self):
        if time.monotonic() < self._checked_until:
            return True
        user = await database_sync_to_async(live_user)(self.scope)
        if user is None or not await self._allowed(user):
            return False
        self._checked_until = time.monotonic() + RECHECK_SECONDS
        return True

    async def push(self, payload):
        if not await self._still_allowed():
            await self.close(code=4403)
            return
        await self.send_json(payload)
