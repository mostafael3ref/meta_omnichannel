"""Instagram Desk OAuth UX helpers and source-contract tests (no live OAuth)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from meta_omnichannel.facebook_messenger.oauth import FLOW_MODE_ERPNEXT_RETURN
from meta_omnichannel.instagram.oauth import is_approved_instagram_login_url

ROOT = Path(__file__).resolve().parents[1]
DESK_JS = ROOT / "public" / "js" / "omnichannel_desk.js"
SETTINGS_JS = (
	ROOT
	/ "meta_omnichannel"
	/ "doctype"
	/ "omnichannel_settings"
	/ "omnichannel_settings.js"
)
RETURN_HTML = ROOT / "www" / "instagram_oauth_return.html"
HOOKS = ROOT / "hooks.py"

LIVE_FB_LOGIN = "https://www.facebook.com/v26.0/dialog/oauth?client_id=1&state=abc"
LIVE_IG_LOGIN = "https://www.instagram.com/oauth/authorize?client_id=1&state=abc"


def _desk_should_navigate(payload: dict) -> bool:
	if not isinstance(payload, dict):
		return False
	if payload.get("erpnext_return_ready") is not True:
		return False
	if payload.get("ok") is not True:
		return False
	flow = str(payload.get("flow_mode") or "").strip().lower()
	if flow != FLOW_MODE_ERPNEXT_RETURN:
		return False
	return is_approved_instagram_login_url(payload.get("login_url"))


class TestInstagramDeskNavigation(unittest.TestCase):
	def test_successful_prepare_navigates_for_meta_or_instagram_hosts(self):
		base = {
			"ok": True,
			"erpnext_return_ready": True,
			"flow_mode": "erpnext_return",
		}
		self.assertTrue(_desk_should_navigate({**base, "login_url": LIVE_FB_LOGIN}))
		self.assertTrue(_desk_should_navigate({**base, "login_url": LIVE_IG_LOGIN}))

	def test_legacy_and_invalid_blocked(self):
		base = {
			"ok": True,
			"erpnext_return_ready": True,
			"login_url": LIVE_FB_LOGIN,
		}
		self.assertFalse(_desk_should_navigate({**base, "flow_mode": "legacy"}))
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": True,
					"erpnext_return_ready": True,
					"flow_mode": "erpnext_return",
					"login_url": "https://evil.example/oauth/authorize",
				}
			)
		)


class TestInstagramSourceContracts(unittest.TestCase):
	def test_hooks_register_instagram_return_before_catch_all(self):
		src = HOOKS.read_text(encoding="utf-8")
		ig_idx = src.index("/omnichannel/instagram/oauth/return")
		catch_idx = src.index('/omnichannel/<path:app_path>')
		self.assertLess(ig_idx, catch_idx)
		self.assertIn('"to_route": "instagram_oauth_return"', src)

	def test_desk_js_instagram_helpers(self):
		src = DESK_JS.read_text(encoding="utf-8")
		self.assertIn("meta_omnichannel.instagram_oauth", src)
		self.assertIn("isApprovedInstagramLoginUrl", src)
		self.assertIn("interpretPrepareResponse", src)
		self.assertIn("ENABLE_INSTAGRAM_OAUTH_ERPNEXT_RETURN", src)
		self.assertIn("www.instagram.com", src)
		self.assertNotIn("X-API-Key", src)

	def test_settings_js_wires_instagram_connect_and_inventory(self):
		src = SETTINGS_JS.read_text(encoding="utf-8")
		self.assertIn("runConnectInstagramAccount", src)
		self.assertIn(
			"meta_omnichannel.onboarding.instagram_oauth.begin_instagram_connect",
			src,
		)
		self.assertIn(
			"meta_omnichannel.onboarding.instagram_accounts.list_instagram_connections",
			src,
		)
		self.assertIn("buildInstagramConnectionCard", src)
		self.assertIn("showInstagramConnectionDetails", src)
		self.assertNotIn("/api/auth/instagram/prepare", src)
		self.assertNotRegex(src, r"https?://connect\.")
		self.assertNotIn("17841422909125757", src)
		self.assertNotIn("entishar", src.lower())

	def test_return_html_contracts(self):
		src = RETURN_HTML.read_text(encoding="utf-8")
		self.assertIn("discover_instagram_accounts", src)
		self.assertIn("confirm_instagram_account", src)
		self.assertIn("retry_instagram_account_channel", src)
		self.assertIn("Missing required permissions", src)
		self.assertIn("Connect selected Instagram account", src)
		self.assertIn("Back to Omnichannel Settings", src)
		self.assertRegex(src, r"r\.message\s*\|\s*e")
		self.assertRegex(src, r"r\.error\s*\|\s*e")
		self.assertIn("has_access_token", src)
		self.assertNotIn("access_token:", src)
		self.assertNotIn("X-API-Key", src)
		self.assertNotIn("17841422909125757", src)
		script = src.split("<script>", 1)[1].split("</script>", 1)[0]
		self.assertIn("function t(msg)", script)
		self.assertIn("waitForFrappeCall", script)
		self.assertNotIn("connector_api_key", script)
		self.assertIsNone(re.search(r"(?<![\w.])__\(", script))
		self.assertIsNotNone(re.search(r"discover_instagram_accounts", script))


if __name__ == "__main__":
	unittest.main()
