"""Facebook customer profile enrichment (Connector-backed, transient cache).

Profiles are keyed by page_id + customer PSID. Meta picture URLs are ephemeral and
are never stored as File attachments or written into CRM Contact fields.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import frappe
from frappe import _

from meta_omnichannel.facebook_messenger.adapter import FacebookConnectorAdapter
from meta_omnichannel.meta_connectors.errors import (
	ConnectorError,
	ConnectorServerError,
	ConnectorUnreachableError,
)
from meta_omnichannel.permissions import ensure_omnichannel_agent, has_conversation_permission

PROVIDER = "Facebook"
_CACHE_PREFIX = "omnichannel:fb_customer_profile:"
_CACHE_TTL_SEC = 300
_ALLOWED_PROFILE_STATUSES = frozenset(
	{"available", "pending", "unavailable", "error", "unknown"}
)


def profile_cache_key(page_id: str, customer_psid: str) -> str:
	return f"{_CACHE_PREFIX}{page_id}:{customer_psid}"


def _safe_https_url(raw: Any) -> str | None:
	s = str(raw or "").strip()
	if not s:
		return None
	try:
		parsed = urlparse(s)
	except Exception:
		return None
	if parsed.scheme != "https" or not parsed.netloc:
		return None
	return s


def sanitize_customer_profile(
	raw: dict[str, Any] | None,
	*,
	page_id: str,
	customer_psid: str,
) -> dict[str, Any]:
	"""Return browser-safe profile fields. Never includes secrets."""
	raw = raw if isinstance(raw, dict) else {}
	status = str(raw.get("customer_profile_status") or "").strip().lower() or "unknown"
	if status not in _ALLOWED_PROFILE_STATUSES:
		status = "unknown"
	name = str(raw.get("customer_name") or "").strip() or None
	pic = _safe_https_url(raw.get("customer_profile_pic_url"))
	fetched_at = str(raw.get("customer_profile_fetched_at") or "").strip() or None
	# Drop name/picture when unavailable/error — avoids stale CDN URLs.
	if status in ("unavailable", "error"):
		name = None
		pic = None
	return {
		"provider": PROVIDER,
		"page_id": page_id,
		"customer_psid": customer_psid,
		"customer_name": name,
		"customer_profile_pic_url": pic,
		"customer_profile_status": status,
		"customer_profile_fetched_at": fetched_at,
	}


def extract_customer_fields_from_connector_row(row: dict[str, Any] | None) -> dict[str, Any]:
	"""Pull optional customer_* enrichment from a Connector conversations row."""
	row = row if isinstance(row, dict) else {}
	page_id = str(row.get("page_id") or row.get("pageId") or "").strip()
	psid = str(
		row.get("customer_psid")
		or row.get("sender_id")
		or row.get("senderId")
		or row.get("participant_id")
		or row.get("psid")
		or ""
	).strip()
	if not page_id or not psid:
		return {}
	if not any(
		row.get(k) is not None
		for k in (
			"customer_name",
			"customer_profile_pic_url",
			"customer_profile_status",
			"customer_profile_fetched_at",
		)
	):
		return {}
	return sanitize_customer_profile(row, page_id=page_id, customer_psid=psid)


def cache_customer_profile(profile: dict[str, Any]) -> None:
	page_id = str(profile.get("page_id") or "").strip()
	psid = str(profile.get("customer_psid") or "").strip()
	if not page_id or not psid:
		return
	try:
		from meta_omnichannel.onboarding.facebook_account_deletion import (
			facebook_page_write_blocked,
		)

		if facebook_page_write_blocked(page_id):
			return
	except Exception:
		pass
	try:
		frappe.cache().set_value(
			profile_cache_key(page_id, psid),
			profile,
			expires_in_sec=_CACHE_TTL_SEC,
		)
	except Exception:
		pass


def get_cached_customer_profile(page_id: str, customer_psid: str) -> dict[str, Any] | None:
	page_id = (page_id or "").strip()
	customer_psid = (customer_psid or "").strip()
	if not page_id or not customer_psid:
		return None
	try:
		cached = frappe.cache().get_value(profile_cache_key(page_id, customer_psid))
	except Exception:
		return None
	if not isinstance(cached, dict):
		return None
	return sanitize_customer_profile(cached, page_id=page_id, customer_psid=customer_psid)


def clear_cached_customer_profile(page_id: str, customer_psid: str) -> None:
	try:
		frappe.cache().delete_value(profile_cache_key(page_id, customer_psid))
	except Exception:
		pass


def resolve_facebook_participant_name(
	row: dict[str, Any],
	*,
	sender_id: str,
	page_name: str | None = None,
) -> str:
	"""Choose conversation participant_name without using the page name."""
	sender_id = (sender_id or "").strip()
	page_label = str(
		page_name or row.get("page_name") or row.get("pageName") or ""
	).strip()
	candidates = [
		str(row.get("customer_name") or "").strip(),
		str(row.get("participant_name") or "").strip(),
		str(row.get("sender_name") or "").strip(),
	]
	raw_name = str(row.get("name") or "").strip()
	# Bare ``name`` is ambiguous — reject when it matches the page label.
	if raw_name and raw_name != page_label:
		candidates.append(raw_name)
	for label in candidates:
		if label and label != page_label:
			return label
	return sender_id or raw_name or "Messenger"


def contact_display_name(contact_row: Any) -> str | None:
	if not contact_row:
		return None
	if isinstance(contact_row, dict):
		first = str(contact_row.get("first_name") or "").strip()
		last = str(contact_row.get("last_name") or "").strip()
		full = str(contact_row.get("full_name") or "").strip()
	else:
		first = str(getattr(contact_row, "first_name", "") or "").strip()
		last = str(getattr(contact_row, "last_name", "") or "").strip()
		full = str(getattr(contact_row, "full_name", "") or "").strip()
	joined = f"{first} {last}".strip()
	return full or joined or None


def fetch_customer_profile_for_conversation(conversation: str) -> dict[str, Any]:
	"""Permission-checked Connector profile lookup for one Facebook conversation."""
	ensure_omnichannel_agent()
	conv = frappe.get_doc("Omnichannel Conversation", conversation)
	if not has_conversation_permission(conv, "read"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	if str(conv.provider or "") != PROVIDER:
		frappe.throw(_("Customer profile is only available for Facebook conversations"))

	page_id = str(conv.page_id or "").strip()
	customer_psid = str(conv.participant_id or "").strip()
	if not page_id or not customer_psid:
		return sanitize_customer_profile(
			{"customer_profile_status": "unavailable"},
			page_id=page_id or "",
			customer_psid=customer_psid or "",
		)

	# Channel must match conversation page (tenant/page isolation).
	channel = frappe.db.get_value(
		"Omnichannel Channel",
		conv.channel,
		["provider", "external_account_id", "status", "is_enabled"],
		as_dict=True,
	)
	if (
		not channel
		or str(channel.provider or "") != PROVIDER
		or str(channel.external_account_id or "").strip() != page_id
	):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	try:
		adapter = FacebookConnectorAdapter()
		raw = adapter.get_customer_profile(page_id=page_id, customer_psid=customer_psid)
		profile = sanitize_customer_profile(raw, page_id=page_id, customer_psid=customer_psid)
		# Enforce response identity matches the authorized conversation.
		resp_page = str(raw.get("page_id") or page_id).strip()
		resp_psid = str(raw.get("customer_psid") or customer_psid).strip()
		if resp_page != page_id or resp_psid != customer_psid:
			profile = sanitize_customer_profile(
				{"customer_profile_status": "unavailable"},
				page_id=page_id,
				customer_psid=customer_psid,
			)
		if profile["customer_profile_status"] in ("unavailable", "error"):
			clear_cached_customer_profile(page_id, customer_psid)
		else:
			cache_customer_profile(profile)
		return profile
	except (ConnectorUnreachableError, ConnectorServerError):
		# Non-fatal soft failure — keep any prior cache briefly; surface pending/error.
		cached = get_cached_customer_profile(page_id, customer_psid)
		if cached:
			return cached
		return sanitize_customer_profile(
			{"customer_profile_status": "pending"},
			page_id=page_id,
			customer_psid=customer_psid,
		)
	except ConnectorError:
		clear_cached_customer_profile(page_id, customer_psid)
		return sanitize_customer_profile(
			{"customer_profile_status": "error"},
			page_id=page_id,
			customer_psid=customer_psid,
		)
