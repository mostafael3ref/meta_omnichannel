"""Instagram OAuth Connector client tests (mocked HTTP — no live Connector)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from meta_omnichannel.facebook_messenger.oauth import (
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	FLOW_MODE_LEGACY,
)
from meta_omnichannel.instagram.oauth import (
	ACCOUNTS_CONNECT_PATH,
	ACCOUNTS_CONNECTIONS_PATH,
	ACCOUNTS_LIST_PATH,
	AUTHORIZATION_PATH,
	PREPARE_PATH,
	InstagramOAuthConnector,
	is_approved_instagram_login_url,
	is_instagram_webhook_fully_verified,
	normalize_instagram_authorization_payload,
	normalize_instagram_connect_payload,
	normalize_instagram_connections_payload,
	normalize_instagram_accounts_list_payload,
	normalize_instagram_prepare_payload,
)
from meta_omnichannel.meta_connectors.errors import ConnectorError

LIVE_FB_LOGIN = "https://www.facebook.com/v26.0/dialog/oauth?client_id=1&state=abc"
LIVE_IG_LOGIN = "https://www.instagram.com/oauth/authorize?client_id=1&state=abc"


def _prepare_ok(**overrides):
	data = {
		"tenant_id": "tenant-1",
		"login_url": LIVE_FB_LOGIN,
		"expires_in": CONNECTOR_OAUTH_SESSION_TTL_SEC,
		"session_id": "sess-ig-1",
		"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		"provider": "instagram",
		"configuration_id": "cfg-1",
		"redirect_uri": "https://crm.example.com/omnichannel/instagram/oauth/return",
	}
	data.update(overrides)
	return data


class TestInstagramLoginUrlAllowlist(unittest.TestCase):
	def test_accepts_meta_dialog_and_instagram_authorize(self):
		self.assertTrue(is_approved_instagram_login_url(LIVE_FB_LOGIN))
		self.assertTrue(is_approved_instagram_login_url(LIVE_IG_LOGIN))
		self.assertTrue(
			is_approved_instagram_login_url(
				"https://instagram.com/oauth/authorize?client_id=1"
			)
		)

	def test_rejects_unsafe_urls(self):
		self.assertFalse(
			is_approved_instagram_login_url("https://evil.example/oauth/authorize")
		)
		self.assertFalse(
			is_approved_instagram_login_url("http://www.instagram.com/oauth/authorize")
		)
		self.assertFalse(
			is_approved_instagram_login_url(
				"https://www.instagram.com/accounts/login/?next=1"
			)
		)
		self.assertFalse(is_approved_instagram_login_url("javascript:alert(1)"))
		self.assertFalse(is_approved_instagram_login_url(""))
		self.assertFalse(is_approved_instagram_login_url(None))


class TestNormalizeInstagramPayloads(unittest.TestCase):
	def test_prepare_requires_session_login_and_flow_mode(self):
		out = normalize_instagram_prepare_payload(_prepare_ok(), context="test")
		self.assertEqual(out["session_id"], "sess-ig-1")
		self.assertEqual(out["flow_mode"], FLOW_MODE_ERPNEXT_RETURN)
		self.assertEqual(out["expires_in"], CONNECTOR_OAUTH_SESSION_TTL_SEC)
		self.assertFalse(out["authorization_complete"])
		self.assertFalse(out["commercial_onboarding_ready"])

	def test_prepare_preserves_legacy_flow_mode(self):
		out = normalize_instagram_prepare_payload(
			_prepare_ok(flow_mode=FLOW_MODE_LEGACY), context="test"
		)
		self.assertEqual(out["flow_mode"], FLOW_MODE_LEGACY)

	def test_prepare_rejects_secret_fields(self):
		with self.assertRaises(ConnectorError):
			normalize_instagram_prepare_payload(
				_prepare_ok(access_token="secret"), context="test"
			)

	def test_authorization_statuses_and_permission_fields(self):
		out = normalize_instagram_authorization_payload(
			{
				"session_id": "sess-ig-1",
				"status": "authorized",
				"authorization_complete": True,
				"commercial_onboarding_ready": False,
				"granted_permissions": ["instagram_manage_messages"],
				"missing_required_permissions": ["instagram_basic"],
				"has_access_token": True,
				"token_type_label": "long_lived",
				"token_expires_at": "2027-01-01T00:00:00Z",
				"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
				"provider": "instagram",
				"tenant_id": "tenant-1",
			},
			context="test",
		)
		self.assertTrue(out["authorization_complete"])
		self.assertFalse(out["commercial_onboarding_ready"])
		self.assertEqual(out["missing_required_permissions"], ["instagram_basic"])
		self.assertTrue(out["has_access_token"])

	def test_authorization_rejects_unknown_status(self):
		with self.assertRaises(ConnectorError):
			normalize_instagram_authorization_payload(
				{"session_id": "s", "status": "weird"},
				context="test",
			)

	def test_accounts_list_normalizes_rows(self):
		out = normalize_instagram_accounts_list_payload(
			{
				"tenant_id": "tenant-1",
				"session_id": "sess-ig-1",
				"accounts": [
					{
						"account_id": "17841422909125757",
						"username": "mostafa.el3ref",
						"name": "Mostafa",
					},
					{"id": "missing-username-only"},
				],
			},
			context="test",
		)
		self.assertEqual(len(out["accounts"]), 2)
		self.assertEqual(out["accounts"][0]["account_id"], "17841422909125757")
		self.assertEqual(out["accounts"][0]["username"], "mostafa.el3ref")
		self.assertEqual(out["accounts"][1]["account_id"], "missing-username-only")

	def test_connect_payload_and_webhook_gate(self):
		connected = normalize_instagram_connect_payload(
			{
				"account_id": "17841422909125757",
				"connection_status": "active",
				"webhook_status": "subscribed",
				"token_health": "healthy",
				"messaging_delivery": "not_verified_in_connect",
				"username": "mostafa.el3ref",
				"provider": "instagram",
				"tenant_id": "tenant-1",
			},
			context="test",
		)
		self.assertTrue(connected["credentials_connected"])
		self.assertTrue(is_instagram_webhook_fully_verified(connected))
		self.assertEqual(
			connected["messaging_delivery"], "not_verified_in_connect"
		)

		pending = normalize_instagram_connect_payload(
			{
				"account_id": "17841422909125757",
				"connection_status": "active",
				"webhook_status": "failed",
				"webhook_verified": True,
				"token_health": "healthy",
				"provider": "instagram",
			},
			context="test",
		)
		self.assertFalse(is_instagram_webhook_fully_verified(pending))

	def test_connections_inventory_strips_tokens(self):
		out = normalize_instagram_connections_payload(
			{
				"tenant_id": "tenant-1",
				"connections": [
					{
						"account_id": "17841422909125757",
						"username": "mostafa.el3ref",
						"connection_status": "active",
						"token_health": "healthy",
						"webhook_status": "subscribed",
					}
				],
			},
			context="test",
		)
		self.assertEqual(out["connections"][0]["account_id"], "17841422909125757")
		self.assertNotIn("access_token", out["connections"][0])


class TestInstagramOAuthConnectorClient(unittest.TestCase):
	def test_prepare_posts_empty_body(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 200
		response.json.return_value = _prepare_ok()
		client.request.return_value = response
		out = InstagramOAuthConnector(client=client).prepare()
		client.request.assert_called_once_with("POST", PREPARE_PATH, json_body={})
		self.assertEqual(out["session_id"], "sess-ig-1")

	def test_authorization_get_with_session(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 200
		response.json.return_value = {
			"session_id": "sess-ig-1",
			"status": "pending",
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			"provider": "instagram",
		}
		client.request.return_value = response
		out = InstagramOAuthConnector(client=client).get_authorization(
			session_id="sess-ig-1"
		)
		client.request.assert_called_once_with(
			"GET", AUTHORIZATION_PATH, params={"session_id": "sess-ig-1"}
		)
		self.assertEqual(out["status"], "pending")

	def test_list_connect_and_connections_paths(self):
		client = MagicMock()
		response = MagicMock()
		response.status_code = 200
		response.json.side_effect = [
			{"accounts": [{"account_id": "1"}]},
			{
				"account_id": "1",
				"connection_status": "active",
				"webhook_status": "subscribed",
				"token_health": "healthy",
				"provider": "instagram",
			},
			{"connections": [{"account_id": "1", "connection_status": "active"}]},
		]
		client.request.return_value = response
		conn = InstagramOAuthConnector(client=client)
		conn.list_accounts(session_id="sess")
		conn.connect_account(session_id="sess", account_id="1")
		conn.list_connections()
		self.assertEqual(client.request.call_args_list[0].args[0], "POST")
		self.assertEqual(client.request.call_args_list[0].args[1], ACCOUNTS_LIST_PATH)
		self.assertEqual(client.request.call_args_list[1].args[1], ACCOUNTS_CONNECT_PATH)
		self.assertEqual(
			client.request.call_args_list[2].args[1], ACCOUNTS_CONNECTIONS_PATH
		)


if __name__ == "__main__":
	unittest.main()
