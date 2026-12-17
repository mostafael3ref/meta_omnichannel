"""WhatsApp phone discovery, confirmation, and read-only inventory (Phase 3.6.4).

Server-side only. No disconnect/delete in this phase. Messaging remains gated.
"""

from __future__ import annotations

import secrets
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from meta_omnichannel.meta_connectors.client import (
	DEFAULT_CONNECT_TIMEOUT,
	DEFAULT_READ_TIMEOUT,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorConflictError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
	ConnectorValidationError,
)
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.facebook_pages import (
	LOCK_ACQUIRED,
	LOCK_BUSY,
	_decode_connect_lock_value,
)
from meta_omnichannel.onboarding.service import _settings_tenant_id
from meta_omnichannel.onboarding.whatsapp_oauth import _get_bound_owner
from meta_omnichannel.whatsapp.channel import (
	PROVIDER as CHANNEL_PROVIDER,
	_ensure_whatsapp_channel,
)
from meta_omnichannel.whatsapp.commercial_oauth import (
	PROVIDER_WHATSAPP,
	WHATSAPP_SIGNUP_SESSION_TTL_SEC,
	WhatsAppCommercialSignupConnector,
	WhatsAppFeatureOffError,
	WhatsAppSignupConflictError,
	connection_success_criteria_met,
	normalize_whatsapp_confirm_payload,
	validate_registration_pin,
)

SELECTION_CACHE_PREFIX = "omnichannel_wa_phone_select:"
RECONCILE_CACHE_PREFIX = "omnichannel_wa_phone_reconcile:"
CONNECT_LOCK_PREFIX = "omnichannel_wa_phone_connect_lock:"
SELECTION_TTL_SEC = min(300, WHATSAPP_SIGNUP_SESSION_TTL_SEC)
CONNECTOR_HTTP_BUDGET_SEC = float(DEFAULT_CONNECT_TIMEOUT) + float(DEFAULT_READ_TIMEOUT)
CONNECT_LOCK_TTL_SEC = max(120, int(CONNECTOR_HTTP_BUDGET_SEC) + 60)

_RELEASE_CONNECT_LOCK_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
	return redis.call('del', KEYS[1])
end
return 0
"""

PHASE_SELECT = "select_or_confirm_phone"
PHASE_EMPTY = "empty_phone_list"
PHASE_CONNECTED = "whatsapp_connected_successfully"
PHASE_PIN = "provide_registration_pin"
PHASE_WEBHOOK_FAILED = "webhook_verification_failed"
PHASE_FAILED = "connection_failed"
PHASE_NOT_READY = "authorization_not_ready"
PHASE_BUSY = "connection_in_progress"
PHASE_RECOVERY = "connection_recovery_required"

LOCK_UNAVAILABLE = "unavailable"


def _public_error(
	*,
	error: str,
	error_code: str,
	phase: str | None = None,
	extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
	out: dict[str, Any] = {
		"ok": False,
		"error": error,
		"error_code": error_code,
		"provider": PROVIDER_WHATSAPP,
		"messaging_delivery_tested": False,
		"messaging_available": False,
	}
	if phase:
		out["phase"] = phase
	if extra:
		out.update(extra)
	return out


def _selection_cache_key(token: str) -> str:
	return f"{SELECTION_CACHE_PREFIX}{token}"


def _reconcile_cache_key(token: str) -> str:
	return f"{RECONCILE_CACHE_PREFIX}{token}"


def _new_token() -> str:
	return secrets.token_urlsafe(32)


def _store_selection(payload: dict[str, Any], *, ttl: int = SELECTION_TTL_SEC) -> str:
	token = str(payload.get("selection_token") or "").strip() or _new_token()
	payload = {**payload, "selection_token": token}
	frappe.cache().set_value(
		_selection_cache_key(token),
		payload,
		expires_in_sec=max(1, ttl),
	)
	return token


def _load_selection(token: str) -> dict[str, Any] | None:
	token = (token or "").strip()
	if not token:
		return None
	raw = frappe.cache().get_value(_selection_cache_key(token))
	return raw if isinstance(raw, dict) else None


def _store_reconcile(payload: dict[str, Any], *, ttl: int = SELECTION_TTL_SEC) -> str:
	token = str(payload.get("reconcile_token") or "").strip() or _new_token()
	payload = {**payload, "reconcile_token": token}
	frappe.cache().set_value(
		_reconcile_cache_key(token),
		payload,
		expires_in_sec=max(1, ttl),
	)
	return token


def _load_reconcile(token: str) -> dict[str, Any] | None:
	token = (token or "").strip()
	if not token:
		return None
	raw = frappe.cache().get_value(_reconcile_cache_key(token))
	return raw if isinstance(raw, dict) else None


def _delete_reconcile(token: str) -> None:
	token = (token or "").strip()
	if token:
		frappe.cache().delete_value(_reconcile_cache_key(token))


def _connect_lock_key(tenant_id: str, phone_number_id: str) -> str:
	return f"{CONNECT_LOCK_PREFIX}{tenant_id}:{phone_number_id}"


def _acquire_connect_lock(tenant_id: str, phone_number_id: str) -> tuple[str | None, str]:
	logical = _connect_lock_key(tenant_id, phone_number_id)
	token = secrets.token_hex(16)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		acquired = cache.set(raw_key, token, nx=True, ex=CONNECT_LOCK_TTL_SEC)
		if acquired is True or acquired == 1:
			return token, LOCK_ACQUIRED
		return None, LOCK_BUSY
	except Exception:
		return None, LOCK_UNAVAILABLE


def _release_connect_lock(
	tenant_id: str, phone_number_id: str, token: str | None
) -> None:
	if not token:
		return
	logical = _connect_lock_key(tenant_id, phone_number_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		cache.eval(_RELEASE_CONNECT_LOCK_IF_OWNER, 1, raw_key, token)
	except Exception:
		pass


def _owns_connect_lock(
	tenant_id: str, phone_number_id: str, token: str | None
) -> bool:
	if not token or not tenant_id or not phone_number_id:
		return False
	logical = _connect_lock_key(tenant_id, phone_number_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		return _decode_connect_lock_value(cache.get(raw_key)) == str(token)
	except Exception:
		return False


def _local_channel_for_phone(phone_number_id: str):
	phone_number_id = (phone_number_id or "").strip()
	if not phone_number_id:
		return None
	return frappe.db.get_value(
		"Omnichannel Channel",
		{"provider": CHANNEL_PROVIDER, "external_account_id": phone_number_id},
		[
			"name",
			"channel_name",
			"external_account_name",
			"status",
			"is_enabled",
			"external_account_id",
		],
		as_dict=True,
	)


def _assert_session_ready(session_id: str) -> dict[str, Any]:
	owner = _get_bound_owner(session_id)
	if not owner:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=_("Unknown or expired WhatsApp signup session"),
			error_code="session_not_bound",
		)
	if owner["user"] != frappe.session.user:
		frappe.throw(
			_("WhatsApp signup session belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or owner["tenant_id"] != tenant_id:
		frappe.throw(
			_("WhatsApp signup session tenant does not match this site"),
			frappe.ValidationError,
		)

	try:
		auth = WhatsAppCommercialSignupConnector().get_status(session_id=session_id)
	except WhatsAppFeatureOffError as exc:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=exc.message,
			error_code="feature_not_enabled",
		)
	except ConnectorError as exc:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=exc.message,
			error_code="connector_error",
		)

	if str(auth.get("status") or "") != "authorized" or not auth.get(
		"authorization_complete"
	):
		return _public_error(
			phase=PHASE_NOT_READY,
			error=_("WhatsApp authorization is not complete."),
			error_code="authorization_incomplete",
			extra={"status": auth.get("status")},
		)
	if not auth.get("connection_executable"):
		return _public_error(
			phase=PHASE_NOT_READY,
			error=_("WhatsApp connection is not executable for this session."),
			error_code="connection_not_executable",
		)
	return {"ok": True, "tenant_id": tenant_id, "authorization": auth}


def _build_connect_result(
	*,
	selection_token: str,
	tenant_id: str,
	phone_number_id: str,
	connected: dict[str, Any],
	channel_name: str,
	already_linked: bool,
) -> dict[str, Any]:
	ok = connection_success_criteria_met(connected)
	return {
		"ok": ok,
		"phase": PHASE_CONNECTED if ok else PHASE_FAILED,
		"provider": PROVIDER_WHATSAPP,
		"tenant_id": tenant_id,
		"selection_token": selection_token,
		"phone_number_id": phone_number_id,
		"waba_id": connected.get("waba_id"),
		"display_phone_number": connected.get("display_phone_number"),
		"verified_name": connected.get("verified_name"),
		"channel": channel_name,
		"already_linked": already_linked,
		"connection_status": connected.get("connection_status"),
		"authorization_complete": connected.get("authorization_complete"),
		"phone_registered": connected.get("phone_registered"),
		"webhook_verified": connected.get("webhook_verified"),
		"webhook_status": connected.get("webhook_status"),
		"registration_status": connected.get("registration_status"),
		"duplicate": connected.get("duplicate"),
		"messaging_delivery_tested": False,
		"messaging_available": False,
		"message": (
			_("WhatsApp phone connected. Messaging remains gated until messaging APIs are wired.")
			if ok
			else _("WhatsApp connection criteria were not fully met.")
		),
	}


@frappe.whitelist(methods=["POST"])
def discover_whatsapp_phones(session_id: str | None = None) -> dict:
	"""List session-bound WhatsApp phones for explicit selection."""
	ensure_omnichannel_admin()
	session_id = (session_id or "").strip()
	if not session_id:
		return _public_error(
			error=_("session_id is required"),
			error_code="session_required",
			phase=PHASE_NOT_READY,
		)

	ready = _assert_session_ready(session_id)
	if not ready.get("ok"):
		return ready
	tenant_id = ready["tenant_id"]

	try:
		listed = WhatsAppCommercialSignupConnector().list_phones(session_id=session_id)
	except WhatsAppFeatureOffError as exc:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=exc.message,
			error_code="feature_not_enabled",
		)
	except ConnectorConflictError as exc:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=exc.message,
			error_code=getattr(exc, "error_code", None) or "invalid_session",
		)
	except ConnectorError as exc:
		return _public_error(
			phase=PHASE_FAILED,
			error=exc.message,
			error_code="phone_list_failed",
			extra={"retryable": True},
		)

	if str(listed.get("tenant_id") or "").strip() not in {"", tenant_id}:
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
		)

	phones = list(listed.get("phones") or [])
	selection_token = _store_selection(
		{
			"session_id": session_id,
			"user": frappe.session.user,
			"tenant_id": tenant_id,
			"waba_id": listed.get("waba_id")
			or (ready.get("authorization") or {}).get("waba_id"),
			"eligible_phone_number_ids": [p["phone_number_id"] for p in phones],
			"phones": phones,
		}
	)
	if not phones:
		return {
			"ok": True,
			"phase": PHASE_EMPTY,
			"provider": PROVIDER_WHATSAPP,
			"selection_token": selection_token,
			"session_id": session_id,
			"phones": [],
			"count": 0,
			"message": _(
				"No WhatsApp phone numbers were returned for this authorization."
			),
			"require_explicit_confirmation": True,
			"messaging_delivery_tested": False,
		}
	return {
		"ok": True,
		"phase": PHASE_SELECT,
		"provider": PROVIDER_WHATSAPP,
		"selection_token": selection_token,
		"session_id": session_id,
		"phones": phones,
		"count": len(phones),
		"waba_id": listed.get("waba_id"),
		"message": _(
			"Select a WhatsApp phone number to connect. Confirmation is required "
			"even when only one phone is listed."
		),
		"require_explicit_confirmation": True,
		"messaging_delivery_tested": False,
	}


@frappe.whitelist(methods=["POST"])
def confirm_whatsapp_phone(
	selection_token: str | None = None,
	phone_number_id: str | None = None,
	registration_pin: str | None = None,
) -> dict:
	"""Confirm one WhatsApp phone and reconcile local Channel after Connector success."""
	ensure_omnichannel_admin()
	selection_token = (selection_token or "").strip()
	phone_number_id = (phone_number_id or "").strip()
	# Never log registration_pin.
	pin_provided = bool((registration_pin or "").strip())

	if not selection_token or not phone_number_id:
		return _public_error(
			error=_("selection_token and phone_number_id are required"),
			error_code="confirmation_required",
		)

	selection = _load_selection(selection_token)
	if not selection:
		return _public_error(
			error=_("Phone selection expired. Discover phones again."),
			error_code="selection_expired",
			extra={"retryable": True},
		)
	if selection.get("user") != frappe.session.user:
		frappe.throw(
			_("WhatsApp phone selection belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or selection.get("tenant_id") != tenant_id:
		frappe.throw(
			_("WhatsApp phone selection tenant does not match this site"),
			frappe.ValidationError,
		)

	eligible = set(selection.get("eligible_phone_number_ids") or [])
	if phone_number_id not in eligible:
		return _public_error(
			error=_("Selected WhatsApp phone is not in the authorized discovery set."),
			error_code="unauthorized_phone",
			extra={"selection_token": selection_token},
		)

	session_id = str(selection.get("session_id") or "").strip()
	ready = _assert_session_ready(session_id)
	if not ready.get("ok"):
		return ready

	phone_meta = None
	for row in selection.get("phones") or []:
		if str(row.get("phone_number_id") or "") == phone_number_id:
			phone_meta = row
			break

	validated_pin: str | None = None
	if pin_provided:
		try:
			validated_pin = validate_registration_pin(registration_pin)
		except ConnectorValidationError as exc:
			return _public_error(
				phase=PHASE_PIN,
				error=exc.message,
				error_code="invalid_registration_pin",
				extra={
					"action": "provide_registration_pin",
					"selection_token": selection_token,
					"phone_number_id": phone_number_id,
				},
			)

	lock_token, lock_status = _acquire_connect_lock(tenant_id, phone_number_id)
	if lock_status == LOCK_BUSY:
		return _public_error(
			phase=PHASE_BUSY,
			error=_("A connection attempt for this WhatsApp phone is already in progress."),
			error_code="connection_in_progress",
			extra={
				"selection_token": selection_token,
				"phone_number_id": phone_number_id,
				"retryable": True,
			},
		)
	if lock_status != LOCK_ACQUIRED or not lock_token:
		return _public_error(
			error=_(
				"Could not start WhatsApp connection because the lock service is unavailable."
			),
			error_code="connection_lock_unavailable",
			extra={
				"selection_token": selection_token,
				"phone_number_id": phone_number_id,
				"retryable": True,
			},
		)

	try:
		existing = _local_channel_for_phone(phone_number_id)
		already_linked = bool(existing)
		try:
			connected = WhatsAppCommercialSignupConnector().confirm(
				session_id=session_id,
				phone_number_id=phone_number_id,
				registration_pin=validated_pin,
			)
			connected = normalize_whatsapp_confirm_payload(
				connected, context="confirm_whatsapp_phone"
			)
		except WhatsAppSignupConflictError as exc:
			if exc.error_code == "phone_registration_required" or exc.action == (
				"provide_registration_pin"
			):
				return _public_error(
					phase=PHASE_PIN,
					error=_(
						"A six-digit Cloud API registration PIN is required "
						"(Meta two-step verification)."
					),
					error_code="phone_registration_required",
					extra={
						"action": "provide_registration_pin",
						"selection_token": selection_token,
						"phone_number_id": phone_number_id,
						"session_id": session_id,
						"registration_state": (exc.detail or {}).get(
							"registration_state"
						),
					},
				)
			if exc.error_code == "phone_ownership_conflict":
				return _public_error(
					phase=PHASE_FAILED,
					error=exc.message,
					error_code="ownership_conflict",
					extra={
						"selection_token": selection_token,
						"phone_number_id": phone_number_id,
					},
				)
			if exc.error_code == "connection_in_progress":
				return _public_error(
					phase=PHASE_BUSY,
					error=exc.message,
					error_code="connection_in_progress",
					extra={
						"selection_token": selection_token,
						"phone_number_id": phone_number_id,
						"retryable": True,
					},
				)
			return _public_error(
				phase=PHASE_FAILED,
				error=exc.message,
				error_code=exc.error_code or "confirm_conflict",
				extra={
					"selection_token": selection_token,
					"phone_number_id": phone_number_id,
					"action": exc.action,
					"retryable": exc.error_code
					in {
						"phone_registration_failed",
						"connection_recovery_required",
						"phone_registration_unknown",
					},
				},
			)
		except ConnectorForbiddenError as exc:
			return _public_error(
				phase=PHASE_NOT_READY,
				error=exc.message,
				error_code="unauthorized_or_not_ready",
				extra={"selection_token": selection_token, "phone_number_id": phone_number_id},
			)
		except ConnectorServerError as exc:
			code = "webhook_or_connector_unavailable"
			phase = PHASE_RECOVERY
			msg = exc.message.lower()
			if "registration" in msg:
				code = "phone_registration_failed"
				phase = PHASE_PIN
			return _public_error(
				phase=phase,
				error=exc.message,
				error_code=code,
				extra={
					"selection_token": selection_token,
					"phone_number_id": phone_number_id,
					"retryable": True,
					"action": "provide_registration_pin"
					if phase == PHASE_PIN
					else None,
				},
			)
		except ConnectorError as exc:
			return _public_error(
				phase=PHASE_FAILED,
				error=exc.message,
				error_code="account_connect_failed",
				extra={
					"selection_token": selection_token,
					"phone_number_id": phone_number_id,
					"retryable": True,
				},
			)
		finally:
			validated_pin = None
			registration_pin = None

		if str(connected.get("phone_number_id") or "").strip() != phone_number_id:
			return _public_error(
				error=_("Connector returned a different phone than selected."),
				error_code="phone_id_mismatch",
				extra={"selection_token": selection_token},
			)
		if str(connected.get("provider") or "").strip().lower() != PROVIDER_WHATSAPP:
			return _public_error(
				error=_("Connector returned an unexpected provider."),
				error_code="provider_mismatch",
				extra={"selection_token": selection_token},
			)

		if not connection_success_criteria_met(connected):
			reconcile_token = _store_reconcile(
				{
					"user": frappe.session.user,
					"tenant_id": tenant_id,
					"phone_number_id": phone_number_id,
					"session_id": session_id,
					"selection_token": selection_token,
					"connector_confirmed": False,
					"connected": connected,
					"awaiting_criteria": True,
				}
			)
			return {
				"ok": False,
				"phase": PHASE_WEBHOOK_FAILED
				if not connected.get("webhook_verified")
				else PHASE_FAILED,
				"error": _(
					"WhatsApp credentials were not fully verified "
					"(authorization, registration, webhook, and connected status required)."
				),
				"error_code": "connection_criteria_not_met",
				"reconcile_token": reconcile_token,
				"selection_token": selection_token,
				"phone_number_id": phone_number_id,
				"connection_status": connected.get("connection_status"),
				"webhook_verified": connected.get("webhook_verified"),
				"phone_registered": connected.get("phone_registered"),
				"authorization_complete": connected.get("authorization_complete"),
				"messaging_delivery_tested": False,
				"retryable": True,
			}

		if not _owns_connect_lock(tenant_id, phone_number_id, lock_token):
			return _public_error(
				error=_("Connection lock ownership was lost before local Channel write."),
				error_code="lock_ownership_lost",
				extra={
					"selection_token": selection_token,
					"phone_number_id": phone_number_id,
					"retryable": True,
				},
			)

		display = (
			str(connected.get("display_phone_number") or "").strip()
			or str((phone_meta or {}).get("display_phone_number") or "").strip()
			or None
		)
		verified_name = (
			str(connected.get("verified_name") or "").strip()
			or str((phone_meta or {}).get("verified_name") or "").strip()
			or None
		)

		try:
			channel_name = _ensure_whatsapp_channel(
				phone_number_id,
				display_phone_number=display,
				verified_name=verified_name,
				waba_id=connected.get("waba_id") or selection.get("waba_id"),
				registration_status=connected.get("registration_status"),
				webhook_status=connected.get("webhook_status"),
				reactivate=True,
			)
			frappe.db.commit()
		except Exception as exc:
			reconcile_token = _store_reconcile(
				{
					"user": frappe.session.user,
					"tenant_id": tenant_id,
					"phone_number_id": phone_number_id,
					"display_phone_number": display,
					"verified_name": verified_name,
					"session_id": session_id,
					"selection_token": selection_token,
					"connector_confirmed": True,
					"connected": connected,
				}
			)
			return {
				"ok": False,
				"phase": PHASE_FAILED,
				"error": _(
					"WhatsApp credentials were saved on the Connector, but the local "
					"Channel could not be created. Retry channel creation. "
					"Remote WABA was not disconnected."
				),
				"error_code": "channel_create_failed",
				"reconcile_token": reconcile_token,
				"selection_token": selection_token,
				"phone_number_id": phone_number_id,
				"credentials_connected": True,
				"messaging_delivery_tested": False,
				"retryable": True,
				"already_linked": already_linked,
				"detail": str(exc)[:300],
			}

		return _build_connect_result(
			selection_token=selection_token,
			tenant_id=tenant_id,
			phone_number_id=phone_number_id,
			connected=connected,
			channel_name=channel_name,
			already_linked=already_linked,
		)
	finally:
		_release_connect_lock(tenant_id, phone_number_id, lock_token)


@frappe.whitelist(methods=["POST"])
def retry_whatsapp_phone_channel(reconcile_token: str | None = None) -> dict:
	"""Complete local Channel creation after Connector confirm succeeded."""
	ensure_omnichannel_admin()
	reconcile_token = (reconcile_token or "").strip()
	if not reconcile_token:
		return _public_error(
			error=_("reconcile_token is required"),
			error_code="reconcile_required",
		)
	payload = _load_reconcile(reconcile_token)
	if not payload or not payload.get("connector_confirmed"):
		return _public_error(
			error=_("Reconcile context expired or invalid."),
			error_code="reconcile_expired",
		)
	if payload.get("user") != frappe.session.user:
		frappe.throw(
			_("WhatsApp reconcile belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or payload.get("tenant_id") != tenant_id:
		frappe.throw(
			_("WhatsApp reconcile tenant does not match this site"),
			frappe.ValidationError,
		)
	if payload.get("awaiting_criteria"):
		return _public_error(
			phase=PHASE_WEBHOOK_FAILED,
			error=_("Connection criteria are still incomplete before Channel activation."),
			error_code="connection_criteria_not_met",
			extra={"reconcile_token": reconcile_token, "retryable": True},
		)

	phone_number_id = str(payload.get("phone_number_id") or "").strip()
	connected = payload.get("connected") or {}
	if not phone_number_id:
		return _public_error(
			error=_("Reconcile context is missing phone_number_id."),
			error_code="reconcile_invalid",
		)

	existing = _local_channel_for_phone(phone_number_id)
	if existing:
		_delete_reconcile(reconcile_token)
		out = _build_connect_result(
			selection_token=str(payload.get("selection_token") or ""),
			tenant_id=tenant_id,
			phone_number_id=phone_number_id,
			connected=connected,
			channel_name=existing.name,
			already_linked=True,
		)
		out["reconciled"] = True
		return out

	try:
		channel_name = _ensure_whatsapp_channel(
			phone_number_id,
			display_phone_number=payload.get("display_phone_number"),
			verified_name=payload.get("verified_name"),
			waba_id=connected.get("waba_id"),
			registration_status=connected.get("registration_status"),
			webhook_status=connected.get("webhook_status"),
			reactivate=True,
		)
		frappe.db.commit()
	except Exception as exc:
		return _public_error(
			error=_("Could not create the Omnichannel Channel. Try again."),
			error_code="channel_create_failed",
			extra={
				"reconcile_token": reconcile_token,
				"retryable": True,
				"detail": str(exc)[:300],
			},
		)

	_delete_reconcile(reconcile_token)
	out = _build_connect_result(
		selection_token=str(payload.get("selection_token") or ""),
		tenant_id=tenant_id,
		phone_number_id=phone_number_id,
		connected=connected,
		channel_name=channel_name,
		already_linked=False,
	)
	out["reconciled"] = True
	return out


@frappe.whitelist()
def list_whatsapp_connections() -> dict:
	"""Read-only WhatsApp Connected Accounts inventory."""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	try:
		inventory = WhatsAppCommercialSignupConnector().list_connections()
	except WhatsAppFeatureOffError as exc:
		return {
			"ok": False,
			"read_only": True,
			"provider": PROVIDER_WHATSAPP,
			"error": _(
				"WhatsApp commercial connections inventory is not enabled on the Connector."
			),
			"error_code": "feature_not_enabled",
			"connections": [],
			"count": 0,
			"manage_actions_enabled": False,
			"detail": exc.message,
		}
	except ConnectorError as exc:
		return {
			"ok": False,
			"read_only": True,
			"provider": PROVIDER_WHATSAPP,
			"error": exc.message,
			"error_code": "inventory_unreachable",
			"connections": [],
			"count": 0,
			"manage_actions_enabled": False,
		}

	if str(inventory.get("tenant_id") or "").strip() not in {"", tenant_id}:
		return {
			"ok": False,
			"read_only": True,
			"provider": PROVIDER_WHATSAPP,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"connections": [],
			"count": 0,
			"manage_actions_enabled": False,
		}

	rows = []
	for row in inventory.get("connections") or []:
		phone_number_id = str(row.get("phone_number_id") or "").strip()
		channel = _local_channel_for_phone(phone_number_id) if phone_number_id else None
		rows.append(
			{
				"provider": "whatsapp",
				"waba_id": row.get("waba_id"),
				"phone_number_id": phone_number_id,
				"display_phone_number": row.get("display_phone_number"),
				"verified_name": row.get("verified_name"),
				"connection_status": row.get("connection_status"),
				"registration_status": row.get("registration_status"),
				"webhook_status": row.get("webhook_status"),
				"webhook_verified": bool(row.get("webhook_verified")),
				"token_health": row.get("token_health") or "unknown",
				"connected_at": row.get("connected_at"),
				"reconnection_required": bool(row.get("reconnection_required")),
				"reconnection_reasons": row.get("reconnection_reasons") or [],
				"can_disconnect": False,
				"can_reconnect": False,
				"can_delete_account": False,
				"channel": (
					{
						"name": channel.name,
						"status": channel.status,
						"is_enabled": bool(cint(channel.is_enabled)),
					}
					if channel
					else None
				),
			}
		)
	return {
		"ok": True,
		"read_only": True,
		"provider": PROVIDER_WHATSAPP,
		"connections": rows,
		"count": len(rows),
		"manage_actions_enabled": False,
		"messaging_available": False,
		"message": _(
			"WhatsApp Connected Accounts are read-only in this phase. "
			"Disconnect, reconnect, and permanent delete are not available yet. "
			"Messaging remains gated."
		),
	}
