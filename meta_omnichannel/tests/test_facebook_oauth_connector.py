"""Facebook OAuth Connector client tests (mocked HTTP — no live Connector)."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from meta_omnichannel.facebook_messenger.oauth import (
	AUTHORIZATION_PATH,
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	FLOW_MODE_LEGACY,
	PAGE_CONNECTION_NOT_CONNECTED,
	PREPARE_PATH,
	FacebookOAuthConnector,
	normalize_authorization_payload,
	normalize_prepare_payload,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorRateLimitError,
	ConnectorServerError,
)


def _prepare_ok(**overrides):
	data = {
		"tenant_id": "tenant-1",
		"login_url": "https://www.facebook.com/v26.0/dialog/oauth?z=1",
		"expires_in": CONNECTOR_OAUTH_SESSION_TTL_SEC,
		"session_id": "sess-9",
		"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		"provider": "facebook",
		"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
	}
	data.update(overrides)
	return data


class TestNormalizePayloads(unittest.TestCase):
	def test_prepare_requires_login_url_and_session(self):
		out = normalize_prepare_payload(_prepare_ok(session_id="sess-1"), context="test")
		self.assertEqual(out["session_id"], "sess-1")
		self.assertEqual(out["login_url"], _prepare_ok()["login_url"])
		self.assertEqual(out["expires_in"], CONNECTOR_OAUTH_SESSION_TTL_SEC)
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)
		self.assertFalse(out["authorization_complete"])

	def test_prepare_rejects_authorize_url_without_login_url(self):
		with self.assertRaises(ConnectorError):
			normalize_prepare_payload(
				{
					"session_id": "sess-2",
					"authorize_url": "https://www.facebook.com/v26.0/dialog/oauth?y=1",
					"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
					"expires_in": 600,
					"provider": "facebook",
					"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
				},
				context="test",
			)

	def test_prepare_caps_expires_in_to_connector_ttl(self):
		out = normalize_prepare_payload(_prepare_ok(expires_in=900), context="test")
		self.assertEqual(out["expires_in"], CONNECTOR_OAUTH_SESSION_TTL_SEC)

	def test_prepare_preserves_legacy_flow_mode(self):
		out = normalize_prepare_payload(
			_prepare_ok(flow_mode=FLOW_MODE_LEGACY), context="test"
		)
		self.assertEqual(out["flow_mode"], FLOW_MODE_LEGACY)

	def test_authorization_distinguishes_page_connection(self):
		out = normalize_authorization_payload(
			{
				"session_id": "sess-3",
				"status": "authorized",
				"authorization_complete": True,
				"commercial_onboarding_ready": False,
				"page_connection_status": "not_connected",
				"granted_permissions": ["pages_messaging", "public_profile"],
				"missing_required_permissions": [],
				"missing_onboarding_permissions": ["pages_show_list"],
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			},
			context="test",
		)
		self.assertTrue(out["authorization_complete"])
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)
		self.assertFalse(out["commercial_onboarding_ready"])
		self.assertEqual(out["missing_onboarding_permissions"], ["pages_show_list"])

	def test_authorization_rejects_unknown_status(self):
		with self.assertRaises(ConnectorError):
			normalize_authorization_payload(
				{"session_id": "s", "status": "weird"},
				context="test",
			)


class TestFacebookOAuthConnector(unittest.TestCase):
	def setUp(self):
		self.client = MagicMock()
		self.oauth = FacebookOAuthConnector(client=self.client)

	def _resp(self, status, payload):
		r = MagicMock()
		r.status_code = status
		r.content = b"{}"
		r.json.return_value = payload
		return r

	def test_prepare_posts_empty_body_on_confirmed_path(self):
		self.client.request.return_value = self._resp(200, _prepare_ok())
		out = self.oauth.prepare()
		args = self.client.request.call_args
		self.assertEqual(args.args[0], "POST")
		self.assertEqual(args.args[1], PREPARE_PATH)
		self.assertEqual(args.kwargs["json_body"], {})
		self.assertNotIn("flow_mode", args.kwargs["json_body"])
		self.assertNotIn("return_url", args.kwargs["json_body"])
		self.assertEqual(out["session_id"], "sess-9")
		self.assertEqual(out["login_url"], _prepare_ok()["login_url"])
		self.assertEqual(out["expires_in"], CONNECTOR_OAUTH_SESSION_TTL_SEC)
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)

	def test_get_authorization_uses_session_query(self):
		self.client.request.return_value = self._resp(
			200,
			{
				"session_id": "sess-9",
				"status": "authorized",
				"authorization_complete": True,
				"commercial_onboarding_ready": False,
				"page_connection_status": "not_connected",
				"provider": "facebook",
				"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
				"tenant_id": "tenant-1",
				"granted_permissions": ["pages_messaging"],
				"missing_required_permissions": [],
				"missing_onboarding_permissions": [],
			},
		)
		out = self.oauth.get_authorization(session_id="sess-9")
		args = self.client.request.call_args
		self.assertEqual(args.args[0], "GET")
		self.assertEqual(args.args[1], AUTHORIZATION_PATH)
		self.assertEqual(args.kwargs["params"]["session_id"], "sess-9")
		self.assertTrue(out["authorization_complete"])
		self.assertEqual(out["page_connection_status"], PAGE_CONNECTION_NOT_CONNECTED)

	def test_http_error_mapping(self):
		self.client.request.return_value = self._resp(401, {})
		with self.assertRaises(ConnectorAuthError):
			self.oauth.get_authorization(session_id="x")

		self.client.request.return_value = self._resp(403, {})
		with self.assertRaises(ConnectorForbiddenError):
			self.oauth.get_authorization(session_id="x")

		self.client.request.return_value = self._resp(429, {})
		with self.assertRaises(ConnectorRateLimitError):
			self.oauth.get_authorization(session_id="x")

		self.client.request.return_value = self._resp(503, {})
		with self.assertRaises(ConnectorServerError):
			self.oauth.get_authorization(session_id="x")

	def test_messaging_paths_untouched(self):
		"""OAuth module must not redefine messaging send/list paths."""
		from meta_omnichannel.facebook_messenger import adapter as fb_adapter

		self.assertEqual(fb_adapter.CONVERSATIONS_PATH, "/api/facebook/conversations")
		self.assertEqual(fb_adapter.SEND_PATH, "/api/facebook/messages/send")
		self.assertNotEqual(PREPARE_PATH, fb_adapter.SEND_PATH)


if __name__ == "__main__":
	unittest.main()
