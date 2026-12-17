"""Instagram commercial OAuth prepare/return (Phase 3.5).

Server-side only. Browser never receives Connector API keys or access tokens.
ERPNext return is ready only when Connector reports ``flow_mode=erpnext_return``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

import frappe
from frappe import _

from meta_omnichannel.facebook_messenger.oauth import (
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	FLOW_MODE_LEGACY,
)
from meta_omnichannel.instagram.oauth import (
	ACCOUNT_CONNECTION_NOT_CONNECTED,
	PREPARE_PATH as INSTAGRAM_OAUTH_PREPARE_PATH,
	AUTHORIZATION_PATH as INSTAGRAM_OAUTH_AUTHORIZATION_PATH,
	PROVIDER_INSTAGRAM,
	InstagramOAuthConnector,
	is_approved_instagram_login_url,
)
from meta_omnichannel.meta_connectors.errors import ConnectorError
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.service import _settings_tenant_id

OAUTH_RETURN_PATH = "/omnichannel/instagram/oauth/return"
SESSION_OWNER_CACHE_PREFIX = "omnichannel_ig_oauth_session:"
USER_SESSION_CACHE_PREFIX = "omnichannel_ig_oauth_user:"

_PUBLIC_AUTH_KEYS = (
	"provider",
	"session_id",
	"flow_mode",
	"status",
	"authorization_complete",
	"commercial_onboarding_ready",
	"account_connection_status",
	"granted_permissions",
	"missing_required_permissions",
	"missing_onboarding_permissions",
	"has_access_token",
	"token_type_label",
	"token_expires_at",
	"error_code",
	"expires_at",
	"expires_in",
	"completed_at",
	"login_url",
	"configuration_id",
	"redirect_uri",
)


def _session_owner_cache_key(session_id: str) -> str:
	return f"{SESSION_OWNER_CACHE_PREFIX}{session_id}"


def _user_session_cache_key(*, user: str, tenant_id: str) -> str:
	return f"{USER_SESSION_CACHE_PREFIX}{user}:{tenant_id}"


def _correlation_ttl_sec(expires_in: Any) -> int:
	ttl = CONNECTOR_OAUTH_SESSION_TTL_SEC
	if expires_in is not None and expires_in != "":
		try:
			ttl = min(int(expires_in), CONNECTOR_OAUTH_SESSION_TTL_SEC)
		except (TypeError, ValueError):
			ttl = CONNECTOR_OAUTH_SESSION_TTL_SEC
	return max(1, ttl)


def _bind_oauth_session(
	*,
	session_id: str,
	user: str,
	tenant_id: str,
	expires_in: Any = None,
) -> int:
	ttl = _correlation_ttl_sec(expires_in)
	cache = frappe.cache()
	cache.set_value(
		_session_owner_cache_key(session_id),
		{
			"user": user,
			"tenant_id": tenant_id,
			"provider": PROVIDER_INSTAGRAM,
			"expires_in": ttl,
		},
		expires_in_sec=ttl,
	)
	cache.set_value(
		_user_session_cache_key(user=user, tenant_id=tenant_id),
		session_id,
		expires_in_sec=ttl,
	)
	return ttl


def _get_bound_owner(session_id: str) -> dict[str, Any] | None:
	raw = frappe.cache().get_value(_session_owner_cache_key(session_id))
	if not isinstance(raw, dict):
		return None
	user = str(raw.get("user") or "").strip()
	tenant_id = str(raw.get("tenant_id") or "").strip()
	if not user or not tenant_id:
		return None
	return {
		"user": user,
		"tenant_id": tenant_id,
		"provider": PROVIDER_INSTAGRAM,
	}


def _public_authorization_view(payload: dict[str, Any]) -> dict[str, Any]:
	out: dict[str, Any] = {}
	for key in _PUBLIC_AUTH_KEYS:
		if key in payload and payload.get(key) is not None:
			out[key] = payload[key]
	out.setdefault("account_connection_status", ACCOUNT_CONNECTION_NOT_CONNECTED)
	out.setdefault("authorization_complete", False)
	out.setdefault("commercial_onboarding_ready", False)
	out.setdefault("provider", PROVIDER_INSTAGRAM)
	# Never expose tokens.
	out.pop("access_token", None)
	return out


def _status_message(status: str) -> str:
	if status == "authorized":
		return _(
			"Instagram authorization completed. Continue on this page to select and "
			"confirm an Instagram professional account. Messaging delivery is not "
			"verified during connect."
		)
	if status == "pending":
		return _("Instagram authorization is still pending.")
	if status == "cancelled":
		return _("Instagram authorization was cancelled.")
	if status == "expired":
		return _("Instagram authorization session expired.")
	if status == "failed":
		return _("Instagram authorization failed.")
	return _("Instagram authorization status: {0}.").format(status)


def _connector_error_response(exc: ConnectorError) -> dict[str, Any]:
	return {
		"ok": False,
		"erpnext_return_ready": False,
		"error": exc.message,
		"connection_status": getattr(exc, "connection_status", "Error"),
		"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
		"authorization_complete": False,
		"commercial_onboarding_ready": False,
		"provider": PROVIDER_INSTAGRAM,
	}


@frappe.whitelist(methods=["POST"])
def begin_instagram_connect() -> dict:
	"""Prepare Instagram OAuth via Connector (empty prepare body)."""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	try:
		prepared = InstagramOAuthConnector().prepare()
	except ConnectorError as exc:
		return _connector_error_response(exc)

	session_id = prepared["session_id"]
	login_url = prepared["login_url"]
	flow_mode = str(prepared.get("flow_mode") or "").strip().lower()
	expires_in = prepared.get("expires_in", CONNECTOR_OAUTH_SESSION_TTL_SEC)

	prepared_tenant = str(prepared.get("tenant_id") or "").strip()
	if prepared_tenant and prepared_tenant != tenant_id:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"flow_mode": flow_mode or None,
			"provider": PROVIDER_INSTAGRAM,
		}

	if flow_mode != FLOW_MODE_ERPNEXT_RETURN:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _(
				"Connector Instagram OAuth is not in erpnext_return mode "
				"(flow_mode={0}). Enable ENABLE_INSTAGRAM_OAUTH_ERPNEXT_RETURN on "
				"the Connector and register this site's return URL before connecting."
			).format(flow_mode or FLOW_MODE_LEGACY),
			"error_code": "legacy_flow_mode"
			if flow_mode == FLOW_MODE_LEGACY
			else "unsupported_flow_mode",
			"flow_mode": flow_mode or None,
			"session_id": session_id,
			"expires_in": expires_in,
			"provider": prepared.get("provider") or PROVIDER_INSTAGRAM,
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"tenant_id": prepared_tenant or tenant_id,
		}

	if not is_approved_instagram_login_url(login_url):
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Connector returned an invalid Instagram login URL"),
			"error_code": "invalid_login_url",
			"flow_mode": flow_mode,
			"session_id": session_id,
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"provider": PROVIDER_INSTAGRAM,
		}

	ttl = _bind_oauth_session(
		session_id=session_id,
		user=frappe.session.user,
		tenant_id=tenant_id,
		expires_in=expires_in,
	)
	public = _public_authorization_view(
		{
			**prepared,
			"login_url": login_url,
			"expires_in": ttl,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
		}
	)
	return {
		"ok": True,
		"erpnext_return_ready": True,
		"login_url": login_url,
		"authorize_url": login_url,
		"message": _(
			"Instagram authorization prepared. Continue with Meta Unified Login. "
			"After authorization you will return to this site to select an account."
		),
		"return_path": OAUTH_RETURN_PATH,
		"prepare_path": INSTAGRAM_OAUTH_PREPARE_PATH,
		"authorization_path": INSTAGRAM_OAUTH_AUTHORIZATION_PATH,
		**public,
	}


@frappe.whitelist()
def resolve_instagram_oauth_return(
	session_id: str | None = None,
	status: str | None = None,
	reason: str | None = None,
	provider: str | None = None,
) -> dict:
	"""Authoritative Instagram OAuth return resolution (admin session required)."""
	ensure_omnichannel_admin()
	ignored_hints = {
		"status": (status or "").strip() or None,
		"reason": (reason or "").strip() or None,
		"provider": (provider or "").strip() or None,
	}

	session_id = (session_id or "").strip()
	if not session_id:
		frappe.throw(_("Instagram OAuth session_id is required"), frappe.ValidationError)

	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	owner = _get_bound_owner(session_id)
	if not owner:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Unknown or expired Instagram OAuth session"),
			"error_code": "session_not_bound",
			"status": "expired",
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
			"provider": PROVIDER_INSTAGRAM,
			"query_hints_ignored": ignored_hints,
		}
	if owner["user"] != frappe.session.user:
		frappe.throw(
			_("Instagram OAuth session belongs to another user"),
			frappe.PermissionError,
		)
	if owner["tenant_id"] != tenant_id:
		frappe.throw(
			_("Instagram OAuth session tenant does not match this site"),
			frappe.ValidationError,
		)

	try:
		authoritative = InstagramOAuthConnector().get_authorization(session_id=session_id)
	except ConnectorError as exc:
		out = _connector_error_response(exc)
		out["session_id"] = session_id
		out["error_code"] = "connector_error"
		return out

	response_tenant = str(authoritative.get("tenant_id") or "").strip()
	if response_tenant and response_tenant != tenant_id:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"session_id": session_id,
			"status": authoritative.get("status") or "failed",
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
			"provider": PROVIDER_INSTAGRAM,
		}

	flow_mode = str(authoritative.get("flow_mode") or "").strip().lower()
	if flow_mode and flow_mode != FLOW_MODE_ERPNEXT_RETURN:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _(
				"Authorization session is not an ERPNext return flow (flow_mode={0})."
			).format(flow_mode),
			"error_code": "legacy_flow_mode"
			if flow_mode == FLOW_MODE_LEGACY
			else "unsupported_flow_mode",
			"flow_mode": flow_mode,
			"session_id": session_id,
			"status": authoritative.get("status"),
			"authorization_complete": bool(authoritative.get("authorization_complete")),
			"commercial_onboarding_ready": False,
			"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
			"provider": PROVIDER_INSTAGRAM,
			"query_hints_ignored": ignored_hints,
		}

	missing = list(authoritative.get("missing_required_permissions") or [])
	if authoritative.get("authorization_complete") and not authoritative.get(
		"commercial_onboarding_ready"
	):
		# Permission gate — never connect when commercial readiness is false.
		public = _public_authorization_view(authoritative)
		return {
			"ok": False,
			"erpnext_return_ready": True,
			"error": _(
				"Instagram commercial onboarding is not ready. Missing required "
				"permissions: {0}"
			).format(", ".join(missing) or _("unknown")),
			"error_code": "missing_required_permissions",
			"message": _(
				"Authorization succeeded, but required Instagram permissions are "
				"missing or App Review is incomplete. The account was not connected."
			),
			"query_untrusted": True,
			"query_hints_ignored": ignored_hints,
			**public,
		}

	public = _public_authorization_view(authoritative)
	status_value = str(public.get("status") or "")
	ok = status_value == "authorized" and bool(public.get("commercial_onboarding_ready"))
	return {
		"ok": ok,
		"erpnext_return_ready": True,
		"message": _status_message(status_value),
		"query_untrusted": True,
		"query_hints_ignored": ignored_hints,
		**public,
	}


def build_instagram_oauth_return_login_redirect(path_with_query: str) -> str:
	target = path_with_query or OAUTH_RETURN_PATH
	return f"/login?redirect-to={quote(target, safe='')}"


def oauth_return_query_from_form_dict(form_dict: dict[str, Any] | None) -> dict[str, str]:
	src = form_dict or {}
	out: dict[str, str] = {}
	for key in ("provider", "session_id", "status", "reason"):
		value = src.get(key)
		if value is None:
			continue
		text = str(value).strip()
		if text:
			out[key] = text
	return out


def public_instagram_oauth_return_path_with_query(hints: dict[str, str]) -> str:
	if not hints:
		return OAUTH_RETURN_PATH
	return f"{OAUTH_RETURN_PATH}?{urlencode(hints)}"
