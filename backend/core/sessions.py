from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from rest_framework.authtoken.models import Token

from .state import session_channels

SESSION_REVOKED_CLOSE_CODE = 4002


async def kick_user_sockets(user_id, keep_device=None):
    layer = get_channel_layer()
    for channel_name, device_id in list(session_channels.get(user_id, {}).items()):
        if keep_device and device_id == keep_device:
            continue
        await layer.send(channel_name, {"type": "session.kick", "code": SESSION_REVOKED_CLOSE_CODE})


def revoke_tokens(user):
    Token.objects.filter(user=user).delete()
    async_to_sync(kick_user_sockets)(user.id)


def rotate_token(user, keep_device=None):
    with transaction.atomic():
        Token.objects.filter(user=user).delete()
        token = Token.objects.create(user=user)
    async_to_sync(kick_user_sockets)(user.id, keep_device)
    return token.key
