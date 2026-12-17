"""WhatsApp commercial Embedded Signup Connector client (Phase 3.6.4).

Confirmed Connector routes (public base includes ``/api``):

- ``POST /api/whatsapp/commercial/signup/prepare``
- ``GET /api/whatsapp/commercial/signup/status``
- ``GET /api/whatsapp/commercial/signup/phones``
- ``POST /api/whatsapp/commercial/signup/cancel``
- ``POST /api/whatsapp/commercial/signup/confirm``
- ``GET /api/whatsapp/commercial/connections``

Feature flag OFF → HTTP 404 on all commercial routes.
Never logs API keys, access tokens, or registration PINs.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from meta_omnichannel.facebook_messenger.oauth import (
	SECRET_PAYLOAD_KEYS,
	_optional_bool,
	_optional_str,
	_optional_str_list,
	_require_nonempty_str,
	_require_object,
	_safe_response_json,
)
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
from meta_omnichannel.utils.constants import ALLOWED_CONNECTOR_HOSTS

PREPARE_PATH = "/api/whatsapp/commercial/signup/prepare"
STATUS_PATH = "/api/whatsapp/commercial/signup/status"
PHONES_PATH = "/api/whatsapp/commercial/signup/phones"
CANCEL_PATH = "/api/whatsapp/commercial/signup/cancel"
CONFIRM_PATH = "/api/whatsapp/commercial/signup/confirm"
CONNECTIONS_PATH = "/api/whatsapp/commercial/connections"
LAUNCHER_PATH = "/api/whatsapp/commercial/signup/launcher"

PROVIDER_WHATSAPP = "whatsapp"
FLOW_COMMERCIAL = "commercial_embedded_signup"
FLOW_MODE_ERPNEXT_RETURN = "erpnext_return"

# Signup session TTL from Connector contract (not FB OAuth 600s).
WHATSAPP_SIGNUP_SESSION_TTL_SEC = 900
WHATSAPP_LAUNCHER_TICKET_TTL_SEC = 600

SIGNUP_STATUSES = frozenset(
	{
		"pending",
		"launcher_ready",
		"launcher_pending",
		"authorizing",
		"authorized",
		"cancelled",
		"expired",
		"failed",
		"processing",
		"completed",
	}
)

CONNECTION_STATUSES = frozenset({"connected", "disconnected"})
TOKEN_HEALTH_VALUES = frozenset({"present", "missing", "expired", "unknown"})

_LAUNCHER_PATH_RE = re.compile(
	r"^/api/whatsapp/commercial/signup/launcher/?$",
	re.IGNORECASE,
)
_REGISTRATION_PIN_RE = re.compile(r"^\d{6}$")

WHATSAPP_SECRET_KEYS = SECRET_PAYLOAD_KEYS + (
	"registration_pin",
	"launcher_proof",
	"ticket",
	"code",
	"authorization_code",
)


class WhatsAppFeatureOffError(ConnectorError):
	"""Commercial WhatsApp feature flag is OFF (HTTP 404)."""

	def __init__(self, message: str = "WhatsApp commercial signup is not enabled") -> None:
		super().__init__(message, connection_status="Not Available")
		self.error_code = "feature_not_enabled"


class WhatsAppSignupConflictError(ConnectorConflictError):
	"""409 with structured Connector detail (PIN required, ownership, etc.)."""

	def __init__(
		self,
		message: str,
		*,
		error_code: str | None = None,
		action: str | None = None,
		detail: dict[str, Any] | None = None,
	) -> None:
		super().__init__(message)
		self.error_code = error_code
		self.action = action
		self.detail = detail or {}


def is_approved_whatsapp_launcher_url(url: str | None) -> bool:
	"""True when URL is HTTPS Connector launcher on an allowlisted host."""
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
	if host not in ALLOWED_CONNECTOR_HOSTS:
		return False
	path = parsed.path or ""
	if not _LAUNCHER_PATH_RE.match(path):
		return False
	# Ticket must be present as a query param (opaque; not validated further).
	query = parsed.query or ""
	return "ticket=" in query.lower()


def validate_registration_pin(pin: str | None) -> str:
	text = (pin or "").strip()
	if not _REGISTRATION_PIN_RE.match(text):
		raise ConnectorValidationError(
			"Registration PIN must be exactly six numeric digits"
		)
	return text


def _reject_whatsapp_secrets(data: dict[str, Any], *, context: str) -> None:
	for secret_key in WHATSAPP_SECRET_KEYS:
		if data.get(secret_key):
			raise ConnectorError(f"{context}: unexpected credential field")


def _detail_payload(response_json: Any) -> dict[str, Any] | str | None:
	if not isinstance(response_json, dict):
		return None
	detail = response_json.get("detail")
	if isinstance(detail, dict):
		return detail
	if isinstance(detail, str) and detail.strip():
		return detail.strip()
	return None


def _safe_detail_message(detail: dict[str, Any] | str | None) -> str | None:
	if isinstance(detail, str) and detail.strip():
		return detail.strip()[:500]
	if isinstance(detail, dict):
		msg = str(detail.get("message") or detail.get("error") or "").strip()
		code = str(detail.get("error_code") or "").strip()
		if msg and code:
			return f"{msg} ({code})"[:500]
		if msg:
			return msg[:500]
		if code:
			return code[:500]
	return None


def _raise_for_whatsapp_status(
	status_code: int,
	*,
	context: str,
	response_json: Any = None,
	feature_off_on_404: bool = False,
) -> None:
	if status_code in (200, 201):
		return
	detail = _detail_payload(response_json)
	msg = _safe_detail_message(detail)
	suffix = f": {msg}" if msg else ""

	if status_code == 401:
		raise ConnectorAuthError(
			f"{context}: invalid or missing API key (HTTP 401){suffix}"
		)
	if status_code == 403:
		raise ConnectorForbiddenError(
			f"{context}: authorization failure (HTTP 403){suffix}"
		)
	if status_code == 404:
		if feature_off_on_404:
			raise WhatsAppFeatureOffError(
				f"{context}: WhatsApp commercial signup is not enabled (HTTP 404)"
			)
		raise ConnectorError(f"{context}: not found (HTTP 404){suffix}")
	if status_code == 409:
		if isinstance(detail, dict):
			error_code = str(detail.get("error_code") or "").strip() or None
			action = str(detail.get("action") or "").strip() or None
			raise WhatsAppSignupConflictError(
				f"{context}: conflict (HTTP 409){suffix}",
				error_code=error_code,
				action=action,
				detail={
					k: v
					for k, v in detail.items()
					if k
					not in {
						"registration_pin",
						"access_token",
						"api_key",
						"code",
						"launcher_proof",
						"ticket",
					}
				},
			)
		raise ConnectorConflictError(f"{context}: conflict (HTTP 409){suffix}")
	if status_code == 410:
		raise ConnectorError(
			f"{context}: session expired (HTTP 410){suffix}",
			connection_status="Expired",
		)
	if status_code == 422:
		raise ConnectorValidationError(
			f"{context}: request validation error (HTTP 422){suffix}"
		)
	if status_code == 429:
		raise ConnectorRateLimitError(f"{context}: rate limited (HTTP 429){suffix}")
	if status_code == 503:
		raise ConnectorServerError(
			f"{context}: unavailable (HTTP 503){suffix}"
		)
	if 500 <= status_code <= 599:
		raise ConnectorServerError(
			f"{context}: server error (HTTP {status_code}){suffix}"
		)
	raise ConnectorError(f"{context}: unexpected HTTP {status_code}{suffix}")


def _parse_expires_in(
	data: dict[str, Any], *, context: str, default: int, cap: int
) -> int:
	raw = data.get("expires_in")
	if raw is None or raw == "":
		return default
	try:
		value = int(raw)
	except (TypeError, ValueError) as exc:
		raise ConnectorError(f"{context}: invalid expires_in") from exc
	if value <= 0:
		raise ConnectorError(f"{context}: invalid expires_in")
	return min(value, cap)


def normalize_whatsapp_prepare_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_whatsapp_secrets(payload, context=context)
	session_id = _require_nonempty_str(payload, "session_id", context=context)
	launcher_url = _require_nonempty_str(payload, "launcher_url", context=context)
	flow = (_optional_str(payload, "flow") or FLOW_COMMERCIAL).strip().lower()
	status = (_optional_str(payload, "status") or "launcher_pending").strip().lower()
	return {
		"provider": (_optional_str(payload, "provider") or PROVIDER_WHATSAPP).lower(),
		"flow": flow,
		"session_id": session_id,
		"tenant_id": _optional_str(payload, "tenant_id"),
		"launcher_url": launcher_url,
		"return_url": _optional_str(payload, "return_url"),
		"expires_in": _parse_expires_in(
			payload,
			context=context,
			default=WHATSAPP_SIGNUP_SESSION_TTL_SEC,
			cap=WHATSAPP_SIGNUP_SESSION_TTL_SEC,
		),
		"ticket_expires_in": _parse_expires_in(
			{"expires_in": payload.get("ticket_expires_in")},
			context=f"{context}.ticket_expires_in",
			default=WHATSAPP_LAUNCHER_TICKET_TTL_SEC,
			cap=WHATSAPP_LAUNCHER_TICKET_TTL_SEC,
		)
		if payload.get("ticket_expires_in") not in (None, "")
		else WHATSAPP_LAUNCHER_TICKET_TTL_SEC,
		"app_id": _optional_str(payload, "app_id"),
		"configuration_id": _optional_str(payload, "configuration_id"),
		"embedded_signup_version": _optional_str(payload, "embedded_signup_version"),
		"session_info_version": _optional_str(payload, "session_info_version"),
		"response_type": _optional_str(payload, "response_type"),
		"status": status,
		"requires_explicit_phone_confirmation": bool(
			_optional_bool(payload, "requires_explicit_phone_confirmation")
			if _optional_bool(payload, "requires_explicit_phone_confirmation") is not None
			else True
		),
		"multi_phone_confirmations_supported": bool(
			_optional_bool(payload, "multi_phone_confirmations_supported")
			if _optional_bool(payload, "multi_phone_confirmations_supported") is not None
			else True
		),
		"authorization_complete": False,
	}


def normalize_whatsapp_status_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_whatsapp_secrets(payload, context=context)
	session_id = _require_nonempty_str(payload, "session_id", context=context)
	status = (_optional_str(payload, "status") or "").strip().lower()
	if status and status not in SIGNUP_STATUSES:
		raise ConnectorError(f"{context}: unsupported status")
	authorization_complete = _optional_bool(payload, "authorization_complete")
	if authorization_complete is None:
		authorization_complete = status == "authorized"
	connection_executable = _optional_bool(payload, "connection_executable")
	if connection_executable is None:
		connection_executable = bool(authorization_complete)
	return {
		"provider": (_optional_str(payload, "provider") or PROVIDER_WHATSAPP).lower(),
		"flow": _optional_str(payload, "flow") or FLOW_COMMERCIAL,
		"session_id": session_id,
		"tenant_id": _optional_str(payload, "tenant_id"),
		"status": status or "pending",
		"flow_mode": _optional_str(payload, "flow_mode"),
		"error_code": _optional_str(payload, "error_code"),
		"authorization_complete": bool(authorization_complete),
		"waba_id": _optional_str(payload, "waba_id"),
		"requires_explicit_phone_confirmation": bool(
			_optional_bool(payload, "requires_explicit_phone_confirmation")
			if _optional_bool(payload, "requires_explicit_phone_confirmation") is not None
			else True
		),
		"connection_executable": bool(connection_executable),
		"multi_phone_confirmations_supported": bool(
			_optional_bool(payload, "multi_phone_confirmations_supported")
			if _optional_bool(payload, "multi_phone_confirmations_supported") is not None
			else True
		),
		"expires_at": payload.get("expires_at"),
		"return_url": _optional_str(payload, "return_url"),
	}


def _normalize_phone_row(row: Any, *, context: str) -> dict[str, Any] | None:
	if not isinstance(row, dict):
		return None
	_reject_whatsapp_secrets(row, context=context)
	phone_number_id = (
		_optional_str(row, "phone_number_id")
		or _optional_str(row, "id")
	)
	if not phone_number_id:
		return None
	connection_status = (_optional_str(row, "connection_status") or "").strip().lower()
	if connection_status and connection_status not in CONNECTION_STATUSES:
		connection_status = "disconnected"
	return {
		"phone_number_id": phone_number_id,
		"display_phone_number": _optional_str(row, "display_phone_number"),
		"verified_name": _optional_str(row, "verified_name")
		or _optional_str(row, "name"),
		"waba_id": _optional_str(row, "waba_id"),
		"registration_status": _optional_str(row, "registration_status")
		or _optional_str(row, "registration_state"),
		"connection_status": connection_status or None,
		"webhook_status": _optional_str(row, "webhook_status"),
		"webhook_verified": bool(_optional_bool(row, "webhook_verified") or False),
		"phone_registered": _optional_bool(row, "phone_registered"),
	}


def normalize_whatsapp_phones_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_whatsapp_secrets(payload, context=context)
	raw = payload.get("phones")
	if raw is None:
		raw = payload.get("items")
	if raw is None:
		raw = []
	if not isinstance(raw, list):
		raise ConnectorError(f"{context}: phones must be a list")
	phones: list[dict[str, Any]] = []
	for idx, row in enumerate(raw):
		normalized = _normalize_phone_row(row, context=f"{context}.phones[{idx}]")
		if normalized:
			phones.append(normalized)
	return {
		"provider": (_optional_str(payload, "provider") or PROVIDER_WHATSAPP).lower(),
		"session_id": _optional_str(payload, "session_id"),
		"tenant_id": _optional_str(payload, "tenant_id"),
		"waba_id": _optional_str(payload, "waba_id"),
		"phones": phones,
		"count": len(phones),
	}


def connection_success_criteria_met(connected: dict[str, Any] | None) -> bool:
	if not isinstance(connected, dict):
		return False
	return (
		bool(connected.get("authorization_complete"))
		and bool(connected.get("phone_registered"))
		and bool(connected.get("webhook_verified"))
		and str(connected.get("connection_status") or "").strip().lower() == "connected"
	)


def normalize_whatsapp_confirm_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_whatsapp_secrets(payload, context=context)
	phone_number_id = _require_nonempty_str(payload, "phone_number_id", context=context)
	connection_status = (
		_optional_str(payload, "connection_status") or ""
	).strip().lower()
	if connection_status and connection_status not in CONNECTION_STATUSES:
		raise ConnectorError(f"{context}: unsupported connection_status")
	return {
		"provider": (_optional_str(payload, "provider") or PROVIDER_WHATSAPP).lower(),
		"session_id": _optional_str(payload, "session_id"),
		"phone_number_id": phone_number_id,
		"waba_id": _optional_str(payload, "waba_id"),
		"display_phone_number": _optional_str(payload, "display_phone_number"),
		"verified_name": _optional_str(payload, "verified_name"),
		"authorization_complete": bool(
			_optional_bool(payload, "authorization_complete") or False
		),
		"phone_registered": bool(_optional_bool(payload, "phone_registered") or False),
		"webhook_verified": bool(_optional_bool(payload, "webhook_verified") or False),
		"connection_status": connection_status or "disconnected",
		"messaging_delivery_tested": False,
		"duplicate": bool(_optional_bool(payload, "duplicate") or False),
		"registration_status": _optional_str(payload, "registration_status"),
		"webhook_status": _optional_str(payload, "webhook_status"),
		"attempt_id": _optional_str(payload, "attempt_id"),
		"tenant_id": _optional_str(payload, "tenant_id"),
	}


def normalize_whatsapp_connections_payload(
	data: Any, *, context: str
) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_whatsapp_secrets(payload, context=context)
	raw = payload.get("connections")
	if raw is None:
		raw = []
	if not isinstance(raw, list):
		raise ConnectorError(f"{context}: connections must be a list")
	connections: list[dict[str, Any]] = []
	for idx, row in enumerate(raw):
		if not isinstance(row, dict):
			continue
		_reject_whatsapp_secrets(row, context=f"{context}.connections[{idx}]")
		phone_number_id = _optional_str(row, "phone_number_id")
		if not phone_number_id:
			continue
		status = (_optional_str(row, "connection_status") or "connected").strip().lower()
		if status not in CONNECTION_STATUSES:
			status = "connected"
		token_health = (_optional_str(row, "token_health") or "unknown").strip().lower()
		if token_health not in TOKEN_HEALTH_VALUES:
			token_health = "unknown"
		connections.append(
			{
				"waba_id": _optional_str(row, "waba_id"),
				"phone_number_id": phone_number_id,
				"display_phone_number": _optional_str(row, "display_phone_number"),
				"verified_name": _optional_str(row, "verified_name"),
				"connection_status": status,
				"registration_status": _optional_str(row, "registration_status"),
				"webhook_status": _optional_str(row, "webhook_status"),
				"webhook_verified": bool(
					_optional_bool(row, "webhook_verified") or False
				),
				"token_health": token_health,
				"connected_at": row.get("connected_at"),
				"reconnection_required": bool(
					_optional_bool(row, "reconnection_required") or False
				),
				"reconnection_reasons": _optional_str_list(row, "reconnection_reasons"),
			}
		)
	return {
		"provider": (_optional_str(payload, "provider") or PROVIDER_WHATSAPP).lower(),
		"tenant_id": _optional_str(payload, "tenant_id"),
		"connections": connections,
		"count": len(connections),
	}


def normalize_whatsapp_cancel_payload(data: Any, *, context: str) -> dict[str, Any]:
	payload = _require_object(data, context=context)
	_reject_whatsapp_secrets(payload, context=context)
	return {
		"provider": (_optional_str(payload, "provider") or PROVIDER_WHATSAPP).lower(),
		"session_id": _require_nonempty_str(payload, "session_id", context=context),
		"status": (_optional_str(payload, "status") or "cancelled").strip().lower(),
		"error_code": _optional_str(payload, "error_code") or "signup_cancelled",
	}


class WhatsAppCommercialSignupConnector:
	"""Typed client for WhatsApp commercial Embedded Signup routes."""

	def __init__(self, client: ConnectorClient | None = None) -> None:
		if client is None:
			from meta_omnichannel.meta_connectors.factory import get_connector_client

			client = get_connector_client()
		self.client = client

	def prepare(self) -> dict[str, Any]:
		response = self.client.request("POST", PREPARE_PATH, json_body={})
		data = _safe_response_json(response)
		_raise_for_whatsapp_status(
			response.status_code,
			context="prepare_whatsapp_commercial_signup",
			response_json=data,
			feature_off_on_404=True,
		)
		return normalize_whatsapp_prepare_payload(
			data or {}, context="prepare_whatsapp_commercial_signup"
		)

	def get_status(self, *, session_id: str) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		if not session_id:
			raise ConnectorError("get_whatsapp_signup_status: session_id is required")
		response = self.client.request(
			"GET", STATUS_PATH, params={"session_id": session_id}
		)
		data = _safe_response_json(response)
		_raise_for_whatsapp_status(
			response.status_code,
			context="get_whatsapp_signup_status",
			response_json=data,
			feature_off_on_404=True,
		)
		return normalize_whatsapp_status_payload(
			data or {}, context="get_whatsapp_signup_status"
		)

	def list_phones(self, *, session_id: str) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		if not session_id:
			raise ConnectorError("list_whatsapp_signup_phones: session_id is required")
		response = self.client.request(
			"GET", PHONES_PATH, params={"session_id": session_id}
		)
		data = _safe_response_json(response)
		_raise_for_whatsapp_status(
			response.status_code,
			context="list_whatsapp_signup_phones",
			response_json=data,
			feature_off_on_404=True,
		)
		return normalize_whatsapp_phones_payload(
			data or {}, context="list_whatsapp_signup_phones"
		)

	def cancel(self, *, session_id: str) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		if not session_id:
			raise ConnectorError("cancel_whatsapp_signup: session_id is required")
		response = self.client.request(
			"POST", CANCEL_PATH, json_body={"session_id": session_id}
		)
		data = _safe_response_json(response)
		_raise_for_whatsapp_status(
			response.status_code,
			context="cancel_whatsapp_signup",
			response_json=data,
			feature_off_on_404=True,
		)
		return normalize_whatsapp_cancel_payload(
			data or {}, context="cancel_whatsapp_signup"
		)

	def confirm(
		self,
		*,
		session_id: str,
		phone_number_id: str,
		registration_pin: str | None = None,
	) -> dict[str, Any]:
		session_id = (session_id or "").strip()
		phone_number_id = (phone_number_id or "").strip()
		if not session_id or not phone_number_id:
			raise ConnectorError(
				"confirm_whatsapp_signup: session_id and phone_number_id are required"
			)
		body: dict[str, Any] = {
			"session_id": session_id,
			"phone_number_id": phone_number_id,
		}
		if registration_pin is not None and str(registration_pin).strip():
			body["registration_pin"] = validate_registration_pin(registration_pin)
		try:
			response = self.client.request("POST", CONFIRM_PATH, json_body=body)
			data = _safe_response_json(response)
			_raise_for_whatsapp_status(
				response.status_code,
				context="confirm_whatsapp_signup",
				response_json=data,
				feature_off_on_404=True,
			)
			return normalize_whatsapp_confirm_payload(
				data or {}, context="confirm_whatsapp_signup"
			)
		finally:
			# Scrub PIN from local body reference ASAP.
			body.pop("registration_pin", None)

	def list_connections(self) -> dict[str, Any]:
		response = self.client.request("GET", CONNECTIONS_PATH)
		data = _safe_response_json(response)
		_raise_for_whatsapp_status(
			response.status_code,
			context="list_whatsapp_connections",
			response_json=data,
			feature_off_on_404=True,
		)
		return normalize_whatsapp_connections_payload(
			data or {}, context="list_whatsapp_connections"
		)
