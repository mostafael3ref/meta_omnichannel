"""Meta OAuth onboarding — Frappe-side Facebook OAuth prepare/return (Phase 3.1).

Facebook-only prepare and authorization return. Page discovery/connection after
authorized OAuth lives in ``onboarding.facebook_pages``. Instagram / WhatsApp
onboarding remain out of scope.

Prepare uses an empty Connector body; ``flow_mode`` and the tenant return URL
come from Connector configuration. ERPNext return flow is ready only when
Connector reports ``flow_mode=erpnext_return``.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

import frappe
from frappe import _

from meta_omnichannel.facebook_messenger.oauth import (
	AUTHORIZATION_PATH,
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	FLOW_MODE_LEGACY,
	PAGE_CONNECTION_NOT_CONNECTED,
	PREPARE_PATH,
	PROVIDER_FACEBOOK,
	FacebookOAuthConnector,
	is_approved_meta_login_url,
)
from meta_omnichannel.meta_connectors.errors import ConnectorError
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin

# Confirmed Connector OAuth routes (messaging routes unchanged).
FACEBOOK_OAUTH_PREPARE_PATH = PREPARE_PATH
FACEBOOK_OAUTH_AUTHORIZATION_PATH = AUTHORIZATION_PATH

# Confirmed page-connection routes (called from onboarding.facebook_pages).
PAGES_LIST_PATH = "/api/facebook/pages/list"
PAGES_CONNECT_PATH = "/api/facebook/pages/connect"
# Legacy suggested paths retained for status reporting only (not called).
PENDING_ASSETS_LIST = "/api/meta/assets"
PENDING_ASSETS_LINK = "/api/meta/assets/link"

OAUTH_RETURN_PATH = "/omnichannel/facebook/oauth/return"
SESSION_OWNER_CACHE_PREFIX = "omnichannel_fb_oauth_session:"
USER_SESSION_CACHE_PREFIX = "omnichannel_fb_oauth_user:"

# Browser-safe authorization fields (no API keys / Meta tokens).
_PUBLIC_AUTH_KEYS = (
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
	"error_code",
	"expires_at",
	"expires_in",
	"completed_at",
	"login_url",
)


def _settings_tenant_id() -> str:
	settings = frappe.get_single("Omnichannel Settings")
	return str(settings.connector_tenant_id or "").strip()


def _session_owner_cache_key(session_id: str) -> str:
	return f"{SESSION_OWNER_CACHE_PREFIX}{session_id}"


def _user_session_cache_key(*, user: str, tenant_id: str) -> str:
	return f"{USER_SESSION_CACHE_PREFIX}{user}:{tenant_id}"


def _correlation_ttl_sec(expires_in: Any) -> int:
	"""Local ownership cache TTL — never longer than Connector OAuth session TTL.

	Correlation (user/tenant ownership of ``session_id``) is separate from
	Connector OAuth authorization validity:

	- Connector ``GET /api/auth/facebook/authorization`` remains authoritative
	  for pending/authorized/cancelled/expired/failed when correlation exists.
	- Local TTL is capped at 600s so ERPNext never extends OAuth validity.
	- Missing/expired correlation fails closed (``session_not_bound``) and does
	  not invent ownership; the admin must start Connect again.
	"""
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
	intended_page_id: str | None = None,
) -> int:
	"""Associate Connector session with the initiating ERPNext admin + tenant.

	Optional ``intended_page_id`` binds a targeted reconnect so discovery/confirm
	cannot silently connect a different Page.
	"""
	ttl = _correlation_ttl_sec(expires_in)
	owner: dict[str, Any] = {
		"user": user,
		"tenant_id": tenant_id,
		"provider": PROVIDER_FACEBOOK,
		"expires_in": ttl,
	}
	page_id = str(intended_page_id or "").strip()
	if page_id:
		owner["intended_page_id"] = page_id
	cache = frappe.cache()
	cache.set_value(
		_session_owner_cache_key(session_id),
		owner,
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
	out: dict[str, Any] = {
		"user": user,
		"tenant_id": tenant_id,
		"provider": PROVIDER_FACEBOOK,
	}
	intended = str(raw.get("intended_page_id") or "").strip()
	if intended:
		out["intended_page_id"] = intended
	return out


def _public_authorization_view(payload: dict[str, Any]) -> dict[str, Any]:
	"""Fields safe to return to an authenticated Omnichannel administrator."""
	out: dict[str, Any] = {}
	for key in _PUBLIC_AUTH_KEYS:
		if key in payload and payload.get(key) is not None:
			out[key] = payload[key]
	# Always surface Phase 3.1 page-connection distinction.
	out.setdefault("page_connection_status", PAGE_CONNECTION_NOT_CONNECTED)
	out.setdefault("authorization_complete", False)
	out.setdefault("commercial_onboarding_ready", False)
	return out


def _status_message(status: str, *, page_connection_status: str) -> str:
	if status == "authorized":
		if page_connection_status != PAGE_CONNECTION_NOT_CONNECTED:
			return _(
				"Facebook user authorization completed. Page connection status: {0}."
			).format(page_connection_status)
		return _(
			"Facebook user authorization completed. Continue on this page to discover "
			"and confirm a Facebook Page. Webhook readiness is verified separately."
		)
	if status == "pending":
		return _("Facebook authorization is still pending.")
	if status == "cancelled":
		return _("Facebook authorization was cancelled.")
	if status == "expired":
		return _("Facebook authorization session expired.")
	if status == "failed":
		return _("Facebook authorization failed.")
	return _("Facebook authorization status: {0}.").format(status)


def _connector_error_response(exc: ConnectorError) -> dict[str, Any]:
	return {
		"ok": False,
		"erpnext_return_ready": False,
		"error": exc.message,
		"connection_status": getattr(exc, "connection_status", "Error"),
		"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
		"authorization_complete": False,
		"commercial_onboarding_ready": False,
	}


@frappe.whitelist()
def get_onboarding_status() -> dict:
	ensure_omnichannel_admin()
	settings = frappe.get_single("Omnichannel Settings")
	channels = frappe.get_all(
		"Omnichannel Channel",
		fields=["name", "provider", "channel_name", "status", "external_account_id", "is_enabled"],
		order_by="modified desc",
	)
	tenant_id = str(settings.connector_tenant_id or "").strip()
	user = frappe.session.user
	active_session_id = None
	if tenant_id and user:
		active_session_id = frappe.cache().get_value(
			_user_session_cache_key(user=user, tenant_id=tenant_id)
		)
	return {
		"tenant_id": tenant_id,
		"connection_status": settings.connection_status,
		"channels": channels,
		"oauth": {
			"available": True,
			"provider": PROVIDER_FACEBOOK,
			# flow_mode is Connector-controlled (feature flag + tenant registration).
			"flow_mode_controlled_by_connector": True,
			"expected_erpnext_return_flow_mode": FLOW_MODE_ERPNEXT_RETURN,
			"connector_session_ttl_sec": CONNECTOR_OAUTH_SESSION_TTL_SEC,
			"prepare_path": FACEBOOK_OAUTH_PREPARE_PATH,
			"authorization_path": FACEBOOK_OAUTH_AUTHORIZATION_PATH,
			"return_path": OAUTH_RETURN_PATH,
			"active_session_id": active_session_id or None,
			"page_connection_note": (
				"Facebook user authorization is separate from page credential connection "
				"and from Meta webhook (subscribed_apps) verification."
			),
			"page_endpoints": [PAGES_LIST_PATH, PAGES_CONNECT_PATH],
			"pending_page_link_endpoints": [PENDING_ASSETS_LIST, PENDING_ASSETS_LINK],
			"webhook_note": (
				"POST /api/facebook/pages/connect reports webhook_status / "
				"webhook_verified after Meta subscribed_apps verification."
			),
		},
	}


@frappe.whitelist(methods=["POST"])
def begin_meta_connect(page_id: str | None = None) -> dict:
	"""Prepare Facebook OAuth via the Connector (empty prepare body).

	Does not expose the Connector API key. Does not create channels.
	ERPNext return is ready only when Connector ``flow_mode`` is ``erpnext_return``.

	Optional ``page_id`` starts a targeted reconnect: the Page must already
	exist as a local Facebook Channel and must not be administratively paused
	on the Connector inventory when inventory is available.

	Field mapping:
	- Connector ``login_url`` → response ``login_url``
	- Compatibility alias ``authorize_url`` = same value as ``login_url``
	  (ERPNext-facing only; Connector does not send authorize_url)
	"""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	intended_page_id = str(page_id or "").strip() or None
	if intended_page_id:
		from meta_omnichannel.onboarding.facebook_accounts import (
			assert_page_reconnect_allowed,
		)

		gate = assert_page_reconnect_allowed(intended_page_id)
		if not gate.get("ok"):
			return gate

	try:
		oauth = FacebookOAuthConnector()
		prepared = oauth.prepare()
	except ConnectorError as exc:
		return _connector_error_response(exc)

	session_id = prepared["session_id"]
	login_url = prepared["login_url"]
	flow_mode = str(prepared.get("flow_mode") or "").strip().lower()
	expires_in = prepared.get("expires_in", CONNECTOR_OAUTH_SESSION_TTL_SEC)

	# Fail closed if Connector tenant disagrees with this site.
	prepared_tenant = str(prepared.get("tenant_id") or "").strip()
	if prepared_tenant and prepared_tenant != tenant_id:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"flow_mode": flow_mode or None,
		}

	erpnext_return_ready = flow_mode == FLOW_MODE_ERPNEXT_RETURN
	if not erpnext_return_ready:
		# Legacy (or unknown) mode: do not claim ERPNext return readiness; do not bind.
		# Do not encourage navigation — omit login_url from the ready path.
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _(
				"Connector Facebook OAuth is not in erpnext_return mode "
				"(flow_mode={0}). Configure the Connector feature flag and "
				"registered tenant return URL before using ERPNext return."
			).format(flow_mode or FLOW_MODE_LEGACY),
			"error_code": "legacy_flow_mode" if flow_mode == FLOW_MODE_LEGACY else "unsupported_flow_mode",
			"flow_mode": flow_mode or None,
			"session_id": session_id,
			"expires_in": expires_in,
			"provider": prepared.get("provider") or PROVIDER_FACEBOOK,
			"page_connection_status": prepared.get("page_connection_status")
			or PAGE_CONNECTION_NOT_CONNECTED,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"tenant_id": prepared_tenant or tenant_id,
		}

	if not is_approved_meta_login_url(login_url):
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Connector returned an invalid Facebook login URL"),
			"error_code": "invalid_login_url",
			"flow_mode": flow_mode,
			"session_id": session_id,
			"page_connection_status": prepared.get("page_connection_status")
			or PAGE_CONNECTION_NOT_CONNECTED,
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
		}

	ttl = _bind_oauth_session(
		session_id=session_id,
		user=frappe.session.user,
		tenant_id=tenant_id,
		expires_in=expires_in,
		intended_page_id=intended_page_id,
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
	reconnect_note = ""
	if intended_page_id:
		reconnect_note = " " + _(
			"This session is bound to reconnect Facebook Page {0} only."
		).format(intended_page_id)
	return {
		"ok": True,
		"erpnext_return_ready": True,
		"login_url": login_url,
		# Compatibility alias for early 5C.1 consumers — maps from Connector login_url.
		"authorize_url": login_url,
		"intended_page_id": intended_page_id,
		"message": _(
			"Facebook authorization prepared. Continue with the Connector login URL. "
			"After Meta authorization you will return to this site. Page connection "
			"is not performed in this step."
		)
		+ reconnect_note,
		**public,
	}


@frappe.whitelist()
def complete_meta_connect(state: str | None = None, payload: str | None = None) -> dict:
	"""Compatibility entry — prefer ``resolve_facebook_oauth_return``.

	``state`` is treated as an untrusted session_id hint when provided.
	"""
	ensure_omnichannel_admin()
	session_id = (state or "").strip() or None
	return resolve_facebook_oauth_return(session_id=session_id)


@frappe.whitelist()
def resolve_facebook_oauth_return(
	session_id: str | None = None,
	status: str | None = None,
	reason: str | None = None,
	page_connection_status: str | None = None,
	provider: str | None = None,
) -> dict:
	"""Authoritative Facebook OAuth return resolution (admin session required).

	Browser query values are hints only. Connector ``GET .../authorization`` is
	the source of truth. Never creates or links Facebook channels.
	"""
	ensure_omnichannel_admin()
	# Browser query values are hints only (never used as authority).
	ignored_hints = {
		"status": (status or "").strip() or None,
		"reason": (reason or "").strip() or None,
		"page_connection_status": (page_connection_status or "").strip() or None,
		"provider": (provider or "").strip() or None,
	}

	session_id = (session_id or "").strip()
	if not session_id:
		frappe.throw(_("Facebook OAuth session_id is required"), frappe.ValidationError)

	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	owner = _get_bound_owner(session_id)
	if not owner:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Unknown or expired Facebook OAuth session"),
			"error_code": "session_not_bound",
			"status": "expired",
			"authorization_complete": False,
			"commercial_onboarding_ready": False,
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
			"query_hints_ignored": ignored_hints,
		}
	if owner["user"] != frappe.session.user:
		frappe.throw(
			_("Facebook OAuth session belongs to another user"),
			frappe.PermissionError,
		)
	if owner["tenant_id"] != tenant_id:
		frappe.throw(
			_("Facebook OAuth session tenant does not match this site"),
			frappe.ValidationError,
		)

	try:
		oauth = FacebookOAuthConnector()
		authoritative = oauth.get_authorization(session_id=session_id)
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
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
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
			"authorization_complete": bool(
				authoritative.get("authorization_complete")
			),
			"commercial_onboarding_ready": False,
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
			"query_hints_ignored": ignored_hints,
		}

	# Phase 3.1: never promote page connection from authorization alone.
	if authoritative.get("page_connection_status") != PAGE_CONNECTION_NOT_CONNECTED:
		authoritative = {
			**authoritative,
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
		}

	public = _public_authorization_view(authoritative)
	status_value = str(public.get("status") or "")
	ok = status_value == "authorized"
	return {
		"ok": ok,
		"erpnext_return_ready": True,
		"message": _status_message(
			status_value,
			page_connection_status=str(public.get("page_connection_status") or ""),
		),
		"query_untrusted": True,
		"query_hints_ignored": ignored_hints,
		**public,
	}


def build_oauth_return_login_redirect(path_with_query: str) -> str:
	"""Login redirect preserving the OAuth return query string."""
	target = path_with_query or OAUTH_RETURN_PATH
	return f"/login?redirect-to={quote(target, safe='')}"


def oauth_return_query_from_form_dict(form_dict: dict[str, Any] | None) -> dict[str, str]:
	"""Extract untrusted return hints from website form_dict."""
	src = form_dict or {}
	out: dict[str, str] = {}
	for key in ("provider", "session_id", "status", "reason", "page_connection_status"):
		value = src.get(key)
		if value is None:
			continue
		text = str(value).strip()
		if text:
			out[key] = text
	return out


def public_oauth_return_path_with_query(hints: dict[str, str]) -> str:
	if not hints:
		return OAUTH_RETURN_PATH
	return f"{OAUTH_RETURN_PATH}?{urlencode(hints)}"
