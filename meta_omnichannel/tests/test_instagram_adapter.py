"""Instagram list + message history + send_text adapter tests (mocked HTTP)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from meta_omnichannel.instagram.adapter import (
	CONVERSATIONS_PATH,
	SEND_PATH,
	InstagramConnectorAdapter,
	conversation_items_ready_for_sync,
	validate_conversations_list_envelope,
	validate_messages_envelope,
	validate_send_text_response,
)
from meta_omnichannel.meta_connectors.client import ConnectorClient
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
	ConnectorUnreachableError,
)
from meta_omnichannel.meta_connectors.ssrf import SafeDestination
from meta_omnichannel.utils.threading_keys import instagram_thread_key


def _envelope(**overrides):
	payload = {
		"tenant_id": "tenant-1",
		"provider": "instagram",
		"total": 0,
		"conversations": [],
		"limit": 50,
		"offset": 0,
		"has_more": False,
		"next_offset": None,
	}
	payload.update(overrides)
	return payload


def _messages_envelope(**overrides):
	payload = {
		"tenant_id": "tenant-1",
		"provider": "instagram",
		"account_id": "IG_BIZ",
		"sender_id": "IGSID_1",
		"total": 0,
		"messages": [],
		"limit": 50,
		"offset": 0,
		"has_more": False,
		"next_offset": None,
	}
	payload.update(overrides)
	return payload


def _message(**overrides):
	row = {
		"direction": "inbound",
		"text": "hello",
		"attachments": [],
		"timestamp": "2024-01-01T00:00:00Z",
		"message_id": "mid_1",
	}
	row.update(overrides)
	return row


class TestEnvelopeValidation(unittest.TestCase):
	def test_accepts_confirmed_envelope(self):
		payload = validate_conversations_list_envelope(_envelope(total=1, conversations=[{"account_id": "a"}]))
		self.assertEqual(payload["provider"], "instagram")

	def test_rejects_missing_envelope_keys(self):
		with self.assertRaises(ConnectorError) as ctx:
			validate_conversations_list_envelope({"conversations": []})
		self.assertIn("missing envelope keys", str(ctx.exception))

	def test_rejects_non_list_conversations(self):
		with self.assertRaises(ConnectorError):
			validate_conversations_list_envelope(_envelope(conversations="bad"))

	def test_rejects_non_object_items(self):
		with self.assertRaises(ConnectorError):
			validate_conversations_list_envelope(_envelope(conversations=["x"]))


class TestSyncReadiness(unittest.TestCase):
	def test_empty_list_is_ready(self):
		ready, missing = conversation_items_ready_for_sync(_envelope())
		self.assertTrue(ready)
		self.assertEqual(missing, [])

	def test_missing_identity_fields_blocked(self):
		ready, missing = conversation_items_ready_for_sync(
			_envelope(conversations=[{"foo": "bar"}])
		)
		self.assertFalse(ready)
		self.assertIn("account_id", missing)
		self.assertIn("sender_id", missing)

	def test_ready_when_account_and_sender_present(self):
		ready, missing = conversation_items_ready_for_sync(
			_envelope(
				conversations=[
					{"account_id": "IG_BIZ", "sender_id": "IGSID_1"},
					{"account_id": "IG_BIZ", "sender_id": "IGSID_2"},
				]
			)
		)
		self.assertTrue(ready)
		self.assertEqual(missing, [])


class TestInstagramAdapter(unittest.TestCase):
	def setUp(self):
		self.client = MagicMock()
		self.adapter = InstagramConnectorAdapter(client=self.client)

	def _resp(self, status, payload):
		r = MagicMock()
		r.status_code = status
		r.content = b"{}"
		r.json.return_value = payload
		return r

	def test_list_path_and_pagination_params(self):
		self.client.request.return_value = self._resp(200, _envelope(total=2))
		data = self.adapter.list_conversations(limit=25, offset=10)
		self.assertEqual(data["total"], 2)
		args, kwargs = self.client.request.call_args
		self.assertEqual(args[0], "GET")
		self.assertEqual(args[1], CONVERSATIONS_PATH)
		self.assertEqual(kwargs["params"], {"limit": 25, "offset": 10})

	def test_clamps_limit_and_offset(self):
		self.client.request.return_value = self._resp(200, _envelope())
		self.adapter.list_conversations(limit=999, offset=-5)
		params = self.client.request.call_args.kwargs["params"]
		self.assertEqual(params["limit"], 100)
		self.assertEqual(params["offset"], 0)

	def test_auth_error(self):
		self.client.request.return_value = self._resp(401, {})
		with self.assertRaises(ConnectorAuthError):
			self.adapter.list_conversations()

	def test_invalid_envelope_raises(self):
		self.client.request.return_value = self._resp(200, {"ok": True})
		with self.assertRaises(ConnectorError):
			self.adapter.list_conversations()

	def test_thread_key(self):
		self.assertEqual(instagram_thread_key("A", "S"), "A:S")


class TestUpsertMappingPure(unittest.TestCase):
	"""Mapping helpers that do not require Frappe are covered via readiness checks."""

	def test_aliases_are_not_accepted_for_readiness(self):
		# Do not treat Facebook-style page_id/psid as Instagram identity.
		ready, missing = conversation_items_ready_for_sync(
			_envelope(conversations=[{"page_id": "P", "psid": "S", "senderId": "S"}])
		)
		self.assertFalse(ready)
		self.assertEqual(missing, ["account_id", "sender_id"])


class TestMessagesEnvelopeValidation(unittest.TestCase):
	def test_accepts_confirmed_envelope_and_messages(self):
		payload = validate_messages_envelope(
			_messages_envelope(total=1, messages=[_message()])
		)
		self.assertEqual(payload["account_id"], "IG_BIZ")
		self.assertEqual(len(payload["messages"]), 1)

	def test_accepts_nullable_message_id_and_text(self):
		payload = validate_messages_envelope(
			_messages_envelope(
				messages=[_message(message_id=None, text=None)],
			)
		)
		self.assertIsNone(payload["messages"][0]["message_id"])
		self.assertIsNone(payload["messages"][0]["text"])

	def test_rejects_missing_envelope_keys(self):
		with self.assertRaises(ConnectorError) as ctx:
			validate_messages_envelope({"messages": []})
		self.assertIn("missing envelope keys", str(ctx.exception))

	def test_rejects_non_list_messages(self):
		with self.assertRaises(ConnectorError):
			validate_messages_envelope(_messages_envelope(messages="bad"))

	def test_rejects_non_object_items(self):
		with self.assertRaises(ConnectorError):
			validate_messages_envelope(_messages_envelope(messages=["x"]))

	def test_rejects_missing_message_fields(self):
		with self.assertRaises(ConnectorError) as ctx:
			validate_messages_envelope(
				_messages_envelope(messages=[{"direction": "inbound"}])
			)
		self.assertIn("missing fields", str(ctx.exception))

	def test_rejects_non_string_message_id(self):
		with self.assertRaises(ConnectorError):
			validate_messages_envelope(
				_messages_envelope(messages=[_message(message_id=123)])
			)

	def test_rejects_non_list_attachments(self):
		with self.assertRaises(ConnectorError):
			validate_messages_envelope(
				_messages_envelope(messages=[_message(attachments=None)])
			)


class TestInstagramGetMessages(unittest.TestCase):
	def setUp(self):
		self.client = MagicMock()
		self.adapter = InstagramConnectorAdapter(client=self.client)

	def _resp(self, status, payload):
		r = MagicMock()
		r.status_code = status
		r.content = b"{}"
		r.json.return_value = payload
		return r

	def test_path_encoding_and_pagination_params(self):
		account_id = "IG/BIZ"
		sender_id = "IGSID 1"
		self.client.request.return_value = self._resp(
			200,
			_messages_envelope(account_id=account_id, sender_id=sender_id, total=1),
		)
		data = self.adapter.get_messages(
			account_id=account_id,
			sender_id=sender_id,
			limit=20,
			offset=5,
		)
		self.assertEqual(data["total"], 1)
		args, kwargs = self.client.request.call_args
		self.assertEqual(args[0], "GET")
		expected_path = (
			f"{CONVERSATIONS_PATH}/"
			f"{quote(account_id, safe='')}/"
			f"{quote(sender_id, safe='')}/"
			f"messages"
		)
		self.assertEqual(args[1], expected_path)
		self.assertEqual(kwargs["params"], {"limit": 20, "offset": 5})

	def test_clamps_limit_and_offset(self):
		self.client.request.return_value = self._resp(200, _messages_envelope())
		self.adapter.get_messages(account_id="A", sender_id="S", limit=999, offset=-3)
		params = self.client.request.call_args.kwargs["params"]
		self.assertEqual(params["limit"], 100)
		self.assertEqual(params["offset"], 0)

	def test_requires_account_and_sender(self):
		with self.assertRaises(ConnectorError):
			self.adapter.get_messages(account_id="", sender_id="S")
		with self.assertRaises(ConnectorError):
			self.adapter.get_messages(account_id="A", sender_id="  ")
		self.client.request.assert_not_called()

	def test_auth_error(self):
		self.client.request.return_value = self._resp(401, {})
		with self.assertRaises(ConnectorAuthError):
			self.adapter.get_messages(account_id="A", sender_id="S")

	def test_invalid_envelope_raises(self):
		self.client.request.return_value = self._resp(200, {"ok": True})
		with self.assertRaises(ConnectorError):
			self.adapter.get_messages(account_id="A", sender_id="S")

	def test_nullable_fields_pass_through(self):
		payload = _messages_envelope(
			messages=[_message(message_id=None, text=None, attachments=[])]
		)
		self.client.request.return_value = self._resp(200, payload)
		data = self.adapter.get_messages(account_id="IG_BIZ", sender_id="IGSID_1")
		self.assertIsNone(data["messages"][0]["message_id"])
		self.assertIsNone(data["messages"][0]["text"])


# Valid 8+ char keys for send_text contract tests (shared helper unchanged).
_IDEM = "oc-test-1"
_IDEM_LONG = "oc:CONV-1:nonce-abc:0123456789abcdef0123456789abcdef"


class TestValidateSendTextResponse(unittest.TestCase):
	def test_sent_success(self):
		out = validate_send_text_response(
			{
				"status": "sent",
				"account_id": "IG_BIZ",
				"message_id": "mid_1",
				"duplicate": False,
			},
			account_id="IG_BIZ",
		)
		self.assertEqual(out["status"], "sent")
		self.assertEqual(out["message_id"], "mid_1")
		self.assertFalse(out["duplicate"])
		self.assertEqual(out["account_id"], "IG_BIZ")

	def test_duplicate_without_account_id(self):
		out = validate_send_text_response(
			{"status": "sent", "message_id": "mid_dup", "duplicate": True},
			account_id="IG_BIZ",
		)
		self.assertTrue(out["duplicate"])
		self.assertEqual(out["message_id"], "mid_dup")
		self.assertNotIn("account_id", out)

	def test_mismatched_account_id_is_uncertain(self):
		with self.assertRaises(ConnectorServerError) as ctx:
			validate_send_text_response(
				{
					"status": "sent",
					"account_id": "OTHER",
					"message_id": "mid_1",
					"duplicate": False,
				},
				account_id="IG_BIZ",
			)
		msg = str(ctx.exception)
		self.assertIn("account_id", msg)
		self.assertNotIn("OTHER", msg)
		self.assertNotIn("IG_BIZ", msg)

	def test_null_account_id_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{
					"status": "sent",
					"account_id": None,
					"message_id": "mid_1",
					"duplicate": False,
				},
				account_id="IG_BIZ",
			)

	def test_empty_account_id_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{
					"status": "sent",
					"account_id": "  ",
					"message_id": "mid_1",
					"duplicate": False,
				},
				account_id="IG_BIZ",
			)

	def test_non_string_account_id_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{
					"status": "sent",
					"account_id": 12345,
					"message_id": "mid_1",
					"duplicate": False,
				},
				account_id="IG_BIZ",
			)

	def test_long_raw_message_id_preserved(self):
		long_id = "ig_mid_" + ("x" * 200)
		out = validate_send_text_response(
			{"status": "sent", "message_id": long_id, "duplicate": False},
			account_id="IG_BIZ",
		)
		self.assertEqual(out["message_id"], long_id)
		self.assertEqual(len(out["message_id"]), len(long_id))

	def test_missing_message_id_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{"status": "sent", "duplicate": False},
				account_id="IG_BIZ",
			)

	def test_empty_message_id_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{"status": "sent", "message_id": "   ", "duplicate": False},
				account_id="IG_BIZ",
			)

	def test_invalid_message_id_type_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{"status": "sent", "message_id": 12345, "duplicate": False},
				account_id="IG_BIZ",
			)

	def test_unknown_status_is_uncertain(self):
		with self.assertRaises(ConnectorServerError) as ctx:
			validate_send_text_response(
				{"status": "unknown", "message_id": "mid_1"},
				account_id="IG_BIZ",
			)
		self.assertIn("unknown", str(ctx.exception))

	def test_pending_status_is_uncertain(self):
		with self.assertRaises(ConnectorServerError) as ctx:
			validate_send_text_response({"status": "pending"}, account_id="IG_BIZ")
		self.assertIn("pending", str(ctx.exception))

	def test_sending_status_is_uncertain(self):
		with self.assertRaises(ConnectorServerError) as ctx:
			validate_send_text_response({"status": "sending"}, account_id="IG_BIZ")
		self.assertIn("sending", str(ctx.exception))

	def test_failed_status_is_definitive(self):
		with self.assertRaises(ConnectorError) as ctx:
			validate_send_text_response(
				{"status": "failed", "message_id": "mid_1"},
				account_id="IG_BIZ",
			)
		self.assertNotIsInstance(ctx.exception, ConnectorServerError)
		self.assertIn("failed", str(ctx.exception))

	def test_failed_with_mismatched_account_id_is_uncertain(self):
		# Account identity is checked before definitive ``failed``.
		with self.assertRaises(ConnectorServerError) as ctx:
			validate_send_text_response(
				{
					"status": "failed",
					"account_id": "OTHER",
					"message_id": "mid_1",
				},
				account_id="IG_BIZ",
			)
		self.assertNotIn("OTHER", str(ctx.exception))

	def test_failed_with_matching_account_id_is_definitive(self):
		with self.assertRaises(ConnectorError) as ctx:
			validate_send_text_response(
				{
					"status": "failed",
					"account_id": "IG_BIZ",
					"message_id": "mid_1",
				},
				account_id="IG_BIZ",
			)
		self.assertNotIsInstance(ctx.exception, ConnectorServerError)

	def test_unexpected_status_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(
				{"status": "queued", "message_id": "mid_1"},
				account_id="IG_BIZ",
			)

	def test_malformed_non_object_is_uncertain(self):
		with self.assertRaises(ConnectorServerError):
			validate_send_text_response(["sent"], account_id="IG_BIZ")


class TestInstagramSendText(unittest.TestCase):
	def setUp(self):
		self.client = MagicMock()
		self.adapter = InstagramConnectorAdapter(client=self.client)

	def _resp(self, status, payload):
		r = MagicMock()
		r.status_code = status
		r.content = b"{}" if payload is not None else b""
		r.json.return_value = payload
		return r

	def _send(self, **overrides):
		kwargs = {
			"account_id": "IG_BIZ",
			"recipient_id": "IGSID_1",
			"text": "Hello",
			"idempotency_key": _IDEM,
		}
		kwargs.update(overrides)
		return self.adapter.send_text(**kwargs)

	def test_post_path_and_exact_body(self):
		self.client.request.return_value = self._resp(
			200,
			{
				"status": "sent",
				"account_id": "IG_BIZ",
				"message_id": "mid_1",
				"duplicate": False,
			},
		)
		out = self._send(idempotency_key="oc:conv:nonce:digest")
		self.assertEqual(out["status"], "sent")
		self.assertEqual(out["message_id"], "mid_1")
		self.assertFalse(out["duplicate"])
		args, kwargs = self.client.request.call_args
		self.assertEqual(args[0], "POST")
		self.assertEqual(args[1], SEND_PATH)
		self.assertEqual(
			kwargs["json_body"],
			{
				"account_id": "IG_BIZ",
				"recipient_id": "IGSID_1",
				"text": "Hello",
				"idempotency_key": "oc:conv:nonce:digest",
			},
		)
		self.assertNotIn("page_id", kwargs["json_body"])

	def test_preserves_idempotency_key_exactly(self):
		self.client.request.return_value = self._resp(
			200,
			{"status": "sent", "message_id": "mid_1", "duplicate": False},
		)
		self._send(account_id="A", recipient_id="R", text="Hi", idempotency_key=_IDEM_LONG)
		self.assertEqual(
			self.client.request.call_args.kwargs["json_body"]["idempotency_key"],
			_IDEM_LONG,
		)

	def test_idempotency_key_not_stripped(self):
		# Leading/trailing spaces preserved when length still within 8–128.
		key = "  keypad1  "  # len 11
		self.assertEqual(len(key), 11)
		self.client.request.return_value = self._resp(
			200,
			{"status": "sent", "message_id": "mid_1", "duplicate": False},
		)
		self._send(idempotency_key=key)
		self.assertEqual(
			self.client.request.call_args.kwargs["json_body"]["idempotency_key"],
			key,
		)

	def test_duplicate_sent_response(self):
		self.client.request.return_value = self._resp(
			200,
			{"status": "sent", "message_id": "mid_dup", "duplicate": True},
		)
		out = self._send()
		self.assertTrue(out["duplicate"])
		self.assertEqual(out["message_id"], "mid_dup")
		self.assertNotIn("account_id", out)

	def test_long_raw_message_id_preserved(self):
		long_id = "mid." + ("a" * 180)
		self.client.request.return_value = self._resp(
			200,
			{
				"status": "sent",
				"account_id": "IG_BIZ",
				"message_id": long_id,
				"duplicate": False,
			},
		)
		out = self._send()
		self.assertEqual(out["message_id"], long_id)

	def test_mismatched_account_id_is_uncertain(self):
		self.client.request.return_value = self._resp(
			200,
			{
				"status": "sent",
				"account_id": "WRONG",
				"message_id": "mid_1",
				"duplicate": False,
			},
		)
		with self.assertRaises(ConnectorServerError) as ctx:
			self._send()
		self.assertNotIn("WRONG", str(ctx.exception))

	def test_http_200_without_sent_is_not_success(self):
		self.client.request.return_value = self._resp(200, {"ok": True})
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_missing_message_id(self):
		self.client.request.return_value = self._resp(
			200, {"status": "sent", "duplicate": False}
		)
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_unknown_status(self):
		self.client.request.return_value = self._resp(
			200, {"status": "unknown", "message_id": "m"}
		)
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_pending_status(self):
		self.client.request.return_value = self._resp(200, {"status": "pending"})
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_sending_status(self):
		self.client.request.return_value = self._resp(200, {"status": "sending"})
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_failed_status(self):
		self.client.request.return_value = self._resp(200, {"status": "failed"})
		with self.assertRaises(ConnectorError) as ctx:
			self._send()
		self.assertNotIsInstance(ctx.exception, ConnectorServerError)

	def test_malformed_response_list(self):
		self.client.request.return_value = self._resp(200, [])
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_invalid_json_is_uncertain(self):
		r = MagicMock()
		r.status_code = 200
		r.content = b"not-json"
		r.json.side_effect = ValueError("No JSON")
		self.client.request.return_value = r
		with self.assertRaises(ConnectorServerError):
			self._send()

	def test_requires_inputs_before_transport(self):
		with self.assertRaises(ConnectorError):
			self._send(account_id="")
		with self.assertRaises(ConnectorError):
			self._send(recipient_id="")
		with self.assertRaises(ConnectorError):
			self._send(text="  ")
		with self.assertRaises(ConnectorError):
			self._send(idempotency_key="")
		with self.assertRaises(ConnectorError):
			self._send(idempotency_key="   ")
		self.client.request.assert_not_called()

	def test_rejects_short_idempotency_key(self):
		with self.assertRaises(ConnectorError):
			self._send(idempotency_key="short")  # 5 chars
		self.client.request.assert_not_called()

	def test_rejects_long_idempotency_key(self):
		with self.assertRaises(ConnectorError):
			self._send(idempotency_key="k" * 129)
		self.client.request.assert_not_called()

	def test_rejects_overlong_account_recipient_text(self):
		with self.assertRaises(ConnectorError):
			self._send(account_id="a" * 101)
		with self.assertRaises(ConnectorError):
			self._send(recipient_id="r" * 101)
		with self.assertRaises(ConnectorError):
			self._send(text="t" * 2001)
		self.client.request.assert_not_called()

	def test_timeout_unreachable_no_retry(self):
		self.client.request.side_effect = ConnectorUnreachableError(
			"Connector request timed out"
		)
		with self.assertRaises(ConnectorUnreachableError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_server_error_no_retry(self):
		self.client.request.return_value = self._resp(502, {})
		with self.assertRaises(ConnectorServerError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_http_408_is_uncertain(self):
		self.client.request.return_value = self._resp(408, {})
		with self.assertRaises(ConnectorServerError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_http_409_is_uncertain(self):
		self.client.request.return_value = self._resp(409, {})
		with self.assertRaises(ConnectorServerError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_http_429_is_uncertain(self):
		self.client.request.return_value = self._resp(429, {})
		with self.assertRaises(ConnectorServerError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_http_400_is_definitive(self):
		self.client.request.return_value = self._resp(400, {})
		with self.assertRaises(ConnectorError) as ctx:
			self._send()
		self.assertNotIsInstance(ctx.exception, ConnectorServerError)

	def test_auth_error(self):
		self.client.request.return_value = self._resp(401, {})
		with self.assertRaises(ConnectorAuthError):
			self._send()

	def test_forbidden_error(self):
		self.client.request.return_value = self._resp(403, {})
		with self.assertRaises(ConnectorForbiddenError):
			self._send()

	def test_no_automatic_retry_on_uncertain_body(self):
		self.client.request.return_value = self._resp(
			200, {"status": "unknown", "message_id": "m"}
		)
		with self.assertRaises(ConnectorServerError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_unexpected_transport_connector_error_is_uncertain(self):
		self.client.request.side_effect = ConnectorError(
			"Connector returned a redirect, which is not allowed",
			connection_status="Error",
		)
		with self.assertRaises(ConnectorServerError) as ctx:
			self._send()
		self.assertEqual(str(ctx.exception), "send_text: uncertain connector transport outcome")
		self.assertEqual(self.client.request.call_count, 1)

	def test_transport_auth_error_preserved(self):
		# If the client surface raised auth (subclass), do not remap to uncertain.
		self.client.request.side_effect = ConnectorAuthError("invalid or missing API key")
		with self.assertRaises(ConnectorAuthError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_transport_forbidden_error_preserved(self):
		self.client.request.side_effect = ConnectorForbiddenError("authorization failure")
		with self.assertRaises(ConnectorForbiddenError):
			self._send()
		self.assertEqual(self.client.request.call_count, 1)

	def test_local_validation_not_caught_as_uncertain(self):
		self.client.request.side_effect = AssertionError("must not call transport")
		with self.assertRaises(ConnectorError) as ctx:
			self._send(idempotency_key="short")
		self.assertNotIsInstance(ctx.exception, ConnectorServerError)
		self.client.request.assert_not_called()


class TestInstagramSendTextRealClientTransport(unittest.TestCase):
	"""Use real ConnectorClient with mocked session HTTP (no production calls)."""

	def setUp(self):
		self.session = MagicMock()
		self.validate_patcher = patch(
			"meta_omnichannel.meta_connectors.client.validate_connector_base_url",
			side_effect=lambda url, resolve_dns=True: url.rstrip("/"),
		)
		self.resolve_patcher = patch(
			"meta_omnichannel.meta_connectors.client.resolve_safe_destination",
			return_value=SafeDestination(
				hostname="connect.tarteebagency.com",
				port=443,
				ip="1.2.3.4",
				base_path="",
				normalized_url="https://connect.tarteebagency.com",
			),
		)
		self.validate_patcher.start()
		self.resolve_patcher.start()
		self.real_client = ConnectorClient(
			base_url="https://connect.tarteebagency.com",
			api_key="secret-test-key",
			tenant_id="tenant-1",
			session=self.session,
		)
		self.adapter = InstagramConnectorAdapter(client=self.real_client)

	def tearDown(self):
		self.validate_patcher.stop()
		self.resolve_patcher.stop()

	def test_client_redirect_becomes_uncertain_via_adapter(self):
		response = MagicMock()
		response.status_code = 302
		self.session.request.return_value = response
		with self.assertRaises(ConnectorServerError) as ctx:
			self.adapter.send_text(
				account_id="IG_BIZ",
				recipient_id="IGSID_1",
				text="Hello",
				idempotency_key=_IDEM,
			)
		self.assertEqual(
			str(ctx.exception),
			"send_text: uncertain connector transport outcome",
		)
		kwargs = self.session.request.call_args.kwargs
		self.assertEqual(kwargs["method"], "POST")
		self.assertTrue(kwargs["url"].endswith(SEND_PATH))
		self.assertFalse(kwargs["allow_redirects"])
		self.assertEqual(self.session.request.call_count, 1)
		self.assertNotIn("secret-test-key", str(ctx.exception))

	def test_client_timeout_remains_unreachable_single_attempt(self):
		import requests

		self.session.request.side_effect = requests.Timeout()
		with self.assertRaises(ConnectorUnreachableError):
			self.adapter.send_text(
				account_id="IG_BIZ",
				recipient_id="IGSID_1",
				text="Hello",
				idempotency_key=_IDEM,
			)
		self.assertEqual(self.session.request.call_count, 1)


if __name__ == "__main__":
	unittest.main()
