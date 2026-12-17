# Copyright (c) 2026, Meta Omnichannel and contributors
# License: MIT. See license.txt

"""Browser return entry for WhatsApp commercial Embedded Signup.

Query parameters are untrusted hints. Authorization status is loaded
server-side from the Connector using the site API key.
"""

from __future__ import annotations

import frappe
from frappe import _

from meta_omnichannel.meta_connectors.permissions import user_is_omnichannel_admin
from meta_omnichannel.onboarding.whatsapp_oauth import (
	OAUTH_RETURN_PATH,
	build_whatsapp_signup_return_login_redirect,
	oauth_return_query_from_form_dict,
	public_whatsapp_signup_return_path_with_query,
	resolve_whatsapp_signup_return,
)

no_cache = 1


def get_context(context):
	hints = oauth_return_query_from_form_dict(getattr(frappe, "form_dict", None))
	path_with_query = public_whatsapp_signup_return_path_with_query(hints)

	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = build_whatsapp_signup_return_login_redirect(
			path_with_query
		)
		raise frappe.Redirect

	if not user_is_omnichannel_admin():
		frappe.throw(
			_("Only System Manager or Omnichannel Administrator can complete WhatsApp signup"),
			frappe.PermissionError,
		)

	session_id = hints.get("session_id")
	if not session_id:
		result = {
			"ok": False,
			"error": _("Missing WhatsApp signup session_id"),
			"error_code": "session_id_required",
			"status": "failed",
			"authorization_complete": False,
			"connection_executable": False,
			"provider": "whatsapp",
			"message": _("WhatsApp signup return is missing session_id."),
		}
	else:
		result = resolve_whatsapp_signup_return(
			session_id=session_id,
			status=hints.get("status"),
			reason=hints.get("reason"),
			provider=hints.get("provider"),
		)

	_safe_keys = (
		"ok",
		"message",
		"error",
		"error_code",
		"provider",
		"session_id",
		"flow",
		"flow_mode",
		"status",
		"authorization_complete",
		"connection_executable",
		"requires_explicit_phone_confirmation",
		"multi_phone_confirmations_supported",
		"waba_id",
		"expires_at",
		"return_url",
	)
	safe_result = {key: result[key] for key in _safe_keys if key in result}
	safe_result.setdefault("ok", False)
	safe_result.setdefault("status", "failed")
	safe_result.setdefault("authorization_complete", False)
	safe_result.setdefault("connection_executable", False)
	safe_result.setdefault("provider", "whatsapp")

	context.no_cache = 1
	context.title = _("WhatsApp Authorization")
	context.oauth_return_path = OAUTH_RETURN_PATH
	context.query_hints = hints
	context.result = safe_result
	context.settings_route = "/app/omnichannel-settings"
	context.inbox_route = "/omnichannel"
	context.refresh_url = path_with_query or OAUTH_RETURN_PATH
	return context
