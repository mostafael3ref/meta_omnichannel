"""Desk Facebook OAuth UX helpers and source-contract tests (no live OAuth)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from meta_omnichannel.facebook_messenger.oauth import (
	FLOW_MODE_ERPNEXT_RETURN,
	is_approved_meta_login_url,
)

ROOT = Path(__file__).resolve().parents[1]
DESK_JS = ROOT / "public" / "js" / "omnichannel_desk.js"
SETTINGS_JS = (
	ROOT
	/ "meta_omnichannel"
	/ "doctype"
	/ "omnichannel_settings"
	/ "omnichannel_settings.js"
)
RETURN_HTML = ROOT / "www" / "facebook_oauth_return.html"

# Verified live Connector format (version may bump).
LIVE_LOGIN_URL = "https://www.facebook.com/v26.0/dialog/oauth?client_id=1&state=abc"


def _desk_should_navigate(payload: dict) -> bool:
	"""Python mirror of meta_omnichannel.facebook_oauth.shouldNavigateToLogin."""
	if not isinstance(payload, dict):
		return False
	if payload.get("erpnext_return_ready") is not True:
		return False
	if payload.get("ok") is not True:
		return False
	flow = str(payload.get("flow_mode") or "").strip().lower()
	if flow != FLOW_MODE_ERPNEXT_RETURN:
		return False
	return is_approved_meta_login_url(payload.get("login_url"))


class TestApprovedMetaLoginUrl(unittest.TestCase):
	def test_accepts_confirmed_versioned_dialog_oauth(self):
		self.assertTrue(is_approved_meta_login_url(LIVE_LOGIN_URL))
		self.assertTrue(
			is_approved_meta_login_url(
				"https://www.facebook.com/v27.0/dialog/oauth?client_id=1"
			)
		)
		self.assertTrue(
			is_approved_meta_login_url("https://www.facebook.com/dialog/oauth?x=1")
		)
		self.assertTrue(
			is_approved_meta_login_url("https://facebook.com/v26.0/dialog/oauth")
		)

	def test_rejects_non_dialog_oauth_paths_and_unsafe_urls(self):
		self.assertFalse(
			is_approved_meta_login_url("https://www.facebook.com/login.php?next=1")
		)
		self.assertFalse(is_approved_meta_login_url("https://www.facebook.com/"))
		self.assertFalse(
			is_approved_meta_login_url("https://www.facebook.com/v26.0/dialog/oauth/extra")
		)
		self.assertFalse(
			is_approved_meta_login_url("http://www.facebook.com/v26.0/dialog/oauth")
		)
		self.assertFalse(
			is_approved_meta_login_url("https://evil.example/v26.0/dialog/oauth")
		)
		self.assertFalse(is_approved_meta_login_url("javascript:alert(1)"))
		self.assertFalse(
			is_approved_meta_login_url(
				"https://user:pass@www.facebook.com/v26.0/dialog/oauth"
			)
		)
		self.assertFalse(is_approved_meta_login_url(""))
		self.assertFalse(is_approved_meta_login_url(None))


class TestDeskNavigationDecisions(unittest.TestCase):
	def test_successful_prepare_navigates(self):
		self.assertTrue(
			_desk_should_navigate(
				{
					"ok": True,
					"erpnext_return_ready": True,
					"flow_mode": "erpnext_return",
					"login_url": LIVE_LOGIN_URL,
				}
			)
		)

	def test_requires_exact_erpnext_return_flow_mode(self):
		base = {
			"ok": True,
			"erpnext_return_ready": True,
			"login_url": LIVE_LOGIN_URL,
		}
		self.assertFalse(_desk_should_navigate({**base, "flow_mode": "legacy"}))
		self.assertFalse(_desk_should_navigate({**base, "flow_mode": ""}))
		self.assertFalse(_desk_should_navigate({**base, "flow_mode": "unknown"}))
		self.assertFalse(_desk_should_navigate({**base}))  # missing flow_mode
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": False,
					"erpnext_return_ready": False,
					"flow_mode": "legacy",
					"login_url": LIVE_LOGIN_URL,
				}
			)
		)

	def test_invalid_or_missing_login_url(self):
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": True,
					"erpnext_return_ready": True,
					"flow_mode": "erpnext_return",
					"login_url": "https://phishing.example/oauth",
				}
			)
		)
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": True,
					"erpnext_return_ready": True,
					"flow_mode": "erpnext_return",
				}
			)
		)

	def test_failed_preparation(self):
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": False,
					"erpnext_return_ready": False,
					"error": "Connector unreachable",
				}
			)
		)


class TestDeskSourceContracts(unittest.TestCase):
	def test_desk_js_helpers_exist(self):
		src = DESK_JS.read_text(encoding="utf-8")
		self.assertIn("isApprovedMetaLoginUrl", src)
		self.assertIn("shouldNavigateToLogin", src)
		self.assertIn("interpretPrepareResponse", src)
		self.assertIn("setPrepareInFlight", src)
		self.assertIn('flow !== FLOW_MODE_ERPNEXT_RETURN', src)
		self.assertIn("dialog/oauth", src)
		self.assertIn("www.facebook.com", src)
		self.assertNotIn("X-API-Key", src)
		self.assertNotIn("connector_api_key", src)

	def test_settings_js_uses_backend_and_guards(self):
		src = SETTINGS_JS.read_text(encoding="utf-8")
		self.assertIn("meta_omnichannel.onboarding.service.begin_meta_connect", src)
		self.assertIn("Preparing Facebook authorization", src)
		self.assertIn("isPrepareInFlight", src)
		self.assertIn("interpretPrepareResponse", src)
		self.assertIn("window.location.assign", src)
		self.assertIn("omnichannel_desk.bundle.js", src)
		self.assertIn("ensureFacebookOAuthHelpers", src)
		self.assertIn("frappe.require", src)
		self.assertIn('__("Connect Facebook")', src)
		self.assertIn("runConnectMetaAccount()", src)
		self.assertNotIn('__("Connect Meta Account")', src)
		self.assertNotRegex(src, r"https?://connect\.")
		self.assertNotIn("/api/auth/facebook/prepare", src)
		self.assertNotIn("X-API-Key", src)
		self.assertNotIn("/assets/meta_omnichannel/js/omnichannel_desk.js", src)

	def test_hooks_register_versioned_desk_bundle(self):
		hooks = (ROOT / "hooks.py").read_text(encoding="utf-8")
		self.assertIn('app_include_js = "omnichannel_desk.bundle.js"', hooks)
		self.assertNotIn(
			'app_include_js = "/assets/meta_omnichannel/js/omnichannel_desk.js"',
			hooks,
		)

	def test_return_html_distinguishes_auth_from_page_and_escapes(self):
		src = RETURN_HTML.read_text(encoding="utf-8")
		self.assertIn("Authorization status", src)
		self.assertIn("Facebook Page connection", src)
		self.assertIn("not_connected", src)
		self.assertIn("Missing required permissions", src)
		self.assertIn("Missing onboarding permissions", src)
		self.assertIn("Check status again", src)
		self.assertIn("Omnichannel Settings", src)
		self.assertIn("discover_facebook_pages", src)
		self.assertIn("confirm_facebook_page", src)
		self.assertIn("Webhook verification pending", src)
		self.assertIn("Facebook Connected Successfully", src)
		self.assertIn("Retry Connection", src)
		self.assertIn("Connect Selected Page", src)
		self.assertIn("function t(msg)", src)
		self.assertIn("waitForFrappeCall", src)
		self.assertIn("Preparing page discovery", src)
		# Externally supplied fields are escaped in template.
		self.assertRegex(src, r"r\.message\s*\|\s*e")
		self.assertRegex(src, r"r\.error\s*\|\s*e")
		self.assertNotIn("facebook_user_id", src)
		# Bare Desk __() must not appear in the executable website script.
		script = src.split("<script>", 1)[1].split("</script>", 1)[0]
		self.assertIsNone(re.search(r"(?<![\w.])__\(", script))


if __name__ == "__main__":
	unittest.main()
