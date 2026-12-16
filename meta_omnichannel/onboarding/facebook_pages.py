"""Facebook page discovery and connection after verified OAuth (Phase 3.2).

Server-side only. Browser never receives Facebook user/page tokens or API keys.
Connector ``pages/connect`` may report webhook verification via subscribed_apps.
Full UI success requires credentials + local channel + verified webhook.
"""

from __future__ import annotations

import secrets
from typing import Any

import frappe
from frappe import _

from meta_omnichannel.facebook_messenger.oauth import (
	CONNECTOR_OAUTH_SESSION_TTL_SEC,
	FLOW_MODE_ERPNEXT_RETURN,
	PAGE_CONNECTION_NOT_CONNECTED,
	PROVIDER_FACEBOOK,
	FacebookOAuthConnector,
	is_webhook_fully_verified,
	normalize_page_connect_payload,
	normalize_webhook_status_for_ui,
	page_has_messaging_task,
)
from meta_omnichannel.facebook_messenger.sync import (
	PROVIDER as CHANNEL_PROVIDER,
	_ensure_facebook_channel,
)
from meta_omnichannel.meta_connectors.client import (
	DEFAULT_CONNECT_TIMEOUT,
	DEFAULT_READ_TIMEOUT,
)
from meta_omnichannel.meta_connectors.errors import ConnectorError
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.service import (
	_get_bound_owner,
	_public_authorization_view,
	_settings_tenant_id,
)

SELECTION_CACHE_PREFIX = "omnichannel_fb_page_select:"
RECONCILE_CACHE_PREFIX = "omnichannel_fb_page_reconcile:"
CONNECT_LOCK_PREFIX = "omnichannel_fb_page_connect_lock:"
SELECTION_TTL_SEC = min(300, CONNECTOR_OAUTH_SESSION_TTL_SEC)
# ConnectorClient uses connect + read timeouts with no automatic retries.
CONNECTOR_HTTP_BUDGET_SEC = float(DEFAULT_CONNECT_TIMEOUT) + float(DEFAULT_READ_TIMEOUT)
# Keep ownership for the full bounded connect path (HTTP + local channel work).
CONNECT_LOCK_TTL_SEC = max(120, int(CONNECTOR_HTTP_BUDGET_SEC) + 60)

# Lua: delete lock only when ownership token still matches (raw Redis string).
_RELEASE_CONNECT_LOCK_IF_OWNER = """
if redis.call('get', KEYS[1]) == ARGV[1] then
	return redis.call('del', KEYS[1])
end
return 0
"""

PHASE_SELECT = "select_or_confirm_page"
PHASE_EMPTY = "empty_page_list"
PHASE_WEBHOOK_PENDING = "webhook_verification_pending"
PHASE_WEBHOOK_FAILED = "webhook_verification_failed"
PHASE_CONNECTED = "facebook_connected_successfully"
PHASE_FAILED = "connection_failed"
PHASE_NOT_READY = "authorization_not_ready"
PHASE_BUSY = "connection_in_progress"

LOCK_ACQUIRED = "acquired"
LOCK_BUSY = "busy"
LOCK_UNAVAILABLE = "unavailable"

WEBHOOK_UNVERIFIED = "unverified"
WEBHOOK_PENDING = "verification_pending"
WEBHOOK_SUBSCRIBED = "subscribed"
WEBHOOK_FAILED = "failed"


def _selection_cache_key(token: str) -> str:
	return f"{SELECTION_CACHE_PREFIX}{token}"


def _reconcile_cache_key(token: str) -> str:
	return f"{RECONCILE_CACHE_PREFIX}{token}"


def _new_selection_token() -> str:
	return secrets.token_urlsafe(32)


def _store_selection(payload: dict[str, Any], *, ttl: int = SELECTION_TTL_SEC) -> str:
	token = str(payload.get("selection_token") or "").strip() or _new_selection_token()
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


def _delete_selection(token: str) -> None:
	token = (token or "").strip()
	if token:
		frappe.cache().delete_value(_selection_cache_key(token))


def _store_reconcile(payload: dict[str, Any], *, ttl: int = SELECTION_TTL_SEC) -> str:
	token = str(payload.get("reconcile_token") or "").strip() or _new_selection_token()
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


def _connect_lock_key(tenant_id: str, page_id: str) -> str:
	return f"{CONNECT_LOCK_PREFIX}{tenant_id}:{page_id}"


def _acquire_connect_lock(tenant_id: str, page_id: str) -> tuple[str | None, str]:
	"""Atomically acquire page-connect lock via Redis ``SET key token NX EX``.

	Uses raw Redis values through ``cache.set`` / ``make_key`` — never
	``get_value`` / ``set_value`` (those interact with ``frappe.local.cache``
	and can return a stale cached ``None`` after a successful Redis write).

	Returns ``(token, status)`` where status is:
	- ``acquired`` — caller owns the lock
	- ``busy`` — another request holds the lock
	- ``unavailable`` — Redis/cache error (fail closed; do not connect unlocked)
	"""
	logical = _connect_lock_key(tenant_id, page_id)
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


def _release_connect_lock(tenant_id: str, page_id: str, token: str | None) -> None:
	"""Owner-safe release: delete only when Redis value still matches ``token``."""
	if not token:
		return
	logical = _connect_lock_key(tenant_id, page_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		cache.eval(_RELEASE_CONNECT_LOCK_IF_OWNER, 1, raw_key, token)
	except Exception:
		pass


def _decode_connect_lock_value(value: Any) -> str | None:
	"""Normalize Redis lock values for ownership checks.

	Frappe ``cache.get`` / redis-py may return ``bytes`` for raw ``SET`` values.
	Comparing bytes to the str ownership token must not report a false lock loss.
	"""
	if value is None:
		return None
	if isinstance(value, bytes):
		try:
			return value.decode()
		except Exception:
			return None
	text = str(value)
	return text if text else None


def _owns_connect_lock(tenant_id: str, page_id: str, token: str | None) -> bool:
	"""True when Redis still holds ``token`` for this page connect lock."""
	if not token or not tenant_id or not page_id:
		return False
	logical = _connect_lock_key(tenant_id, page_id)
	try:
		cache = frappe.cache()
		raw_key = cache.make_key(logical) if hasattr(cache, "make_key") else logical
		return _decode_connect_lock_value(cache.get(raw_key)) == str(token)
	except Exception:
		return False


def _local_channel_for_page(page_id: str) -> dict[str, Any] | None:
	page_id = (page_id or "").strip()
	if not page_id:
		return None
	row = frappe.db.get_value(
		"Omnichannel Channel",
		{"provider": CHANNEL_PROVIDER, "external_account_id": page_id},
		[
			"name",
			"channel_name",
			"status",
			"is_enabled",
			"external_account_id",
			"external_account_name",
		],
		as_dict=True,
	)
	return row


def _sanitize_page_for_browser(page: dict[str, Any], *, already_linked: bool) -> dict[str, Any]:
	return {
		"id": str(page.get("id") or "").strip(),
		"name": str(page.get("name") or "").strip(),
		"tasks": list(page.get("tasks") or []),
		"already_linked": bool(already_linked),
		"eligible": page_has_messaging_task(page.get("tasks")),
	}


def _public_error(
	*,
	phase: str = PHASE_FAILED,
	error: str,
	error_code: str,
	extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
	out = {
		"ok": False,
		"phase": phase,
		"error": error,
		"error_code": error_code,
		"webhook_status": WEBHOOK_UNVERIFIED,
		"messaging_ready": False,
		"credentials_connected": False,
	}
	if extra:
		out.update(extra)
	return out


def _verify_authorized_session(session_id: str) -> tuple[dict[str, Any], dict[str, Any], str]:
	"""Return (owner, authoritative auth, tenant_id). Raises on auth/tenant failures."""
	session_id = (session_id or "").strip()
	if not session_id:
		frappe.throw(_("Facebook OAuth session_id is required"), frappe.ValidationError)

	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	owner = _get_bound_owner(session_id)
	if not owner:
		frappe.throw(
			_("Unknown or expired Facebook OAuth session"),
			frappe.ValidationError,
		)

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

	oauth = FacebookOAuthConnector()
	authoritative = oauth.get_authorization(session_id=session_id)

	response_tenant = str(authoritative.get("tenant_id") or "").strip()
	if response_tenant and response_tenant != tenant_id:
		frappe.throw(
			_("Connector tenant does not match Omnichannel Settings"),
			frappe.ValidationError,
		)

	flow_mode = str(authoritative.get("flow_mode") or "").strip().lower()
	if flow_mode and flow_mode != FLOW_MODE_ERPNEXT_RETURN:
		frappe.throw(
			_("Authorization session is not an ERPNext return flow (flow_mode={0}).").format(
				flow_mode
			),
			frappe.ValidationError,
		)

	return owner, authoritative, tenant_id


def _require_ready_authorization(authoritative: dict[str, Any]) -> str | None:
	"""Return error_code when authorization is not ready for page discovery."""
	status = str(authoritative.get("status") or "").strip().lower()
	if status != "authorized":
		return "not_authorized"
	if not authoritative.get("authorization_complete"):
		return "authorization_incomplete"
	if not authoritative.get("commercial_onboarding_ready"):
		return "commercial_onboarding_not_ready"
	facebook_user_id = str(authoritative.get("facebook_user_id") or "").strip()
	if not facebook_user_id:
		return "facebook_user_id_missing"
	return None


@frappe.whitelist()
def discover_facebook_pages(session_id: str | None = None) -> dict:
	"""Discover eligible Facebook Pages after verified OAuth (admin POST only)."""
	ensure_omnichannel_admin()
	session_id = (session_id or "").strip()
	if not session_id:
		return _public_error(
			error=_("Facebook OAuth session_id is required"),
			error_code="session_id_required",
		)

	owner = _get_bound_owner(session_id)
	if not owner:
		return _public_error(
			error=_("Unknown or expired Facebook OAuth session"),
			error_code="session_not_bound",
			extra={"status": "expired"},
		)

	try:
		_owner, authoritative, tenant_id = _verify_authorized_session(session_id)
	except frappe.PermissionError:
		raise
	except frappe.ValidationError as exc:
		msg = str(exc)
		code = "session_invalid"
		if "expired" in msg.lower() or "unknown" in msg.lower():
			code = "session_not_bound"
		elif "tenant" in msg.lower():
			code = "tenant_mismatch"
		elif "flow_mode" in msg.lower():
			code = "unsupported_flow_mode"
		return _public_error(error=msg, error_code=code)
	except ConnectorError as exc:
		return _public_error(
			error=exc.message,
			error_code="connector_error",
			extra={"connection_status": getattr(exc, "connection_status", "Error")},
		)

	ready_error = _require_ready_authorization(authoritative)
	public_auth = _public_authorization_view(authoritative)
	if ready_error:
		return {
			"ok": False,
			"phase": PHASE_NOT_READY,
			"error_code": ready_error,
			"error": _("Facebook authorization is not ready for page connection."),
			"webhook_status": WEBHOOK_UNVERIFIED,
			"messaging_ready": False,
			"credentials_connected": False,
			**public_auth,
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
		}

	facebook_user_id = str(authoritative.get("facebook_user_id") or "").strip()

	try:
		listed = FacebookOAuthConnector().list_pages(facebook_user_id=facebook_user_id)
	except ConnectorError as exc:
		return _public_error(
			error=exc.message,
			error_code="page_discovery_failed",
			extra={
				"session_id": session_id,
				"connection_status": getattr(exc, "connection_status", "Error"),
				**public_auth,
				"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
			},
		)

	eligible: list[dict[str, Any]] = []
	public_pages: list[dict[str, Any]] = []
	for page in listed.get("pages") or []:
		if not page_has_messaging_task(page.get("tasks")):
			# Keep ineligible pages out of selection; do not offer connect.
			continue
		linked = _local_channel_for_page(page["id"])
		eligible.append(page)
		public_pages.append(
			_sanitize_page_for_browser(page, already_linked=bool(linked))
		)

	# Targeted reconnect binds intended_page_id on the OAuth session owner.
	intended_page_id = str(_owner.get("intended_page_id") or "").strip() or None
	if intended_page_id and intended_page_id not in {p["id"] for p in eligible}:
		return _public_error(
			error=_(
				"The authorized Facebook account does not include the Page selected "
				"for reconnect. Confirm the correct Meta user and try again."
			),
			error_code="intended_page_missing",
			extra={
				"session_id": session_id,
				"intended_page_id": intended_page_id,
				"pages": public_pages,
				**public_auth,
				"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
			},
		)

	selection = {
		"session_id": session_id,
		"user": frappe.session.user,
		"tenant_id": tenant_id,
		"facebook_user_id": facebook_user_id,
		"eligible_page_ids": [p["id"] for p in eligible],
		"pages": eligible,
		"intended_page_id": intended_page_id,
		"phase": PHASE_SELECT if eligible else PHASE_EMPTY,
	}
	token = _store_selection(selection)

	if not eligible:
		return {
			"ok": True,
			"phase": PHASE_EMPTY,
			"selection_token": token,
			"pages": [],
			"intended_page_id": intended_page_id,
			"message": _(
				"No Facebook Pages with messaging permission are available for this account."
			),
			"webhook_status": WEBHOOK_UNVERIFIED,
			"messaging_ready": False,
			"credentials_connected": False,
			"session_id": session_id,
			**public_auth,
			"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
		}

	message = _("Select a Facebook Page to connect to this site.")
	if intended_page_id:
		message = _(
			"Confirm reconnect for the selected Facebook Page. "
			"Another Page cannot be connected in this session."
		)

	return {
		"ok": True,
		"phase": PHASE_SELECT,
		"selection_token": token,
		"pages": public_pages,
		"intended_page_id": intended_page_id,
		"requires_confirmation": True,
		"message": message,
		"webhook_status": WEBHOOK_UNVERIFIED,
		"messaging_ready": False,
		"credentials_connected": False,
		"session_id": session_id,
		**public_auth,
		"page_connection_status": PAGE_CONNECTION_NOT_CONNECTED,
	}


def _assert_selection_owner(selection: dict[str, Any]) -> str:
	tenant_id = _settings_tenant_id()
	if selection.get("user") != frappe.session.user:
		frappe.throw(
			_("Facebook page selection belongs to another user"),
			frappe.PermissionError,
		)
	if not tenant_id or selection.get("tenant_id") != tenant_id:
		frappe.throw(
			_("Facebook page selection tenant does not match this site"),
			frappe.ValidationError,
		)
	return tenant_id


def _build_connect_result(
	*,
	selection_token: str,
	tenant_id: str,
	page_id: str,
	page_name: str,
	channel_name: str,
	connected: dict[str, Any],
	already_linked: bool,
) -> dict[str, Any]:
	"""Map Connector connect + local channel into a browser-safe result."""
	credentials_connected = bool(connected.get("credentials_connected"))
	webhook_status = normalize_webhook_status_for_ui(connected)
	webhook_verified = is_webhook_fully_verified(connected)
	subscribed_fields = list(connected.get("subscribed_fields") or [])
	webhook_error = connected.get("webhook_error")

	base = {
		"selection_token": selection_token,
		"page_id": page_id,
		"page_name": page_name,
		"channel": channel_name,
		"already_linked": already_linked,
		"credentials_connected": credentials_connected,
		"webhook_status": webhook_status,
		"webhook_verified": webhook_verified,
		"subscribed_fields": subscribed_fields,
		"webhook_error": webhook_error,
		"provider": PROVIDER_FACEBOOK,
		"tenant_id": tenant_id,
		# Verified subscription ≠ live message-delivery smoke test.
		"messaging_delivery_tested": False,
	}

	if credentials_connected and channel_name and webhook_verified:
		return {
			**base,
			"ok": True,
			"phase": PHASE_CONNECTED,
			"messaging_ready": False,
			"connection_status": "connected",
			"message": _(
				"Facebook Connected Successfully. Page credentials and webhook "
				"subscription are verified. Message delivery has not been smoke-tested."
			),
			"retryable": False,
		}

	if credentials_connected and channel_name and webhook_status == WEBHOOK_FAILED:
		return {
			**base,
			"ok": False,
			"phase": PHASE_WEBHOOK_FAILED,
			"messaging_ready": False,
			"connection_status": "credentials_connected",
			"message": _(
				"Page credentials are connected, but webhook verification failed. "
				"The local channel was preserved. Retry connection to verify again."
			),
			"error": webhook_error
			or _("Webhook subscription verification failed."),
			"error_code": "webhook_verification_failed",
			"retryable": True,
		}

	return {
		**base,
		"ok": True,
		"phase": PHASE_WEBHOOK_PENDING,
		"messaging_ready": False,
		"connection_status": "credentials_connected"
		if credentials_connected
		else "pending",
		"message": _(
			"Facebook Page credentials are connected. Webhook verification is pending."
		),
		"retryable": True,
	}


@frappe.whitelist()
def confirm_facebook_page(
	selection_token: str | None = None,
	page_id: str | None = None,
) -> dict:
	"""Connect or retry one eligible page after user confirmation (admin POST only).

	Always calls Connector ``pages/connect`` for the confirmed page so webhook
	subscription can be verified or retried, even when a local Channel exists.
	Does not create duplicate Channels.
	"""
	ensure_omnichannel_admin()
	selection_token = (selection_token or "").strip()
	page_id = (page_id or "").strip()
	if not selection_token or not page_id:
		return _public_error(
			error=_("selection_token and page_id are required"),
			error_code="selection_required",
		)

	selection = _load_selection(selection_token)
	if not selection:
		return _public_error(
			error=_("Page selection expired. Discover pages again."),
			error_code="selection_expired",
		)

	tenant_id = _assert_selection_owner(selection)

	intended_page_id = str(selection.get("intended_page_id") or "").strip() or None
	if intended_page_id and page_id != intended_page_id:
		return _public_error(
			error=_(
				"This reconnect session is bound to a different Facebook Page. "
				"Select the original Page or start reconnect again."
			),
			error_code="intended_page_mismatch",
			extra={
				"selection_token": selection_token,
				"intended_page_id": intended_page_id,
				"page_id": page_id,
			},
		)

	eligible_ids = {
		str(x).strip() for x in (selection.get("eligible_page_ids") or []) if str(x).strip()
	}
	if page_id not in eligible_ids:
		return _public_error(
			error=_("Selected Facebook Page is not eligible for this session."),
			error_code="page_not_eligible",
			extra={"selection_token": selection_token},
		)

	page_meta = None
	for page in selection.get("pages") or []:
		if str(page.get("id") or "").strip() == page_id:
			page_meta = page
			break
	if not page_meta or not page_has_messaging_task(page_meta.get("tasks")):
		return _public_error(
			error=_("Selected Facebook Page is missing messaging permission."),
			error_code="messaging_task_required",
			extra={"selection_token": selection_token},
		)

	facebook_user_id = str(selection.get("facebook_user_id") or "").strip()
	if not facebook_user_id:
		return _public_error(
			error=_("Facebook user context is missing from the selection."),
			error_code="facebook_user_id_missing",
		)

	lock_token, lock_status = _acquire_connect_lock(tenant_id, page_id)
	if lock_status == LOCK_BUSY:
		return _public_error(
			phase=PHASE_BUSY,
			error=_("A connection attempt for this page is already in progress."),
			error_code="connection_in_progress",
			extra={"selection_token": selection_token, "page_id": page_id, "retryable": True},
		)
	if lock_status != LOCK_ACQUIRED or not lock_token:
		return _public_error(
			error=_("Could not start page connection because the lock service is unavailable. Retry shortly."),
			error_code="connection_lock_unavailable",
			extra={"selection_token": selection_token, "page_id": page_id, "retryable": True},
		)

	try:
		existing = _local_channel_for_page(page_id)
		already_linked = bool(existing)

		try:
			connected = FacebookOAuthConnector().connect_page(
				facebook_user_id=facebook_user_id,
				page_id=page_id,
			)
			# Idempotent normalize (safe if client already normalized; fills webhook defaults).
			connected = normalize_page_connect_payload(
				connected, context="confirm_facebook_page"
			)
		except ConnectorError as exc:
			return _public_error(
				error=exc.message,
				error_code="page_connect_failed",
				extra={
					"selection_token": selection_token,
					"page_id": page_id,
					"connection_status": getattr(exc, "connection_status", "Error"),
					"retryable": True,
					"already_linked": already_linked,
					"channel": existing.name if existing else None,
				},
			)

		if connected.get("tenant_id") != tenant_id:
			return _public_error(
				error=_("Connector tenant does not match Omnichannel Settings"),
				error_code="tenant_mismatch",
				extra={"selection_token": selection_token},
			)
		if str(connected.get("page_id") or "").strip() != page_id:
			return _public_error(
				error=_("Connector returned a different Facebook Page than selected."),
				error_code="page_id_mismatch",
				extra={"selection_token": selection_token},
			)
		if str(connected.get("provider") or "").strip().lower() != PROVIDER_FACEBOOK:
			return _public_error(
				error=_("Connector returned an unexpected provider."),
				error_code="provider_mismatch",
				extra={"selection_token": selection_token},
			)

		page_name = str(connected.get("page_name") or page_meta.get("name") or "").strip()

		try:
			channel_name = _ensure_facebook_channel(
				page_id, page_name, reactivate=True
			)
		except Exception as exc:
			reconcile_token = _store_reconcile(
				{
					"user": frappe.session.user,
					"tenant_id": tenant_id,
					"page_id": page_id,
					"page_name": page_name,
					"facebook_user_id": facebook_user_id,
					"selection_token": selection_token,
					"connector_confirmed": True,
					"credentials_connected": bool(connected.get("credentials_connected")),
					"webhook_status": normalize_webhook_status_for_ui(connected),
					"webhook_verified": is_webhook_fully_verified(connected),
					"subscribed_fields": list(connected.get("subscribed_fields") or []),
					"webhook_error": connected.get("webhook_error"),
				}
			)
			return {
				"ok": False,
				"phase": PHASE_FAILED,
				"error": _(
					"Page credentials were saved on the Connector, but the local channel "
					"could not be created. Retry channel creation."
				),
				"error_code": "channel_create_failed",
				"reconcile_token": reconcile_token,
				"selection_token": selection_token,
				"page_id": page_id,
				"page_name": page_name,
				"credentials_connected": bool(connected.get("credentials_connected")),
				"webhook_status": normalize_webhook_status_for_ui(connected),
				"webhook_verified": is_webhook_fully_verified(connected),
				"subscribed_fields": list(connected.get("subscribed_fields") or []),
				"webhook_error": connected.get("webhook_error"),
				"messaging_ready": False,
				"messaging_delivery_tested": False,
				"retryable": True,
				"already_linked": already_linked,
				"detail": str(exc)[:300],
			}

		return _build_connect_result(
			selection_token=selection_token,
			tenant_id=tenant_id,
			page_id=page_id,
			page_name=page_name,
			channel_name=channel_name,
			connected=connected,
			already_linked=already_linked,
		)
	finally:
		_release_connect_lock(tenant_id, page_id, lock_token)


@frappe.whitelist()
def retry_facebook_page_channel(reconcile_token: str | None = None) -> dict:
	"""Complete Omnichannel Channel creation after Connector connect succeeded."""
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
			_("Facebook page reconcile belongs to another user"),
			frappe.PermissionError,
		)
	tenant_id = _settings_tenant_id()
	if not tenant_id or payload.get("tenant_id") != tenant_id:
		frappe.throw(
			_("Facebook page reconcile tenant does not match this site"),
			frappe.ValidationError,
		)

	page_id = str(payload.get("page_id") or "").strip()
	page_name = str(payload.get("page_name") or "").strip()
	if not page_id:
		return _public_error(
			error=_("Reconcile context is missing page_id."),
			error_code="reconcile_invalid",
		)

	connected_snapshot = {
		"credentials_connected": bool(
			payload.get("credentials_connected", True)
		),
		"webhook_status": str(payload.get("webhook_status") or "").strip().lower(),
		"webhook_verified": bool(payload.get("webhook_verified")),
		"subscribed_fields": list(payload.get("subscribed_fields") or []),
		"webhook_error": payload.get("webhook_error"),
		"tenant_id": tenant_id,
		"provider": PROVIDER_FACEBOOK,
		"page_id": page_id,
		"page_name": page_name,
	}

	existing = _local_channel_for_page(page_id)
	if existing:
		_delete_reconcile(reconcile_token)
		out = _build_connect_result(
			selection_token=str(payload.get("selection_token") or ""),
			tenant_id=tenant_id,
			page_id=page_id,
			page_name=existing.channel_name or page_name,
			channel_name=existing.name,
			connected=connected_snapshot,
			already_linked=True,
		)
		out["reconciled"] = True
		return out

	try:
		channel_name = _ensure_facebook_channel(
			page_id, page_name or None, reactivate=True
		)
	except Exception as exc:
		return _public_error(
			error=_("Could not create the Omnichannel Channel. Try again."),
			error_code="channel_create_failed",
			extra={
				"reconcile_token": reconcile_token,
				"retryable": True,
				"detail": str(exc)[:300],
				"credentials_connected": True,
				"webhook_status": normalize_webhook_status_for_ui(connected_snapshot),
				"webhook_verified": is_webhook_fully_verified(connected_snapshot),
			},
		)

	_delete_reconcile(reconcile_token)
	out = _build_connect_result(
		selection_token=str(payload.get("selection_token") or ""),
		tenant_id=tenant_id,
		page_id=page_id,
		page_name=page_name,
		channel_name=channel_name,
		connected=connected_snapshot,
		already_linked=False,
	)
	out["reconciled"] = True
	return out
