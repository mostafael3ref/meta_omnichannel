"""WhatsApp Desk signup helpers and source-contract tests (no live OAuth)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from meta_omnichannel.whatsapp.commercial_oauth import is_approved_whatsapp_launcher_url

ROOT = Path(__file__).resolve().parents[1]
DESK_JS = ROOT / "public" / "js" / "omnichannel_desk.js"
SETTINGS_JS = (
	ROOT
	/ "meta_omnichannel"
	/ "doctype"
	/ "omnichannel_settings"
	/ "omnichannel_settings.js"
)
RETURN_HTML = ROOT / "www" / "whatsapp_signup_return.html"
HOOKS = ROOT / "hooks.py"

LIVE_LAUNCHER = (
	"https://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher"
	"?ticket=opaque-ticket-1"
)


def _desk_should_navigate(payload: dict) -> bool:
	if not isinstance(payload, dict):
		return False
	if payload.get("erpnext_return_ready") is not True:
		return False
	if payload.get("ok") is not True:
		return False
	return is_approved_whatsapp_launcher_url(payload.get("launcher_url"))


class TestWhatsAppDeskNavigation(unittest.TestCase):
	def test_successful_prepare_navigates_for_approved_launcher(self):
		base = {
			"ok": True,
			"erpnext_return_ready": True,
			"launcher_url": LIVE_LAUNCHER,
		}
		self.assertTrue(_desk_should_navigate(base))

	def test_invalid_and_incomplete_blocked(self):
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": True,
					"erpnext_return_ready": True,
					"launcher_url": "https://evil.example/launcher?ticket=x",
				}
			)
		)
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": False,
					"erpnext_return_ready": True,
					"launcher_url": LIVE_LAUNCHER,
				}
			)
		)
		self.assertFalse(
			_desk_should_navigate(
				{
					"ok": True,
					"erpnext_return_ready": False,
					"launcher_url": LIVE_LAUNCHER,
					"error_code": "feature_not_enabled",
				}
			)
		)


class TestWhatsAppSourceContracts(unittest.TestCase):
	def test_hooks_register_whatsapp_return_before_catch_all(self):
		src = HOOKS.read_text(encoding="utf-8")
		wa_idx = src.index("/omnichannel/whatsapp/signup/return")
		catch_idx = src.index('/omnichannel/<path:app_path>')
		self.assertLess(wa_idx, catch_idx)
		self.assertIn('"to_route": "whatsapp_signup_return"', src)

	def test_desk_js_whatsapp_helpers(self):
		src = DESK_JS.read_text(encoding="utf-8")
		self.assertIn("meta_omnichannel.whatsapp_signup", src)
		self.assertIn("isApprovedWhatsAppLauncherUrl", src)
		self.assertIn("interpretPrepareResponse", src)
		self.assertIn("openLauncher", src)
		self.assertIn("connect.tarteebagency.com", src)
		self.assertIn("whatsapp\\/commercial\\/signup\\/launcher", src)
		self.assertIn("ENABLE_WHATSAPP_COMMERCIAL_SIGNUP", src)
		self.assertNotIn("X-API-Key", src)
		self.assertNotIn("registration_pin", src)

	def test_settings_js_wires_whatsapp_connect_and_inventory(self):
		src = SETTINGS_JS.read_text(encoding="utf-8")
		self.assertIn("runConnectWhatsAppAccount", src)
		self.assertIn(
			"meta_omnichannel.onboarding.whatsapp_oauth.begin_whatsapp_connect",
			src,
		)
		self.assertIn(
			"meta_omnichannel.onboarding.whatsapp_accounts.list_whatsapp_connections",
			src,
		)
		self.assertIn("buildWhatsAppConnectionCard", src)
		self.assertIn("showWhatsAppConnectionDetails", src)
		self.assertNotIn("/api/whatsapp/commercial/signup/prepare", src)
		self.assertNotRegex(src, r"https?://connect\.")
		self.assertNotIn("registration_pin", src)

	def test_return_html_contracts(self):
		src = RETURN_HTML.read_text(encoding="utf-8")
		self.assertIn("discover_whatsapp_phones", src)
		self.assertIn("confirm_whatsapp_phone", src)
		self.assertIn("retry_whatsapp_phone_channel", src)
		self.assertIn("Connect selected WhatsApp phone", src)
		self.assertIn("registration_pin", src)
		self.assertIn("wa-registration-pin", src)
		self.assertIn("Back to Omnichannel Settings", src)
		self.assertRegex(src, r"r\.message\s*\|\s*e")
		self.assertRegex(src, r"r\.error\s*\|\s*e")
		self.assertNotIn("X-API-Key", src)
		self.assertNotIn("access_token", src)
		script = src.split("<script>", 1)[1].split("</script>", 1)[0]
		self.assertIn("function t(msg)", script)
		self.assertIn("waitForFrappeCall", script)
		self.assertNotIn("connector_api_key", script)
		self.assertIsNone(re.search(r"(?<![\w.])__\(", script))
		self.assertIsNotNone(re.search(r"discover_whatsapp_phones", script))
		# PIN cleared from args after confirm callback.
		self.assertIn("args.registration_pin = null", script)


if __name__ == "__main__":
	unittest.main()
