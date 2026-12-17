"""WhatsApp Omnichannel Channel helpers (commercial onboarding)."""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe.utils import cint

PROVIDER = "WhatsApp"


def _merge_metadata(existing_raw: Any, patch: dict[str, Any]) -> str:
	base: dict[str, Any] = {}
	if existing_raw:
		try:
			parsed = json.loads(existing_raw) if isinstance(existing_raw, str) else existing_raw
			if isinstance(parsed, dict):
				base = dict(parsed)
		except Exception:
			base = {}
	base.update({k: v for k, v in patch.items() if v is not None and v != ""})
	return json.dumps(base, separators=(",", ":"), sort_keys=True)


def _ensure_whatsapp_channel(
	phone_number_id: str,
	*,
	display_phone_number: str | None = None,
	verified_name: str | None = None,
	waba_id: str | None = None,
	registration_status: str | None = None,
	webhook_status: str | None = None,
	reactivate: bool = False,
) -> str:
	"""Return Omnichannel Channel for WhatsApp ``phone_number_id``.

	``reactivate=True`` is reserved for authorized commercial confirm flows.
	"""
	phone_number_id = (phone_number_id or "").strip()
	if not phone_number_id:
		frappe.throw("WhatsApp phone_number_id is required", frappe.ValidationError)

	explicit_display = (
		str(verified_name or "").strip()
		or str(display_phone_number or "").strip()
	)
	fallback_display = f"WhatsApp {display_phone_number or phone_number_id}"

	existing = frappe.db.get_value(
		"Omnichannel Channel",
		{"provider": PROVIDER, "external_account_id": phone_number_id},
		[
			"name",
			"channel_name",
			"external_account_name",
			"status",
			"is_enabled",
			"metadata_json",
		],
		as_dict=True,
	)
	meta_patch = {
		"waba_id": (waba_id or "").strip() or None,
		"display_phone_number": (display_phone_number or "").strip() or None,
		"verified_name": (verified_name or "").strip() or None,
		"phone_number_id": phone_number_id,
		"registration_status": (registration_status or "").strip() or None,
		"webhook_status": (webhook_status or "").strip() or None,
		"provider_slug": "whatsapp",
	}

	if existing:
		patch: dict[str, Any] = {}
		if explicit_display and (existing.channel_name or "") != explicit_display:
			patch["channel_name"] = explicit_display
		if explicit_display and (existing.external_account_name or "") != explicit_display:
			patch["external_account_name"] = explicit_display
		if reactivate:
			if (existing.status or "") != "Connected":
				patch["status"] = "Connected"
			if not cint(existing.is_enabled):
				patch["is_enabled"] = 1
			patch["metadata_json"] = _merge_metadata(existing.metadata_json, meta_patch)
		elif any(meta_patch.values()):
			# Refresh metadata only when onboarding supplies identity fields.
			if explicit_display or waba_id or registration_status or webhook_status:
				patch["metadata_json"] = _merge_metadata(existing.metadata_json, meta_patch)
		if patch:
			frappe.db.set_value(
				"Omnichannel Channel",
				existing.name,
				patch,
				update_modified=False,
			)
		return existing.name

	if not reactivate:
		frappe.throw(
			"WhatsApp phone is not linked for write",
			frappe.ValidationError,
		)

	display = explicit_display or fallback_display
	doc = frappe.get_doc(
		{
			"doctype": "Omnichannel Channel",
			"channel_name": display,
			"provider": PROVIDER,
			"external_account_id": phone_number_id,
			"external_account_name": display,
			"status": "Connected",
			"is_enabled": 1,
			"metadata_json": _merge_metadata(None, meta_patch),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name
