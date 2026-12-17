"""WhatsApp phone discovery/confirm/inventory tests (mocked — no live Connector)."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from meta_omnichannel.meta_connectors.errors import (
	ConnectorForbiddenError,
	ConnectorServerError,
)
from meta_omnichannel.whatsapp.commercial_oauth import WhatsAppSignupConflictError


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
	sys.modules.pop("meta_omnichannel.onboarding.whatsapp_accounts", None)
	sys.modules.pop("meta_omnichannel.onboarding.whatsapp_oauth", None)
	sys.modules.pop("meta_omnichannel.whatsapp.channel", None)
	return frappe


PHONE_ID = "10987654321"


def _auth_ready(**overrides):
	data = {
		"session_id": "sess-wa",
		"status": "authorized",
		"authorization_complete": True,
		"connection_executable": True,
		"flow_mode": "erpnext_return",
		"provider": "whatsapp",
		"tenant_id": "tenant-1",
		"waba_id": "waba-1",
	}
	data.update(overrides)
	return data


def _connected(**overrides):
	data = {
		"provider": "whatsapp",
		"session_id": "sess-wa",
		"phone_number_id": PHONE_ID,
		"waba_id": "waba-1",
		"display_phone_number": "+15551212",
		"verified_name": "Demo Biz",
		"authorization_complete": True,
		"phone_registered": True,
		"webhook_verified": True,
		"connection_status": "connected",
		"messaging_delivery_tested": False,
		"duplicate": False,
		"registration_status": "already_registered",
		"webhook_status": "subscribed",
		"tenant_id": "tenant-1",
	}
	data.update(overrides)
	return data


class TestWhatsAppAccountsOnboarding(unittest.TestCase):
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
		import meta_omnichannel.onboarding.whatsapp_oauth as oauth_mod
		import meta_omnichannel.onboarding.whatsapp_accounts as accounts_mod

		importlib.reload(permissions)
		importlib.reload(oauth_mod)
		importlib.reload(accounts_mod)
		self.oauth = oauth_mod
		self.accounts = accounts_mod
		self.oauth._bind_signup_session(
			session_id="sess-wa",
			user="Administrator",
			tenant_id="tenant-1",
		)

	def test_discover_requires_ready_session(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready(
				authorization_complete=False, status="authorizing"
			)
			out = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "authorization_incomplete")

	def test_discover_stores_selection_and_requires_confirmation(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"session_id": "sess-wa",
				"waba_id": "waba-1",
				"phones": [
					{
						"phone_number_id": PHONE_ID,
						"display_phone_number": "+15551212",
						"verified_name": "Demo Biz",
					}
				],
			}
			out = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
		self.assertTrue(out["ok"])
		self.assertTrue(out["require_explicit_confirmation"])
		self.assertEqual(out["count"], 1)
		self.assertTrue(out["selection_token"])
		self.assertFalse(out["messaging_delivery_tested"])

	def test_confirm_rejects_unauthorized_phone(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
		out = self.accounts.confirm_whatsapp_phone(
			selection_token=discovered["selection_token"],
			phone_number_id="999999",
		)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "unauthorized_phone")

	def test_confirm_success_creates_channel(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [
					{
						"phone_number_id": PHONE_ID,
						"display_phone_number": "+15551212",
					}
				],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.return_value = _connected()
			with patch.object(
				self.accounts, "_ensure_whatsapp_channel", return_value="CH-WA-1"
			) as ensure:
				out = self.accounts.confirm_whatsapp_phone(
					selection_token=discovered["selection_token"],
					phone_number_id=PHONE_ID,
				)
		self.assertTrue(out["ok"])
		self.assertEqual(out["channel"], "CH-WA-1")
		self.assertFalse(out["messaging_delivery_tested"])
		self.assertFalse(out["messaging_available"])
		ensure.assert_called_once()
		self.assertTrue(ensure.call_args.kwargs.get("reactivate"))
		self.frappe.db.commit.assert_called()

	def test_confirm_pin_required(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.side_effect = WhatsAppSignupConflictError(
				"pin",
				error_code="phone_registration_required",
				action="provide_registration_pin",
				detail={"registration_state": "registration_required"},
			)
			out = self.accounts.confirm_whatsapp_phone(
				selection_token=discovered["selection_token"],
				phone_number_id=PHONE_ID,
			)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "phone_registration_required")
		self.assertEqual(out["phase"], "provide_registration_pin")
		self.assertEqual(out["action"], "provide_registration_pin")

	def test_confirm_criteria_not_met_no_channel(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.return_value = _connected(webhook_verified=False)
			with patch.object(self.accounts, "_ensure_whatsapp_channel") as ensure:
				out = self.accounts.confirm_whatsapp_phone(
					selection_token=discovered["selection_token"],
					phone_number_id=PHONE_ID,
				)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "connection_criteria_not_met")
		self.assertTrue(out.get("reconcile_token"))
		ensure.assert_not_called()

	def test_confirm_ownership_conflict(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.side_effect = WhatsAppSignupConflictError(
				"owned",
				error_code="phone_ownership_conflict",
			)
			out = self.accounts.confirm_whatsapp_phone(
				selection_token=discovered["selection_token"],
				phone_number_id=PHONE_ID,
			)
		self.assertEqual(out["error_code"], "ownership_conflict")

	def test_confirm_forbidden_not_ready(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.side_effect = ConnectorForbiddenError("not ready")
			out = self.accounts.confirm_whatsapp_phone(
				selection_token=discovered["selection_token"],
				phone_number_id=PHONE_ID,
			)
		self.assertEqual(out["error_code"], "unauthorized_or_not_ready")

	def test_confirm_server_error_retryable(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.side_effect = ConnectorServerError("503")
			out = self.accounts.confirm_whatsapp_phone(
				selection_token=discovered["selection_token"],
				phone_number_id=PHONE_ID,
			)
		self.assertTrue(out.get("retryable"))
		self.assertEqual(out["error_code"], "webhook_or_connector_unavailable")

	def test_channel_create_failure_stores_reconcile_retry(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			cls.return_value.confirm.return_value = _connected()
			with patch.object(
				self.accounts,
				"_ensure_whatsapp_channel",
				side_effect=RuntimeError("db down"),
			):
				out = self.accounts.confirm_whatsapp_phone(
					selection_token=discovered["selection_token"],
					phone_number_id=PHONE_ID,
				)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "channel_create_failed")
		token = out["reconcile_token"]
		with patch.object(
			self.accounts, "_ensure_whatsapp_channel", return_value="CH-RETRY"
		):
			retried = self.accounts.retry_whatsapp_phone_channel(reconcile_token=token)
		self.assertTrue(retried["ok"])
		self.assertEqual(retried["channel"], "CH-RETRY")
		self.assertTrue(retried.get("reconciled"))

	def test_duplicate_connect_lock_busy(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.get_status.return_value = _auth_ready()
			cls.return_value.list_phones.return_value = {
				"tenant_id": "tenant-1",
				"phones": [{"phone_number_id": PHONE_ID}],
			}
			discovered = self.accounts.discover_whatsapp_phones(session_id="sess-wa")
			token = discovered["selection_token"]

			# Hold lock as if another confirm is in progress.
			lock_token, status = self.accounts._acquire_connect_lock(
				"tenant-1", PHONE_ID
			)
			self.assertEqual(status, "acquired")
			self.assertTrue(lock_token)

			out = self.accounts.confirm_whatsapp_phone(
				selection_token=token,
				phone_number_id=PHONE_ID,
			)
		self.assertEqual(out["error_code"], "connection_in_progress")
		self.assertEqual(out["phase"], "connection_in_progress")

	def test_list_connections_read_only(self):
		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.list_connections.return_value = {
				"tenant_id": "tenant-1",
				"provider": "whatsapp",
				"connections": [
					{
						"phone_number_id": PHONE_ID,
						"waba_id": "waba-1",
						"display_phone_number": "+15551212",
						"connection_status": "connected",
						"token_health": "present",
						"webhook_verified": True,
						"webhook_status": "subscribed",
					}
				],
				"count": 1,
			}
			out = self.accounts.list_whatsapp_connections()
		self.assertTrue(out["ok"])
		self.assertTrue(out["read_only"])
		self.assertFalse(out["manage_actions_enabled"])
		self.assertFalse(out["messaging_available"])
		self.assertEqual(out["count"], 1)
		self.assertFalse(out["connections"][0]["can_disconnect"])

	def test_list_connections_feature_off(self):
		from meta_omnichannel.whatsapp.commercial_oauth import WhatsAppFeatureOffError

		with patch.object(self.accounts, "WhatsAppCommercialSignupConnector") as cls:
			cls.return_value.list_connections.side_effect = WhatsAppFeatureOffError()
			out = self.accounts.list_whatsapp_connections()
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "feature_not_enabled")
		self.assertEqual(out["connections"], [])


if __name__ == "__main__":
	unittest.main()
