"""Facebook OAuth Connector operations (Phase 3.1) — separate from messaging APIs.

Confirmed Connector routes (base URL must not already include ``/api``):

- ``POST /api/auth/facebook/prepare`` — empty/unused JSON body; auth via ``X-API-Key``
- ``GET /api/auth/facebook/authorization`` — authoritative session status

``flow_mode`` and the tenant return URL are controlled by the Connector
(feature flag + registered tenant config), not by ERPNext request fields.

Uses the shared ``ConnectorClient`` only. Never logs API keys or Meta tokens.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from meta_omnichannel.meta_connectors.client import ConnectorClient
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorRateLimitError,
	ConnectorServerError,
)

PREPARE_PATH = "/api/auth/facebook/prepare"
AUTHORIZATION_PATH = "/api/auth/facebook/authorization"

FLOW_MODE_ERPNEXT_RETURN = "erpnext_return"
FLOW_MODE_LEGACY = "legacy"
PROVIDER_FACEBOOK = "facebook"

# Connector OAuth session lifetime (authoritative). Local correlation must not exceed this.
CONNECTOR_OAUTH_SESSION_TTL_SEC = 600

AUTHORIZATION_STATUSES = frozenset(
	{"pending", "authorized", "cancelled", "expired", "failed"}
)
PAGE_CONNECTION_NOT_CONNECTED = "not_connected"

# HTTPS Meta login hosts approved for browser navigation (Desk mirrors this list).
# Do not expand without a confirmed Connector login_url sample.
APPROVED_META_LOGIN_HOSTS = frozenset(
	{
		"www.facebook.com",
		"facebook.com",
		"m.facebook.com",
		"mbasic.facebook.com",
	}
)

# Confirmed live Connector format: https://www.facebook.com/v26.0/dialog/oauth
# Optional Graph version prefix allows Meta API version bumps (v26.0, v27.0, …).
_META_OAUTH_DIALOG_PATH = re.compile(
	r"^(/v\d+(?:\.\d+)?)?/dialog/oauth/?$",
	re.IGNORECASE,
)


def is_approved_meta_login_url(url: str | None) -> bool:
	"""Return True when ``url`` is an HTTPS Meta OAuth dialog URL safe to open.

	Requires allowlisted host and a ``/dialog/oauth`` path (optionally versioned
	as ``/v26.0/dialog/oauth``). Keep in sync with Desk
	``meta_omnichannel.facebook_oauth.isApprovedMetaLoginUrl``.
	"""
	text = (url or "").strip()
	if not text or len(text) > 2048:
		return False
	try:
		parsed = urlparse(text)
	except Exception:
		return False
	if (parsed.scheme or "").lower() != "https":
		return False
	if parsed.username is not None or parsed.password is not None:
		return False
	host = (parsed.hostname or "").lower().rstrip(".")
	if host not in APPROVED_META_LOGIN_HOSTS:
		return False
	path = parsed.path or ""
	return bool(_META_OAUTH_DIALOG_PATH.match(path))


def _raise_for_status(status_code: int, *, context: str) -> None:
	if status_code in (200, 201):
		return
	if status_code == 401:
		raise ConnectorAuthError(f"{context}: invalid or missing API key (HTTP 401)")
	if status_code == 403:
		raise ConnectorForbiddenError(f"{context}: authorization failure (HTTP 403)")
	if status_code == 404:
		raise ConnectorError(f"{context}: session not found (HTTP 404)")
	if status_code == 429:
		raise ConnectorRateLimitError(f"{context}: rate limited (HTTP 429)")
	if 500 <= status_code <= 599:
		raise ConnectorServerError(f"{context}: server error (HTTP {status_code})")
	raise ConnectorError(f"{context}: unexpected HTTP {status_code}")


def _require_object(data: Any, *, context: str) -> dict[str, Any]:
	if not isinstance(data, dict):
		raise ConnectorError(f"{context}: response must be a JSON object")
	return data


def _require_nonempty_str(data: dict[str, Any], key: str, *, context: str) -> str:
	value = str(data.get(key) or "").strip()
	if not value:
		raise ConnectorError(f"{context}: missing {key}")
	return value


def _optional_str(data: dict[str, Any], *keys: str) -> str | None:
	for key in keys:
		value = data.get(key)
		if value is None:
			continue
		text = str(value).strip()
		if text:
			return text
	return None


def _optional_str_list(data: dict[str, Any], key: str) -> list[str]:
	raw = data.get(key)
	if raw is None:
		return []
	if not isinstance(raw, list):
		return []
	out: list[str] = []
	for item in raw:
		text = str(item or "").strip()
		if text:
			out.append(text)
	return out


def _optional_bool(data: dict[str, Any], key: str) -> bool | None:
	if key not in data:
		return None
	value = data.get(key)
	if isinstance(value, bool):
		return value
	if value is None:
		return None
	text = str(value).strip().lower()
	if text in {"1", "true", "yes", "y"}:
		return True
	if text in {"0", "false", "no", "n"}:
		return False
	return None


def _parse_expires_in(data: dict[str, Any], *, context: str) -> int:
	"""Return Connector expires_in seconds, capped to the confirmed session TTL."""
	raw = data.get("expires_in")
	if raw is None or raw == "":
		return CONNECTOR_OAUTH_SESSION_TTL_SEC
	try:
		value = int(raw)
	except (TypeError, ValueError) as exc:
		raise ConnectorError(f"{context}: invalid expires_in") from exc
	if value <= 0:
		raise ConnectorError(f"{context}: invalid expires_in")
	return min(value, CONNECTOR_OAUTH_SESSION_TTL_SEC)


def normalize_authorization_payload(data: dict[str, Any], *, context: str) -> dict[str, Any]:
	"""Map Connector authorization JSON to a stable internal dict.

	Preserves the distinction between user authorization and page connection.
	Does not invent page connections — defaults page status to ``not_connected``.
	"""
	payload = _require_object(data, context=context)
	session_id = _require_nonempty_str(payload, "session_id", context=context)
	status = (_optional_str(payload, "status") or "").lower()
	if status not in AUTHORIZATION_STATUSES:
		raise ConnectorError(f"{context}: unsupported status")

	page_status = (
		_optional_str(payload, "page_connection_status") or PAGE_CONNECTION_NOT_CONNECTED
	).strip().lower()
	# Phase 3.1: page linking is out of scope; never treat authorization as connected.
	if page_status in {"", "unknown"}:
		page_status = PAGE_CONNECTION_NOT_CONNECTED

	authorization_complete = _optional_bool(payload, "authorization_complete")
	if authorization_complete is None:
		authorization_complete = status == "authorized"

	commercial_ready = _optional_bool(payload, "commercial_onboarding_ready")
	if commercial_ready is None:
		commercial_ready = False

	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"provider": (_optional_str(payload, "provider") or PROVIDER_FACEBOOK).lower(),
		"session_id": session_id,
		"flow_mode": _optional_str(payload, "flow_mode"),
		"status": status,
		"authorization_complete": bool(authorization_complete),
		"commercial_onboarding_ready": bool(commercial_ready),
		"page_connection_status": page_status,
		"facebook_user_id": _optional_str(payload, "facebook_user_id"),
		"granted_permissions": _optional_str_list(payload, "granted_permissions"),
		"missing_required_permissions": _optional_str_list(
			payload, "missing_required_permissions"
		),
		"missing_onboarding_permissions": _optional_str_list(
			payload, "missing_onboarding_permissions"
		),
		"error_code": _optional_str(payload, "error_code"),
		"expires_at": _optional_str(payload, "expires_at"),
		"completed_at": _optional_str(payload, "completed_at"),
	}


def normalize_prepare_payload(data: dict[str, Any], *, context: str) -> dict[str, Any]:
	"""Map Connector prepare JSON to a stable internal dict.

	Connector field ``login_url`` is authoritative. ERPNext may expose the same
	value as compatibility alias ``authorize_url`` in the onboarding service only.
	"""
	payload = _require_object(data, context=context)
	session_id = _require_nonempty_str(payload, "session_id", context=context)
	# Confirmed Connector field name is ``login_url`` (not authorize_url).
	login_url = _require_nonempty_str(payload, "login_url", context=context)

	flow_mode = (_optional_str(payload, "flow_mode") or "").strip().lower()
	if not flow_mode:
		raise ConnectorError(f"{context}: missing flow_mode")

	page_status = (
		_optional_str(payload, "page_connection_status") or PAGE_CONNECTION_NOT_CONNECTED
	).strip().lower()
	if page_status in {"", "unknown"}:
		page_status = PAGE_CONNECTION_NOT_CONNECTED

	expires_in = _parse_expires_in(payload, context=context)

	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"login_url": login_url,
		"expires_in": expires_in,
		"session_id": session_id,
		"flow_mode": flow_mode,
		"provider": (_optional_str(payload, "provider") or PROVIDER_FACEBOOK).lower(),
		"page_connection_status": page_status,
		"authorization_complete": False,
		"commercial_onboarding_ready": False,
	}


class FacebookOAuthConnector:
	"""Typed client for confirmed Facebook OAuth Connector routes."""

	def __init__(self, client: ConnectorClient | None = None) -> None:
		if client is None:
			from meta_omnichannel.meta_connectors.factory import get_connector_client

			client = get_connector_client()
		self.client = client

	def prepare(self) -> dict[str, Any]:
		"""POST prepare — empty/unused body; Connector owns flow_mode + return URL."""
		response = self.client.request(
			"POST",
			PREPARE_PATH,
			json_body={},
		)
		_raise_for_status(response.status_code, context="prepare_facebook_oauth")
		data = response.json() if response.content else {}
		return normalize_prepare_payload(data, context="prepare_facebook_oauth")

	def get_authorization(self, *, session_id: str) -> dict[str, Any]:
		"""GET authorization status — authoritative session result."""
		session_id = (session_id or "").strip()
		if not session_id:
			raise ConnectorError("get_facebook_authorization: session_id is required")

		response = self.client.request(
			"GET",
			AUTHORIZATION_PATH,
			params={"session_id": session_id},
		)
		_raise_for_status(response.status_code, context="get_facebook_authorization")
		data = response.json() if response.content else {}
		return normalize_authorization_payload(
			data, context="get_facebook_authorization"
		)
