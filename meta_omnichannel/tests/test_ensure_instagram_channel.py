"""Focused tests for ``_ensure_instagram_channel`` legacy + commercial behavior."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock


def _install_fake_frappe() -> MagicMock:
	frappe = MagicMock()
	frappe._ = lambda x: x
	frappe.ValidationError = type("ValidationError", (Exception,), {})

	def _throw(msg, exc=None):
		raise (exc or frappe.ValidationError)(msg)

	frappe.throw = MagicMock(side_effect=_throw)
	frappe.db = MagicMock()
	frappe.get_doc = MagicMock()
	sys.modules["frappe"] = frappe
	utils = types.ModuleType("frappe.utils")
	utils.cint = int  # type: ignore[attr-defined]
	utils.now_datetime = MagicMock(return_value="2026-04-01 12:00:00")  # type: ignore[attr-defined]
	sys.modules["frappe.utils"] = utils
	return frappe


class TestEnsureInstagramChannel(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()
		import meta_omnichannel.instagram.sync as sync_mod

		importlib.reload(sync_mod)
		cls.sync = sync_mod

	def setUp(self):
		self.frappe.db.reset_mock(side_effect=True, return_value=True)
		self.frappe.get_doc.reset_mock(side_effect=True, return_value=True)
		self.frappe.db.get_value.side_effect = None
		self.frappe.db.get_value.return_value = None
		self.frappe.db.set_value.side_effect = None
		doc = MagicMock()
		doc.name = "CHAN-IG-NEW"
		doc.insert = MagicMock(return_value=doc)
		self.frappe.get_doc.return_value = doc

	def test_legacy_connected_channel_identity_preserved_without_oauth_metadata(self):
		"""Existing production Channel keeps name/id; sync/inbound need no OAuth fields."""
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CHAN-IG-LEGACY",
			channel_name="@mostafa.el3ref",
			external_account_name="@mostafa.el3ref",
			status="Connected",
			is_enabled=1,
		)
		# Sync/inbound call signature — no username/commercial metadata.
		name = self.sync._ensure_instagram_channel("17841422909125757")
		self.assertEqual(name, "CHAN-IG-LEGACY")
		self.frappe.get_doc.assert_not_called()
		self.frappe.db.set_value.assert_not_called()

	def test_sync_does_not_overwrite_display_when_username_absent(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CHAN-IG-1",
			channel_name="@mostafa.el3ref",
			external_account_name="@mostafa.el3ref",
			status="Connected",
			is_enabled=1,
		)
		self.sync._ensure_instagram_channel("17841422909125757", reactivate=False)
		self.frappe.db.set_value.assert_not_called()

	def test_sync_does_not_reactivate_disconnected_channel(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CHAN-IG-1",
			channel_name="@mostafa.el3ref",
			external_account_name="@mostafa.el3ref",
			status="Disconnected",
			is_enabled=0,
		)
		name = self.sync._ensure_instagram_channel("17841422909125757")
		self.assertEqual(name, "CHAN-IG-1")
		self.frappe.get_doc.assert_not_called()
		self.frappe.db.set_value.assert_not_called()

	def test_authorized_connect_reactivates_disconnected_channel(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CHAN-IG-1",
			channel_name="@mostafa.el3ref",
			external_account_name="@mostafa.el3ref",
			status="Disconnected",
			is_enabled=0,
		)
		name = self.sync._ensure_instagram_channel(
			"17841422909125757",
			username="mostafa.el3ref",
			reactivate=True,
		)
		self.assertEqual(name, "CHAN-IG-1")
		self.frappe.get_doc.assert_not_called()
		self.frappe.db.set_value.assert_called_once_with(
			"Omnichannel Channel",
			"CHAN-IG-1",
			{"status": "Connected", "is_enabled": 1},
			update_modified=False,
		)

	def test_missing_channel_without_reactivate_fails_closed(self):
		self.frappe.db.get_value.return_value = None
		with self.assertRaises(self.frappe.ValidationError):
			self.sync._ensure_instagram_channel("17841422909125757")
		self.frappe.get_doc.assert_not_called()

	def test_authorized_connect_creates_new_channel_once(self):
		self.frappe.db.get_value.return_value = None
		name = self.sync._ensure_instagram_channel(
			"999000111",
			username="new.brand",
			reactivate=True,
		)
		self.assertEqual(name, "CHAN-IG-NEW")
		fields = self.frappe.get_doc.call_args.args[0]
		self.assertEqual(fields["provider"], "Instagram")
		self.assertEqual(fields["external_account_id"], "999000111")
		self.assertEqual(fields["channel_name"], "@new.brand")
		self.assertEqual(fields["status"], "Connected")

	def test_connect_updates_display_without_duplicating_channel(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CHAN-IG-1",
			channel_name="Instagram Account 17841422909125757",
			external_account_name="Instagram Account 17841422909125757",
			status="Connected",
			is_enabled=1,
		)
		name = self.sync._ensure_instagram_channel(
			"17841422909125757",
			username="mostafa.el3ref",
			reactivate=True,
		)
		self.assertEqual(name, "CHAN-IG-1")
		self.frappe.get_doc.assert_not_called()
		self.frappe.db.set_value.assert_called_once_with(
			"Omnichannel Channel",
			"CHAN-IG-1",
			{
				"channel_name": "@mostafa.el3ref",
				"external_account_name": "@mostafa.el3ref",
			},
			update_modified=False,
		)


class TestUpsertSkipsDisconnectedLegacy(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()
		import meta_omnichannel.instagram.sync as sync_mod

		importlib.reload(sync_mod)
		cls.sync = sync_mod

	def setUp(self):
		self.frappe.db.reset_mock(side_effect=True, return_value=True)
		self.frappe.get_doc.reset_mock(side_effect=True, return_value=True)

	def test_upsert_skips_disconnected_without_creating_duplicate(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CHAN-IG-1",
			status="Disconnected",
			is_enabled=0,
		)
		out = self.sync.upsert_instagram_conversation(
			{"account_id": "17841422909125757", "sender_id": "IGSID-1"}
		)
		self.assertIsNone(out)
		self.frappe.get_doc.assert_not_called()

	def test_upsert_works_for_existing_connected_legacy_channel(self):
		channel = SimpleNamespace(
			name="CHAN-IG-LEGACY",
			channel_name="@mostafa.el3ref",
			external_account_name="@mostafa.el3ref",
			status="Connected",
			is_enabled=1,
		)

		def _get_value(doctype, filters=None, fieldname=None, **kwargs):
			if doctype == "Omnichannel Channel":
				return channel
			if doctype == "Omnichannel Conversation":
				return "CONV-EXISTING"
			return None

		self.frappe.db.get_value.side_effect = _get_value
		out = self.sync.upsert_instagram_conversation(
			{
				"account_id": "17841422909125757",
				"sender_id": "IGSID-1",
				"last_message": "hello",
			}
		)
		self.assertEqual(out, "CONV-EXISTING")
		self.frappe.get_doc.assert_not_called()


if __name__ == "__main__":
	unittest.main()
