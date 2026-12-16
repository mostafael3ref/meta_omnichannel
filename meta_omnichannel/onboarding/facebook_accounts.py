"""Facebook Connected Accounts management (Phase 3.4).

Server-side inventory, disconnect, and reconnect gating for Omnichannel Settings.
Uses Connector ``pages/connections`` + ``pages/disconnect`` only. Browser never
receives API keys or Meta tokens.
"""

from __future__ import annotations

import secrets
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint

from meta_omnichannel.facebook_messenger.oauth import (
	PROVIDER_FACEBOOK,
	FacebookOAuthConnector,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorUnreachableError,
	ConnectorValidationError,
)
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.facebook_pages import (
	CONNECT_LOCK_TTL_SEC,
	LOCK_ACQUIRED,
	LOCK_BUSY,
	LOCK_UNAVAILABLE,
	_RELEASE_CONNECT_LOCK_IF_OWNER,
	_acquire_connect_lock,
	_local_channel_for_page,
	_owns_connect_lock,
	_release_connect_lock,
)
from meta_omnichannel.onboarding.service import _settings_tenant_id

HEALTH_NOT_VERIFIED = "not_verified"
RECONCILE_LOCK_PREFIX = "omnichannel_fb_connections_reconcile_lock:"
RECONCILE_LOCK_TTL_SEC = max(120, CONNECT_LOCK_TTL_SEC)


def _public_error(
	*,
	error: str,
	error_code: str,
	extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
	out: dict[str, Any] = {
		"ok": False,
		"error": error,
		"error_code": error_code,
	}
	if extra:
		out.update(extra)
	return out


def _display_webhook_status(row: dict[str, Any]) -> str:
	status = str(row.get("webhook_status") or "unknown").strip().lower()
	if status == "subscribed" and row.get("webhook_verified") is True:
		return "subscribed"
	if status in {"failed", "unsubscribed"}:
		return status
	# unknown / unverified — never present as verified success
	return HEALTH_NOT_VERIFIED


def _display_token_health(row: dict[str, Any]) -> str:
	health = str(row.get("token_health") or "unknown").strip().lower()
	if health in {"missing", "expired", "unhealthy"}:
		return health
	return HEALTH_NOT_VERIFIED


def _ui_connection_label(status: str) -> str:
	status = (status or "").strip().lower()
	if status == "revoked":
		return "Disconnected"
	if status == "paused":
		return "Administratively Blocked"
	return "Connected"


def _sanitize_connection_for_ui(
	row: dict[str, Any],
	*,
	channel: dict[str, Any] | None,
	reconciled: str | None = None,
) -> dict[str, Any]:
	status = str(row.get("connection_status") or "").strip().lower()
	reconnect_required = bool(row.get("reconnection_required"))
	can_reconnect = status in {"active", "revoked"} and status != "paused"
	if status == "paused":
		can_reconnect = False
	can_disconnect = status == "active"
	# Paused: never allow self-service disconnect that could alter the block.
	if status == "paused":
		can_disconnect = False

	channel_status = None
	channel_enabled = False
	if channel:
		channel_status = (
			channel.get("status")
			if isinstance(channel, dict)
			else getattr(channel, "status", None)
		)
		channel_enabled = bool(
			cint(
				channel.get("is_enabled")
				if isinstance(channel, dict)
				else getattr(channel, "is_enabled", 0)
			)
		)
	from meta_omnichannel.onboarding.facebook_account_deletion import (
		page_has_active_deletion_job,
	)

	page_id = str(row.get("page_id") or "").strip()
	deletion_pending = bool(page_id and page_has_active_deletion_job(page_id))
	can_delete_account = (
		status == "revoked"
		and channel is not None
		and str(channel_status or "") == "Disconnected"
		and not channel_enabled
		and not deletion_pending
		and status != "paused"
	)
	if deletion_pending:
		can_reconnect = False

	return {
		"page_id": row.get("page_id"),
		"page_name": row.get("page_name"),
		"provider": "facebook",
		"connection_status": status,
		"connection_label": _ui_connection_label(status),
		"connected_at": row.get("connected_at"),
		"updated_at": row.get("updated_at"),
		"token_health": _display_token_health(row),
		"token_health_raw": row.get("token_health") or "unknown",
		"webhook_status": _display_webhook_status(row),
		"webhook_status_raw": row.get("webhook_status") or "unknown",
		"webhook_verified": bool(
			row.get("webhook_verified") is True
			and str(row.get("webhook_status") or "").lower() == "subscribed"
		),
		"reconnection_required": reconnect_required,
		"reconnection_reasons": list(row.get("reconnection_reasons") or []),
		"can_reconnect": can_reconnect and status != "paused" and not deletion_pending,
		"can_disconnect": can_disconnect,
		"can_delete_account": can_delete_account,
		"deletion_pending": deletion_pending,
		"channel": (
			{
				"name": getattr(channel, "name", None)
				if not isinstance(channel, dict)
				else channel.get("name"),
				"status": channel_status,
				"is_enabled": channel_enabled,
			}
			if channel
			else None
		),
		"reconciled": reconciled,
	}


def _disable_local_channel(page_id: str) -> dict[str, Any] | None:
	"""Disable matching Facebook Channel only. Never deletes history."""
	channel = _local_channel_for_page(page_id)
	if not channel:
		return None
	frappe.db.set_value(
		"Omnichannel Channel",
		channel.name,
		{"status": "Disconnected", "is_enabled": 0},
		update_modified=True,
	)
	return {
		"name": channel.name,
		"status": "Disconnected",
		"is_enabled": False,
	}


def _commit_channel_mutation() -> None:
	"""Make Channel writes visible before releasing Redis locks."""
	frappe.db.commit()


def _find_connection(
	connections: list[dict[str, Any]], page_id: str
) -> dict[str, Any] | None:
	page_id = (page_id or "").strip()
	for row in connections:
		if str(row.get("page_id") or "").strip() == page_id:
			return row
	return None


def _reconcile_lock_key(tenant_id: str) -> str:
	return f"{RECONCILE_LOCK_PREFIX}{tenant_id}"


def _acquire_reconcile_lock(tenant_id: str) -> tuple[str | None, str]:
	"""Tenant-scoped single-flight lock for explicit inventory reconciliation."""
	logical = _reconcile_lock_key(tenant_id)
	token = secrets.token_hex(16)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		acquired = cache.set(raw_key, token, nx=True, ex=RECONCILE_LOCK_TTL_SEC)
		if acquired is True or acquired == 1:
			return token, LOCK_ACQUIRED
		return None, LOCK_BUSY
	except Exception:
		return None, LOCK_UNAVAILABLE


def _release_reconcile_lock(tenant_id: str, token: str | None) -> None:
	if not token:
		return
	logical = _reconcile_lock_key(tenant_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		cache.eval(_RELEASE_CONNECT_LOCK_IF_OWNER, 1, raw_key, token)
	except Exception:
		pass


def _reconcile_one_page_authoritative(
	tenant_id: str,
	page_id: str,
	*,
	lock_token: str | None = None,
) -> str:
	"""Decide and apply local Channel updates from fresh Connector inventory.

	Caller must hold the per-page connect lock. The inventory snapshot that
	nominated this page is never used for mutation. When ``lock_token`` is set,
	ownership is re-checked after the inventory HTTP round-trip and before any
	Channel write; lost ownership skips mutation.
	"""
	page_id = (page_id or "").strip()
	if not page_id or not tenant_id:
		return "skipped_invalid"

	if lock_token is not None and not _owns_connect_lock(tenant_id, page_id, lock_token):
		return "skipped_lock_lost"

	try:
		inventory = FacebookOAuthConnector().list_connections()
	except ConnectorError:
		return "skipped_inventory_error"
	except Exception:
		return "skipped_invalid_inventory"

	if not isinstance(inventory, dict):
		return "skipped_invalid_inventory"

	# Ownership may expire during the Connector HTTP call.
	if lock_token is not None and not _owns_connect_lock(tenant_id, page_id, lock_token):
		return "skipped_lock_lost"

	if str(inventory.get("tenant_id") or "").strip() != tenant_id:
		return "skipped_tenant_mismatch"
	provider = str(inventory.get("provider") or "").strip().lower()
	if provider and provider != PROVIDER_FACEBOOK:
		return "skipped_provider_mismatch"

	connections = inventory.get("connections")
	if connections is None:
		return "skipped_invalid_inventory"
	if not isinstance(connections, list):
		return "skipped_invalid_inventory"

	fresh = _find_connection(connections, page_id)
	if not fresh:
		# Missing from fresh inventory alone must not disable a Channel.
		return "skipped_missing_from_inventory"
	if str(fresh.get("page_id") or "").strip() != page_id:
		return "skipped_page_mismatch"

	status = str(fresh.get("connection_status") or "").strip().lower()
	# Re-read local Channel under the page lock (not the pre-lock snapshot).
	channel = _local_channel_for_page(page_id)

	if status == "revoked":
		if channel and (
			getattr(channel, "status", None) != "Disconnected"
			or cint(getattr(channel, "is_enabled", 0))
		):
			if lock_token is not None and not _owns_connect_lock(
				tenant_id, page_id, lock_token
			):
				return "skipped_lock_lost"
			_disable_local_channel(page_id)
			_commit_channel_mutation()
			return "disabled"
		return "already_disabled"
	if status == "paused":
		# Administrative block is Connector-authoritative; no local disable here.
		return "admin_blocked"
	if status == "active":
		# Fresh active must never be disabled by a prior revoked snapshot.
		if fresh.get("reconnection_required"):
			return "reconnect_warning"
		return "connected"
	return "skipped_unknown_status"


def _normalize_held_lock_tokens(
	locks_already_held: set[str]
	| frozenset[str]
	| dict[str, str | None]
	| None,
) -> dict[str, str | None]:
	"""Map page_id -> ownership token for locks the caller already holds."""
	if not locks_already_held:
		return {}
	if isinstance(locks_already_held, dict):
		return {
			str(pid).strip(): (tok if tok is None else str(tok))
			for pid, tok in locks_already_held.items()
			if str(pid).strip()
		}
	return {str(pid).strip(): None for pid in locks_already_held if str(pid).strip()}


def _reconcile_local_from_inventory(
	connections: list[dict[str, Any]],
	*,
	tenant_id: str,
	respect_page_locks: bool = True,
	locks_already_held: set[str]
	| frozenset[str]
	| dict[str, str | None]
	| None = None,
) -> dict[str, str]:
	"""Reconcile local Channels using snapshot candidates + under-lock revalidation.

	``connections`` only identifies candidate page_ids. Mutation decisions always
	use a fresh Connector inventory fetch and a fresh local Channel read while
	holding the per-page lock (unless the caller already holds it).

	``locks_already_held`` may be a set of page_ids or a ``{page_id: token}`` map.
	Prefer the map so ownership can be revalidated before Channel writes.

	Never disables a Channel solely because it is missing from inventory.
	Never deletes Channel / conversation / message records.
	"""
	held = _normalize_held_lock_tokens(locks_already_held)
	actions: dict[str, str] = {}

	candidate_ids: list[str] = []
	seen: set[str] = set()
	for row in connections or []:
		page_id = str((row or {}).get("page_id") or "").strip()
		if not page_id or page_id in seen:
			continue
		seen.add(page_id)
		candidate_ids.append(page_id)

	for page_id in candidate_ids:
		page_token: str | None = None
		acquired_here = False
		if respect_page_locks and page_id not in held:
			page_token, page_lock = _acquire_connect_lock(tenant_id, page_id)
			if page_lock == LOCK_BUSY:
				actions[page_id] = "skipped_in_progress"
				continue
			if page_lock != LOCK_ACQUIRED or not page_token:
				actions[page_id] = "skipped_lock_unavailable"
				continue
			acquired_here = True
		elif respect_page_locks:
			page_token = held.get(page_id)
		try:
			actions[page_id] = _reconcile_one_page_authoritative(
				tenant_id,
				page_id,
				lock_token=page_token if respect_page_locks else None,
			)
		finally:
			if acquired_here:
				_release_connect_lock(tenant_id, page_id, page_token)
	return actions


def assert_page_reconnect_allowed(page_id: str) -> dict[str, Any]:
	"""Validate targeted reconnect before OAuth prepare.

	Requires a local Facebook Channel for the Page. Blocks paused Connector
	status when inventory is available. Inventory errors do not invent pause.
	"""
	page_id = (page_id or "").strip()
	if not page_id:
		return _public_error(
			error=_("page_id is required for reconnect"),
			error_code="page_required",
		)
	from meta_omnichannel.onboarding.facebook_account_deletion import (
		page_has_active_deletion_job,
	)

	if page_has_active_deletion_job(page_id):
		return _public_error(
			error=_(
				"Permanent Account & Data Deletion is in progress for this Page. "
				"Reconnect is disabled until deletion completes."
			),
			error_code="deletion_in_progress",
			extra={"page_id": page_id},
		)
	channel = _local_channel_for_page(page_id)
	if not channel:
		return _public_error(
			error=_("No local Facebook Channel exists for this Page."),
			error_code="channel_not_found",
			extra={"page_id": page_id},
		)

	tenant_id = _settings_tenant_id()
	try:
		inventory = FacebookOAuthConnector().list_connections()
	except ConnectorError:
		# Inventory unavailable: allow reconnect of existing Channel identity;
		# paused protection applies when inventory can be read.
		return {
			"ok": True,
			"page_id": page_id,
			"channel": channel.name,
			"inventory_available": False,
		}

	if inventory.get("tenant_id") != tenant_id:
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
		)

	row = _find_connection(inventory.get("connections") or [], page_id)
	if row and str(row.get("connection_status") or "").lower() == "paused":
		return _public_error(
			error=_(
				"This Facebook Page is administratively blocked. "
				"Self-service reconnect is disabled."
			),
			error_code="account_paused",
			extra={"page_id": page_id, "connection_status": "paused"},
		)
	return {
		"ok": True,
		"page_id": page_id,
		"channel": channel.name,
		"inventory_available": True,
		"connection_status": (row or {}).get("connection_status"),
	}


def _fetch_inventory_or_error(tenant_id: str) -> dict[str, Any]:
	"""Load Connector inventory. Never mutates local Channel state."""
	try:
		inventory = FacebookOAuthConnector().list_connections()
	except ConnectorAuthError as exc:
		return _public_error(
			error=exc.message,
			error_code="inventory_unauthorized",
			extra={"retryable": True},
		)
	except ConnectorValidationError as exc:
		return _public_error(
			error=exc.message,
			error_code="inventory_invalid_tenant",
			extra={"retryable": True},
		)
	except ConnectorUnreachableError as exc:
		return _public_error(
			error=_("Could not reach the Connector to load connected accounts."),
			error_code="inventory_unreachable",
			extra={"retryable": True, "detail": exc.message[:200]},
		)
	except ConnectorError as exc:
		return _public_error(
			error=exc.message,
			error_code="inventory_failed",
			extra={"retryable": True},
		)

	if inventory.get("tenant_id") != tenant_id:
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
		)
	return {"ok": True, "inventory": inventory}


@frappe.whitelist()
def list_facebook_connections(**_kwargs) -> dict:
	"""Read-only Connector Facebook page inventory for Omnichannel Settings.

	Never modifies Omnichannel Channel records. Legacy callers may still pass
	``reconcile=1``; that argument is ignored and cannot trigger writes.
	"""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	fetched = _fetch_inventory_or_error(tenant_id)
	if not fetched.get("ok"):
		return fetched
	inventory = fetched["inventory"]

	rows: list[dict[str, Any]] = []
	for item in inventory.get("connections") or []:
		page_id = str(item.get("page_id") or "").strip()
		channel = _local_channel_for_page(page_id)
		rows.append(_sanitize_connection_for_ui(item, channel=channel))

	return {
		"ok": True,
		"tenant_id": tenant_id,
		"provider": PROVIDER_FACEBOOK,
		"connections": rows,
		"count": len(rows),
		"read_only": True,
	}


@frappe.whitelist(methods=["POST"])
def reconcile_facebook_connections() -> dict:
	"""Explicit POST reconciliation of local Channels from Connector inventory.

	Admin-only. Fetches fresh inventory server-side (never trusts browser status).
	Uses tenant + per-page locks so connect/disconnect in flight is not overwritten.
	"""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	lock_token, lock_status = _acquire_reconcile_lock(tenant_id)
	if lock_status == LOCK_BUSY:
		return _public_error(
			error=_("Connection status sync is already in progress."),
			error_code="reconcile_in_progress",
			extra={"retryable": True},
		)
	if lock_status != LOCK_ACQUIRED or not lock_token:
		return _public_error(
			error=_("Could not start sync because the lock service is unavailable."),
			error_code="reconcile_lock_unavailable",
			extra={"retryable": True},
		)

	try:
		fetched = _fetch_inventory_or_error(tenant_id)
		if not fetched.get("ok"):
			# Inventory error: preserve local Channel state (no mutations attempted).
			return fetched

		# Candidate nomination only — mutations re-fetch under each page lock.
		inventory = fetched["inventory"]
		connections = inventory.get("connections") or []
		actions = _reconcile_local_from_inventory(
			connections,
			tenant_id=tenant_id,
			respect_page_locks=True,
		)

		disabled = [pid for pid, action in actions.items() if action == "disabled"]
		paused = [pid for pid, action in actions.items() if action == "admin_blocked"]
		warnings = [
			pid for pid, action in actions.items() if action == "reconnect_warning"
		]
		skipped = [
			pid
			for pid, action in actions.items()
			if action
			in {
				"skipped_in_progress",
				"skipped_lock_unavailable",
				"skipped_inventory_error",
				"skipped_invalid_inventory",
				"skipped_missing_from_inventory",
				"skipped_tenant_mismatch",
				"skipped_provider_mismatch",
				"skipped_page_mismatch",
				"skipped_unknown_status",
				"skipped_invalid",
				"skipped_lock_lost",
			}
		]
		active = [pid for pid, action in actions.items() if action == "connected"]

		# Present post-reconcile inventory when available (read-only display).
		display_fetch = _fetch_inventory_or_error(tenant_id)
		display_connections = connections
		if display_fetch.get("ok"):
			display_connections = display_fetch["inventory"].get("connections") or []

		rows: list[dict[str, Any]] = []
		for item in display_connections:
			page_id = str(item.get("page_id") or "").strip()
			channel = _local_channel_for_page(page_id)
			rows.append(
				_sanitize_connection_for_ui(
					item,
					channel=channel,
					reconciled=actions.get(page_id),
				)
			)

		return {
			"ok": True,
			"tenant_id": tenant_id,
			"provider": PROVIDER_FACEBOOK,
			"connections": rows,
			"count": len(rows),
			"summary": {
				"disabled": disabled,
				"admin_blocked": paused,
				"reconnect_warning": warnings,
				"connected": active,
				"skipped_in_progress": skipped,
				"actions": actions,
			},
			"message": _("Local Channel status was synchronized with the Connector."),
		}
	finally:
		_release_reconcile_lock(tenant_id, lock_token)


@frappe.whitelist(methods=["POST"])
def disconnect_facebook_page(page_id: str | None = None) -> dict:
	"""Disconnect one Facebook Page via Connector and disable the local Channel."""
	ensure_omnichannel_admin()
	page_id = (page_id or "").strip()
	if not page_id:
		return _public_error(
			error=_("page_id is required"),
			error_code="page_required",
		)

	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	# Gate against paused before calling Connector.
	try:
		inventory = FacebookOAuthConnector().list_connections()
		if inventory.get("tenant_id") == tenant_id:
			row = _find_connection(inventory.get("connections") or [], page_id)
			if row and str(row.get("connection_status") or "").lower() == "paused":
				return _public_error(
					error=_(
						"This Facebook Page is administratively blocked. "
						"Disconnect is disabled."
					),
					error_code="account_paused",
					extra={"page_id": page_id},
				)
	except ConnectorError:
		# Proceed to disconnect; Connector will authorize the page_id.
		pass

	channel = _local_channel_for_page(page_id)
	page_name = (
		(channel.channel_name if channel else None)
		or (channel.external_account_name if channel else None)
		or page_id
	)

	lock_token, lock_status = _acquire_connect_lock(tenant_id, page_id)
	if lock_status == LOCK_BUSY:
		return _public_error(
			error=_("A connection change for this page is already in progress."),
			error_code="connection_in_progress",
			extra={"page_id": page_id, "retryable": True},
		)
	if lock_status != LOCK_ACQUIRED or not lock_token:
		return _public_error(
			error=_("Could not start disconnect because the lock service is unavailable."),
			error_code="connection_lock_unavailable",
			extra={"page_id": page_id, "retryable": True},
		)

	try:
		try:
			result = FacebookOAuthConnector().disconnect_page(page_id=page_id)
		except ConnectorUnreachableError as exc:
			# May have succeeded remotely — reconcile via inventory; do not retry blindly.
			return _reconcile_after_uncertain_disconnect(
				tenant_id=tenant_id,
				page_id=page_id,
				page_name=str(page_name),
				detail=exc.message,
				lock_token=lock_token,
			)
		except ConnectorAuthError as exc:
			return _public_error(
				error=exc.message,
				error_code="disconnect_unauthorized",
				extra={"page_id": page_id, "retryable": True},
			)
		except ConnectorValidationError as exc:
			return _public_error(
				error=exc.message,
				error_code="disconnect_validation_failed",
				extra={"page_id": page_id, "retryable": True},
			)
		except ConnectorError as exc:
			code = "disconnect_failed"
			msg = exc.message or ""
			if "HTTP 404" in msg:
				code = "disconnect_not_found"
			return _public_error(
				error=exc.message,
				error_code=code,
				extra={"page_id": page_id, "retryable": True},
			)

		if result.get("tenant_id") != tenant_id:
			return _public_error(
				error=_("Connector tenant does not match Omnichannel Settings"),
				error_code="tenant_mismatch",
				extra={"page_id": page_id},
			)
		if str(result.get("page_id") or "").strip() != page_id:
			return _public_error(
				error=_("Connector returned a different Facebook Page than requested."),
				error_code="page_id_mismatch",
				extra={"page_id": page_id},
			)

		status = str(result.get("status") or "").strip().lower()
		unsubscribe = str(result.get("webhook_unsubscribe") or "").strip().lower() or None

		# skipped_stale / non-revoked: nominate candidates then revalidate under
		# the already-held page lock (no nested lock acquisition).
		if unsubscribe == "skipped_stale" or status != "revoked":
			actions = _reconcile_local_from_inventory(
				[{"page_id": page_id}],
				tenant_id=tenant_id,
				respect_page_locks=True,
				locks_already_held={page_id: lock_token},
			)
			action = actions.get(page_id)
			if action == "disabled" or action == "already_disabled":
				channel = _local_channel_for_page(page_id)
				disabled = (
					{
						"name": getattr(channel, "name", None),
						"status": "Disconnected",
						"is_enabled": False,
					}
					if channel
					else None
				)
				return {
					"ok": True,
					"page_id": page_id,
					"page_name": page_name,
					"status": "revoked",
					"channel": disabled,
					"webhook_unsubscribe": unsubscribe,
					"webhook_unsubscribe_error": result.get("webhook_unsubscribe_error"),
					"profiles_deleted": result.get("profiles_deleted") or 0,
					"idempotent": bool(result.get("idempotent")),
					"instagram_protection": result.get("instagram_protection") or "none",
					"message": _(
						"Facebook Page {0} was already disconnected. "
						"Local channel state was refreshed from inventory."
					).format(page_name),
					"reconciled_from_inventory": True,
					"history_preserved": True,
				}
			if action == "connected" or action == "reconnect_warning":
				return _public_error(
					error=_(
						"Disconnect did not revoke the Page on the Connector. "
						"Local channel was left unchanged."
					),
					error_code="disconnect_not_revoked",
					extra={
						"page_id": page_id,
						"webhook_unsubscribe": unsubscribe,
						"retryable": True,
					},
				)
			# Inventory/lock failures: preserve local state.
			return _public_error(
				error=_(
					"Disconnect result could not be confirmed from Connector inventory. "
					"Local channel was left unchanged."
				),
				error_code="disconnect_reconcile_incomplete",
				extra={
					"page_id": page_id,
					"webhook_unsubscribe": unsubscribe,
					"reconcile_action": action,
					"retryable": True,
				},
			)

		disabled = None
		warning = None
		message = _("Facebook Page {0} was disconnected.").format(page_name)

		if status == "revoked":
			# Revalidate under the held lock before disabling.
			action = _reconcile_one_page_authoritative(
				tenant_id, page_id, lock_token=lock_token
			)
			if action in {"disabled", "already_disabled"}:
				channel = _local_channel_for_page(page_id)
				disabled = (
					{
						"name": getattr(channel, "name", None),
						"status": "Disconnected",
						"is_enabled": False,
					}
					if channel
					else None
				)
			elif action in {"connected", "reconnect_warning"}:
				return _public_error(
					error=_(
						"Disconnect reported revoked, but fresh inventory shows the Page "
						"is still active. Local channel was left unchanged."
					),
					error_code="disconnect_not_revoked",
					extra={"page_id": page_id, "retryable": True},
				)
			else:
				return _public_error(
					error=_(
						"Could not confirm disconnect against Connector inventory. "
						"Local channel was left unchanged."
					),
					error_code="disconnect_reconcile_incomplete",
					extra={
						"page_id": page_id,
						"reconcile_action": action,
						"retryable": True,
					},
				)

		if unsubscribe == "failed":
			warning = _(
				"The Page was disconnected locally, but remote webhook cleanup "
				"reported a failure. Historical conversations are preserved."
			)
		elif unsubscribe == "skipped_shared_instagram":
			warning = _(
				"Remote webhook subscription was preserved to protect a linked "
				"Instagram connection. New Facebook messaging for this Page is stopped."
			)
		elif unsubscribe == "skipped_stale":
			warning = _(
				"Remote unsubscribe was skipped because Connector state was stale. "
				"Local channel was refreshed from inventory when possible."
			)
		elif unsubscribe == "skipped":
			warning = _("Remote webhook unsubscribe was skipped by the Connector.")

		return {
			"ok": True,
			"page_id": page_id,
			"page_name": page_name,
			"status": status,
			"channel": disabled,
			"webhook_unsubscribe": unsubscribe,
			"webhook_unsubscribe_error": result.get("webhook_unsubscribe_error"),
			"profiles_deleted": result.get("profiles_deleted") or 0,
			"idempotent": bool(result.get("idempotent")),
			"instagram_protection": result.get("instagram_protection") or "none",
			"message": message,
			"warning": warning,
			"history_preserved": True,
		}
	finally:
		_release_connect_lock(tenant_id, page_id, lock_token)


def _reconcile_after_uncertain_disconnect(
	*,
	tenant_id: str,
	page_id: str,
	page_name: str,
	detail: str,
	lock_token: str | None,
) -> dict[str, Any]:
	"""After timeout/network failure, trust fresh inventory under the held page lock.

	Caller already holds the per-page connect lock. Do not acquire it again.
	Do not repeat disconnect. Missing inventory entries do not disable Channels.
	"""
	actions = _reconcile_local_from_inventory(
		[{"page_id": page_id}],
		tenant_id=tenant_id,
		respect_page_locks=True,
		locks_already_held={page_id: lock_token},
	)
	action = actions.get(page_id)
	if action in {"disabled", "already_disabled"}:
		channel = _local_channel_for_page(page_id)
		disabled = (
			{
				"name": getattr(channel, "name", None),
				"status": "Disconnected",
				"is_enabled": False,
			}
			if channel
			else None
		)
		return {
			"ok": True,
			"page_id": page_id,
			"page_name": page_name,
			"status": "revoked",
			"channel": disabled,
			"message": _(
				"Facebook Page {0} is revoked according to Connector inventory "
				"after an uncertain disconnect response."
			).format(page_name),
			"reconciled_from_inventory": True,
			"history_preserved": True,
			"detail": (detail or "")[:160],
		}
	if action in {"connected", "reconnect_warning", "admin_blocked"}:
		return _public_error(
			error=_(
				"Disconnect could not be confirmed and the Page still appears active. "
				"Retry after reviewing Connected Accounts."
			),
			error_code="disconnect_uncertain_still_active",
			extra={
				"page_id": page_id,
				"retryable": True,
				"reconcile_action": action,
				"detail": (detail or "")[:160],
			},
		)
	return _public_error(
		error=_(
			"Disconnect may have completed on the Connector, but the result "
			"could not be confirmed. Refresh Connected Accounts before retrying."
		),
		error_code="disconnect_uncertain",
		extra={
			"page_id": page_id,
			"retryable": True,
			"detail": (detail or "")[:160],
			"reconcile_action": action,
		},
	)


@frappe.whitelist(methods=["POST"])
def begin_facebook_reconnect(page_id: str | None = None) -> dict:
	"""Start targeted Facebook reconnect for an existing Page Channel."""
	from meta_omnichannel.onboarding.service import begin_meta_connect

	return begin_meta_connect(page_id=page_id)
