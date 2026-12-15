"""Facebook OAuth onboarding service tests (frappe mocked — no live Connector)."""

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
	PAGE_CONNECTION_NOT_CONNECTED,
)
from meta_omnichannel.meta_connectors.errors import ConnectorError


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

	def cache_fn():
		return _Cache()

	frappe.cache = cache_fn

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
		"session_id": "sess-abc",
		"login_url": "https://www.facebook.com/v26.0/dialog/oauth?x=1",
		"expires_in": CONNECTOR_OAUTH_SESSION_TTL_SEC,
		"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		"tenant_id": "tenant-1",
		"provider": "facebook",
		"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
		"authorization_complete": False,
		"commercial_onboarding_ready": False,
	}
	data.update(overrides)
	return data


class TestFacebookOAuthOnboarding(unittest.TestCase):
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
		import meta_omnichannel.onboarding.service as service

		importlib.reload(permissions)
		importlib.reload(service)
		self.service = service

	def test_begin_meta_connect_prepares_and_binds_session(self):
		prepared = _prepared()
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.service.begin_meta_connect()

		self.assertTrue(out["ok"])
		self.assertTrue(out["erpnext_return_ready"])
		self.assertEqual(out["login_url"], prepared["login_url"])
		# Compatibility alias maps from Connector login_url.
		self.assertEqual(out["authorize_url"], prepared["login_url"])
		self.assertEqual(out["session_id"], "sess-abc")
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)
		self.assertFalse(out["authorization_complete"])
		self.assertNotIn("api_key", out)
		owner = self.frappe.cache_store.get(
			self.service._session_owner_cache_key("sess-abc")
		)
		self.assertEqual(owner["user"], "Administrator")
		self.assertEqual(owner["tenant_id"], "tenant-1")
		ttl = self.frappe.cache_ttls[
			self.service._session_owner_cache_key("sess-abc")
		]
		self.assertEqual(ttl, CONNECTOR_OAUTH_SESSION_TTL_SEC)
		oauth_cls.return_value.prepare.assert_called_once_with()

	def test_begin_rejects_legacy_flow_mode_as_not_ready(self):
		prepared = _prepared(flow_mode=FLOW_MODE_LEGACY)
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.service.begin_meta_connect()
		self.assertFalse(out["ok"])
		self.assertFalse(out["erpnext_return_ready"])
		self.assertEqual(out["error_code"], "legacy_flow_mode")
		self.assertEqual(out["flow_mode"], FLOW_MODE_LEGACY)
		# Do not hand Desk a navigable login_url in legacy mode.
		self.assertNotIn("login_url", out)
		# Must not bind ERPNext return correlation for legacy mode.
		self.assertFalse(
			any(
				k.startswith(self.service.SESSION_OWNER_CACHE_PREFIX)
				for k in self.frappe.cache_store
			)
		)

	def test_begin_rejects_unapproved_login_url(self):
		prepared = _prepared(login_url="https://evil.example/phishing")
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.service.begin_meta_connect()
		self.assertFalse(out["ok"])
		self.assertFalse(out["erpnext_return_ready"])
		self.assertEqual(out["error_code"], "invalid_login_url")
		self.assertNotIn("login_url", out)

	def test_begin_caps_correlation_ttl_to_connector_session(self):
		prepared = _prepared(expires_in=900)
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.service.begin_meta_connect()
		self.assertTrue(out["ok"])
		ttl = self.frappe.cache_ttls[
			self.service._session_owner_cache_key("sess-abc")
		]
		self.assertEqual(ttl, CONNECTOR_OAUTH_SESSION_TTL_SEC)
		self.assertEqual(out["expires_in"], CONNECTOR_OAUTH_SESSION_TTL_SEC)

	def test_begin_rejects_non_admin(self):
		self.frappe.session.user = "agent@example.com"
		self.frappe.get_roles.return_value = ["Omnichannel Agent"]
		with self.assertRaises(self.frappe.PermissionError):
			self.service.begin_meta_connect()

	def test_begin_tenant_mismatch_from_connector(self):
		prepared = _prepared(tenant_id="other-tenant")
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.prepare.return_value = prepared
			out = self.service.begin_meta_connect()
		self.assertFalse(out["ok"])
		self.assertFalse(out["erpnext_return_ready"])
		self.assertIn("tenant", out["error"].lower())

	def test_resolve_authorized_does_not_connect_page(self):
		self.service._bind_oauth_session(
			session_id="sess-ok",
			user="Administrator",
			tenant_id="tenant-1",
			expires_in=CONNECTOR_OAUTH_SESSION_TTL_SEC,
		)
		auth = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"session_id": "sess-ok",
			"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			"status": "authorized",
			"authorization_complete": True,
			"commercial_onboarding_ready": False,
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
			"facebook_user_id": "fb-user-1",
			"granted_permissions": ["pages_messaging", "public_profile"],
			"missing_required_permissions": [],
			"missing_onboarding_permissions": ["pages_show_list"],
			"error_code": None,
			"expires_at": None,
			"completed_at": "2026-04-12T12:00:00Z",
		}
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = dict(auth)
			out = self.service.resolve_facebook_oauth_return(
				session_id="sess-ok",
				status="authorized",  # untrusted hint
				page_connection_status="connected",  # malicious hint ignored
			)

		self.assertTrue(out["ok"])
		self.assertTrue(out["erpnext_return_ready"])
		self.assertEqual(out["status"], "authorized")
		self.assertTrue(out["authorization_complete"])
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)
		self.assertFalse(out["commercial_onboarding_ready"])
		self.assertEqual(out["missing_onboarding_permissions"], ["pages_show_list"])
		self.assertNotIn("facebook_user_id", out)
		self.assertNotIn("api_key", str(out))

	def test_resolve_forces_not_connected_even_if_connector_says_otherwise(self):
		self.service._bind_oauth_session(
			session_id="sess-page",
			user="Administrator",
			tenant_id="tenant-1",
		)
		auth = {
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"session_id": "sess-page",
			"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			"status": "authorized",
			"authorization_complete": True,
			"commercial_onboarding_ready": True,
			"page_connection_status": "connected",
			"facebook_user_id": None,
			"granted_permissions": [],
			"missing_required_permissions": [],
			"missing_onboarding_permissions": [],
			"error_code": None,
			"expires_at": None,
			"completed_at": None,
		}
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.return_value = dict(auth)
			out = self.service.resolve_facebook_oauth_return(session_id="sess-page")
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)

	def test_resolve_cancelled_expired_failed(self):
		for status in ("cancelled", "expired", "failed"):
			sid = f"sess-{status}"
			self.service._bind_oauth_session(
				session_id=sid, user="Administrator", tenant_id="tenant-1"
			)
			auth = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"session_id": sid,
				"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
				"status": status,
				"authorization_complete": False,
				"commercial_onboarding_ready": False,
				"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
				"facebook_user_id": None,
				"granted_permissions": [],
				"missing_required_permissions": [],
				"missing_onboarding_permissions": [],
				"error_code": status,
				"expires_at": None,
				"completed_at": None,
			}
			with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
				oauth_cls.return_value.get_authorization.return_value = dict(auth)
				out = self.service.resolve_facebook_oauth_return(session_id=sid)
			self.assertFalse(out["ok"])
			self.assertEqual(out["status"], status)

	def test_resolve_unknown_session(self):
		out = self.service.resolve_facebook_oauth_return(session_id="missing")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "session_not_bound")

	def test_missing_correlation_does_not_call_connector(self):
		"""Expired/missing local ownership fails closed; does not extend OAuth validity."""
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			out = self.service.resolve_facebook_oauth_return(session_id="sess-stale")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "session_not_bound")
		oauth_cls.return_value.get_authorization.assert_not_called()

	def test_correlation_ttl_never_exceeds_connector_session(self):
		ttl = self.service._correlation_ttl_sec(900)
		self.assertEqual(ttl, CONNECTOR_OAUTH_SESSION_TTL_SEC)
		ttl_short = self.service._correlation_ttl_sec(120)
		self.assertEqual(ttl_short, 120)

	def test_resolve_wrong_user(self):
		self.service._bind_oauth_session(
			session_id="sess-other",
			user="admin@example.com",
			tenant_id="tenant-1",
		)
		self.frappe.session.user = "Administrator"
		with self.assertRaises(self.frappe.PermissionError):
			self.service.resolve_facebook_oauth_return(session_id="sess-other")

	def test_resolve_connector_error(self):
		self.service._bind_oauth_session(
			session_id="sess-err",
			user="Administrator",
			tenant_id="tenant-1",
		)
		with patch.object(self.service, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_authorization.side_effect = ConnectorError(
				"session not found (HTTP 404)"
			)
			out = self.service.resolve_facebook_oauth_return(session_id="sess-err")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "connector_error")

	def test_get_onboarding_status_marks_oauth_available(self):
		out = self.service.get_onboarding_status()
		self.assertTrue(out["oauth"]["available"])
		self.assertTrue(out["oauth"]["flow_mode_controlled_by_connector"])
		self.assertEqual(
			out["oauth"]["expected_erpnext_return_flow_mode"],
			FLOW_MODE_ERPNEXT_RETURN,
		)
		self.assertEqual(
			out["oauth"]["connector_session_ttl_sec"],
			CONNECTOR_OAUTH_SESSION_TTL_SEC,
		)
		self.assertEqual(out["oauth"]["prepare_path"], "/api/auth/facebook/prepare")
		self.assertEqual(
			out["oauth"]["authorization_path"],
			"/api/auth/facebook/authorization",
		)
		self.assertEqual(out["oauth"]["return_path"], "/omnichannel/facebook/oauth/return")
		self.assertEqual(
			out["oauth"]["page_endpoints"],
			["/api/facebook/pages/list", "/api/facebook/pages/connect"],
		)
		self.assertIn("webhook_verified", out["oauth"]["webhook_note"])


class TestFacebookOAuthReturnPage(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe.cache_store = {}
		self.frappe.cache_ttls = {}
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		self.frappe.form_dict = {"session_id": "sess-page", "status": "authorized"}
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		settings.connection_status = "Connected"
		self.frappe.get_single.return_value = settings

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.service as service
		import meta_omnichannel.www.facebook_oauth_return as page

		importlib.reload(permissions)
		importlib.reload(service)
		importlib.reload(page)
		self.service = service
		self.page = page

	def test_return_page_uses_authoritative_status(self):
		self.service._bind_oauth_session(
			session_id="sess-page",
			user="Administrator",
			tenant_id="tenant-1",
		)
		with patch.object(
			self.page,
			"resolve_facebook_oauth_return",
			wraps=None,
		) as resolve_mock:
			resolve_mock.return_value = {
				"ok": True,
				"status": "authorized",
				"authorization_complete": True,
				"commercial_onboarding_ready": False,
				"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
				"message": "ok",
				"session_id": "sess-page",
				"granted_permissions": ["pages_messaging"],
			}
			ctx = MagicMock()
			self.page.get_context(ctx)

		self.assertEqual(ctx.result["status"], "authorized")
		self.assertEqual(
			ctx.result["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED
		)
		self.assertTrue(str(ctx.refresh_url).startswith("/omnichannel/facebook/oauth/return"))
		self.assertNotIn("api_key", str(ctx.result))

	def test_guest_redirects_to_login(self):
		self.frappe.session.user = "Guest"
		self.frappe.local = MagicMock()
		self.frappe.local.flags = MagicMock()
		with self.assertRaises(self.frappe.Redirect):
			self.page.get_context({})
		location = self.frappe.local.flags.redirect_location
		self.assertIn("/login?redirect-to=", location)
		self.assertIn("session_id", location)


if __name__ == "__main__":
	unittest.main()
