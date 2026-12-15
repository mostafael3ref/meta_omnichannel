"""Facebook customer profile enrichment — adapter, sanitize, access, cache."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import quote


def _install_frappe() -> MagicMock:
	frappe = MagicMock()
	frappe._ = lambda x: x
	frappe.PermissionError = type("PermissionError", (Exception,), {})
	frappe.ValidationError = type("ValidationError", (Exception,), {})
	frappe.throw = MagicMock(side_effect=Exception("throw"))
	frappe.whitelist = lambda *a, **k: (lambda fn: fn)
	frappe.session = MagicMock(user="agent@example.com")
	frappe.db = MagicMock()
	frappe.get_doc = MagicMock()
	frappe.cache = MagicMock(return_value=MagicMock())
	sys.modules["frappe"] = frappe
	# Keep utils importable as a package so later suites can load file_manager etc.
	utils = types.ModuleType("frappe.utils")
	utils.__path__ = []  # type: ignore[attr-defined]
	utils.cint = lambda v: int(v or 0)  # type: ignore[attr-defined]
	sys.modules["frappe.utils"] = utils
	pw = types.ModuleType("frappe.utils.password")
	pw.get_decrypted_password = MagicMock(return_value="test-key")  # type: ignore[attr-defined]
	pw.set_encrypted_password = MagicMock()  # type: ignore[attr-defined]
	sys.modules["frappe.utils.password"] = pw
	fm = types.ModuleType("frappe.utils.file_manager")
	fm.save_file = MagicMock()  # type: ignore[attr-defined]
	fm.get_file_path = MagicMock(return_value="/tmp/x")  # type: ignore[attr-defined]
	sys.modules["frappe.utils.file_manager"] = fm
	return frappe


class TestFacebookCustomerProfileAdapter(unittest.TestCase):
	def setUp(self):
		self.client = MagicMock()
		from meta_omnichannel.facebook_messenger.adapter import FacebookConnectorAdapter

		self.adapter = FacebookConnectorAdapter(client=self.client)

	def test_get_customer_profile_path_uses_api_prefix_and_encoding(self):
		resp = MagicMock()
		resp.status_code = 200
		resp.content = b'{"customer_name":"Mostafa Elareef","customer_profile_status":"available"}'
		resp.json.return_value = {
			"customer_name": "Mostafa Elareef",
			"customer_profile_status": "available",
			"page_id": "327138907153012",
			"customer_psid": "29485925441103212",
		}
		self.client.request.return_value = resp
		out = self.adapter.get_customer_profile(
			page_id="327138907153012", customer_psid="29485925441103212"
		)
		self.assertEqual(out["customer_name"], "Mostafa Elareef")
		path = self.client.request.call_args.args[1]
		self.assertTrue(path.startswith("/api/facebook/customers/"))
		self.assertIn(quote("327138907153012", safe=""), path)
		self.assertIn(quote("29485925441103212", safe=""), path)

	def test_http_404_is_soft_unavailable(self):
		resp = MagicMock()
		resp.status_code = 404
		resp.content = b""
		self.client.request.return_value = resp
		out = self.adapter.get_customer_profile(page_id="p1", customer_psid="s1")
		self.assertEqual(out["customer_profile_status"], "unavailable")
		self.assertIsNone(out["customer_name"])


class TestFacebookCustomerProfileSanitize(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_frappe()
		import meta_omnichannel.facebook_messenger.profile as profile_mod

		importlib.reload(profile_mod)
		cls.profile = profile_mod

	def test_rejects_non_https_picture(self):
		out = self.profile.sanitize_customer_profile(
			{
				"customer_name": "A",
				"customer_profile_pic_url": "http://evil.example/x.jpg",
				"customer_profile_status": "available",
			},
			page_id="p",
			customer_psid="s",
		)
		self.assertIsNone(out["customer_profile_pic_url"])
		self.assertEqual(out["customer_name"], "A")

	def test_unavailable_clears_name_and_pic(self):
		out = self.profile.sanitize_customer_profile(
			{
				"customer_name": "Stale",
				"customer_profile_pic_url": "https://cdn.example/a.jpg",
				"customer_profile_status": "unavailable",
			},
			page_id="p",
			customer_psid="s",
		)
		self.assertIsNone(out["customer_name"])
		self.assertIsNone(out["customer_profile_pic_url"])

	def test_resolve_participant_never_uses_page_name(self):
		name = self.profile.resolve_facebook_participant_name(
			{"name": "White box", "page_name": "White box"},
			sender_id="29485925441103212",
			page_name="White box",
		)
		self.assertEqual(name, "29485925441103212")

	def test_resolve_prefers_customer_name(self):
		name = self.profile.resolve_facebook_participant_name(
			{"customer_name": "Mostafa Elareef", "name": "White box"},
			sender_id="29485925441103212",
			page_name="White box",
		)
		self.assertEqual(name, "Mostafa Elareef")


class TestFacebookCustomerProfileAccess(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_frappe()
		perm = types.ModuleType("meta_omnichannel.permissions")
		perm.ensure_omnichannel_agent = MagicMock()
		perm.has_conversation_permission = MagicMock(return_value=True)
		sys.modules["meta_omnichannel.permissions"] = perm
		cls.perm = perm
		import meta_omnichannel.facebook_messenger.profile as profile_mod

		importlib.reload(profile_mod)
		cls.profile = profile_mod

	def setUp(self):
		self.frappe.throw.reset_mock(side_effect=True)
		self.frappe.throw.side_effect = Exception("throw")
		self.perm.has_conversation_permission.return_value = True
		self.perm.ensure_omnichannel_agent.reset_mock()

	def test_unauthorized_conversation_denied(self):
		self.perm.has_conversation_permission.return_value = False
		conv = SimpleNamespace(
			provider="Facebook",
			page_id="p1",
			participant_id="s1",
			channel="CHAN",
		)
		self.frappe.get_doc.return_value = conv
		with self.assertRaises(Exception):
			self.profile.fetch_customer_profile_for_conversation("CONV-1")

	def test_page_channel_mismatch_denied(self):
		conv = SimpleNamespace(
			provider="Facebook",
			page_id="327138907153012",
			participant_id="29485925441103212",
			channel="CHAN",
		)
		self.frappe.get_doc.return_value = conv
		self.frappe.db.get_value.return_value = SimpleNamespace(
			provider="Facebook",
			external_account_id="OTHER-PAGE",
			status="Connected",
			is_enabled=1,
		)
		with self.assertRaises(Exception):
			self.profile.fetch_customer_profile_for_conversation("CONV-1")

	def test_success_caches_profile(self):
		conv = SimpleNamespace(
			provider="Facebook",
			page_id="327138907153012",
			participant_id="29485925441103212",
			channel="CHAN",
		)
		self.frappe.get_doc.return_value = conv
		self.frappe.db.get_value.return_value = SimpleNamespace(
			provider="Facebook",
			external_account_id="327138907153012",
			status="Connected",
			is_enabled=1,
		)
		cache = MagicMock()
		self.frappe.cache.return_value = cache
		raw = {
			"tenant_id": "entishar-logistics",
			"provider": "Facebook",
			"page_id": "327138907153012",
			"customer_psid": "29485925441103212",
			"customer_name": "Mostafa Elareef",
			"customer_profile_pic_url": "https://cdn.example/pic.jpg",
			"customer_profile_status": "available",
			"customer_profile_fetched_at": "2026-12-15T08:00:00Z",
		}
		mock_adapter = MagicMock()
		mock_adapter.get_customer_profile.return_value = raw
		with patch.object(
			self.profile, "FacebookConnectorAdapter", return_value=mock_adapter
		):
			out = self.profile.fetch_customer_profile_for_conversation("CONV-1")
		self.assertEqual(out["customer_name"], "Mostafa Elareef")
		self.assertTrue(out["customer_profile_pic_url"].startswith("https://"))
		cache.set_value.assert_called()


class TestInboxSerializeCustomerFields(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls._prev = {
			key: sys.modules.get(key)
			for key in (
				"frappe",
				"frappe.utils",
				"frappe.utils.password",
				"frappe.utils.file_manager",
				"meta_omnichannel.permissions",
				"meta_omnichannel.utils.datetimes",
				"meta_omnichannel.api.inbox",
			)
		}
		frappe = _install_frappe()
		frappe.utils = sys.modules["frappe.utils"]
		frappe.utils.cint = lambda v: int(v or 0)
		perm = types.ModuleType("meta_omnichannel.permissions")
		perm.ensure_omnichannel_agent = MagicMock()
		perm.has_conversation_permission = MagicMock(return_value=True)
		perm.user_is_omnichannel_admin = MagicMock(return_value=True)
		sys.modules["meta_omnichannel.permissions"] = perm
		# Do not stub datetimes — use the real helper module.
		sys.modules.pop("meta_omnichannel.utils.datetimes", None)
		sys.modules.pop("meta_omnichannel.api.inbox", None)
		import meta_omnichannel.api.inbox as inbox_mod

		importlib.reload(inbox_mod)
		cls.inbox = inbox_mod

	@classmethod
	def tearDownClass(cls):
		# Restore prior modules so later suites are not poisoned.
		for key, mod in cls._prev.items():
			if mod is None:
				sys.modules.pop(key, None)
			else:
				sys.modules[key] = mod
		sys.modules.pop("meta_omnichannel.api.inbox", None)
		sys.modules.pop("meta_omnichannel.utils.datetimes", None)

	def test_serialize_includes_contact_and_customer_fields(self):
		row = SimpleNamespace(
			name="CONV-1",
			provider="Facebook",
			channel="CHAN",
			participant_name="29485925441103212",
			participant_id="29485925441103212",
			status="Open",
			assigned_to=None,
			unread_count=0,
			last_message_at=None,
			last_message_preview="",
			last_inbound_at=None,
			crm_contact="CT-1",
			crm_lead=None,
			page_id="327138907153012",
		)
		payload = self.inbox._serialize_conversation(
			row,
			page_name="White box",
			contact_display_name="Manual Contact",
			customer_profile={
				"customer_name": "Mostafa Elareef",
				"customer_profile_pic_url": "https://cdn.example/a.jpg",
				"customer_profile_status": "available",
				"customer_profile_fetched_at": "t",
			},
		)
		self.assertEqual(payload["page_name"], "White box")
		self.assertEqual(payload["contact_display_name"], "Manual Contact")
		self.assertEqual(payload["customer_name"], "Mostafa Elareef")
		self.assertEqual(payload["participant_name"], "29485925441103212")


class TestFrontendProfileTitleContract(unittest.TestCase):
	def test_primary_title_priority_in_source(self):
		from pathlib import Path

		js = (
			Path(__file__).resolve().parents[2]
			/ "meta_omnichannel"
			/ "public"
			/ "frontend"
			/ "omnichannel.js"
		).read_text(encoding="utf-8")
		fn = js[
			js.index("function conversationPrimaryTitle") : js.index("function conversationInitials")
		]
		self.assertIn("contact_display_name", fn)
		self.assertIn("customer_name", fn)
		self.assertIn("participant_name", fn)
		self.assertNotIn("page_name", fn)
		self.assertIn("PROFILE_REFRESH_DELAY_MS = 60000", js)
		self.assertIn("PROFILE_REFRESH_MAX = 2", js)
		self.assertIn("meta_omnichannel.facebook_messenger.api.get_customer_profile", js)
		self.assertIn("oc-avatar", js)
		self.assertNotIn("connector_api_key", js)
		self.assertNotIn("X-API-Key", js)


if __name__ == "__main__":
	unittest.main()
