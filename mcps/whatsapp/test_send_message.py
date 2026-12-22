import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
from beeper_desktop_api import APIConnectionError, APITimeoutError, InternalServerError, NotFoundError, UnprocessableEntityError
from fastmcp import Client
from fastmcp.exceptions import ToolError

import server

WA_CHAT = "!wa:beeper.local"
WA_CHAT_2 = "!wa2:beeper.local"
TG_CHAT = "!tg:beeper.local"


def _req():
    return httpx.Request("POST", "http://fake-beeper/v1")


def _status_error(cls, code, message):
    return cls(message, response=httpx.Response(code, request=_req()), body=None)


class FakeChats:
    def __init__(self, client):
        self.client = client

    def retrieve(self, chat_id, **kwargs):
        self.client.calls.append(("chats.retrieve", chat_id))
        chat = self.client.chats_by_id.get(chat_id)
        if chat is None:
            raise _status_error(NotFoundError, 404, f"Chat not found: {chat_id}")
        return chat


class FakeMessages:
    def __init__(self, client):
        self.client = client

    def send(self, chat_id, **kwargs):
        self.client.sends.append({"chat_id": chat_id, **kwargs, "options": dict(self.client.options)})
        if self.client.send_error is not None:
            raise self.client.send_error()
        pending = f"m{len(self.client.sends)}"
        self.client.messages_by_id[(chat_id, pending)] = {"id": f"final-{pending}", "chatID": chat_id}
        return SimpleNamespace(chat_id=chat_id, pending_message_id=pending)

    def search(self, chat_ids, date_after=None, **kwargs):
        self.client.calls.append(("messages.search", tuple(chat_ids), date_after))
        return [m for m in self.client.history if m["chatID"] in chat_ids]


class FakeClient:
    def __init__(self):
        self.chats_by_id = {
            WA_CHAT: {"id": WA_CHAT, "accountID": "whatsapp.51900000000", "type": "single"},
            WA_CHAT_2: {"id": WA_CHAT_2, "accountID": "whatsapp.51900000000", "type": "group"},
            TG_CHAT: {"id": TG_CHAT, "accountID": "telegram", "type": "single"},
        }
        self.messages_by_id = {(WA_CHAT, "old-1"): {"id": "old-1", "chatID": WA_CHAT}}
        self.history = []
        self.sends = []
        self.calls = []
        self.options = {}
        self.send_error = None
        self.chats = FakeChats(self)
        self.messages = FakeMessages(self)

    def with_options(self, **kwargs):
        self.options = kwargs
        return self

    def get(self, path, cast_to=object, **kwargs):
        self.calls.append(("get", path))
        _, _, chat_id, _, message_id = path.strip("/").split("/", 4)
        msg = self.messages_by_id.get((chat_id, message_id))
        if msg is None:
            raise _status_error(NotFoundError, 404, "Message not found")
        return msg


def _refuse_real_client():
    raise AssertionError("a test tried to build the real Beeper client")


class SendMessageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeClient()
        self.saved = {
            "_client": server._client,
            "build_client": server.build_client,
            "_SENT_PATH": server._SENT_PATH,
            "_RESOLVE_WAIT_SECONDS": server._RESOLVE_WAIT_SECONDS,
        }
        server.build_client = _refuse_real_client
        server._client = self.fake
        server._SENT_PATH = Path(self.tmp.name) / "sent.json"
        server._RESOLVE_WAIT_SECONDS = 0
        server._log.disabled = True

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(server, name, value)
        server._log.disabled = False
        self.tmp.cleanup()

    def send(self, chat_id=WA_CHAT, text="hola", client_key="k1", reply_to_message_id=None):
        return json.loads(server.whatsapp_send_message(chat_id, text, client_key, reply_to_message_id))

    def assert_error(self, code, **kwargs):
        with self.assertRaises(ToolError) as ctx:
            self.send(**kwargs)
        self.assertTrue(str(ctx.exception).startswith(f"{code}:"), str(ctx.exception))
        return str(ctx.exception)

    def stored(self):
        if not server._SENT_PATH.exists():
            return {}
        return json.loads(server._SENT_PATH.read_text(encoding="utf-8"))

    def test_sends_once_and_returns_ids(self):
        result = self.send(text="hola mamá")
        self.assertEqual(result, {
            "status": "sent",
            "chat_id": WA_CHAT,
            "message_id": "final-m1",
            "pending_message_id": "m1",
            "client_key": "k1",
            "duplicate": False,
        })
        self.assertEqual(len(self.fake.sends), 1)
        self.assertEqual(self.fake.sends[0]["text"], "hola mamá")
        self.assertNotIn("reply_to_message_id", self.fake.sends[0])
        self.assertEqual(self.stored()["k1"]["status"], "sent")
        self.assertNotIn("hola", json.dumps(self.stored()))

    def test_send_disables_sdk_retries(self):
        self.send()
        self.assertEqual(self.fake.sends[0]["options"]["max_retries"], 0)

    def test_pending_id_returned_when_not_resolved(self):
        self.fake.messages_by_id.clear()
        original = self.fake.messages.send

        def send_without_final(chat_id, **kwargs):
            resp = original(chat_id, **kwargs)
            self.fake.messages_by_id.pop((chat_id, resp.pending_message_id))
            return resp

        self.fake.messages.send = send_without_final
        result = self.send()
        self.assertEqual(result["message_id"], "m1")
        self.assertEqual(result["pending_message_id"], "m1")

    def test_retry_with_same_key_does_not_send_again(self):
        first = self.send()
        second = self.send()
        self.assertEqual(len(self.fake.sends), 1)
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["message_id"], first["message_id"])

    def test_retry_survives_restart(self):
        self.send()
        server._client = FakeClient()
        again = self.send()
        self.assertTrue(again["duplicate"])
        self.assertEqual(server._client.sends, [])

    def test_same_key_other_text_is_conflict(self):
        self.send(text="a")
        self.assert_error("client_key_conflict", text="b")
        self.assert_error("client_key_conflict", chat_id=WA_CHAT_2, text="a")
        self.assertEqual(len(self.fake.sends), 1)

    def test_new_key_sends_new_message(self):
        self.send(client_key="k1")
        self.send(client_key="k2")
        self.assertEqual(len(self.fake.sends), 2)

    def test_empty_text_refused(self):
        for text in ["", "   ", "\n\t"]:
            self.assert_error("empty_text", text=text)
        self.assertEqual(self.fake.sends, [])
        self.assertEqual(self.stored(), {})

    def test_invalid_client_key_refused(self):
        for key in ["", "  ", "x" * 201]:
            self.assert_error("invalid_client_key", client_key=key)
        self.assertEqual(self.fake.sends, [])

    def test_empty_chat_id_refused(self):
        self.assert_error("invalid_chat_id", chat_id=" ")
        self.assertEqual(self.fake.sends, [])

    def test_unknown_chat_refused(self):
        self.assert_error("chat_not_found", chat_id="!nope:beeper.local")
        self.assertEqual(self.fake.sends, [])
        self.assertEqual(self.stored(), {})

    def test_non_whatsapp_chat_refused(self):
        self.assert_error("not_whatsapp_chat", chat_id=TG_CHAT)
        self.assertEqual(self.fake.sends, [])

    def test_reply_to_existing_message(self):
        self.send(reply_to_message_id="old-1")
        self.assertEqual(self.fake.sends[0]["reply_to_message_id"], "old-1")

    def test_reply_to_unknown_message_refused(self):
        self.assert_error("reply_not_found", reply_to_message_id="missing")
        self.assertEqual(self.fake.sends, [])
        self.assertEqual(self.stored(), {})

    def test_rejected_send_frees_the_key(self):
        self.fake.send_error = lambda: _status_error(UnprocessableEntityError, 422, "bad text")
        self.assert_error("send_rejected")
        self.assertEqual(self.stored(), {})
        self.fake.send_error = None
        self.assertFalse(self.send()["duplicate"])
        self.assertEqual(len(self.fake.sends), 2)

    def test_unreachable_beeper_frees_the_key(self):
        def refused():
            try:
                raise httpx.ConnectError("refused")
            except httpx.ConnectError as err:
                exc = APIConnectionError(request=_req())
                exc.__cause__ = err
                return exc

        self.fake.send_error = refused
        self.assert_error("beeper_unreachable")
        self.assertEqual(self.stored(), {})

    def test_timeout_is_unknown_and_never_resent(self):
        self.fake.send_error = lambda: APITimeoutError(request=_req())
        self.assert_error("send_outcome_unknown")
        self.assertEqual(self.stored()["k1"]["status"], "unknown")
        self.fake.send_error = None
        self.assert_error("send_outcome_unknown")
        self.assertEqual(len(self.fake.sends), 1)
        self.fake.history.append({"id": "777", "chatID": WA_CHAT, "isSender": True, "text": "hola"})
        result = self.send()
        self.assertEqual(result["message_id"], "777")
        self.assertTrue(result["duplicate"])
        self.assertEqual(len(self.fake.sends), 1)
        self.assertEqual(self.send()["message_id"], "777")

    def test_unknown_ignores_messages_from_others(self):
        self.fake.send_error = lambda: APITimeoutError(request=_req())
        self.assert_error("send_outcome_unknown")
        self.fake.history.append({"id": "9", "chatID": WA_CHAT, "isSender": False, "text": "hola"})
        self.assert_error("send_outcome_unknown")

    def test_server_error_is_unknown(self):
        self.fake.send_error = lambda: _status_error(InternalServerError, 502, "bad gateway")
        self.assert_error("send_outcome_unknown")
        self.fake.send_error = None
        self.assert_error("send_outcome_unknown")
        self.assertEqual(len(self.fake.sends), 1)

    def test_send_in_progress_blocks_second_send(self):
        fingerprint = server._fingerprint(WA_CHAT, "hola", None)
        server._write_sent({"k1": {"status": "sending", "fingerprint": fingerprint, "chat_id": WA_CHAT,
                                   "started_at": server._now().isoformat()}})
        self.assert_error("send_in_progress")
        self.assertEqual(self.fake.sends, [])

    def test_stale_sending_is_treated_as_unknown(self):
        fingerprint = server._fingerprint(WA_CHAT, "hola", None)
        old = (server._now() - timedelta(minutes=10)).isoformat()
        server._write_sent({"k1": {"status": "sending", "fingerprint": fingerprint, "chat_id": WA_CHAT,
                                   "started_at": old}})
        self.assert_error("send_outcome_unknown")
        self.assertEqual(self.fake.sends, [])

    def test_old_entries_are_pruned(self):
        old = (server._now() - timedelta(days=server._SENT_KEEP_DAYS + 1)).isoformat()
        server._write_sent({"ancient": {"status": "sent", "fingerprint": "x", "chat_id": WA_CHAT,
                                        "started_at": old}})
        self.send()
        self.assertEqual(sorted(self.stored()), ["k1"])


class McpSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (server._client, server.build_client, server._SENT_PATH, server._RESOLVE_WAIT_SECONDS)
        self.fake = FakeClient()
        server._client = self.fake
        server.build_client = _refuse_real_client
        server._SENT_PATH = Path(self.tmp.name) / "sent.json"
        server._RESOLVE_WAIT_SECONDS = 0
        server._log.disabled = True

    def tearDown(self):
        server._client, server.build_client, server._SENT_PATH, server._RESOLVE_WAIT_SECONDS = self.saved
        server._log.disabled = False
        self.tmp.cleanup()

    def run_client(self, fn):
        async def go():
            async with Client(server.mcp) as client:
                return await fn(client)

        return asyncio.run(go())

    def test_all_tools_are_listed(self):
        tools = self.run_client(lambda c: c.list_tools())
        names = {t.name for t in tools}
        self.assertEqual(names, {
            "whatsapp_list_chats",
            "whatsapp_get_messages",
            "whatsapp_tag_contacts",
            "whatsapp_download_files",
            "whatsapp_send_message",
        })
        send = next(t for t in tools if t.name == "whatsapp_send_message")
        self.assertEqual(set(send.inputSchema["required"]), {"chat_id", "text", "client_key"})

    def test_errors_reach_the_caller_as_errors(self):
        result = self.run_client(lambda c: c.call_tool(
            "whatsapp_send_message", {"chat_id": WA_CHAT, "text": " ", "client_key": "k"}, raise_on_error=False))
        self.assertTrue(result.is_error)
        self.assertIn("empty_text", result.content[0].text)
        self.assertEqual(self.fake.sends, [])

    def test_success_through_mcp(self):
        result = self.run_client(lambda c: c.call_tool(
            "whatsapp_send_message", {"chat_id": WA_CHAT, "text": "hola", "client_key": "k"}))
        self.assertFalse(result.is_error)
        self.assertEqual(json.loads(result.content[0].text)["message_id"], "final-m1")

    def test_instructions_require_confirmation(self):
        text = server.mcp.instructions
        self.assertIn("whatsapp_send_message", text)
        self.assertIn("WRITE operation", text)
        self.assertIn("STOP your turn", text)
        self.assertIn("whatsapp_get_messages", text)
        self.assertIn("CRITICAL", text)


if __name__ == "__main__":
    unittest.main()
