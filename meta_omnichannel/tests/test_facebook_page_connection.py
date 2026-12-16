"""Facebook page discovery/connection tests (mocked Connector — no live calls)."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from meta_omnichannel.facebook_messenger.oauth import (
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	PAGES_CONNECT_PATH,
	PAGES_LIST_PATH,
	FacebookOAuthConnector,
	is_webhook_fully_verified,
	normalize_page_connect_payload,
	normalize_pages_list_payload,
	normalize_webhook_status_for_ui,
	page_has_messaging_task,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorConflictError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorValidationError,
)


class RedisCompatibleCache:
	"""Test double that mirrors Frappe RedisWrapper lock + pickled cache APIs.

	- ``set`` / ``get`` / ``eval`` / ``make_key``: raw Redis semantics for locks
	- ``set_value`` / ``get_value`` / ``delete_value``: pickled cache + request-local
	  cache that stores missing keys as ``None`` (production Frappe behavior)
	"""

	def __init__(self):
		self.redis: dict[Any, Any] = {}
		self.ttls: dict[Any, Any] = {}
		self.pickled: dict[Any, Any] = {}
		self.local: dict[Any, Any] = {}
		self.raise_on_set = False
		self.raise_on_eval = False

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
		return self.redis.get(key)

	def eval(self, script, numkeys, key, *args):
		if self.raise_on_eval:
			raise RuntimeError("redis eval failed")
		token = args[0] if args else None
		# Owner-safe compare-and-delete (same contract as production Lua).
		if "redis.call('del'" in script or 'redis.call("del"' in script:
			if self.redis.get(key) == token:
				self.redis.pop(key, None)
				self.ttls.pop(key, None)
				return 1
			return 0
		raise AssertionError(f"unexpected lua script in test: {script[:80]}")

	def set_value(self, key, value, expires_in_sec=None, user=None):
		# Production set_value with expires_in_sec writes Redis without local update.
		raw = self.make_key(key, user=user)
		self.pickled[raw] = value
		self.ttls[raw] = expires_in_sec
		# Intentionally do NOT update self.local — matches Frappe RedisWrapper
		# when expires_in_sec is set (root cause of the broken lock).

	def get_value(self, key, user=None, shared=False, generator=None):
		raw = self.make_key(key, user=user, shared=shared)
		if raw in self.local:
			return self.local[raw]
		if raw in self.pickled:
			val = self.pickled[raw]
			self.local[raw] = val
			return val
		# Production caches miss as None in frappe.local.cache.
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
	frappe.db.exists = MagicMock(return_value=False)
	frappe.get_all = MagicMock(return_value=[])
	frappe.get_roles = MagicMock(return_value=["System Manager"])
	frappe._redis_cache = RedisCompatibleCache()
	frappe.cache = lambda: frappe._redis_cache

	settings = MagicMock()
	settings.connector_tenant_id = "tenant-1"
	settings.connection_status = "Connected"
	frappe.get_single = MagicMock(return_value=settings)

	utils = types.ModuleType("frappe.utils")
	utils.get_url = MagicMock(
		side_effect=lambda path="": f"https://crm.example.com{path}"
	)
	utils.cint = int
	utils.now_datetime = MagicMock()
	frappe.utils = utils

	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	return frappe


def _auth(**overrides):
	data = {
		"tenant_id": "tenant-1",
		"provider": "facebook",
		"session_id": "sess-pages",
		"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		"status": "authorized",
		"authorization_complete": True,
		"commercial_onboarding_ready": True,
		"page_connection_status": "not_connected",
		"facebook_user_id": "fb-user-99",
		"granted_permissions": ["pages_messaging"],
		"missing_required_permissions": [],
		"missing_onboarding_permissions": [],
		"error_code": None,
		"expires_at": None,
		"completed_at": None,
	}
	data.update(overrides)
	return data


class TestPagePayloadNormalize(unittest.TestCase):
	def test_list_requires_id_name_tasks_and_rejects_tokens(self):
		out = normalize_pages_list_payload(
			{
				"pages": [
					{"id": "111", "name": "Acme", "tasks": ["MESSAGING", "MANAGE"]}
				]
			},
			context="test",
		)
		self.assertEqual(out["pages"][0]["id"], "111")
		self.assertTrue(page_has_messaging_task(out["pages"][0]["tasks"]))
		with self.assertRaises(ConnectorError):
			normalize_pages_list_payload(
				{"pages": [{"id": "1", "name": "X", "tasks": [], "access_token": "EAA"}]},
				context="test",
			)

	def test_connect_requires_identity_fields(self):
		out = normalize_page_connect_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "111",
				"page_name": "Acme",
			},
			context="test",
		)
		self.assertEqual(out["page_id"], "111")
		self.assertTrue(out["credentials_connected"])
		self.assertFalse(out["webhook_verified"])
		self.assertEqual(normalize_webhook_status_for_ui(out), "verification_pending")
		self.assertFalse(is_webhook_fully_verified(out))
		with self.assertRaises(ConnectorError):
			normalize_page_connect_payload(
				{
					"tenant_id": "tenant-1",
					"provider": "instagram",
					"page_id": "111",
					"page_name": "Acme",
				},
				context="test",
			)

	def test_connect_webhook_verified_requires_messages_field(self):
		verified = normalize_page_connect_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "111",
				"page_name": "Acme",
				"credentials_connected": True,
				"webhook_status": "subscribed",
				"webhook_verified": True,
				"subscribed_fields": ["messages"],
				"webhook_error": None,
			},
			context="test",
		)
		self.assertTrue(is_webhook_fully_verified(verified))
		self.assertEqual(normalize_webhook_status_for_ui(verified), "subscribed")

		missing_messages = normalize_page_connect_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "111",
				"page_name": "Acme",
				"credentials_connected": True,
				"webhook_status": "subscribed",
				"webhook_verified": True,
				"subscribed_fields": ["feed"],
				"webhook_error": None,
			},
			context="test",
		)
		self.assertFalse(is_webhook_fully_verified(missing_messages))
		self.assertEqual(
			normalize_webhook_status_for_ui(missing_messages), "verification_pending"
		)

		failed = normalize_page_connect_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "111",
				"page_name": "Acme",
				"credentials_connected": True,
				"webhook_status": "failed",
				"webhook_verified": False,
				"subscribed_fields": [],
				"webhook_error": "subscribe_apps_failed",
			},
			context="test",
		)
		self.assertFalse(is_webhook_fully_verified(failed))
		self.assertEqual(normalize_webhook_status_for_ui(failed), "failed")


class TestFacebookPageConnectorClient(unittest.TestCase):
	def test_list_and_connect_paths_and_bodies(self):
		client = MagicMock()
		list_resp = MagicMock()
		list_resp.status_code = 200
		list_resp.content = b"{}"
		list_resp.json.return_value = {
			"pages": [{"id": "111", "name": "Acme", "tasks": ["MESSAGING"]}]
		}
		connect_resp = MagicMock()
		connect_resp.status_code = 200
		connect_resp.content = b"{}"
		connect_resp.json.return_value = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": "111",
			"page_name": "Acme",
			"credentials_connected": True,
			"webhook_status": "subscribed",
			"webhook_verified": True,
			"subscribed_fields": ["messages"],
			"webhook_error": None,
		}
		client.request.side_effect = [list_resp, connect_resp]
		oauth = FacebookOAuthConnector(client=client)
		listed = oauth.list_pages(facebook_user_id="fb-user-99")
		self.assertEqual(listed["pages"][0]["id"], "111")
		connected = oauth.connect_page(facebook_user_id="fb-user-99", page_id="111")
		self.assertEqual(connected["page_name"], "Acme")
		self.assertEqual(client.request.call_args_list[0].args[0], "POST")
		self.assertEqual(client.request.call_args_list[0].args[1], PAGES_LIST_PATH)
		self.assertEqual(
			client.request.call_args_list[0].kwargs["json_body"],
			{"facebook_user_id": "fb-user-99"},
		)
		self.assertEqual(client.request.call_args_list[1].args[1], PAGES_CONNECT_PATH)
		self.assertEqual(
			client.request.call_args_list[1].kwargs["json_body"],
			{"facebook_user_id": "fb-user-99", "page_id": "111"},
		)

	def test_connect_maps_http_errors(self):
		client = MagicMock()
		resp = MagicMock()
		resp.content = b'{"detail":"Facebook page access denied"}'
		resp.json.return_value = {"detail": "Facebook page access denied"}
		oauth = FacebookOAuthConnector(client=client)

		resp.status_code = 401
		client.request.return_value = resp
		with self.assertRaises(ConnectorAuthError):
			oauth.connect_page(facebook_user_id="u", page_id="1")

		resp.status_code = 403
		with self.assertRaises(ConnectorForbiddenError):
			oauth.connect_page(facebook_user_id="u", page_id="1")

		resp.status_code = 409
		with self.assertRaises(ConnectorConflictError):
			oauth.connect_page(facebook_user_id="u", page_id="1")

		resp.status_code = 422
		resp.json.return_value = {"detail": [{"msg": "field required", "loc": ["body"]}]}
		with self.assertRaises(ConnectorValidationError):
			oauth.connect_page(facebook_user_id="u", page_id="1")


class TestFacebookPageOnboardingService(unittest.TestCase):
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

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.facebook_pages as pages
		import meta_omnichannel.onboarding.service as service

		importlib.reload(permissions)
		importlib.reload(service)
		importlib.reload(pages)
		self.service = service
		self.pages = pages

		self.service._bind_oauth_session(
			session_id="sess-pages",
			user="Administrator",
			tenant_id="tenant-1",
			expires_in=CONNECTOR_OAUTH_SESSION_TTL_SEC,
		)

	def _discover_ready(self, page_id: str = "222", page_name: str = "Only"):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": page_id, "name": page_name, "tasks": ["MESSAGING"]}]
			}
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
		return discovered, oauth_cls

	def _raw_lock_key(self, tenant_id: str, page_id: str):
		logical = self.pages._connect_lock_key(tenant_id, page_id)
		return self.frappe._redis_cache.make_key(logical)

	def test_discover_requires_admin(self):
		self.frappe.session.user = "agent@example.com"
		self.frappe.get_roles.return_value = ["Omnichannel Agent"]
		with self.assertRaises(self.frappe.PermissionError):
			self.pages.discover_facebook_pages(session_id="sess-pages")

	def test_discover_expired_session(self):
		out = self.pages.discover_facebook_pages(session_id="missing")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "session_not_bound")
		self.assertNotIn("facebook_user_id", out)

	def test_discover_rejects_other_user(self):
		self.frappe.session.user = "other@example.com"
		self.frappe.get_roles.return_value = ["System Manager"]
		with self.assertRaises(self.frappe.PermissionError):
			self.pages.discover_facebook_pages(session_id="sess-pages")

	def test_discover_not_ready_without_commercial_flag(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth(
				commercial_onboarding_ready=False
			)
			out = self.pages.discover_facebook_pages(session_id="sess-pages")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "commercial_onboarding_not_ready")
		oauth_cls.return_value.list_pages.assert_not_called()

	def test_discover_empty_and_filters_non_messaging(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [
					{"id": "1", "name": "NoMsg", "tasks": ["MANAGE"]},
					{"id": "2", "name": "Ready", "tasks": ["MESSAGING"]},
				]
			}
			out = self.pages.discover_facebook_pages(session_id="sess-pages")
		self.assertTrue(out["ok"])
		self.assertEqual(out["phase"], "select_or_confirm_page")
		self.assertEqual(len(out["pages"]), 1)
		self.assertEqual(out["pages"][0]["id"], "2")
		self.assertTrue(out["requires_confirmation"])
		self.assertIn("selection_token", out)
		self.assertNotIn("facebook_user_id", out)
		self.assertNotIn("api_key", str(out))
		oauth_cls.return_value.list_pages.assert_called_once_with(
			facebook_user_id="fb-user-99"
		)

	def test_discover_empty_list(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {"pages": []}
			out = self.pages.discover_facebook_pages(session_id="sess-pages")
		self.assertTrue(out["ok"])
		self.assertEqual(out["phase"], "empty_page_list")
		self.assertEqual(out["pages"], [])

	def test_confirm_rejects_arbitrary_page_id(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			out = self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="999999",
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "page_not_eligible")
		oauth_cls.return_value.connect_page.assert_not_called()

	def _connect_ok(self, **overrides):
		data = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": "222",
			"page_name": "Only",
			"credentials_connected": True,
			"webhook_status": "subscribed",
			"webhook_verified": True,
			"subscribed_fields": ["messages"],
			"webhook_error": None,
		}
		data.update(overrides)
		return data

	def test_confirm_success_creates_channel(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			oauth_cls.return_value.connect_page.return_value = self._connect_ok()
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-222"
			) as ensure:
				out = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertTrue(out["ok"])
		self.assertEqual(out["channel"], "CH-222")
		self.assertTrue(out["credentials_connected"])
		self.assertTrue(out["webhook_verified"])
		self.assertEqual(out["webhook_status"], "subscribed")
		self.assertEqual(out["phase"], "facebook_connected_successfully")
		self.assertFalse(out["messaging_ready"])
		self.assertFalse(out["messaging_delivery_tested"])
		ensure.assert_called_once_with("222", "Only", reactivate=True)
		oauth_cls.return_value.connect_page.assert_called_once_with(
			facebook_user_id="fb-user-99", page_id="222"
		)

	def test_confirm_webhook_failed_preserves_channel(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			oauth_cls.return_value.connect_page.return_value = self._connect_ok(
				webhook_status="failed",
				webhook_verified=False,
				subscribed_fields=[],
				webhook_error="subscribe_apps_failed",
			)
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-222"
			):
				out = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertFalse(out["ok"])
		self.assertEqual(out["phase"], "webhook_verification_failed")
		self.assertEqual(out["channel"], "CH-222")
		self.assertTrue(out["credentials_connected"])
		self.assertTrue(out["retryable"])
		self.assertEqual(out["webhook_status"], "failed")

	def test_confirm_missing_webhook_fields_are_pending(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			oauth_cls.return_value.connect_page.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "222",
				"page_name": "Only",
			}
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-222"
			):
				out = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertTrue(out["ok"])
		self.assertEqual(out["phase"], "webhook_verification_pending")
		self.assertFalse(out["webhook_verified"])
		self.assertNotEqual(out["phase"], "facebook_connected_successfully")

	def test_confirm_retries_connect_for_already_linked_channel(self):
		from types import SimpleNamespace

		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-EXIST",
			channel_name="Existing",
			status="Connected",
			is_enabled=1,
			external_account_id="222",
		)
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			oauth_cls.return_value.connect_page.return_value = self._connect_ok(
				page_name="Existing"
			)
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-EXIST"
			) as ensure:
				out = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertTrue(out["ok"])
		self.assertTrue(out["already_linked"])
		self.assertEqual(out["phase"], "facebook_connected_successfully")
		oauth_cls.return_value.connect_page.assert_called_once()
		ensure.assert_called_once_with("222", "Existing", reactivate=True)

	def test_confirm_concurrent_retry_rejected(self):
		discovered, oauth_cls = self._discover_ready()
		token, status = self.pages._acquire_connect_lock("tenant-1", "222")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		self.assertTrue(token)
		with patch.object(self.pages, "FacebookOAuthConnector") as confirm_oauth:
			out = self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="222",
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "connection_in_progress")
		confirm_oauth.return_value.connect_page.assert_not_called()
		# Pre-held lock still owned by the first token.
		self.assertEqual(
			self.frappe._redis_cache.get(self._raw_lock_key("tenant-1", "222")),
			token,
		)

	def test_local_none_cache_does_not_block_atomic_acquire(self):
		"""Regression: Frappe get_value caches None; set_value(expires) skips local.

		Old lock used get/set_value/get and rejected the first attempt. Atomic
		SET NX must succeed even when request-local cache already holds None.
		"""
		logical = self.pages._connect_lock_key("tenant-1", "222")
		cache = self.frappe._redis_cache
		# Prime request-local miss cache the way production get_value does.
		self.assertIsNone(cache.get_value(logical))
		self.assertIsNone(cache.local[cache.make_key(logical)])

		token, status = self.pages._acquire_connect_lock("tenant-1", "222")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		self.assertTrue(token)
		self.assertEqual(cache.get(self._raw_lock_key("tenant-1", "222")), token)
		# Stale local None must not matter for raw Redis ownership.
		self.assertIsNone(cache.local[cache.make_key(logical)])

	def test_first_confirm_acquires_and_releases_lock(self):
		discovered, _ = self._discover_ready()
		raw_key = self._raw_lock_key("tenant-1", "222")
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.connect_page.return_value = self._connect_ok()
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-222"
			):
				out = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertTrue(out["ok"])
		self.assertEqual(out["phase"], "facebook_connected_successfully")
		self.assertNotIn(raw_key, self.frappe._redis_cache.redis)
		oauth_cls.return_value.connect_page.assert_called_once()

	def test_atomic_second_acquire_is_busy(self):
		token1, status1 = self.pages._acquire_connect_lock("tenant-1", "222")
		token2, status2 = self.pages._acquire_connect_lock("tenant-1", "222")
		self.assertEqual(status1, self.pages.LOCK_ACQUIRED)
		self.assertEqual(status2, self.pages.LOCK_BUSY)
		self.assertIsNone(token2)
		self.assertEqual(
			self.frappe._redis_cache.get(self._raw_lock_key("tenant-1", "222")),
			token1,
		)

	def test_release_after_connector_error(self):
		discovered, _ = self._discover_ready()
		raw_key = self._raw_lock_key("tenant-1", "222")
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.connect_page.side_effect = ConnectorError(
				"connect failed"
			)
			out = self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="222",
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "page_connect_failed")
		self.assertNotIn(raw_key, self.frappe._redis_cache.redis)

	def test_release_after_unexpected_exception(self):
		discovered, _ = self._discover_ready()
		raw_key = self._raw_lock_key("tenant-1", "222")
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.connect_page.side_effect = RuntimeError("boom")
			with self.assertRaises(RuntimeError):
				self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertNotIn(raw_key, self.frappe._redis_cache.redis)

	def test_release_after_local_channel_lookup_failure(self):
		discovered, _ = self._discover_ready()
		raw_key = self._raw_lock_key("tenant-1", "222")
		self.frappe.db.get_value.side_effect = RuntimeError("db down")
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			with self.assertRaises(RuntimeError):
				self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		oauth_cls.return_value.connect_page.assert_not_called()
		self.assertNotIn(raw_key, self.frappe._redis_cache.redis)

	def test_owner_safe_release_does_not_delete_foreign_token(self):
		token, status = self.pages._acquire_connect_lock("tenant-1", "222")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		raw_key = self._raw_lock_key("tenant-1", "222")
		# Simulate expiry + new owner before old release runs.
		self.frappe._redis_cache.redis[raw_key] = "foreign-owner-token"
		self.pages._release_connect_lock("tenant-1", "222", token)
		self.assertEqual(
			self.frappe._redis_cache.get(raw_key),
			"foreign-owner-token",
		)

	def test_expired_lock_allows_new_owner(self):
		token, status = self.pages._acquire_connect_lock("tenant-1", "222")
		self.assertEqual(status, self.pages.LOCK_ACQUIRED)
		raw_key = self._raw_lock_key("tenant-1", "222")
		# TTL expiry: key gone from Redis.
		self.frappe._redis_cache.redis.pop(raw_key, None)
		token2, status2 = self.pages._acquire_connect_lock("tenant-1", "222")
		self.assertEqual(status2, self.pages.LOCK_ACQUIRED)
		self.assertNotEqual(token2, token)
		# Old owner release must not delete the new lock.
		self.pages._release_connect_lock("tenant-1", "222", token)
		self.assertEqual(self.frappe._redis_cache.get(raw_key), token2)

	def test_retry_after_failure_succeeds(self):
		discovered, _ = self._discover_ready()
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.connect_page.side_effect = [
				ConnectorError("transient"),
				self._connect_ok(),
			]
			failed = self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="222",
			)
			self.assertEqual(failed["error_code"], "page_connect_failed")
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-222"
			):
				ok = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertTrue(ok["ok"])
		self.assertEqual(ok["channel"], "CH-222")
		self.assertEqual(oauth_cls.return_value.connect_page.call_count, 2)

	def test_redis_unavailable_does_not_report_in_progress(self):
		discovered, _ = self._discover_ready()
		self.frappe._redis_cache.raise_on_set = True
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			out = self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="222",
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "connection_lock_unavailable")
		self.assertNotEqual(out["error_code"], "connection_in_progress")
		oauth_cls.return_value.connect_page.assert_not_called()

	def test_already_linked_confirm_does_not_create_duplicate_channel_name(self):
		from types import SimpleNamespace

		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-EXIST",
			channel_name="Existing",
			status="Connected",
			is_enabled=1,
			external_account_id="222",
		)
		discovered, _ = self._discover_ready()
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.connect_page.return_value = self._connect_ok(
				page_name="Existing"
			)
			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-EXIST"
			) as ensure:
				out = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
		self.assertTrue(out["ok"])
		self.assertTrue(out["already_linked"])
		self.assertEqual(out["channel"], "CH-EXIST")
		ensure.assert_called_once_with("222", "Existing", reactivate=True)
		oauth_cls.return_value.connect_page.assert_called_once()

	def test_lock_ttl_exceeds_connector_http_budget(self):
		self.assertGreater(
			self.pages.CONNECT_LOCK_TTL_SEC,
			self.pages.CONNECTOR_HTTP_BUDGET_SEC,
		)
		self.assertGreaterEqual(self.pages.CONNECT_LOCK_TTL_SEC, 120)

	def test_confirm_identity_mismatch(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			oauth_cls.return_value.connect_page.return_value = {
				"tenant_id": "other-tenant",
				"provider": "facebook",
				"page_id": "222",
				"page_name": "Only",
			}
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			out = self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="222",
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "tenant_mismatch")

	def test_partial_failure_and_retry(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			oauth_cls.return_value.connect_page.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "222",
				"page_name": "Only",
			}
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
			with patch.object(
				self.pages,
				"_ensure_facebook_channel",
				side_effect=RuntimeError("db down"),
			):
				failed = self.pages.confirm_facebook_page(
					selection_token=discovered["selection_token"],
					page_id="222",
				)
			self.assertFalse(failed["ok"])
			self.assertTrue(failed["retryable"])
			self.assertTrue(failed["credentials_connected"])
			self.assertIn("reconcile_token", failed)

			with patch.object(
				self.pages, "_ensure_facebook_channel", return_value="CH-RETRY"
			) as ensure:
				retried = self.pages.retry_facebook_page_channel(
					reconcile_token=failed["reconcile_token"]
				)
			self.assertTrue(retried["ok"])
			self.assertEqual(retried["channel"], "CH-RETRY")
			self.assertFalse(retried["messaging_ready"])
			ensure.assert_called_once()

	def test_selection_not_reusable_by_other_user(self):
		with patch.object(self.pages, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = _auth()
			oauth_cls.return_value.list_pages.return_value = {
				"pages": [{"id": "222", "name": "Only", "tasks": ["MESSAGING"]}]
			}
			discovered = self.pages.discover_facebook_pages(session_id="sess-pages")
		self.frappe.session.user = "other-admin@example.com"
		self.frappe.get_roles.return_value = ["System Manager"]
		with self.assertRaises(self.frappe.PermissionError):
			self.pages.confirm_facebook_page(
				selection_token=discovered["selection_token"],
				page_id="222",
			)


if __name__ == "__main__":
	unittest.main()
