"""WhatsApp commercial Embedded Signup Connector client tests (mocked HTTP)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from meta_omnichannel.meta_connectors.errors import (
	ConnectorError,
	ConnectorValidationError,
)
from meta_omnichannel.whatsapp.commercial_oauth import (
	CANCEL_PATH,
	CONFIRM_PATH,
	CONNECTIONS_PATH,
	PHONES_PATH,
	PREPARE_PATH,
	STATUS_PATH,
	WHATSAPP_SIGNUP_SESSION_TTL_SEC,
	WhatsAppCommercialSignupConnector,
	WhatsAppFeatureOffError,
	WhatsAppSignupConflictError,
	connection_success_criteria_met,
	is_approved_whatsapp_launcher_url,
	normalize_whatsapp_cancel_payload,
	normalize_whatsapp_confirm_payload,
	normalize_whatsapp_connections_payload,
	normalize_whatsapp_phones_payload,
	normalize_whatsapp_prepare_payload,
	normalize_whatsapp_status_payload,
	validate_registration_pin,
)

LIVE_LAUNCHER = (
	"https://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher"
	"?ticket=opaque-ticket-1"
)


def _prepare_ok(**overrides):
	data = {
		"provider": "whatsapp",
		"flow": "commercial_embedded_signup",
		"session_id": "sess-wa-1",
		"tenant_id": "tenant-1",
		"launcher_url": LIVE_LAUNCHER,
		"return_url": "https://crm.example.com/omnichannel/whatsapp/signup/return",
		"expires_in": WHATSAPP_SIGNUP_SESSION_TTL_SEC,
		"ticket_expires_in": 600,
		"app_id": "app-1",
		"configuration_id": "cfg-wa-1",
		"embedded_signup_version": "v4",
		"session_info_version": "3",
		"response_type": "code",
		"status": "launcher_pending",
		"requires_explicit_phone_confirmation": True,
		"multi_phone_confirmations_supported": True,
	}
	data.update(overrides)
	return data


class TestWhatsAppLauncherAllowlist(unittest.TestCase):
	def test_accepts_approved_https_launcher(self):
		self.assertTrue(is_approved_whatsapp_launcher_url(LIVE_LAUNCHER))
		self.assertTrue(
			is_approved_whatsapp_launcher_url(
				"https://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher/?ticket=x"
			)
		)

	def test_rejects_unsafe_urls(self):
		self.assertFalse(
			is_approved_whatsapp_launcher_url(
				"https://evil.example/api/whatsapp/commercial/signup/launcher?ticket=x"
			)
		)
		self.assertFalse(
			is_approved_whatsapp_launcher_url(
				"http://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher?ticket=x"
			)
		)
		self.assertFalse(
			is_approved_whatsapp_launcher_url(
				"https://connect.tarteebagency.com/api/whatsapp/commercial/signup/prepare"
			)
		)
		self.assertFalse(
			is_approved_whatsapp_launcher_url(
				"https://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher"
			)
		)
		self.assertFalse(
			is_approved_whatsapp_launcher_url(
				"https://user:pass@connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher?ticket=x"
			)
		)
		self.assertFalse(is_approved_whatsapp_launcher_url("javascript:alert(1)"))
		self.assertFalse(is_approved_whatsapp_launcher_url(""))
		self.assertFalse(is_approved_whatsapp_launcher_url(None))


class TestWhatsAppPinAndCriteria(unittest.TestCase):
	def test_validate_registration_pin(self):
		self.assertEqual(validate_registration_pin("123456"), "123456")
		with self.assertRaises(ConnectorValidationError):
			validate_registration_pin("12345")
		with self.assertRaises(ConnectorValidationError):
			validate_registration_pin("1234567")
		with self.assertRaises(ConnectorValidationError):
			validate_registration_pin("12a456")

	def test_connection_success_criteria(self):
		self.assertTrue(
			connection_success_criteria_met(
				{
					"authorization_complete": True,
					"phone_registered": True,
					"webhook_verified": True,
					"connection_status": "connected",
				}
			)
		)
		self.assertFalse(
			connection_success_criteria_met(
				{
					"authorization_complete": True,
					"phone_registered": True,
					"webhook_verified": False,
					"connection_status": "connected",
				}
			)
		)
		self.assertFalse(connection_success_criteria_met(None))


class TestNormalizeWhatsAppPayloads(unittest.TestCase):
	def test_prepare_normalizes_and_rejects_secrets(self):
		out = normalize_whatsapp_prepare_payload(_prepare_ok(), context="test")
		self.assertEqual(out["session_id"], "sess-wa-1")
		self.assertEqual(out["expires_in"], WHATSAPP_SIGNUP_SESSION_TTL_SEC)
		self.assertFalse(out["authorization_complete"])
		self.assertTrue(out["requires_explicit_phone_confirmation"])
		with self.assertRaises(ConnectorError):
			normalize_whatsapp_prepare_payload(
				_prepare_ok(registration_pin="123456"), context="test"
			)
		with self.assertRaises(ConnectorError):
			normalize_whatsapp_prepare_payload(
				_prepare_ok(access_token="secret"), context="test"
			)

	def test_status_authorized(self):
		out = normalize_whatsapp_status_payload(
			{
				"session_id": "sess-wa-1",
				"status": "authorized",
				"authorization_complete": True,
				"connection_executable": True,
				"waba_id": "waba-1",
				"provider": "whatsapp",
				"flow": "commercial_embedded_signup",
				"flow_mode": "erpnext_return",
				"tenant_id": "tenant-1",
			},
			context="test",
		)
		self.assertTrue(out["authorization_complete"])
		self.assertTrue(out["connection_executable"])
		self.assertEqual(out["waba_id"], "waba-1")

	def test_status_rejects_unknown(self):
		with self.assertRaises(ConnectorError):
			normalize_whatsapp_status_payload(
				{"session_id": "s", "status": "weird"},
				context="test",
			)

	def test_phones_payload(self):
		out = normalize_whatsapp_phones_payload(
			{
				"session_id": "sess-wa-1",
				"phones": [
					{
						"phone_number_id": "111",
						"display_phone_number": "+15551212",
						"verified_name": "Demo",
					},
					{"id": "222"},
				],
			},
			context="test",
		)
		self.assertEqual(out["count"], 2)
		self.assertEqual(out["phones"][0]["phone_number_id"], "111")
		self.assertEqual(out["phones"][1]["phone_number_id"], "222")

	def test_confirm_forces_messaging_delivery_false(self):
		out = normalize_whatsapp_confirm_payload(
			{
				"phone_number_id": "111",
				"authorization_complete": True,
				"phone_registered": True,
				"webhook_verified": True,
				"connection_status": "connected",
				"messaging_delivery_tested": True,
				"provider": "whatsapp",
			},
			context="test",
		)
		self.assertFalse(out["messaging_delivery_tested"])
		self.assertTrue(connection_success_criteria_met(out))

	def test_connections_and_cancel(self):
		inventory = normalize_whatsapp_connections_payload(
			{
				"tenant_id": "tenant-1",
				"connections": [
					{
						"phone_number_id": "111",
						"waba_id": "waba-1",
						"connection_status": "connected",
						"token_health": "present",
						"webhook_verified": True,
					}
				],
			},
			context="test",
		)
		self.assertEqual(inventory["count"], 1)
		self.assertNotIn("access_token", inventory["connections"][0])
		cancelled = normalize_whatsapp_cancel_payload(
			{"session_id": "sess-wa-1", "status": "cancelled"},
			context="test",
		)
		self.assertEqual(cancelled["error_code"], "signup_cancelled")


class TestWhatsAppCommercialClient(unittest.TestCase):
	def test_prepare_posts_empty_body(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 200
		response.json.return_value = _prepare_ok()
		client.request.return_value = response
		out = WhatsAppCommercialSignupConnector(client=client).prepare()
		client.request.assert_called_once_with("POST", PREPARE_PATH, json_body={})
		self.assertEqual(out["session_id"], "sess-wa-1")

	def test_feature_off_404(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 404
		response.json.return_value = {"detail": "Not Found"}
		client.request.return_value = response
		with self.assertRaises(WhatsAppFeatureOffError):
			WhatsAppCommercialSignupConnector(client=client).prepare()

	def test_status_phones_cancel_confirm_connections_paths(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 200
		response.json.side_effect = [
			{
				"session_id": "sess",
				"status": "authorized",
				"authorization_complete": True,
			},
			{"phones": [{"phone_number_id": "1"}]},
			{"session_id": "sess", "status": "cancelled"},
			{
				"phone_number_id": "1",
				"authorization_complete": True,
				"phone_registered": True,
				"webhook_verified": True,
				"connection_status": "connected",
			},
			{"connections": [{"phone_number_id": "1", "connection_status": "connected"}]},
		]
		client.request.return_value = response
		conn = WhatsAppCommercialSignupConnector(client=client)
		conn.get_status(session_id="sess")
		conn.list_phones(session_id="sess")
		conn.cancel(session_id="sess")
		conn.confirm(session_id="sess", phone_number_id="1", registration_pin="123456")
		conn.list_connections()
		paths = [c.args[1] for c in client.request.call_args_list]
		self.assertEqual(
			paths,
			[STATUS_PATH, PHONES_PATH, CANCEL_PATH, CONFIRM_PATH, CONNECTIONS_PATH],
		)
		confirm_body = client.request.call_args_list[3].kwargs["json_body"]
		# PIN is scrubbed from the local body after the Connector call returns.
		self.assertNotIn("registration_pin", confirm_body)
		self.assertEqual(confirm_body["phone_number_id"], "1")

	def test_confirm_pin_required_conflict(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 409
		response.json.return_value = {
			"detail": {
				"error_code": "phone_registration_required",
				"message": "A six-digit Cloud API registration PIN is required",
				"action": "provide_registration_pin",
				"session_id": "sess",
				"phone_number_id": "1",
				"registration_state": "registration_required",
			}
		}
		client.request.return_value = response
		with self.assertRaises(WhatsAppSignupConflictError) as ctx:
			WhatsAppCommercialSignupConnector(client=client).confirm(
				session_id="sess", phone_number_id="1"
			)
		self.assertEqual(ctx.exception.error_code, "phone_registration_required")
		self.assertEqual(ctx.exception.action, "provide_registration_pin")


if __name__ == "__main__":
	unittest.main()
