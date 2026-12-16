"""Facebook permanent Account & Data Deletion (Phase 3.4.10).

Admin-only, durable, cross-system purge. Disconnect remains history-preserving.
Browser never receives Connector API keys or confirmation tokens.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from meta_omnichannel.facebook_messenger.oauth import (
	PROVIDER_FACEBOOK,
	FacebookOAuthConnector,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorConflictError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
	ConnectorUnreachableError,
	ConnectorValidationError,
)
from meta_omnichannel.meta_connectors.permissions import ensure_omnichannel_admin
from meta_omnichannel.onboarding.facebook_pages import (
	LOCK_ACQUIRED,
	LOCK_BUSY,
	_acquire_connect_lock,
	_local_channel_for_page,
	_owns_connect_lock,
	_release_connect_lock,
)
from meta_omnichannel.onboarding.service import _settings_tenant_id

JOB_DOCTYPE = "Omnichannel Account Deletion Job"
CHANNEL_DOCTYPE = "Omnichannel Channel"
CONVERSATION_DOCTYPE = "Omnichannel Conversation"
MESSAGE_DOCTYPE = "Omnichannel Message"
ATTACHMENT_CHILD = "Omnichannel Message Attachment"
NOTE_DOCTYPE = "Omnichannel Note"
SYNC_LOG_DOCTYPE = "Omnichannel Sync Log"

# DocType Select options are Title Case (matches Omnichannel Channel.provider).
# Connector HTTP payloads continue to use lowercase PROVIDER_FACEBOOK ("facebook").
DOCTYPE_PROVIDER_FACEBOOK = "Facebook"
DOCTYPE_PROVIDER_OPTIONS = frozenset({"Facebook", "Instagram", "WhatsApp"})


def _connector_provider_is_facebook(value: Any) -> bool:
	"""True when a Connector/preview provider string means Facebook."""
	return str(value or "").strip().lower() == PROVIDER_FACEBOOK


def _doctype_provider_facebook() -> str:
	"""Canonical Omnichannel Account Deletion Job.provider Select value."""
	provider = str(DOCTYPE_PROVIDER_FACEBOOK or "").strip()
	if provider not in DOCTYPE_PROVIDER_OPTIONS:
		raise ValueError(f"Invalid DocType provider {provider!r}")
	return provider

ACTIVE_JOB_STATUSES = frozenset(
	{
		"confirmed",
		"connector_purged",
		"local_purge_pending",
		"local_purge_committed",
		"file_cleanup_pending",
		"completion_pending",
		"failed_retryable",
	}
)

PREVIEW_CACHE_PREFIX = "omnichannel_fb_delete_preview:"
PREVIEW_DEFAULT_TTL_SEC = 900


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


def _json_loads(raw: Any, default: Any) -> Any:
	if raw is None or raw == "":
		return default
	if isinstance(raw, (dict, list)):
		return raw
	try:
		return json.loads(raw)
	except Exception:
		return default


def _json_dumps(value: Any) -> str:
	return json.dumps(value, sort_keys=True, default=str)


def page_has_active_deletion_job(page_id: str, *, tenant_id: str | None = None) -> bool:
	"""True when a non-completed deletion job exists for this Facebook page."""
	page_id = (page_id or "").strip()
	if not page_id:
		return False
	filters: dict[str, Any] = {
		"provider": _doctype_provider_facebook(),
		"page_id": page_id,
		"lifecycle_status": ["in", list(ACTIVE_JOB_STATUSES)],
	}
	tenant = (tenant_id or _settings_tenant_id() or "").strip()
	if tenant:
		filters["tenant_id"] = tenant
	return bool(
		frappe.db.exists(JOB_DOCTYPE, filters)
		or frappe.get_all(JOB_DOCTYPE, filters=filters, limit_page_length=1)
	)


def facebook_page_write_blocked(page_id: str) -> bool:
	"""Block sync/inbound/outbound writers during active permanent deletion."""
	return page_has_active_deletion_job(page_id)


def get_active_deletion_job(page_id: str) -> dict[str, Any] | None:
	page_id = (page_id or "").strip()
	if not page_id:
		return None
	rows = frappe.get_all(
		JOB_DOCTYPE,
		filters={
			"provider": _doctype_provider_facebook(),
			"page_id": page_id,
			"lifecycle_status": ["in", list(ACTIVE_JOB_STATUSES)],
		},
		fields=[
			"name",
			"page_id",
			"page_name",
			"channel_name",
			"local_operation_id",
			"connector_deletion_operation_id",
			"lifecycle_status",
			"checkpoint",
			"error_code",
			"error_summary",
			"retry_count",
			"started_at",
		],
		order_by="modified desc",
		limit_page_length=1,
	)
	return rows[0] if rows else None


def _preview_cache_key(ref: str) -> str:
	return f"{PREVIEW_CACHE_PREFIX}{ref}"


def _store_preview_binding(payload: dict[str, Any], *, ttl: int) -> str:
	ref = secrets.token_urlsafe(24)
	frappe.cache().set_value(
		_preview_cache_key(ref),
		payload,
		expires_in_sec=max(1, ttl),
	)
	return ref


def _load_preview_binding(ref: str) -> dict[str, Any] | None:
	ref = (ref or "").strip()
	if not ref:
		return None
	raw = frappe.cache().get_value(_preview_cache_key(ref))
	return raw if isinstance(raw, dict) else None


def _delete_preview_binding(ref: str) -> None:
	ref = (ref or "").strip()
	if ref:
		try:
			frappe.cache().delete_value(_preview_cache_key(ref))
		except Exception:
			pass


def _connector_error_response(exc: ConnectorError, *, page_id: str) -> dict[str, Any]:
	code = "connector_error"
	retryable = True
	if isinstance(exc, ConnectorAuthError):
		code = "deletion_unauthorized"
	elif isinstance(exc, ConnectorForbiddenError):
		code = "deletion_feature_disabled"
		retryable = False
	elif isinstance(exc, ConnectorValidationError):
		code = "deletion_validation_failed"
		retryable = False
	elif isinstance(exc, ConnectorConflictError):
		code = "deletion_conflict"
	elif isinstance(exc, ConnectorUnreachableError):
		code = "deletion_unreachable"
	elif isinstance(exc, ConnectorServerError):
		code = "deletion_unavailable"
	return _public_error(
		error=exc.message,
		error_code=code,
		extra={"page_id": page_id, "retryable": retryable},
	)


def _count_local_scope(channel_name: str) -> dict[str, int]:
	conversations = frappe.get_all(
		CONVERSATION_DOCTYPE,
		filters={"channel": channel_name},
		pluck="name",
	)
	conv_count = len(conversations)
	msg_count = frappe.db.count(MESSAGE_DOCTYPE, {"channel": channel_name})
	note_count = 0
	attachment_count = 0
	if conversations:
		note_count = frappe.db.count(
			NOTE_DOCTYPE, {"conversation": ["in", conversations]}
		)
		messages = frappe.get_all(
			MESSAGE_DOCTYPE,
			filters={"channel": channel_name},
			pluck="name",
		)
		if messages:
			attachment_count = frappe.db.count(
				ATTACHMENT_CHILD,
				{"parent": ["in", messages], "parenttype": MESSAGE_DOCTYPE},
			)
	sync_count = frappe.db.count(SYNC_LOG_DOCTYPE, {"channel": channel_name})
	return {
		"channels": 1,
		"conversations": conv_count,
		"messages": msg_count,
		"notes": note_count,
		"attachments": attachment_count,
		"sync_logs": sync_count,
	}


def _shared_preservation_summary(channel_name: str) -> dict[str, Any]:
	"""Report Contacts/Leads linked from this channel (never auto-deleted)."""
	convs = frappe.get_all(
		CONVERSATION_DOCTYPE,
		filters={"channel": channel_name},
		fields=["crm_contact", "crm_lead"],
	)
	contacts = sorted(
		{str(r.crm_contact).strip() for r in convs if str(r.crm_contact or "").strip()}
	)
	leads = sorted(
		{str(r.crm_lead).strip() for r in convs if str(r.crm_lead or "").strip()}
	)
	return {
		"contacts_linked": len(contacts),
		"leads_linked": len(leads),
		"contacts_preserved": True,
		"leads_preserved": True,
		"note": _(
			"Manually linked Contacts and all CRM Leads are preserved. "
			"Conversation associations are removed with the conversations."
		),
	}


def _assert_local_disconnected(channel) -> dict[str, Any] | None:
	if not channel:
		return _public_error(
			error=_("No local Facebook Channel exists for this Page."),
			error_code="channel_not_found",
		)
	status = str(getattr(channel, "status", "") or "").strip()
	if status != "Disconnected" or cint(getattr(channel, "is_enabled", 0)):
		return _public_error(
			error=_(
				"Permanent deletion requires the local Channel to be Disconnected "
				"and disabled. Use Disconnect first (history-preserving)."
			),
			error_code="channel_not_disconnected",
			extra={
				"channel": getattr(channel, "name", None),
				"status": status,
				"is_enabled": bool(cint(getattr(channel, "is_enabled", 0))),
			},
		)
	return None


def _assert_connector_revoked(tenant_id: str, page_id: str) -> dict[str, Any]:
	"""Return ok payload with inventory row, or public error."""
	try:
		inventory = FacebookOAuthConnector().list_connections()
	except ConnectorError as exc:
		return _connector_error_response(exc, page_id=page_id)

	if str(inventory.get("tenant_id") or "").strip() != tenant_id:
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
			extra={"page_id": page_id},
		)
	row = None
	for item in inventory.get("connections") or []:
		if str((item or {}).get("page_id") or "").strip() == page_id:
			row = item
			break
	if not row:
		# Omitted from inventory may mean already purged — still require local disconnected.
		return {
			"ok": True,
			"connection_status": "revoked",
			"inventory_missing": True,
			"row": None,
		}
	status = str(row.get("connection_status") or "").strip().lower()
	if status == "paused":
		return _public_error(
			error=_(
				"This Facebook Page is administratively blocked. "
				"Permanent deletion is disabled."
			),
			error_code="account_paused",
			extra={"page_id": page_id},
		)
	if status == "active":
		return _public_error(
			error=_(
				"Connector still reports this Page as active. "
				"Disconnect the account before permanent deletion."
			),
			error_code="account_still_active",
			extra={"page_id": page_id},
		)
	if status != "revoked":
		return _public_error(
			error=_("Connector page status does not allow permanent deletion."),
			error_code="account_not_revoked",
			extra={"page_id": page_id, "connection_status": status},
		)
	return {"ok": True, "connection_status": "revoked", "inventory_missing": False, "row": row}


def _sanitize_job_for_ui(job: dict[str, Any] | Any) -> dict[str, Any]:
	get = job.get if isinstance(job, dict) else lambda k, d=None: getattr(job, k, d)
	return {
		"name": get("name"),
		"page_id": get("page_id"),
		"page_name": get("page_name"),
		"channel_name": get("channel_name"),
		"local_operation_id": get("local_operation_id"),
		"connector_deletion_operation_id": get("connector_deletion_operation_id"),
		"lifecycle_status": get("lifecycle_status"),
		"checkpoint": get("checkpoint"),
		"error_code": get("error_code"),
		"error_summary": get("error_summary"),
		"retry_count": cint(get("retry_count") or 0),
		"started_at": str(get("started_at") or "") or None,
		"completed_at": str(get("completed_at") or "") or None,
		"local_counts": _json_loads(get("local_counts_json"), {}),
		"connector_counts": _json_loads(get("connector_counts_json"), {}),
	}


@frappe.whitelist()
def list_facebook_account_deletion_jobs() -> dict:
	"""Admin read of pending/recent permanent deletion jobs (inventory-independent)."""
	ensure_omnichannel_admin()
	tenant_id = _settings_tenant_id()
	filters: dict[str, Any] = {"provider": _doctype_provider_facebook()}
	if tenant_id:
		filters["tenant_id"] = tenant_id
	rows = frappe.get_all(
		JOB_DOCTYPE,
		filters=filters,
		fields=[
			"name",
			"page_id",
			"page_name",
			"channel_name",
			"local_operation_id",
			"connector_deletion_operation_id",
			"lifecycle_status",
			"checkpoint",
			"error_code",
			"error_summary",
			"retry_count",
			"started_at",
			"completed_at",
			"local_counts_json",
			"connector_counts_json",
		],
		order_by="modified desc",
		limit_page_length=50,
	)
	return {
		"ok": True,
		"jobs": [_sanitize_job_for_ui(r) for r in rows],
		"count": len(rows),
	}


@frappe.whitelist()
def get_facebook_account_deletion_job(job_name: str | None = None) -> dict:
	ensure_omnichannel_admin()
	job_name = (job_name or "").strip()
	if not job_name or not frappe.db.exists(JOB_DOCTYPE, job_name):
		return _public_error(
			error=_("Deletion job not found"),
			error_code="job_not_found",
		)
	doc = frappe.get_doc(JOB_DOCTYPE, job_name)
	return {"ok": True, "job": _sanitize_job_for_ui(doc)}


@frappe.whitelist(methods=["POST"])
def preview_facebook_account_deletion(page_id: str | None = None) -> dict:
	"""Dual-system permanent deletion preview. No local destructive writes."""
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

	if page_has_active_deletion_job(page_id, tenant_id=tenant_id):
		job = get_active_deletion_job(page_id)
		return _public_error(
			error=_("A permanent deletion job is already in progress for this Page."),
			error_code="deletion_in_progress",
			extra={"page_id": page_id, "job": _sanitize_job_for_ui(job) if job else None},
		)

	channel = _local_channel_for_page(page_id)
	local_err = _assert_local_disconnected(channel)
	if local_err:
		local_err["page_id"] = page_id
		return local_err

	remote = _assert_connector_revoked(tenant_id, page_id)
	if not remote.get("ok"):
		return remote

	try:
		preview = FacebookOAuthConnector().preview_page_delete(page_id=page_id)
	except ConnectorError as exc:
		return _connector_error_response(exc, page_id=page_id)

	if str(preview.get("tenant_id") or "").strip() != tenant_id:
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
			extra={"page_id": page_id},
		)
	if str(preview.get("page_id") or "").strip() != page_id:
		return _public_error(
			error=_("Connector returned a different Facebook Page than requested."),
			error_code="page_id_mismatch",
			extra={"page_id": page_id},
		)

	channel_name = channel.name
	page_name = (
		str(preview.get("page_name") or "").strip()
		or str(getattr(channel, "channel_name", "") or getattr(channel, "external_account_name", "") or "")
		or page_id
	)
	local_counts = _count_local_scope(channel_name)
	ttl = int(preview.get("expires_in") or PREVIEW_DEFAULT_TTL_SEC)
	binding = {
		"user": frappe.session.user,
		"tenant_id": tenant_id,
		# Store DocType-canonical provider so confirm → job insert never uses
		# Connector lowercase "facebook" against the Select field.
		"provider": _doctype_provider_facebook(),
		"page_id": page_id,
		"page_name": page_name,
		"channel_name": channel_name,
		"generation": preview.get("generation"),
		"confirmation_token": preview.get("confirmation_token"),
		"connector_counts": preview.get("counts") or {},
		"local_counts": local_counts,
	}
	preview_ref = _store_preview_binding(binding, ttl=ttl)

	return {
		"ok": True,
		"page_id": page_id,
		"page_name": page_name,
		"channel_name": channel_name,
		"preview_ref": preview_ref,
		"expires_in": ttl,
		"local_counts": local_counts,
		"connector_counts": preview.get("counts") or {},
		"shared_data": _shared_preservation_summary(channel_name),
		"warnings": [
			_(
				"This permanently deletes the Facebook Channel and its exclusive "
				"conversations, messages, notes, and attachments from ERPNext."
			),
			_(
				"Original messages are not deleted from Meta Messenger. "
				"Connector backup retention is separate from this action."
			),
			_(
				"Manually linked Contacts and all CRM Leads are preserved."
			),
		],
		"typed_confirmation_required": page_name,
		"message": _("Review the deletion preview and type the Page name to confirm."),
	}


@frappe.whitelist(methods=["POST"])
def confirm_facebook_account_deletion(
	page_id: str | None = None,
	preview_ref: str | None = None,
	typed_confirmation: str | None = None,
) -> dict:
	"""Confirm permanent deletion: persist job, then orchestrate Connector + local purge."""
	ensure_omnichannel_admin()
	page_id = (page_id or "").strip()
	preview_ref = (preview_ref or "").strip()
	typed = (typed_confirmation or "").strip()
	if not page_id or not preview_ref:
		return _public_error(
			error=_("page_id and preview_ref are required"),
			error_code="confirmation_required",
		)

	tenant_id = _settings_tenant_id()
	if not tenant_id:
		frappe.throw(_("Connector Tenant ID is required"), frappe.ValidationError)

	binding = _load_preview_binding(preview_ref)
	if not binding:
		return _public_error(
			error=_("Deletion preview expired or is invalid. Run preview again."),
			error_code="preview_expired",
			extra={"page_id": page_id, "retryable": True},
		)

	if binding.get("user") != frappe.session.user:
		return _public_error(
			error=_("Deletion preview belongs to a different administrator."),
			error_code="preview_user_mismatch",
		)
	if str(binding.get("tenant_id") or "") != tenant_id:
		return _public_error(
			error=_("Deletion preview tenant mismatch."),
			error_code="preview_tenant_mismatch",
		)
	if str(binding.get("page_id") or "") != page_id:
		return _public_error(
			error=_("Deletion preview Page mismatch."),
			error_code="preview_page_mismatch",
		)
	if not _connector_provider_is_facebook(binding.get("provider")):
		return _public_error(
			error=_("Deletion preview provider mismatch."),
			error_code="preview_provider_mismatch",
		)

	expected_name = str(binding.get("page_name") or "").strip()
	if not typed or typed != expected_name:
		return _public_error(
			error=_("Type the exact Facebook Page name to confirm permanent deletion."),
			error_code="typed_confirmation_mismatch",
			extra={"page_id": page_id},
		)

	if page_has_active_deletion_job(page_id, tenant_id=tenant_id):
		return _public_error(
			error=_("A permanent deletion job is already in progress for this Page."),
			error_code="deletion_in_progress",
			extra={"page_id": page_id},
		)

	channel = _local_channel_for_page(page_id)
	local_err = _assert_local_disconnected(channel)
	if local_err:
		return local_err
	if channel.name != str(binding.get("channel_name") or ""):
		return _public_error(
			error=_("Local Channel identity changed since preview. Run preview again."),
			error_code="channel_identity_mismatch",
			extra={"page_id": page_id},
		)

	remote = _assert_connector_revoked(tenant_id, page_id)
	if not remote.get("ok"):
		return remote

	confirmation_token = str(binding.get("confirmation_token") or "").strip()
	if not confirmation_token:
		_delete_preview_binding(preview_ref)
		return _public_error(
			error=_("Deletion confirmation token missing. Run preview again."),
			error_code="preview_token_missing",
			extra={"retryable": True},
		)

	local_operation_id = secrets.token_hex(16)
	job_provider = _doctype_provider_facebook()
	if job_provider not in DOCTYPE_PROVIDER_OPTIONS:
		return _public_error(
			error=_("Invalid deletion job provider."),
			error_code="invalid_provider",
			extra={"page_id": page_id},
		)
	job = frappe.get_doc(
		{
			"doctype": JOB_DOCTYPE,
			"tenant_id": tenant_id,
			"provider": job_provider,
			"page_id": page_id,
			"page_name": expected_name,
			"channel_name": channel.name,
			"local_operation_id": local_operation_id,
			"connector_generation": binding.get("generation"),
			"lifecycle_status": "confirmed",
			"checkpoint": "confirmed",
			"retry_count": 0,
			"local_counts_json": _json_dumps(binding.get("local_counts") or {}),
			"connector_counts_json": _json_dumps(binding.get("connector_counts") or {}),
			"file_cleanup_manifest": "[]",
			"created_by_user": frappe.session.user,
			"started_at": now_datetime(),
		}
	)
	try:
		job.insert(ignore_permissions=True)
	except Exception as exc:
		# Never call Connector delete if the durable job cannot be persisted.
		frappe.db.rollback()
		_delete_preview_binding(preview_ref)
		msg = str(exc)
		if "provider" in msg.lower() and (
			"facebook" in msg.lower() or "should be one of" in msg.lower()
		):
			return _public_error(
				error=_("Deletion job provider validation failed. No Connector purge was started."),
				error_code="provider_validation_failed",
				extra={"page_id": page_id, "retryable": True},
			)
		return _public_error(
			error=_("Could not create the deletion job. No Connector purge was started."),
			error_code="job_insert_failed",
			extra={"page_id": page_id, "retryable": True},
		)
	frappe.db.commit()
	_delete_preview_binding(preview_ref)

	# Network work after durable job commit.
	return _run_deletion_pipeline(job.name, confirmation_token=confirmation_token)


@frappe.whitelist(methods=["POST"])
def resume_facebook_account_deletion(job_name: str | None = None) -> dict:
	"""Resume a failed_retryable (or interrupted) deletion job."""
	ensure_omnichannel_admin()
	job_name = (job_name or "").strip()
	if not job_name or not frappe.db.exists(JOB_DOCTYPE, job_name):
		return _public_error(
			error=_("Deletion job not found"),
			error_code="job_not_found",
		)
	doc = frappe.get_doc(JOB_DOCTYPE, job_name)
	if doc.lifecycle_status == "completed":
		return {
			"ok": True,
			"job": _sanitize_job_for_ui(doc),
			"message": _("Deletion already completed."),
		}
	if doc.lifecycle_status not in ACTIVE_JOB_STATUSES:
		return _public_error(
			error=_("Deletion job cannot be resumed from this state."),
			error_code="job_not_resumable",
		)
	doc.db_set("retry_count", cint(doc.retry_count) + 1, update_modified=True)
	frappe.db.commit()
	return _run_deletion_pipeline(job_name, confirmation_token=None)


def _mark_job_failed(job_name: str, *, error_code: str, error_summary: str) -> None:
	frappe.db.set_value(
		JOB_DOCTYPE,
		job_name,
		{
			"lifecycle_status": "failed_retryable",
			"error_code": (error_code or "")[:140],
			"error_summary": (error_summary or "")[:240],
		},
		update_modified=True,
	)
	frappe.db.commit()


def _set_job_checkpoint(
	job_name: str,
	*,
	lifecycle_status: str,
	checkpoint: str,
	extra: dict[str, Any] | None = None,
) -> None:
	values: dict[str, Any] = {
		"lifecycle_status": lifecycle_status,
		"checkpoint": checkpoint,
		"error_code": "",
		"error_summary": "",
	}
	if extra:
		values.update(extra)
	frappe.db.set_value(JOB_DOCTYPE, job_name, values, update_modified=True)
	frappe.db.commit()


def _run_deletion_pipeline(
	job_name: str, *, confirmation_token: str | None
) -> dict[str, Any]:
	doc = frappe.get_doc(JOB_DOCTYPE, job_name)
	page_id = str(doc.page_id or "").strip()
	tenant_id = str(doc.tenant_id or "").strip()
	channel_name = str(doc.channel_name or "").strip()

	lock_token, lock_status = _acquire_connect_lock(tenant_id, page_id)
	if lock_status == LOCK_BUSY:
		_mark_job_failed(
			job_name,
			error_code="connection_in_progress",
			error_summary="Page lock busy; retry shortly.",
		)
		return _public_error(
			error=_("A connection change for this page is already in progress."),
			error_code="connection_in_progress",
			extra={"page_id": page_id, "job": _sanitize_job_for_ui(frappe.get_doc(JOB_DOCTYPE, job_name)), "retryable": True},
		)
	if lock_status != LOCK_ACQUIRED or not lock_token:
		_mark_job_failed(
			job_name,
			error_code="connection_lock_unavailable",
			error_summary="Could not acquire page lock.",
		)
		return _public_error(
			error=_("Could not start deletion because the lock service is unavailable."),
			error_code="connection_lock_unavailable",
			extra={"page_id": page_id, "retryable": True},
		)

	try:
		status = str(doc.lifecycle_status or "")
		checkpoint = str(doc.checkpoint or "")
		local_done = {
			"local_purge_committed",
			"file_cleanup_pending",
			"completion_pending",
			"completed",
		}

		# Before local purge: recover/verify Connector purge. When
		# connector_deletion_operation_id is set, this GETs operation status and
		# never repeats POST /delete. Resume of failed_retryable jobs always
		# re-enters here so a partially completed remote purge is reused.
		if checkpoint not in local_done and status in {
			"confirmed",
			"failed_retryable",
			"connector_purged",
			"local_purge_pending",
		}:
			result = _ensure_connector_purged(doc, confirmation_token=confirmation_token)
			if not result.get("ok"):
				return result
			doc = frappe.get_doc(JOB_DOCTYPE, job_name)
			status = str(doc.lifecycle_status or "")
			checkpoint = str(doc.checkpoint or "")

		if checkpoint not in local_done and status in {
			"connector_purged",
			"local_purge_pending",
			"failed_retryable",
		}:
			# Re-enter local purge when checkpoint is before committed.
			doc = frappe.get_doc(JOB_DOCTYPE, job_name)
			checkpoint = str(doc.checkpoint or "")
			if checkpoint not in local_done:
				if not _owns_connect_lock(tenant_id, page_id, lock_token):
					_mark_job_failed(
						job_name,
						error_code="lock_ownership_lost",
						error_summary="Page lock ownership lost before local purge.",
					)
					return _public_error(
						error=_("Deletion lock ownership was lost. Retry the job."),
						error_code="lock_ownership_lost",
						extra={"page_id": page_id, "retryable": True},
					)
				_set_job_checkpoint(
					job_name,
					lifecycle_status="local_purge_pending",
					checkpoint="local_purge_pending",
				)
				purge = _execute_local_purge(channel_name, page_id=page_id)
				if not purge.get("ok"):
					_mark_job_failed(
						job_name,
						error_code=purge.get("error_code") or "local_purge_failed",
						error_summary=purge.get("error") or "Local purge failed",
					)
					return _public_error(
						error=purge.get("error") or _("Local purge failed"),
						error_code=purge.get("error_code") or "local_purge_failed",
						extra={
							"page_id": page_id,
							"job": _sanitize_job_for_ui(frappe.get_doc(JOB_DOCTYPE, job_name)),
							"retryable": True,
						},
					)
				_set_job_checkpoint(
					job_name,
					lifecycle_status="local_purge_committed",
					checkpoint="local_purge_committed",
					extra={
						"file_cleanup_manifest": _json_dumps(purge.get("file_manifest") or [])
					},
				)

		doc = frappe.get_doc(JOB_DOCTYPE, job_name)
		status = str(doc.lifecycle_status or "")
		if status in {
			"local_purge_committed",
			"file_cleanup_pending",
			"failed_retryable",
		}:
			_set_job_checkpoint(
				job_name,
				lifecycle_status="file_cleanup_pending",
				checkpoint="file_cleanup_pending",
			)
			manifest = _json_loads(doc.file_cleanup_manifest, [])
			cleanup = _cleanup_exclusive_files(manifest)
			if not cleanup.get("ok"):
				_mark_job_failed(
					job_name,
					error_code="file_cleanup_incomplete",
					error_summary=cleanup.get("error") or "File cleanup incomplete",
				)
				# Persist remaining manifest for resume.
				frappe.db.set_value(
					JOB_DOCTYPE,
					job_name,
					{"file_cleanup_manifest": _json_dumps(cleanup.get("remaining") or [])},
					update_modified=True,
				)
				frappe.db.commit()
				return _public_error(
					error=_("Exclusive file cleanup is incomplete. Retry to continue."),
					error_code="file_cleanup_incomplete",
					extra={
						"page_id": page_id,
						"job": _sanitize_job_for_ui(frappe.get_doc(JOB_DOCTYPE, job_name)),
						"retryable": True,
					},
				)
			_clear_page_profile_cache(page_id)
			_set_job_checkpoint(
				job_name,
				lifecycle_status="completion_pending",
				checkpoint="completion_pending",
				extra={"file_cleanup_manifest": "[]"},
			)

		doc = frappe.get_doc(JOB_DOCTYPE, job_name)
		if str(doc.lifecycle_status or "") in {"completion_pending", "failed_retryable"}:
			complete = _complete_connector_operation(doc)
			if not complete.get("ok"):
				return complete

		doc = frappe.get_doc(JOB_DOCTYPE, job_name)
		return {
			"ok": True,
			"job": _sanitize_job_for_ui(doc),
			"message": _("Account and data deletion completed."),
			"cross_system_complete": True,
		}
	finally:
		_release_connect_lock(tenant_id, page_id, lock_token)


def _ensure_connector_purged(doc, *, confirmation_token: str | None) -> dict[str, Any]:
	job_name = doc.name
	page_id = str(doc.page_id or "").strip()
	tenant_id = str(doc.tenant_id or "").strip()
	oauth = FacebookOAuthConnector()

	# Prefer recovery when an operation id may already exist, or token missing (resume).
	if doc.connector_deletion_operation_id or not confirmation_token:
		try:
			op = oauth.get_page_delete_operation(
				page_id=page_id,
				deletion_operation_id=doc.connector_deletion_operation_id or None,
			)
		except ConnectorError as exc:
			_mark_job_failed(
				job_name,
				error_code="operation_recovery_failed",
				error_summary=exc.message,
			)
			return _connector_error_response(exc, page_id=page_id)

		if str(op.get("tenant_id") or "").strip() != tenant_id:
			_mark_job_failed(
				job_name,
				error_code="tenant_mismatch",
				error_summary="Recovered operation tenant mismatch",
			)
			return _public_error(
				error=_("Recovered Connector operation tenant mismatch."),
				error_code="tenant_mismatch",
				extra={"page_id": page_id},
			)
		if str(op.get("page_id") or "").strip() != page_id:
			_mark_job_failed(
				job_name,
				error_code="page_id_mismatch",
				error_summary="Recovered operation page mismatch",
			)
			return _public_error(
				error=_("Recovered Connector operation Page mismatch."),
				error_code="page_id_mismatch",
				extra={"page_id": page_id},
			)
		gen = str(doc.connector_generation or "").strip()
		op_gen = str(op.get("generation") or "").strip()
		if gen and op_gen and gen != op_gen:
			_mark_job_failed(
				job_name,
				error_code="generation_mismatch",
				error_summary="Recovered operation generation mismatch",
			)
			return _public_error(
				error=_("Recovered Connector operation does not match this deletion job."),
				error_code="generation_mismatch",
				extra={"page_id": page_id},
			)
		lifecycle = str(op.get("lifecycle_status") or "").strip().lower()
		if lifecycle not in {
			"connector_purged",
			"local_purge_pending",
			"local_purge_committed",
			"file_cleanup_pending",
			"completion_pending",
			"completed",
		}:
			_mark_job_failed(
				job_name,
				error_code="operation_not_purged",
				error_summary=f"Unexpected lifecycle {lifecycle}",
			)
			return _public_error(
				error=_("Connector operation is not in a purged state yet."),
				error_code="operation_not_purged",
				extra={"page_id": page_id, "retryable": True},
			)
		_set_job_checkpoint(
			job_name,
			lifecycle_status="connector_purged",
			checkpoint="connector_purged",
			extra={
				"connector_deletion_operation_id": op.get("deletion_operation_id"),
				"connector_counts_json": _json_dumps(op.get("counts") or {}),
			},
		)
		return {"ok": True}

	try:
		deleted = oauth.delete_page(
			page_id=page_id, confirmation_token=confirmation_token or ""
		)
	except ConnectorError as exc:
		# Lost/ambiguous response: try operation recovery before failing.
		try:
			op = oauth.get_page_delete_operation(page_id=page_id)
			if (
				str(op.get("page_id") or "").strip() == page_id
				and str(op.get("tenant_id") or "").strip() == tenant_id
			):
				_set_job_checkpoint(
					job_name,
					lifecycle_status="connector_purged",
					checkpoint="connector_purged",
					extra={
						"connector_deletion_operation_id": op.get("deletion_operation_id"),
						"connector_counts_json": _json_dumps(op.get("counts") or {}),
					},
				)
				return {"ok": True}
		except ConnectorError:
			pass
		_mark_job_failed(
			job_name,
			error_code="connector_delete_failed",
			error_summary=exc.message,
		)
		return _connector_error_response(exc, page_id=page_id)

	if str(deleted.get("tenant_id") or "").strip() != tenant_id:
		_mark_job_failed(
			job_name,
			error_code="tenant_mismatch",
			error_summary="Delete response tenant mismatch",
		)
		return _public_error(
			error=_("Connector tenant does not match Omnichannel Settings"),
			error_code="tenant_mismatch",
			extra={"page_id": page_id},
		)
	if str(deleted.get("page_id") or "").strip() != page_id:
		_mark_job_failed(
			job_name,
			error_code="page_id_mismatch",
			error_summary="Delete response page mismatch",
		)
		return _public_error(
			error=_("Connector returned a different Facebook Page than requested."),
			error_code="page_id_mismatch",
			extra={"page_id": page_id},
		)

	_set_job_checkpoint(
		job_name,
		lifecycle_status="connector_purged",
		checkpoint="connector_purged",
		extra={
			"connector_deletion_operation_id": deleted.get("deletion_operation_id"),
			"connector_counts_json": _json_dumps(deleted.get("counts") or {}),
		},
	)
	return {"ok": True}


def _collect_file_manifest(channel_name: str) -> list[str]:
	messages = frappe.get_all(
		MESSAGE_DOCTYPE,
		filters={"channel": channel_name},
		pluck="name",
	)
	if not messages:
		return []
	rows = frappe.get_all(
		ATTACHMENT_CHILD,
		filters={"parent": ["in", messages], "parenttype": MESSAGE_DOCTYPE},
		fields=["file"],
	)
	files = sorted(
		{str(r.file).strip() for r in rows if str(r.file or "").strip()}
	)
	return files


def _file_is_exclusive(file_name: str, *, channel_message_names: set[str]) -> bool:
	"""Fail closed: exclusive only when File attaches solely to our messages."""
	meta = frappe.db.get_value(
		"File",
		file_name,
		["name", "file_url", "attached_to_doctype", "attached_to_name", "is_private"],
		as_dict=True,
	)
	if not meta:
		return False
	attached_doctype = str(meta.attached_to_doctype or "").strip()
	attached_name = str(meta.attached_to_name or "").strip()
	if attached_doctype == MESSAGE_DOCTYPE and attached_name not in channel_message_names:
		return False
	if attached_doctype and attached_doctype != MESSAGE_DOCTYPE:
		return False
	# Other attachment child rows referencing same File outside this channel.
	others = frappe.get_all(
		ATTACHMENT_CHILD,
		filters={"file": file_name, "parenttype": MESSAGE_DOCTYPE},
		fields=["parent"],
		limit_page_length=50,
	)
	for row in others:
		parent = str(row.parent or "").strip()
		if parent and parent not in channel_message_names:
			return False
	# Same private URL used by another File doc.
	file_url = str(meta.file_url or "").strip()
	if file_url.startswith("/private/files/"):
		twins = frappe.get_all(
			"File",
			filters={"file_url": file_url, "name": ["!=", file_name]},
			pluck="name",
			limit_page_length=5,
		)
		if twins:
			return False
	return True


def _delete_docs_if_exist(doctype: str, names: list[str]) -> None:
	for name in names:
		name = str(name or "").strip()
		if name and frappe.db.exists(doctype, name):
			frappe.delete_doc(doctype, name, ignore_permissions=True, force=False)


def _collect_dynamic_link_names(
	*, doctype: str, reference_doctype: str, reference_names: list[str]
) -> list[str]:
	"""Collect Comment / ToDo / Notification Log style dynamic references."""
	if not reference_names:
		return []
	# DocType field names differ slightly across Version / Comment / ToDo / Notification Log.
	field_pairs = {
		"Comment": ("reference_doctype", "reference_name"),
		"ToDo": ("reference_type", "reference_name"),
		"Notification Log": ("document_type", "document_name"),
		"Version": ("ref_doctype", "docname"),
	}
	pair = field_pairs.get(doctype)
	if not pair:
		return []
	ref_type_field, ref_name_field = pair
	try:
		return frappe.get_all(
			doctype,
			filters={
				ref_type_field: reference_doctype,
				ref_name_field: ["in", reference_names],
			},
			pluck="name",
			limit_page_length=5000,
		)
	except Exception:
		return []


def _collect_scoped_sync_logs(
	*, channel_name: str, conversations: list[str]
) -> dict[str, Any]:
	"""Collect Sync Logs for this Channel/Conversations; fail closed on conflicts.

	Sync Log has Link fields to both Channel and Conversation. Conversation-linked
	logs must be deleted before Conversations even when ``channel`` is empty.
	A log that points at our Conversation but a *different* Channel is a conflict.
	"""
	by_channel = frappe.get_all(
		SYNC_LOG_DOCTYPE,
		filters={"channel": channel_name},
		fields=["name", "channel", "conversation"],
		limit_page_length=10000,
	)
	by_conversation: list[Any] = []
	if conversations:
		by_conversation = frappe.get_all(
			SYNC_LOG_DOCTYPE,
			filters={"conversation": ["in", conversations]},
			fields=["name", "channel", "conversation"],
			limit_page_length=10000,
		)

	conversation_set = set(conversations)
	merged: dict[str, Any] = {}
	for row in list(by_channel) + list(by_conversation):
		if isinstance(row, dict):
			name = str(row.get("name") or "").strip()
			channel = str(row.get("channel") or "").strip()
			conversation = str(row.get("conversation") or "").strip()
		else:
			name = str(getattr(row, "name", "") or "").strip()
			channel = str(getattr(row, "channel", "") or "").strip()
			conversation = str(getattr(row, "conversation", "") or "").strip()
		if not name:
			continue
		# Fail closed: conversation belongs to our channel, but Sync Log points elsewhere.
		if conversation and conversation in conversation_set:
			if channel and channel != channel_name:
				return {
					"ok": False,
					"error": _(
						"Sync Log {0} links conversation {1} to a different Channel {2}"
					).format(name, conversation, channel),
					"error_code": "sync_log_channel_conflict",
					"names": [],
				}
		merged[name] = {"name": name, "channel": channel, "conversation": conversation}

	return {"ok": True, "names": sorted(merged.keys()), "rows": list(merged.values())}


def _execute_local_purge(channel_name: str, *, page_id: str) -> dict[str, Any]:
	"""Delete scoped DocTypes in dependency order inside one DB transaction.

	Order (derived from Link relationships):
	1. Collect manifests (messages, conversations, sync logs, notes, dynamic links, files)
	2. Detach exclusive File links (prevent premature disk deletion via hooks)
	3. Notes → Notification Log / Comment / ToDo / Version for scoped docs
	4. Sync Logs (Channel **or** Conversation links) — before Conversations/Channel
	5. Messages (child Attachments cascade with parent)
	6. Conversations (Contact/Lead Links are cleared with the Conversation; Contacts/Leads preserved)
	7. Channel
	8. Commit — physical File cleanup happens only after this returns successfully
	"""
	if not channel_name or not frappe.db.exists(CHANNEL_DOCTYPE, channel_name):
		# Channel already gone — treat as success for idempotent resume.
		return {"ok": True, "file_manifest": []}

	channel = frappe.db.get_value(
		CHANNEL_DOCTYPE,
		channel_name,
		["name", "provider", "external_account_id"],
		as_dict=True,
	)
	if not channel or str(channel.provider) != "Facebook":
		return {
			"ok": False,
			"error": _("Channel provider mismatch"),
			"error_code": "channel_provider_mismatch",
		}
	if str(channel.external_account_id or "").strip() != page_id:
		return {
			"ok": False,
			"error": _("Channel Page ID mismatch"),
			"error_code": "channel_page_mismatch",
		}

	conversations = frappe.get_all(
		CONVERSATION_DOCTYPE,
		filters={"channel": channel_name},
		pluck="name",
	)
	messages = frappe.get_all(
		MESSAGE_DOCTYPE,
		filters={"channel": channel_name},
		pluck="name",
	)
	message_set = set(messages)
	file_candidates = _collect_file_manifest(channel_name)
	exclusive_files = [
		f for f in file_candidates if _file_is_exclusive(f, channel_message_names=message_set)
	]

	sync_scope = _collect_scoped_sync_logs(
		channel_name=channel_name, conversations=conversations
	)
	if not sync_scope.get("ok"):
		return {
			"ok": False,
			"error": sync_scope.get("error") or _("Sync Log conflict"),
			"error_code": sync_scope.get("error_code") or "sync_log_channel_conflict",
		}
	sync_log_names = list(sync_scope.get("names") or [])

	notes: list[str] = []
	if conversations:
		notes = frappe.get_all(
			NOTE_DOCTYPE,
			filters={"conversation": ["in", conversations]},
			pluck="name",
		)

	# Dynamic-link dependents (best-effort collection; missing DocTypes are ignored).
	scoped_refs: list[tuple[str, list[str]]] = [
		(MESSAGE_DOCTYPE, messages),
		(CONVERSATION_DOCTYPE, conversations),
		(CHANNEL_DOCTYPE, [channel_name]),
		(NOTE_DOCTYPE, notes),
		(SYNC_LOG_DOCTYPE, sync_log_names),
	]
	notification_names: list[str] = []
	comment_names: list[str] = []
	todo_names: list[str] = []
	version_names: list[str] = []
	for ref_dt, ref_names in scoped_refs:
		notification_names.extend(
			_collect_dynamic_link_names(
				doctype="Notification Log",
				reference_doctype=ref_dt,
				reference_names=ref_names,
			)
		)
		comment_names.extend(
			_collect_dynamic_link_names(
				doctype="Comment",
				reference_doctype=ref_dt,
				reference_names=ref_names,
			)
		)
		todo_names.extend(
			_collect_dynamic_link_names(
				doctype="ToDo",
				reference_doctype=ref_dt,
				reference_names=ref_names,
			)
		)
		version_names.extend(
			_collect_dynamic_link_names(
				doctype="Version",
				reference_doctype=ref_dt,
				reference_names=ref_names,
			)
		)

	try:
		# Detach Files from messages before delete so Frappe hooks do not
		# race-delete disk files inside the DB transaction.
		if exclusive_files:
			for fname in exclusive_files:
				frappe.db.set_value(
					"File",
					fname,
					{"attached_to_doctype": None, "attached_to_name": None},
					update_modified=False,
				)
			# Clear child file links
			if messages:
				frappe.db.sql(
					"""
					UPDATE `tabOmnichannel Message Attachment`
					SET file = NULL
					WHERE parenttype = %s AND parent IN ({})
					""".format(",".join(["%s"] * len(messages))),
					tuple([MESSAGE_DOCTYPE, *messages]),
				)

		_delete_docs_if_exist(NOTE_DOCTYPE, notes)
		_delete_docs_if_exist("Notification Log", sorted(set(notification_names)))
		_delete_docs_if_exist("Comment", sorted(set(comment_names)))
		_delete_docs_if_exist("ToDo", sorted(set(todo_names)))
		_delete_docs_if_exist("Version", sorted(set(version_names)))

		# Sync Logs before Conversations / Channel (Link constraints).
		_delete_docs_if_exist(SYNC_LOG_DOCTYPE, sync_log_names)

		_delete_docs_if_exist(MESSAGE_DOCTYPE, messages)
		_delete_docs_if_exist(CONVERSATION_DOCTYPE, conversations)
		frappe.delete_doc(CHANNEL_DOCTYPE, channel_name, ignore_permissions=True, force=False)
		frappe.db.commit()
	except Exception as exc:
		frappe.db.rollback()
		return {
			"ok": False,
			"error": _("Local database purge failed"),
			"error_code": "local_purge_failed",
			"detail": str(exc)[:160],
		}

	# Verify scoped leftovers (after successful commit).
	if frappe.db.exists(CHANNEL_DOCTYPE, channel_name):
		return {
			"ok": False,
			"error": _("Channel still present after purge"),
			"error_code": "local_purge_incomplete",
		}
	if frappe.db.count(MESSAGE_DOCTYPE, {"channel": channel_name}):
		return {
			"ok": False,
			"error": _("Messages remain after purge"),
			"error_code": "local_purge_incomplete",
		}
	if frappe.db.count(CONVERSATION_DOCTYPE, {"channel": channel_name}):
		return {
			"ok": False,
			"error": _("Conversations remain after purge"),
			"error_code": "local_purge_incomplete",
		}
	if frappe.db.count(SYNC_LOG_DOCTYPE, {"channel": channel_name}):
		return {
			"ok": False,
			"error": _("Channel-linked Sync Logs remain after purge"),
			"error_code": "local_purge_incomplete",
		}
	if conversations and frappe.db.count(
		SYNC_LOG_DOCTYPE, {"conversation": ["in", conversations]}
	):
		return {
			"ok": False,
			"error": _("Conversation-linked Sync Logs remain after purge"),
			"error_code": "local_purge_incomplete",
		}

	return {"ok": True, "file_manifest": exclusive_files}


def _cleanup_exclusive_files(manifest: list[str]) -> dict[str, Any]:
	remaining: list[str] = []
	for file_name in manifest or []:
		name = str(file_name or "").strip()
		if not name:
			continue
		if not frappe.db.exists("File", name):
			continue
		# Re-check exclusivity after DB purge (no channel messages left).
		if not _file_is_exclusive(name, channel_message_names=set()):
			# Shared — preserve.
			continue
		try:
			# Prefer Frappe delete_doc for File (handles disk when safe).
			frappe.delete_doc("File", name, ignore_permissions=True, force=False)
			frappe.db.commit()
		except Exception:
			remaining.append(name)
	if remaining:
		return {
			"ok": False,
			"error": "One or more exclusive files could not be removed",
			"remaining": remaining,
		}
	return {"ok": True, "remaining": []}


def _clear_page_profile_cache(page_id: str) -> None:
	page_id = (page_id or "").strip()
	if not page_id:
		return
	try:
		# Best-effort: delete known key pattern via cache API when supported.
		cache = frappe.cache()
		prefix = f"omnichannel:fb_customer_profile:{page_id}:"
		# Without Redis SCAN helpers, clear is best-effort for exact keys only.
		# Writers are gated during purge; TTL expires residual entries.
		if hasattr(cache, "delete_keys"):
			cache.delete_keys(prefix)
	except Exception:
		pass


def _complete_connector_operation(doc) -> dict[str, Any]:
	job_name = doc.name
	page_id = str(doc.page_id or "").strip()
	op_id = str(doc.connector_deletion_operation_id or "").strip()
	if not op_id:
		_mark_job_failed(
			job_name,
			error_code="missing_operation_id",
			error_summary="Connector deletion_operation_id missing",
		)
		return _public_error(
			error=_("Connector deletion operation id is missing."),
			error_code="missing_operation_id",
			extra={"page_id": page_id, "retryable": True},
		)
	oauth = FacebookOAuthConnector()
	try:
		result = oauth.complete_page_delete(deletion_operation_id=op_id)
	except ConnectorError as exc:
		# Recover via operation GET.
		try:
			op = oauth.get_page_delete_operation(deletion_operation_id=op_id)
			if op.get("cross_system_complete") or str(op.get("lifecycle_status") or "") == "completed":
				result = op
			else:
				_mark_job_failed(
					job_name,
					error_code="completion_failed",
					error_summary=exc.message,
				)
				return _connector_error_response(exc, page_id=page_id)
		except ConnectorError as exc2:
			_mark_job_failed(
				job_name,
				error_code="completion_failed",
				error_summary=exc2.message,
			)
			return _connector_error_response(exc2, page_id=page_id)

	if str(result.get("deletion_operation_id") or "").strip() not in {"", op_id}:
		if str(result.get("deletion_operation_id") or "").strip() != op_id:
			_mark_job_failed(
				job_name,
				error_code="operation_id_mismatch",
				error_summary="Completion response operation mismatch",
			)
			return _public_error(
				error=_("Connector completion returned a different operation id."),
				error_code="operation_id_mismatch",
				extra={"page_id": page_id},
			)

	_set_job_checkpoint(
		job_name,
		lifecycle_status="completed",
		checkpoint="completed",
		extra={"completed_at": now_datetime()},
	)
	return {"ok": True}
