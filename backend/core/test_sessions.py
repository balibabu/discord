import json

from django.contrib.auth import get_user_model
from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.test import Client, TestCase, TransactionTestCase
from rest_framework.authtoken.models import Token

from config.asgi import application
from .models import Channel, Membership, Server
from .sessions import SESSION_REVOKED_CLOSE_CODE
from .state import session_channels
from .tests import ORIGIN_HEADERS, drain_events

User = get_user_model()

PASSWORD_URL = "/api/auth/logout-all/"
OLD_PASSWORD = "pass1234"
NEW_PASSWORD = "newpass1234"


def client_for(token_key, device=None):
    client = Client()
    client.defaults["HTTP_AUTHORIZATION"] = f"Token {token_key}"
    if device:
        client.defaults["HTTP_X_DEVICE_ID"] = device
    return client


def change_password(client):
    return client.post(
        "/api/auth/password/",
        json.dumps({"current_password": OLD_PASSWORD, "new_password": NEW_PASSWORD}),
        content_type="application/json",
    )


def logout_all(client, password=OLD_PASSWORD):
    return client.post(PASSWORD_URL, json.dumps({"password": password}), content_type="application/json")


class TokenRotationApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="rotator", password=OLD_PASSWORD)
        self.token = Token.objects.create(user=self.user)

    def test_password_change_rotates_token(self):
        response = change_password(client_for(self.token.key))
        self.assertEqual(response.status_code, 200)
        new_key = response.json()["token"]
        self.assertNotEqual(new_key, self.token.key)
        self.assertFalse(Token.objects.filter(key=self.token.key).exists())
        self.assertEqual(Token.objects.get(user=self.user).key, new_key)
        self.assertEqual(client_for(self.token.key).get("/api/auth/me/").status_code, 401)
        self.assertEqual(client_for(new_key).get("/api/auth/me/").status_code, 200)

    def test_password_change_actually_changes_password(self):
        change_password(client_for(self.token.key))
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password(OLD_PASSWORD))
        self.assertTrue(self.user.check_password(NEW_PASSWORD))

    def test_password_change_with_wrong_current_password_keeps_token(self):
        client = client_for(self.token.key)
        response = client.post(
            "/api/auth/password/",
            json.dumps({"current_password": "wrongpass", "new_password": NEW_PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Token.objects.filter(key=self.token.key).exists())
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(OLD_PASSWORD))

    def test_logout_all_requires_password(self):
        response = logout_all(client_for(self.token.key), password="")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Token.objects.filter(key=self.token.key).exists())

    def test_logout_all_rejects_wrong_password(self):
        response = logout_all(client_for(self.token.key), password="wrongpass")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Incorrect password.")
        self.assertTrue(Token.objects.filter(key=self.token.key).exists())

    def test_logout_all_rotates_token(self):
        response = logout_all(client_for(self.token.key))
        self.assertEqual(response.status_code, 200)
        new_key = response.json()["token"]
        self.assertNotEqual(new_key, self.token.key)
        self.assertEqual(client_for(self.token.key).get("/api/auth/me/").status_code, 401)
        self.assertEqual(client_for(new_key).get("/api/auth/me/").status_code, 200)

    def test_logout_all_requires_authentication(self):
        self.assertEqual(Client().post(PASSWORD_URL).status_code, 401)
        self.assertTrue(Token.objects.filter(key=self.token.key).exists())

    def test_login_after_rotation_returns_rotated_token(self):
        response = logout_all(client_for(self.token.key))
        new_key = response.json()["token"]
        response = Client().post(
            "/api/auth/login/", json.dumps({"username": "rotator", "password": OLD_PASSWORD}), content_type="application/json"
        )
        self.assertEqual(response.json()["token"], new_key)
        self.assertEqual(Token.objects.filter(user=self.user).count(), 1)


class LiveSessionKickTests(TransactionTestCase):
    async def _user_on_server(self, username):
        user = await database_sync_to_async(User.objects.create_user)(username=username, password=OLD_PASSWORD)
        server = await database_sync_to_async(Server.objects.create)(name=f"srv-{username}", owner=user)
        await database_sync_to_async(Membership.objects.create)(server=server, user=user, role=Membership.ROLE_OWNER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        token = await database_sync_to_async(Token.objects.create)(user=user)
        return user, server, channel, token

    async def _connect(self, server, token_key, device):
        comm = WebsocketCommunicator(
            application, f"/ws/chat/{server.id}/?token={token_key}&device={device}", headers=ORIGIN_HEADERS
        )
        connected, code = await comm.connect()
        self.assertTrue(connected, code)
        await drain_events(comm)
        return comm

    async def _assert_kicked(self, comm):
        message = await comm.receive_output(timeout=2)
        self.assertEqual(message["type"], "websocket.close")
        self.assertEqual(message["code"], SESSION_REVOKED_CLOSE_CODE)
        await comm.disconnect()

    async def _assert_alive(self, comm, channel, content="still here"):
        await comm.send_json_to({"type": "message", "channel_id": channel.id, "content": content})
        event = await comm.receive_json_from(timeout=2)
        self.assertEqual(event["kind"], "message")
        self.assertEqual(event["message"]["content"], content)

    async def test_password_change_kicks_only_other_devices(self):
        user, server, channel, token = await self._user_on_server("kicked")
        here = await self._connect(server, token.key, "here")
        there = await self._connect(server, token.key, "there")
        await drain_events(here)

        response = await database_sync_to_async(lambda: change_password(client_for(token.key, "here")))()
        self.assertEqual(response.status_code, 200)
        new_key = response.json()["token"]

        await self._assert_kicked(there)
        self.assertTrue(await here.receive_nothing(timeout=0.3))
        await self._assert_alive(here, channel)

        rejected = WebsocketCommunicator(
            application, f"/ws/chat/{server.id}/?token={token.key}&device=there", headers=ORIGIN_HEADERS
        )
        connected, code = await rejected.connect()
        self.assertFalse(connected)
        self.assertEqual(code, 4001)
        rejoined = await self._connect(server, new_key, "there")
        await rejoined.disconnect()
        await here.disconnect()

    async def test_logout_all_kicks_only_other_devices(self):
        user, server, channel, token = await self._user_on_server("loggedout")
        here = await self._connect(server, token.key, "here")
        there = await self._connect(server, token.key, "there")
        await drain_events(here)

        response = await database_sync_to_async(lambda: logout_all(client_for(token.key, "here")))()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["token"])

        await self._assert_kicked(there)
        self.assertTrue(await here.receive_nothing(timeout=0.3))
        await self._assert_alive(here, channel)
        await here.disconnect()

    async def test_logout_all_without_device_kicks_every_socket(self):
        user, server, channel, token = await self._user_on_server("nodevice")
        here = await self._connect(server, token.key, "here")
        there = await self._connect(server, token.key, "there")
        await drain_events(here)

        response = await database_sync_to_async(lambda: logout_all(client_for(token.key)))()
        self.assertEqual(response.status_code, 200)

        await self._assert_kicked(there)
        await self._assert_kicked(here)
        self.assertFalse(session_channels.get(user.id))

    async def test_logout_all_leaves_other_users_connected(self):
        user, server, channel, token = await self._user_on_server("owner")
        other_user, other_server, other_channel, other_token = await self._user_on_server("bystander")
        here = await self._connect(server, token.key, "here")
        bystander = await self._connect(other_server, other_token.key, "bystander")

        response = await database_sync_to_async(lambda: logout_all(client_for(token.key)))()
        self.assertEqual(response.status_code, 200)

        await self._assert_kicked(here)
        self.assertTrue(await bystander.receive_nothing(timeout=0.3))
        await self._assert_alive(bystander, other_channel)
        await bystander.disconnect()

    async def test_session_kick_defaults_to_conflict_code(self):
        user, server, channel, token = await self._user_on_server("conflict")
        comm = await self._connect(server, token.key, "here")
        channel_name = next(iter(session_channels[user.id]))
        await get_channel_layer().send(channel_name, {"type": "session.kick"})
        message = await comm.receive_output(timeout=2)
        self.assertEqual(message["code"], 4010)
        await comm.disconnect()
