import json
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.utils import timezone
from rest_framework.authtoken.models import Token

from config.asgi import application
from .consumers import ChatConsumer
from .models import Channel, ChannelReadState, Membership, Message, Reaction, Server
from .serializers import MessageSerializer

User = get_user_model()

ORIGIN_HEADERS = [(b"origin", b"http://localhost")]


async def drain_events(comm):
    while not await comm.receive_nothing():
        await comm.receive_json_from()


class MessageEditDeleteTests(TransactionTestCase):
    async def test_edit_and_delete_own_message(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="owner", password="pass1234")
        other = await database_sync_to_async(User.objects.create_user)(username="intruder", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        await database_sync_to_async(Membership.objects.create)(server=server, user=other, role=Membership.ROLE_MEMBER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        message = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=owner, content="original"
        )
        other_message = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=other, content="keep off"
        )

        owner_token = await database_sync_to_async(lambda: Token.objects.create(user=owner).key)()
        other_token = await database_sync_to_async(lambda: Token.objects.create(user=other).key)()

        owner_comm = WebsocketCommunicator(application, f"/ws/chat/{server.id}/?token={owner_token}", headers=ORIGIN_HEADERS)
        other_comm = WebsocketCommunicator(application, f"/ws/chat/{server.id}/?token={other_token}", headers=ORIGIN_HEADERS)
        await owner_comm.connect()
        await other_comm.connect()
        await drain_events(owner_comm)
        await drain_events(other_comm)

        await owner_comm.send_json_to({"type": "edit-message", "message_id": message.id, "content": "updated"})
        event = await owner_comm.receive_json_from()
        self.assertEqual(event["kind"], "message-edited")
        self.assertEqual(event["message"]["content"], "updated")
        self.assertIsNotNone(event["message"]["edited_at"])
        await drain_events(other_comm)

        await owner_comm.send_json_to({"type": "delete-message", "message_id": message.id})
        event = await owner_comm.receive_json_from()
        self.assertEqual(event["kind"], "message-deleted")
        self.assertEqual(event["message_id"], message.id)
        self.assertEqual(event["channel_id"], channel.id)
        await drain_events(other_comm)

        exists = await database_sync_to_async(lambda: Message.objects.filter(id=message.id).exists())()
        self.assertFalse(exists)

        victim = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=owner, content="victim"
        )
        await other_comm.send_json_to({"type": "edit-message", "message_id": victim.id, "content": "hijack"})
        await other_comm.send_json_to({"type": "delete-message", "message_id": victim.id})
        self.assertTrue(await owner_comm.receive_nothing(timeout=0.3))

        await database_sync_to_async(victim.refresh_from_db)()
        self.assertEqual(victim.content, "victim")

        await owner_comm.disconnect()
        await other_comm.disconnect()


class MessageReplyTests(TransactionTestCase):
    async def _connect(self, server, user):
        token = await database_sync_to_async(lambda: Token.objects.create(user=user).key)()
        comm = WebsocketCommunicator(application, f"/ws/chat/{server.id}/?token={token}", headers=ORIGIN_HEADERS)
        await comm.connect()
        await drain_events(comm)
        return comm

    async def test_send_reply_includes_nested_target(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="replier", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        original = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=owner, content="original"
        )
        comm = await self._connect(server, owner)

        await comm.send_json_to(
            {"type": "message", "channel_id": channel.id, "content": "a reply", "reply_to_id": original.id}
        )
        event = await comm.receive_json_from()
        self.assertEqual(event["kind"], "message")
        self.assertEqual(event["message"]["content"], "a reply")
        self.assertEqual(event["message"]["reply_to"]["id"], original.id)
        self.assertEqual(event["message"]["reply_to"]["author"]["username"], "replier")
        self.assertEqual(event["message"]["reply_to"]["content"], "original")

        reply = await database_sync_to_async(Message.objects.get)(content="a reply")
        self.assertEqual(reply.reply_to_id, original.id)
        await comm.disconnect()

    async def test_reply_with_invalid_target_is_ignored(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="badreply", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        comm = await self._connect(server, owner)

        await comm.send_json_to(
            {"type": "message", "channel_id": channel.id, "content": "orphan", "reply_to_id": 999999}
        )
        self.assertTrue(await comm.receive_nothing(timeout=0.3))
        self.assertFalse(
            await database_sync_to_async(lambda: Message.objects.filter(content="orphan").exists())()
        )
        await comm.disconnect()

    async def test_reply_target_from_other_channel_is_rejected(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="crossreply", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        source = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        other = await database_sync_to_async(Channel.objects.create)(server=server, name="random", type=Channel.TYPE_TEXT)
        original = await database_sync_to_async(Message.objects.create)(
            channel=other, author=owner, content="other channel"
        )
        comm = await self._connect(server, owner)

        await comm.send_json_to(
            {"type": "message", "channel_id": source.id, "content": "cross reply", "reply_to_id": original.id}
        )
        self.assertTrue(await comm.receive_nothing(timeout=0.3))
        self.assertFalse(
            await database_sync_to_async(lambda: Message.objects.filter(content="cross reply").exists())()
        )
        await comm.disconnect()

    async def test_deleting_original_nulls_reply_reference(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="delreply", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        original = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=owner, content="original"
        )
        reply = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=owner, content="a reply", reply_to=original
        )
        comm = await self._connect(server, owner)

        await comm.send_json_to({"type": "delete-message", "message_id": original.id})
        event = await comm.receive_json_from()
        self.assertEqual(event["kind"], "message-deleted")

        await database_sync_to_async(reply.refresh_from_db)()
        self.assertIsNone(reply.reply_to)
        serialized = await database_sync_to_async(lambda: MessageSerializer(reply).data)()
        self.assertIsNone(serialized["reply_to"])
        await comm.disconnect()


class MessageReactionTests(TransactionTestCase):
    async def _connect(self, server, user):
        token = await database_sync_to_async(lambda: Token.objects.create(user=user).key)()
        comm = WebsocketCommunicator(application, f"/ws/chat/{server.id}/?token={token}", headers=ORIGIN_HEADERS)
        await comm.connect()
        await drain_events(comm)
        return comm

    async def test_react_toggles_and_groups(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="reactowner", password="pass1234")
        member = await database_sync_to_async(User.objects.create_user)(username="reactmember", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        await database_sync_to_async(Membership.objects.create)(server=server, user=member, role=Membership.ROLE_MEMBER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        message = await database_sync_to_async(Message.objects.create)(
            channel=channel, author=owner, content="react to me"
        )
        owner_comm = ChatConsumer()
        owner_comm.user = owner
        owner_comm.server_id = server.id
        member_comm = ChatConsumer()
        member_comm.user = member
        member_comm.server_id = server.id

        data = await owner_comm.react_message_db(message.id, "👍")
        self.assertEqual(
            data["reactions"],
            [{"emoji": "👍", "users": [{"id": owner.id, "username": "reactowner"}]}],
        )

        data = await member_comm.react_message_db(message.id, "👍")
        self.assertEqual(len(data["reactions"][0]["users"]), 2)

        data = await member_comm.react_message_db(message.id, "👍")
        self.assertEqual(
            data["reactions"],
            [{"emoji": "👍", "users": [{"id": owner.id, "username": "reactowner"}]}],
        )

        data = await owner_comm.react_message_db(message.id, "🔥")
        self.assertEqual(len(data["reactions"]), 2)

        self.assertIsNone(await owner_comm.react_message_db(999999, "👍"))
        count = await database_sync_to_async(lambda: Reaction.objects.filter(message_id=message.id).count())()
        self.assertEqual(count, 2)

    async def test_react_ignores_bad_payloads(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="badreact", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        channel = await database_sync_to_async(Channel.objects.create)(server=server, name="general", type=Channel.TYPE_TEXT)
        message = await database_sync_to_async(Message.objects.create)(channel=channel, author=owner, content="target")
        comm = await self._connect(server, owner)

        await comm.send_json_to({"type": "react-message", "message_id": message.id, "emoji": "   "})
        await comm.send_json_to({"type": "react-message", "message_id": 999999, "emoji": "🔥"})
        self.assertTrue(await comm.receive_nothing(timeout=0.3))

        count = await database_sync_to_async(lambda: Reaction.objects.count())()
        self.assertEqual(count, 0)
        await comm.disconnect()


class SignupGateTests(TestCase):
    url = "/api/auth/register/"

    def _client(self):
        from django.test import Client

        return Client()

    def _register(self, username="gateuser"):
        return self._client().post(
            self.url, {"username": username, "password": "pass1234"}
        )

    def test_disabled_rejects_signup(self):
        with override_settings(SIGNUP_ENABLED=False):
            response = self._register()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Registration is disabled.")
        self.assertFalse(User.objects.filter(username="gateuser").exists())

    def test_disabled_reports_flag(self):
        with override_settings(SIGNUP_ENABLED=False):
            response = self._client().get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"signup_enabled": False})

    def test_enabled_allows_signup(self):
        with override_settings(SIGNUP_ENABLED=True):
            response = self._register()
        self.assertEqual(response.status_code, 201)
        self.assertIn("token", response.json())
        self.assertTrue(User.objects.filter(username="gateuser").exists())

    def test_enabled_reports_flag(self):
        with override_settings(SIGNUP_ENABLED=True):
            response = self._client().get(self.url)
        self.assertEqual(response.json(), {"signup_enabled": True})

    def test_disabled_does_not_affect_login(self):
        User.objects.create_user(username="existing", password="pass1234")
        with override_settings(SIGNUP_ENABLED=False):
            response = self._client().post(
                "/api/auth/login/", {"username": "existing", "password": "pass1234"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn("token", response.json())


class AvatarTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="avuser", password="pass1234")
        self.token = Token.objects.create(user=self.user)
        self.media_root = Path(tempfile.mkdtemp(prefix="nexus-test-media-"))
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

    def _client(self):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {self.token.key}"
        return client

    def _patch_multipart(self, client, data):
        return client.patch(
            "/api/auth/me/",
            data=encode_multipart(BOUNDARY, data),
            content_type=MULTIPART_CONTENT,
        )

    def test_default_avatar_is_empty(self):
        response = self._client().get("/api/auth/me/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["avatar"], "")

    def test_upload_avatar_returns_media_url(self):
        upload = SimpleUploadedFile("me.png", b"filedata", content_type="image/png")
        response = self._patch_multipart(self._client(), {"avatar": upload})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["avatar"].startswith("/media/avatars/"))
        self.user.refresh_from_db()
        self.assertIn("avatars/", self.user.avatar_image.name)

    def test_upload_replaces_previous_avatar(self):
        first = SimpleUploadedFile("one.png", b"one", content_type="image/png")
        second = SimpleUploadedFile("two.png", b"two", content_type="image/png")
        client = self._client()
        self._patch_multipart(client, {"avatar": first})
        self.user.refresh_from_db()
        old_name = self.user.avatar_image.name
        response = self._patch_multipart(client, {"avatar": second})
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertNotEqual(self.user.avatar_image.name, old_name)
        self.assertFalse((self.media_root / old_name).exists())

    def test_remove_avatar(self):
        upload = SimpleUploadedFile("me.png", b"filedata", content_type="image/png")
        client = self._client()
        self._patch_multipart(client, {"avatar": upload})
        response = client.patch("/api/auth/me/", data='{"avatar": ""}', content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["avatar"], "")
        self.user.refresh_from_db()
        self.assertFalse(self.user.avatar_image)

    def test_upload_rejects_non_image(self):
        upload = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        response = self._patch_multipart(self._client(), {"avatar": upload})
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.avatar_image)

    def test_upload_rejects_oversized_image(self):
        upload = SimpleUploadedFile("big.png", b"x" * (settings.MAX_AVATAR_SIZE + 1), content_type="image/png")
        response = self._patch_multipart(self._client(), {"avatar": upload})
        self.assertEqual(response.status_code, 413)
        self.user.refresh_from_db()
        self.assertFalse(self.user.avatar_image)

    def test_avatar_included_for_other_users(self):
        upload = SimpleUploadedFile("me.png", b"filedata", content_type="image/png")
        self._patch_multipart(self._client(), {"avatar": upload})
        response = self._client().get("/api/users/")
        entry = next(u for u in response.data if u["id"] == self.user.id)
        self.assertTrue(entry["avatar"].startswith("/media/avatars/"))


class UploadTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="upowner", password="pass1234")
        self.outsider = User.objects.create_user(username="upoutsider", password="pass1234")
        self.server = Server.objects.create(name="srv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        self.channel = Channel.objects.create(server=self.server, name="general", type=Channel.TYPE_TEXT)
        self.owner_token = Token.objects.create(user=self.owner)
        self.outsider_token = Token.objects.create(user=self.outsider)
        self.url = f"/api/servers/{self.server.id}/channels/{self.channel.id}/upload/"
        self.media_root = Path(tempfile.mkdtemp(prefix="nexus-test-media-"))
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

    def _client(self, token):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {token.key}"
        return client

    def test_upload_creates_message_with_attachment(self):
        upload = SimpleUploadedFile("pic.png", b"filedata", content_type="image/png")
        response = self._client(self.owner_token).post(
            self.url, {"file": upload, "content": "look at this"}
        )
        self.assertEqual(response.status_code, 201)
        message = Message.objects.get(channel=self.channel)
        self.assertEqual(message.content, "look at this")
        self.assertIn("uploads/", message.attachment.name)
        attachment = MessageSerializer(message).data["attachment"]
        self.assertEqual(attachment["name"], "pic.png")
        self.assertEqual(attachment["size"], 8)
        self.assertTrue(attachment["url"].startswith("/media/uploads/"))

    def test_upload_without_content(self):
        upload = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        response = self._client(self.owner_token).post(self.url, {"file": upload})
        self.assertEqual(response.status_code, 201)
        message = Message.objects.get(channel=self.channel)
        self.assertEqual(message.content, "")
        self.assertIn("uploads/", message.attachment.name)

    def test_upload_rejects_non_member(self):
        upload = SimpleUploadedFile("pic.png", b"filedata", content_type="image/png")
        response = self._client(self.outsider_token).post(self.url, {"file": upload})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Message.objects.exists())

    def test_upload_rejects_missing_file(self):
        response = self._client(self.owner_token).post(self.url, {"content": "no file"})
        self.assertEqual(response.status_code, 400)

    def test_upload_with_reply_to(self):
        original = Message.objects.create(channel=self.channel, author=self.owner, content="hi")
        upload = SimpleUploadedFile("reply.png", b"filedata", content_type="image/png")
        response = self._client(self.owner_token).post(
            self.url, {"file": upload, "content": "re", "reply_to": original.id}
        )
        self.assertEqual(response.status_code, 201)
        message = Message.objects.exclude(id=original.id).get()
        self.assertEqual(message.reply_to_id, original.id)
        data = MessageSerializer(message).data
        self.assertEqual(data["reply_to"]["id"], original.id)
        self.assertEqual(data["reply_to"]["content"], "hi")

    def test_upload_with_reply_from_other_channel_rejected(self):
        other_channel = Channel.objects.create(server=self.server, name="random", type=Channel.TYPE_TEXT)
        original = Message.objects.create(channel=other_channel, author=self.owner, content="hi")
        upload = SimpleUploadedFile("reply.png", b"filedata", content_type="image/png")
        response = self._client(self.owner_token).post(
            self.url, {"file": upload, "content": "re", "reply_to": original.id}
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Message.objects.exclude(id=original.id).exists())

    def test_upload_rejects_oversized_file(self):
        upload = SimpleUploadedFile("big.bin", b"x" * (settings.MAX_UPLOAD_SIZE + 1))
        response = self._client(self.owner_token).post(self.url, {"file": upload})
        self.assertEqual(response.status_code, 413)
        self.assertFalse(Message.objects.exists())

    async def test_relay_media_reaches_only_target(self):
        owner = await database_sync_to_async(User.objects.create_user)(username="owner", password="pass1234")
        other = await database_sync_to_async(User.objects.create_user)(username="other", password="pass1234")
        server = await database_sync_to_async(Server.objects.create)(name="srv", owner=owner)
        await database_sync_to_async(Membership.objects.create)(server=server, user=owner, role=Membership.ROLE_OWNER)
        await database_sync_to_async(Membership.objects.create)(server=server, user=other, role=Membership.ROLE_MEMBER)

        owner_token = await database_sync_to_async(lambda: Token.objects.create(user=owner).key)()
        other_token = await database_sync_to_async(lambda: Token.objects.create(user=other).key)()

        owner_comm = WebsocketCommunicator(application, f"/ws/rtc/{server.id}/?token={owner_token}", headers=ORIGIN_HEADERS)
        other_comm = WebsocketCommunicator(application, f"/ws/rtc/{server.id}/?token={other_token}", headers=ORIGIN_HEADERS)
        await owner_comm.connect()
        await other_comm.connect()
        await drain_events(owner_comm)
        await drain_events(other_comm)

        await owner_comm.send_json_to(
            {"type": "relay-media", "target": other.id, "kind": "audio", "mime": "audio/webm;codecs=opus", "data": "aGVsbG8="}
        )
        event = await other_comm.receive_json_from()
        self.assertEqual(event["kind"], "media-chunk")
        self.assertEqual(event["sender"], owner.id)
        self.assertEqual(event["media_kind"], "audio")
        self.assertEqual(event["mime"], "audio/webm;codecs=opus")
        self.assertEqual(event["data"], "aGVsbG8=")
        self.assertTrue(await owner_comm.receive_nothing(timeout=0.3))

        await other_comm.send_json_to({"type": "relay-media", "target": owner.id, "kind": "bogus", "data": "aGVsbG8="})
        await other_comm.send_json_to({"type": "relay-media", "target": owner.id, "kind": "screen"})
        self.assertTrue(await owner_comm.receive_nothing(timeout=0.3))

        await owner_comm.disconnect()
        await other_comm.disconnect()


class FilesListingTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="filesowner", password="pass1234")
        self.outsider = User.objects.create_user(username="filesoutsider", password="pass1234")
        self.server = Server.objects.create(name="srv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        self.channel = Channel.objects.create(server=self.server, name="general", type=Channel.TYPE_TEXT)
        self.other = Channel.objects.create(server=self.server, name="random", type=Channel.TYPE_TEXT)
        self.owner_token = Token.objects.create(user=self.owner)
        self.outsider_token = Token.objects.create(user=self.outsider)
        self.url = f"/api/servers/{self.server.id}/files/"
        self.media_root = Path(tempfile.mkdtemp(prefix="nexus-test-media-"))
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

    def _client(self, token):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {token.key}"
        return client

    def _file_message(self, name, channel=None):
        upload = SimpleUploadedFile(name, b"data", content_type="application/octet-stream")
        return Message.objects.create(
            channel=channel or self.channel, author=self.owner, content="", attachment=upload
        )

    def _names(self, **params):
        response = self._client(self.owner_token).get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return [r["attachment"]["name"] for r in response.json()["results"]]

    def test_lists_only_attached_messages_newest_first(self):
        Message.objects.create(channel=self.channel, author=self.owner, content="no file")
        first = self._file_message("pic.png")
        second = self._file_message("notes.pdf", channel=self.other)
        response = self._client(self.owner_token).get(self.url)
        data = response.json()
        self.assertEqual([r["id"] for r in data["results"]], [second.id, first.id])
        self.assertFalse(data["has_more"])
        self.assertEqual(data["results"][0]["channel_name"], "random")
        self.assertEqual(data["results"][0]["author"]["username"], "filesowner")
        self.assertEqual(data["results"][0]["attachment"]["size"], 4)

    def test_channel_filter(self):
        self._file_message("pic.png")
        self._file_message("song.mp3", channel=self.other)
        self.assertEqual(self._names(channel_id=self.channel.id), ["pic.png"])
        self.assertEqual(self._names(channel_id=self.other.id), ["song.mp3"])
        self.assertEqual(self._names(channel_id=999999), [])
        response = self._client(self.owner_token).get(self.url, {"channel_id": "abc"})
        self.assertEqual(response.status_code, 400)

    def test_kind_filters_are_case_insensitive(self):
        self._file_message("photo.JPG")
        self._file_message("clip.WEBM")
        self._file_message("archive.zip")
        self.assertEqual(self._names(kind="images"), ["photo.JPG"])
        self.assertEqual(self._names(kind="audio"), ["clip.WEBM"])
        self.assertEqual(self._names(kind="files"), ["archive.zip"])
        self.assertEqual(self._names(kind="bogus"), ["archive.zip", "clip.WEBM", "photo.JPG"])

    def test_search_matches_file_name_only(self):
        from datetime import date

        self._file_message("Holiday Photo.JPG")
        self._file_message("notes.pdf")
        self._file_message("Holiday.pdf")
        self.assertEqual(self._names(q="holiday"), ["Holiday.pdf", "Holiday_Photo.JPG"])
        self.assertEqual(self._names(q="HOLIDAY PHOTO"), ["Holiday_Photo.JPG"])
        self.assertEqual(self._names(q="holiday photo"), ["Holiday_Photo.JPG"])
        self.assertEqual(self._names(q=".pdf"), ["Holiday.pdf", "notes.pdf"])
        self.assertEqual(self._names(q="pdf", kind="images"), [])
        self.assertEqual(self._names(q=str(date.today().year)), [])
        self.assertEqual(self._names(q="   "), ["Holiday.pdf", "notes.pdf", "Holiday_Photo.JPG"])

    def test_before_pagination(self):
        messages = [self._file_message(f"file{index}.txt") for index in range(3)]
        response = self._client(self.owner_token).get(self.url, {"before": messages[2].id})
        data = response.json()
        self.assertEqual([r["id"] for r in data["results"]], [messages[1].id, messages[0].id])
        self.assertFalse(data["has_more"])
        response = self._client(self.owner_token).get(self.url, {"before": "abc"})
        self.assertEqual(response.status_code, 400)

    def test_has_more_at_page_limit(self):
        messages = [self._file_message(f"file{index}.txt") for index in range(51)]
        response = self._client(self.owner_token).get(self.url)
        data = response.json()
        self.assertEqual(len(data["results"]), 50)
        self.assertTrue(data["has_more"])
        self.assertEqual(data["results"][0]["id"], messages[-1].id)
        older = self._client(self.owner_token).get(self.url, {"before": data["results"][-1]["id"]}).json()
        self.assertEqual([r["id"] for r in older["results"]], [messages[0].id])
        self.assertFalse(older["has_more"])

    def test_rejects_non_member(self):
        self._file_message("pic.png")
        self.assertEqual(self._client(self.outsider_token).get(self.url).status_code, 403)


class ChannelDeleteTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="chdelowner", password="pass1234")
        self.member = User.objects.create_user(username="chdelmember", password="pass1234")
        self.outsider = User.objects.create_user(username="chdeloutsider", password="pass1234")
        self.server = Server.objects.create(name="srv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        Membership.objects.create(server=self.server, user=self.member, role=Membership.ROLE_MEMBER)
        self.channel = Channel.objects.create(server=self.server, name="general", type=Channel.TYPE_TEXT)
        Message.objects.create(channel=self.channel, author=self.owner, content="hi")
        self.owner_token = Token.objects.create(user=self.owner)
        self.member_token = Token.objects.create(user=self.member)
        self.outsider_token = Token.objects.create(user=self.outsider)
        self.url = f"/api/servers/{self.server.id}/channels/{self.channel.id}/"

    def _client(self, token):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {token.key}"
        return client

    def _delete(self, token, payload):
        return self._client(token).delete(
            self.url, json.dumps(payload), content_type="application/json"
        )

    def test_owner_deletes_channel_with_password(self):
        response = self._delete(self.owner_token, {"password": "pass1234"})
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Channel.objects.filter(id=self.channel.id).exists())
        self.assertFalse(Message.objects.exists())

    def test_wrong_password_rejected(self):
        response = self._delete(self.owner_token, {"password": "wrongpass"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Incorrect password.")
        self.assertTrue(Channel.objects.filter(id=self.channel.id).exists())

    def test_missing_password_rejected(self):
        response = self._delete(self.owner_token, {})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Channel.objects.filter(id=self.channel.id).exists())

    def test_member_cannot_delete(self):
        response = self._delete(self.member_token, {"password": "pass1234"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Channel.objects.filter(id=self.channel.id).exists())

    def test_outsider_rejected(self):
        response = self._delete(self.outsider_token, {"password": "pass1234"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Channel.objects.filter(id=self.channel.id).exists())


class ServerSettingsTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="srvowner", password="pass1234")
        self.member = User.objects.create_user(username="srvmember", password="pass1234")
        self.outsider = User.objects.create_user(username="srvoutsider", password="pass1234")
        self.server = Server.objects.create(name="srv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        Membership.objects.create(server=self.server, user=self.member, role=Membership.ROLE_MEMBER)
        Channel.objects.create(server=self.server, name="general", type=Channel.TYPE_TEXT)
        self.owner_token = Token.objects.create(user=self.owner)
        self.member_token = Token.objects.create(user=self.member)
        self.outsider_token = Token.objects.create(user=self.outsider)
        self.url = f"/api/servers/{self.server.id}/"
        self.media_root = Path(tempfile.mkdtemp(prefix="nexus-test-media-"))
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

    def _client(self, token):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {token.key}"
        return client

    def _patch_json(self, token, payload):
        return self._client(token).patch(
            self.url, json.dumps(payload), content_type="application/json"
        )

    def _patch_multipart(self, token, data):
        return self._client(token).patch(
            self.url, data=encode_multipart(BOUNDARY, data), content_type=MULTIPART_CONTENT
        )

    def _delete(self, token, payload):
        return self._client(token).delete(
            self.url, json.dumps(payload), content_type="application/json"
        )

    def test_owner_renames_and_reorders(self):
        response = self._patch_json(self.owner_token, {"name": "Renamed", "position": 5})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["name"], "Renamed")
        self.assertEqual(response.data["position"], 5)
        self.server.refresh_from_db()
        self.assertEqual(self.server.name, "Renamed")
        self.assertEqual(self.server.position, 5)

    def test_default_icon_fields(self):
        response = self._client(self.owner_token).get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["icon_url"], "")
        self.assertEqual(response.data["position"], 0)
        self.assertEqual(response.data["icon"], "S")

    def test_rename_requires_name(self):
        response = self._patch_json(self.owner_token, {"name": "   "})
        self.assertEqual(response.status_code, 400)
        self.server.refresh_from_db()
        self.assertEqual(self.server.name, "srv")

    def test_position_must_be_number(self):
        response = self._patch_json(self.owner_token, {"position": "abc"})
        self.assertEqual(response.status_code, 400)

    def test_member_cannot_patch(self):
        response = self._patch_json(self.member_token, {"name": "Hacked"})
        self.assertEqual(response.status_code, 403)
        self.server.refresh_from_db()
        self.assertEqual(self.server.name, "srv")

    def test_outsider_cannot_patch(self):
        response = self._patch_json(self.outsider_token, {"name": "Hacked"})
        self.assertEqual(response.status_code, 403)

    def test_upload_icon_returns_media_url(self):
        upload = SimpleUploadedFile("icon.png", b"filedata", content_type="image/png")
        response = self._patch_multipart(self.owner_token, {"icon": upload})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["icon_url"].startswith("/media/server_icons/"))
        self.server.refresh_from_db()
        self.assertIn("server_icons/", self.server.icon_image.name)

    def test_upload_replaces_previous_icon(self):
        first = SimpleUploadedFile("one.png", b"one", content_type="image/png")
        second = SimpleUploadedFile("two.png", b"two", content_type="image/png")
        self._patch_multipart(self.owner_token, {"icon": first})
        self.server.refresh_from_db()
        old_name = self.server.icon_image.name
        response = self._patch_multipart(self.owner_token, {"icon": second})
        self.assertEqual(response.status_code, 200)
        self.server.refresh_from_db()
        self.assertNotEqual(self.server.icon_image.name, old_name)
        self.assertFalse((self.media_root / old_name).exists())

    def test_remove_icon(self):
        upload = SimpleUploadedFile("icon.png", b"filedata", content_type="image/png")
        self._patch_multipart(self.owner_token, {"icon": upload})
        response = self._patch_json(self.owner_token, {"icon": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["icon_url"], "")
        self.server.refresh_from_db()
        self.assertFalse(self.server.icon_image)

    def test_upload_rejects_non_image(self):
        upload = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        response = self._patch_multipart(self.owner_token, {"icon": upload})
        self.assertEqual(response.status_code, 400)
        self.server.refresh_from_db()
        self.assertFalse(self.server.icon_image)

    def test_upload_rejects_oversized_image(self):
        upload = SimpleUploadedFile("big.png", b"x" * (settings.MAX_AVATAR_SIZE + 1), content_type="image/png")
        response = self._patch_multipart(self.owner_token, {"icon": upload})
        self.assertEqual(response.status_code, 413)
        self.server.refresh_from_db()
        self.assertFalse(self.server.icon_image)

    def test_owner_deletes_server_with_password(self):
        response = self._delete(self.owner_token, {"password": "pass1234"})
        self.assertEqual(response.status_code, 204)
        self.assertFalse(Server.objects.filter(id=self.server.id).exists())
        self.assertFalse(Channel.objects.exists())

    def test_delete_wrong_password_rejected(self):
        response = self._delete(self.owner_token, {"password": "wrongpass"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Server.objects.filter(id=self.server.id).exists())

    def test_delete_missing_password_rejected(self):
        response = self._delete(self.owner_token, {})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Server.objects.filter(id=self.server.id).exists())

    def test_member_cannot_delete(self):
        response = self._delete(self.member_token, {"password": "pass1234"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Server.objects.filter(id=self.server.id).exists())

    def test_outsider_cannot_delete(self):
        response = self._delete(self.outsider_token, {"password": "pass1234"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Server.objects.filter(id=self.server.id).exists())


class ServerBootstrapTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="bootowner", password="pass1234")
        self.outsider = User.objects.create_user(username="bootoutsider", password="pass1234")
        self.server = Server.objects.create(name="bootsrv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        self.text_channel = Channel.objects.create(
            server=self.server, name="general", type=Channel.TYPE_TEXT
        )
        self.voice_channel = Channel.objects.create(
            server=self.server, name="talk", type=Channel.TYPE_VOICE
        )
        self.owner_token = Token.objects.create(user=self.owner)
        self.outsider_token = Token.objects.create(user=self.outsider)
        self.url = f"/api/servers/{self.server.id}/"

    def _client(self, token):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {token.key}"
        return client

    def _message(self, channel, content, pinned=False):
        message = Message.objects.create(
            channel=channel, author=self.owner, content=content, pinned=pinned
        )
        Message.objects.filter(id=message.id).update(
            created_at=timezone.now() + timedelta(seconds=message.id)
        )
        return Message.objects.get(id=message.id)

    def test_detail_includes_channel_messages(self):
        first = self._message(self.text_channel, "first")
        second = self._message(self.text_channel, "second")
        response = self._client(self.owner_token).get(self.url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            [m["id"] for m in data["messages"][str(self.text_channel.id)]],
            [first.id, second.id],
        )
        self.assertFalse(data["has_more"][str(self.text_channel.id)])
        self.assertNotIn(str(self.voice_channel.id), data["messages"])

    def test_detail_caps_at_50_with_has_more(self):
        for i in range(51):
            self._message(self.text_channel, f"m{i}")
        response = self._client(self.owner_token).get(self.url)
        data = response.json()
        messages = data["messages"][str(self.text_channel.id)]
        self.assertEqual(len(messages), 50)
        self.assertEqual(messages[0]["content"], "m1")
        self.assertEqual(messages[-1]["content"], "m50")
        self.assertTrue(data["has_more"][str(self.text_channel.id)])

    def test_detail_includes_pinned(self):
        self._message(self.text_channel, "plain")
        pinned = self._message(self.text_channel, "pinned", pinned=True)
        response = self._client(self.owner_token).get(self.url)
        data = response.json()
        self.assertEqual(
            [m["id"] for m in data["pinned"][str(self.text_channel.id)]], [pinned.id]
        )

    def test_outsider_rejected(self):
        response = self._client(self.outsider_token).get(self.url)
        self.assertEqual(response.status_code, 403)


class MessagePaginationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="pgowner", password="pass1234")
        self.server = Server.objects.create(name="srv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        self.channel = Channel.objects.create(server=self.server, name="general", type=Channel.TYPE_TEXT)
        self.token = Token.objects.create(user=self.owner)
        self.url = f"/api/servers/{self.server.id}/channels/{self.channel.id}/messages/"

    def _client(self):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {self.token.key}"
        return client

    def _message(self, content):
        message = Message.objects.create(channel=self.channel, author=self.owner, content=content)
        Message.objects.filter(id=message.id).update(
            created_at=timezone.now() + timedelta(seconds=message.id)
        )
        return Message.objects.get(id=message.id)

    def test_after_returns_page_following_cursor(self):
        created = [self._message(f"m{i}") for i in range(120)]
        data = self._client().get(self.url, {"after": created[9].id}).json()
        self.assertEqual([m["id"] for m in data["messages"]], [m.id for m in created[10:60]])
        self.assertTrue(data["has_more"])

    def test_after_chains_to_next_page(self):
        created = [self._message(f"m{i}") for i in range(120)]
        first = self._client().get(self.url, {"after": created[9].id}).json()
        data = self._client().get(self.url, {"after": first["messages"][-1]["id"]}).json()
        self.assertEqual([m["id"] for m in data["messages"]], [m.id for m in created[60:110]])
        self.assertTrue(data["has_more"])

    def test_after_returns_remaining_without_more(self):
        created = [self._message(f"m{i}") for i in range(15)]
        data = self._client().get(self.url, {"after": created[9].id}).json()
        self.assertEqual([m["id"] for m in data["messages"]], [m.id for m in created[10:]])
        self.assertFalse(data["has_more"])

    def test_before_returns_page_ending_at_cursor(self):
        created = [self._message(f"m{i}") for i in range(120)]
        data = self._client().get(self.url, {"before": created[109].id}).json()
        self.assertEqual([m["id"] for m in data["messages"]], [m.id for m in created[59:109]])
        self.assertTrue(data["has_more"])


class ReadStateTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="readowner", password="pass1234")
        self.member = User.objects.create_user(username="readmember", password="pass1234")
        self.outsider = User.objects.create_user(username="readoutsider", password="pass1234")
        self.server = Server.objects.create(name="srv", owner=self.owner)
        Membership.objects.create(server=self.server, user=self.owner, role=Membership.ROLE_OWNER)
        Membership.objects.create(server=self.server, user=self.member, role=Membership.ROLE_MEMBER)
        self.channel = Channel.objects.create(server=self.server, name="general", type=Channel.TYPE_TEXT)
        self.owner_token = Token.objects.create(user=self.owner)
        self.member_token = Token.objects.create(user=self.member)
        self.outsider_token = Token.objects.create(user=self.outsider)
        self.detail_url = f"/api/servers/{self.server.id}/"
        self.read_url = f"/api/servers/{self.server.id}/channels/{self.channel.id}/read/"

    def _client(self, token):
        from django.test import Client

        client = Client()
        client.defaults["HTTP_AUTHORIZATION"] = f"Token {token.key}"
        return client

    def _channel_entry(self, response):
        return next(c for c in response.json()["channels"] if c["id"] == self.channel.id)

    def test_channel_without_read_state_is_not_unread(self):
        Message.objects.create(channel=self.channel, author=self.owner, content="old")
        response = self._client(self.member_token).get(self.detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self._channel_entry(response)["unread"])

    def test_new_message_marks_channel_unread(self):
        response = self._client(self.member_token).post(self.read_url)
        self.assertEqual(response.status_code, 200)
        Message.objects.create(channel=self.channel, author=self.owner, content="new")
        response = self._client(self.member_token).get(self.detail_url)
        self.assertTrue(self._channel_entry(response)["unread"])

    def test_mark_read_clears_unread(self):
        self._client(self.member_token).post(self.read_url)
        message = Message.objects.create(channel=self.channel, author=self.owner, content="new")
        response = self._client(self.member_token).post(self.read_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            ChannelReadState.objects.get(channel=self.channel, user=self.member).last_read_id,
            message.id,
        )
        response = self._client(self.member_token).get(self.detail_url)
        self.assertFalse(self._channel_entry(response)["unread"])

    def test_voice_channels_never_unread(self):
        voice = Channel.objects.create(server=self.server, name="Voice", type=Channel.TYPE_VOICE)
        self._client(self.member_token).post(f"/api/servers/{self.server.id}/channels/{voice.id}/read/")
        Message.objects.create(channel=self.channel, author=self.owner, content="x")
        self._client(self.member_token).post(self.read_url)
        response = self._client(self.member_token).get(self.detail_url)
        entry = next(c for c in response.json()["channels"] if c["id"] == voice.id)
        self.assertFalse(entry["unread"])

    def test_read_rejects_non_member(self):
        response = self._client(self.outsider_token).post(self.read_url)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(ChannelReadState.objects.exists())

    def test_read_rejects_unknown_channel(self):
        response = self._client(self.member_token).post(
            f"/api/servers/{self.server.id}/channels/999999/read/"
        )
        self.assertEqual(response.status_code, 404)

    def test_servers_list_has_unread_flag(self):
        Message.objects.create(channel=self.channel, author=self.owner, content="old")
        self._client(self.member_token).post(self.read_url)
        Message.objects.create(channel=self.channel, author=self.owner, content="new")
        response = self._client(self.member_token).get("/api/servers/")
        self.assertTrue(response.json()[0]["has_unread"])
        self._client(self.member_token).post(self.read_url)
        response = self._client(self.member_token).get("/api/servers/")
        self.assertFalse(response.json()[0]["has_unread"])
