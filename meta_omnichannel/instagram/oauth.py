"""Instagram OAuth and account-connection Connector operations.

Confirmed Connector routes (public base includes ``/api``):

- ``POST /api/auth/instagram/prepare``
- ``GET /api/auth/instagram/authorization``
- ``POST /api/instagram/accounts/list``
- ``POST /api/instagram/accounts/connect``
- ``GET /api/instagram/accounts/connections``

``flow_mode`` and the tenant return URL are Connector-controlled.
Uses shared ``ConnectorClient`` only. Never logs API keys or access tokens.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from meta_omnichannel.facebook_messenger.oauth import (
	AUTHORIZATION_STATUSES,
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	FLOW_MODE_LEGACY,
	SECRET_PAYLOAD_KEYS,
	_optional_bool,
	_optional_str,
	_optional_str_list,
	_parse_expires_in,
	_raise_for_status,
	_reject_secret_fields,
	_require_nonempty_str,
	_require_object,
	_safe_response_json,
	is_approved_meta_login_url,
)
from meta_omnichannel.meta_connectors.client import ConnectorClient
from meta_omnichannel.meta_connectors.errors import ConnectorError

PREPARE_PATH = "/api/auth/instagram/prepare"
AUTHORIZATION_PATH = "/api/auth/instagram/authorization"
ACCOUNTS_LIST_PATH = "/api/instagram/accounts/list"
ACCOUNTS_CONNECT_PATH = "/api/instagram/accounts/connect"
ACCOUNTS_CONNECTIONS_PATH = "/api/instagram/accounts/connections"

PROVIDER_INSTAGRAM = "instagram"
ACCOUNT_CONNECTION_NOT_CONNECTED = "not_connected"

CONNECTION_STATUSES = frozenset({"active", "revoked", "paused"})
WEBHOOK_STATUSES = frozenset({"unknown", "unsubscribed", "failed", "subscribed"})
TOKEN_HEALTH_VALUES = frozenset({"unknown", "missing", "expired", "unhealthy", "healthy"})

# Instagram Login authorize hosts (Unified Login may also use Facebook dialog).
APPROVED_INSTAGRAM_LOGIN_HOSTS = frozenset(
	{
		"www.instagram.com",
		"instagram.com",
	}
)
_INSTAGRAM_OAUTH_AUTHORIZE_PATH = re.compile(
	r"^/oauth/authorize/?$",
	re.IGNORECASE,
)

REQUIRED_COMMERCIAL_PERMISSIONS = frozenset(
	{
		"instagram_basic",
		"instagram_manage_messages",
	}
)


def is_approved_instagram_login_url(url: str | None) -> bool:
	"""True when URL is a safe HTTPS Meta/Instagram OAuth authorize URL."""
	if is_approved_meta_login_url(url):
		return True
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
	if host not in APPROVED_INSTAGRAM_LOGIN_HOSTS:
		return False
	path = parsed.path or ""
	return bool(_INSTAGRAM_OAUTH_AUTHORIZE_PATH.match(path))


def normalize_instagram_prepare_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	session_id = _require_nonempty_str(payload, "session_id", context=context)
	login_url = _require_nonempty_str(payload, "login_url", context=context)
	flow_mode = (_optional_str(payload, "flow_mode") or "").strip().lower()
	if not flow_mode:
		raise ConnectorError(f"{context}: missing flow_mode")
	expires_in = _parse_expires_in(payload, context=context)
	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"session_id": session_id,
		"login_url": login_url,
		"expires_in": expires_in,
		"flow_mode": flow_mode,
		"configuration_id": _optional_str(payload, "configuration_id"),
		"redirect_uri": _optional_str(payload, "redirect_uri"),
		"provider": (_optional_str(payload, "provider") or PROVIDER_INSTAGRAM).lower(),
		"authorization_complete": False,
		"commercial_onboarding_ready": False,
		"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
	}


def normalize_instagram_authorization_payload(
	data: Any, *, context: str
) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	session_id = _require_nonempty_str(payload, "session_id", context=context)
	status = (_optional_str(payload, "status") or "").lower()
	if status not in AUTHORIZATION_STATUSES:
		raise ConnectorError(f"{context}: unsupported status")

	authorization_complete = _optional_bool(payload, "authorization_complete")
	if authorization_complete is None:
		authorization_complete = status == "authorized"

	commercial_ready = _optional_bool(payload, "commercial_onboarding_ready")
	if commercial_ready is None:
		commercial_ready = False

	has_access_token = _optional_bool(payload, "has_access_token")
	if has_access_token is None:
		has_access_token = False

	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"provider": (_optional_str(payload, "provider") or PROVIDER_INSTAGRAM).lower(),
		"session_id": session_id,
		"flow_mode": _optional_str(payload, "flow_mode"),
		"status": status,
		"authorization_complete": bool(authorization_complete),
		"commercial_onboarding_ready": bool(commercial_ready),
		"granted_permissions": _optional_str_list(payload, "granted_permissions"),
		"missing_required_permissions": _optional_str_list(
			payload, "missing_required_permissions"
		),
		"missing_onboarding_permissions": _optional_str_list(
			payload, "missing_onboarding_permissions"
		),
		"has_access_token": bool(has_access_token),
		"token_type_label": _optional_str(payload, "token_type_label"),
		"token_expires_at": _optional_str(payload, "token_expires_at"),
		"error_code": _optional_str(payload, "error_code"),
		"expires_at": _optional_str(payload, "expires_at"),
		"completed_at": _optional_str(payload, "completed_at"),
		"account_connection_status": ACCOUNT_CONNECTION_NOT_CONNECTED,
	}


def _normalize_account_row(row: Any, *, context: str) -> dict[str, Any] | None:
	if not isinstance(row, dict):
		return None
	_reject_secret_fields(row, context=context)
	account_id = (
		_optional_str(row, "account_id")
		or _optional_str(row, "id")
		or _optional_str(row, "instagram_account_id")
	)
	if not account_id:
		return None
	username = _optional_str(row, "username") or _optional_str(row, "ig_username")
	display = (
		_optional_str(row, "name")
		or _optional_str(row, "account_name")
		or username
		or account_id
	)
	return {
		"account_id": account_id,
		"username": username,
		"name": display,
		"account_type": _optional_str(row, "account_type"),
	}


def normalize_instagram_accounts_list_payload(
	data: Any, *, context: str
) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	raw_accounts = payload.get("accounts") or payload.get("items") or []
	if not isinstance(raw_accounts, list):
		raise ConnectorError(f"{context}: accounts must be a list")
	accounts: list[dict[str, Any]] = []
	for idx, row in enumerate(raw_accounts):
		normalized = _normalize_account_row(row, context=f"{context}.accounts[{idx}]")
		if normalized:
			accounts.append(normalized)
	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"provider": (_optional_str(payload, "provider") or PROVIDER_INSTAGRAM).lower(),
		"session_id": _optional_str(payload, "session_id"),
		"accounts": accounts,
	}


def _normalize_webhook_status(raw: Any) -> str:
	status = str(raw or "unknown").strip().lower()
	return status if status in WEBHOOK_STATUSES else "unknown"


def _normalize_token_health(raw: Any) -> str:
	value = str(raw or "unknown").strip().lower()
	return value if value in TOKEN_HEALTH_VALUES else "unknown"


def normalize_instagram_connect_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	account_id = (
		_require_nonempty_str(payload, "account_id", context=context)
		if payload.get("account_id")
		else _require_nonempty_str(payload, "id", context=context)
	)
	connection_status = (
		_optional_str(payload, "connection_status") or "active"
	).strip().lower()
	if connection_status not in CONNECTION_STATUSES:
		raise ConnectorError(f"{context}: unsupported connection_status")
	messaging_delivery = (
		_optional_str(payload, "messaging_delivery") or "not_verified_in_connect"
	).strip().lower()
	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"provider": (_optional_str(payload, "provider") or PROVIDER_INSTAGRAM).lower(),
		"account_id": account_id,
		"username": _optional_str(payload, "username"),
		"name": _optional_str(payload, "name") or _optional_str(payload, "account_name"),
		"connection_status": connection_status,
		"webhook_status": _normalize_webhook_status(payload.get("webhook_status")),
		"webhook_verified": bool(_optional_bool(payload, "webhook_verified") or False),
		"token_health": _normalize_token_health(payload.get("token_health")),
		"messaging_delivery": messaging_delivery,
		"credentials_connected": connection_status == "active",
		"webhook_error": _optional_str(payload, "webhook_error"),
		"subscribed_fields": _optional_str_list(payload, "subscribed_fields"),
	}


def normalize_instagram_connections_payload(
	data: Any, *, context: str
) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_secret_fields(payload, context=context)
	raw = payload.get("connections") or payload.get("accounts") or []
	if not isinstance(raw, list):
		raise ConnectorError(f"{context}: connections must be a list")
	connections: list[dict[str, Any]] = []
	for idx, row in enumerate(raw):
		if not isinstance(row, dict):
			continue
		_reject_secret_fields(row, context=f"{context}.connections[{idx}]")
		account_id = (
			_optional_str(row, "account_id")
			or _optional_str(row, "id")
			or _optional_str(row, "instagram_account_id")
		)
		if not account_id:
			continue
		status = (_optional_str(row, "connection_status") or "active").strip().lower()
		if status not in CONNECTION_STATUSES:
			status = "active"
		username = _optional_str(row, "username")
		connections.append(
			{
				"account_id": account_id,
				"username": username,
				"name": _optional_str(row, "name")
				or _optional_str(row, "account_name")
				or username
				or account_id,
				"connection_status": status,
				"webhook_status": _normalize_webhook_status(row.get("webhook_status")),
				"webhook_verified": bool(_optional_bool(row, "webhook_verified") or False),
				"token_health": _normalize_token_health(row.get("token_health")),
				"connected_at": row.get("connected_at"),
				"updated_at": row.get("updated_at"),
			}
		)
	return {
		"tenant_id": _optional_str(payload, "tenant_id"),
		"provider": (_optional_str(payload, "provider") or PROVIDER_INSTAGRAM).lower(),
		"connections": connections,
	}


def is_instagram_webhook_fully_verified(connected: dict[str, Any] | None) -> bool:
	"""True only when Connector reports an explicitly subscribed webhook."""
	if not isinstance(connected, dict):
		return False
	status = str(connected.get("webhook_status") or "").strip().lower()
	if status == "subscribed":
		return True
	# Fail closed: webhook_verified alone without subscribed is not enough.
	return False


class InstagramOAuthConnector:
	"""Typed client for Instagram OAuth and account-connection routes."""

	def __init__(self, client: ConnectorClient | None = None) -> None:
		if client is None:
			from meta_omnichannel.meta_connectors.factory import get_connector_client

			client = get_connector_client()
		self.client = client

	def prepare(self) -> dict[str, Any]:
		response = self.client.request("POST", PREPARE_PATH, json_body={})
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code, context="prepare_instagram_oauth", response_json=data
		)
		return normalize_instagram_prepare_payload(
			data or {}, context="prepare_instagram_oauth"
		)

	def get_authorization(self, *, session_id: str) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		if not session_id:
			raise ConnectorError("get_instagram_authorization: session_id is required")
		response = self.client.request(
			"GET",
			AUTHORIZATION_PATH,
			params={"session_id": session_id},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="get_instagram_authorization",
			response_json=data,
		)
		return normalize_instagram_authorization_payload(
			data or {}, context="get_instagram_authorization"
		)

	def list_accounts(self, *, session_id: str) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		if not session_id:
			raise ConnectorError("list_instagram_accounts: session_id is required")
		response = self.client.request(
			"POST",
			ACCOUNTS_LIST_PATH,
			json_body={"session_id": session_id},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code, context="list_instagram_accounts", response_json=data
		)
		return normalize_instagram_accounts_list_payload(
			data or {}, context="list_instagram_accounts"
		)

	def connect_account(self, *, session_id: str, account_id: str) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		account_id = (account_id or "").strip()
		if not session_id or not account_id:
			raise ConnectorError(
				"connect_instagram_account: session_id and account_id are required"
			)
		response = self.client.request(
			"POST",
			ACCOUNTS_CONNECT_PATH,
			json_body={"session_id": session_id, "account_id": account_id},
		)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="connect_instagram_account",
			response_json=data,
		)
		return normalize_instagram_connect_payload(
			data or {}, context="connect_instagram_account"
		)

	def list_connections(self) -> dict[str, Any]:
		response = self.client.request("GET", ACCOUNTS_CONNECTIONS_PATH)
		data = _safe_response_json(response)
		_raise_for_status(
			response.status_code,
			context="list_instagram_connections",
			response_json=data,
		)
		return normalize_instagram_connections_payload(
			data or {}, context="list_instagram_connections"
		)
