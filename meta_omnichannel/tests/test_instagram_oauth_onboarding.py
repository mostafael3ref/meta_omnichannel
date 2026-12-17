"""Instagram OAuth onboarding service tests (frappe mocked — no live Connector)."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from meta_omnichannel.facebook_messenger.oauth import (
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	FLOW_MODE_LEGACY,
)
from meta_omnichannel.instagram.oauth import ACCOUNT_CONNECTION_NOT_CONNECTED
from meta_omnichannel.meta_connectors.errors import ConnectorError

LIVE_LOGIN = "https://www.facebook.com/v26.0/dialog/oauth?client_id=1&state=abc"


def _install_fake_frappe() -> MagicMock:
	frappe = MagicMock()
	frappe.PermissionError = type("PermissionError", (Exception,), {})
	frappe.ValidationError = type("ValidationError", (Exception,), {})
	frappe.Redirect = type("Redirect", (Exception,), {})

	def throw(msg, exc=None):
		raise (exc or Exception)(msg)

	frappe.throw.side_effect = throw
	frappe.whitelist = lambda *a, **k: (lambda fn: fn)
	frappe._ = lambda x: x
	frappe.session.user = "Administrator"
	frappe.db = MagicMock()
	frappe.get_all = MagicMock(return_value=[])
	frappe.get_roles = MagicMock(return_value=["System Manager"])
	frappe.cache_store = {}
	frappe.cache_ttls = {}

	class _Cache:
		def set_value(self, key, value, expires_in_sec=None):
			frappe.cache_store[key] = value
			frappe.cache_ttls[key] = expires_in_sec

		def get_value(self, key):
			return frappe.cache_store.get(key)

		def delete_value(self, key):
			frappe.cache_store.pop(key, None)
			frappe.cache_ttls.pop(key, None)

	frappe.cache = lambda: _Cache()

	settings = MagicMock()
	settings.connector_tenant_id = "tenant-1"
	settings.connection_status = "Connected"
	frappe.get_single = MagicMock(return_value=settings)

	utils = types.ModuleType("frappe.utils")
	utils.get_url = MagicMock(
		side_effect=lambda path="": f"https://crm.example.com{path}"
	)
	frappe.utils = utils

	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	return frappe


def _prepared(**overrides):
	data = {
		"session_id": "sess-ig-abc",
		"login_url": LIVE_LOGIN,
		"expires_in": CONNECTOR_OAUTH_SESSION_TTL_SEC,
		"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		"tenant_id": "tenant-1",
		"provider": "instagram",
		"configuration_id": "cfg-1",
		"redirect_uri": "https://crm.example.com/omnichannel/instagram/oauth/return",
		"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
		"authorization_complete": False,
		"commercial_onboarding_ready": False,
	}
	data.update(overrides)
	return data


class TestInstagramOAuthOnboarding(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe.cache_store = {}
		self.frappe.cache_ttls = {}
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		settings.connection_status = "Connected"
		self.frappe.get_single.return_value = settings

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.instagram_oauth as oauth_mod

		importlib.reload(permissions)
		importlib.reload(oauth_mod)
		self.oauth = oauth_mod

	def test_begin_prepares_and_binds_session(self):
		prepared = _prepared()
		with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.oauth.begin_instagram_connect()

		self.assertTrue(out["ok"])
		self.assertTrue(out["erpnext_return_ready"])
		self.assertEqual(out["login_url"], LIVE_LOGIN)
		self.assertEqual(out["session_id"], "sess-ig-abc")
		self.assertNotIn("api_key", out)
		owner = self.frappe.cache_store.get(
			self.oauth._session_owner_cache_key("sess-ig-abc")
		)
		self.assertEqual(owner["user"], "Administrator")
		self.assertEqual(owner["tenant_id"], "tenant-1")

	def test_begin_rejects_legacy_flow_without_navigation(self):
		prepared = _prepared(flow_mode=FLOW_MODE_LEGACY)
		with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.oauth.begin_instagram_connect()
		self.assertFalse(out["ok"])
		self.assertFalse(out["erpnext_return_ready"])
		self.assertEqual(out["error_code"], "legacy_flow_mode")
		self.assertNotIn("login_url", out)
		self.assertFalse(
			any(
				k.startswith(self.oauth.SESSION_OWNER_CACHE_PREFIX)
				for k in self.frappe.cache_store
			)
		)

	def test_begin_rejects_invalid_login_url(self):
		prepared = _prepared(login_url="https://evil.example/oauth")
		with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.oauth.begin_instagram_connect()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "invalid_login_url")

	def test_resolve_requires_bound_session(self):
		out = self.oauth.resolve_instagram_oauth_return(
			session_id="unknown", status="authorized"
		)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "session_not_bound")
		self.assertEqual(out["status"], "expired")

	def test_resolve_rejects_cross_user(self):
		self.oauth._bind_oauth_session(
			session_id="sess-ig-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		self.frappe.session.user = "other@example.com"
		with self.assertRaises(self.frappe.PermissionError):
			self.oauth.resolve_instagram_oauth_return(session_id="sess-ig-abc")

	def test_resolve_rejects_cross_tenant(self):
		self.oauth._bind_oauth_session(
			session_id="sess-ig-abc",
			user="Administrator",
			tenant_id="tenant-other",
		)
		with self.assertRaises(self.frappe.ValidationError):
			self.oauth.resolve_instagram_oauth_return(session_id="sess-ig-abc")

	def test_resolve_missing_permissions_gate(self):
		self.oauth._bind_oauth_session(
			session_id="sess-ig-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		auth = {
			"session_id": "sess-ig-abc",
			"status": "authorized",
			"authorization_complete": True,
			"commercial_onboarding_ready": False,
			"missing_required_permissions": ["instagram_basic"],
			"granted_permissions": ["instagram_manage_messages"],
			"has_access_token": True,
			"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			"provider": "instagram",
			"tenant_id": "tenant-1",
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
		}
		with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = auth
			out = self.oauth.resolve_instagram_oauth_return(
				session_id="sess-ig-abc",
				status="authorized",
				reason="ok",
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "missing_required_permissions")
		self.assertTrue(out["authorization_complete"])
		self.assertFalse(out["commercial_onboarding_ready"])
		self.assertTrue(out["query_untrusted"])

	def test_resolve_authorized_ready(self):
		self.oauth._bind_oauth_session(
			session_id="sess-ig-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		auth = {
			"session_id": "sess-ig-abc",
			"status": "authorized",
			"authorization_complete": True,
			"commercial_onboarding_ready": True,
			"missing_required_permissions": [],
			"granted_permissions": [
				"instagram_basic",
				"instagram_manage_messages",
			],
			"has_access_token": True,
			"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			"provider": "instagram",
			"tenant_id": "tenant-1",
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
		}
		with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = auth
			out = self.oauth.resolve_instagram_oauth_return(session_id="sess-ig-abc")
		self.assertTrue(out["ok"])
		self.assertTrue(out["commercial_onboarding_ready"])

	def test_resolve_cancelled_and_expired_statuses(self):
		self.oauth._bind_oauth_session(
			session_id="sess-ig-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		for status in ("cancelled", "expired", "failed", "pending"):
			auth = {
				"session_id": "sess-ig-abc",
				"status": status,
				"authorization_complete": False,
				"commercial_onboarding_ready": False,
				"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
				"provider": "instagram",
				"tenant_id": "tenant-1",
			}
			with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
				oauth_cls.return_value.get_authorization.return_value = auth
				out = self.oauth.resolve_instagram_oauth_return(
					session_id="sess-ig-abc"
				)
			self.assertFalse(out["ok"])
			self.assertEqual(out["status"], status)

	def test_begin_maps_connector_errors(self):
		with patch.object(self.oauth, "InstagramOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.side_effect = ConnectorError("down")
			out = self.oauth.begin_instagram_connect()
		self.assertFalse(out["ok"])
		self.assertIn("down", out["error"])

	def test_return_path_constant(self):
		self.assertEqual(
			self.oauth.OAUTH_RETURN_PATH, "/omnichannel/instagram/oauth/return"
		)
		self.assertNotIn("entishar", self.oauth.OAUTH_RETURN_PATH.lower())


if __name__ == "__main__":
	unittest.main()
