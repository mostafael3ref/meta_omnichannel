"""Instagram account discovery, connection, and read-only inventory (Phase 3.5).

Server-side only. No disconnect/reconnect/delete in this phase.
"""

from __future__ import annotations

import secrets
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from meta_omnichannel.facebook_messenger.oauth import (
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
)
from meta_omnichannel.instagram.oauth import (
	PROVIDER_INSTAGRAM,
	InstagramOAuthConnector,
	is_instagram_webhook_fully_verified,
	normalize_instagram_connect_payload,
)
from meta_omnichannel.instagram.sync import (
	PROVIDER as CHANNEL_PROVIDER,
	_ensure_instagram_channel,
)
from meta_omnichannel.meta_connectors.client import (
	DEFAULT_CONNECT_TIMEOUT,
	DEFAULT_READ_TIMEOUT,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorConflictError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
)
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.facebook_pages import (
	LOCK_ACQUIRED,
	LOCK_BUSY,
	_decode_connect_lock_value,
)
from meta_omnichannel.onboarding.instagram_oauth import _get_bound_owner
from meta_omnichannel.onboarding.service import _settings_tenant_id

SELECTION_CACHE_PREFIX = "omnichannel_ig_account_select:"
RECONCILE_CACHE_PREFIX = "omnichannel_ig_account_reconcile:"
CONNECT_LOCK_PREFIX = "omnichannel_ig_account_connect_lock:"
SELECTION_TTL_SEC = min(300, CONNECTOR_OAUTH_SESSION_TTL_SEC)
CONNECTOR_HTTP_BUDGET_SEC = float(DEFAULT_CONNECT_TIMEOUT) + float(DEFAULT_READ_TIMEOUT)
CONNECT_LOCK_TTL_SEC = max(120, int(CONNECTOR_HTTP_BUDGET_SEC) + 60)

_RELEASE_CONNECT_LOCK_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
	return redis.call('del', KEYS[1])
end
return 0
"""

PHASE_SELECT = "select_or_confirm_account"
PHASE_EMPTY = "empty_account_list"
PHASE_CONNECTED = "instagram_connected_successfully"
PHASE_WEBHOOK_FAILED = "webhook_verification_failed"
PHASE_FAILED = "connection_failed"
PHASE_NOT_READY = "authorization_not_ready"
PHASE_BUSY = "connection_in_progress"
PHASE_PERMISSIONS = "missing_required_permissions"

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
		"provider": PROVIDER_INSTAGRAM,
		"messaging_delivery_tested": False,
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


def _connect_lock_key(tenant_id: str, account_id: str) -> str:
	return f"{CONNECT_LOCK_PREFIX}{tenant_id}:{account_id}"


def _acquire_connect_lock(tenant_id: str, account_id: str) -> tuple[str | None, str]:
	logical = _connect_lock_key(tenant_id, account_id)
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


def _release_connect_lock(tenant_id: str, account_id: str, token: str | None) -> None:
	if not token:
		return
	logical = _connect_lock_key(tenant_id, account_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		cache.eval(_RELEASE_CONNECT_LOCK_IF_OWNER, 1, raw_key, token)
	except Exception:
		pass


def _owns_connect_lock(tenant_id: str, account_id: str, token: str | None) -> bool:
	if not token or not tenant_id or not account_id:
		return False
	logical = _connect_lock_key(tenant_id, account_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		return _decode_connect_lock_value(cache.get(raw_key)) == str(token)
	except Exception:
		return False


def _local_channel_for_account(account_id: str):
	account_id = (account_id or "").strip()
	if not account_id:
		return None
	return frappe.db.get_value(
		"Omnichannel Channel",
		{"provider": CHANNEL_PROVIDER, "external_account_id": account_id},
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
			error=_("Unknown or expired Instagram OAuth session"),
			error_code="session_not_bound",
		)
	if owner["user"] != frappe.session.user:
		frappe.throw(
			_("Instagram OAuth session belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or owner["tenant_id"] != tenant_id:
		frappe.throw(
			_("Instagram OAuth session tenant does not match this site"),
			frappe.ValidationError,
		)

	try:
		auth = InstagramOAuthConnector().get_authorization(session_id=session_id)
	except ConnectorError as exc:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=exc.message,
			error_code="connector_error",
		)

	flow_mode = str(auth.get("flow_mode") or "").strip().lower()
	if flow_mode and flow_mode != FLOW_MODE_ERPNEXT_RETURN:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=_("Instagram OAuth session is not an ERPNext return flow."),
			error_code="legacy_flow_mode",
			extra={"flow_mode": flow_mode},
		)
	if str(auth.get("status") or "") != "authorized" or not auth.get(
		"authorization_complete"
	):
		return _public_error(
			phase=PHASE_NOT_READY,
			error=_("Instagram authorization is not complete."),
			error_code="authorization_incomplete",
			extra={"status": auth.get("status")},
		)
	if not auth.get("commercial_onboarding_ready"):
		missing = list(auth.get("missing_required_permissions") or [])
		return _public_error(
			phase=PHASE_PERMISSIONS,
			error=_(
				"Required Instagram permissions are missing: {0}"
			).format(", ".join(missing) or _("unknown")),
			error_code="missing_required_permissions",
			extra={
				"missing_required_permissions": missing,
				"commercial_onboarding_ready": False,
			},
		)
	return {
		"ok": True,
		"tenant_id": tenant_id,
		"authorization": auth,
	}


def _build_connect_result(
	*,
	selection_token: str,
	tenant_id: str,
	account_id: str,
	username: str | None,
	channel_name: str,
	connected: dict[str, Any],
	already_linked: bool,
) -> dict[str, Any]:
	webhook_ok = is_instagram_webhook_fully_verified(connected)
	credentials_ok = bool(connected.get("credentials_connected")) or str(
		connected.get("connection_status") or ""
	).lower() == "active"
	phase = PHASE_CONNECTED if credentials_ok and webhook_ok else PHASE_WEBHOOK_FAILED
	if credentials_ok and not webhook_ok:
		phase = PHASE_WEBHOOK_FAILED
	ok = credentials_ok and webhook_ok
	return {
		"ok": ok,
		"phase": phase if ok else (PHASE_WEBHOOK_FAILED if credentials_ok else PHASE_FAILED),
		"provider": PROVIDER_INSTAGRAM,
		"tenant_id": tenant_id,
		"selection_token": selection_token,
		"account_id": account_id,
		"username": username,
		"channel": channel_name,
		"already_linked": already_linked,
		"connection_status": connected.get("connection_status"),
		"credentials_connected": credentials_ok,
		"webhook_status": connected.get("webhook_status"),
		"webhook_verified": webhook_ok,
		"token_health": connected.get("token_health"),
		"messaging_delivery": connected.get("messaging_delivery")
		or "not_verified_in_connect",
		"messaging_delivery_tested": False,
		"messaging_ready": False,
		"webhook_error": connected.get("webhook_error"),
		"message": (
			_("Instagram account connected. Open the Inbox to continue.")
			if ok
			else _(
				"Instagram credentials were saved, but webhook verification is not ready. "
				"Retry connection after Connector webhook recovery."
			)
		),
		"retryable": bool(credentials_ok and not webhook_ok),
	}


@frappe.whitelist(methods=["POST"])
def discover_instagram_accounts(session_id: str | None = None) -> dict:
	"""List session-bound Instagram accounts for explicit selection."""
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
		listed = InstagramOAuthConnector().list_accounts(session_id=session_id)
	except ConnectorForbiddenError as exc:
		return _public_error(
			phase=PHASE_NOT_READY,
			error=exc.message,
			error_code="unauthorized_or_not_ready",
		)
	except ConnectorError as exc:
		return _public_error(
			phase=PHASE_FAILED,
			error=exc.message,
			error_code="account_list_failed",
			extra={"retryable": True},
		)

	if str(listed.get("tenant_id") or "").strip() not in {"", tenant_id}:
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
		)

	accounts = list(listed.get("accounts") or [])
	selection_token = _store_selection(
		{
			"session_id": session_id,
			"user": frappe.session.user,
			"tenant_id": tenant_id,
			"eligible_account_ids": [a["account_id"] for a in accounts],
			"accounts": accounts,
		}
	)
	if not accounts:
		return {
			"ok": True,
			"phase": PHASE_EMPTY,
			"provider": PROVIDER_INSTAGRAM,
			"selection_token": selection_token,
			"session_id": session_id,
			"accounts": [],
			"count": 0,
			"message": _(
				"No Instagram professional accounts were returned for this authorization."
			),
			"require_explicit_confirmation": True,
		}
	return {
		"ok": True,
		"phase": PHASE_SELECT,
		"provider": PROVIDER_INSTAGRAM,
		"selection_token": selection_token,
		"session_id": session_id,
		"accounts": accounts,
		"count": len(accounts),
		"message": _(
			"Select an Instagram account to connect. Confirmation is required even "
			"when only one account is listed."
		),
		"require_explicit_confirmation": True,
	}


@frappe.whitelist(methods=["POST"])
def confirm_instagram_account(
	selection_token: str | None = None,
	account_id: str | None = None,
) -> dict:
	"""Connect the selected Instagram account and reconcile local Channel."""
	ensure_omnichannel_admin()
	selection_token = (selection_token or "").strip()
	account_id = (account_id or "").strip()
	if not selection_token or not account_id:
		return _public_error(
			error=_("selection_token and account_id are required"),
			error_code="confirmation_required",
		)

	selection = _load_selection(selection_token)
	if not selection:
		return _public_error(
			error=_("Account selection expired. Discover accounts again."),
			error_code="selection_expired",
			extra={"retryable": True},
		)
	if selection.get("user") != frappe.session.user:
		frappe.throw(
			_("Instagram account selection belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or selection.get("tenant_id") != tenant_id:
		frappe.throw(
			_("Instagram account selection tenant does not match this site"),
			frappe.ValidationError,
		)

	eligible = set(selection.get("eligible_account_ids") or [])
	if account_id not in eligible:
		return _public_error(
			error=_("Selected Instagram account is not in the authorized discovery set."),
			error_code="unauthorized_asset",
			extra={"selection_token": selection_token},
		)

	session_id = str(selection.get("session_id") or "").strip()
	ready = _assert_session_ready(session_id)
	if not ready.get("ok"):
		return ready

	account_meta = None
	for row in selection.get("accounts") or []:
		if str(row.get("account_id") or "") == account_id:
			account_meta = row
			break

	lock_token, lock_status = _acquire_connect_lock(tenant_id, account_id)
	if lock_status == LOCK_BUSY:
		return _public_error(
			phase=PHASE_BUSY,
			error=_("A connection attempt for this Instagram account is already in progress."),
			error_code="connection_in_progress",
			extra={
				"selection_token": selection_token,
				"account_id": account_id,
				"retryable": True,
			},
		)
	if lock_status != LOCK_ACQUIRED or not lock_token:
		return _public_error(
			error=_(
				"Could not start Instagram connection because the lock service is unavailable."
			),
			error_code="connection_lock_unavailable",
			extra={
				"selection_token": selection_token,
				"account_id": account_id,
				"retryable": True,
			},
		)

	try:
		existing = _local_channel_for_account(account_id)
		already_linked = bool(existing)
		try:
			connected = InstagramOAuthConnector().connect_account(
				session_id=session_id, account_id=account_id
			)
			connected = normalize_instagram_connect_payload(
				connected, context="confirm_instagram_account"
			)
		except ConnectorForbiddenError as exc:
			return _public_error(
				phase=PHASE_NOT_READY,
				error=exc.message,
				error_code="unauthorized_or_not_ready",
				extra={"selection_token": selection_token, "account_id": account_id},
			)
		except ConnectorConflictError as exc:
			return _public_error(
				phase=PHASE_FAILED,
				error=exc.message,
				error_code="ownership_conflict",
				extra={"selection_token": selection_token, "account_id": account_id},
			)
		except ConnectorServerError as exc:
			return _public_error(
				phase=PHASE_WEBHOOK_FAILED,
				error=exc.message,
				error_code="webhook_or_connector_unavailable",
				extra={
					"selection_token": selection_token,
					"account_id": account_id,
					"retryable": True,
				},
			)
		except ConnectorError as exc:
			return _public_error(
				phase=PHASE_FAILED,
				error=exc.message,
				error_code="account_connect_failed",
				extra={
					"selection_token": selection_token,
					"account_id": account_id,
					"retryable": True,
				},
			)

		if str(connected.get("tenant_id") or "").strip() not in {"", tenant_id}:
			return _public_error(
				error=_("Connector tenant does not match Omnichannel Settings"),
				error_code="tenant_mismatch",
				extra={"selection_token": selection_token},
			)
		if str(connected.get("account_id") or "").strip() != account_id:
			return _public_error(
				error=_("Connector returned a different Instagram account than selected."),
				error_code="account_id_mismatch",
				extra={"selection_token": selection_token},
			)
		if str(connected.get("provider") or "").strip().lower() != PROVIDER_INSTAGRAM:
			return _public_error(
				error=_("Connector returned an unexpected provider."),
				error_code="provider_mismatch",
				extra={"selection_token": selection_token},
			)
		if str(connected.get("connection_status") or "").lower() != "active":
			return _public_error(
				phase=PHASE_FAILED,
				error=_("Connector did not confirm an active Instagram connection."),
				error_code="connection_not_active",
				extra={"selection_token": selection_token, "account_id": account_id},
			)
		if not is_instagram_webhook_fully_verified(connected):
			# Credentials may exist, but do not mark Channel Connected without webhook readiness.
			reconcile_token = _store_reconcile(
				{
					"user": frappe.session.user,
					"tenant_id": tenant_id,
					"account_id": account_id,
					"username": connected.get("username")
					or (account_meta or {}).get("username"),
					"session_id": session_id,
					"selection_token": selection_token,
					"connector_confirmed": True,
					"connected": connected,
					"awaiting_webhook": True,
				}
			)
			return {
				"ok": False,
				"phase": PHASE_WEBHOOK_FAILED,
				"error": _(
					"Instagram credentials were accepted, but webhook verification is not ready."
				),
				"error_code": "webhook_verification_failed",
				"reconcile_token": reconcile_token,
				"selection_token": selection_token,
				"account_id": account_id,
				"connection_status": connected.get("connection_status"),
				"webhook_status": connected.get("webhook_status"),
				"token_health": connected.get("token_health"),
				"messaging_delivery_tested": False,
				"retryable": True,
			}

		if not _owns_connect_lock(tenant_id, account_id, lock_token):
			return _public_error(
				error=_("Connection lock ownership was lost before local Channel write."),
				error_code="lock_ownership_lost",
				extra={
					"selection_token": selection_token,
					"account_id": account_id,
					"retryable": True,
				},
			)

		username = (
			str(connected.get("username") or "").strip()
			or str((account_meta or {}).get("username") or "").strip()
			or None
		)
		display_name = (
			str(connected.get("name") or "").strip()
			or str((account_meta or {}).get("name") or "").strip()
			or username
		)

		try:
			channel_name = _ensure_instagram_channel(
				account_id,
				username=username,
				account_name=display_name,
				reactivate=True,
			)
			frappe.db.commit()
		except Exception as exc:
			reconcile_token = _store_reconcile(
				{
					"user": frappe.session.user,
					"tenant_id": tenant_id,
					"account_id": account_id,
					"username": username,
					"account_name": display_name,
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
					"Instagram credentials were saved on the Connector, but the local "
					"Channel could not be created. Retry channel creation."
				),
				"error_code": "channel_create_failed",
				"reconcile_token": reconcile_token,
				"selection_token": selection_token,
				"account_id": account_id,
				"credentials_connected": True,
				"webhook_verified": True,
				"messaging_delivery_tested": False,
				"retryable": True,
				"already_linked": already_linked,
				"detail": str(exc)[:300],
			}

		return _build_connect_result(
			selection_token=selection_token,
			tenant_id=tenant_id,
			account_id=account_id,
			username=username,
			channel_name=channel_name,
			connected=connected,
			already_linked=already_linked,
		)
	finally:
		_release_connect_lock(tenant_id, account_id, lock_token)


@frappe.whitelist(methods=["POST"])
def retry_instagram_account_channel(reconcile_token: str | None = None) -> dict:
	"""Complete local Channel creation after Connector connect succeeded."""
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
			_("Instagram reconcile belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or payload.get("tenant_id") != tenant_id:
		frappe.throw(
			_("Instagram reconcile tenant does not match this site"),
			frappe.ValidationError,
		)
	if payload.get("awaiting_webhook"):
		return _public_error(
			phase=PHASE_WEBHOOK_FAILED,
			error=_("Webhook verification is still required before Channel activation."),
			error_code="webhook_verification_failed",
			extra={"reconcile_token": reconcile_token, "retryable": True},
		)

	account_id = str(payload.get("account_id") or "").strip()
	username = str(payload.get("username") or "").strip() or None
	account_name = str(payload.get("account_name") or "").strip() or username
	connected = payload.get("connected") or {}
	if not account_id:
		return _public_error(
			error=_("Reconcile context is missing account_id."),
			error_code="reconcile_invalid",
		)

	existing = _local_channel_for_account(account_id)
	if existing:
		_delete_reconcile(reconcile_token)
		out = _build_connect_result(
			selection_token=str(payload.get("selection_token") or ""),
			tenant_id=tenant_id,
			account_id=account_id,
			username=username,
			channel_name=existing.name,
			connected=connected,
			already_linked=True,
		)
		out["reconciled"] = True
		return out

	try:
		channel_name = _ensure_instagram_channel(
			account_id,
			username=username,
			account_name=account_name,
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
		account_id=account_id,
		username=username,
		channel_name=channel_name,
		connected=connected,
		already_linked=False,
	)
	out["reconciled"] = True
	return out


@frappe.whitelist()
def list_instagram_connections() -> dict:
	"""Read-only Instagram Connected Accounts inventory (no manage actions)."""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	try:
		inventory = InstagramOAuthConnector().list_connections()
	except ConnectorError as exc:
		return {
			"ok": False,
			"read_only": True,
			"provider": PROVIDER_INSTAGRAM,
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
			"provider": PROVIDER_INSTAGRAM,
			"error": _("Connector tenant does not match Omnichannel Settings"),
			"error_code": "tenant_mismatch",
			"connections": [],
			"count": 0,
			"manage_actions_enabled": False,
		}

	rows = []
	for row in inventory.get("connections") or []:
		account_id = str(row.get("account_id") or "").strip()
		channel = _local_channel_for_account(account_id) if account_id else None
		rows.append(
			{
				"provider": "instagram",
				"account_id": account_id,
				"username": row.get("username"),
				"name": row.get("name"),
				"connection_status": row.get("connection_status"),
				"token_health": row.get("token_health") or "unknown",
				"webhook_status": row.get("webhook_status") or "unknown",
				"webhook_verified": bool(row.get("webhook_verified")),
				"connected_at": row.get("connected_at"),
				"updated_at": row.get("updated_at"),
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
		"provider": PROVIDER_INSTAGRAM,
		"connections": rows,
		"count": len(rows),
		"manage_actions_enabled": False,
		"message": _(
			"Instagram Connected Accounts are read-only in this phase. "
			"Disconnect, reconnect, and permanent delete are not available yet."
		),
	}
