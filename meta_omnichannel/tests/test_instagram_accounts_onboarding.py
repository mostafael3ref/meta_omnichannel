"""Instagram account discovery/connect/inventory tests (mocked — no live Connector)."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from meta_omnichannel.facebook_messenger.oauth import FLOW_MODE_ERPNEXT_RETURN
from meta_omnichannel.meta_connectors.errors import (
	ConnectorConflictError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
)


class RedisCompatibleCache:
	def __init__(self):
		self.redis: dict[Any, Any] = {}
		self.ttls: dict[Any, Any] = {}
		self.pickled: dict[Any, Any] = {}
		self.local: dict[Any, Any] = {}

	def make_key(self, key, user=None, shared=False):
		return f"site|{key}"

	def set(self, key, value, nx=False, ex=None, **_kwargs):
		if nx and key in self.redis:
			return False
		self.redis[key] = value
		if ex is not None:
			self.ttls[key] = ex
		return True

	def get(self, key):
		return self.redis.get(key)

	def eval(self, script, numkeys, key, *args):
		token = args[0] if args else None
		if self.redis.get(key) == token:
			self.redis.pop(key, None)
			self.ttls.pop(key, None)
			return 1
		return 0

	def set_value(self, key, value, expires_in_sec=None, user=None):
		raw = self.make_key(key, user=user)
		self.pickled[raw] = value
		self.ttls[raw] = expires_in_sec

	def get_value(self, key, user=None, shared=False, generator=None):
		raw = self.make_key(key, user=user, shared=shared)
		if raw in self.local:
			return self.local[raw]
		if raw in self.pickled:
			val = self.pickled[raw]
			self.local[raw] = val
			return val
		self.local[raw] = None
		return None

	def delete_value(self, key, user=None):
		raw = self.make_key(key, user=user)
		self.pickled.pop(raw, None)
		self.local.pop(raw, None)
		self.ttls.pop(raw, None)


def _install_fake_frappe() -> MagicMock:
	frappe = MagicMock()
	frappe.PermissionError = type("PermissionError", (Exception,), {})
	frappe.ValidationError = type("ValidationError", (Exception,), {})

	def throw(msg, exc=None):
		raise (exc or Exception)(msg)

	frappe.throw.side_effect = throw
	frappe.whitelist = lambda *a, **k: (lambda fn: fn)
	frappe._ = lambda x: x
	frappe.session.user = "Administrator"
	frappe.db = MagicMock()
	frappe.db.commit = MagicMock()
	frappe.get_roles = MagicMock(return_value=["System Manager"])
	frappe._cache = RedisCompatibleCache()
	frappe.cache = lambda: frappe._cache

	settings = MagicMock()
	settings.connector_tenant_id = "tenant-1"
	frappe.get_single = MagicMock(return_value=settings)

	utils = types.ModuleType("frappe.utils")
	utils.cint = int  # type: ignore[attr-defined]
	utils.now_datetime = MagicMock(return_value="2026-04-01 12:00:00")  # type: ignore[attr-defined]
	frappe.utils = utils
	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	# Clear cached sync import that may have failed against a prior incomplete frappe.utils.
	sys.modules.pop("meta_omnichannel.instagram.sync", None)
	sys.modules.pop("meta_omnichannel.onboarding.instagram_accounts", None)
	return frappe


ACCOUNT_ID = "17841422909125757"


def _auth_ready(**overrides):
	data = {
		"session_id": "sess-ig",
		"status": "authorized",
		"authorization_complete": True,
		"commercial_onboarding_ready": True,
		"missing_required_permissions": [],
		"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		"provider": "instagram",
		"tenant_id": "tenant-1",
	}
	data.update(overrides)
	return data


def _connected(**overrides):
	data = {
		"tenant_id": "tenant-1",
		"provider": "instagram",
		"account_id": ACCOUNT_ID,
		"username": "mostafa.el3ref",
		"name": "Mostafa",
		"connection_status": "active",
		"webhook_status": "subscribed",
		"webhook_verified": True,
		"token_health": "healthy",
		"messaging_delivery": "not_verified_in_connect",
		"credentials_connected": True,
	}
	data.update(overrides)
	return data


class TestInstagramAccountsOnboarding(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe._cache = RedisCompatibleCache()
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		self.frappe.get_single.return_value = settings
		self.frappe.db.reset_mock()
		self.frappe.db.commit = MagicMock()
		self.frappe.db.get_value.return_value = None

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.instagram_oauth as oauth_mod
		import meta_omnichannel.onboarding.instagram_accounts as accounts_mod

		importlib.reload(permissions)
		importlib.reload(oauth_mod)
		importlib.reload(accounts_mod)
		self.oauth = oauth_mod
		self.accounts = accounts_mod
		self.oauth._bind_oauth_session(
			session_id="sess-ig",
			user="Administrator",
			tenant_id="tenant-1",
		)

	def test_discover_requires_ready_session(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready(
				commercial_onboarding_ready=False,
				missing_required_permissions=["instagram_basic"],
			)
			out = self.accounts.discover_instagram_accounts(session_id="sess-ig")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "missing_required_permissions")

	def test_discover_stores_selection_and_requires_confirmation(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"session_id": "sess-ig",
				"accounts": [
					{
						"account_id": ACCOUNT_ID,
						"username": "mostafa.el3ref",
						"name": "Mostafa",
					}
				],
			}
			out = self.accounts.discover_instagram_accounts(session_id="sess-ig")
		self.assertTrue(out["ok"])
		self.assertTrue(out["require_explicit_confirmation"])
		self.assertEqual(out["count"], 1)
		self.assertTrue(out["selection_token"])

	def test_confirm_rejects_unauthorized_asset(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID, "username": "mostafa.el3ref"}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
		out = self.accounts.confirm_instagram_account(
			selection_token=discovered["selection_token"],
			account_id="999999",
		)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "unauthorized_asset")

	def test_confirm_success_creates_channel(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID, "username": "mostafa.el3ref"}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.return_value = _connected()
			with patch.object(
				self.accounts, "_ensure_instagram_channel", return_value="CH-IG-1"
			) as ensure:
				out = self.accounts.confirm_instagram_account(
					selection_token=discovered["selection_token"],
					account_id=ACCOUNT_ID,
				)
		self.assertTrue(out["ok"])
		self.assertEqual(out["channel"], "CH-IG-1")
		self.assertFalse(out["messaging_delivery_tested"])
		self.assertEqual(out["messaging_delivery"], "not_verified_in_connect")
		ensure.assert_called_once()
		self.assertTrue(ensure.call_args.kwargs.get("reactivate"))
		self.frappe.db.commit.assert_called()

	def test_confirm_webhook_failure_does_not_create_channel(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID, "username": "mostafa.el3ref"}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.return_value = _connected(
				webhook_status="failed", webhook_verified=False
			)
			with patch.object(self.accounts, "_ensure_instagram_channel") as ensure:
				out = self.accounts.confirm_instagram_account(
					selection_token=discovered["selection_token"],
					account_id=ACCOUNT_ID,
				)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "webhook_verification_failed")
		self.assertTrue(out.get("reconcile_token"))
		ensure.assert_not_called()

	def test_confirm_ownership_conflict(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.side_effect = ConnectorConflictError(
				"owned"
			)
			out = self.accounts.confirm_instagram_account(
				selection_token=discovered["selection_token"],
				account_id=ACCOUNT_ID,
			)
		self.assertEqual(out["error_code"], "ownership_conflict")

	def test_confirm_forbidden_not_ready(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.side_effect = ConnectorForbiddenError(
				"not ready"
			)
			out = self.accounts.confirm_instagram_account(
				selection_token=discovered["selection_token"],
				account_id=ACCOUNT_ID,
			)
		self.assertEqual(out["error_code"], "unauthorized_or_not_ready")

	def test_confirm_server_error_retryable(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.side_effect = ConnectorServerError("503")
			out = self.accounts.confirm_instagram_account(
				selection_token=discovered["selection_token"],
				account_id=ACCOUNT_ID,
			)
		self.assertTrue(out.get("retryable"))
		self.assertEqual(out["error_code"], "webhook_or_connector_unavailable")

	def test_channel_create_failure_stores_reconcile_retry(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID, "username": "mostafa.el3ref"}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.return_value = _connected()
			with patch.object(
				self.accounts,
				"_ensure_instagram_channel",
				side_effect=RuntimeError("db down"),
			):
				out = self.accounts.confirm_instagram_account(
					selection_token=discovered["selection_token"],
					account_id=ACCOUNT_ID,
				)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "channel_create_failed")
		token = out["reconcile_token"]
		with patch.object(
			self.accounts, "_ensure_instagram_channel", return_value="CH-RETRY"
		):
			retried = self.accounts.retry_instagram_account_channel(
				reconcile_token=token
			)
		self.assertTrue(retried["ok"])
		self.assertEqual(retried["channel"], "CH-RETRY")
		self.assertTrue(retried.get("reconciled"))

	def test_duplicate_connect_lock_busy(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			# Pre-acquire lock to simulate concurrent connect.
			token, status = self.accounts._acquire_connect_lock("tenant-1", ACCOUNT_ID)
			self.assertEqual(status, "acquired")
			self.assertTrue(token)
			out = self.accounts.confirm_instagram_account(
				selection_token=discovered["selection_token"],
				account_id=ACCOUNT_ID,
			)
		self.assertEqual(out["error_code"], "connection_in_progress")

	def test_list_connections_read_only(self):
		channel = MagicMock()
		channel.name = "CH-IG-1"
		channel.status = "Connected"
		channel.is_enabled = 1
		self.frappe.db.get_value.return_value = channel
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.list_connections.return_value = {
				"tenant_id": "tenant-1",
				"connections": [
					{
						"account_id": ACCOUNT_ID,
						"username": "mostafa.el3ref",
						"connection_status": "active",
						"token_health": "healthy",
						"webhook_status": "subscribed",
					}
				],
			}
			out = self.accounts.list_instagram_connections()
		self.assertTrue(out["ok"])
		self.assertTrue(out["read_only"])
		self.assertFalse(out["manage_actions_enabled"])
		row = out["connections"][0]
		self.assertFalse(row["can_disconnect"])
		self.assertFalse(row["can_reconnect"])
		self.assertFalse(row["can_delete_account"])
		self.assertEqual(row["channel"]["name"], "CH-IG-1")
		self.assertNotIn("access_token", row)

	def test_list_connections_inventory_error(self):
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.list_connections.side_effect = ConnectorError("down")
			out = self.accounts.list_instagram_connections()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "inventory_unreachable")
		self.assertTrue(out["read_only"])

	def test_existing_channel_preserved_on_reconnect(self):
		existing = MagicMock()
		existing.name = "CH-EXISTING"
		self.frappe.db.get_value.return_value = existing
		with patch.object(self.accounts, "InstagramOAuthConnector") as cls:
			cls.return_value.get_authorization.return_value = _auth_ready()
			cls.return_value.list_accounts.return_value = {
				"tenant_id": "tenant-1",
				"accounts": [{"account_id": ACCOUNT_ID, "username": "mostafa.el3ref"}],
			}
			discovered = self.accounts.discover_instagram_accounts(session_id="sess-ig")
			cls.return_value.connect_account.return_value = _connected()
			with patch.object(
				self.accounts, "_ensure_instagram_channel", return_value="CH-EXISTING"
			) as ensure:
				out = self.accounts.confirm_instagram_account(
					selection_token=discovered["selection_token"],
					account_id=ACCOUNT_ID,
				)
		self.assertTrue(out["ok"])
		self.assertTrue(out["already_linked"])
		self.assertEqual(out["channel"], "CH-EXISTING")
		ensure.assert_called_once()


if __name__ == "__main__":
	unittest.main()
