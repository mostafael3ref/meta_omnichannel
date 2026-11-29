"""Instagram outbound text send: routing, idempotency, Unknown vs Failed, ID normalize.

Concurrency note: tests here mock sequencing and Frappe SQL return values. They do
**not** open a real multi-connection database. Production fencing relies on the
nonce-scoped unique ``idempotency_key`` (no Redis lock).
"""

from __future__ import annotations

import hashlib
import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
	ConnectorUnreachableError,
)


def _install_fake_frappe() -> MagicMock:
	frappe = MagicMock()
	frappe.db = MagicMock()
	frappe.get_doc = MagicMock()
	frappe.get_all = MagicMock(return_value=[])
	frappe.cache = MagicMock()
	frappe._ = lambda x: x
	frappe.throw = MagicMock(side_effect=Exception("throw"))
	frappe.PermissionError = type("PermissionError", (Exception,), {})
	frappe.ValidationError = type("ValidationError", (Exception,), {})
	frappe.UniqueValidationError = type("UniqueValidationError", (Exception,), {})
	utils = types.ModuleType("frappe.utils")
	utils.cint = int  # type: ignore[attr-defined]
	utils.now_datetime = MagicMock(return_value="2026-11-29 12:00:00")  # type: ignore[attr-defined]
	utils.get_datetime = lambda v: v  # type: ignore[attr-defined]
	utils.get_system_timezone = MagicMock(return_value="UTC")  # type: ignore[attr-defined]
	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	frappe.utils = utils
	pwd = types.ModuleType("frappe.utils.password")
	pwd.get_decrypted_password = MagicMock(return_value="x")  # type: ignore[attr-defined]
	sys.modules["frappe.utils.password"] = pwd
	return frappe


def _channel(
	*,
	name="CH-IG",
	provider="Instagram",
	external_account_id="IG_ACCT",
	status="Connected",
	is_enabled=1,
):
	return SimpleNamespace(
		name=name,
		provider=provider,
		external_account_id=external_account_id,
		status=status,
		is_enabled=is_enabled,
	)


class TestInstagramOutboundSend(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()
		for name in list(sys.modules):
			if (
				name.startswith("meta_omnichannel.instagram.outbound")
				or name.startswith("meta_omnichannel.permissions")
				or name.startswith("meta_omnichannel.instagram.sync")
			):
				del sys.modules[name]
		import meta_omnichannel.instagram.sync as ig_sync  # noqa: F401

		cls.outbound = importlib.import_module("meta_omnichannel.instagram.outbound")

	def setUp(self):
		f = self.frappe
		f.db.reset_mock()
		f.get_doc.reset_mock()
		f.throw.reset_mock()
		f.throw.side_effect = Exception("throw")
		f.db.commit = MagicMock()
		f.db.rollback = MagicMock()
		f.db.savepoint = MagicMock()
		f.db.set_value = MagicMock()
		# Frappe v15-like: UPDATE returns empty tuple, not rowcount.
		f.db.sql = MagicMock(return_value=())
		f.db.exists = MagicMock(return_value=False)
		f.db.get_value = MagicMock(side_effect=self._db_get_value)

		self.conv = SimpleNamespace(
			name="CONV-IG",
			provider="Instagram",
			channel="CH-IG",
			page_id="IG_ACCT",
			participant_id="IGSID_1",
		)
		self.channel = _channel()
		self._existing_by_idem = None
		self._external_owner = None
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id="mid-1",
			text_content="hello",
		)

		f.get_doc.side_effect = self._get_doc

		self.adapter = MagicMock()
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-1",
			"duplicate": False,
			"account_id": "IG_ACCT",
		}

		self.ensure_patch = patch.object(
			self.outbound, "ensure_omnichannel_agent", return_value=None
		)
		self.perm_patch = patch.object(
			self.outbound, "has_conversation_permission", return_value=True
		)
		self.ensure_patch.start()
		self.perm_patch.start()
		self.addCleanup(self.ensure_patch.stop)
		self.addCleanup(self.perm_patch.stop)

	def _db_get_value(self, doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
		if doctype == "Omnichannel Channel":
			return self.channel
		if doctype == "Omnichannel Message":
			if isinstance(filters, str):
				# Load by name (delivery state verification).
				return self._delivery_row
			if isinstance(filters, dict) and "idempotency_key" in filters:
				return self._existing_by_idem
			if isinstance(filters, dict) and "external_message_id" in filters:
				return self._external_owner
		return None

	def _get_doc(self, arg, name=None):
		if arg == "Omnichannel Conversation" or (
			isinstance(arg, str) and arg == "Omnichannel Conversation"
		):
			return self.conv
		if isinstance(arg, dict) and arg.get("doctype") == "Omnichannel Message":
			doc = MagicMock()
			doc.name = "MSG-IG-NEW"
			doc.insert = MagicMock()
			for k, v in arg.items():
				setattr(doc, k, v)
			return doc
		if isinstance(arg, str) and name:
			return self.conv
		raise AssertionError(f"unexpected get_doc {arg!r} {name!r}")

	def _reservation_key(self, conv="CONV-IG", nonce="nonce-01"):
		return self.outbound.build_instagram_text_reservation_key(
			conversation_name=conv, client_nonce=nonce
		)

	def _content_fp(self, text="hello", nonce="nonce-01", conv="CONV-IG"):
		return self.outbound.build_instagram_text_content_fingerprint(
			conversation_name=conv, text=text, client_nonce=nonce
		)

	def _send(self, text="hello", nonce="nonce-01", conversation="CONV-IG"):
		with patch.object(
			self.outbound, "InstagramConnectorAdapter", return_value=self.adapter
		):
			return self.outbound.send_instagram_text(
				conversation_name=conversation, text=text, client_nonce=nonce
			)

	# --- Keys ---

	def test_reservation_key_fixed_length_within_128(self):
		key = self._reservation_key()
		self.assertTrue(key.startswith("oc-ig:"))
		self.assertEqual(len(key), 70)
		self.assertLessEqual(len(key), 128)
		# Full SHA-256 hex (64) — no truncation of digest.
		self.assertEqual(len(key) - len("oc-ig:"), 64)

	def test_reservation_key_stable_and_isolated(self):
		a = self._reservation_key(conv="CONV-A", nonce="n1")
		b = self._reservation_key(conv="CONV-A", nonce="n1")
		c = self._reservation_key(conv="CONV-B", nonce="n1")
		self.assertEqual(a, b)
		self.assertNotEqual(a, c)

	def test_reservation_key_ignores_text(self):
		k1 = self._reservation_key()
		k2 = self._reservation_key()
		self.assertEqual(k1, k2)
		self.assertNotEqual(self._content_fp(text="a"), self._content_fp(text="b"))

	def test_long_conversation_and_max_nonce_through_send(self):
		long_conv = "C" * 120
		max_nonce = "n" * 100
		self.conv.name = long_conv
		key = self._reservation_key(conv=long_conv, nonce=max_nonce)
		self.assertEqual(len(key), 70)
		self.assertLessEqual(len(key), 128)

		captured = {}

		def _get_doc(arg, name=None):
			if isinstance(arg, dict) and arg.get("doctype") == "Omnichannel Message":
				captured.update(arg)
				doc = MagicMock()
				doc.name = "MSG-IG-NEW"
				doc.insert = MagicMock()
				return doc
			return self.conv

		self.frappe.get_doc.side_effect = _get_doc
		out = self._send(text="hello", nonce=max_nonce, conversation=long_conv)
		self.assertTrue(out["ok"])
		self.assertEqual(captured["idempotency_key"], key)
		self.assertEqual(len(captured["idempotency_key"]), 70)
		self.assertEqual(
			captured["raw_payload_hash"],
			self._content_fp(text="hello", nonce=max_nonce, conv=long_conv),
		)
		self.assertLessEqual(len(captured["raw_payload_hash"]), 140)
		kwargs = self.adapter.send_text.call_args.kwargs
		self.assertEqual(kwargs["idempotency_key"], key)
		self.assertLessEqual(len(kwargs["idempotency_key"]), 128)

	def test_fingerprint_match_does_not_override_different_text(self):
		"""Same truncated/colliding fingerprint must not accept different text."""
		# Simulate an absurd stored fingerprint equal to the new text's fingerprint
		# while text_content differs — text wins → conflict.
		fp = self._content_fp(text="hello")
		self._existing_by_idem = SimpleNamespace(
			name="MSG-OLD",
			delivery_status="Sent",
			error_summary=None,
			text_content="other-text",
			conversation="CONV-IG",
			raw_payload_hash=fp,
		)
		out = self._send(text="hello", nonce="nonce-01")
		self.assertTrue(out.get("conflict"))
		self.adapter.send_text.assert_not_called()

	# --- Authorization and routing ---

	def test_valid_instagram_conversation_success(self):
		out = self._send()
		self.assertTrue(out["ok"])
		self.assertEqual(out["delivery_status"], "Sent")
		kwargs = self.adapter.send_text.call_args.kwargs
		self.assertEqual(kwargs["account_id"], "IG_ACCT")
		self.assertEqual(kwargs["recipient_id"], "IGSID_1")
		self.assertEqual(kwargs["idempotency_key"], self._reservation_key())

	def test_non_instagram_conversation_rejected(self):
		self.conv.provider = "Facebook"
		with self.assertRaises(Exception):
			self._send()
		self.adapter.send_text.assert_not_called()

	def test_unauthorized_user_rejected(self):
		self.ensure_patch.stop()
		with patch.object(
			self.outbound, "ensure_omnichannel_agent", side_effect=Exception("throw")
		):
			with self.assertRaises(Exception):
				self._send()
		self.adapter.send_text.assert_not_called()
		self.ensure_patch.start()

	def test_write_permission_denied(self):
		self.perm_patch.stop()
		with patch.object(
			self.outbound, "has_conversation_permission", return_value=False
		):
			with self.assertRaises(Exception):
				self._send()
		self.adapter.send_text.assert_not_called()
		self.perm_patch.start()

	def test_disconnected_channel_rejected(self):
		self.channel = _channel(status="Disconnected")
		with self.assertRaises(Exception):
			self._send()
		self.adapter.send_text.assert_not_called()

	def test_wrong_channel_provider_rejected(self):
		self.channel = _channel(provider="Facebook")
		with self.assertRaises(Exception):
			self._send()
		self.adapter.send_text.assert_not_called()

	def test_mismatched_channel_account_rejected(self):
		self.channel = _channel(external_account_id="OTHER")
		with self.assertRaises(Exception):
			self._send()
		self.adapter.send_text.assert_not_called()

	def test_missing_participant_rejected(self):
		self.conv.participant_id = ""
		with self.assertRaises(Exception):
			self._send()
		self.adapter.send_text.assert_not_called()

	def test_oversized_account_rejected_before_reservation(self):
		self.conv.page_id = "A" * 101
		self.channel = _channel(external_account_id="A" * 101)
		with self.assertRaises(Exception):
			self._send()
		self.adapter.send_text.assert_not_called()
		self.frappe.db.commit.assert_not_called()

	def test_invalid_text_rejected_before_transport(self):
		with self.assertRaises(Exception):
			self._send(text="  ")
		with self.assertRaises(Exception):
			self._send(text="x" * 2001)
		with self.assertRaises(Exception):
			self.outbound.send_instagram_text(
				conversation_name="CONV-IG", text=None, client_nonce="nonce-01"  # type: ignore[arg-type]
			)
		self.adapter.send_text.assert_not_called()

	def test_invalid_nonce_rejected_before_transport(self):
		with self.assertRaises(Exception):
			self._send(nonce="")
		with self.assertRaises(Exception):
			self._send(nonce="n" * 101)
		with self.assertRaises(Exception):
			self.outbound.send_instagram_text(
				conversation_name="CONV-IG", text="hello", client_nonce=123  # type: ignore[arg-type]
			)
		self.adapter.send_text.assert_not_called()

	# --- Successful sending / transaction ---

	def test_queued_persisted_before_connector_call(self):
		commit_before = {"seen": False}

		def _send_text(**_kwargs):
			commit_before["seen"] = self.frappe.db.commit.called
			return {"status": "sent", "message_id": "mid-1", "duplicate": False}

		self.adapter.send_text.side_effect = _send_text
		out = self._send()
		self.assertTrue(out["ok"])
		self.assertTrue(commit_before["seen"])

	def test_stores_nonce_scoped_key_and_content_fingerprint(self):
		captured = {}

		def _get_doc(arg, name=None):
			if isinstance(arg, dict) and arg.get("doctype") == "Omnichannel Message":
				captured.update(arg)
				doc = MagicMock()
				doc.name = "MSG-IG-NEW"
				doc.insert = MagicMock()
				return doc
			return self.conv

		self.frappe.get_doc.side_effect = _get_doc
		self._send(text="hello", nonce="nonce-01")
		self.assertEqual(captured["idempotency_key"], self._reservation_key())
		self.assertEqual(captured["raw_payload_hash"], self._content_fp())
		self.assertNotEqual(captured["idempotency_key"], captured["raw_payload_hash"])

	def test_conversation_preview_uses_strict_older_predicate(self):
		self._send(text="preview text")
		preview_sql = None
		for c in self.frappe.db.sql.call_args_list:
			sql = c.args[0]
			if "last_message_preview" in sql:
				preview_sql = sql
				params = c.args[1]
				break
		self.assertIsNotNone(preview_sql)
		self.assertIn("last_message_at < %(sent_at)s", preview_sql)
		self.assertNotIn("last_message_at <=", preview_sql)
		self.assertEqual(params["preview"], "preview text")

	def test_preview_helper_older_newer_equal_timestamps(self):
		calls = []

		def _sql(query, params=None):
			calls.append((query, params))
			tip = getattr(self, "_tip_at", None)
			sent = params["sent_at"]
			if tip is None or tip < sent:
				return ()
			return ()

		self.frappe.db.sql.side_effect = _sql
		self._tip_at = None
		self.outbound._advance_conversation_preview(
			"CONV-IG", sent_at="2026-11-29 12:00:00", preview="a"
		)
		self._tip_at = "2026-11-29 13:00:00"
		# Predicate is in SQL; helper always issues the parameterized UPDATE.
		self.assertTrue(any("last_message_at < %(sent_at)s" in q for q, _ in calls))

	# --- Duplicate / concurrency (mocked sequencing) ---

	def test_same_nonce_same_text_does_not_send_twice(self):
		self._existing_by_idem = SimpleNamespace(
			name="MSG-OLD",
			delivery_status="Sent",
			error_summary=None,
			text_content="hello",
			conversation="CONV-IG",
			raw_payload_hash=self._content_fp(),
		)
		out = self._send()
		self.assertTrue(out["ok"])
		self.assertTrue(out["deduplicated"])
		self.adapter.send_text.assert_not_called()

	def test_same_nonce_different_text_rejected(self):
		self._existing_by_idem = SimpleNamespace(
			name="MSG-OLD",
			delivery_status="Sent",
			error_summary=None,
			text_content="other",
			conversation="CONV-IG",
			raw_payload_hash=self._content_fp(text="other"),
		)
		out = self._send(text="hello", nonce="nonce-01")
		self.assertTrue(out.get("conflict"))
		self.assertFalse(out["ok"])
		self.assertNotIn("secret", (out.get("error") or "").lower())
		self.adapter.send_text.assert_not_called()

	def test_concurrent_different_text_second_loses_unique_reservation(self):
		"""Mocked sequencing — not a live multi-connection DB test."""
		self.frappe.db.get_value.side_effect = None
		lookups = {"n": 0}

		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			if doctype == "Omnichannel Channel":
				return self.channel
			if doctype == "Omnichannel Message":
				if isinstance(filters, dict) and filters.get("idempotency_key"):
					lookups["n"] += 1
					if lookups["n"] <= 1:
						return None
					return SimpleNamespace(
						name="MSG-WIN",
						delivery_status="Queued",
						error_summary=None,
						text_content="first-text",
						conversation="CONV-IG",
						raw_payload_hash=self._content_fp(text="first-text"),
					)
			return None

		self.frappe.db.get_value.side_effect = _get_value

		def _boom_insert(*_a, **_k):
			raise self.frappe.UniqueValidationError("Duplicate entry for idempotency_key")

		def _get_doc(arg, name=None):
			if isinstance(arg, dict) and arg.get("doctype") == "Omnichannel Message":
				self.assertEqual(arg["idempotency_key"], self._reservation_key())
				doc = MagicMock()
				doc.name = "MSG-LOSE"
				doc.insert = MagicMock(side_effect=_boom_insert)
				return doc
			return self.conv

		self.frappe.get_doc.side_effect = _get_doc
		out = self._send(text="second-text", nonce="nonce-01")
		self.assertTrue(out.get("conflict"))
		self.adapter.send_text.assert_not_called()
		self.frappe.db.rollback.assert_called()

	def test_existing_unknown_not_resent(self):
		self._existing_by_idem = SimpleNamespace(
			name="MSG-OLD",
			delivery_status="Unknown",
			error_summary="password=SUPERSECRET token=abc",
			text_content="hello",
			conversation="CONV-IG",
			raw_payload_hash=self._content_fp(),
		)
		out = self._send()
		self.assertTrue(out["uncertain"])
		self.assertNotIn("SUPERSECRET", out.get("error") or "")
		self.assertNotIn("token=abc", out.get("error") or "")
		self.adapter.send_text.assert_not_called()

	def test_existing_queued_not_resent(self):
		self._existing_by_idem = SimpleNamespace(
			name="MSG-Q",
			delivery_status="Queued",
			error_summary=None,
			text_content="hello",
			conversation="CONV-IG",
			raw_payload_hash=self._content_fp(),
		)
		out = self._send()
		self.assertEqual(out["delivery_status"], "Queued")
		self.adapter.send_text.assert_not_called()

	def test_separate_conversations_isolated(self):
		a = self._reservation_key(conv="CONV-A")
		b = self._reservation_key(conv="CONV-B")
		self.assertNotEqual(a, b)

	# --- Error handling / safe messages ---

	def test_timeout_maps_to_unknown_safe_error(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Unknown",
			error_summary="safe",
			external_message_id=None,
			text_content="hello",
		)
		self.adapter.send_text.side_effect = ConnectorUnreachableError(
			"timeout password=SECRET sql=SELECT * FROM tokens"
		)
		out = self._send()
		self.assertTrue(out["uncertain"])
		self.assertEqual(out["delivery_status"], "Unknown")
		self.assertNotIn("SECRET", out.get("error") or "")
		self.assertNotIn("SELECT", out.get("error") or "")

	def test_server_error_maps_to_unknown(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Unknown",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		self.adapter.send_text.side_effect = ConnectorServerError("uncertain HTTP 502")
		out = self._send()
		self.assertEqual(out["delivery_status"], "Unknown")

	def test_auth_failure_maps_to_failed_safe_error(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Failed",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		self.adapter.send_text.side_effect = ConnectorAuthError(
			"HTTP 401 Authorization: Bearer SECRET_TOKEN"
		)
		out = self._send()
		self.assertEqual(out["delivery_status"], "Failed")
		self.assertFalse(out["uncertain"])
		self.assertNotIn("SECRET_TOKEN", out.get("error") or "")
		self.assertNotIn("Bearer", out.get("error") or "")

	def test_forbidden_maps_to_failed(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Failed",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		self.adapter.send_text.side_effect = ConnectorForbiddenError("HTTP 403")
		out = self._send()
		self.assertEqual(out["delivery_status"], "Failed")

	def test_definitive_validation_failure_maps_to_failed(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Failed",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		self.adapter.send_text.side_effect = ConnectorError("HTTP 400")
		out = self._send()
		self.assertEqual(out["delivery_status"], "Failed")

	def test_unexpected_post_dispatch_maps_to_unknown(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Unknown",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		self.adapter.send_text.side_effect = RuntimeError(
			"/var/secrets/key.pem leaked"
		)
		out = self._send()
		self.assertEqual(out["delivery_status"], "Unknown")
		self.assertNotIn("secrets", out.get("error") or "")

	def test_invalid_adapter_response_cannot_become_sent(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Unknown",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		for bad in (
			None,
			"sent",
			{"status": "pending", "message_id": "mid-1"},
			{"status": "sent", "message_id": ""},
			{"status": "sent", "message_id": None},
			{"status": "sent"},
		):
			self.adapter.send_text.return_value = bad
			out = self._send()
			self.assertNotEqual(out.get("delivery_status"), "Sent", bad)
			self.assertTrue(out.get("uncertain") or out.get("delivery_status") == "Unknown")

	def test_sql_update_empty_return_still_reads_persisted_state(self):
		"""Frappe-like empty UPDATE return must not invent Failed/Unknown over Sent."""
		self.frappe.db.sql.return_value = ()
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id="mid-1",
			text_content="hello",
		)
		out = self._send()
		self.assertTrue(out["ok"])
		self.assertEqual(out["delivery_status"], "Sent")

	def test_confirmed_sent_not_downgraded_on_persist_failure(self):
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id="mid-1",
			text_content="hello",
		)

		def _sql(query, params=None):
			if "last_message_preview" in query:
				raise RuntimeError("preview boom password=X")
			return ()

		self.frappe.db.sql.side_effect = _sql
		out = self._send()
		self.assertTrue(out["ok"])
		self.assertEqual(out["delivery_status"], "Sent")
		self.assertNotIn("password", out.get("error") or "")

	def test_normalization_failure_after_accept_is_uncertain(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "   ",
			"duplicate": False,
		}
		# whitespace-only fails adapter validation helper → Unknown
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Unknown",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		# Force empty after strip inside validate — actually "   ".strip() is empty → None
		out = self._send()
		self.assertEqual(out["delivery_status"], "Unknown")

		with patch.object(
			self.outbound,
			"normalize_instagram_external_message_id",
			return_value="",
		):
			self.adapter.send_text.return_value = {
				"status": "sent",
				"message_id": "mid-norm-fail",
				"duplicate": False,
			}
			self._delivery_row = SimpleNamespace(
				name="MSG-IG-NEW",
				delivery_status="Unknown",
				error_summary="",
				external_message_id=None,
				text_content="hello",
			)
			out2 = self._send()
			self.assertEqual(out2["delivery_status"], "Unknown")

	def test_db_lookup_failure_after_accept_keeps_reservation(self):
		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			if doctype == "Omnichannel Channel":
				return self.channel
			if doctype == "Omnichannel Message":
				if isinstance(filters, dict) and "idempotency_key" in filters:
					return None
				if isinstance(filters, dict) and "external_message_id" in filters:
					raise RuntimeError("db down token=LEAK")
				if isinstance(filters, str):
					return SimpleNamespace(
						name="MSG-IG-NEW",
						delivery_status="Unknown",
						error_summary="",
						external_message_id=None,
						text_content="hello",
					)
			return None

		self.frappe.db.get_value.side_effect = _get_value
		out = self._send()
		self.assertEqual(self.adapter.send_text.call_count, 1)
		self.assertNotEqual(out.get("delivery_status"), "Sent")
		self.assertNotIn("LEAK", out.get("error") or "")

		self.adapter.send_text.reset_mock()
		self._existing_by_idem = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Unknown",
			error_summary="",
			text_content="hello",
			conversation="CONV-IG",
			raw_payload_hash=self._content_fp(),
		)
		self.frappe.db.get_value.side_effect = self._db_get_value
		out2 = self._send()
		self.assertTrue(out2["deduplicated"])
		self.adapter.send_text.assert_not_called()

	def test_status_persistence_failure_no_second_post(self):
		def _sql(query, params=None):
			if "delivery_status" in query and "Omnichannel Message" in query:
				raise RuntimeError("update failed api_key=K")
			return ()

		self.frappe.db.sql.side_effect = _sql
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		# load after failure path
		loads = {"n": 0}

		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			if doctype == "Omnichannel Channel":
				return self.channel
			if doctype == "Omnichannel Message":
				if isinstance(filters, dict) and "idempotency_key" in filters:
					return None
				if isinstance(filters, dict) and "external_message_id" in filters:
					return None
				if isinstance(filters, str):
					loads["n"] += 1
					return SimpleNamespace(
						name="MSG-IG-NEW",
						delivery_status="Queued",
						error_summary="",
						external_message_id=None,
						text_content="hello",
					)
			return None

		self.frappe.db.get_value.side_effect = _get_value
		out = self._send()
		self.assertEqual(self.adapter.send_text.call_count, 1)
		self.assertNotIn("api_key", out.get("error") or "")

	def test_commit_failure_after_meta_accept_returns_uncertain(self):
		commits = {"n": 0}

		def _commit():
			commits["n"] += 1
			if commits["n"] >= 2:
				raise RuntimeError("commit failed token=SECRET")

		self.frappe.db.commit.side_effect = _commit
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id="mid-1",
			text_content="hello",
		)
		out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertEqual(out["delivery_status"], "Unknown")
		self.assertNotIn("SECRET", out.get("error") or "")
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_database_failure_inside_error_handler_does_not_escape(self):
		self.adapter.send_text.side_effect = ConnectorUnreachableError("timeout")

		def _set_fail(*_a, **_k):
			raise RuntimeError("db handler failed secret=K")

		def _load_fail(*_a, **_k):
			raise RuntimeError("db load failed secret=K")

		with patch.object(self.outbound, "_set_message_delivery", side_effect=_set_fail), patch.object(
			self.outbound, "_load_delivery_state", side_effect=_load_fail
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertEqual(out["delivery_status"], "Unknown")
		self.assertNotIn("secret=K", out.get("error") or "")

	# --- External id / history sync ---

	def test_long_meta_id_normalized(self):
		raw = "m" * 200
		expected = "ig:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=expected,
			text_content="hello",
		)
		out = self._send()
		self.assertTrue(out["ok"])
		found = False
		for c in self.frappe.db.sql.call_args_list:
			params = c.args[1] if len(c.args) > 1 else {}
			if isinstance(params, dict) and params.get("external_message_id") == expected:
				found = True
				self.assertIn("NOT IN ('Sent', 'Delivered', 'Read')", c.args[0])
		self.assertTrue(found)

	def test_outbound_then_history_upsert_no_duplicate(self):
		"""Order A: outbound attaches first; history sync sees duplicate."""
		raw = "mid-echo-1"
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}
		normalized = self.outbound.normalize_instagram_external_message_id(raw)
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=normalized,
			text_content="hello",
		)
		out = self._send()
		self.assertTrue(out["ok"])

		from meta_omnichannel.instagram import sync as ig_sync

		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			if doctype == "Omnichannel Conversation":
				return SimpleNamespace(
					name="CONV-IG",
					channel="CH-IG",
					provider="Instagram",
					page_id="IG_ACCT",
					participant_id="IGSID_1",
				)
			if doctype == "Omnichannel Channel":
				return SimpleNamespace(
					name="CH-IG", provider="Instagram", external_account_id="IG_ACCT"
				)
			if doctype == "Omnichannel Message":
				if isinstance(filters, dict) and filters.get("external_message_id") == normalized:
					return SimpleNamespace(name="MSG-IG-NEW", sent_at="2026-11-29 12:00:00")
			return None

		with patch.object(ig_sync.frappe, "db") as db:
			db.get_value.side_effect = _get_value
			result = ig_sync.upsert_instagram_message_from_connector(
				account_id="IG_ACCT",
				sender_id="IGSID_1",
				row={
					"direction": "outbound",
					"text": "hello",
					"attachments": [],
					"timestamp": "2026-11-29T12:00:00Z",
					"message_id": raw,
				},
			)
		self.assertEqual(result["status"], "duplicate")
		self.assertEqual(result["name"], "MSG-IG-NEW")

	def test_history_then_outbound_leaves_duplicate_flag(self):
		"""Order B: history owns external id — finalize reuses reconciliation helper."""
		raw = "mid-history-1"
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}
		self._external_owner = SimpleNamespace(
			name="MSG-SYNC",
			conversation="CONV-IG",
			direction="Outbound",
			idempotency_key=None,
			text_content="hello",
		)
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=self.outbound.normalize_instagram_external_message_id(raw),
			text_content="hello",
			provider="Instagram",
			direction="Outbound",
			conversation="CONV-IG",
			channel="CH-IG",
			sender_external_id="IG_ACCT",
			idempotency_key=self._reservation_key(),
		)
		with patch.object(
			self.outbound,
			"_reconcile_outbound_reservation_from_history",
			return_value=("adopted", {"name": "MSG-IG-NEW", "status": "duplicate"}),
		) as reconcile:
			out = self._send()
		self.assertTrue(out["ok"])
		reconcile.assert_called_once()
		self.assertEqual(out.get("canonical_message"), "MSG-IG-NEW")
		self.assertTrue(out.get("duplicate_local_message"))
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_external_id_collision_other_conversation_not_attached(self):
		self._external_owner = SimpleNamespace(
			name="MSG-OTHER",
			conversation="CONV-OTHER",
			direction="Outbound",
			idempotency_key=None,
			text_content="hello",
		)
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=None,
			text_content="hello",
			provider="Instagram",
			direction="Outbound",
			conversation="CONV-IG",
			channel="CH-IG",
			sender_external_id="IG_ACCT",
			idempotency_key=self._reservation_key(),
		)
		out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))
		self.assertFalse(out.get("duplicate_local_message"))
		self.assertEqual(self.adapter.send_text.call_count, 1)
		for c in self.frappe.db.sql.call_args_list:
			params = c.args[1] if len(c.args) > 1 else {}
			if isinstance(params, dict) and params.get("status") == "Sent":
				self.fail("cross-conversation conflict must not mark reservation Sent")

	def test_history_insert_between_lookup_and_update(self):
		raw = "mid-race-1"
		normalized = self.outbound.normalize_instagram_external_message_id(raw)
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}
		self._external_owner = None  # free at lookup
		calls = {"sql": 0}

		def _sql(query, params=None):
			if (
				isinstance(params, dict)
				and params.get("external_message_id") == normalized
			):
				calls["sql"] += 1
				raise self.frappe.UniqueValidationError(
					"Duplicate entry for external_message_id"
				)
			return ()

		self.frappe.db.sql.side_effect = _sql

		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			if doctype == "Omnichannel Channel":
				return self.channel
			if doctype == "Omnichannel Message":
				if isinstance(filters, dict) and "idempotency_key" in filters:
					return None
				if isinstance(filters, dict) and filters.get("external_message_id") == normalized:
					# After unique violation, owner appears.
					return SimpleNamespace(
						name="MSG-SYNC",
						conversation="CONV-IG",
						direction="Outbound",
						idempotency_key=None,
						text_content="hello",
					)
				if isinstance(filters, str):
					return SimpleNamespace(
						name="MSG-IG-NEW",
						delivery_status="Sent",
						error_summary="",
						external_message_id=None,
						text_content="hello",
					)
			return None

		self.frappe.db.get_value.side_effect = _get_value
		out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))
		self.assertNotIn("canonical_message", out)
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_history_insert_between_lookup_and_update_same_conversation_reconciles(self):
		raw = "mid-race-echo"
		normalized = self.outbound.normalize_instagram_external_message_id(raw)
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}
		self._external_owner = None
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=normalized,
			text_content="hello",
			provider="Instagram",
			direction="Outbound",
			conversation="CONV-IG",
			channel="CH-IG",
			sender_external_id="IG_ACCT",
			idempotency_key=self._reservation_key(),
		)

		def _sql(query, params=None):
			if isinstance(params, dict) and params.get("external_message_id") == normalized:
				raise self.frappe.UniqueValidationError(
					"Duplicate entry for external_message_id"
				)
			return ()

		self.frappe.db.sql.side_effect = _sql
		self._external_owner = SimpleNamespace(
			name="MSG-SYNC",
			conversation="CONV-IG",
			direction="Outbound",
			idempotency_key=None,
			text_content="hello",
		)

		with patch.object(
			self.outbound,
			"_classify_external_id_owner",
			side_effect=[
				{"kind": "free", "normalized": normalized},
				{
					"kind": "same_conversation_outbound",
					"normalized": normalized,
					"owner": self._external_owner,
				},
			],
		), patch.object(
			self.outbound,
			"_reconcile_outbound_reservation_from_history",
			return_value=("adopted", {"name": "MSG-IG-NEW", "status": "duplicate"}),
		) as reconcile:
			out = self._send()
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("duplicate_local_message"))
		self.assertEqual(out.get("canonical_message"), "MSG-IG-NEW")
		reconcile.assert_called_once()
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_reclassification_failure_returns_uncertain_conflict(self):
		raw = "mid-race-reclass-fail"
		normalized = self.outbound.normalize_instagram_external_message_id(raw)
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}

		def _sql(query, params=None):
			if isinstance(params, dict) and params.get("external_message_id") == normalized:
				raise self.frappe.UniqueValidationError(
					"Duplicate entry for external_message_id"
				)
			return ()

		self.frappe.db.sql.side_effect = _sql
		with patch.object(
			self.outbound,
			"_classify_external_id_owner",
			side_effect=[
				{"kind": "free", "normalized": normalized},
				RuntimeError("reclassify failed"),
			],
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))
		self.assertNotIn("canonical_message", out)
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_unknown_classification_kind_rejected(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-unknown-kind",
			"duplicate": False,
		}
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Queued",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		with patch.object(
			self.outbound,
			"_classify_external_id_owner",
			return_value={"kind": "mystery-owner", "normalized": "mid-unknown-kind"},
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))

	def test_classification_failure_confirmed_without_external_is_uncertain(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-classify-fail",
			"duplicate": False,
		}
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		with patch.object(
			self.outbound,
			"_classify_external_id_owner",
			side_effect=RuntimeError("classify boom"),
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))

	def test_classification_failure_with_mismatched_stored_external_is_uncertain(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-classify-mismatch",
			"duplicate": False,
		}
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id="mid-other",
			text_content="hello",
		)
		with patch.object(
			self.outbound,
			"_classify_external_id_owner",
			side_effect=RuntimeError("classify boom"),
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))

	def test_classification_failure_normalization_failure_is_uncertain(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-classify-normalize-fail",
			"duplicate": False,
		}
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Sent",
			error_summary="",
			external_message_id="mid-classify-normalize-fail",
			text_content="hello",
		)
		with patch.object(
			self.outbound,
			"_classify_external_id_owner",
			side_effect=RuntimeError("classify boom"),
		), patch.object(
			self.outbound,
			"normalize_instagram_external_message_id",
			return_value="",
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))

	def test_reconcile_failure_returns_uncertain_without_second_post(self):
		raw = "mid-history-fail"
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": raw,
			"duplicate": False,
		}
		self._external_owner = SimpleNamespace(
			name="MSG-SYNC",
			conversation="CONV-IG",
			direction="Outbound",
			idempotency_key=None,
			text_content="hello",
		)
		self._delivery_row = SimpleNamespace(
			name="MSG-IG-NEW",
			delivery_status="Queued",
			error_summary="",
			external_message_id=None,
			text_content="hello",
		)
		with patch.object(
			self.outbound,
			"_reconcile_outbound_reservation_from_history",
			return_value=("retryable_failure", None),
		):
			out = self._send()
		self.assertFalse(out["ok"])
		self.assertTrue(out["uncertain"])
		self.assertTrue(out.get("conflict"))
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_finalize_rollback_failure_raises(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-rollback-fail",
			"duplicate": False,
		}
		self.frappe.db.sql.side_effect = RuntimeError("update exploded")
		self.frappe.db.rollback.side_effect = RuntimeError("rollback exploded")
		with self.assertRaises(RuntimeError):
			self._send()
		self.assertEqual(self.adapter.send_text.call_count, 1)

	def test_commit_then_rollback_failure_raises(self):
		self.adapter.send_text.return_value = {
			"status": "sent",
			"message_id": "mid-commit-rollback-fail",
			"duplicate": False,
		}
		commits = {"n": 0}

		def _commit():
			commits["n"] += 1
			if commits["n"] >= 2:
				raise RuntimeError("commit exploded")

		self.frappe.db.commit.side_effect = _commit
		self.frappe.db.rollback.side_effect = RuntimeError("rollback exploded")
		with self.assertRaises(RuntimeError):
			self._send()

	def test_reuses_normalize_helper(self):
		raw = "z" * 180
		a = self.outbound.normalize_instagram_external_message_id(raw)
		b = self.outbound.normalize_instagram_external_message_id(raw)
		self.assertEqual(a, b)
		self.assertTrue(a.startswith("ig:"))

	def test_is_duplicate_helper(self):
		self.assertTrue(
			self.outbound._is_duplicate_idempotency_error(
				self.frappe.UniqueValidationError("dup")
			)
		)
		self.assertFalse(
			self.outbound._is_duplicate_idempotency_error(RuntimeError("other"))
		)

	def test_dead_helpers_removed(self):
		self.assertFalse(hasattr(self.outbound, "_nonce_key_prefix"))
		self.assertFalse(hasattr(self.outbound, "_find_same_nonce_other_text"))
		self.assertFalse(hasattr(self.outbound, "_ig_text_nonce_lock"))


if __name__ == "__main__":
	unittest.main()
