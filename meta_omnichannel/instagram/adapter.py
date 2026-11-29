"""Instagram connector adapter — list, history, and outbound text transport.

Confirmed endpoints:
- ``GET /api/instagram/conversations``
- ``GET /api/instagram/conversations/{account_id}/{sender_id}/messages``
- ``POST /api/instagram/messages/send``

A status lookup route exists on the Connector
(``GET /api/instagram/messages/status/{idempotency_key}``) but is not called from
this adapter (no polling / auto-retry). Inbox outbound integration is not yet
enabled — this module only provides the typed HTTP transport.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from meta_omnichannel.meta_connectors.client import ConnectorClient
from meta_omnichannel.meta_connectors.errors import (
	ConnectorAuthError,
	ConnectorError,
	ConnectorForbiddenError,
	ConnectorRateLimitError,
	ConnectorServerError,
	ConnectorUnreachableError,
)

CONVERSATIONS_PATH = "/api/instagram/conversations"
SEND_PATH = "/api/instagram/messages/send"

# Connector send-text status values (response body ``status``, not HTTP status).
_SEND_STATUS_SENT = "sent"
_SEND_STATUS_FAILED = "failed"
_SEND_STATUS_UNCERTAIN = frozenset({"pending", "sending", "unknown"})

# Confirmed Connector request field limits for POST /messages/send.
_SEND_ACCOUNT_ID_MAX_LEN = 100
_SEND_RECIPIENT_ID_MAX_LEN = 100
_SEND_TEXT_MAX_LEN = 2000
_SEND_IDEMPOTENCY_KEY_MIN_LEN = 8
_SEND_IDEMPOTENCY_KEY_MAX_LEN = 128

# Top-level envelope keys confirmed for the Instagram conversations list response.
CONFIRMED_ENVELOPE_KEYS = frozenset(
	{
		"tenant_id",
		"provider",
		"total",
		"conversations",
		"limit",
		"offset",
		"has_more",
		"next_offset",
	}
)

# Top-level envelope keys confirmed for Instagram conversation message history.
CONFIRMED_MESSAGES_ENVELOPE_KEYS = frozenset(
	{
		"tenant_id",
		"provider",
		"account_id",
		"sender_id",
		"total",
		"messages",
		"limit",
		"offset",
		"has_more",
		"next_offset",
	}
)

# Fields required on each message object (message_id and text may be null).
CONFIRMED_MESSAGE_FIELDS = (
	"direction",
	"text",
	"attachments",
	"timestamp",
	"message_id",
)

# Identity fields required on each non-empty conversation item for DocType sync.
REQUIRED_SYNC_ITEM_FIELDS = (
	"account_id",  # IG business account → Omnichannel Channel.external_account_id / Conversation.page_id
	"sender_id",  # Instagram-scoped user id → Conversation.participant_id / external_thread_key
)


def _raise_for_status(status_code: int, *, context: str) -> None:
	if status_code in (200, 201):
		return
	if status_code == 401:
		raise ConnectorAuthError(f"{context}: invalid or missing API key (HTTP 401)")
	if status_code == 403:
		raise ConnectorForbiddenError(f"{context}: authorization failure (HTTP 403)")
	if status_code == 429:
		raise ConnectorRateLimitError(f"{context}: rate limited (HTTP 429)")
	if 500 <= status_code <= 599:
		raise ConnectorServerError(f"{context}: server error (HTTP {status_code})")
	raise ConnectorError(f"{context}: unexpected HTTP {status_code}")


def validate_conversations_list_envelope(payload: Any) -> dict[str, Any]:
	"""Validate the confirmed list-response envelope (not per-item schema).

	Raises:
		ConnectorError: When the payload is not a dict, ``conversations`` is not a
			list, or required envelope keys are missing.
	"""
	if not isinstance(payload, dict):
		raise ConnectorError("list_conversations: response must be a JSON object")

	missing = sorted(CONFIRMED_ENVELOPE_KEYS - set(payload.keys()))
	if missing:
		raise ConnectorError(
			"list_conversations: missing envelope keys: " + ", ".join(missing)
		)

	conversations = payload.get("conversations")
	if not isinstance(conversations, list):
		raise ConnectorError("list_conversations: 'conversations' must be a list")

	for index, row in enumerate(conversations):
		if not isinstance(row, dict):
			raise ConnectorError(
				f"list_conversations: conversations[{index}] must be an object"
			)

	return payload


def validate_messages_envelope(payload: Any) -> dict[str, Any]:
	"""Validate the confirmed Instagram message-history envelope and item fields.

	``message_id`` and ``text`` may be null. Other confirmed message keys must be
	present; ``attachments`` must be a list when present (empty list allowed).

	Raises:
		ConnectorError: On malformed envelope or message objects.
	"""
	if not isinstance(payload, dict):
		raise ConnectorError("get_messages: response must be a JSON object")

	missing = sorted(CONFIRMED_MESSAGES_ENVELOPE_KEYS - set(payload.keys()))
	if missing:
		raise ConnectorError(
			"get_messages: missing envelope keys: " + ", ".join(missing)
		)

	messages = payload.get("messages")
	if not isinstance(messages, list):
		raise ConnectorError("get_messages: 'messages' must be a list")

	for index, row in enumerate(messages):
		if not isinstance(row, dict):
			raise ConnectorError(f"get_messages: messages[{index}] must be an object")

		row_missing = [field for field in CONFIRMED_MESSAGE_FIELDS if field not in row]
		if row_missing:
			raise ConnectorError(
				f"get_messages: messages[{index}] missing fields: "
				+ ", ".join(row_missing)
			)

		message_id = row.get("message_id")
		if message_id is not None and not isinstance(message_id, str):
			raise ConnectorError(
				f"get_messages: messages[{index}].message_id must be a string or null"
			)

		text = row.get("text")
		if text is not None and not isinstance(text, str):
			raise ConnectorError(
				f"get_messages: messages[{index}].text must be a string or null"
			)

		attachments = row.get("attachments")
		if not isinstance(attachments, list):
			raise ConnectorError(
				f"get_messages: messages[{index}].attachments must be a list"
			)

	return payload


def conversation_items_ready_for_sync(payload: dict[str, Any]) -> tuple[bool, list[str]]:
	"""Return whether every conversation item exposes fields needed for DocType sync.

	An empty ``conversations`` list is valid (zero rows to import). Non-empty items
	must include exact ``account_id`` and ``sender_id`` values — no aliases.
	"""
	rows = payload.get("conversations") or []
	if not rows:
		return True, []

	missing: set[str] = set()
	for row in rows:
		if not isinstance(row, dict):
			return False, list(REQUIRED_SYNC_ITEM_FIELDS)
		for field in REQUIRED_SYNC_ITEM_FIELDS:
			value = row.get(field)
			if value is None or (isinstance(value, str) and not value.strip()):
				missing.add(field)
	return (not missing), sorted(missing)


def _raise_for_send_text_status(status_code: int) -> None:
	"""Map HTTP status for outbound send after the request may already be accepted.

	Authz failures stay definitive. Ambiguous post-request outcomes (timeouts,
	conflicts, rate limits, 5xx, other unexpected codes) are ``ConnectorServerError``
	so callers do not treat them as safe to resend with a new idempotency key.
	"""
	if status_code in (200, 201):
		return
	if status_code == 401:
		raise ConnectorAuthError("send_text: invalid or missing API key (HTTP 401)")
	if status_code == 403:
		raise ConnectorForbiddenError("send_text: authorization failure (HTTP 403)")
	# Client validation rejected before accept — definitive non-delivery.
	if status_code == 400:
		raise ConnectorError("send_text: request rejected (HTTP 400)")
	if status_code in (408, 409, 429) or 500 <= status_code <= 599:
		raise ConnectorServerError(f"send_text: uncertain HTTP {status_code}")
	# Any other code after POST is treated as uncertain delivery.
	raise ConnectorServerError(f"send_text: uncertain HTTP {status_code}")


def _map_send_text_transport_error(exc: ConnectorError) -> None:
	"""Re-raise or remap errors from ``ConnectorClient.request`` for outbound send.

	Catch order matters: subclasses of ``ConnectorError`` must be handled before the
	base type. Redirects and other post-dispatch ``ConnectorError`` values are
	uncertain. Pre-request misconfiguration stays definitive.
	"""
	if isinstance(exc, ConnectorUnreachableError):
		raise exc
	if isinstance(exc, ConnectorServerError):
		raise exc
	if isinstance(exc, ConnectorAuthError):
		raise exc
	if isinstance(exc, ConnectorForbiddenError):
		raise exc
	# Rate limit during/after transport is ambiguous for delivery.
	if isinstance(exc, ConnectorRateLimitError):
		raise ConnectorServerError(
			"send_text: uncertain connector transport outcome"
		) from None
	if getattr(exc, "connection_status", "") == "Misconfigured":
		raise exc
	# Includes rejected redirects (``connection_status="Error"``) and any other
	# unexpected base ConnectorError after the outbound POST may have left.
	raise ConnectorServerError(
		"send_text: uncertain connector transport outcome"
	) from None


def _post_send_text(client: ConnectorClient, *, json_body: dict[str, Any]):
	"""Single outbound POST. Remap uncertain transport ``ConnectorError`` safely.

	``ConnectorClient.request`` sets ``allow_redirects=False`` and raises bare
	``ConnectorError`` (``connection_status="Error"``) on HTTP 3xx after the
	request may already have been accepted — that must be uncertain for send.
	Timeouts/connection failures raise ``ConnectorUnreachableError``.

	Catch order is subclass-first via ``_map_send_text_transport_error``. Does not
	retry or follow redirects. Safe generic message only (no raw/secret details).
	"""
	try:
		return client.request("POST", SEND_PATH, json_body=json_body)
	except ConnectorError as exc:
		_map_send_text_transport_error(exc)
		raise  # pragma: no cover — mapper always raises


def _validate_send_text_request(
	*,
	account_id: Any,
	recipient_id: Any,
	text: Any,
	idempotency_key: Any,
) -> tuple[str, str, str, str]:
	"""Validate send inputs against the Connector contract. Key is never rewritten."""
	if not isinstance(account_id, str):
		raise ConnectorError("send_text: account_id must be a string")
	account_id = account_id.strip()
	if not account_id or len(account_id) > _SEND_ACCOUNT_ID_MAX_LEN:
		raise ConnectorError(
			"send_text: account_id must be 1–100 characters"
		)

	if not isinstance(recipient_id, str):
		raise ConnectorError("send_text: recipient_id must be a string")
	recipient_id = recipient_id.strip()
	if not recipient_id or len(recipient_id) > _SEND_RECIPIENT_ID_MAX_LEN:
		raise ConnectorError(
			"send_text: recipient_id must be 1–100 characters"
		)

	if not isinstance(text, str):
		raise ConnectorError("send_text: text must be a string")
	text = text.strip()
	if not text or len(text) > _SEND_TEXT_MAX_LEN:
		raise ConnectorError("send_text: text must be 1–2000 characters")

	# Preserve idempotency_key exactly — no strip/truncate/regenerate.
	if not isinstance(idempotency_key, str):
		raise ConnectorError("send_text: idempotency_key must be a string")
	if not idempotency_key.strip():
		raise ConnectorError("send_text: idempotency_key is required")
	key_len = len(idempotency_key)
	if (
		key_len < _SEND_IDEMPOTENCY_KEY_MIN_LEN
		or key_len > _SEND_IDEMPOTENCY_KEY_MAX_LEN
	):
		raise ConnectorError(
			"send_text: idempotency_key must be 8–128 characters"
		)

	return account_id, recipient_id, text, idempotency_key


def validate_send_text_response(
	payload: Any, *, account_id: str
) -> dict[str, Any]:
	"""Validate Connector send-text JSON. HTTP 200 alone is never confirmation.

	Confirmed success requires ``status == "sent"`` and a non-empty string
	``message_id``. Raw ``message_id`` is returned unchanged (normalization is a
	persistence concern). ``account_id`` may be omitted (e.g. duplicate responses).
	When present it must be a non-empty string matching the request; otherwise the
	outcome is uncertain (post-request mismatch must not encourage a new send).

	Raises:
		ConnectorError: Definitive non-delivery (body ``failed`` only after any
			present ``account_id`` has been validated).
		ConnectorServerError: Uncertain / non-confirmed outcomes (``pending``,
			``sending``, ``unknown``, account_id problems, missing ``message_id``,
			malformed body, unexpected status) — not safe to resend.
	"""
	if not isinstance(payload, dict):
		raise ConnectorServerError("send_text: response must be a JSON object")

	raw_status = payload.get("status")
	if not isinstance(raw_status, str) or not raw_status.strip():
		raise ConnectorServerError("send_text: missing or invalid status")
	status = raw_status.strip().lower()

	# Validate account_id before any definitive status (including ``failed``).
	# Absent account_id is allowed (duplicate contract). Present but
	# null/empty/wrong type/mismatch → uncertain.
	resp_account: str | None = None
	if "account_id" in payload:
		raw_account = payload.get("account_id")
		if not isinstance(raw_account, str) or not raw_account.strip():
			raise ConnectorServerError("send_text: invalid response account_id")
		resp_account = raw_account.strip()
		if resp_account != account_id:
			raise ConnectorServerError("send_text: response account_id mismatch")

	if status == _SEND_STATUS_FAILED:
		raise ConnectorError("send_text: connector reported failed")

	if status in _SEND_STATUS_UNCERTAIN:
		raise ConnectorServerError(f"send_text: delivery status is {status}")

	if status != _SEND_STATUS_SENT:
		raise ConnectorServerError(f"send_text: unexpected status {status}")

	message_id = payload.get("message_id")
	if not isinstance(message_id, str) or not message_id.strip():
		# Claimed sent without a usable Meta id — treat as uncertain, not Failed.
		raise ConnectorServerError("send_text: sent response missing message_id")

	result: dict[str, Any] = {
		"status": _SEND_STATUS_SENT,
		"message_id": message_id,
		"duplicate": bool(payload.get("duplicate")),
	}
	if resp_account is not None:
		result["account_id"] = resp_account
	return result


class InstagramConnectorAdapter:
	"""Typed client for confirmed Instagram connector list, history, and send routes."""

	def __init__(self, client: ConnectorClient | None = None) -> None:
		if client is None:
			from meta_omnichannel.meta_connectors.factory import get_connector_client

			client = get_connector_client()
		self.client = client

	def list_conversations(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
		"""GET /api/instagram/conversations with envelope validation."""
		limit = max(1, min(int(limit), 100))
		offset = max(0, int(offset))
		response = self.client.request(
			"GET",
			CONVERSATIONS_PATH,
			params={"limit": limit, "offset": offset},
		)
		_raise_for_status(response.status_code, context="list_conversations")
		data = response.json() if response.content else {}
		return validate_conversations_list_envelope(data)

	def get_messages(
		self,
		*,
		account_id: str,
		sender_id: str,
		limit: int = 50,
		offset: int = 0,
	) -> dict[str, Any]:
		"""GET /api/instagram/conversations/{account_id}/{sender_id}/messages.

		Path segments are percent-encoded. Response envelope and message fields are
		validated fail-closed. Does not write to the database.
		"""
		account_id = (account_id or "").strip()
		sender_id = (sender_id or "").strip()
		if not account_id or not sender_id:
			raise ConnectorError("get_messages: account_id and sender_id are required")

		limit = max(1, min(int(limit), 100))
		offset = max(0, int(offset))
		path = (
			f"{CONVERSATIONS_PATH}/"
			f"{quote(account_id, safe='')}/"
			f"{quote(sender_id, safe='')}/"
			f"messages"
		)
		response = self.client.request(
			"GET",
			path,
			params={"limit": limit, "offset": offset},
		)
		_raise_for_status(response.status_code, context="get_messages")
		data = response.json() if response.content else {}
		return validate_messages_envelope(data)

	def send_text(
		self,
		*,
		account_id: str,
		recipient_id: str,
		text: str,
		idempotency_key: str,
	) -> dict[str, Any]:
		"""POST /api/instagram/messages/send (text only).

		Passes ``idempotency_key`` to the Connector exactly as supplied (8–128
		chars; whitespace-only rejected). Does not retry, poll status, or
		normalize Meta ``message_id``. Confirmed success requires body
		``status == "sent"`` and a non-empty string ``message_id``; HTTP 200 alone
		is insufficient.

		Returns:
			``{"status": "sent", "message_id": <raw>, "duplicate": bool, ...}``
			with ``account_id`` when the Connector included a valid matching value.

		Raises:
			ConnectorError: Invalid inputs (before transport), HTTP 400, definitive
				body ``failed`` when account identity is valid.
			ConnectorAuthError / ConnectorForbiddenError: Proven HTTP 401/403.
			ConnectorServerError: Uncertain delivery (ambiguous HTTP, redirect /
				unexpected transport ``ConnectorError``, body status, malformed
				payload, account_id problems).
			ConnectorUnreachableError: Timeout / connection — single attempt only.
		"""
		account_id, recipient_id, text, idempotency_key = _validate_send_text_request(
			account_id=account_id,
			recipient_id=recipient_id,
			text=text,
			idempotency_key=idempotency_key,
		)

		# Transport only — validation errors above stay definitive ConnectorError.
		response = _post_send_text(
			self.client,
			json_body={
				"account_id": account_id,
				"recipient_id": recipient_id,
				"text": text,
				"idempotency_key": idempotency_key,
			},
		)
		# Status / body handling is outside the transport catch so definitive
		# HTTP 400 and body ``failed`` are not reclassified as uncertain.
		_raise_for_send_text_status(response.status_code)
		try:
			data = response.json() if response.content else {}
		except ValueError as exc:
			raise ConnectorServerError("send_text: response is not valid JSON") from exc
		return validate_send_text_response(data, account_id=account_id)
