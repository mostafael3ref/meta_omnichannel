"""WhatsApp commercial Embedded Signup prepare/return (Phase 3.6.4).

Server-side only. Browser never receives Connector API keys, tokens, or PINs.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlencode

import frappe
from frappe import _

from meta_omnichannel.meta_connectors.errors import (
	ConnectorError,
	ConnectorForbiddenError,
)
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.service import _settings_tenant_id
from meta_omnichannel.whatsapp.commercial_oauth import (
	FLOW_MODE_ERPNEXT_RETURN,
	PROVIDER_WHATSAPP,
	WHATSAPP_SIGNUP_SESSION_TTL_SEC,
	WhatsAppCommercialSignupConnector,
	WhatsAppFeatureOffError,
	is_approved_whatsapp_launcher_url,
)

OAUTH_RETURN_PATH = "/omnichannel/whatsapp/signup/return"
SESSION_OWNER_CACHE_PREFIX = "omnichannel_wa_signup_session:"
USER_SESSION_CACHE_PREFIX = "omnichannel_wa_signup_user:"

_PUBLIC_STATUS_KEYS = (
	"provider",
	"flow",
	"session_id",
	"flow_mode",
	"status",
	"authorization_complete",
	"connection_executable",
	"requires_explicit_phone_confirmation",
	"multi_phone_confirmations_supported",
	"waba_id",
	"error_code",
	"expires_at",
	"expires_in",
	"return_url",
	"launcher_url",
	"app_id",
	"configuration_id",
	"embedded_signup_version",
	"session_info_version",
	"response_type",
	"ticket_expires_in",
)


def _session_owner_cache_key(session_id: str) -> str:
	return f"{SESSION_OWNER_CACHE_PREFIX}{session_id}"


def _user_session_cache_key(*, user: str, tenant_id: str) -> str:
	return f"{USER_SESSION_CACHE_PREFIX}{user}:{tenant_id}"


def _correlation_ttl_sec(expires_in: Any) -> int:
	ttl = WHATSAPP_SIGNUP_SESSION_TTL_SEC
	if expires_in is not None and expires_in != "":
		try:
			ttl = min(int(expires_in), WHATSAPP_SIGNUP_SESSION_TTL_SEC)
		except (TypeError, ValueError):
			ttl = WHATSAPP_SIGNUP_SESSION_TTL_SEC
	return max(1, ttl)


def _bind_signup_session(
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
			"provider": PROVIDER_WHATSAPP,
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
		"provider": PROVIDER_WHATSAPP,
	}


def _public_view(payload: dict[str, Any]) -> dict[str, Any]:
	out: dict[str, Any] = {}
	for key in _PUBLIC_STATUS_KEYS:
		if key in payload and payload.get(key) is not None:
			out[key] = payload[key]
	out.setdefault("provider", PROVIDER_WHATSAPP)
	out.setdefault("authorization_complete", False)
	out.pop("access_token", None)
	out.pop("registration_pin", None)
	out.pop("api_key", None)
	return out


def _status_message(status: str) -> str:
	if status == "authorized":
		return _(
			"WhatsApp authorization completed. Select a phone number below to connect. "
			"Messaging delivery is not verified during onboarding."
		)
	if status in {"pending", "launcher_pending", "launcher_ready", "authorizing"}:
		return _("WhatsApp Embedded Signup authorization is still in progress.")
	if status == "cancelled":
		return _("WhatsApp signup was cancelled.")
	if status == "expired":
		return _("WhatsApp signup session expired.")
	if status == "failed":
		return _("WhatsApp signup authorization failed.")
	return _("WhatsApp signup status: {0}.").format(status)


def _connector_error_response(exc: ConnectorError) -> dict[str, Any]:
	error_code = getattr(exc, "error_code", None)
	if isinstance(exc, WhatsAppFeatureOffError):
		error_code = "feature_not_enabled"
	return {
		"ok": False,
		"erpnext_return_ready": False,
		"commercial_onboarding_available": False,
		"error": exc.message,
		"error_code": error_code or "connector_error",
		"connection_status": getattr(exc, "connection_status", "Error"),
		"authorization_complete": False,
		"provider": PROVIDER_WHATSAPP,
		"messaging_delivery_tested": False,
	}


@frappe.whitelist(methods=["POST"])
def begin_whatsapp_connect() -> dict:
	"""Prepare WhatsApp commercial Embedded Signup via Connector."""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	try:
		prepared = WhatsAppCommercialSignupConnector().prepare()
	except WhatsAppFeatureOffError as exc:
		return {
			**_connector_error_response(exc),
			"error": _(
				"WhatsApp commercial Embedded Signup is not enabled on the Connector "
				"(ENABLE_WHATSAPP_COMMERCIAL_SIGNUP). Contact your administrator."
			),
			"error_code": "feature_not_enabled",
		}
	except ConnectorForbiddenError as exc:
		out = _connector_error_response(exc)
		out["error_code"] = "tenant_ineligible"
		out["error"] = _(
			"This tenant is not eligible for WhatsApp commercial signup, "
			"or ERPNext return is disabled for WhatsApp."
		)
		return out
	except ConnectorError as exc:
		return _connector_error_response(exc)

	session_id = prepared["session_id"]
	launcher_url = prepared["launcher_url"]
	expires_in = prepared.get("expires_in", WHATSAPP_SIGNUP_SESSION_TTL_SEC)

	prepared_tenant = str(prepared.get("tenant_id") or "").strip()
	if prepared_tenant and prepared_tenant != tenant_id:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"commercial_onboarding_available": False,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"authorization_complete": False,
			"provider": PROVIDER_WHATSAPP,
			"messaging_delivery_tested": False,
		}

	if not is_approved_whatsapp_launcher_url(launcher_url):
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"commercial_onboarding_available": False,
			"error": _("Connector returned an invalid WhatsApp launcher URL"),
			"error_code": "invalid_launcher_url",
			"session_id": session_id,
			"authorization_complete": False,
			"provider": PROVIDER_WHATSAPP,
			"messaging_delivery_tested": False,
		}

	ttl = _bind_signup_session(
		session_id=session_id,
		user=frappe.session.user,
		tenant_id=tenant_id,
		expires_in=expires_in,
	)
	public = _public_view(
		{
			**prepared,
			"launcher_url": launcher_url,
			"expires_in": ttl,
			"flow_mode": FLOW_MODE_ERPNEXT_RETURN,
		}
	)
	return {
		"ok": True,
		"erpnext_return_ready": True,
		"commercial_onboarding_available": True,
		"launcher_url": launcher_url,
		"message": _(
			"WhatsApp Embedded Signup prepared. Continue in the secure Connector "
			"launcher. After Meta authorization you will return here to select a phone."
		),
		"return_path": OAUTH_RETURN_PATH,
		**public,
	}


@frappe.whitelist()
def resolve_whatsapp_signup_return(
	session_id: str | None = None,
	status: str | None = None,
	reason: str | None = None,
	provider: str | None = None,
) -> dict:
	"""Authoritative WhatsApp signup return resolution (admin session required)."""
	ensure_omnichannel_admin()
	ignored_hints = {
		"status": (status or "").strip() or None,
		"reason": (reason or "").strip() or None,
		"provider": (provider or "").strip() or None,
	}

	session_id = (session_id or "").strip()
	if not session_id:
		frappe.throw(_("WhatsApp signup session_id is required"), frappe.ValidationError)

	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	owner = _get_bound_owner(session_id)
	if not owner:
		return {
			"ok": False,
			"erpnext_return_ready": False,
			"error": _("Unknown or expired WhatsApp signup session"),
			"error_code": "session_not_bound",
			"status": "expired",
			"authorization_complete": False,
			"provider": PROVIDER_WHATSAPP,
			"query_hints_ignored": ignored_hints,
			"messaging_delivery_tested": False,
		}
	if owner["user"] != frappe.session.user:
		frappe.throw(
			_("WhatsApp signup session belongs to another user"),
			frappe.PermissionError,
		)
	if owner["tenant_id"] != tenant_id:
		frappe.throw(
			_("WhatsApp signup session tenant does not match this site"),
			frappe.ValidationError,
		)

	try:
		authoritative = WhatsAppCommercialSignupConnector().get_status(
			session_id=session_id
		)
	except WhatsAppFeatureOffError as exc:
		return _connector_error_response(exc)
	except ConnectorError as exc:
		out = _connector_error_response(exc)
		out["session_id"] = session_id
		return out

	response_tenant = str(authoritative.get("tenant_id") or "").strip()
	if response_tenant and response_tenant != tenant_id:
		return {
			"ok": False,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"session_id": session_id,
			"status": authoritative.get("status") or "failed",
			"authorization_complete": False,
			"provider": PROVIDER_WHATSAPP,
			"messaging_delivery_tested": False,
		}

	flow_mode = str(authoritative.get("flow_mode") or "").strip().lower()
	if flow_mode and flow_mode != FLOW_MODE_ERPNEXT_RETURN:
		return {
			"ok": False,
			"error": _(
				"Authorization session is not an ERPNext return flow (flow_mode={0})."
			).format(flow_mode),
			"error_code": "unsupported_flow_mode",
			"flow_mode": flow_mode,
			"session_id": session_id,
			"status": authoritative.get("status"),
			"authorization_complete": False,
			"provider": PROVIDER_WHATSAPP,
			"query_hints_ignored": ignored_hints,
			"messaging_delivery_tested": False,
		}

	public = _public_view(authoritative)
	status_value = str(public.get("status") or "")
	ok = bool(public.get("authorization_complete")) and status_value == "authorized"
	return {
		"ok": ok,
		"erpnext_return_ready": True,
		"commercial_onboarding_available": True,
		"message": _status_message(status_value),
		"query_untrusted": True,
		"query_hints_ignored": ignored_hints,
		"messaging_delivery_tested": False,
		**public,
	}


@frappe.whitelist(methods=["POST"])
def cancel_whatsapp_signup(session_id: str | None = None) -> dict:
	"""Cancel a bound WhatsApp commercial signup session."""
	ensure_omnichannel_admin()
	session_id = (session_id or "").strip()
	if not session_id:
		return {
			"ok": False,
			"error": _("session_id is required"),
			"error_code": "session_required",
			"provider": PROVIDER_WHATSAPP,
		}
	tenant_id = _settings_tenant_id()
	owner = _get_bound_owner(session_id)
	if not owner:
		return {
			"ok": False,
			"error": _("Unknown or expired WhatsApp signup session"),
			"error_code": "session_not_bound",
			"provider": PROVIDER_WHATSAPP,
		}
	if owner["user"] != frappe.session.user:
		frappe.throw(
			_("WhatsApp signup session belongs to another user"),
			frappe.PermissionError,
		)
	if not tenant_id or owner["tenant_id"] != tenant_id:
		frappe.throw(
			_("WhatsApp signup session tenant does not match this site"),
			frappe.ValidationError,
		)
	try:
		cancelled = WhatsAppCommercialSignupConnector().cancel(session_id=session_id)
	except ConnectorError as exc:
		return _connector_error_response(exc)
	frappe.cache().delete_value(_session_owner_cache_key(session_id))
	return {
		"ok": True,
		"provider": PROVIDER_WHATSAPP,
		"session_id": session_id,
		"status": cancelled.get("status") or "cancelled",
		"error_code": cancelled.get("error_code") or "signup_cancelled",
		"message": _("WhatsApp signup cancelled."),
	}


def build_whatsapp_signup_return_login_redirect(path_with_query: str) -> str:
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


def public_whatsapp_signup_return_path_with_query(hints: dict[str, str]) -> str:
	if not hints:
		return OAUTH_RETURN_PATH
	return f"{OAUTH_RETURN_PATH}?{urlencode(hints)}"
