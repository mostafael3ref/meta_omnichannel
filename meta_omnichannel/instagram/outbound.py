"""Outbound Instagram text sending with local persistence and idempotency.

Uses ``InstagramConnectorAdapter.send_text`` (Phase 1). Does not publish Real-Time,
modify inbound/sync, or enable Inbox UI wiring.

Reservation fence: unique ``idempotency_key`` is a fixed-length, text-independent
Instagram key (``oc-ig:`` + full SHA-256 hex, 70 chars ≤ Connector max 128).
Content identity is a separate fixed-length SHA-256 stored in ``raw_payload_hash``;
same-nonce / different-text conflicts require an exact text match (fingerprints alone
never authorize a dedupe).
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

import frappe
from frappe import _
from frappe.utils import now_datetime

from meta_omnichannel.instagram.adapter import (
	_SEND_ACCOUNT_ID_MAX_LEN,
	_SEND_IDEMPOTENCY_KEY_MAX_LEN,
	_SEND_IDEMPOTENCY_KEY_MIN_LEN,
	_SEND_RECIPIENT_ID_MAX_LEN,
	_SEND_TEXT_MAX_LEN,
	InstagramConnectorAdapter,
)
from meta_omnichannel.instagram.sync import (
	PREVIEW_MAX_LEN,
	PROVIDER,
	_reconcile_outbound_reservation_from_history,
	normalize_instagram_external_message_id,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorServerError,
	ConnectorUnreachableError,
)
from meta_omnichannel.permissions import (
	ensure_omnichannel_agent,
	has_conversation_permission,
)

_CONFIRMED_OK = frozenset({"Sent", "Delivered", "Read"})
_UNCERTAIN = frozenset({"Unknown", "Queued", "Pending"})
_UNCERTAIN_EXCEPTIONS = (ConnectorUnreachableError, ConnectorServerError)
_CONNECTED_STATUS = "Connected"
_CLIENT_NONCE_MAX_LEN = 100
_RESERVATION_KEY_PREFIX = "oc-ig:"
_CONTENT_FP_PREFIX = "ig-txt:"

# Safe, fixed API / persistence messages (never raw exception strings).
_MSG_UNCERTAIN = _("Delivery has not been confirmed")
_MSG_FAILED = _("Message could not be delivered")
_MSG_CONFLICT = _("This send nonce was already used with different message text")
_MSG_PERSIST = _("Delivery was accepted but local confirmation is incomplete")


def _length_prefixed(parts: list[str]) -> bytes:
	"""Unambiguous serialization: ``len\\0value`` for each part (UTF-8)."""
	out = bytearray()
	for part in parts:
		raw = part.encode("utf-8")
		out.extend(str(len(raw)).encode("ascii"))
		out.append(0)
		out.extend(raw)
	return bytes(out)


def build_instagram_text_reservation_key(
	*, conversation_name: str, client_nonce: str
) -> str:
	"""Fixed-length unique key for one conversation + nonce (text-independent).

	Format: ``oc-ig:`` + full SHA-256 hex digest (70 characters). No truncation of
	the digest. Compatible with Connector ``idempotency_key`` max length 128 and the
	Omnichannel Message Data field (140).
	"""
	conversation_name = (conversation_name or "").strip()
	client_nonce = (client_nonce or "").strip()
	if not conversation_name or not client_nonce:
		raise ValueError("conversation_name and client_nonce are required")
	digest = hashlib.sha256(
		_length_prefixed([conversation_name, client_nonce])
	).hexdigest()
	key = f"{_RESERVATION_KEY_PREFIX}{digest}"
	if len(key) > _SEND_IDEMPOTENCY_KEY_MAX_LEN:
		raise ValueError("reservation key exceeds connector maximum length")
	return key


def build_instagram_text_content_fingerprint(
	*, conversation_name: str, text: str, client_nonce: str
) -> str:
	"""Fixed-length content fingerprint for ``raw_payload_hash`` (Data ≤ 140).

	``ig-txt:`` + full SHA-256 hex (71 chars). Never truncated. Dedupe decisions
	still require exact ``text_content`` equality under the same reservation.
	"""
	digest = hashlib.sha256(
		_length_prefixed([conversation_name, text, client_nonce])
	).hexdigest()
	return f"{_CONTENT_FP_PREFIX}{digest}"


def _is_duplicate_idempotency_error(exc: BaseException) -> bool:
	"""True when insert lost a race on the unique idempotency_key."""
	name = type(exc).__name__
	if name in ("UniqueValidationError", "DuplicateEntryError", "IntegrityError"):
		return True
	msg = str(exc).lower()
	return "duplicate" in msg and ("idempotency" in msg or "unique" in msg or "entry" in msg)


def _is_duplicate_external_id_error(exc: BaseException) -> bool:
	name = type(exc).__name__
	if name in ("UniqueValidationError", "DuplicateEntryError", "IntegrityError"):
		msg = str(exc).lower()
		return "external_message_id" in msg or "duplicate" in msg
	msg = str(exc).lower()
	return "duplicate" in msg and "external_message" in msg


def _row_get(row, key: str, default=None):
	if row is None:
		return default
	if isinstance(row, dict):
		return row.get(key, default)
	return getattr(row, key, default)


def _response_for_existing(existing, *, deduplicated: bool) -> dict:
	"""Map a persisted outbound row to the API payload (never calls Meta)."""
	status = _row_get(existing, "delivery_status") or "Unknown"
	payload = {
		"message": _row_get(existing, "name"),
		"delivery_status": status,
		"deduplicated": deduplicated,
	}
	if status in _CONFIRMED_OK:
		payload["ok"] = True
		payload["uncertain"] = False
		return payload
	if status in _UNCERTAIN:
		payload["ok"] = False
		payload["uncertain"] = True
		payload["error"] = _MSG_UNCERTAIN
		return payload
	payload["ok"] = False
	payload["uncertain"] = False
	# Never echo stored error_summary (may contain older unsafe strings).
	payload["error"] = _MSG_FAILED
	return payload


def _conflict_response(existing) -> dict:
	return {
		"ok": False,
		"uncertain": False,
		"conflict": True,
		"deduplicated": False,
		"message": _row_get(existing, "name"),
		"delivery_status": _row_get(existing, "delivery_status") or "Failed",
		"error": _MSG_CONFLICT,
	}


def _validate_client_nonce(client_nonce: Any) -> str:
	if not isinstance(client_nonce, str):
		frappe.throw(_("client_nonce must be a string"))
	client_nonce = client_nonce.strip()
	if not client_nonce:
		frappe.throw(_("client_nonce is required"))
	if len(client_nonce) > _CLIENT_NONCE_MAX_LEN:
		frappe.throw(_("client_nonce exceeds the maximum length"))
	return client_nonce


def _validate_text(text: Any) -> str:
	if not isinstance(text, str):
		frappe.throw(_("Message text must be a string"))
	text = text.strip()
	if not text:
		frappe.throw(_("Message text is required"))
	if len(text) > _SEND_TEXT_MAX_LEN:
		frappe.throw(_("Message text exceeds the maximum length"))
	return text


def _load_message_by_idempotency(idem: str):
	return frappe.db.get_value(
		"Omnichannel Message",
		{"idempotency_key": idem},
		[
			"name",
			"delivery_status",
			"error_summary",
			"text_content",
			"conversation",
			"raw_payload_hash",
			"external_message_id",
			"direction",
			"is_internal_note",
		],
		as_dict=True,
	)


def _validate_instagram_routing(conv) -> tuple[str, str]:
	"""Return trusted ``(account_id, recipient_id)`` from Conversation + Channel."""
	if str(getattr(conv, "provider", "") or "") != PROVIDER:
		frappe.throw(_("Conversation provider does not support Instagram send"))

	account_id = str(getattr(conv, "page_id", "") or "").strip()
	recipient_id = str(getattr(conv, "participant_id", "") or "").strip()
	if not account_id:
		frappe.throw(_("Instagram account id is missing on this conversation"))
	if not recipient_id:
		frappe.throw(_("Instagram recipient id is missing on this conversation"))
	if len(account_id) > _SEND_ACCOUNT_ID_MAX_LEN:
		frappe.throw(_("Instagram account id exceeds the maximum length"))
	if len(recipient_id) > _SEND_RECIPIENT_ID_MAX_LEN:
		frappe.throw(_("Instagram recipient id exceeds the maximum length"))

	channel_name = str(getattr(conv, "channel", "") or "").strip()
	if not channel_name:
		frappe.throw(_("Conversation channel is missing"))

	channel = frappe.db.get_value(
		"Omnichannel Channel",
		channel_name,
		["name", "provider", "external_account_id", "status", "is_enabled"],
		as_dict=True,
	)
	if not channel:
		frappe.throw(_("Linked Omnichannel Channel was not found"))
	if str(channel.provider or "") != PROVIDER:
		frappe.throw(_("Linked channel is not an Instagram channel"))
	if not int(channel.is_enabled or 0):
		frappe.throw(_("Instagram channel is disabled"))
	if str(channel.status or "") != _CONNECTED_STATUS:
		frappe.throw(_("Instagram channel is not Connected"))
	channel_account = str(channel.external_account_id or "").strip()
	if channel_account != account_id:
		frappe.throw(_("Instagram channel account does not match this conversation"))

	return account_id, recipient_id


def _apply_conditional_delivery_update(msg_name: str, values: dict) -> None:
	"""Issue atomic conditional UPDATE. Does not trust sql() return as rowcount.

	Frappe v15 ``db.sql`` for DML typically returns an empty sequence / cursor
	result — never rely on it for affected-row counts.
	"""
	status = values.get("delivery_status")
	error_summary = values.get("error_summary")
	external_message_id = values.get("external_message_id")
	params = {
		"name": msg_name,
		"status": status,
		"error_summary": error_summary,
		"external_message_id": external_message_id,
	}
	if external_message_id:
		frappe.db.sql(
			"""
			UPDATE `tabOmnichannel Message`
			SET delivery_status = %(status)s,
				error_summary = %(error_summary)s,
				external_message_id = %(external_message_id)s
			WHERE name = %(name)s
			  AND IFNULL(delivery_status, '') NOT IN ('Sent', 'Delivered', 'Read')
			""",
			params,
		)
	else:
		frappe.db.sql(
			"""
			UPDATE `tabOmnichannel Message`
			SET delivery_status = %(status)s,
				error_summary = %(error_summary)s
			WHERE name = %(name)s
			  AND IFNULL(delivery_status, '') NOT IN ('Sent', 'Delivered', 'Read')
			""",
			params,
		)


def _load_delivery_state(msg_name: str) -> dict | None:
	return frappe.db.get_value(
		"Omnichannel Message",
		msg_name,
		["name", "delivery_status", "error_summary", "external_message_id", "text_content"],
		as_dict=True,
	)


def _set_message_delivery(msg_name: str, values: dict) -> dict | None:
	"""Conditionally update delivery fields; return the persisted row state."""
	_apply_conditional_delivery_update(msg_name, values)
	return _load_delivery_state(msg_name)


def _safe_load_delivery_state(msg_name: str) -> dict | None:
	try:
		return _load_delivery_state(msg_name)
	except Exception:
		return None


def _rollback_safely() -> None:
	try:
		frappe.db.rollback()
	except Exception:
		pass


def _safe_set_message_delivery(msg_name: str, values: dict, *, raise_on_error: bool = False) -> dict | None:
	"""Best-effort conditional update that never raises to caller paths."""
	try:
		row = _set_message_delivery(msg_name, values)
		if row:
			return row
	except Exception:
		_rollback_safely()
		if raise_on_error:
			raise
	return _safe_load_delivery_state(msg_name)


def _advance_conversation_preview(
	conversation_name: str, *, sent_at, preview: str
) -> None:
	"""Update preview/timestamp only when the tip is strictly older than ``sent_at``.

	``sent_at`` is the **reservation** timestamp (pre-POST). Equal timestamps do not
	overwrite (``<``, not ``<=``). Does not touch unread, assignment, or status.
	"""
	frappe.db.sql(
		"""
		UPDATE `tabOmnichannel Conversation`
		SET last_message_at = %(sent_at)s,
			last_message_preview = %(preview)s
		WHERE name = %(name)s
		  AND (last_message_at IS NULL OR last_message_at < %(sent_at)s)
		""",
		{
			"name": conversation_name,
			"sent_at": sent_at,
			"preview": (preview or "")[:PREVIEW_MAX_LEN],
		},
	)


def _classify_external_id_owner(
	*,
	msg_name: str,
	conversation_name: str,
	raw_message_id: str,
) -> dict:
	"""Classify who owns the normalized Meta id (no mutation).

	Returns one of:
	- ``normalize_failed``
	- ``free`` (normalized available)
	- ``self``
	- ``same_conversation_outbound`` (history-sync / other local outbound)
	- ``cross_conversation`` (or inbound / other conversation)
	"""
	normalized = normalize_instagram_external_message_id(raw_message_id)
	if not normalized:
		return {"kind": "normalize_failed"}

	owner = frappe.db.get_value(
		"Omnichannel Message",
		{"external_message_id": normalized},
		["name", "conversation", "direction", "idempotency_key", "text_content"],
		as_dict=True,
	)
	if not owner:
		return {"kind": "free", "normalized": normalized}

	owner_name = str(owner.name or "")
	if owner_name == msg_name:
		return {"kind": "self", "normalized": normalized, "owner": owner}

	owner_conv = str(owner.conversation or "")
	owner_dir = str(owner.direction or "")
	if owner_conv == conversation_name and owner_dir == "Outbound":
		return {
			"kind": "same_conversation_outbound",
			"normalized": normalized,
			"owner": owner,
		}
	return {
		"kind": "cross_conversation",
		"normalized": normalized,
		"owner": owner,
	}


def _response_from_persisted(row, *, deduplicated: bool = False, extra: dict | None = None) -> dict:
	"""Build API payload from the actual persisted delivery row."""
	if not row:
		return {
			"ok": False,
			"uncertain": True,
			"deduplicated": deduplicated,
			"delivery_status": "Unknown",
			"error": _MSG_PERSIST,
		}
	base = _response_for_existing(row, deduplicated=deduplicated)
	if extra:
		base.update(extra)
	return base


def _load_finalize_context(msg_name: str) -> dict | None:
	"""Load minimal reservation context needed for reconciliation/finalization."""
	return frappe.db.get_value(
		"Omnichannel Message",
		msg_name,
		[
			"name",
			"conversation",
			"channel",
			"provider",
			"direction",
			"text_content",
			"external_message_id",
			"delivery_status",
			"sender_external_id",
			"idempotency_key",
		],
		as_dict=True,
	)


def _uncertain_conflict_response(msg_name: str, row: dict | None = None, *, extra: dict | None = None) -> dict:
	"""Return fail-closed uncertain result for ownership/persistence conflicts."""
	base = {
		"ok": False,
		"uncertain": True,
		"conflict": True,
		"message": msg_name,
		"delivery_status": str(_row_get(row, "delivery_status") or "Unknown"),
		"deduplicated": False,
		"error": _MSG_PERSIST,
	}
	if extra:
		base.update(extra)
	return base


def _committed_finalize_ok(
	*,
	row,
	expected_name: str,
	expected_external_id: str,
) -> bool:
	"""True only when committed row confirms identity/external-id/status."""
	if not row:
		return False
	if str(_row_get(row, "name") or "") != expected_name:
		return False
	status = str(_row_get(row, "delivery_status") or "")
	if status not in _CONFIRMED_OK:
		return False
	if expected_external_id:
		return str(_row_get(row, "external_message_id") or "") == expected_external_id
	return True


def _finalize_after_accept(
	*,
	msg_name: str,
	conversation_name: str,
	text: str,
	sent_at,
	raw_message_id: str,
) -> dict:
	"""Persist Sent / reconcile external id / advance preview. Never raises to caller."""
	rollback_in_failure_path = False
	try:
		expected_external_from_raw = str(
			normalize_instagram_external_message_id(raw_message_id) or ""
		).strip()
	except Exception:
		expected_external_from_raw = ""

	def _commit_and_verify_success(*, extra: dict, expected_external_id: str) -> dict:
		"""Shared success path: commit then verify reservation identity/status/external id."""
		nonlocal rollback_in_failure_path
		if not expected_external_id:
			row = _safe_load_delivery_state(msg_name)
			return _uncertain_conflict_response(msg_name, row, extra=extra)
		try:
			frappe.db.commit()
		except Exception:
			rollback_in_failure_path = True
			frappe.db.rollback()
			return {
				"ok": False,
				"uncertain": True,
				"message": msg_name,
				"delivery_status": "Unknown",
				"error": _MSG_PERSIST,
				"deduplicated": False,
			}
		committed_row = _safe_load_delivery_state(msg_name)
		if not _committed_finalize_ok(
			row=committed_row,
			expected_name=msg_name,
			expected_external_id=expected_external_id,
		):
			return _uncertain_conflict_response(msg_name, committed_row, extra=extra)
		verified_extra = dict(extra or {})
		verified_extra["message"] = msg_name
		return _response_from_persisted(committed_row, extra=verified_extra)

	def _resolve_ownership(
		classification: dict,
		*,
		allow_reclass: bool,
	) -> tuple[dict | None, dict, str]:
		kind = str(classification.get("kind") or "")
		extra: dict = {"message": msg_name}
		normalized = str(classification.get("normalized") or "")
		known_kinds = {
			"normalize_failed",
			"free",
			"self",
			"same_conversation_outbound",
			"cross_conversation",
		}
		if kind not in known_kinds:
			row = _safe_load_delivery_state(msg_name)
			return row, {**extra, "conflict": True}, ""

		if kind == "normalize_failed":
			row = _safe_set_message_delivery(
				msg_name,
				{"delivery_status": "Unknown", "error_summary": _MSG_PERSIST},
			)
			return row, extra, ""

		if kind == "cross_conversation":
			row = _safe_load_delivery_state(msg_name)
			if row and (row.delivery_status or "") in _CONFIRMED_OK:
				return row, {**extra, "conflict": True}, ""
			row = _safe_set_message_delivery(
				msg_name,
				{"delivery_status": "Unknown", "error_summary": _MSG_PERSIST},
			)
			return row, {**extra, "conflict": True}, ""

		if kind == "same_conversation_outbound":
			ctx = _load_finalize_context(msg_name)
			if (
				not ctx
				or str(_row_get(ctx, "provider") or "") != PROVIDER
				or str(_row_get(ctx, "direction") or "") != "Outbound"
				or str(_row_get(ctx, "conversation") or "") != conversation_name
			):
				row = _safe_load_delivery_state(msg_name)
				return row, {**extra, "conflict": True}, ""
			decision, payload = _reconcile_outbound_reservation_from_history(
				account_id=str(_row_get(ctx, "sender_external_id") or "").strip(),
				conv=SimpleNamespace(name=conversation_name),
				channel_name=str(_row_get(ctx, "channel") or ""),
				text=str(_row_get(ctx, "text_content") or text),
				raw_timestamp=sent_at,
				external_id=normalized,
				history_idempotency_key=str(_row_get(ctx, "idempotency_key") or ""),
			)
			if decision != "adopted":
				row = _safe_load_delivery_state(msg_name)
				return row, {**extra, "conflict": True}, ""
			canonical_name = str((payload or {}).get("name") or msg_name)
			row = _safe_load_delivery_state(canonical_name)
			return row, {
				**extra,
				"canonical_message": canonical_name,
				"duplicate_local_message": True,
			}, normalized

		# free/self: attach verified external id, but reclassify on duplicate-owner race.
		try:
			row = _safe_set_message_delivery(
				msg_name,
				{
					"delivery_status": "Sent",
					"error_summary": "",
					"external_message_id": normalized,
				},
				raise_on_error=True,
			)
			return row, extra, normalized
		except Exception as ext_exc:
			if (
				allow_reclass
				and normalized
				and _is_duplicate_external_id_error(ext_exc)
			):
				try:
					reclassified = _classify_external_id_owner(
						msg_name=msg_name,
						conversation_name=conversation_name,
						raw_message_id=raw_message_id,
					)
				except Exception:
					row = _safe_load_delivery_state(msg_name)
					return row, {**extra, "conflict": True}, ""
				return _resolve_ownership(reclassified, allow_reclass=False)
			raise

	try:
		classification = _classify_external_id_owner(
			msg_name=msg_name,
			conversation_name=conversation_name,
			raw_message_id=raw_message_id,
		)
	except Exception:
		_safe_set_message_delivery(
			msg_name,
			{"delivery_status": "Unknown", "error_summary": _MSG_PERSIST},
		)
		row = _safe_load_delivery_state(msg_name)
		if row and (row.delivery_status or "") in _CONFIRMED_OK:
			return _commit_and_verify_success(
				extra={"message": msg_name},
				expected_external_id=expected_external_from_raw,
			)
		return _response_from_persisted(row, extra={"message": msg_name})

	try:
		row, extra, expected_external = _resolve_ownership(
			classification, allow_reclass=True
		)
		if extra.get("conflict"):
			return _uncertain_conflict_response(msg_name, row, extra=extra)

		# If already confirmed Sent, conditional UPDATE may no-op — still success.
		if row and (row.delivery_status or "") in _CONFIRMED_OK:
			try:
				_advance_conversation_preview(
					conversation_name, sent_at=sent_at, preview=text
				)
			except Exception:
				# Preview failure must not downgrade confirmed Sent.
				pass
			return _commit_and_verify_success(
				extra=extra,
				expected_external_id=expected_external,
			)

		# Update did not land on a confirmed status — persist Unknown if still open.
		row = _safe_set_message_delivery(
			msg_name,
			{"delivery_status": "Unknown", "error_summary": _MSG_PERSIST},
		)
		if row and (row.delivery_status or "") in _CONFIRMED_OK:
			return _commit_and_verify_success(
				extra=extra,
				expected_external_id=expected_external,
			)
		return _response_from_persisted(
			row or {"name": msg_name, "delivery_status": "Unknown"},
			extra={"message": msg_name},
		)
	except Exception:
		if rollback_in_failure_path:
			raise
		frappe.db.rollback()
		fallback_extra = {"message": msg_name}
		if "extra" in locals() and isinstance(extra, dict):
			fallback_extra = extra
		row = _safe_set_message_delivery(
			msg_name,
			{"delivery_status": "Unknown", "error_summary": _MSG_PERSIST},
		)
		if not row:
			row = _safe_load_delivery_state(msg_name)
		if row and (row.delivery_status or "") in _CONFIRMED_OK:
			return _commit_and_verify_success(
				extra=fallback_extra,
				expected_external_id=expected_external_from_raw,
			)
		return _response_from_persisted(
			row or {"name": msg_name, "delivery_status": "Unknown"},
			extra=fallback_extra,
		)


def _validate_accepted_adapter_result(result: Any) -> str | None:
	"""Return raw Meta message_id when result is a confirmed sent dict; else None."""
	if not isinstance(result, dict):
		return None
	if str(result.get("status") or "") != "sent":
		return None
	message_id = result.get("message_id")
	if not isinstance(message_id, str) or not message_id.strip():
		return None
	return message_id.strip()


def _resolve_existing_reservation(
	*,
	reservation_key: str,
	content_fingerprint: str,
	text: str,
) -> dict | None:
	"""Return API payload if reservation exists; None if caller may insert.

	Different text under the same reservation is always a conflict — matching
	fingerprints alone never authorize a dedupe.
	"""
	existing = _load_message_by_idempotency(reservation_key)
	if not existing:
		return None
	# Text is authoritative. Fingerprints alone never authorize a dedupe when text differs
	# (including truncated/sanitized collision cases).
	_ = content_fingerprint
	existing_text = str(_row_get(existing, "text_content") or "")
	if existing_text == text:
		return _response_for_existing(existing, deduplicated=True)
	return _conflict_response(existing)


def send_instagram_text(
	*,
	conversation_name: str,
	text: str,
	client_nonce: str,
) -> dict:
	"""Send an outbound Instagram text message and persist delivery state.

	Same conversation + ``client_nonce`` reserves at most one Message row
	(nonce-scoped unique key). Same text returns the existing row without a second
	Meta POST; different text with the same nonce is rejected.
	"""
	ensure_omnichannel_agent()

	text = _validate_text(text)
	client_nonce = _validate_client_nonce(client_nonce)

	conv = frappe.get_doc("Omnichannel Conversation", conversation_name)
	if not has_conversation_permission(conv, "write"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	account_id, recipient_id = _validate_instagram_routing(conv)

	content_fingerprint = build_instagram_text_content_fingerprint(
		conversation_name=conv.name,
		text=text,
		client_nonce=client_nonce,
	)
	reservation_key = build_instagram_text_reservation_key(
		conversation_name=conv.name, client_nonce=client_nonce
	)
	if (
		len(reservation_key) < _SEND_IDEMPOTENCY_KEY_MIN_LEN
		or len(reservation_key) > _SEND_IDEMPOTENCY_KEY_MAX_LEN
	):
		frappe.throw(_("Outbound idempotency key length is invalid"))
	if len(content_fingerprint) > 140:
		frappe.throw(_("Outbound content fingerprint length is invalid"))

	early = _resolve_existing_reservation(
		reservation_key=reservation_key,
		content_fingerprint=content_fingerprint,
		text=text,
	)
	if early is not None:
		return early

	sent_at = now_datetime()

	msg = frappe.get_doc(
		{
			"doctype": "Omnichannel Message",
			"conversation": conv.name,
			"channel": conv.channel,
			"provider": PROVIDER,
			"direction": "Outbound",
			"message_type": "Text",
			"text_content": text,
			"content": text,
			"idempotency_key": reservation_key,
			"raw_payload_hash": content_fingerprint,
			"delivery_status": "Queued",
			"sent_at": sent_at,
			"sender_external_id": account_id,
		}
	)
	savepoint = "ig_text_reserve"
	try:
		frappe.db.savepoint(savepoint)
	except Exception:
		savepoint = None
	try:
		msg.insert(ignore_permissions=True)
	except Exception as exc:
		if not _is_duplicate_idempotency_error(exc):
			raise
		if savepoint:
			try:
				frappe.db.rollback(save_point=savepoint)
			except Exception:
				frappe.db.rollback()
		else:
			frappe.db.rollback()
		raced = _resolve_existing_reservation(
			reservation_key=reservation_key,
			content_fingerprint=content_fingerprint,
			text=text,
		)
		if raced is not None:
			return raced
		# Winner not visible yet under isolation — fail closed (no POST).
		frappe.throw(_("A send with this nonce is already in progress"))

	# Reservation committed before transport so only this winner may POST.
	frappe.db.commit()

	try:
		adapter = InstagramConnectorAdapter()
		result = adapter.send_text(
			account_id=account_id,
			recipient_id=recipient_id,
			text=text,
			idempotency_key=reservation_key,
		)
	except _UNCERTAIN_EXCEPTIONS:
		row = _safe_set_message_delivery(
			msg.name,
			{"delivery_status": "Unknown", "error_summary": _MSG_UNCERTAIN},
		)
		return _response_from_persisted(row, extra={"message": msg.name})
	except (ConnectorAuthError, ConnectorForbiddenError):
		row = _safe_set_message_delivery(
			msg.name,
			{"delivery_status": "Failed", "error_summary": _MSG_FAILED},
		)
		return _response_from_persisted(row, extra={"message": msg.name})
	except ConnectorError:
		row = _safe_set_message_delivery(
			msg.name,
			{"delivery_status": "Failed", "error_summary": _MSG_FAILED},
		)
		return _response_from_persisted(row, extra={"message": msg.name})
	except Exception:
		row = _safe_set_message_delivery(
			msg.name,
			{"delivery_status": "Unknown", "error_summary": _MSG_UNCERTAIN},
		)
		return _response_from_persisted(row, extra={"message": msg.name})

	raw_external = _validate_accepted_adapter_result(result)
	if raw_external is None:
		row = _safe_set_message_delivery(
			msg.name,
			{"delivery_status": "Unknown", "error_summary": _MSG_UNCERTAIN},
		)
		if row and (row.delivery_status or "") in _CONFIRMED_OK:
			return _response_from_persisted(row, extra={"message": msg.name})
		return _response_from_persisted(
			row or {"name": msg.name, "delivery_status": "Unknown"},
			extra={"message": msg.name},
		)

	return _finalize_after_accept(
		msg_name=msg.name,
		conversation_name=conv.name,
		text=text,
		sent_at=sent_at,
		raw_message_id=raw_external,
	)
