"""WhatsApp commercial signup onboarding service tests (frappe mocked)."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

from meta_omnichannel.meta_connectors.errors import ConnectorError, ConnectorForbiddenError
from meta_omnichannel.whatsapp.commercial_oauth import (
	WHATSAPP_SIGNUP_SESSION_TTL_SEC,
	WhatsAppFeatureOffError,
)

LIVE_LAUNCHER = (
	"https://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher"
	"?ticket=opaque-ticket-1"
)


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
		"provider": "whatsapp",
		"flow": "commercial_embedded_signup",
		"session_id": "sess-wa-abc",
		"tenant_id": "tenant-1",
		"launcher_url": LIVE_LAUNCHER,
		"return_url": "https://crm.example.com/omnichannel/whatsapp/signup/return",
		"expires_in": WHATSAPP_SIGNUP_SESSION_TTL_SEC,
		"ticket_expires_in": 600,
		"status": "launcher_pending",
		"requires_explicit_phone_confirmation": True,
		"multi_phone_confirmations_supported": True,
		"authorization_complete": False,
	}
	data.update(overrides)
	return data


class TestWhatsAppOAuthOnboarding(unittest.TestCase):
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
		import meta_omnichannel.onboarding.whatsapp_oauth as oauth_mod

		importlib.reload(permissions)
		importlib.reload(oauth_mod)
		self.oauth = oauth_mod

	def test_begin_prepares_and_binds_session(self):
		prepared = _prepared()
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.prepare.return_value = prepared
			out = self.oauth.begin_whatsapp_connect()

		self.assertTrue(out["ok"])
		self.assertTrue(out["erpnext_return_ready"])
		self.assertEqual(out["launcher_url"], LIVE_LAUNCHER)
		self.assertEqual(out["session_id"], "sess-wa-abc")
		self.assertNotIn("api_key", out)
		self.assertNotIn("registration_pin", out)
		owner = self.frappe.cache_store.get(
			self.oauth._session_owner_cache_key("sess-wa-abc")
		)
		self.assertEqual(owner["user"], "Administrator")
		self.assertEqual(owner["tenant_id"], "tenant-1")

	def test_begin_feature_off(self):
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.prepare.side_effect = WhatsAppFeatureOffError()
			out = self.oauth.begin_whatsapp_connect()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "feature_not_enabled")
		self.assertFalse(out["erpnext_return_ready"])

	def test_begin_tenant_ineligible(self):
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.prepare.side_effect = ConnectorForbiddenError("nope")
			out = self.oauth.begin_whatsapp_connect()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "tenant_ineligible")

	def test_begin_rejects_invalid_launcher_url(self):
		prepared = _prepared(
			launcher_url="https://evil.example/api/whatsapp/commercial/signup/launcher?ticket=x"
		)
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.prepare.return_value = prepared
			out = self.oauth.begin_whatsapp_connect()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "invalid_launcher_url")

	def test_begin_tenant_mismatch(self):
		prepared = _prepared(tenant_id="other-tenant")
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.prepare.return_value = prepared
			out = self.oauth.begin_whatsapp_connect()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "tenant_mismatch")

	def test_resolve_requires_bound_session(self):
		out = self.oauth.resolve_whatsapp_signup_return(
			session_id="unknown", status="authorized"
		)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "session_not_bound")
		self.assertEqual(out["status"], "expired")

	def test_resolve_rejects_cross_user(self):
		self.oauth._bind_signup_session(
			session_id="sess-wa-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		self.frappe.session.user = "other@example.com"
		with self.assertRaises(self.frappe.PermissionError):
			self.oauth.resolve_whatsapp_signup_return(session_id="sess-wa-abc")

	def test_resolve_rejects_cross_tenant(self):
		self.oauth._bind_signup_session(
			session_id="sess-wa-abc",
			user="Administrator",
			tenant_id="tenant-other",
		)
		with self.assertRaises(self.frappe.ValidationError):
			self.oauth.resolve_whatsapp_signup_return(session_id="sess-wa-abc")

	def test_resolve_authorized_ready(self):
		self.oauth._bind_signup_session(
			session_id="sess-wa-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		auth = {
			"session_id": "sess-wa-abc",
			"status": "authorized",
			"authorization_complete": True,
			"connection_executable": True,
			"flow_mode": "erpnext_return",
			"provider": "whatsapp",
			"tenant_id": "tenant-1",
			"waba_id": "waba-1",
			"requires_explicit_phone_confirmation": True,
		}
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = auth
			out = self.oauth.resolve_whatsapp_signup_return(
				session_id="sess-wa-abc",
				status="authorized",
				reason="ok",
			)
		self.assertTrue(out["ok"])
		self.assertTrue(out["authorization_complete"])
		self.assertTrue(out["query_untrusted"])
		self.assertFalse(out["messaging_delivery_tested"])

	def test_resolve_rejects_non_erpnext_flow_mode(self):
		self.oauth._bind_signup_session(
			session_id="sess-wa-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		auth = {
			"session_id": "sess-wa-abc",
			"status": "authorized",
			"authorization_complete": True,
			"flow_mode": "legacy",
			"provider": "whatsapp",
			"tenant_id": "tenant-1",
		}
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = auth
			out = self.oauth.resolve_whatsapp_signup_return(session_id="sess-wa-abc")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "unsupported_flow_mode")

	def test_cancel_clears_binding(self):
		self.oauth._bind_signup_session(
			session_id="sess-wa-abc",
			user="Administrator",
			tenant_id="tenant-1",
		)
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.cancel.return_value = {
				"session_id": "sess-wa-abc",
				"status": "cancelled",
				"error_code": "signup_cancelled",
				"provider": "whatsapp",
			}
			out = self.oauth.cancel_whatsapp_signup(session_id="sess-wa-abc")
		self.assertTrue(out["ok"])
		self.assertIsNone(
			self.frappe.cache_store.get(
				self.oauth._session_owner_cache_key("sess-wa-abc")
			)
		)

	def test_begin_maps_connector_errors(self):
		with patch.object(self.oauth, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.prepare.side_effect = ConnectorError("down")
			out = self.oauth.begin_whatsapp_connect()
		self.assertFalse(out["ok"])
		self.assertIn("down", out["error"])

	def test_return_path_constant(self):
		self.assertEqual(
			self.oauth.OAUTH_RETURN_PATH, "/omnichannel/whatsapp/signup/return"
		)


if __name__ == "__main__":
	unittest.main()
