"""Facebook Connected Accounts inventory, disconnect, reconnect gating."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from meta_omnichannel.facebook_messenger.oauth import (
	PAGES_CONNECTIONS_PATH,
	PAGES_DISCONNECT_PATH,
	FacebookOAuthConnector,
	normalize_connections_payload,
	normalize_page_disconnect_payload,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorUnreachableError,
	ConnectorValidationError,
)


class RedisCompatibleCache:
	def __init__(self):
		self.redis: dict = {}
		self.ttls: dict = {}
		self.pickled: dict = {}
		self.local: dict = {}
		self.raise_on_set = False
		# Production redis-py often returns bytes for raw SET values.
		self.get_returns_bytes = False

	def make_key(self, key, user=None, shared=False):
		return f"site|{key}"

	def set(self, key, value, nx=False, ex=None, **_kwargs):
		if self.raise_on_set:
			raise RuntimeError("redis unavailable")
		if nx and key in self.redis:
			return False
		self.redis[key] = value
		if ex is not None:
			self.ttls[key] = ex
		return True

	def get(self, key):
		value = self.redis.get(key)
		if value is None:
			return None
		if self.get_returns_bytes and isinstance(value, str):
			return value.encode("utf-8")
		return value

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
	frappe.db.exists = MagicMock(return_value=False)
	frappe.get_all = MagicMock(return_value=[])
	frappe.get_roles = MagicMock(return_value=["System Manager"])
	frappe._redis_cache = RedisCompatibleCache()
	frappe.cache = lambda: frappe._redis_cache
	frappe.utils = types.ModuleType("frappe.utils")
	frappe.utils.cint = lambda x: int(x or 0)

	settings = MagicMock()
	settings.connector_tenant_id = "tenant-1"
	settings.connection_status = "Connected"
	frappe.get_single = MagicMock(return_value=settings)

	utils = types.ModuleType("frappe.utils")
	utils.get_url = MagicMock(side_effect=lambda path="": f"https://crm.example.com{path}")
	utils.cint = lambda x: int(x or 0)
	utils.now_datetime = MagicMock()
	frappe.utils = utils
	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	return frappe


def _connection(**overrides):
	row = {
		"page_id": "1461662030368511",
		"page_name": "Entishar logistics",
		"connection_status": "active",
		"webhook_status": "unknown",
		"webhook_verified": False,
		"token_health": "unknown",
		"connected_at": 1797330400,
		"updated_at": 1797330400,
		"reconnection_required": False,
		"reconnection_reasons": [],
		"remote_unsubscribe_status": None,
		"remote_unsubscribe_error": None,
		"remote_unsubscribe_at": None,
	}
	row.update(overrides)
	return row


def _inventory(connections=None, tenant_id="tenant-1"):
	return {
		"tenant_id": tenant_id,
		"provider": "facebook",
		"connections": connections
		if connections is not None
		else [_connection()],
	}


class TestNormalizeConnections(unittest.TestCase):
	def test_inventory_rejects_tokens_and_unknown_not_verified(self):
		out = normalize_connections_payload(
			_inventory(
				[
					_connection(
						webhook_status="unknown",
						webhook_verified=True,
						token_health="unknown",
					)
				]
			),
			context="test",
		)
		row = out["connections"][0]
		self.assertFalse(row["webhook_verified"])
		self.assertEqual(row["webhook_status"], "unknown")
		with self.assertRaises(ConnectorError):
			normalize_connections_payload(
				{
					"tenant_id": "tenant-1",
					"provider": "facebook",
					"connections": [
						{
							**_connection(),
							"access_token": "EAA",
						}
					],
				},
				context="test",
			)

	def test_disconnect_payload(self):
		out = normalize_page_disconnect_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "111",
				"status": "revoked",
				"profiles_deleted": 3,
				"webhook_unsubscribe": "ok",
				"webhook_unsubscribe_error": None,
				"idempotent": False,
				"instagram_protection": "none",
			},
			context="test",
		)
		self.assertEqual(out["status"], "revoked")
		self.assertEqual(out["profiles_deleted"], 3)


class TestFacebookConnectedAccountsService(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe._redis_cache = RedisCompatibleCache()
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		settings.connection_status = "Connected"
		self.frappe.get_single.return_value = settings
		self.frappe.db.get_value.side_effect = None
		self.frappe.db.get_value.return_value = None
		self.frappe.db.exists.side_effect = None
		self.frappe.db.exists.return_value = False
		self.frappe.get_all.return_value = []
		self.frappe.db.set_value.reset_mock(side_effect=True, return_value=True)
		self.frappe.db.set_value.side_effect = None
		self.frappe.db.set_value.return_value = None
		self.frappe.db.commit = MagicMock()

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.facebook_account_deletion as deletion
		import meta_omnichannel.onboarding.facebook_accounts as accounts
		import meta_omnichannel.onboarding.facebook_pages as pages
		import meta_omnichannel.onboarding.service as service

		importlib.reload(permissions)
		importlib.reload(service)
		importlib.reload(deletion)
		importlib.reload(pages)
		importlib.reload(accounts)
		self.accounts = accounts
		self.pages = pages
		self.service = service

	def test_list_requires_admin(self):
		self.frappe.session.user = "agent@example.com"
		self.frappe.get_roles.return_value = ["Omnichannel Agent"]
		with self.assertRaises(self.frappe.PermissionError):
			self.accounts.list_facebook_connections()

	def test_authorized_inventory_and_unknown_health_display(self):
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory()
			out = self.accounts.list_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("read_only"))
		self.assertEqual(out["count"], 1)
		row = out["connections"][0]
		self.assertEqual(row["token_health"], "not_verified")
		self.assertEqual(row["webhook_status"], "not_verified")
		self.assertFalse(row["webhook_verified"])
		self.assertTrue(row["can_disconnect"])
		self.assertNotIn("access_token", str(out))

	def test_inventory_get_performs_zero_channel_writes(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="1461662030368511",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[
					_connection(connection_status="revoked"),
				]
			)
			out = self.accounts.list_facebook_connections()
		self.assertTrue(out["ok"])
		self.frappe.db.set_value.assert_not_called()

	def test_legacy_reconcile_arg_cannot_cause_writes(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="1461662030368511",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[_connection(connection_status="revoked")]
			)
			out = self.accounts.list_facebook_connections(reconcile=1)
		self.assertTrue(out["ok"])
		self.frappe.db.set_value.assert_not_called()

	def test_authorized_reconcile_post_disables_revoked(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Entishar logistics",
			external_account_name="Entishar logistics",
			status="Connected",
			is_enabled=1,
			external_account_id="1461662030368511",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[_connection(connection_status="revoked")]
			)
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertIn("1461662030368511", out["summary"]["disabled"])
		self.frappe.db.set_value.assert_called()
		args = self.frappe.db.set_value.call_args
		self.assertEqual(args.args[2]["status"], "Disconnected")
		self.assertEqual(args.args[2]["is_enabled"], 0)

	def test_reconcile_requires_admin(self):
		self.frappe.session.user = "agent@example.com"
		self.frappe.get_roles.return_value = ["Omnichannel Agent"]
		with self.assertRaises(self.frappe.PermissionError):
			self.accounts.reconcile_facebook_connections()

	def test_reconcile_inventory_failure_preserves_local_state(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = ConnectorUnreachableError(
				"down"
			)
			out = self.accounts.reconcile_facebook_connections()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "inventory_unreachable")
		self.frappe.db.set_value.assert_not_called()

	def test_missing_inventory_entries_do_not_disable_unrelated_channels(self):
		# Local channel exists for page 999, inventory only has page 111 active.
		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			page_id = None
			if isinstance(filters, dict):
				page_id = filters.get("external_account_id")
			if page_id == "999":
				return SimpleNamespace(
					name="CH-999",
					channel_name="Other",
					status="Connected",
					is_enabled=1,
					external_account_id="999",
				)
			if page_id == "111":
				return SimpleNamespace(
					name="CH-111",
					channel_name="Listed",
					status="Connected",
					is_enabled=1,
					external_account_id="111",
				)
			return None

		self.frappe.db.get_value.side_effect = _get_value
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[_connection(page_id="111", page_name="Listed", connection_status="active")]
			)
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.frappe.db.set_value.assert_not_called()

	def test_stale_reconcile_skips_page_with_in_flight_lock(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		# Hold page connect lock as a newer disconnect/connect would.
		token, status = self.pages._acquire_connect_lock("tenant-1", "111")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		self.assertTrue(token)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[_connection(page_id="111", page_name="Page", connection_status="revoked")]
			)
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertIn("111", out["summary"]["skipped_in_progress"])
		self.frappe.db.set_value.assert_not_called()

	def test_tenant_mismatch(self):
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				tenant_id="other"
			)
			out = self.accounts.list_facebook_connections()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "tenant_mismatch")

	def _disconnect_ok(self, page_id="111", page_name="Page", **overrides):
		payload = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": page_id,
			"status": "revoked",
			"profiles_deleted": 0,
			"webhook_unsubscribe": "ok",
			"webhook_unsubscribe_error": None,
			"idempotent": False,
			"instagram_protection": "none",
		}
		payload.update(overrides)
		return payload

	def test_disconnect_disables_channel(self):
		channel = SimpleNamespace(
			name="CH-1",
			channel_name="Entishar logistics",
			external_account_name="Entishar logistics",
			status="Connected",
			is_enabled=1,
			external_account_id="1461662030368511",
		)
		self.frappe.db.get_value.return_value = channel
		revoked = _inventory(
			[_connection(connection_status="revoked")]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			# Gate inventory (active) then under-lock revalidation (revoked).
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory(),
				revoked,
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				page_id="1461662030368511",
				profiles_deleted=3,
			)
			out = self.accounts.disconnect_facebook_page(
				page_id="1461662030368511"
			)
		self.assertTrue(out["ok"])
		self.assertEqual(out["status"], "revoked")
		self.assertTrue(out["history_preserved"])
		self.frappe.db.set_value.assert_called()
		args = self.frappe.db.set_value.call_args
		self.assertEqual(args.args[0], "Omnichannel Channel")
		self.assertEqual(args.args[1], "CH-1")
		self.assertEqual(args.args[2]["status"], "Disconnected")
		self.assertEqual(args.args[2]["is_enabled"], 0)
		self.frappe.db.commit.assert_called()

	def test_shared_instagram_protection_warning(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			external_account_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="111", page_name="Page")]),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				webhook_unsubscribe="skipped_shared_instagram",
				instagram_protection="shared",
			)
			out = self.accounts.disconnect_facebook_page(page_id="111")
		self.assertTrue(out["ok"])
		self.assertIn("Instagram", out["warning"])

	def test_remote_unsubscribe_failure_still_disables_local(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			external_account_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="111", page_name="Page")]),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				webhook_unsubscribe="failed",
				webhook_unsubscribe_error="remote_error",
			)
			out = self.accounts.disconnect_facebook_page(page_id="111")
		self.assertTrue(out["ok"])
		self.assertIn("remote webhook cleanup", out["warning"].lower())
		self.frappe.db.set_value.assert_called()

	def test_stale_disconnect_reconciles_inventory(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			external_account_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="111", page_name="Page")]),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				webhook_unsubscribe="skipped_stale",
				idempotent=True,
			)
			out = self.accounts.disconnect_facebook_page(page_id="111")
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("reconciled_from_inventory") or out["status"] == "revoked")

	def test_network_timeout_reconciles_without_blind_retry(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			external_account_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="111", page_name="Page")]),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
			]
			oauth_cls.return_value.disconnect_page.side_effect = ConnectorUnreachableError(
				"timeout"
			)
			out = self.accounts.disconnect_facebook_page(page_id="111")
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("reconciled_from_inventory"))
		self.assertEqual(oauth_cls.return_value.disconnect_page.call_count, 1)

	def test_paused_blocks_disconnect_and_reconnect(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			external_account_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		paused = _inventory(
			[_connection(page_id="111", page_name="Page", connection_status="paused")]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = paused
			out = self.accounts.disconnect_facebook_page(page_id="111")
			gate = self.accounts.assert_page_reconnect_allowed("111")
		self.assertEqual(out["error_code"], "account_paused")
		self.assertEqual(gate["error_code"], "account_paused")
		oauth_cls.return_value.disconnect_page.assert_not_called()

	def test_inventory_unavailable_preserves_local_state(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = ConnectorUnreachableError(
				"down"
			)
			out = self.accounts.list_facebook_connections()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "inventory_unreachable")
		self.frappe.db.set_value.assert_not_called()

	def test_unauthorized_inventory(self):
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = ConnectorAuthError(
				"bad key"
			)
			out = self.accounts.list_facebook_connections()
		self.assertEqual(out["error_code"], "inventory_unauthorized")

	def test_reconnect_requires_local_channel(self):
		self.frappe.db.get_value.return_value = None
		gate = self.accounts.assert_page_reconnect_allowed("999")
		self.assertEqual(gate["error_code"], "channel_not_found")

	def test_confirm_rejects_wrong_intended_page(self):
		self.frappe.db.get_value.return_value = None
		# Seed selection with intended page.
		token = self.pages._store_selection(
			{
				"session_id": "sess",
				"user": "Administrator",
				"tenant_id": "tenant-1",
				"facebook_user_id": "fb-user",
				"eligible_page_ids": ["111", "222"],
				"pages": [
					{"id": "111", "name": "A", "tasks": ["MESSAGING"]},
					{"id": "222", "name": "B", "tasks": ["MESSAGING"]},
				],
				"intended_page_id": "111",
			}
		)
		out = self.pages.confirm_facebook_page(selection_token=token, page_id="222")
		self.assertEqual(out["error_code"], "intended_page_mismatch")

	def test_client_paths(self):
		client = MagicMock()
		list_resp = MagicMock()
		list_resp.status_code = 200
		list_resp.content = b"{}"
		list_resp.json.return_value = _inventory()
		disc_resp = MagicMock()
		disc_resp.status_code = 200
		disc_resp.content = b"{}"
		disc_resp.json.return_value = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": "111",
			"status": "revoked",
			"profiles_deleted": 0,
			"webhook_unsubscribe": "ok",
			"webhook_unsubscribe_error": None,
			"idempotent": False,
			"instagram_protection": "none",
		}
		client.request.side_effect = [list_resp, disc_resp]
		oauth = FacebookOAuthConnector(client=client)
		listed = oauth.list_connections()
		self.assertEqual(listed["connections"][0]["page_id"], "1461662030368511")
		oauth.disconnect_page(page_id="111")
		self.assertEqual(client.request.call_args_list[0].args[0], "GET")
		self.assertEqual(client.request.call_args_list[0].args[1], PAGES_CONNECTIONS_PATH)
		self.assertEqual(client.request.call_args_list[1].args[1], PAGES_DISCONNECT_PATH)


class TestStaleReconcileRace(unittest.TestCase):
	"""Deterministic under-lock revalidation (no sleep-based races)."""

	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe._redis_cache = RedisCompatibleCache()
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		self.frappe.get_single.return_value = settings
		self.frappe.db.get_value.side_effect = None
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			external_account_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		self.frappe.db.exists.side_effect = None
		self.frappe.db.exists.return_value = False
		self.frappe.get_all.return_value = []
		self.frappe.db.set_value.reset_mock(side_effect=True, return_value=True)
		self.frappe.db.set_value.side_effect = None
		self.frappe.db.commit = MagicMock()

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.facebook_account_deletion as deletion
		import meta_omnichannel.onboarding.facebook_accounts as accounts
		import meta_omnichannel.onboarding.facebook_pages as pages
		import meta_omnichannel.onboarding.service as service

		importlib.reload(permissions)
		importlib.reload(service)
		importlib.reload(deletion)
		importlib.reload(pages)
		importlib.reload(accounts)
		self.accounts = accounts
		self.pages = pages

	def test_stale_revoked_snapshot_does_not_disable_after_reconnect(self):
		# Candidate snapshot: revoked. Fresh under-lock inventory: active.
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="active",
						)
					]
				),
				# Post-reconcile display refresh.
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="active",
						)
					]
				),
			]
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertEqual(out["summary"]["actions"]["111"], "connected")
		self.assertNotIn("111", out["summary"]["disabled"])
		self.frappe.db.set_value.assert_not_called()

	def test_fresh_still_revoked_disables_channel(self):
		revoked = _inventory(
			[_connection(page_id="111", page_name="Page", connection_status="revoked")]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				revoked,
				revoked,
				revoked,
			]
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertIn("111", out["summary"]["disabled"])
		self.frappe.db.set_value.assert_called()
		self.frappe.db.commit.assert_called()

	def test_stale_paused_does_not_overwrite_fresh_active(self):
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="paused",
						)
					]
				),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="active",
						)
					]
				),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="active",
						)
					]
				),
			]
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertEqual(out["summary"]["actions"]["111"], "connected")
		self.assertNotIn("111", out["summary"]["admin_blocked"])
		self.frappe.db.set_value.assert_not_called()

	def test_fresh_inventory_failure_skips_mutation(self):
		candidate = _inventory(
			[
				_connection(
					page_id="111",
					page_name="Page",
					connection_status="revoked",
				)
			]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			# Candidate ok; under-lock fresh fetch fails; display refresh may retry.
			oauth_cls.return_value.list_connections.side_effect = [
				candidate,
				ConnectorUnreachableError("down"),
				ConnectorUnreachableError("down"),
			]
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertEqual(
			out["summary"]["actions"]["111"], "skipped_inventory_error"
		)
		self.frappe.db.set_value.assert_not_called()

	def test_missing_from_fresh_inventory_skips_mutation(self):
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
				_inventory([]),  # page missing from fresh inventory
				_inventory([]),
			]
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertEqual(
			out["summary"]["actions"]["111"], "skipped_missing_from_inventory"
		)
		self.frappe.db.set_value.assert_not_called()

	def test_lock_busy_skips_mutation(self):
		token, status = self.pages._acquire_connect_lock("tenant-1", "111")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		self.assertTrue(token)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[
					_connection(
						page_id="111",
						page_name="Page",
						connection_status="revoked",
					)
				]
			)
			out = self.accounts.reconcile_facebook_connections()
		self.assertIn("111", out["summary"]["skipped_in_progress"])
		self.frappe.db.set_value.assert_not_called()

	def test_lock_ownership_lost_skips_mutation(self):
		revoked = _inventory(
			[_connection(page_id="111", page_name="Page", connection_status="revoked")]
		)
		calls = {"n": 0}

		def _list_connections():
			calls["n"] += 1
			if calls["n"] >= 2:
				# Simulate TTL expiry / stolen ownership during Connector HTTP.
				self.frappe._redis_cache.redis.clear()
			return revoked

		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = _list_connections
			out = self.accounts.reconcile_facebook_connections()
		self.assertEqual(out["summary"]["actions"]["111"], "skipped_lock_lost")
		self.frappe.db.set_value.assert_not_called()

	def test_local_channel_reread_under_lock_before_disable(self):
		# Stale pre-lock view would be Connected; once the page lock is held the
		# Channel is already Disconnected — mutation must use the under-lock read.
		stale = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		fresh = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Disconnected",
			is_enabled=0,
			external_account_id="111",
		)

		def _get_value(*args, **kwargs):
			cache = self.frappe.cache()
			for key in cache.redis:
				if "omnichannel_fb_page_connect_lock:" in str(key):
					return fresh
			return stale

		self.frappe.db.get_value.side_effect = _get_value
		revoked = _inventory(
			[_connection(page_id="111", page_name="Page", connection_status="revoked")]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				revoked,
				revoked,
				revoked,
			]
			out = self.accounts.reconcile_facebook_connections()
		self.assertEqual(out["summary"]["actions"]["111"], "already_disabled")
		self.frappe.db.set_value.assert_not_called()

	def test_commit_before_lock_release_order(self):
		order: list[str] = []
		revoked = _inventory(
			[_connection(page_id="111", page_name="Page", connection_status="revoked")]
		)

		def _commit():
			order.append("commit")

		original_release = self.accounts._release_connect_lock

		def _release(tenant_id, page_id, token):
			order.append("release")
			return original_release(tenant_id, page_id, token)

		self.frappe.db.commit.side_effect = _commit
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				revoked,
				revoked,
				revoked,
			]
			with patch.object(self.accounts, "_release_connect_lock", side_effect=_release):
				out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertIn("111", out["summary"]["disabled"])
		self.assertEqual(order, ["commit", "release"])

	def test_disconnect_timeout_reconciles_under_held_lock(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="111", page_name="Page")]),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
			]
			oauth_cls.return_value.disconnect_page.side_effect = ConnectorUnreachableError(
				"timeout"
			)
			out = self.accounts.disconnect_facebook_page(page_id="111")
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("reconciled_from_inventory"))
		self.assertEqual(oauth_cls.return_value.disconnect_page.call_count, 1)
		self.frappe.db.set_value.assert_called()
		self.frappe.db.commit.assert_called()

	def test_stale_disconnect_reconciles_under_held_lock(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Connected",
			is_enabled=1,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="111", page_name="Page")]),
				_inventory(
					[
						_connection(
							page_id="111",
							page_name="Page",
							connection_status="revoked",
						)
					]
				),
			]
			oauth_cls.return_value.disconnect_page.return_value = {
				"tenant_id": "tenant-1",
				"page_id": "111",
				"status": "revoked",
				"webhook_unsubscribe": "skipped_stale",
				"idempotent": True,
				"instagram_protection": "none",
				"profiles_deleted": 0,
			}
			out = self.accounts.disconnect_facebook_page(page_id="111")
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("reconciled_from_inventory") or out["status"] == "revoked")
		self.frappe.db.set_value.assert_called()

	def test_oauth_reconnect_regression_intended_page_binding(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Page",
			status="Disconnected",
			is_enabled=0,
			external_account_id="111",
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[
					_connection(
						page_id="111",
						page_name="Page",
						connection_status="revoked",
					)
				]
			)
			gate = self.accounts.assert_page_reconnect_allowed("111")
		self.assertTrue(gate["ok"])
		self.assertEqual(gate["page_id"], "111")
		self.assertEqual(gate["channel"], "CH-1")

		token = self.pages._store_selection(
			{
				"session_id": "sess",
				"user": "Administrator",
				"tenant_id": "tenant-1",
				"facebook_user_id": "fb-user",
				"eligible_page_ids": ["111", "222"],
				"pages": [
					{"id": "111", "name": "A", "tasks": ["MESSAGING"]},
					{"id": "222", "name": "B", "tasks": ["MESSAGING"]},
				],
				"intended_page_id": "111",
			}
		)
		out = self.pages.confirm_facebook_page(selection_token=token, page_id="222")
		self.assertEqual(out["error_code"], "intended_page_mismatch")


def _production_revoked_row(**overrides):
	"""Sanitized shape of the live White-box revoke inventory row (no live IDs)."""
	row = _connection(
		page_id="9001",
		page_name="Sandbox Page",
		connection_status="revoked",
		webhook_status="unsubscribed",
		webhook_verified=False,
		token_health="missing",
		reconnection_required=True,
		reconnection_reasons=["credentials_missing"],
		remote_unsubscribe_status="skipped_shared_instagram",
		remote_unsubscribe_error=None,
		updated_at=1797405449,
	)
	row.update(overrides)
	return row


def _active_sibling_row(**overrides):
	row = _connection(
		page_id="9002",
		page_name="Sibling Page",
		connection_status="active",
		webhook_status="subscribed",
		webhook_verified=True,
		token_health="unknown",
		reconnection_required=False,
	)
	row.update(overrides)
	return row


class TestDisconnectConfirmIncident(unittest.TestCase):
	"""Phase 3.4.9.2 — live disconnect confirmation failure regressions."""

	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe._redis_cache = RedisCompatibleCache()
		# Reproduce production redis-py bytes returns for raw SET lock values.
		self.frappe._redis_cache.get_returns_bytes = True
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		self.frappe.get_single.return_value = settings
		self.frappe.db.get_value.side_effect = None
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-SANDBOX",
			channel_name="Sandbox Page",
			external_account_name="Sandbox Page",
			status="Connected",
			is_enabled=1,
			external_account_id="9001",
		)
		self.frappe.db.exists.side_effect = None
		self.frappe.db.exists.return_value = False
		self.frappe.get_all.return_value = []
		self.frappe.db.set_value.reset_mock(side_effect=True, return_value=True)
		self.frappe.db.set_value.side_effect = None
		self.frappe.db.commit = MagicMock()

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.facebook_account_deletion as deletion
		import meta_omnichannel.onboarding.facebook_accounts as accounts
		import meta_omnichannel.onboarding.facebook_pages as pages
		import meta_omnichannel.onboarding.service as service

		importlib.reload(permissions)
		importlib.reload(service)
		importlib.reload(deletion)
		importlib.reload(pages)
		importlib.reload(accounts)
		self.accounts = accounts
		self.pages = pages

	def _disconnect_ok(self, **overrides):
		payload = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": "9001",
			"status": "revoked",
			"profiles_deleted": 1,
			"webhook_unsubscribe": "skipped_shared_instagram",
			"webhook_unsubscribe_error": None,
			"idempotent": False,
			"instagram_protection": "shared",
		}
		payload.update(overrides)
		return payload

	def test_normalize_production_revoked_inventory_row(self):
		out = normalize_connections_payload(
			_inventory(
				[_production_revoked_row(), _active_sibling_row()],
				tenant_id="tenant-1",
			),
			context="test",
		)
		self.assertEqual(len(out["connections"]), 2)
		revoked = out["connections"][0]
		self.assertEqual(revoked["connection_status"], "revoked")
		self.assertEqual(revoked["webhook_status"], "unsubscribed")
		self.assertEqual(revoked["token_health"], "missing")
		self.assertTrue(revoked["reconnection_required"])
		self.assertEqual(
			revoked["remote_unsubscribe_status"], "skipped_shared_instagram"
		)

	def test_production_incident_disconnect_disables_with_bytes_lock(self):
		"""Exact incident shape: revoke + shared Instagram + Redis bytes lock value."""
		revoked_inventory = _inventory(
			[_production_revoked_row(), _active_sibling_row()]
		)
		active_gate = _inventory(
			[
				_connection(page_id="9001", page_name="Sandbox Page"),
				_active_sibling_row(),
			]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				active_gate,
				revoked_inventory,
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok()
			out = self.accounts.disconnect_facebook_page(page_id="9001")
		self.assertTrue(out["ok"], out)
		self.assertEqual(out["status"], "revoked")
		self.assertNotEqual(out.get("error_code"), "disconnect_reconcile_incomplete")
		self.assertIn("Instagram", out.get("warning") or "")
		self.frappe.db.set_value.assert_called()
		args = self.frappe.db.set_value.call_args
		self.assertEqual(args.args[1], "CH-SANDBOX")
		self.assertEqual(args.args[2]["status"], "Disconnected")
		self.assertEqual(args.args[2]["is_enabled"], 0)
		self.frappe.db.commit.assert_called()
		self.assertEqual(oauth_cls.return_value.disconnect_page.call_count, 1)

	def test_disconnect_skipped_shared_instagram_disables(self):
		revoked = _inventory([_production_revoked_row()])
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="9001", page_name="Sandbox Page")]),
				revoked,
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				webhook_unsubscribe="skipped_shared_instagram",
				instagram_protection="shared",
			)
			out = self.accounts.disconnect_facebook_page(page_id="9001")
		self.assertTrue(out["ok"])
		self.frappe.db.set_value.assert_called()

	def test_disconnect_remote_unsubscribe_failed_disables(self):
		revoked = _inventory(
			[
				_production_revoked_row(
					remote_unsubscribe_status="failed",
					remote_unsubscribe_error="meta_error",
				)
			]
		)
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="9001", page_name="Sandbox Page")]),
				revoked,
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				webhook_unsubscribe="failed",
				webhook_unsubscribe_error="meta_error",
				instagram_protection="none",
			)
			out = self.accounts.disconnect_facebook_page(page_id="9001")
		self.assertTrue(out["ok"])
		self.assertIn("remote webhook cleanup", (out.get("warning") or "").lower())
		self.frappe.db.set_value.assert_called()

	def test_revoked_page_remains_in_inventory_and_disables(self):
		# Revoked rows stay listed; missing-from-inventory must not be required.
		revoked = _inventory([_production_revoked_row(), _active_sibling_row()])
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="9001", page_name="Sandbox Page")]),
				revoked,
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok(
				webhook_unsubscribe="ok",
				instagram_protection="none",
			)
			out = self.accounts.disconnect_facebook_page(page_id="9001")
		self.assertTrue(out["ok"])
		self.assertIn("9001", [c["page_id"] for c in revoked["connections"]])
		self.frappe.db.set_value.assert_called()

	def test_sync_recovers_previously_revoked_without_disconnect_post(self):
		revoked = _inventory([_production_revoked_row(), _active_sibling_row()])
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = revoked
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertIn("9001", out["summary"]["disabled"])
		self.assertNotIn("9002", out["summary"]["disabled"])
		oauth_cls.return_value.disconnect_page.assert_not_called()
		self.frappe.db.set_value.assert_called()
		self.assertEqual(
			self.frappe.db.set_value.call_args.args[1], "CH-SANDBOX"
		)
		self.frappe.db.commit.assert_called()

	def test_sync_does_not_mutate_active_sibling(self):
		def _get_value(doctype, filters=None, fieldname=None, as_dict=False, **kwargs):
			page_id = filters.get("external_account_id") if isinstance(filters, dict) else None
			if page_id == "9001":
				return SimpleNamespace(
					name="CH-SANDBOX",
					channel_name="Sandbox Page",
					status="Connected",
					is_enabled=1,
					external_account_id="9001",
				)
			if page_id == "9002":
				return SimpleNamespace(
					name="CH-SIBLING",
					channel_name="Sibling Page",
					status="Connected",
					is_enabled=1,
					external_account_id="9002",
				)
			return None

		self.frappe.db.get_value.side_effect = _get_value
		revoked = _inventory([_production_revoked_row(), _active_sibling_row()])
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = revoked
			out = self.accounts.reconcile_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertIn("9001", out["summary"]["disabled"])
		self.assertIn("9002", out["summary"]["connected"])
		# Only the revoked page's Channel is written.
		for call in self.frappe.db.set_value.call_args_list:
			self.assertEqual(call.args[1], "CH-SANDBOX")

	def test_inventory_get_remains_read_only_for_revoked(self):
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = _inventory(
				[_production_revoked_row(), _active_sibling_row()]
			)
			out = self.accounts.list_facebook_connections()
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("read_only"))
		self.frappe.db.set_value.assert_not_called()
		self.frappe.db.commit.assert_not_called()
		oauth_cls.return_value.disconnect_page.assert_not_called()

	def test_bytes_lock_ownership_still_allows_mutation(self):
		token, status = self.pages._acquire_connect_lock("tenant-1", "9001")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		self.assertTrue(
			self.pages._owns_connect_lock("tenant-1", "9001", token)
		)
		# Raw get returns bytes in this fixture; ownership must still decode.
		raw = self.frappe.cache().get(
			self.frappe.cache().make_key(
				self.pages._connect_lock_key("tenant-1", "9001")
			)
		)
		self.assertIsInstance(raw, bytes)

	def test_history_preserved_flag_on_incident_disconnect(self):
		revoked = _inventory([_production_revoked_row()])
		with patch.object(self.accounts, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.side_effect = [
				_inventory([_connection(page_id="9001", page_name="Sandbox Page")]),
				revoked,
			]
			oauth_cls.return_value.disconnect_page.return_value = self._disconnect_ok()
			out = self.accounts.disconnect_facebook_page(page_id="9001")
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("history_preserved"))
		# Disable only — never delete Channel / conversations.
		self.assertEqual(self.frappe.db.set_value.call_args.args[0], "Omnichannel Channel")
		self.assertNotIn("delete", str(self.frappe.db.method_calls).lower())


class TestConnectedAccountsUiSource(unittest.TestCase):
	def test_settings_js_has_connected_accounts_section(self):
		from pathlib import Path

		src = Path(__file__).resolve().parents[1].joinpath(
			"meta_omnichannel",
			"doctype",
			"omnichannel_settings",
			"omnichannel_settings.js",
		).read_text(encoding="utf-8")
		self.assertIn("Connected Accounts", src)
		self.assertIn("list_facebook_connections", src)
		self.assertIn("disconnect_facebook_page", src)
		self.assertIn("reconcile_facebook_connections", src)
		self.assertIn("Sync Connection Status", src)
		self.assertIn("confirmSyncConnectionStatus", src)
		self.assertIn("Delete Account & Data", src)
		self.assertIn("preview_facebook_account_deletion", src)
		self.assertIn("runConnectMetaAccount({ page_id:", src)
		self.assertIn("Connect Facebook", src)
		self.assertIn("Connect Instagram", src)
		self.assertIn("Connect WhatsApp", src)
		self.assertIn("Open Inbox", src)
		self.assertIn("Test Connection", src)
		self.assertNotIn("reconcile: 1", src)
		self.assertNotIn("access_token", src)
		self.assertNotIn("connector_api_key", src.replace("payload.connector_api_key", ""))

	def test_reconcile_is_post_only_and_list_ignores_legacy_writes(self):
		from pathlib import Path

		text = (
			Path(__file__)
			.resolve()
			.parents[1]
			.joinpath("onboarding", "facebook_accounts.py")
			.read_text(encoding="utf-8")
			.replace("\r\n", "\n")
		)
		self.assertIn("@frappe.whitelist()\ndef list_facebook_connections", text)
		self.assertIn(
			'@frappe.whitelist(methods=["POST"])\ndef reconcile_facebook_connections',
			text,
		)
		# Read-only list must not call mutation helper.
		list_start = text.index("def list_facebook_connections")
		list_end = text.index("@frappe.whitelist(methods=[\"POST\"])\ndef reconcile_facebook_connections")
		list_body = text[list_start:list_end]
		self.assertNotIn("_reconcile_local_from_inventory", list_body)
		self.assertNotIn("_disable_local_channel", list_body)
		self.assertIn("reconcile=1", list_body)  # documents ignored legacy arg
		self.assertIn("_reconcile_local_from_inventory", text[list_end:])


if __name__ == "__main__":
	unittest.main()
