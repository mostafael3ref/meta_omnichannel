"""Facebook OAuth and page-connection Connector operations.

Confirmed Connector routes (base URL must not already include ``/api``):

- ``POST /api/auth/facebook/prepare`` — empty/unused JSON body; auth via ``X-API-Key``
- ``GET /api/auth/facebook/authorization`` — authoritative session status
- ``POST /api/facebook/pages/list`` — discover pages for a verified Facebook user
- ``POST /api/facebook/pages/connect`` — persist page credentials (not webhook verify)
- ``GET /api/facebook/pages/connections`` — local-first connected page inventory
- ``POST /api/facebook/pages/disconnect`` — revoke a connected page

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
	ConnectorConflictError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorRateLimitError,
	ConnectorServerError,
	ConnectorValidationError,
)

PREPARE_PATH = "/api/auth/facebook/prepare"
AUTHORIZATION_PATH = "/api/auth/facebook/authorization"
PAGES_LIST_PATH = "/api/facebook/pages/list"
PAGES_CONNECT_PATH = "/api/facebook/pages/connect"
PAGES_CONNECTIONS_PATH = "/api/facebook/pages/connections"
PAGES_DISCONNECT_PATH = "/api/facebook/pages/disconnect"
PAGES_DELETE_PREVIEW_PATH = "/api/facebook/pages/delete/preview"
PAGES_DELETE_PATH = "/api/facebook/pages/delete"
PAGES_DELETE_OPERATION_PATH = "/api/facebook/pages/delete/operation"
PAGES_DELETE_COMPLETE_PATH = "/api/facebook/pages/delete/complete"
MESSAGING_TASK = "MESSAGING"

DELETION_LIFECYCLE_STATUSES = frozenset(
	{
		"confirmed",
		"connector_purged",
		"local_purge_pending",
		"local_purge_committed",
		"file_cleanup_pending",
		"completion_pending",
		"completed",
		"failed_retryable",
	}
)

CONNECTION_STATUSES = frozenset({"active", "revoked", "paused"})
WEBHOOK_STATUSES = frozenset({"unknown", "unsubscribed", "failed", "subscribed"})
TOKEN_HEALTH_VALUES = frozenset({"unknown", "missing", "expired", "unhealthy"})
REMOTE_UNSUBSCRIBE_STATUSES = frozenset(
	{
		"ok",
		"failed",
		"skipped",
		"skipped_shared_instagram",
		"skipped_stale",
	}
)
SECRET_PAYLOAD_KEYS = (
	"access_token",
	"page_access_token",
	"user_access_token",
	"token",
	"api_key",
)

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


def _detail_from_error_body(data: Any) -> str | None:
	"""Extract a safe Connector error detail without secrets."""
	if isinstance(data, dict):
		detail = data.get("detail")
		if isinstance(detail, str) and detail.strip():
			return detail.strip()[:500]
		if isinstance(detail, list) and detail:
			# FastAPI 422 validation array — summarize first entry only.
			first = detail[0]
			if isinstance(first, dict):
				msg = str(first.get("msg") or first.get("message") or "").strip()
				loc = first.get("loc")
				if msg and loc is not None:
					return f"{msg} ({loc})"[:500]
				if msg:
					return msg[:500]
			return "request validation failed"
	return None


def _raise_for_status(
	status_code: int,
	*,
	context: str,
	response_json: Any = None,
) -> None:
	if status_code in (200, 201):
		return
	detail = _detail_from_error_body(response_json)
	suffix = f": {detail}" if detail else ""
	if status_code == 401:
		raise ConnectorAuthError(
			f"{context}: invalid or missing API key (HTTP 401){suffix}"
		)
	if status_code == 403:
		raise ConnectorForbiddenError(
			f"{context}: authorization failure (HTTP 403){suffix}"
		)
	if status_code == 404:
		raise ConnectorError(f"{context}: session not found (HTTP 404){suffix}")
	if status_code == 409:
		raise ConnectorConflictError(
			f"{context}: facebook page subscription unavailable (HTTP 409){suffix}"
		)
	if status_code == 422:
		raise ConnectorValidationError(
			f"{context}: request validation error (HTTP 422){suffix}"
		)
	if status_code == 429:
		raise ConnectorRateLimitError(f"{context}: rate limited (HTTP 429){suffix}")
	if status_code == 503:
		raise ConnectorServerError(
			f"{context}: unsafe or unavailable (HTTP 503){suffix}"
		)
	if 500 <= status_code <= 599:
		raise ConnectorServerError(f"{context}: server error (HTTP {status_code}){suffix}")
	raise ConnectorError(f"{context}: unexpected HTTP {status_code}{suffix}")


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


def _safe_response_json(response: Any) -> Any:
	try:
		if getattr(response, "content", None):
			return response.json()
	except Exception:
		return None
	return None


def _reject_secret_fields(data: dict[str, Any], *, context: str) -> None:
	for secret_key in SECRET_PAYLOAD_KEYS:
		if data.get(secret_key):
			raise ConnectorError(f"{context}: unexpected credential field")


def _optional_int(data: dict[str, Any], key: str) -> int | None:
	if key not in data or data.get(key) is None or data.get(key) == "":
		return None
	try:
		return int(data.get(key))
	except (TypeError, ValueError):
		return None


def normalize_pages_list_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector pages/list JSON. Never accepts tokens."""
	payload = _require_object(data, context=context)
	raw_pages = payload.get("pages")
	if raw_pages is None:
		raw_pages = []
	if not isinstance(raw_pages, list):
		raise ConnectorError(f"{context}: pages must be a list")

	pages: list[dict[str, Any]] = []
	for index, item in enumerate(raw_pages):
		item_ctx = f"{context}[{index}]"
		if not isinstance(item, dict):
			raise ConnectorError(f"{item_ctx}: page must be an object")
		_reject_secret_fields(item, context=item_ctx)
		page_id = _require_nonempty_str(item, "id", context=item_ctx)
		name = _require_nonempty_str(item, "name", context=item_ctx)
		tasks_raw = item.get("tasks")
		if tasks_raw is None:
			tasks_raw = []
		if not isinstance(tasks_raw, list):
			raise ConnectorError(f"{item_ctx}: tasks must be a list")
		tasks = [str(t or "").strip() for t in tasks_raw if str(t or "").strip()]
		pages.append({"id": page_id, "name": name, "tasks": tasks})

	return {"pages": pages}


def normalize_connection_item(item: Any, *, context: str) -> dict[str, Any]:
	"""Map one Connector connections inventory row. Never accepts tokens."""
	if not isinstance(item, dict):
		raise ConnectorError(f"{context}: connection must be an object")
	_reject_secret_fields(item, context=context)
	page_id = _require_nonempty_str(item, "page_id", context=context)
	page_name = _require_nonempty_str(item, "page_name", context=context)
	connection_status = (
		_optional_str(item, "connection_status") or "active"
	).strip().lower()
	if connection_status not in CONNECTION_STATUSES:
		raise ConnectorError(f"{context}: unsupported connection_status")
	webhook_status = (_optional_str(item, "webhook_status") or "unknown").strip().lower()
	if webhook_status not in WEBHOOK_STATUSES:
		webhook_status = "unknown"
	token_health = (_optional_str(item, "token_health") or "unknown").strip().lower()
	if token_health not in TOKEN_HEALTH_VALUES:
		token_health = "unknown"
	webhook_verified = _optional_bool(item, "webhook_verified")
	if webhook_verified is None:
		webhook_verified = False
	# Never treat unknown/unsubscribed/failed webhook as verified.
	if webhook_status != "subscribed":
		webhook_verified = False
	reconnection_required = bool(_optional_bool(item, "reconnection_required") or False)
	reasons_raw = item.get("reconnection_reasons")
	reasons: list[str] = []
	if isinstance(reasons_raw, list):
		reasons = [str(x or "").strip() for x in reasons_raw if str(x or "").strip()]
	remote_unsubscribe_status = _optional_str(item, "remote_unsubscribe_status")
	if remote_unsubscribe_status:
		remote_unsubscribe_status = remote_unsubscribe_status.strip().lower()
		if remote_unsubscribe_status not in REMOTE_UNSUBSCRIBE_STATUSES:
			remote_unsubscribe_status = None
	return {
		"page_id": page_id,
		"page_name": page_name,
		"connection_status": connection_status,
		"webhook_status": webhook_status,
		"webhook_verified": bool(webhook_verified),
		"token_health": token_health,
		"connected_at": _optional_int(item, "connected_at"),
		"updated_at": _optional_int(item, "updated_at"),
		"reconnection_required": reconnection_required,
		"reconnection_reasons": reasons,
		"remote_unsubscribe_status": remote_unsubscribe_status,
		"remote_unsubscribe_error": _optional_str(item, "remote_unsubscribe_error"),
		"remote_unsubscribe_at": _optional_int(item, "remote_unsubscribe_at"),
	}


def normalize_connections_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector pages/connections inventory JSON. Never accepts tokens."""
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	tenant_id = _require_nonempty_str(payload, "tenant_id", context=context)
	provider = (_require_nonempty_str(payload, "provider", context=context)).lower()
	if provider != PROVIDER_FACEBOOK:
		raise ConnectorError(f"{context}: unexpected provider")
	raw = payload.get("connections")
	if raw is None:
		raw = []
	if not isinstance(raw, list):
		raise ConnectorError(f"{context}: connections must be a list")
	connections = [
		normalize_connection_item(item, context=f"{context}[{index}]")
		for index, item in enumerate(raw)
	]
	return {
		"tenant_id": tenant_id,
		"provider": provider,
		"connections": connections,
	}


def normalize_page_disconnect_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector pages/disconnect JSON. Never accepts tokens."""
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	tenant_id = _require_nonempty_str(payload, "tenant_id", context=context)
	provider = (_require_nonempty_str(payload, "provider", context=context)).lower()
	if provider != PROVIDER_FACEBOOK:
		raise ConnectorError(f"{context}: unexpected provider")
	page_id = _require_nonempty_str(payload, "page_id", context=context)
	status = (_require_nonempty_str(payload, "status", context=context)).lower()
	if status not in CONNECTION_STATUSES:
		raise ConnectorError(f"{context}: unsupported status")
	webhook_unsubscribe = (
		_optional_str(payload, "webhook_unsubscribe") or ""
	).strip().lower() or None
	if webhook_unsubscribe and webhook_unsubscribe not in REMOTE_UNSUBSCRIBE_STATUSES:
		webhook_unsubscribe = "failed"
	profiles_deleted = _optional_int(payload, "profiles_deleted")
	if profiles_deleted is None:
		profiles_deleted = 0
	idempotent = bool(_optional_bool(payload, "idempotent") or False)
	instagram_protection = (
		_optional_str(payload, "instagram_protection") or "none"
	).strip().lower()
	return {
		"tenant_id": tenant_id,
		"provider": provider,
		"page_id": page_id,
		"status": status,
		"profiles_deleted": max(0, profiles_deleted),
		"webhook_unsubscribe": webhook_unsubscribe,
		"webhook_unsubscribe_error": _optional_str(payload, "webhook_unsubscribe_error"),
		"idempotent": idempotent,
		"instagram_protection": instagram_protection or "none",
	}


def _optional_count_object(raw: Any) -> dict[str, int]:
	"""Sanitize Connector deletion count maps (integers only)."""
	if not isinstance(raw, dict):
		return {}
	out: dict[str, int] = {}
	for key, value in raw.items():
		label = str(key or "").strip()
		if not label or len(label) > 64:
			continue
		try:
			out[label] = max(0, int(value))
		except (TypeError, ValueError):
			continue
	return out


def normalize_page_delete_preview_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector permanent-delete preview. Never accepts tokens in browser payloads."""
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	tenant_id = _require_nonempty_str(payload, "tenant_id", context=context)
	provider = (_require_nonempty_str(payload, "provider", context=context)).lower()
	if provider != PROVIDER_FACEBOOK:
		raise ConnectorError(f"{context}: unexpected provider")
	page_id = _require_nonempty_str(payload, "page_id", context=context)
	confirmation_token = _require_nonempty_str(
		payload, "confirmation_token", context=context
	)
	generation = _optional_str(payload, "generation") or _optional_str(
		payload, "connector_generation"
	)
	expires_in = _optional_int(payload, "expires_in")
	if expires_in is None:
		expires_in = _optional_int(payload, "confirmation_ttl_sec")
	if expires_in is None:
		expires_in = 900
	counts = _optional_count_object(
		payload.get("counts") or payload.get("deletion_counts") or {}
	)
	return {
		"tenant_id": tenant_id,
		"provider": provider,
		"page_id": page_id,
		"page_name": _optional_str(payload, "page_name"),
		"confirmation_token": confirmation_token,
		"generation": generation,
		"expires_in": max(1, min(int(expires_in), 3600)),
		"counts": counts,
		"lifecycle_status": _optional_str(payload, "lifecycle_status"),
	}


def normalize_page_delete_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector permanent-delete start response."""
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	tenant_id = _require_nonempty_str(payload, "tenant_id", context=context)
	provider = (_require_nonempty_str(payload, "provider", context=context)).lower()
	if provider != PROVIDER_FACEBOOK:
		raise ConnectorError(f"{context}: unexpected provider")
	page_id = _require_nonempty_str(payload, "page_id", context=context)
	deletion_operation_id = _require_nonempty_str(
		payload, "deletion_operation_id", context=context
	)
	lifecycle = (
		_optional_str(payload, "lifecycle_status") or "connector_purged"
	).strip().lower()
	if lifecycle not in DELETION_LIFECYCLE_STATUSES and lifecycle != "connector_purged":
		lifecycle = "connector_purged"
	return {
		"tenant_id": tenant_id,
		"provider": provider,
		"page_id": page_id,
		"deletion_operation_id": deletion_operation_id,
		"lifecycle_status": lifecycle,
		"generation": _optional_str(payload, "generation")
		or _optional_str(payload, "connector_generation"),
		"cross_system_complete": bool(
			_optional_bool(payload, "cross_system_complete") or False
		),
		"reconnect_allowed": bool(_optional_bool(payload, "reconnect_allowed") or False),
		"counts": _optional_count_object(
			payload.get("counts") or payload.get("deletion_counts") or {}
		),
	}


def normalize_page_delete_operation_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector deletion operation status (recovery)."""
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	tenant_id = _require_nonempty_str(payload, "tenant_id", context=context)
	provider = (_require_nonempty_str(payload, "provider", context=context)).lower()
	if provider != PROVIDER_FACEBOOK:
		raise ConnectorError(f"{context}: unexpected provider")
	page_id = _require_nonempty_str(payload, "page_id", context=context)
	deletion_operation_id = _require_nonempty_str(
		payload, "deletion_operation_id", context=context
	)
	lifecycle = (_optional_str(payload, "lifecycle_status") or "").strip().lower()
	return {
		"tenant_id": tenant_id,
		"provider": provider,
		"page_id": page_id,
		"deletion_operation_id": deletion_operation_id,
		"lifecycle_status": lifecycle,
		"generation": _optional_str(payload, "generation")
		or _optional_str(payload, "connector_generation"),
		"cross_system_complete": bool(
			_optional_bool(payload, "cross_system_complete") or False
		),
		"reconnect_allowed": bool(_optional_bool(payload, "reconnect_allowed") or False),
		"counts": _optional_count_object(
			payload.get("counts") or payload.get("deletion_counts") or {}
		),
	}


def normalize_page_connect_payload(data: Any, *, context: str) -> dict[str, Any]:
	"""Map Connector pages/connect JSON. Never accepts tokens.

	Webhook fields are optional for backward compatibility. Missing or malformed
	webhook fields never count as verified success.
	"""
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	tenant_id = _require_nonempty_str(payload, "tenant_id", context=context)
	provider = (_require_nonempty_str(payload, "provider", context=context)).lower()
	if provider != PROVIDER_FACEBOOK:
		raise ConnectorError(f"{context}: unexpected provider")
	page_id = _require_nonempty_str(payload, "page_id", context=context)
	page_name = _require_nonempty_str(payload, "page_name", context=context)

	credentials_connected = _optional_bool(payload, "credentials_connected")
	if credentials_connected is None:
		# Identity fields on HTTP 200 imply page credentials were persisted.
		credentials_connected = True

	webhook_status = (_optional_str(payload, "webhook_status") or "").strip().lower()
	webhook_verified = _optional_bool(payload, "webhook_verified")
	if webhook_verified is None:
		webhook_verified = False
	subscribed_fields = [
		str(item).strip().lower()
		for item in _optional_str_list(payload, "subscribed_fields")
		if str(item or "").strip()
	]
	webhook_error = _optional_str(payload, "webhook_error")
	profiles_reopened = _optional_int(payload, "profiles_reopened")
	if profiles_reopened is None:
		profiles_reopened = 0

	return {
		"tenant_id": tenant_id,
		"provider": provider,
		"page_id": page_id,
		"page_name": page_name,
		"credentials_connected": bool(credentials_connected),
		"webhook_status": webhook_status,
		"webhook_verified": bool(webhook_verified),
		"subscribed_fields": subscribed_fields,
		"webhook_error": webhook_error,
		"profiles_reopened": max(0, profiles_reopened),
	}


def page_has_messaging_task(tasks: list[str] | None) -> bool:
	for task in tasks or []:
		if str(task).strip().upper() == MESSAGING_TASK:
			return True
	return False


def is_webhook_fully_verified(connected: dict[str, Any] | None) -> bool:
	"""True only when Connector reports subscribed messages verification."""
	if not isinstance(connected, dict):
		return False
	if not connected.get("credentials_connected"):
		return False
	if connected.get("webhook_verified") is not True:
		return False
	status = str(connected.get("webhook_status") or "").strip().lower()
	if status != "subscribed":
		return False
	fields = connected.get("subscribed_fields") or []
	return any(str(f).strip().lower() == "messages" for f in fields)


def normalize_webhook_status_for_ui(connected: dict[str, Any] | None) -> str:
	"""Map Connector webhook fields to a safe UI status (never invent success)."""
	if not isinstance(connected, dict):
		return "verification_pending"
	if is_webhook_fully_verified(connected):
		return "subscribed"
	status = str(connected.get("webhook_status") or "").strip().lower()
	if status == "failed" or connected.get("webhook_error"):
		return "failed"
	if status and status != "subscribed":
		return status
	return "verification_pending"


class FacebookOAuthConnector:
	"""Typed client for confirmed Facebook OAuth and page-connection routes."""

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
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code, context="prepare_facebook_oauth", response_json=data
		)
		return normalize_prepare_payload(data or {}, context="prepare_facebook_oauth")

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
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="get_facebook_authorization",
			response_json=data,
		)
		return normalize_authorization_payload(
			data or {}, context="get_facebook_authorization"
		)

	def list_pages(self, *, facebook_user_id: str) -> dict[str, Any]:
		"""POST pages/list — pages for the stored Facebook user token."""
		facebook_user_id = (facebook_user_id or "").strip()
		if not facebook_user_id:
			raise ConnectorError("list_facebook_pages: facebook_user_id is required")

		response = self.client.request(
			"POST",
			PAGES_LIST_PATH,
			json_body={"facebook_user_id": facebook_user_id},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code, context="list_facebook_pages", response_json=data
		)
		return normalize_pages_list_payload(data or {}, context="list_facebook_pages")

	def connect_page(
		self, *, facebook_user_id: str, page_id: str
	) -> dict[str, Any]:
		"""POST pages/connect — persist page credentials (webhook not verified)."""
		facebook_user_id = (facebook_user_id or "").strip()
		page_id = (page_id or "").strip()
		if not facebook_user_id:
			raise ConnectorError("connect_facebook_page: facebook_user_id is required")
		if not page_id:
			raise ConnectorError("connect_facebook_page: page_id is required")

		response = self.client.request(
			"POST",
			PAGES_CONNECT_PATH,
			json_body={
				"facebook_user_id": facebook_user_id,
				"page_id": page_id,
			},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code, context="connect_facebook_page", response_json=data
		)
		return normalize_page_connect_payload(
			data or {}, context="connect_facebook_page"
		)

	def list_connections(self) -> dict[str, Any]:
		"""GET pages/connections — local-first inventory (no Graph calls)."""
		response = self.client.request("GET", PAGES_CONNECTIONS_PATH)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="list_facebook_connections",
			response_json=data,
		)
		return normalize_connections_payload(
			data or {}, context="list_facebook_connections"
		)

	def disconnect_page(self, *, page_id: str) -> dict[str, Any]:
		"""POST pages/disconnect — revoke page credentials for this tenant."""
		page_id = (page_id or "").strip()
		if not page_id:
			raise ConnectorError("disconnect_facebook_page: page_id is required")

		response = self.client.request(
			"POST",
			PAGES_DISCONNECT_PATH,
			json_body={"page_id": page_id},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="disconnect_facebook_page",
			response_json=data,
		)
		return normalize_page_disconnect_payload(
			data or {}, context="disconnect_facebook_page"
		)

	def preview_page_delete(self, *, page_id: str) -> dict[str, Any]:
		"""POST pages/delete/preview — counts + short-lived confirmation token."""
		page_id = (page_id or "").strip()
		if not page_id:
			raise ConnectorError("preview_facebook_page_delete: page_id is required")
		response = self.client.request(
			"POST",
			PAGES_DELETE_PREVIEW_PATH,
			json_body={"page_id": page_id},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="preview_facebook_page_delete",
			response_json=data,
		)
		return normalize_page_delete_preview_payload(
			data or {}, context="preview_facebook_page_delete"
		)

	def delete_page(
		self, *, page_id: str, confirmation_token: str
	) -> dict[str, Any]:
		"""POST pages/delete — permanent Connector purge (confirm + token)."""
		page_id = (page_id or "").strip()
		token = (confirmation_token or "").strip()
		if not page_id:
			raise ConnectorError("delete_facebook_page: page_id is required")
		if not token:
			raise ConnectorError("delete_facebook_page: confirmation_token is required")
		response = self.client.request(
			"POST",
			PAGES_DELETE_PATH,
			json_body={
				"page_id": page_id,
				"confirm": True,
				"confirmation_token": token,
			},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="delete_facebook_page",
			response_json=data,
		)
		return normalize_page_delete_payload(
			data or {}, context="delete_facebook_page"
		)

	def get_page_delete_operation(
		self,
		*,
		page_id: str | None = None,
		deletion_operation_id: str | None = None,
	) -> dict[str, Any]:
		"""GET pages/delete/operation — recover Connector deletion state."""
		page_id = (page_id or "").strip() or None
		op_id = (deletion_operation_id or "").strip() or None
		if not page_id and not op_id:
			raise ConnectorError(
				"get_facebook_page_delete_operation: page_id or deletion_operation_id required"
			)
		params: dict[str, str] = {}
		if page_id:
			params["page_id"] = page_id
		if op_id:
			params["deletion_operation_id"] = op_id
		response = self.client.request(
			"GET",
			PAGES_DELETE_OPERATION_PATH,
			params=params,
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="get_facebook_page_delete_operation",
			response_json=data,
		)
		return normalize_page_delete_operation_payload(
			data or {}, context="get_facebook_page_delete_operation"
		)

	def complete_page_delete(self, *, deletion_operation_id: str) -> dict[str, Any]:
		"""POST pages/delete/complete — acknowledge ERPNext local purge done."""
		op_id = (deletion_operation_id or "").strip()
		if not op_id:
			raise ConnectorError(
				"complete_facebook_page_delete: deletion_operation_id is required"
			)
		response = self.client.request(
			"POST",
			PAGES_DELETE_COMPLETE_PATH,
			json_body={"deletion_operation_id": op_id, "confirm": True},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="complete_facebook_page_delete",
			response_json=data,
		)
		return normalize_page_delete_operation_payload(
			data or {}, context="complete_facebook_page_delete"
		)
