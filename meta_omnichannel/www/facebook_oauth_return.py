# Copyright (c) 2026, Meta Omnichannel and contributors
# License: MIT. See license.txt

"""Browser return entry for Facebook OAuth (erpnext_return).

Query parameters are untrusted hints. Authorization status is loaded
server-side from the Connector using the site API key.
"""

from __future__ import annotations

import frappe
from frappe import _

from meta_omnichannel.meta_connectors.permissions import user_is_omnichannel_admin
from meta_omnichannel.onboarding.service import (
	OAUTH_RETURN_PATH,
	build_oauth_return_login_redirect,
	oauth_return_query_from_form_dict,
	public_oauth_return_path_with_query,
	resolve_facebook_oauth_return,
)

no_cache = 1


def get_context(context):
	hints = oauth_return_query_from_form_dict(getattr(frappe, "form_dict", None))
	path_with_query = public_oauth_return_path_with_query(hints)

	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = build_oauth_return_login_redirect(
			path_with_query
		)
		raise frappe.Redirect

	if not user_is_omnichannel_admin():
		frappe.throw(
			_("Only System Manager or Omnichannel Administrator can complete Facebook OAuth"),
			frappe.PermissionError,
		)

	session_id = hints.get("session_id")
	result: dict
	if not session_id:
		result = {
			"ok": False,
			"error": _("Missing Facebook OAuth session_id"),
			"error_code": "session_id_required",
			"status": "failed",
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"page_connection_status": "not_connected",
			"message": _("Facebook OAuth return is missing session_id."),
		}
	else:
		result = resolve_facebook_oauth_return(
			session_id=session_id,
			status=hints.get("status"),
			reason=hints.get("reason"),
			page_connection_status=hints.get("page_connection_status"),
			provider=hints.get("provider"),
		)

	# Never put secrets / Meta user ids into template context.
	# Page discovery/connect run only via authenticated POST (frappe.call), not GET.
	_safe_keys = (
		"ok",
		"message",
		"error",
		"error_code",
		"provider",
		"session_id",
		"flow_mode",
		"status",
		"authorization_complete",
		"commercial_onboarding_ready",
		"page_connection_status",
		"granted_permissions",
		"missing_required_permissions",
		"missing_onboarding_permissions",
		"expires_at",
		"completed_at",
	)
	safe_result = {key: result[key] for key in _safe_keys if key in result}
	safe_result.setdefault("ok", False)
	safe_result.setdefault("status", "failed")
	safe_result.setdefault("page_connection_status", "not_connected")
	safe_result.setdefault("authorization_complete", False)
	safe_result.setdefault("commercial_onboarding_ready", False)
	# Explicitly never expose facebook_user_id on the return page.
	safe_result.pop("facebook_user_id", None)

	context.no_cache = 1
	context.title = _("Facebook Authorization")
	context.oauth_return_path = OAUTH_RETURN_PATH
	context.query_hints = hints
	context.result = safe_result
	context.settings_route = "/app/omnichannel-settings"
	context.inbox_route = "/omnichannel"
	# Manual refresh only (no polling loop) — reloads authoritative server status.
	context.refresh_url = path_with_query or OAUTH_RETURN_PATH
	return context
