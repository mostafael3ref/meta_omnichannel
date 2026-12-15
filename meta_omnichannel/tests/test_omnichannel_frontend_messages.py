"""Regression checks for Inbox message loading / Frappe response handling.

These are source-level and Node-free unit checks (no browser, no Bench).
Realtime soft-refresh behavior is covered by an in-file executable contract
that mirrors public/frontend/omnichannel.js (no separate Socket.IO client).
"""

from __future__ import annotations

import os
import re
import shutil
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from meta_omnichannel.tests._attachment_url_contract import (
	attachment_download_href,
	preferred_attachment_url,
	safe_attachment_url,
	safe_https_url,
)

ROOT = Path(__file__).resolve().parents[2]
PLAIN_JS = ROOT / "meta_omnichannel" / "public" / "frontend" / "omnichannel.js"
PLAIN_CSS = ROOT / "meta_omnichannel" / "public" / "frontend" / "omnichannel.css"
VUE_API = ROOT / "frontend" / "src" / "api.js"
VUE_APP = ROOT / "frontend" / "src" / "App.vue"
VUE_CSS = ROOT / "frontend" / "src" / "styles.css"
WWW = ROOT / "meta_omnichannel" / "www" / "omnichannel.html"

REALTIME_EVENT = "omnichannel_conversation_updated"
REALTIME_DEBOUNCE_MS = 400


def validate_conversation_hint(payload: Any) -> Optional[str]:
	"""Event payload is a hint only — nonempty conversation string required."""
	if not isinstance(payload, dict):
		return None
	name = payload.get("conversation")
	if not isinstance(name, str):
		return None
	trimmed = name.strip()
	return trimmed or None


def is_permission_error(err: Any) -> bool:
	msg = str(getattr(err, "message", None) or err or "").lower()
	return any(
		token in msg
		for token in (
			"not permitted",
			"permissionerror",
			"permission denied",
			"forbidden",
			"403",
		)
	)


@dataclass
class UiChrome:
	scroll_top: float = 0.0
	near_bottom: bool = True
	focus_composer: bool = False
	caret_start: Optional[int] = None
	caret_end: Optional[int] = None
	draft: str = ""


def capture_ui_chrome(
	*,
	scroll_top: float,
	scroll_height: float,
	client_height: float,
	focus_composer: bool,
	caret_start: Optional[int],
	caret_end: Optional[int],
	draft: str,
) -> UiChrome:
	near_bottom = scroll_height - scroll_top - client_height < 80
	return UiChrome(
		scroll_top=scroll_top,
		near_bottom=near_bottom,
		focus_composer=focus_composer,
		caret_start=caret_start,
		caret_end=caret_end,
		draft=draft,
	)


def restore_scroll(
	chrome: UiChrome, *, scroll_height: float, force_to_latest: bool = False
) -> float:
	"""Mirror restoreUiChrome message scroll rules in omnichannel.js."""
	if force_to_latest:
		return scroll_height
	if chrome.near_bottom:
		return scroll_height
	return chrome.scroll_top


@dataclass
class SoftRefreshInbox:
	"""Minimal state machine matching soft list/message refresh semantics."""

	selected: Optional[str] = None
	draft: str = ""
	messages: List[Dict[str, Any]] = field(default_factory=list)
	panel: Optional[Dict[str, Any]] = field(default_factory=dict)
	conversations: List[Dict[str, Any]] = field(default_factory=list)
	list_calls: int = 0
	message_calls: List[str] = field(default_factory=list)
	panel_calls: int = 0
	list_gen: int = 0
	messages_gen: int = 0
	subscribed: bool = False
	pending: Set[str] = field(default_factory=set)
	reconnect_pending: bool = False
	debounce_scheduled: bool = False
	permission_cleared: bool = False
	list_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None
	messages_provider: Optional[Callable[[str], List[Dict[str, Any]]]] = None
	messages_error: Optional[BaseException] = None

	def subscribe_once(self, realtime_available: bool = True) -> bool:
		if self.subscribed:
			return False
		if not realtime_available:
			return False
		self.subscribed = True
		return True

	def on_event(self, payload: Any) -> None:
		name = validate_conversation_hint(payload)
		if not name:
			return
		self.pending.add(name)
		self.debounce_scheduled = True

	def on_reconnect(self) -> None:
		self.reconnect_pending = True
		if self.selected:
			self.pending.add(self.selected)
		self.debounce_scheduled = True

	def flush(self) -> None:
		hints = set(self.pending)
		self.pending.clear()
		do_reconnect = self.reconnect_pending
		self.reconnect_pending = False
		self.debounce_scheduled = False
		selected_before = self.selected

		self._soft_load_list()
		refresh_messages = do_reconnect or (
			selected_before is not None and selected_before in hints
		)
		if refresh_messages and self.selected and (
			selected_before is None or self.selected == selected_before
		):
			self._soft_refresh_messages(self.selected)

	def _soft_load_list(self) -> None:
		gen = self.list_gen + 1
		self.list_gen = gen
		self.list_calls += 1
		items = self.list_provider() if self.list_provider else list(self.conversations)
		if gen != self.list_gen:
			return
		self.conversations = items

	def _soft_refresh_messages(self, conversation: str) -> None:
		if not self.selected or self.selected != conversation:
			return
		gen = self.messages_gen + 1
		self.messages_gen = gen
		self.message_calls.append(conversation)
		try:
			if self.messages_error is not None:
				raise self.messages_error
			items = (
				self.messages_provider(conversation)
				if self.messages_provider
				else list(self.messages)
			)
		except BaseException as err:
			if gen != self.messages_gen:
				return
			if self.selected != conversation:
				return
			if is_permission_error(err):
				self.clear_inaccessible()
				return
			raise
		if gen != self.messages_gen:
			return
		if self.selected != conversation:
			return
		self.messages = items

	def open_conversation(self, name: str) -> None:
		self.selected = name
		self.messages_gen += 1
		self.panel_calls += 1

	def clear_inaccessible(self) -> None:
		self.selected = None
		self.messages = []
		self.panel = None
		self.draft = ""
		self.messages_gen += 1
		self.permission_cleared = True


class TestDeployedFrontendIsPlainBundle(unittest.TestCase):
	def test_www_loads_public_frontend_bundle(self):
		"""Deployed /omnichannel serves public/frontend (not Vue src directly)."""
		html = WWW.read_text(encoding="utf-8")
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("/assets/meta_omnichannel/frontend/omnichannel.js", html)
		self.assertIn("/assets/meta_omnichannel/frontend/omnichannel.css", html)
		self.assertNotIn("frontend/src/App.vue", html)
		self.assertIn("no-build fallback", js)
		self.assertNotIn("createApp", js)

	def test_plain_js_facebook_page_name_layout(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		css = PLAIN_CSS.read_text(encoding="utf-8")
		self.assertIn("function conversationPrimaryTitle", js)
		self.assertIn("function buildChatHeaderTitle", js)
		self.assertIn("conversationPrimaryTitle(c)", js)
		self.assertIn("conversationPrimaryTitle(selected)", js)
		self.assertIn("page_id_label", js)
		self.assertIn("oc-chat-page-id", js)
		self.assertIn("oc-chat-page-name", js)
		self.assertIn("oc-chat-title-primary", js)
		self.assertIn(".oc-chat-page-name", css)
		self.assertIn(".oc-chat-page-id", css)
		self.assertIn("patchPreservedChatHeader", js)
		self.assertIn("fresh.page_name", js)
		# Customer primary title never prefers page_name.
		title_fn = js[
			js.index("function conversationPrimaryTitle") : js.index("function conversationInitials")
		]
		self.assertNotIn("conversationPageName", title_fn)
		self.assertNotIn("page_name", title_fn)
		self.assertIn("participant_name", title_fn)
		self.assertIn("participant_id", title_fn)
		self.assertIn("customer_name", title_fn)
		header_fn = js[
			js.index("function buildChatHeaderTitle") : js.index("async function loadList")
		]
		self.assertIn("conversationPrimaryTitle(selected)", header_fn)
		self.assertIn("oc-chat-page-name", header_fn)
		self.assertIn("conversationPageName(selected)", header_fn)
		self.assertIn("conversationPrimaryTitle(c)", js)

	def test_plain_js_customer_panel_uses_primary_title(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("oc-customer-title", js)
		self.assertIn("conversationPrimaryTitle(state.selected)", js)
		self.assertIn("function patchPreservedCustomerTitle", js)
		# Secondary line still shows provider / participant_id.
		self.assertIn(
			"`${state.selected.provider} / ${state.selected.participant_id}`",
			js,
		)
		# Facebook page metadata remains secondary in the customer panel.
		self.assertIn('provider || "") === "Facebook"', js)
		self.assertIn("conversationPageName(state.selected)", js)
		# Old bold participant_name HTML injection must be gone.
		self.assertNotIn(
			"html: `<strong>${state.selected.participant_name || \"\"}</strong>`",
			js,
		)


def conversation_primary_title(
	c: Optional[Dict[str, Any]], *, empty_chat: str = "Select a conversation"
) -> str:
	"""Mirror published omnichannel.js conversationPrimaryTitle (customer-first)."""
	if not c:
		return empty_chat
	contact = str(c.get("contact_display_name") or "").strip()
	if contact:
		return contact
	meta = str(c.get("customer_name") or "").strip()
	if meta:
		return meta
	name = str(c.get("participant_name") or "").strip()
	pid = str(c.get("participant_id") or "").strip()
	return name or pid or empty_chat


class TestFacebookCustomerPageIdentitySeparation(unittest.TestCase):
	"""Customer title must never fall back to Facebook page_name."""

	def test_facebook_participant_name_is_primary(self):
		title = conversation_primary_title(
			{
				"provider": "Facebook",
				"participant_name": "Ada Lovelace",
				"participant_id": "29485925441103212",
				"page_name": "White box",
				"page_id": "327138907153012",
			}
		)
		self.assertEqual(title, "Ada Lovelace")

	def test_missing_participant_name_falls_back_to_psid(self):
		title = conversation_primary_title(
			{
				"provider": "Facebook",
				"participant_name": "",
				"participant_id": "29485925441103212",
				"page_name": "White box",
			}
		)
		self.assertEqual(title, "29485925441103212")

	def test_page_name_never_used_as_customer_fallback(self):
		title = conversation_primary_title(
			{
				"provider": "Facebook",
				"participant_name": None,
				"participant_id": None,
				"page_name": "White box",
			}
		)
		self.assertNotEqual(title, "White box")
		self.assertEqual(title, "Select a conversation")

	def test_instagram_titles_unchanged(self):
		title = conversation_primary_title(
			{
				"provider": "Instagram",
				"participant_name": "ig_user",
				"participant_id": "IG-1",
				"page_name": "ShouldNotAppear",
			}
		)
		self.assertEqual(title, "ig_user")

	def test_whatsapp_titles_unchanged(self):
		title = conversation_primary_title(
			{
				"provider": "WhatsApp",
				"participant_name": "wa_user",
				"participant_id": "WA-1",
				"page_name": "ShouldNotAppear",
			}
		)
		self.assertEqual(title, "wa_user")

	def test_source_primary_title_ignores_page_name(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		fn = js[
			js.index("function conversationPrimaryTitle") : js.index("function conversationInitials")
		]
		self.assertIn("contact_display_name", fn)
		self.assertIn("customer_name", fn)
		self.assertIn("participant_name", fn)
		self.assertNotIn("page_name", fn)
		self.assertNotIn("conversationPageName", fn)

	def test_manual_contact_name_beats_meta_and_page(self):
		title = conversation_primary_title(
			{
				"provider": "Facebook",
				"contact_display_name": "Manual Contact",
				"customer_name": "Mostafa Elareef",
				"participant_name": "29485925441103212",
				"page_name": "White box",
			}
		)
		self.assertEqual(title, "Manual Contact")

	def test_meta_customer_name_beats_psid(self):
		title = conversation_primary_title(
			{
				"provider": "Facebook",
				"customer_name": "Mostafa Elareef",
				"participant_name": "29485925441103212",
				"page_name": "White box",
			}
		)
		self.assertEqual(title, "Mostafa Elareef")

	def test_source_list_header_panel_share_customer_title(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("conversationPrimaryTitle(c)", js)
		self.assertIn("conversationPrimaryTitle(selected)", js)
		self.assertIn("conversationPrimaryTitle(state.selected)", js)
		self.assertIn("patchPreservedCustomerTitle", js)
		self.assertIn("buildCustomerAvatar(state.selected", js)
		self.assertIn("oc-customer-title", js)

	def test_source_page_name_secondary_in_header_and_panel(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		css = PLAIN_CSS.read_text(encoding="utf-8")
		header_fn = js[
			js.index("function buildChatHeaderTitle") : js.index("async function loadList")
		]
		self.assertIn('className: "oc-chat-page-name"', header_fn)
		self.assertIn("conversationPageName(selected)", header_fn)
		self.assertIn("conversationPageName(state.selected)", js)
		self.assertIn(".oc-chat-page-name", css)
		# Obsolete e247429 primary-page behavior must stay gone.
		self.assertNotIn("Facebook: page_name primary", js)

	def test_messaging_recipient_still_conversation_name(self):
		"""Send APIs address the conversation doc — not display titles."""
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn('call("meta_omnichannel.api.inbox.send_message"', js)
		self.assertIn("conversation: conversationName", js)
		self.assertIn("const conversationName = state.selected.name", js)

	def test_contact_and_lead_links_unchanged(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("state.panel.lead.name", js)
		self.assertIn("state.panel.contact.name", js)
		self.assertIn("/app/crm-lead/", js)
		self.assertIn("/app/contact/", js)
		self.assertIn(
			"meta_omnichannel.crm_integration.service.get_customer_panel",
			js,
		)


class TestFrappeCallDoesNotDropMessageOnServerMessages(unittest.TestCase):
	def test_plain_js_does_not_treat_server_messages_alone_as_failure(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertNotRegex(
			js,
			r"if\s*\(\s*data\.exc\s*\|\|\s*data\._server_messages\s*\)",
			"call() must not throw solely because _server_messages is present",
		)
		self.assertIn("!response.ok || data.exc", js)

	def test_vue_unwrap_helper_keeps_message_when_server_messages_present(self):
		# Execute the pure helper logic mirrored in api.js via a tiny eval of the
		# exported behavior by re-implementing the contract under test in Python.
		from meta_omnichannel.tests._frappe_response_contract import unwrap_frappe_message

		payload = {
			"message": {"items": [{"name": "m1"}], "total": 1},
			"_server_messages": '["{\\"message\\":\\"FYI\\"}"]',
		}
		result = unwrap_frappe_message(payload, ok=True)
		self.assertEqual(result["items"][0]["name"], "m1")

		with self.assertRaises(ValueError):
			unwrap_frappe_message({"exc": "Traceback", "message": {"items": []}}, ok=True)


class TestOpenConversationDoesNotCouplePanelToMessages(unittest.TestCase):
	def test_plain_js_loads_messages_before_panel(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		# Guard against regressing to Promise.all([list_messages, get_customer_panel])
		self.assertIsNone(
			re.search(
				r"Promise\.all\(\[\s*call\(\s*[\"']meta_omnichannel\.api\.inbox\.list_messages",
				js,
			)
		)
		self.assertIn("list_messages", js)
		self.assertIn("get_customer_panel", js)
		self.assertIn("state.messages = (msgData && msgData.items) || []", js)

	def test_vue_app_loads_messages_independently(self):
		vue = VUE_APP.read_text(encoding="utf-8")
		self.assertIsNone(
			re.search(
				r"Promise\.all\(\[\s*call\(\s*[\"']meta_omnichannel\.api\.inbox\.list_messages",
				vue,
			)
		)
		self.assertIn("messages.value = (msgData && msgData.items) || []", vue)


class TestPendingChannelDoesNotHideFacebookMessages(unittest.TestCase):
	def test_pending_placeholder_only_for_non_facebook(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		# Composer/pending gate allows Facebook + Instagram; other providers show pending.
		self.assertIn(
			"function providerSupportsTextComposer(provider)",
			js,
		)
		self.assertIn(
			'if (state.selected && !providerSupportsTextComposer(state.selected.provider))',
			js,
		)
		msg_idx = js.index('className: "oc-messages"')
		pending_render_idx = js.index("t(\"pending_channel\")")
		self.assertLess(msg_idx, pending_render_idx)

	def test_instagram_uses_text_composer_without_attachments(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("function providerSupportsTextComposer(provider)", js)
		self.assertIn('return provider === "Facebook" || provider === "Instagram";', js)
		self.assertIn(
			"if (!state.selected || !providerSupportsTextComposer(state.selected.provider)) return;",
			js,
		)
		self.assertIn('const isFacebook = !!(state.selected && state.selected.provider === "Facebook");', js)
		self.assertIn("const INSTAGRAM_TEXT_MAX_LEN = 2000;", js)
		self.assertIn("function composerTextWithinLimit(text, provider)", js)
		self.assertIn('if (provider !== "Instagram") return true;', js)

	def test_enter_sends_from_shared_composer(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("onkeydown: (e) => {", js)
		self.assertIn('if (e.key === "Enter" && !e.shiftKey)', js)
		self.assertIn("sendComposer();", js)


class TestSafeHttpsUrlContract(unittest.TestCase):
	def test_accepts_https_only(self):
		ok = "https://scontent.xx.fbcdn.net/v/t1/a.jpg?oe=1&oh=2"
		self.assertEqual(safe_https_url(ok), ok)
		self.assertIsNone(safe_https_url("http://cdn.example/a.jpg"))
		self.assertIsNone(safe_https_url("javascript:alert(1)"))
		self.assertIsNone(safe_https_url("data:text/html,<script>"))
		self.assertIsNone(safe_https_url(""))
		self.assertIsNone(safe_https_url(None))
		self.assertIsNone(safe_https_url("not a url"))

	def test_safe_attachment_url_accepts_private_and_https(self):
		self.assertEqual(
			safe_attachment_url("/private/files/omni_x.jpg"),
			"/private/files/omni_x.jpg",
		)
		self.assertEqual(
			preferred_attachment_url(
				attachment_file_url="/private/files/a.jpg",
				attachment_url="https://cdn.example/a.jpg",
			),
			"/private/files/a.jpg",
		)
		self.assertIsNone(safe_attachment_url("//cdn.example/x"))
		self.assertIsNone(safe_attachment_url("/files/public.jpg"))
		self.assertIsNone(safe_attachment_url("javascript:alert(1)"))

	def test_private_download_uses_frappe_handler(self):
		href = attachment_download_href("/private/files/omni_x.jpg")
		self.assertIsNotNone(href)
		self.assertTrue(href.startswith("/api/method/frappe.handler.download_file?"))
		self.assertIn("file_url=", href)
		self.assertIn("omni_x.jpg", href)
		# External Meta: plain https fallback (no forced download claim).
		self.assertEqual(
			attachment_download_href("https://cdn.example/a.jpg"),
			"https://cdn.example/a.jpg",
		)

	def test_private_paths_accept_unicode_spaces_and_encode_download(self):
		from urllib.parse import parse_qs, unquote, urlparse

		from meta_omnichannel.tests._attachment_url_contract import (
			attachment_download_href,
			safe_private_file_path,
		)

		arabic = "/private/files/تقرير المبيعات.pdf"
		self.assertEqual(safe_private_file_path(arabic), arabic)
		self.assertEqual(
			safe_private_file_path("/private/files/my report.pdf"),
			"/private/files/my report.pdf",
		)
		self.assertEqual(
			safe_attachment_url("/private/files/ok.jpg"),
			"/private/files/ok.jpg",
		)
		href = attachment_download_href(arabic)
		qs = parse_qs(urlparse(href).query)
		self.assertEqual(unquote(qs["file_url"][0]), arabic)
		js = PLAIN_JS.read_text(encoding="utf-8")
		fn = js[js.index("function safePrivateFilePath") : js.index("function safeAttachmentUrl")]
		self.assertIn("decodeURIComponent", fn)
		self.assertNotIn("/\\s/.test(s)", fn)

	def test_plain_js_and_vue_enforce_https(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		vue = VUE_APP.read_text(encoding="utf-8")
		self.assertIn("function safeHttpsUrl", js)
		self.assertIn('u.protocol !== "https:"', js)
		self.assertIn("function safeAttachmentUrl", js)
		self.assertIn("function safePrivateFilePath", js)
		self.assertIn("preferredAttachmentUrl", js)
		self.assertIn("/private/files/", js)
		self.assertIn("frappe.handler.download_file", js)
		self.assertIn("function getLightboxFocusables", js)
		self.assertIn("lightboxTrigger", js)
		self.assertIn("function safeHttpsUrl", vue)
		self.assertIn('u.protocol !== "https:"', vue)


class TestAttachmentRenderingSource(unittest.TestCase):
	def test_plain_js_renders_image_audio_video_and_file(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn('el("img"', js)
		self.assertIn('el("audio"', js)
		self.assertIn('el("video"', js)
		self.assertIn("renderSafeAttachmentLink", js)
		self.assertIn('type === "Image"', js)
		self.assertIn('type === "Audio"', js)
		self.assertIn('type === "Video"', js)
		self.assertIn("loading", js)
		self.assertIn("controls", js)
		self.assertIn('rel: "noopener noreferrer"', js)
		self.assertIn("onerror: onMediaError", js)
		self.assertIn("replaceWith(renderSafeAttachmentLink", js)
		# File/PDF Open must use authorized download_file — not raw /private/files href.
		link_fn = js[
			js.index("function renderSafeAttachmentLink") : js.index("function attachmentDownloadHref")
		]
		self.assertIn("attachmentDownloadHref(", link_fn)
		self.assertNotIn("href: url,", link_fn)
		# Must not fall back to label-only for attachments with URLs.
		self.assertNotIn("el(\"div\", { text: m.text_content || m.message_type })", js)
		self.assertIn("renderMessageBody(m)", js)
		# Captions preserved separately from media.
		self.assertIn('className: "oc-bubble-text"', js)
		self.assertIn("attachment_unavailable", js)
		self.assertIn("preferredAttachmentUrl(m)", js)
		self.assertIn("openImageLightbox", js)
		self.assertIn("Escape", js)
		self.assertIn("download_attachment", js)
		self.assertIn("attachmentDownloadHref", js)
		self.assertIn("renderDownloadAction", js)
		self.assertIn('ev.key !== "Tab"', js)
		self.assertIn("trigger.focus", js)

	def test_plain_js_never_injects_attachment_via_innerhtml(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		# Attachment path must use setAttribute/textContent helpers, not html:.
		attach_fn = js[js.index("function renderAttachmentBlock") : js.index("function renderMessageBody")]
		self.assertNotIn("innerHTML", attach_fn)
		self.assertNotIn("html:", attach_fn)

	def test_vue_renders_image_audio_video_file_and_fallbacks(self):
		vue = VUE_APP.read_text(encoding="utf-8")
		self.assertIn('v-if="m.message_type === \'Image\'"', vue)
		self.assertIn('v-else-if="m.message_type === \'Audio\'"', vue)
		self.assertIn('v-else-if="m.message_type === \'Video\'"', vue)
		self.assertIn('rel="noopener noreferrer"', vue)
		self.assertIn('@error="markMediaFailed(m.name)"', vue)
		self.assertIn("attachment_unavailable", vue)
		self.assertIn("messageCaption(m)", vue)
		self.assertIn("safeHttpsUrl(m.attachment_url)", vue)
		# Old unsafe bare href without https gate must be gone.
		self.assertNotIn('<a :href="m.attachment_url" target="_blank" rel="noopener">Attachment</a>', vue)

	def test_css_constrains_media(self):
		plain = PLAIN_CSS.read_text(encoding="utf-8")
		self.assertIn(".oc-attach-media", plain)
		self.assertIn("max-width: 100%", plain)
		self.assertIn("max-height: 320px", plain)
		self.assertIn("min-width: 0", plain)
		self.assertIn("object-fit: contain", plain)
		self.assertIn(".oc-lightbox", plain)
		# Vue CSS unchanged in this step — keep prior media constraints.
		vue_css = VUE_CSS.read_text(encoding="utf-8")
		self.assertIn(".oc-attach-media", vue_css)
		self.assertIn("max-width: 100%", vue_css)
		self.assertIn("max-height: 320px", vue_css)

	def test_css_viewport_bounded_independent_scroll(self):
		"""Inbox shell stays viewport-bound; messages + list scroll inside columns."""
		css = PLAIN_CSS.read_text(encoding="utf-8")
		# Account for Frappe website header so the composer stays on-screen.
		self.assertIn("--oc-web-chrome", css)
		self.assertIn("calc(100vh - var(--oc-web-chrome))", css)
		self.assertIn("calc(100dvh - var(--oc-web-chrome))", css)
		# Shell fills the app root — not raw 100dvh (that ignores the navbar).
		self.assertRegex(css, r"\.oc-shell\s*\{[^}]*height:\s*100%")
		self.assertRegex(css, r"\.oc-shell\s*\{[^}]*overflow:\s*hidden")
		self.assertNotRegex(css, r"\.oc-shell\s*\{[^}]*100dvh")
		self.assertRegex(
			css,
			r"\.oc-side,\s*\.oc-list,\s*\.oc-chat,\s*\.oc-customer\s*\{[^}]*min-height:\s*0",
		)
		# Chat column: header | scrollable messages | composer.
		self.assertIn("grid-template-rows: auto minmax(0, 1fr) auto", css)
		msgs_block = css[css.index(".oc-messages") : css.index(".oc-bubble")]
		self.assertIn("min-height: 0", msgs_block)
		self.assertIn("overflow-y: auto", msgs_block)
		# Conversation list scrolls independently of the toolbar.
		self.assertIn(".oc-list-items", css)
		list_items = css[css.index(".oc-list-items") : css.index(".oc-list-toolbar input")]
		self.assertIn("min-height: 0", list_items)
		self.assertIn("overflow-y: auto", list_items)
		# Mobile still allows page flow while chat keeps a bounded height.
		mobile = css[css.index("@media (max-width: 760px)") :]
		self.assertIn("overflow: auto", mobile)
		self.assertIn("height: min(70vh, 640px)", mobile)

	def test_css_bubbles_do_not_become_scroll_containers(self):
		"""Message bubbles must expand to content; only .oc-messages scrolls."""
		css = PLAIN_CSS.read_text(encoding="utf-8")
		# Isolate the desktop bubble rule (before inbound/outbound modifiers).
		bubble_start = css.index(".oc-bubble {")
		bubble_end = css.index(".oc-bubble.inbound")
		# Strip comments so prose cannot trip property assertions.
		bubble = re.sub(r"/\*.*?\*/", "", css[bubble_start:bubble_end], flags=re.S)
		self.assertIn("flex-shrink: 0", bubble)
		self.assertIn("height: auto", bubble)
		self.assertIn("max-height: none", bubble)
		self.assertIn("overflow: visible", bubble)
		# Single-axis overflow on a flex item forces the other axis to auto.
		self.assertNotRegex(bubble, r"overflow-x\s*:")
		self.assertNotRegex(bubble, r"overflow-y\s*:")
		self.assertNotRegex(bubble, r"overflow\s*:\s*(auto|scroll|hidden)")
		# Text nodes also stay non-scrollable.
		text_block = re.sub(
			r"/\*.*?\*/",
			"",
			css[css.index(".oc-bubble-text") : css.index(".oc-attach")],
			flags=re.S,
		)
		self.assertIn("overflow: visible", text_block)
		self.assertNotIn("overflow-y: auto", text_block)
		self.assertNotIn("max-height", text_block)


class TestRealtimeSoftRefreshContract(unittest.TestCase):
	"""Executable soft-refresh behavior (no browser). Wiring checks are separate."""

	def test_invalid_payload_ignored(self):
		self.assertIsNone(validate_conversation_hint(None))
		self.assertIsNone(validate_conversation_hint("CONV-1"))
		self.assertIsNone(validate_conversation_hint({"conversation": ""}))
		self.assertIsNone(validate_conversation_hint({"conversation": "   "}))
		self.assertIsNone(validate_conversation_hint({"conversation": 12}))
		self.assertIsNone(validate_conversation_hint({"conversation": None}))
		self.assertEqual(validate_conversation_hint({"conversation": " CONV-1 "}), "CONV-1")

		inbox = SoftRefreshInbox(selected="CONV-1")
		inbox.on_event({"conversation": ""})
		inbox.on_event({"other": "CONV-1"})
		inbox.on_event(None)
		self.assertEqual(inbox.pending, set())
		self.assertFalse(inbox.debounce_scheduled)

	def test_burst_events_coalesced_to_one_list_refresh(self):
		inbox = SoftRefreshInbox(selected="CONV-A", conversations=[{"name": "CONV-A"}])
		inbox.list_provider = lambda: [{"name": "CONV-A"}, {"name": "CONV-B"}]
		inbox.messages_provider = lambda _c: [{"name": "m1"}]
		inbox.on_event({"conversation": "CONV-A"})
		inbox.on_event({"conversation": "CONV-A"})
		inbox.on_event({"conversation": "CONV-B"})
		self.assertEqual(inbox.pending, {"CONV-A", "CONV-B"})
		inbox.flush()
		self.assertEqual(inbox.list_calls, 1)
		self.assertEqual(inbox.message_calls, ["CONV-A"])
		self.assertEqual(inbox.pending, set())

	def test_only_active_conversation_refreshes_messages(self):
		inbox = SoftRefreshInbox(selected="CONV-A")
		inbox.messages_provider = lambda c: [{"name": f"msg-{c}"}]
		inbox.on_event({"conversation": "CONV-B"})
		inbox.flush()
		self.assertEqual(inbox.list_calls, 1)
		self.assertEqual(inbox.message_calls, [])

		inbox.on_event({"conversation": "CONV-A"})
		inbox.flush()
		self.assertEqual(inbox.message_calls, ["CONV-A"])
		self.assertEqual(inbox.panel_calls, 0)

	def test_soft_refresh_never_reloads_customer_panel(self):
		inbox = SoftRefreshInbox(selected="CONV-1", panel={"lead": {"name": "L1"}})
		inbox.messages_provider = lambda _c: [{"name": "m2"}]
		panel_before = inbox.panel
		inbox.on_event({"conversation": "CONV-1"})
		inbox.flush()
		self.assertIs(inbox.panel, panel_before)
		self.assertEqual(inbox.panel_calls, 0)

	def test_draft_and_scroll_chrome_preserved(self):
		chrome = capture_ui_chrome(
			scroll_top=120,
			scroll_height=500,
			client_height=200,
			focus_composer=True,
			caret_start=3,
			caret_end=3,
			draft="hello draft",
		)
		self.assertFalse(chrome.near_bottom)
		self.assertEqual(restore_scroll(chrome, scroll_height=600), 120)
		self.assertEqual(chrome.draft, "hello draft")
		self.assertTrue(chrome.focus_composer)
		self.assertEqual(chrome.caret_start, 3)

		near = capture_ui_chrome(
			scroll_top=410,
			scroll_height=500,
			client_height=200,
			focus_composer=False,
			caret_start=None,
			caret_end=None,
			draft="x",
		)
		self.assertTrue(near.near_bottom)
		self.assertEqual(restore_scroll(near, scroll_height=700), 700)

		# Opening a different conversation always jumps to latest, even if chrome
		# still remembers a mid-thread reading position from the prior thread.
		self.assertEqual(
			restore_scroll(chrome, scroll_height=900, force_to_latest=True),
			900,
		)

		inbox = SoftRefreshInbox(selected="CONV-1", draft="keep me")
		inbox.messages_provider = lambda _c: [{"name": "m"}]
		inbox.on_event({"conversation": "CONV-1"})
		inbox.flush()
		self.assertEqual(inbox.draft, "keep me")

	def test_stale_response_does_not_overwrite_new_selection(self):
		inbox = SoftRefreshInbox(selected="CONV-OLD", messages=[{"name": "old"}])

		def slow_messages(conversation: str):
			inbox.open_conversation("CONV-NEW")
			return [{"name": f"stale-{conversation}"}]

		inbox.messages_provider = slow_messages
		inbox.on_event({"conversation": "CONV-OLD"})
		inbox.flush()
		self.assertEqual(inbox.selected, "CONV-NEW")
		self.assertEqual(inbox.messages, [{"name": "old"}])
		self.assertEqual(inbox.message_calls, ["CONV-OLD"])

	def test_permission_error_clears_private_data(self):
		inbox = SoftRefreshInbox(
			selected="PRIVATE-1",
			draft="secret draft",
			messages=[{"name": "private-msg"}],
			panel={"lead": {"name": "L"}},
		)
		inbox.messages_error = PermissionError("Not permitted")
		inbox.on_event({"conversation": "PRIVATE-1"})
		inbox.flush()
		self.assertTrue(inbox.permission_cleared)
		self.assertIsNone(inbox.selected)
		self.assertEqual(inbox.messages, [])
		self.assertIsNone(inbox.panel)
		self.assertEqual(inbox.draft, "")

	def test_reconnect_schedules_one_soft_refresh(self):
		inbox = SoftRefreshInbox(selected="CONV-1")
		inbox.messages_provider = lambda _c: [{"name": "after-reconnect"}]
		inbox.on_reconnect()
		self.assertTrue(inbox.debounce_scheduled)
		self.assertTrue(inbox.reconnect_pending)
		inbox.flush()
		self.assertEqual(inbox.list_calls, 1)
		self.assertEqual(inbox.message_calls, ["CONV-1"])
		self.assertFalse(inbox.reconnect_pending)

	def test_subscribe_exactly_once_and_works_without_realtime(self):
		inbox = SoftRefreshInbox()
		self.assertTrue(inbox.subscribe_once(True))
		self.assertFalse(inbox.subscribe_once(True))
		self.assertTrue(inbox.subscribed)

		offline = SoftRefreshInbox()
		self.assertFalse(offline.subscribe_once(False))
		self.assertFalse(offline.subscribed)
		offline.list_provider = lambda: [{"name": "C1"}]
		offline._soft_load_list()
		self.assertEqual(len(offline.conversations), 1)


class TestRealtimeSoftRefreshWiring(unittest.TestCase):
	"""Source wiring for published omnichannel.js — does not prove browser runtime."""

	def test_subscribes_once_to_permission_scoped_event(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn('const REALTIME_EVENT = "omnichannel_conversation_updated"', js)
		self.assertIn(REALTIME_EVENT, js)
		self.assertIn("frappe.realtime", js)
		self.assertIn("rt.on(REALTIME_EVENT, onConversationUpdated)", js)
		self.assertIn("realtimeSubscribed && realtimeEventSocket === rt.socket", js)
		self.assertEqual(js.count("subscribeRealtimeOnce()"), 3)  # def + retry + boot
		self.assertIn("rt.connect()", js)
		self.assertIn("ensureRealtimeConnected", js)
		self.assertIn("scheduleRealtimeSubscribeRetry", js)
		self.assertIn("clearRealtimeSubscribeRetry", js)
		self.assertIn('socket.on("connect", onRealtimeSocketConnect)', js)
		self.assertIn("realtimeBoundSocket === socket", js)
		# Must not mark subscribed before socket exists (Frappe on() no-ops).
		self.assertIn("!rt.socket", js)
		# Prefer Frappe lifecycle connect over raw socket.connect for lazy_connect.
		self.assertNotRegex(js, r"socket\.disconnected.*socket\.connect\(\)")

	def test_soft_message_refresh_skips_open_conversation_and_panel(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		start = js.index("async function softRefreshMessages")
		end = js.index("async function openConversation")
		soft = js[start:end]
		self.assertIn("fetchLatestMessagePage", soft)
		self.assertNotIn("get_customer_panel", soft)
		self.assertNotIn("openConversation(", soft)
		self.assertNotIn("mark_conversation_read", soft)
		self.assertNotIn("unread_count = 0", soft)
		self.assertIn("isPermissionError", soft)
		self.assertIn("clearInaccessibleConversation", soft)
		self.assertIn("pendingSoftMessageRefresh", soft)
		self.assertIn("async function refreshAfterSend", soft)
		self.assertIn("softRefreshMessages(conversationName)", soft)

	def test_attach_onclick_uses_live_composer_can_compose(self):
		"""finishSending syncs disabled without rebuilding onclick — must re-check live."""
		js = PLAIN_JS.read_text(encoding="utf-8")
		marker = 'className: "oc-btn secondary oc-composer-attach"'
		attach_idx = js.index(marker)
		snippet = js[attach_idx : attach_idx + 450]
		self.assertIn("composerCanCompose()", snippet)
		self.assertNotIn("if (!canCompose) return", snippet)

	def test_fetch_latest_message_page_loads_tip_when_has_more(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		start = js.index("async function fetchLatestMessagePage")
		end = js.index("async function softRefreshMessages")
		body = js[start:end]
		self.assertIn("has_more", body)
		self.assertIn("total - limit", body)
		self.assertIn("MESSAGE_PAGE_SIZE", body)

		flush_start = js.index("async function flushRealtimeRefresh")
		flush_end = js.index("function scheduleRealtimeRefresh")
		flush = js[flush_start:flush_end]
		self.assertIn("softLoadList()", flush)
		self.assertIn("softRefreshMessages(", flush)
		self.assertNotIn("get_customer_panel", flush)
		self.assertNotIn("openConversation(", flush)

	def test_send_success_uses_soft_refresh_not_open_conversation(self):
		"""Post-send must not flash full-chat Loading via openConversation."""
		js = PLAIN_JS.read_text(encoding="utf-8")
		send_msg = js[
			js.index("async function sendMessage()") : js.index("async function sendAttachmentQueue")
		]
		send_queue = js[
			js.index("async function sendAttachmentQueue") : js.index(
				"async function sendImageMessage()"
			)
		]
		for body, label in (
			(send_msg, "sendMessage"),
			(send_queue, "sendAttachmentQueue"),
		):
			self.assertIn("refreshAfterSend(", body, label)
			self.assertNotIn("openConversation(", body, label)
			self.assertNotIn("loadingChat = true", body, label)
		# Thin wrappers must delegate to the shared queue / soft-refresh path.
		self.assertIn("sendAttachmentQueue", js)
		self.assertIn("async function sendImageMessage()", js)
		self.assertIn("async function sendCombinedImageAndText()", js)
		refresh = js[
			js.index("async function refreshAfterSend") : js.index("async function openConversation")
		]
		self.assertIn("softRefreshMessages(", refresh)
		self.assertIn("softLoadList()", refresh)
		self.assertNotIn("loadingChat = true", refresh)
		self.assertNotIn("openConversation(", refresh)
		self.assertNotIn("get_customer_panel", refresh)
		# Hard loadList clears error + rebuilds chat; post-send must stay soft.
		self.assertNotIn("loadList()", refresh)

	def test_render_preserves_composer_search_and_note_chrome(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("function captureUiChrome", js)
		self.assertIn("function restoreUiChrome", js)
		self.assertIn("const chrome = captureUiChrome()", js)
		self.assertIn("restoreUiChrome(chrome,", js)
		self.assertIn("preserveScrollExact", js)
		self.assertIn("captureFocusedField", js)
		self.assertIn(".oc-composer textarea", js)
		self.assertIn(".oc-list-toolbar input[type='search']", js)
		self.assertIn(".oc-customer textarea", js)
		self.assertIn("setSelectionRange", js)
		self.assertIn("chrome.nearBottom", js)
		self.assertIn("preserveChat: true", js)
		self.assertIn("openConversationSeq", js)
		# Open → latest; soft refresh reuses nearBottom / scrollTop (no duplicate scrollers).
		self.assertIn("pendingScrollToLatest", js)
		self.assertIn("pendingScrollToLatest = true", js)
		self.assertIn('className: "oc-list-items"', js)
		restore_fn = js[
			js.index("function restoreUiChrome") : js.index("function el(")
		]
		self.assertIn("pendingScrollToLatest && !state.loadingChat", restore_fn)
		self.assertIn("chrome.nearBottom", restore_fn)
		self.assertIn("chrome.scrollTop", restore_fn)

	def test_debounce_window_is_within_required_band(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn(f"const REALTIME_DEBOUNCE_MS = {REALTIME_DEBOUNCE_MS}", js)
		self.assertGreaterEqual(REALTIME_DEBOUNCE_MS, 350)
		self.assertLessEqual(REALTIME_DEBOUNCE_MS, 500)

	def test_graceful_when_realtime_missing(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("!rt || typeof rt.on !== \"function\" || !rt.socket", js)
		self.assertIn("scheduleRealtimeSubscribeRetry", js)
		self.assertIn("subscribeRealtimeOnce();", js)
		self.assertIn("loadList();", js)

	def test_production_surface_has_no_test_only_mutators(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertNotIn("bumpMessagesRefreshGen", js)
		self.assertNotIn("setSearch:", js)
		self.assertNotIn("setFilter:", js)
		self.assertNotIn("setDraft:", js)
		self.assertIn("window.__omnichannelRealtime", js)
		self.assertIn("getState:", js)
		self.assertIn("sendMessage: sendMessage", js)

	def test_send_message_uses_inflight_guard_and_stable_nonce(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("sending: false", js)
		self.assertIn("if (state.sending) return", js)
		self.assertIn("function nonceForDraft", js)
		self.assertIn("function onDraftInput", js)
		self.assertIn("clearSendAttempt()", js)
		self.assertIn("client_nonce: clientNonce", js)
		# Draft cleared only on confirmed success — shared helper used by text + combined.
		self.assertIn("function applyTextSendResult", js)
		helper = js[js.index("function applyTextSendResult") : js.index("async function sendMessage")]
		self.assertIn("result && result.ok", helper)
		self.assertIn("state.draft = \"\"", helper)
		self.assertIn("result.uncertain", helper)
		send_fn = js[
			js.index("async function sendMessage") : js.index("async function sendAttachmentQueue")
		]
		self.assertIn("applyTextSendResult", send_fn)
		self.assertIn("myGen !== sendGeneration", send_fn)
		# Composer disables while sending.
		self.assertIn("!state.sending", js)

	def test_send_image_composer_wiring(self):
		js = PLAIN_JS.read_text(encoding="utf-8")
		self.assertIn("function callMultipart", js)
		self.assertIn("meta_omnichannel.api.inbox.send_image_message", js)
		self.assertIn("meta_omnichannel.api.inbox.send_document_message", js)
		self.assertIn('body.append(fileField, file, file.name || fileField || "upload")', js)
		# Never force multipart Content-Type (browser sets boundary).
		multipart = js[js.index("async function callMultipart") : js.index("function nonce()")]
		self.assertNotIn("Content-Type", multipart)
		self.assertIn("X-Frappe-CSRF-Token", multipart)
		self.assertIn("credentials: \"same-origin\"", multipart)
		self.assertIn("function selectComposerImage", js)
		self.assertIn("function selectComposerAttachment", js)
		self.assertIn("function selectComposerAttachments", js)
		self.assertIn("function sendImageMessage", js)
		self.assertIn("function sendComposer", js)
		self.assertIn("function sendAttachmentQueue", js)
		self.assertIn("imageDrafts", js)
		self.assertIn("MAX_COMPOSER_IMAGE_BYTES", js)
		self.assertIn("MAX_COMPOSER_ATTACHMENT_BYTES", js)
		self.assertIn("MAX_COMPOSER_ATTACHMENTS", js)
		self.assertIn("blockResend", js)
		self.assertIn("image_only_hint", js)
		self.assertIn("image_and_text_hint", js)
		self.assertIn("image_sent_text_pending", js)
		self.assertIn("document_only_hint", js)
		self.assertIn("document_and_text_hint", js)
		self.assertIn("attachments_only_hint", js)
		self.assertIn("function sendCombinedImageAndText", js)
		self.assertIn("function syncComposerControls", js)
		self.assertIn("oc-composer-send", js)
		self.assertIn("oc-composer-attach", js)
		self.assertIn("COMPOSER_ACCEPT", js)
		self.assertIn("multiple: true", js)
		self.assertIn(".pdf", js)
		self.assertIn(".docx", js)
		self.assertIn('field: "document"', js)
		# ERPNext-style Upload modal (device + Library stub).
		self.assertIn("function openUploadModal", js)
		self.assertIn("function closeUploadModal", js)
		self.assertIn("function syncUploadModalContent", js)
		self.assertIn("openUploadModal(ev && ev.currentTarget)", js)
		self.assertIn("oc-upload-file", js)
		self.assertIn("oc-upload-dropzone", js)
		self.assertIn("upload_modal_title", js)
		self.assertIn("upload_my_device", js)
		self.assertIn("upload_library", js)
		self.assertIn("upload_add_attachments", js)
		self.assertIn("upload_library_search", js)
		self.assertIn("upload_library_load_more", js)
		self.assertIn("list_selectable_outbound_files", js)
		self.assertIn("send_image_from_file", js)
		self.assertIn("send_document_from_file", js)
		self.assertIn("selectLibraryAttachment", js)
		self.assertIn("libraryMethod", js)
		self.assertIn('upload_my_device: "جهازي"', js)
		self.assertIn('upload_library_search: "بحث في الملفات"', js)
		self.assertIn('upload_library_load_more: "تحميل المزيد"', js)
		self.assertIn('dir: rtl ? "rtl" : "ltr"', js)
		self.assertIn("document.body || root", js)
		self.assertIn('key === "Escape"', js)
		self.assertIn("getUploadModalFocusables", js)
		self.assertNotIn("className: \"oc-composer-file\"", js)
		# Captions unsupported — multipart attachment request must not append draft text.
		queue = js[
			js.index("async function sendAttachmentQueue") : js.index(
				"async function sendImageMessage"
			)
		]
		self.assertIn("callMultipart", queue)
		# Caption field must not ride on the multipart call (only later send_message).
		self.assertNotIn("text: text", queue.split("send_message")[0])
		self.assertIn("spec.field", queue)
		self.assertIn("client_nonce: snap.nonce", queue)
		# Text follows only after confirmed attachments ok; never as caption field.
		self.assertIn("send_message", queue)
		self.assertIn("stashDeferredText", queue)
		css = (ROOT / "meta_omnichannel" / "public" / "frontend" / "omnichannel.css").read_text(
			encoding="utf-8"
		)
		self.assertIn(".oc-composer-preview", css)
		self.assertIn(".oc-composer-attachments", css)
		self.assertIn(".oc-composer-row.has-attach", css)
		self.assertIn(".oc-composer-doc-badge", css)
		self.assertIn(".oc-composer-filesize", css)
		self.assertIn(".oc-upload-modal", css)
		self.assertIn(".oc-upload-dialog", css)
		self.assertIn(".oc-upload-dropzone", css)
		self.assertIn(".oc-upload-library-empty", css)
		self.assertIn(".oc-upload-library-search", css)
		self.assertIn(".oc-upload-library-more", css)
		self.assertIn(".oc-upload-add", css)
		self.assertIn("@media (max-width: 560px)", css)


def _find_node_executable() -> Optional[str]:
	candidates = [
		Path(os.environ.get("LOCALAPPDATA", ""))
		/ "Programs"
		/ "cursor"
		/ "resources"
		/ "app"
		/ "resources"
		/ "helpers"
		/ "node.exe",
		Path(os.environ.get("ProgramFiles", "")) / "nodejs" / "node.exe",
		Path("/usr/bin/node"),
		Path("/usr/local/bin/node"),
	]
	which = shutil.which("node")
	if which:
		candidates.insert(0, Path(which))
	for path in candidates:
		if path and path.is_file():
			return str(path)
	return None


NODE_HARNESS = r"""
"use strict";
const fs = require("fs");
const assert = require("assert");
const vm = require("vm");
const jsPath = process.argv[2];
const scenario = process.argv[3];

function createEl(tag) {
  const kids = [];
  const listeners = {};
  const attrs = {};
  const node = {
    tagName: String(tag).toUpperCase(),
    className: "",
    id: "",
    style: {},
    children: kids,
    childNodes: kids,
    get firstChild() { return kids[0] || null; },
    get lastChild() { return kids.length ? kids[kids.length - 1] : null; },
    parentNode: null,
    value: "",
    textContent: "",
    selectionStart: 0,
    selectionEnd: 0,
    scrollTop: 0,
    scrollHeight: 200,
    clientHeight: 100,
    disabled: false,
    checked: false,
    selected: false,
    type: "",
    href: "",
    src: "",
    alt: "",
    rel: "",
    target: "",
    rows: "",
    placeholder: "",
    dataset: {},
    _innerHTML: "",
    get innerHTML() { return node._innerHTML; },
    set innerHTML(v) {
      node._innerHTML = String(v);
      if (String(v) === "") {
        while (kids.length) {
          const c = kids.pop();
          c.parentNode = null;
        }
      }
    },
    setAttribute(k, v) {
      attrs[k] = v;
      if (k === "value") node.value = v;
      if (k === "type") node.type = String(v);
      if (k === "class") node.className = v;
      if (k === "id") node.id = String(v);
      // Mirror browser: presence of disabled attribute disables the control.
      if (k === "disabled") node.disabled = true;
    },
    removeAttribute(k) {
      delete attrs[k];
      if (k === "disabled") node.disabled = false;
    },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    removeEventListener() {},
    appendChild(c) {
      if (!c) return c;
      c.parentNode = node;
      kids.push(c);
      return c;
    },
    removeChild(c) {
      const i = kids.indexOf(c);
      if (i >= 0) kids.splice(i, 1);
      c.parentNode = null;
      return c;
    },
    remove() {
      if (node.parentNode) node.parentNode.removeChild(node);
    },
    replaceWith(n) {
      const p = node.parentNode;
      if (!p) return;
      const i = p.children.indexOf(node);
      if (i >= 0) {
        p.children[i] = n;
        n.parentNode = p;
        node.parentNode = null;
      }
    },
    focus() { sandbox.document.activeElement = node; },
    blur() {
      if (sandbox.document.activeElement === node) sandbox.document.activeElement = null;
    },
    setSelectionRange(a, b) { node.selectionStart = a; node.selectionEnd = b; },
    click() {
      const fns = listeners.click || [];
      fns.forEach((fn) => fn({ type: "click", target: node, currentTarget: node }));
    },
    files: null,
    querySelector(sel) { return queryOne(node, sel); },
    querySelectorAll(sel) { return queryAll(node, sel); },
    _listeners: listeners,
  };
  return node;
}

class FakeFormData {
  constructor() { this._entries = []; }
  append(key, value, filename) {
    this._entries.push([String(key), value, filename]);
  }
  get(key) {
    const hit = this._entries.find((e) => e[0] === String(key));
    return hit ? hit[1] : null;
  }
  has(key) { return this._entries.some((e) => e[0] === String(key)); }
  entries() { return this._entries.slice(); }
}

function makeImageFile(overrides) {
  const o = overrides || {};
  return {
    name: o.name || "photo.png",
    size: o.size != null ? o.size : 64,
    type: o.type || "image/png",
    lastModified: o.lastModified || 1,
  };
}

function makeDocumentFile(overrides) {
  const o = overrides || {};
  const name = o.name || "quote.pdf";
  const isDocx = /\.docx$/i.test(name) || o.type === "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
  return {
    name: name,
    size: o.size != null ? o.size : 128,
    type:
      o.type ||
      (isDocx
        ? "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        : "application/pdf"),
    lastModified: o.lastModified || 1,
  };
}

function matchSel(node, sel) {
  if (!sel) return false;
  if (sel.startsWith("#")) {
    const id = sel.slice(1).split(/[\s>\.\[]/)[0];
    return String(node.id || node.getAttribute("id") || "") === id;
  }
  if (sel.startsWith(".")) {
    const classes = sel.slice(1).split(".").map((c) => c.split(/[\s>\[]/)[0]).filter(Boolean);
    const have = String(node.className || "").split(/\s+/);
    return classes.length > 0 && classes.every((c) => have.includes(c));
  }
  if (sel.includes("[")) {
    const base = sel.replace(/\[.*$/, "");
    if (base && !matchSel(node, base)) return false;
    if (/type=['"]search['"]/.test(sel)) return node.type === "search";
    if (/\[tabindex\]/.test(sel)) return node.getAttribute("tabindex") != null;
    return true;
  }
  if (sel.includes(".")) {
    const [tag, cls] = sel.split(".");
    const tagOk = !tag || node.tagName === tag.toUpperCase();
    const clsOk = String(node.className || "").split(/\s+/).includes(cls.split(/[\s>\[]/)[0]);
    return tagOk && clsOk;
  }
  return node.tagName === sel.toUpperCase();
}

function walk(node, out) {
  out.push(node);
  (node.children || []).forEach((c) => walk(c, out));
}
function queryAll(rootNode, sel) {
  const trimmed = String(sel || "").trim();
  if (trimmed.includes(",")) {
    const out = [];
    trimmed.split(",").forEach((part) => {
      queryAll(rootNode, part.trim()).forEach((n) => {
        if (out.indexOf(n) < 0) out.push(n);
      });
    });
    out.forEach = Array.prototype.forEach;
    return out;
  }
  const parts = trimmed.split(/\s+/);
  let set = [rootNode];
  for (const part of parts) {
    const next = [];
    for (const n of set) {
      const all = [];
      walk(n, all);
      for (const cand of all) {
        if (cand !== n && matchSel(cand, part)) next.push(cand);
      }
    }
    set = next;
  }
  set.forEach = Array.prototype.forEach;
  return set;
}
function queryOne(rootNode, sel) {
  const all = queryAll(rootNode, sel);
  return all[0] || null;
}

const root = createEl("div");
root.id = "omnichannel-app";
root.querySelector = (sel) => queryOne(root, sel);
root.querySelectorAll = (sel) => queryAll(root, sel);
const bodyEl = createEl("body");
bodyEl.querySelector = (sel) => queryOne(bodyEl, sel);
bodyEl.querySelectorAll = (sel) => queryAll(bodyEl, sel);

const gate = {
  list: [],
  messages: [],
  panel: [],
  send: [],
  sendImage: [],
  sendDocument: [],
  libraryList: [],
  sendImageFromFile: [],
  sendDocumentFromFile: [],
};
let nonceSeq = 0;
function defer() {
  let settled = false;
  let resolve, reject;
  const p = new Promise((res, rej) => { resolve = res; reject = rej; });
  p.resolve = (v) => {
    if (settled) return;
    settled = true;
    resolve(v);
  };
  p.reject = (e) => {
    if (settled) return;
    settled = true;
    reject(e);
  };
  p.isSettled = () => settled;
  return p;
}

// Mirrors Frappe v15 RealTimeClient: on() no-ops without socket; connect() clears lazy_connect.
function createMockSocket() {
  const handlers = {};
  return {
    connected: false,
    disconnected: true,
    handlers,
    connect() {
      // Establish the transport; tests fire "connect" explicitly for reconnect cases
      // so boot does not race a debounced soft list refresh.
      this.connected = true;
      this.disconnected = false;
    },
    on(event, fn) {
      (handlers[event] = handlers[event] || []).push(fn);
    },
    off(event, fn) {
      const list = handlers[event] || [];
      handlers[event] = list.filter((x) => x !== fn);
    },
    listenerCount(event) {
      return (handlers[event] || []).length;
    },
    emit(event, payload) {
      (handlers[event] || []).forEach((fn) => fn(payload));
    },
  };
}

function createFrappeRealtime(opts) {
  const options = opts || {};
  const rt = {
    lazy_connect: options.lazy_connect !== false,
    socket: options.withSocket === false ? null : createMockSocket(),
    connectCalls: 0,
    onCalls: [],
    connect() {
      this.connectCalls += 1;
      if (this.lazy_connect && this.socket) {
        this.socket.connect();
        this.lazy_connect = false;
      }
    },
    on(event, callback) {
      this.onCalls.push(event);
      // Exact Frappe behavior: silent no-op until socket exists.
      if (this.socket) {
        this.connect();
        this.socket.on(event, callback);
      }
    },
    attachSocket() {
      this.socket = createMockSocket();
      return this.socket;
    },
    replaceSocket() {
      this.socket = createMockSocket();
      this.lazy_connect = true;
      return this.socket;
    },
  };
  if (rt.socket && options.autoConnect) {
    rt.lazy_connect = false;
    rt.socket.connected = true;
    rt.socket.disconnected = false;
  }
  return rt;
}

const startWithoutSocket =
  scenario.indexOf("lazy_") === 0 ||
  scenario === "subscribe_waits_for_socket" ||
  scenario === "registration_error_keeps_retrying";
const realtime = createFrappeRealtime({
  lazy_connect: true,
  withSocket: !startWithoutSocket,
  autoConnect: false,
});

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  URL,
  URLSearchParams,
  Object,
  Array,
  String,
  Number,
  Boolean,
  JSON,
  Error,
  Promise,
  Math,
  Date,
  parseInt,
  isNaN,
  csrf_token: "t",
  omnichannelBoot: { lang: "en", user: "agent@example.com", csrf_token: "t" },
  frappe: { realtime: realtime },
  FormData: FakeFormData,
  URL: URL,
  crypto: {
    randomUUID() {
      nonceSeq += 1;
      return "nonce-" + nonceSeq;
    },
  },
  document: {
    activeElement: null,
    body: bodyEl,
    getElementById(id) {
      if (id === "omnichannel-app") return root;
      return queryOne(bodyEl, "#" + id) || queryOne(root, "#" + id) || null;
    },
    createElement: createEl,
    querySelector(sel) { return queryOne(bodyEl, sel) || queryOne(root, sel); },
    querySelectorAll(sel) {
      const a = queryAll(bodyEl, sel);
      const b = queryAll(root, sel);
      return a.concat(b);
    },
    addEventListener(type, fn) {
      (sandbox.document._listeners = sandbox.document._listeners || {});
      (sandbox.document._listeners[type] = sandbox.document._listeners[type] || []).push(fn);
    },
    removeEventListener(type, fn) {
      const list = (sandbox.document._listeners && sandbox.document._listeners[type]) || [];
      if (sandbox.document._listeners) {
        sandbox.document._listeners[type] = list.filter((x) => x !== fn);
      }
    },
  },
  fetch: async (url, opts) => {
    const path = String(url || "");
    const headers = (opts && opts.headers) || {};
    if (path.indexOf("send_image_message") !== -1) {
      const body = opts && opts.body;
      assert.ok(body && typeof body.get === "function", "FormData body required");
      assert.strictEqual(
        headers["Content-Type"],
        undefined,
        "must not set multipart Content-Type manually"
      );
      assert.ok(headers["X-Frappe-CSRF-Token"], "CSRF required");
      const entry = {
        conversation: body.get("conversation") || "",
        client_nonce: body.get("client_nonce") || "",
        image: body.get("image"),
        text: body.get("text"),
        headers: headers,
        credentials: opts.credentials,
        d: defer(),
      };
      gate.sendImage.push(entry);
      const payload = await entry.d;
      return { ok: true, json: async () => ({ message: payload }) };
    }
    if (path.indexOf("send_document_message") !== -1) {
      const body = opts && opts.body;
      assert.ok(body && typeof body.get === "function", "FormData body required");
      assert.strictEqual(
        headers["Content-Type"],
        undefined,
        "must not set multipart Content-Type manually"
      );
      assert.ok(headers["X-Frappe-CSRF-Token"], "CSRF required");
      const entry = {
        conversation: body.get("conversation") || "",
        client_nonce: body.get("client_nonce") || "",
        document: body.get("document"),
        text: body.get("text"),
        headers: headers,
        credentials: opts.credentials,
        d: defer(),
      };
      gate.sendDocument.push(entry);
      const payload = await entry.d;
      return { ok: true, json: async () => ({ message: payload }) };
    }
    const params = new URLSearchParams(opts.body);
    if (path.indexOf("list_selectable_outbound_files") !== -1) {
      const entry = {
        search: params.get("search") || "",
        limit: params.get("limit") || "",
        offset: params.get("offset") || "",
        d: defer(),
      };
      gate.libraryList.push(entry);
      const payload = await entry.d;
      return { ok: true, json: async () => ({ message: payload }) };
    }
    if (path.indexOf("send_image_from_file") !== -1) {
      const entry = {
        conversation: params.get("conversation") || "",
        file: params.get("file") || "",
        client_nonce: params.get("client_nonce") || "",
        d: defer(),
      };
      gate.sendImageFromFile.push(entry);
      const payload = await entry.d;
      return { ok: true, json: async () => ({ message: payload }) };
    }
    if (path.indexOf("send_document_from_file") !== -1) {
      const entry = {
        conversation: params.get("conversation") || "",
        file: params.get("file") || "",
        client_nonce: params.get("client_nonce") || "",
        d: defer(),
      };
      gate.sendDocumentFromFile.push(entry);
      const payload = await entry.d;
      return { ok: true, json: async () => ({ message: payload }) };
    }
    if (path.indexOf("list_conversations") !== -1) {
      const entry = { search: params.get("search") || "", d: defer() };
      gate.list.push(entry);
      const items = await entry.d;
      return { ok: true, json: async () => ({ message: { items } }) };
    }
    if (path.indexOf("list_messages") !== -1) {
      const entry = {
        conversation: params.get("conversation"),
        limit: Number(params.get("limit") || 0) || 100,
        offset: Number(params.get("offset") || 0) || 0,
        d: defer(),
      };
      gate.messages.push(entry);
      const payload = await entry.d;
      // Arrays keep legacy harness callers; page objects pass tip/total/has_more through.
      if (Array.isArray(payload)) {
        return {
          ok: true,
          json: async () => ({
            message: {
              items: payload,
              total: payload.length,
              has_more: false,
            },
          }),
        };
      }
      return { ok: true, json: async () => ({ message: payload }) };
    }
    if (path.indexOf("get_customer_panel") !== -1) {
      const entry = { conversation: params.get("conversation"), d: defer() };
      gate.panel.push(entry);
      const panel = await entry.d;
      return { ok: true, json: async () => ({ message: panel }) };
    }
    if (path.indexOf("send_message") !== -1) {
      const entry = {
        conversation: params.get("conversation"),
        text: params.get("text") || "",
        client_nonce: params.get("client_nonce") || "",
        d: defer(),
      };
      gate.send.push(entry);
      const payload = await entry.d;
      return { ok: true, json: async () => ({ message: payload }) };
    }
    return { ok: true, json: async () => ({ message: { ok: true } }) };
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
// Always stub object URLs — Node's createObjectURL rejects plain file mocks.
(function () {
  let blobSeq = 0;
  sandbox.URL.createObjectURL = function () {
    blobSeq += 1;
    return "blob:mock-" + blobSeq;
  };
  sandbox.URL.revokeObjectURL = function () {};
})();

vm.createContext(sandbox);
// Load published source, then inject test-only mutators in-memory only (never shipped).
let publishedSrc = fs.readFileSync(jsPath, "utf8");
assert.ok(
  publishedSrc.indexOf("bumpMessagesRefreshGen") === -1,
  "production bundle must not expose bumpMessagesRefreshGen"
);
assert.ok(
  publishedSrc.indexOf("setSearch:") === -1 && publishedSrc.indexOf("setFilter:") === -1,
  "production bundle must not expose setSearch/setFilter mutators"
);
const harnessOnlyMutators =
  "bumpMessagesRefreshGen: function () { messagesRefreshGen += 1; return messagesRefreshGen; },\n" +
  "    setSearch: function (value) { state.search = value || \"\"; },\n" +
  "    setFilter: function (value) { state.filter = value || \"all\"; },\n" +
  "    setDraft: function (value) { onDraftInput(value == null ? \"\" : String(value)); },\n" +
  "    ";
const instrumentedSrc = publishedSrc.replace(
  "window.__omnichannelRealtime = {",
  "window.__omnichannelRealtime = {\n    " + harnessOnlyMutators
);
assert.notStrictEqual(instrumentedSrc, publishedSrc, "failed to inject harness-only mutators");
vm.runInContext(instrumentedSrc, sandbox, { filename: "omnichannel.js" });
const api = sandbox.__omnichannelRealtime;
assert.ok(api, "realtime test surface missing");
assert.strictEqual(typeof api.bumpMessagesRefreshGen, "function");
assert.strictEqual(typeof api.setSearch, "function");
assert.strictEqual(typeof api.setDraft, "function");
assert.strictEqual(typeof api.sendMessage, "function");
assert.strictEqual(typeof api.sendImageMessage, "function");
assert.strictEqual(typeof api.selectComposerImage, "function");
assert.strictEqual(typeof api.selectComposerAttachment, "function");

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }
async function waitUntil(fn, label, tries = 100) {
  for (let i = 0; i < tries; i++) {
    if (fn()) return;
    await sleep(10);
  }
  throw new Error("timeout: " + label + " list=" + gate.list.length + " messages=" + gate.messages.length);
}

async function openReadyConversation(row, messages) {
  const msgBefore = gate.messages.length;
  const panelBefore = gate.panel.length;
  const openP = api.openConversation(row);
  await waitUntil(() => gate.messages.length > msgBefore, "open messages");
  gate.messages[gate.messages.length - 1].d.resolve(messages || []);
  await waitUntil(() => gate.panel.length > panelBefore, "open panel");
  gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
  await openP;
}

async function settlePostSendRefresh() {
  // Success path awaits softRefreshMessages (list_messages) + loadList — no panel.
  for (let i = 0; i < 200; i++) {
    for (const entry of gate.messages) {
      if (!entry.d.isSettled()) {
        entry.d.resolve([
          {
            name: "m-out",
            direction: "Outbound",
            message_type: "Text",
            text_content: "hi",
            sent_at: "1",
          },
        ]);
      }
    }
    for (const entry of gate.panel) {
      if (!entry.d.isSettled()) entry.d.resolve({ lead: null, notes: [] });
    }
    for (const entry of gate.list) {
      if (!entry.d.isSettled()) entry.d.resolve(bootItems);
    }
    if (api.getState().sending === false) return;
    await sleep(10);
  }
  throw new Error("timeout settling post-send refresh");
}

function loadingEmptyVisible() {
  const empty = root.querySelector(".oc-empty");
  return !!(empty && /loading/i.test(empty.textContent || ""));
}

function bubbleTexts() {
  return Array.from(root.querySelectorAll(".oc-bubble")).map((n) => {
    const body = n.querySelector(".oc-bubble-text");
    return body ? body.textContent : n.textContent;
  });
}

const bootItems = [
  { name: "CONV-A", participant_name: "A", provider: "Facebook", status: "Open", unread_count: 0 },
];

async function settleOpenListCalls(items) {
  for (const entry of gate.list) {
    if (!entry.d.isSettled()) entry.d.resolve(items || bootItems);
  }
}

(async () => {
  await waitUntil(() => gate.list.length >= 1, "boot list");
  gate.list[0].d.resolve(bootItems);

  if (scenario === "subscribe_waits_for_socket" || scenario === "lazy_connect_registers_listener") {
    assert.strictEqual(api.isSubscribed(), false, "must not claim subscribed before socket exists");
    assert.ok(!realtime.socket, "socket should be absent at boot for lazy scenario");
    const sock = realtime.attachSocket();
    await waitUntil(() => api.isSubscribed() === true, "retry subscribe after socket");
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(realtime.lazy_connect, false, "Frappe connect() must clear lazy_connect");
    assert.ok(realtime.connectCalls >= 1);
    assert.strictEqual(api.isConnectHandlerBound(), true);
    // Duplicate subscribe must not add another conversation listener.
    assert.strictEqual(api.subscribeRealtimeOnce(), false);
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(sock.listenerCount("connect"), 1);
    console.log("OK " + scenario);
    return;
  }

  if (scenario === "lazy_reconnect_no_duplicate_listeners") {
    assert.strictEqual(api.isSubscribed(), false);
    const sock = realtime.attachSocket();
    await waitUntil(() => api.isSubscribed() === true, "subscribed");
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(sock.listenerCount("connect"), 1);
    // Simulate transport reconnect callbacks on the same socket (Frappe keeps the socket).
    sock.emit("connect");
    sock.emit("connect");
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(sock.listenerCount("connect"), 1);
    assert.strictEqual(api.subscribeRealtimeOnce(), false);
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 1);
    // Reconnect soft refresh is debounced — settle without hanging the process.
    await sleep((api.debounceMs || 400) + 80);
    await settleOpenListCalls(bootItems);
    console.log("OK lazy_reconnect_no_duplicate_listeners");
    return;
  }

  if (scenario === "socket_replacement_rebinds_listeners") {
    const sock1 = realtime.socket || realtime.attachSocket();
    if (!api.isSubscribed()) {
      assert.strictEqual(api.subscribeRealtimeOnce(), true);
    }
    await waitUntil(() => api.isSubscribed() === true, "subscribed on sock1");
    assert.strictEqual(sock1.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(sock1.listenerCount("connect"), 1);
    assert.strictEqual(api.getBoundEventSocket(), sock1);
    assert.strictEqual(api.getBoundConnectSocket(), sock1);

    const sock2 = realtime.replaceSocket();
    assert.notStrictEqual(sock1, sock2);
    // Same-socket guard must not block rebind after Frappe replaces the socket object.
    assert.strictEqual(api.subscribeRealtimeOnce(), true);
    assert.strictEqual(sock2.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(sock2.listenerCount("connect"), 1);
    assert.strictEqual(api.getBoundEventSocket(), sock2);
    assert.strictEqual(api.getBoundConnectSocket(), sock2);
    // Old socket should not keep handlers after rebind cleanup.
    assert.strictEqual(sock1.listenerCount("connect"), 0);
    assert.strictEqual(sock1.listenerCount("omnichannel_conversation_updated"), 0);
    // Second call on the new socket must not duplicate.
    assert.strictEqual(api.subscribeRealtimeOnce(), false);
    assert.strictEqual(sock2.listenerCount("omnichannel_conversation_updated"), 1);
    assert.strictEqual(sock2.listenerCount("connect"), 1);
    console.log("OK socket_replacement_rebinds_listeners");
    return;
  }

  if (scenario === "registration_error_keeps_retrying") {
    assert.strictEqual(api.isSubscribed(), false);
    let blows = 1;
    const originalOn = realtime.on.bind(realtime);
    realtime.on = function (event, cb) {
      if (blows > 0) {
        blows -= 1;
        throw new Error("simulated registration failure");
      }
      return originalOn(event, cb);
    };
    const sock = realtime.attachSocket();
    assert.strictEqual(api.subscribeRealtimeOnce(), false);
    assert.strictEqual(api.isSubscribed(), false);
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 0);
    await waitUntil(() => api.isSubscribed() === true, "retry after registration error");
    assert.strictEqual(sock.listenerCount("omnichannel_conversation_updated"), 1);
    console.log("OK registration_error_keeps_retrying");
    return;
  }

  if (scenario === "soft_list_newest_wins") {
    const base = gate.list.length;
    const p1 = api.softLoadList();
    await waitUntil(() => gate.list.length >= base + 1, "soft1");
    api.setSearch("alpha");
    const p2 = api.softLoadList();
    assert.strictEqual(gate.list[base].search, "");
    api.setSearch("beta");
    const p3 = api.softLoadList();
    gate.list[base].d.resolve([
      { name: "STALE", participant_name: "stale", provider: "Facebook", status: "Open", unread_count: 0 },
    ]);
    await waitUntil(() => gate.list.length >= base + 2, "soft rerun");
    assert.strictEqual(gate.list[gate.list.length - 1].search, "beta");
    gate.list[gate.list.length - 1].d.resolve([
      { name: "CONV-BETA", participant_name: "beta", provider: "Facebook", status: "Open", unread_count: 0 },
    ]);
    await Promise.all([p1, p2, p3]);
    assert.strictEqual(api.getState().conversationCount, 1);
    console.log("OK soft_list_newest_wins calls=" + gate.list.length);
    return;
  }

  if (scenario === "queue_during_open") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 1,
    };
    const openP = api.openConversation(row);
    await waitUntil(() => gate.messages.length >= 1, "open messages");
    await api.softRefreshMessages("CONV-A");
    assert.strictEqual(api.getPendingSoftMessageRefresh(), "CONV-A");
    assert.strictEqual(gate.messages.length, 1, "soft refresh must not call while loading");
    gate.messages[0].d.resolve([
      {
        name: "m-open",
        direction: "Inbound",
        message_type: "Text",
        text_content: "hi",
        sent_at: "2020-01-01",
      },
    ]);
    await waitUntil(() => gate.panel.length >= 1, "panel");
    gate.panel[0].d.resolve({ lead: null, contact: null, notes: [] });
    await waitUntil(() => gate.messages.length >= 2, "drained soft messages");
    gate.messages[1].d.resolve([
      {
        name: "m-open",
        direction: "Inbound",
        message_type: "Text",
        text_content: "hi",
        sent_at: "2020-01-01",
      },
      {
        name: "m-rt",
        direction: "Inbound",
        message_type: "Text",
        text_content: "new",
        sent_at: "2020-01-02",
      },
    ]);
    await openP;
    assert.strictEqual(api.getPendingSoftMessageRefresh(), null);
    assert.strictEqual(api.getState().messageCount, 2);
    assert.strictEqual(api.getState().loadingChat, false);
    console.log("OK queue_during_open");
    return;
  }

  if (scenario === "stale_open_finalization") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const first = api.openConversation(row);
    await waitUntil(() => gate.messages.length >= 1, "first open");
    const second = api.openConversation(Object.assign({}, row, { participant_name: "A2" }));
    await waitUntil(() => gate.messages.length >= 2, "second open");
    gate.messages[0].d.resolve([
      {
        name: "stale",
        direction: "Inbound",
        message_type: "Text",
        text_content: "stale",
        sent_at: "1",
      },
    ]);
    await sleep(30);
    assert.strictEqual(api.getState().loadingChat, true);
    gate.messages[1].d.resolve([
      {
        name: "fresh",
        direction: "Inbound",
        message_type: "Text",
        text_content: "fresh",
        sent_at: "2",
      },
    ]);
    await waitUntil(() => gate.panel.length >= 1, "panel for second");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await second;
    await first;
    assert.strictEqual(api.getState().loadingChat, false);
    assert.strictEqual(api.getState().messageCount, 1);
    assert.strictEqual(api.getState().selected, "CONV-A");
    console.log("OK stale_open_finalization");
    return;
  }

  if (scenario === "preserve_search_note_and_media") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const openP = api.openConversation(row);
    await waitUntil(() => gate.messages.length >= 1, "open");
    gate.messages[0].d.resolve([
      {
        name: "vid1",
        direction: "Inbound",
        message_type: "Video",
        attachment_url: "https://cdn.example/v.mp4",
        text_content: "",
        sent_at: "1",
      },
    ]);
    await waitUntil(() => gate.panel.length >= 1, "panel");
    gate.panel[0].d.resolve({ lead: null, notes: [] });
    await openP;
    const video = root.querySelector("video");
    assert.ok(video, "video mounted");
    video._mark = "keep-me";
    const note = root.querySelector(".oc-customer textarea");
    assert.ok(note, "note textarea");
    note.value = "internal";
    note.selectionStart = 2;
    note.selectionEnd = 2;
    note.focus();
    const listBase = gate.list.length;
    const softP = api.softLoadList();
    await waitUntil(() => gate.list.length >= listBase + 1, "soft list");
    gate.list[gate.list.length - 1].d.resolve([
      { name: "CONV-A", participant_name: "A", provider: "Facebook", status: "Open", unread_count: 0 },
      { name: "CONV-B", participant_name: "B", provider: "Facebook", status: "Open", unread_count: 0 },
    ]);
    await softP;
    const video2 = root.querySelector("video");
    assert.ok(video2);
    assert.strictEqual(video2._mark, "keep-me", "list-only refresh must reuse media element");
    const note2 = root.querySelector(".oc-customer textarea");
    assert.strictEqual(note2, note, "note textarea node reused");
    api.setSearch("kept");
    const search = root.querySelector(".oc-list-toolbar input");
    search.focus();
    search.selectionStart = 2;
    search.selectionEnd = 2;
    const listBase2 = gate.list.length;
    const softP2 = api.softLoadList();
    await waitUntil(() => gate.list.length >= listBase2 + 1, "soft list 2");
    gate.list[gate.list.length - 1].d.resolve([
      { name: "CONV-A", participant_name: "A", provider: "Facebook", status: "Open", unread_count: 0 },
    ]);
    await softP2;
    const search3 = root.querySelector(".oc-list-toolbar input");
    assert.strictEqual(search3.value, "kept");
    console.log("OK preserve_search_note_and_media");
    return;
  }

  if (scenario === "scroll_open_and_soft_refresh") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const openP = api.openConversation(row);
    await waitUntil(() => gate.messages.length >= 1, "open messages");
    gate.messages[0].d.resolve([
      { name: "m1", direction: "Inbound", message_type: "Text", text_content: "one", sent_at: "1" },
      { name: "m2", direction: "Inbound", message_type: "Text", text_content: "two", sent_at: "2" },
    ]);
    await waitUntil(() => gate.panel.length >= 1, "panel");
    gate.panel[0].d.resolve({ lead: null, notes: [] });
    await openP;
    assert.ok(root.querySelector(".oc-list-items"), "conversation list scroll container");
    assert.ok(root.querySelector(".oc-chat-header"), "chat header present");
    assert.ok(root.querySelector(".oc-composer"), "composer present");
    let msgs = root.querySelector(".oc-messages");
    assert.ok(msgs, "messages pane");
    assert.strictEqual(
      msgs.scrollTop,
      msgs.scrollHeight,
      "open conversation scrolls to latest"
    );

    // Reading older messages: soft refresh must preserve scrollTop.
    msgs.scrollHeight = 800;
    msgs.clientHeight = 200;
    msgs.scrollTop = 40;
    const softAway = api.softRefreshMessages("CONV-A");
    await waitUntil(() => gate.messages.length >= 2, "soft away from bottom");
    gate.messages[gate.messages.length - 1].d.resolve([
      { name: "m1", direction: "Inbound", message_type: "Text", text_content: "one", sent_at: "1" },
      { name: "m2", direction: "Inbound", message_type: "Text", text_content: "two", sent_at: "2" },
      { name: "m3", direction: "Inbound", message_type: "Text", text_content: "three", sent_at: "3" },
    ]);
    await softAway;
    msgs = root.querySelector(".oc-messages");
    assert.strictEqual(msgs.scrollTop, 40, "soft refresh preserves reading position");

    // Near bottom: soft refresh should follow the tip.
    msgs.scrollHeight = 800;
    msgs.clientHeight = 200;
    msgs.scrollTop = 740;
    const softNear = api.softRefreshMessages("CONV-A");
    await waitUntil(() => gate.messages.length >= 3, "soft near bottom");
    gate.messages[gate.messages.length - 1].d.resolve([
      { name: "m1", direction: "Inbound", message_type: "Text", text_content: "one", sent_at: "1" },
      { name: "m2", direction: "Inbound", message_type: "Text", text_content: "two", sent_at: "2" },
      { name: "m3", direction: "Inbound", message_type: "Text", text_content: "three", sent_at: "3" },
      { name: "m4", direction: "Inbound", message_type: "Text", text_content: "four", sent_at: "4" },
    ]);
    await softNear;
    msgs = root.querySelector(".oc-messages");
    assert.strictEqual(
      msgs.scrollTop,
      msgs.scrollHeight,
      "near-bottom soft refresh follows latest"
    );

    // Switching conversations must jump to latest even if prior thread was scrolled up.
    msgs.scrollHeight = 800;
    msgs.clientHeight = 200;
    msgs.scrollTop = 50;
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length >= 4, "open B messages");
    gate.messages[gate.messages.length - 1].d.resolve([
      { name: "b1", direction: "Inbound", message_type: "Text", text_content: "b", sent_at: "1" },
    ]);
    await waitUntil(() => gate.panel.length >= 2, "panel B");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    msgs = root.querySelector(".oc-messages");
    assert.strictEqual(
      msgs.scrollTop,
      msgs.scrollHeight,
      "opening another conversation scrolls to latest"
    );
    console.log("OK scroll_open_and_soft_refresh");
    return;
  }

  if (scenario === "open_gen_invalidate_clears_loading") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const openP = api.openConversation(row);
    await waitUntil(() => gate.messages.length >= 1, "open messages pending");
    assert.strictEqual(api.getState().loadingChat, true);
    // Invalidate messagesRefreshGen without starting a newer openConversationSeq.
    // Previously this early-returned from the list_messages try/catch and skipped
    // the panel try/finally, leaving loadingChat stuck true.
    api.bumpMessagesRefreshGen();
    await api.softRefreshMessages("CONV-A");
    assert.strictEqual(api.getPendingSoftMessageRefresh(), "CONV-A");
    gate.messages[0].d.resolve([
      {
        name: "stale-should-not-apply",
        direction: "Inbound",
        message_type: "Text",
        text_content: "stale",
        sent_at: "1",
      },
    ]);
    // Finalize clears loading before drain's soft refresh completes — poll, do not
    // deadlock on await openP (open's finally awaits the drained list_messages).
    await waitUntil(() => api.getState().loadingChat === false, "loading cleared by outer finally");
    assert.strictEqual(api.getState().selected, "CONV-A");
    assert.strictEqual(api.getState().messageCount, 0, "stale list_messages must not apply");
    await waitUntil(() => gate.messages.length >= 2, "drained soft after finalize");
    gate.messages[1].d.resolve([
      {
        name: "m-after",
        direction: "Inbound",
        message_type: "Text",
        text_content: "after",
        sent_at: "2",
      },
    ]);
    await openP;
    assert.strictEqual(api.getState().loadingChat, false, "must not remain stuck loading");
    assert.strictEqual(api.getState().messageCount, 1);
    assert.strictEqual(api.getPendingSoftMessageRefresh(), null);
    console.log("OK open_gen_invalidate_clears_loading");
    return;
  }

  if (scenario === "send_double_click_one_request") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("hello world");
    const p1 = api.sendMessage();
    const p2 = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send pending");
    assert.strictEqual(gate.send.length, 1, "in-flight guard allows one API send");
    assert.strictEqual(api.getState().sending, true);
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await p1;
    await p2;
    await settle;
    assert.strictEqual(gate.send.length, 1);
    assert.strictEqual(api.getState().draft, "");
    assert.strictEqual(api.getState().sending, false);
    console.log("OK send_double_click_one_request");
    return;
  }

  if (scenario === "send_success_clears_draft") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("ship it");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send");
    assert.ok(gate.send[0].client_nonce);
    assert.strictEqual(gate.send[0].text, "ship it");
    assert.strictEqual(api.getSendAttemptNonce(), gate.send[0].client_nonce);
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await p;
    await settle;
    assert.strictEqual(api.getState().draft, "");
    assert.strictEqual(api.getSendAttemptNonce(), null);
    console.log("OK send_success_clears_draft");
    return;
  }

  if (scenario === "send_failure_keeps_draft_and_nonce") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("keep me");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send fail");
    const nonce1 = gate.send[0].client_nonce;
    assert.ok(nonce1);
    assert.strictEqual(api.getSendAttemptNonce(), nonce1);
    gate.send[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle after fail");
    assert.strictEqual(api.getState().draft, "keep me");
    assert.strictEqual(api.getSendAttemptNonce(), nonce1, "retry reuses nonce");
    assert.ok(api.getState().error);

    // Same draft retry must reuse the nonce (backend dedupe).
    const p2 = api.sendMessage();
    await waitUntil(() => gate.send.length >= 2, "retry send");
    assert.strictEqual(gate.send[1].client_nonce, nonce1);
    gate.send[1].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: true,
    });
    await p2;
    await waitUntil(() => api.getState().sending === false, "idle after retry");

    // Editing the draft starts a new attempt.
    api.setDraft("keep me edited");
    assert.strictEqual(api.getSendAttemptNonce(), null, "edit clears prior nonce");
    const p3 = api.sendMessage();
    await waitUntil(() => gate.send.length >= 3, "edited send");
    assert.notStrictEqual(gate.send[2].client_nonce, nonce1);
    gate.send[2].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p3;
    await waitUntil(() => api.getState().sending === false, "idle after edit");
    console.log("OK send_failure_keeps_draft_and_nonce");
    return;
  }

  if (scenario === "send_queued_dedupe_keeps_draft") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("still typing");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "queued send");
    gate.send[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Queued",
      error: "Delivery has not been confirmed",
      deduplicated: true,
      message: "MSG-Q",
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle queued");
    assert.strictEqual(api.getState().draft, "still typing", "Queued must not clear draft");
    assert.strictEqual(gate.send.length, 1, "no automatic resend for Queued");
    console.log("OK send_queued_dedupe_keeps_draft");
    return;
  }

  if (scenario === "send_uncertain_keeps_draft_no_autoresend") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("maybe");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "uncertain send");
    gate.send[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "Connector request timed out",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle uncertain");
    assert.strictEqual(api.getState().draft, "maybe");
    assert.strictEqual(gate.send.length, 1, "no automatic resend after timeout");
    assert.ok(String(api.getState().error || "").length > 0);
    console.log("OK send_uncertain_keeps_draft_no_autoresend");
    return;
  }

  if (scenario === "send_switch_conversation_ignores_stale") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(rowA, []);
    api.setDraft("for A");
    const pSend = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send A");
    // Switch conversation while send is in flight.
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length >= 2, "open B messages");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length >= 2, "open B panel");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    api.setDraft("for B newer");
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-A",
      deduplicated: false,
    });
    await pSend;
    await waitUntil(() => api.getState().sending === false, "send finished");
    assert.strictEqual(api.getState().selected, "CONV-B");
    assert.strictEqual(api.getState().draft, "for B newer", "stale success must not clear newer draft");
    console.log("OK send_switch_conversation_ignores_stale");
    return;
  }

  if (scenario === "image_select_preview_and_reject") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.selectComposerImage(makeImageFile({ name: "ok.png", type: "image/png", size: 128 })));
    const draft = api.getImageDraft();
    assert.ok(draft && draft.hasFile);
    assert.strictEqual(draft.filename, "ok.png");
    assert.ok(draft.previewUrl);
    assert.ok(api.getImageAttemptNonce());
    assert.ok(root.querySelector(".oc-composer-preview"), "preview rendered");
    assert.ok(root.querySelector(".oc-composer-attach"), "attach control");
    assert.strictEqual(api.selectComposerImage(makeImageFile({ name: "x.webp", type: "image/webp", size: 10 })), false);
    assert.ok(String(api.getState().error || "").length > 0, "reject bad mime");
    assert.strictEqual(api.selectComposerImage(makeImageFile({ name: "big.png", type: "image/png", size: 8 * 1024 * 1024 + 1 })), false);
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("8") >= 0);
    console.log("OK image_select_preview_and_reject");
    return;
  }

  if (scenario === "image_send_multipart_csrf_and_dedupe") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    // Image-only: empty draft so combined path is not taken.
    api.setDraft("");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "shot.jpg", type: "image/jpeg", size: 200 })));
    const nonce1 = api.getImageAttemptNonce();
    const p1 = api.sendComposer();
    const p2 = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "image send");
    assert.strictEqual(gate.sendImage.length, 1, "duplicate click blocked");
    assert.strictEqual(gate.send.length, 0, "text send unused");
    assert.strictEqual(gate.sendImage[0].client_nonce, nonce1);
    assert.strictEqual(gate.sendImage[0].conversation, "CONV-A");
    assert.ok(gate.sendImage[0].image);
    assert.strictEqual(gate.sendImage[0].text, null, "no caption field");
    assert.strictEqual(gate.sendImage[0].credentials, "same-origin");
    assert.ok(gate.sendImage[0].headers["X-Frappe-CSRF-Token"]);
    const settle = settlePostSendRefresh();
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await p1;
    await p2;
    await settle;
    assert.strictEqual(api.getState().hasImageDraft, false, "cleared on success");
    assert.strictEqual(api.getState().draft, "", "image-only leaves empty draft");
    assert.strictEqual(api.getImageAttemptNonce(), null);
    console.log("OK image_send_multipart_csrf_and_dedupe");
    return;
  }

  if (scenario === "image_failed_keeps_selection") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.selectComposerImage(makeImageFile({ name: "fail.png", type: "image/png", size: 40 })));
    const nonce1 = api.getImageAttemptNonce();
    const p = api.sendImageMessage();
    await waitUntil(() => gate.sendImage.length >= 1, "fail send");
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle fail");
    assert.strictEqual(api.getState().hasImageDraft, true);
    assert.strictEqual(api.getImageAttemptNonce(), nonce1);
    assert.ok(api.getState().error);
    const p2 = api.sendImageMessage();
    await waitUntil(() => gate.sendImage.length >= 2, "retry");
    assert.strictEqual(gate.sendImage[1].client_nonce, nonce1);
    gate.sendImage[1].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: true,
    });
    await p2;
    await waitUntil(() => api.getState().sending === false, "idle retry");
    console.log("OK image_failed_keeps_selection");
    return;
  }

  if (scenario === "image_uncertain_blocks_resend") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.selectComposerImage(makeImageFile({ name: "maybe.png", type: "image/png", size: 40 })));
    const p = api.sendImageMessage();
    await waitUntil(() => gate.sendImage.length >= 1, "uncertain send");
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle uncertain");
    assert.strictEqual(api.getState().hasImageDraft, true);
    assert.ok(api.getImageDraft().blockResend);
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("unconfirmed") >= 0);
    await api.sendImageMessage();
    assert.strictEqual(gate.sendImage.length, 1, "no one-click resend after Unknown");
    console.log("OK image_uncertain_blocks_resend");
    return;
  }

  if (scenario === "image_switch_conversation_ignores_stale") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    // Seed B's image draft first (per-conversation map), then send from A.
    await openReadyConversation(rowB, []);
    api.setDraft("text B");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "b.png", type: "image/png", size: 30 })));
    await openReadyConversation(rowA, []);
    api.setDraft("text A");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "a.png", type: "image/png", size: 20 })));
    const pSend = api.sendImageMessage();
    await waitUntil(() => gate.sendImage.length >= 1, "image A");
    const msgBefore = gate.messages.length;
    const panelBefore = gate.panel.length;
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length > msgBefore, "reopen B messages");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBefore, "reopen B panel");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    api.setDraft("text B newer");
    assert.strictEqual(api.getImageDraft().filename, "b.png", "B preview restored from map");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-A",
      deduplicated: false,
    });
    await pSend;
    await waitUntil(() => api.getState().sending === false, "send finished");
    assert.strictEqual(api.getState().selected, "CONV-B");
    assert.strictEqual(api.getState().draft, "text B newer", "stale image success must not clear B draft");
    assert.strictEqual(api.getState().hasImageDraft, true, "B image kept");
    assert.strictEqual(api.getImageDraft().filename, "b.png");
    console.log("OK image_switch_conversation_ignores_stale");
    return;
  }

  if (scenario === "image_instagram_no_attach") {
    const row = {
      name: "CONV-IG",
      participant_name: "IG",
      provider: "Instagram",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.strictEqual(api.selectComposerImage(makeImageFile({})), false);
    assert.ok(!root.querySelector(".oc-composer-attach"));
    assert.strictEqual(api.openUploadModal(null), false);
    assert.strictEqual(api.isUploadModalOpen(), false);
    console.log("OK image_instagram_no_attach");
    return;
  }

  if (scenario === "combined_image_then_text_success") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("hello with photo");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "c.png", type: "image/png", size: 20 })));
    const imgNonce = api.getImageAttemptNonce();
    assert.ok(imgNonce);
    const p1 = api.sendComposer();
    const p2 = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "combined image");
    assert.strictEqual(gate.sendImage.length, 1);
    assert.strictEqual(gate.send.length, 0, "no text before image Sent");
    assert.strictEqual(gate.sendImage[0].text, null, "no caption on multipart");
    assert.strictEqual(gate.sendImage[0].client_nonce, imgNonce);
    assert.strictEqual(api.getState().sending, true);
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    assert.notStrictEqual(imgNonce, textNonce);
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "text after image");
    assert.strictEqual(api.getState().sending, true, "sending held across text");
    assert.strictEqual(gate.send[0].text, "hello with photo");
    assert.strictEqual(gate.send[0].client_nonce, textNonce);
    assert.strictEqual(gate.send[0].conversation, "CONV-A");
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-TXT",
      deduplicated: false,
    });
    await p1;
    await p2;
    await settle;
    assert.strictEqual(gate.sendImage.length, 1);
    assert.strictEqual(gate.send.length, 1);
    assert.strictEqual(api.getState().hasImageDraft, false);
    assert.strictEqual(api.getState().draft, "");
    assert.strictEqual(api.getSendAttemptNonce(), null);
    console.log("OK combined_image_then_text_success");
    return;
  }

  if (scenario === "combined_image_failed_skips_text") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("keep me");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "f.png", type: "image/png", size: 12 })));
    const imgNonce = api.getImageAttemptNonce();
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "fail image");
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle fail");
    assert.strictEqual(gate.send.length, 0, "text not sent after image Failed");
    assert.strictEqual(api.getState().hasImageDraft, true);
    assert.strictEqual(api.getImageAttemptNonce(), imgNonce);
    assert.strictEqual(api.getState().draft, "keep me");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    console.log("OK combined_image_failed_skips_text");
    return;
  }

  if (scenario === "combined_image_unknown_skips_text") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("maybe later");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "u.png", type: "image/png", size: 12 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "unknown image");
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle unknown");
    assert.strictEqual(gate.send.length, 0);
    assert.ok(api.getImageDraft().blockResend);
    assert.strictEqual(api.getState().draft, "maybe later");
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("unconfirmed") >= 0);
    console.log("OK combined_image_unknown_skips_text");
    return;
  }

  if (scenario === "combined_image_sent_text_failed_keeps_text") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("after image");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "ok.png", type: "image/png", size: 12 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "img");
    const textNonce = api.getSendAttemptNonce();
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "txt");
    assert.strictEqual(gate.send[0].client_nonce, textNonce);
    gate.send[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "text failed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(api.getState().hasImageDraft, false, "image cleared");
    assert.strictEqual(api.getState().draft, "after image");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    assert.ok(api.getState().error);
    console.log("OK combined_image_sent_text_failed_keeps_text");
    return;
  }

  if (scenario === "combined_image_sent_text_unknown_keeps_text") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("uncertain text");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "ok.png", type: "image/png", size: 12 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "img");
    const textNonce = api.getSendAttemptNonce();
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "txt");
    gate.send[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(api.getState().hasImageDraft, false);
    assert.strictEqual(api.getState().draft, "uncertain text");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    assert.strictEqual(gate.send.length, 1, "no auto-retry");
    console.log("OK combined_image_sent_text_unknown_keeps_text");
    return;
  }

  if (scenario === "document_select_preview_and_reject") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(
      api.selectComposerAttachment(
        makeDocumentFile({ name: "quote.pdf", type: "application/pdf", size: 2048 })
      )
    );
    const draft = api.getImageDraft();
    assert.ok(draft && draft.hasFile);
    assert.strictEqual(draft.kind, "document");
    assert.strictEqual(draft.filename, "quote.pdf");
    assert.strictEqual(draft.typeLabel, "PDF");
    assert.ok(!draft.previewUrl, "documents use badge preview, not object URL");
    const preview = root.querySelector(".oc-composer-preview");
    assert.ok(preview);
    assert.ok(
      String(preview.className || "").split(/\s+/).includes("is-document"),
      "document preview marker"
    );
    assert.ok(root.querySelector(".oc-composer-doc-badge"));
    assert.ok(root.querySelector(".oc-composer-filesize"));
    assert.ok(
      api.selectComposerAttachment(
        makeDocumentFile({
          name: "spec.docx",
          type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          size: 4096,
        })
      )
    );
    const drafts = api.getAttachmentDrafts();
    assert.strictEqual(drafts.length, 2, "pdf and docx both queued");
    assert.strictEqual(drafts[1].typeLabel, "DOCX");
    assert.strictEqual(
      api.selectComposerAttachment(makeDocumentFile({ name: "x.txt", type: "text/plain", size: 10 })),
      false
    );
    assert.ok(String(api.getState().error || "").length > 0);
    assert.strictEqual(
      api.selectComposerAttachment(
        makeDocumentFile({ name: "big.pdf", type: "application/pdf", size: 8 * 1024 * 1024 + 1 })
      ),
      false
    );
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("8") >= 0);
    console.log("OK document_select_preview_and_reject");
    return;
  }

  if (scenario === "document_send_multipart_csrf_and_dedupe") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("");
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "a.pdf", size: 200 })));
    const nonce1 = api.getImageAttemptNonce();
    const p1 = api.sendComposer();
    const p2 = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "document send");
    assert.strictEqual(gate.sendDocument.length, 1, "duplicate click blocked");
    assert.strictEqual(gate.sendImage.length, 0, "image API unused");
    assert.strictEqual(gate.send.length, 0, "text send unused");
    assert.strictEqual(gate.sendDocument[0].client_nonce, nonce1);
    assert.strictEqual(gate.sendDocument[0].conversation, "CONV-A");
    assert.ok(gate.sendDocument[0].document);
    assert.strictEqual(gate.sendDocument[0].text, null, "no caption field");
    assert.strictEqual(gate.sendDocument[0].credentials, "same-origin");
    assert.ok(gate.sendDocument[0].headers["X-Frappe-CSRF-Token"]);
    const settle = settlePostSendRefresh();
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-DOC",
      deduplicated: false,
    });
    await p1;
    await p2;
    await settle;
    assert.strictEqual(api.getState().hasImageDraft, false, "cleared on success");
    assert.strictEqual(api.getImageAttemptNonce(), null);
    console.log("OK document_send_multipart_csrf_and_dedupe");
    return;
  }

  if (scenario === "document_failed_keeps_selection") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "fail.pdf", size: 40 })));
    const nonce1 = api.getImageAttemptNonce();
    const p = api.sendImageMessage();
    await waitUntil(() => gate.sendDocument.length >= 1, "fail doc");
    gate.sendDocument[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle fail");
    assert.strictEqual(api.getState().hasImageDraft, true);
    assert.strictEqual(api.getImageAttemptNonce(), nonce1);
    assert.strictEqual(api.getImageDraft().kind, "document");
    assert.ok(api.getState().error);
    const p2 = api.sendImageMessage();
    await waitUntil(() => gate.sendDocument.length >= 2, "retry");
    assert.strictEqual(gate.sendDocument[1].client_nonce, nonce1);
    gate.sendDocument[1].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: true,
    });
    await p2;
    await waitUntil(() => api.getState().sending === false, "idle retry");
    console.log("OK document_failed_keeps_selection");
    return;
  }

  if (scenario === "document_uncertain_blocks_resend") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "maybe.pdf", size: 40 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "uncertain doc");
    gate.sendDocument[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle uncertain");
    assert.strictEqual(api.getState().hasImageDraft, true);
    assert.ok(api.getImageDraft().blockResend);
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("unconfirmed") >= 0);
    await api.sendComposer();
    assert.strictEqual(gate.sendDocument.length, 1, "no one-click resend after Unknown");
    console.log("OK document_uncertain_blocks_resend");
    return;
  }

  if (scenario === "combined_document_then_text_success") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("hello with pdf");
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "c.pdf", size: 20 })));
    const docNonce = api.getImageAttemptNonce();
    assert.ok(docNonce);
    const p1 = api.sendComposer();
    const p2 = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "combined document");
    assert.strictEqual(gate.sendDocument.length, 1);
    assert.strictEqual(gate.sendImage.length, 0);
    assert.strictEqual(gate.send.length, 0, "no text before document Sent");
    assert.strictEqual(gate.sendDocument[0].text, null, "no caption on multipart");
    assert.strictEqual(gate.sendDocument[0].client_nonce, docNonce);
    assert.strictEqual(api.getState().sending, true);
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    assert.notStrictEqual(docNonce, textNonce);
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-DOC",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "text after document");
    assert.strictEqual(api.getState().sending, true, "sending held across text");
    assert.strictEqual(gate.send[0].text, "hello with pdf");
    assert.strictEqual(gate.send[0].client_nonce, textNonce);
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-TXT",
      deduplicated: false,
    });
    await p1;
    await p2;
    await settle;
    assert.strictEqual(gate.sendDocument.length, 1);
    assert.strictEqual(gate.send.length, 1);
    assert.strictEqual(api.getState().hasImageDraft, false);
    assert.strictEqual(api.getState().draft, "");
    console.log("OK combined_document_then_text_success");
    return;
  }

  if (scenario === "combined_document_failed_skips_text") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("keep me");
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "f.pdf", size: 12 })));
    const docNonce = api.getImageAttemptNonce();
    const p = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "fail document");
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    gate.sendDocument[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle fail");
    assert.strictEqual(gate.send.length, 0, "text not sent after document Failed");
    assert.strictEqual(api.getState().hasImageDraft, true);
    assert.strictEqual(api.getImageAttemptNonce(), docNonce);
    assert.strictEqual(api.getState().draft, "keep me");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    console.log("OK combined_document_failed_skips_text");
    return;
  }

  if (scenario === "combined_document_sent_text_failed_keeps_text") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("after document");
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "ok.pdf", size: 12 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "doc");
    const textNonce = api.getSendAttemptNonce();
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-DOC",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "txt");
    assert.strictEqual(gate.send[0].client_nonce, textNonce);
    gate.send[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "text failed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(api.getState().hasImageDraft, false, "document cleared");
    assert.strictEqual(api.getState().draft, "after document");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    assert.ok(api.getState().error);
    console.log("OK combined_document_sent_text_failed_keeps_text");
    return;
  }

  if (scenario === "document_switch_conversation_ignores_stale") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(rowB, []);
    api.setDraft("text B");
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "b.pdf", size: 30 })));
    await openReadyConversation(rowA, []);
    api.setDraft("text A");
    assert.ok(api.selectComposerAttachment(makeDocumentFile({ name: "a.pdf", size: 20 })));
    const pSend = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "document A");
    const msgBefore = gate.messages.length;
    const panelBefore = gate.panel.length;
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length > msgBefore, "reopen B messages");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBefore, "reopen B panel");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    api.setDraft("text B newer");
    assert.strictEqual(api.getImageDraft().filename, "b.pdf", "B preview restored from map");
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-A",
      deduplicated: false,
    });
    await pSend;
    await waitUntil(() => api.getState().sending === false, "send finished");
    assert.strictEqual(api.getState().selected, "CONV-B");
    assert.strictEqual(api.getState().draft, "text B newer", "stale success must not clear B draft");
    assert.strictEqual(api.getState().hasImageDraft, true, "B document kept");
    assert.strictEqual(api.getImageDraft().filename, "b.pdf");
    assert.strictEqual(gate.send.length, 0, "no accidental text send for B");
    console.log("OK document_switch_conversation_ignores_stale");
    return;
  }

  if (scenario === "multi_attach_queue_preview_and_cap") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.strictEqual(
      api.selectComposerAttachments([
        makeImageFile({ name: "a.png", type: "image/png", size: 10, lastModified: 1 }),
        makeImageFile({ name: "b.png", type: "image/png", size: 11, lastModified: 2 }),
        makeDocumentFile({ name: "c.pdf", size: 12, lastModified: 3 }),
      ]),
      3
    );
    assert.strictEqual(api.getState().attachmentCount, 3);
    assert.strictEqual(api.getAttachmentDrafts().length, 3);
    assert.ok(root.querySelector(".oc-composer-attachments"));
    assert.strictEqual(root.querySelectorAll(".oc-composer-preview").length, 3);
    const n1 = api.getAttachmentDrafts()[0].nonce;
    const n2 = api.getAttachmentDrafts()[1].nonce;
    const n3 = api.getAttachmentDrafts()[2].nonce;
    assert.ok(n1 && n2 && n3);
    assert.notStrictEqual(n1, n2);
    assert.notStrictEqual(n2, n3);
    api.removeComposerAttachment(api.getAttachmentDrafts()[1].id);
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.strictEqual(api.getAttachmentDrafts()[0].filename, "a.png");
    assert.strictEqual(api.getAttachmentDrafts()[1].filename, "c.pdf");
    for (let i = 0; i < 8; i++) {
      assert.ok(
        api.selectComposerAttachment(
          makeImageFile({
            name: "x" + i + ".png",
            type: "image/png",
            size: 8 + i,
            lastModified: 100 + i,
          })
        )
      );
    }
    assert.strictEqual(api.getState().attachmentCount, 10);
    assert.strictEqual(
      api.selectComposerAttachment(
        makeImageFile({ name: "overflow.png", type: "image/png", size: 9, lastModified: 999 })
      ),
      false
    );
    assert.ok(String(api.getState().error || "").indexOf("10") >= 0);
    console.log("OK multi_attach_queue_preview_and_cap");
    return;
  }

  if (scenario === "multi_attach_sequential_send") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("");
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "1.png", type: "image/png", size: 10, lastModified: 1 })
      )
    );
    assert.ok(
      api.selectComposerAttachment(
        makeDocumentFile({ name: "2.pdf", size: 20, lastModified: 2 })
      )
    );
    const drafts = api.getAttachmentDrafts();
    const n1 = drafts[0].nonce;
    const n2 = drafts[1].nonce;
    const p1 = api.sendComposer();
    const p2 = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "first image");
    assert.strictEqual(gate.sendImage.length, 1);
    assert.strictEqual(gate.sendDocument.length, 0, "second waits for first");
    assert.strictEqual(gate.sendImage[0].client_nonce, n1);
    assert.strictEqual(api.getState().sending, true);
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await waitUntil(() => gate.sendDocument.length >= 1, "second document");
    assert.strictEqual(gate.sendDocument[0].client_nonce, n2);
    assert.strictEqual(gate.send.length, 0);
    const settle = settlePostSendRefresh();
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-2",
      deduplicated: false,
    });
    await p1;
    await p2;
    await settle;
    assert.strictEqual(api.getState().attachmentCount, 0);
    assert.strictEqual(api.getState().hasImageDraft, false);
    console.log("OK multi_attach_sequential_send");
    return;
  }

  if (scenario === "multi_attach_failed_stops_and_preserves") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("keep text");
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "1.png", type: "image/png", size: 10, lastModified: 1 })
      )
    );
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "2.png", type: "image/png", size: 11, lastModified: 2 })
      )
    );
    const n1 = api.getAttachmentDrafts()[0].nonce;
    const n2 = api.getAttachmentDrafts()[1].nonce;
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "fail first");
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(gate.sendImage.length, 1, "stopped after first failure");
    assert.strictEqual(gate.send.length, 0, "text not sent");
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.strictEqual(api.getAttachmentDrafts()[0].nonce, n1);
    assert.strictEqual(api.getAttachmentDrafts()[1].nonce, n2);
    assert.strictEqual(api.getState().draft, "keep text");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    console.log("OK multi_attach_failed_stops_and_preserves");
    return;
  }

  if (scenario === "multi_attach_unknown_blocks_and_preserves") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("maybe later");
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "1.png", type: "image/png", size: 10, lastModified: 1 })
      )
    );
    assert.ok(
      api.selectComposerAttachment(
        makeDocumentFile({ name: "2.pdf", size: 12, lastModified: 2 })
      )
    );
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "unknown first");
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(gate.sendDocument.length, 0, "second not started");
    assert.strictEqual(gate.send.length, 0);
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.ok(api.getAttachmentDrafts()[0].blockResend);
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("unconfirmed") >= 0);
    assert.strictEqual(api.getState().canSend, false, "blocked until uncertain removed");
    await api.sendComposer();
    assert.strictEqual(gate.sendImage.length, 1, "no auto retry");
    console.log("OK multi_attach_unknown_blocks_and_preserves");
    return;
  }

  if (scenario === "multi_attach_then_text_success") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("after files");
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "1.png", type: "image/png", size: 10, lastModified: 1 })
      )
    );
    assert.ok(
      api.selectComposerAttachment(
        makeDocumentFile({ name: "2.pdf", size: 12, lastModified: 2 })
      )
    );
    const n1 = api.getAttachmentDrafts()[0].nonce;
    const n2 = api.getAttachmentDrafts()[1].nonce;
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "img1");
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    assert.notStrictEqual(n1, textNonce);
    assert.notStrictEqual(n2, textNonce);
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await waitUntil(() => gate.sendDocument.length >= 1, "doc2");
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-2",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "text");
    assert.strictEqual(gate.send[0].text, "after files");
    assert.strictEqual(gate.send[0].client_nonce, textNonce);
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-T",
      deduplicated: false,
    });
    await p;
    await settle;
    assert.strictEqual(api.getState().attachmentCount, 0);
    assert.strictEqual(api.getState().draft, "");
    console.log("OK multi_attach_then_text_success");
    return;
  }

  if (scenario === "five_attach_batch_shows_all_and_reopens_plus") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    // Open empty — tip pagination is asserted on the post-send soft refresh.
    await openReadyConversation(row, []);
    for (let i = 0; i < 5; i++) {
      assert.ok(
        api.selectComposerAttachment(
          makeImageFile({
            name: "f" + i + ".png",
            type: "image/png",
            size: 10 + i,
            lastModified: 10 + i,
          })
        )
      );
    }
    assert.strictEqual(api.getState().attachmentCount, 5);
    const tipItems = [0, 1, 2, 3, 4].map((i) => ({
      name: "MSG-F" + i,
      direction: "Outbound",
      message_type: "Image",
      text_content: "",
      attachment_url: "https://cdn.example/f" + i + ".png",
      attachment_file_url: "/private/files/f" + i + ".png",
      sent_at: String(100 + i),
    }));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "img0", 200);
    assert.strictEqual(api.getState().sending, true);
    assert.strictEqual(root.querySelector(".oc-composer-attach").disabled, true);
    for (let i = 0; i < 5; i++) {
      await waitUntil(() => gate.sendImage.length >= i + 1, "img" + i, 200);
      gate.sendImage[i].d.resolve({
        ok: true,
        uncertain: false,
        delivery_status: "Sent",
        message: "MSG-F" + i,
        deduplicated: false,
      });
    }
    // Drive tip-aware soft refresh + list settle (same pattern as settlePostSendRefresh).
    let tipResolved = false;
    for (let i = 0; i < 400; i++) {
      for (const entry of gate.messages) {
        if (entry.d.isSettled()) continue;
        if ((entry.offset || 0) === 0) {
          // Oldest page: has_more + total>limit forces tip fetch; omit the five new files.
          entry.d.resolve({
            items: [
              {
                name: "m-old-0",
                direction: "Inbound",
                message_type: "Text",
                text_content: "oldest",
                sent_at: "0",
              },
            ],
            total: 105,
            has_more: true,
            conversation: { unread_count: 0 },
          });
        } else {
          assert.strictEqual(entry.offset, 5, "tip offset = total - limit");
          entry.d.resolve({
            items: tipItems,
            total: 105,
            has_more: false,
            conversation: { unread_count: 0 },
          });
          tipResolved = true;
        }
      }
      for (const entry of gate.list) {
        if (!entry.d.isSettled()) entry.d.resolve(bootItems);
      }
      if (api.getState().sending === false && tipResolved) break;
      await sleep(10);
    }
    await p;
    assert.ok(tipResolved, "tip page must be fetched");
    assert.strictEqual(api.getState().sending, false);
    assert.strictEqual(api.getState().attachmentCount, 0);
    assert.strictEqual(api.getState().messageCount, 5, "tip page shows all five");
    const mediaSrcs = Array.from(root.querySelectorAll(".oc-attach-media")).map(
      (n) => n.getAttribute("src") || ""
    );
    assert.strictEqual(mediaSrcs.length, 5, "all five attachments rendered");
    for (let i = 0; i < 5; i++) {
      const needle = "f" + i + ".png";
      assert.ok(
        mediaSrcs.some((u) => String(u).indexOf(needle) >= 0),
        "attachment " + needle + " visible"
      );
    }
    // + must reopen without a full page refresh (live canCompose, not stale closure).
    const attachAfter = root.querySelector(".oc-composer-attach");
    assert.ok(attachAfter);
    assert.strictEqual(attachAfter.disabled, false);
    assert.strictEqual(api.getState().canCompose, true);
    attachAfter.click();
    assert.strictEqual(api.isUploadModalOpen(), true, "+ reopens modal after batch");
    sandbox.document.querySelector(".oc-upload-add").click();
    assert.strictEqual(api.isUploadModalOpen(), false);
    console.log("OK five_attach_batch_shows_all_and_reopens_plus");
    return;
  }

  if (scenario === "five_attach_failed_unknown_and_switch") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(rowA, []);
    for (let i = 0; i < 5; i++) {
      assert.ok(
        api.selectComposerAttachment(
          makeImageFile({
            name: "x" + i + ".png",
            type: "image/png",
            size: 10 + i,
            lastModified: 20 + i,
          })
        )
      );
    }
    const nonces = api.getAttachmentDrafts().map((d) => d.nonce);
    const pFail = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "fail first");
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await pFail;
    await waitUntil(() => api.getState().sending === false, "idle after fail");
    assert.strictEqual(gate.sendImage.length, 1, "stopped after Failed");
    assert.strictEqual(api.getState().attachmentCount, 5, "Failed preserves queue");
    assert.deepStrictEqual(
      api.getAttachmentDrafts().map((d) => d.nonce),
      nonces
    );
    const attachFail = root.querySelector(".oc-composer-attach");
    assert.strictEqual(attachFail.disabled, false);
    attachFail.click();
    assert.strictEqual(api.isUploadModalOpen(), true, "+ works after Failed");
    sandbox.document.querySelector(".oc-upload-add").click();

    // Unknown on a fresh attempt for the same queue.
    const pUnk = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 2, "unknown first");
    gate.sendImage[1].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await pUnk;
    await waitUntil(() => api.getState().sending === false, "idle after unknown");
    assert.strictEqual(gate.sendImage.length, 2, "no further sends after Unknown");
    assert.strictEqual(api.getState().attachmentCount, 5);
    assert.ok(api.getAttachmentDrafts()[0].blockResend);
    assert.strictEqual(api.getState().canSend, false);
    const attachUnk = root.querySelector(".oc-composer-attach");
    assert.strictEqual(attachUnk.disabled, false);
    attachUnk.click();
    assert.strictEqual(api.isUploadModalOpen(), true, "+ works after Unknown");
    sandbox.document.querySelector(".oc-upload-add").click();

    // Conversation switch must not auto-resend or clear the protected draft.
    const bootTwo = [
      rowA,
      rowB,
    ];
    for (const entry of gate.list) {
      if (!entry.d.isSettled()) entry.d.resolve(bootTwo);
    }
    const msgBefore = gate.messages.length;
    const panelBefore = gate.panel.length;
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length > msgBefore, "open B");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBefore, "panel B");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    assert.strictEqual(api.getState().selected, "CONV-B");
    assert.strictEqual(gate.sendImage.length, 2, "no send on switch");

    const msgBeforeA = gate.messages.length;
    const panelBeforeA = gate.panel.length;
    const openA = api.openConversation(rowA);
    await waitUntil(() => gate.messages.length > msgBeforeA, "reopen A");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBeforeA, "panel A");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openA;
    assert.strictEqual(api.getState().selected, "CONV-A");
    assert.strictEqual(api.getState().attachmentCount, 5, "drafts restored after switch");
    assert.ok(api.getAttachmentDrafts()[0].blockResend, "Unknown protection kept");
    assert.strictEqual(gate.sendImage.length, 2, "no auto-resend on reopen");
    const attachBack = root.querySelector(".oc-composer-attach");
    assert.strictEqual(attachBack.disabled, false);
    attachBack.click();
    assert.strictEqual(api.isUploadModalOpen(), true);
    sandbox.document.querySelector(".oc-upload-add").click();
    console.log("OK five_attach_failed_unknown_and_switch");
    return;
  }

  if (scenario === "historical_arabic_pdf_open_link") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const arabicPath = "/private/files/تقرير المبيعات.pdf";
    await openReadyConversation(row, [
      {
        name: "MSG-AR",
        direction: "Outbound",
        message_type: "File",
        text_content: "",
        attachment_file_url: arabicPath,
        attachment_url: null,
        sent_at: "1",
      },
      {
        name: "MSG-SP",
        direction: "Outbound",
        message_type: "File",
        text_content: "",
        attachment_file_url: "/private/files/my report.pdf",
        attachment_url: null,
        sent_at: "2",
      },
    ]);
    const links = Array.from(root.querySelectorAll(".oc-attach-link"));
    assert.strictEqual(links.length, 2, "both historical PDFs openable");
    const hrefs = links.map((a) => a.getAttribute("href") || "");
    hrefs.forEach((href) => {
      assert.ok(href.indexOf("frappe.handler.download_file") >= 0, href);
      assert.ok(href.indexOf("file_url=") >= 0, href);
      assert.ok(!href.startsWith("/private/files/"), href);
    });
    assert.ok(hrefs.some((h) => h.indexOf("%20") >= 0 || decodeURIComponent(h).indexOf(" ") >= 0));
    assert.ok(
      hrefs.some((h) => decodeURIComponent(h).indexOf("تقرير المبيعات.pdf") >= 0),
      "Arabic basename survives encoding"
    );
    console.log("OK historical_arabic_pdf_open_link");
    return;
  }

  if (scenario === "mixed_image_pdf_open_links") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    // Image then PDF (mixed batch tip): File Open must use download_file, not raw private href.
    await openReadyConversation(row, [
      {
        name: "MSG-IMG",
        direction: "Outbound",
        message_type: "Image",
        text_content: "",
        attachment_file_url: "/private/files/omni_MSG-IMG_0.png",
        attachment_url: null,
        sent_at: "1",
      },
      {
        name: "MSG-PDF",
        direction: "Outbound",
        message_type: "File",
        text_content: "",
        attachment_file_url: "/private/files/omni_MSG-PDF_0.pdf",
        attachment_url: null,
        sent_at: "2",
      },
    ]);
    assert.strictEqual(api.getState().messageCount, 2);
    assert.ok(root.querySelector(".oc-attach-media"), "image thumb");
    const pdfLink = root.querySelector(".oc-attach-link");
    assert.ok(pdfLink, "PDF Open link present");
    const href = pdfLink.getAttribute("href") || "";
    assert.ok(href.indexOf("frappe.handler.download_file") >= 0, "authorized download_file");
    assert.ok(href.indexOf("file_url=") >= 0);
    assert.ok(href.indexOf("omni_MSG-PDF_0.pdf") >= 0);
    assert.ok(!href.startsWith("/private/files/"), "must not use raw private href");

    // PDF then image order.
    const msgBefore = gate.messages.length;
    const openAgain = api.openConversation(row);
    await waitUntil(() => gate.messages.length > msgBefore, "reopen");
    gate.messages[gate.messages.length - 1].d.resolve([
      {
        name: "MSG-PDF2",
        direction: "Outbound",
        message_type: "File",
        text_content: "",
        attachment_file_url: "/private/files/omni_MSG-PDF2_0.pdf",
        attachment_url: null,
        sent_at: "3",
      },
      {
        name: "MSG-IMG2",
        direction: "Outbound",
        message_type: "Image",
        text_content: "",
        attachment_file_url: "/private/files/omni_MSG-IMG2_0.png",
        attachment_url: null,
        sent_at: "4",
      },
    ]);
    await waitUntil(() => gate.panel.length >= 2, "panel again");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openAgain;
    const links = Array.from(root.querySelectorAll(".oc-attach-link")).map(
      (a) => a.getAttribute("href") || ""
    );
    assert.strictEqual(links.length, 1, "only File bubble uses Open link");
    assert.ok(links[0].indexOf("omni_MSG-PDF2_0.pdf") >= 0);
    assert.ok(links[0].indexOf("frappe.handler.download_file") >= 0);
    assert.ok(root.querySelectorAll(".oc-attach-media").length >= 1, "image still thumbs");
    console.log("OK mixed_image_pdf_open_links");
    return;
  }

  if (scenario === "mixed_pdf_image_sequential_send") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(
      api.selectComposerAttachment(
        makeDocumentFile({ name: "Invoice #1.pdf", size: 40, lastModified: 1 })
      )
    );
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "shot.png", type: "image/png", size: 20, lastModified: 2 })
      )
    );
    const drafts = api.getAttachmentDrafts();
    assert.strictEqual(drafts[0].kind, "document");
    assert.strictEqual(drafts[1].kind, "image");
    const p = api.sendComposer();
    await waitUntil(() => gate.sendDocument.length >= 1, "pdf first");
    assert.strictEqual(gate.sendImage.length, 0, "image waits for pdf");
    gate.sendDocument[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-PDF",
      deduplicated: false,
    });
    await waitUntil(() => gate.sendImage.length >= 1, "image second");
    assert.strictEqual(gate.sendDocument.length, 1, "no duplicate pdf");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    // Drive soft refresh ourselves — settlePostSendRefresh would inject a text stub.
    const mixedItems = [
      {
        name: "MSG-PDF",
        direction: "Outbound",
        message_type: "File",
        text_content: "",
        attachment_file_url: "/private/files/omni_MSG-PDF_0.pdf",
        attachment_url: null,
        sent_at: "1",
      },
      {
        name: "MSG-IMG",
        direction: "Outbound",
        message_type: "Image",
        text_content: "",
        attachment_file_url: "/private/files/omni_MSG-IMG_0.png",
        attachment_url: null,
        sent_at: "2",
      },
    ];
    for (let i = 0; i < 400; i++) {
      for (const entry of gate.messages) {
        if (!entry.d.isSettled()) entry.d.resolve(mixedItems);
      }
      for (const entry of gate.list) {
        if (!entry.d.isSettled()) entry.d.resolve(bootItems);
      }
      if (api.getState().sending === false && api.getState().messageCount === 2) break;
      await sleep(10);
    }
    await p;
    assert.strictEqual(api.getState().sending, false);
    assert.strictEqual(api.getState().attachmentCount, 0);
    assert.strictEqual(api.getState().messageCount, 2);
    const pdfLink = root.querySelector(".oc-attach-link");
    assert.ok(pdfLink);
    const pdfHref = pdfLink.getAttribute("href") || "";
    assert.ok(pdfHref.indexOf("frappe.handler.download_file") >= 0);
    assert.ok(pdfHref.indexOf("omni_MSG-PDF_0.pdf") >= 0);
    assert.ok(root.querySelector(".oc-attach-media"));
    console.log("OK mixed_pdf_image_sequential_send");
    return;
  }

  function dispatchDocumentKey(key, opts) {
    const ev = {
      key: key,
      shiftKey: !!(opts && opts.shiftKey),
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
    };
    const list =
      (sandbox.document._listeners && sandbox.document._listeners.keydown) || [];
    list.forEach((fn) => fn(ev));
    return ev;
  }

  function fireNode(node, type, ev) {
    const list = (node && node._listeners && node._listeners[type]) || [];
    list.forEach((fn) => fn(ev || { type: type, target: node, currentTarget: node, preventDefault() {} }));
  }

  if (scenario === "upload_modal_open_close_preserves_queue") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    const attach = root.querySelector(".oc-composer-attach");
    assert.ok(attach);
    attach.click();
    assert.ok(api.isUploadModalOpen());
    const modal = sandbox.document.querySelector("#oc-upload-modal");
    assert.ok(modal);
    assert.strictEqual(modal.getAttribute("dir"), "ltr");
    assert.ok(sandbox.document.querySelector(".oc-upload-title"));
    assert.ok(sandbox.document.querySelector(".oc-upload-dropzone"));
    assert.ok(sandbox.document.querySelector(".oc-upload-file"));
    assert.ok(sandbox.document.querySelector(".oc-upload-add"));
    assert.strictEqual(
      api.selectComposerAttachments([
        makeImageFile({ name: "a.png", type: "image/png", size: 10, lastModified: 1 }),
        makeDocumentFile({ name: "b.pdf", size: 20, lastModified: 2 }),
      ]),
      2
    );
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.ok(sandbox.document.querySelector(".oc-upload-queue"));
    assert.strictEqual(
      sandbox.document.querySelectorAll(".oc-upload-queue-item").length,
      2
    );
    sandbox.document.querySelector(".oc-upload-add").click();
    assert.strictEqual(api.isUploadModalOpen(), false);
    assert.strictEqual(api.getState().attachmentCount, 2, "closing preserves drafts");
    assert.strictEqual(sandbox.document.activeElement, attach, "focus returns to +");
    assert.ok(root.querySelector(".oc-composer-attachments"));
    console.log("OK upload_modal_open_close_preserves_queue");
    return;
  }

  if (scenario === "upload_modal_library_stub_and_device_drop") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.openUploadModal(root.querySelector(".oc-composer-attach")));
    const tabs = sandbox.document.querySelectorAll(".oc-upload-tab");
    assert.strictEqual(tabs.length, 2);
    tabs[1].click();
    await waitUntil(() => gate.libraryList.length >= 1, "library list");
    gate.libraryList[0].d.resolve({
      items: [],
      has_more: false,
      next_offset: null,
      limit: 20,
      offset: 0,
    });
    await waitUntil(() => api.getLibraryState().loading === false, "library idle");
    assert.ok(sandbox.document.querySelector(".oc-upload-library-search"));
    assert.ok(sandbox.document.querySelector(".oc-upload-library-empty"));
    assert.ok(!sandbox.document.querySelector(".oc-upload-file"), "no device picker on Library");
    assert.ok(!sandbox.document.querySelector(".oc-upload-dropzone"));
    sandbox.document.querySelectorAll(".oc-upload-tab")[0].click();
    const drop = sandbox.document.querySelector(".oc-upload-dropzone");
    assert.ok(drop);
    fireNode(drop, "drop", {
      type: "drop",
      preventDefault() {},
      dataTransfer: {
        files: [
          makeImageFile({ name: "drop.png", type: "image/png", size: 15, lastModified: 7 }),
          makeDocumentFile({ name: "drop.pdf", size: 25, lastModified: 8 }),
        ],
      },
    });
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.strictEqual(
      sandbox.document.querySelectorAll(".oc-upload-queue-item").length,
      2
    );
    const input = sandbox.document.querySelector(".oc-upload-file");
    assert.ok(input);
    assert.ok(input.getAttribute("multiple") != null, "multi-select enabled");
    input.files = [
      makeImageFile({ name: "pick.png", type: "image/png", size: 16, lastModified: 9 }),
    ];
    fireNode(input, "change", { type: "change", target: input });
    assert.strictEqual(api.getState().attachmentCount, 3);
    sandbox.document.querySelector(".oc-upload-close").click();
    assert.strictEqual(api.isUploadModalOpen(), false);
    assert.strictEqual(api.getState().attachmentCount, 3);
    console.log("OK upload_modal_library_stub_and_device_drop");
    return;
  }

  if (scenario === "library_search_pagination_and_stale") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.openUploadModal(root.querySelector(".oc-composer-attach")));
    sandbox.document.querySelectorAll(".oc-upload-tab")[1].click();
    await waitUntil(() => gate.libraryList.length >= 1, "library page1");
    assert.strictEqual(gate.libraryList[0].offset, "0");
    gate.libraryList[0].d.resolve({
      items: [
        {
          name: "FILE-1",
          file_name: "one.png",
          file_size: 10,
          kind: "image",
          content_type: "image/png",
          is_private: true,
          file_url: "/private/files/leak.png",
        },
      ],
      has_more: true,
      next_offset: 20,
      limit: 20,
      offset: 0,
    });
    await waitUntil(() => api.getLibraryState().items.length === 1, "page1 items");
    assert.ok(!api.getLibraryState().items[0].file_url, "no private URL in client state");
    assert.ok(sandbox.document.querySelector(".oc-upload-library-more"));
    assert.ok(!String(JSON.stringify(api.getLibraryState().items)).includes("/private/files"));

    // Stale search: start page1-for-new-search while older load-more is pending.
    const pMore = api.fetchLibraryPage({ append: true });
    await waitUntil(() => gate.libraryList.length >= 2, "load more");
    assert.strictEqual(gate.libraryList[1].offset, "20");
    const searchInput = sandbox.document.querySelector(".oc-upload-library-search");
    searchInput.value = "quote";
    fireNode(searchInput, "input", { type: "input", target: searchInput });
    await sleep(320);
    await waitUntil(() => gate.libraryList.length >= 3, "search list");
    assert.strictEqual(gate.libraryList[2].search, "quote");
    assert.strictEqual(gate.libraryList[2].offset, "0");
    // Resolve stale load-more after search started — must not overwrite search results.
    gate.libraryList[1].d.resolve({
      items: [
        {
          name: "FILE-STALE",
          file_name: "stale.png",
          file_size: 11,
          kind: "image",
          content_type: "image/png",
          is_private: true,
        },
      ],
      has_more: false,
      next_offset: null,
    });
    gate.libraryList[2].d.resolve({
      items: [
        {
          name: "FILE-2",
          file_name: "quote.pdf",
          file_size: 22,
          kind: "document",
          content_type: "application/pdf",
          is_private: true,
        },
      ],
      has_more: false,
      next_offset: null,
    });
    await pMore;
    await waitUntil(() => api.getLibraryState().loading === false, "search settled");
    assert.strictEqual(api.getLibraryState().items.length, 1);
    assert.strictEqual(api.getLibraryState().items[0].name, "FILE-2");
    assert.ok(!api.getLibraryState().hasMore);
    console.log("OK library_search_pagination_and_stale");
    return;
  }

  if (scenario === "library_permission_error_state") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.openUploadModal(root.querySelector(".oc-composer-attach")));
    sandbox.document.querySelectorAll(".oc-upload-tab")[1].click();
    await waitUntil(() => gate.libraryList.length >= 1, "library deny");
    gate.libraryList[0].d.reject(new Error("Not permitted"));
    await waitUntil(() => !!api.getLibraryState().error, "library error");
    assert.ok(/not permitted/i.test(api.getLibraryState().error || ""));
    assert.ok(sandbox.document.querySelector(".oc-upload-library-status.is-error"));
    assert.strictEqual(api.getLibraryState().items.length, 0);
    console.log("OK library_permission_error_state");
    return;
  }

  if (scenario === "library_mixed_queue_send_and_nonces") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("after mix");
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "device.png", type: "image/png", size: 10, lastModified: 1 })
      )
    );
    assert.ok(
      api.selectLibraryAttachment({
        name: "FILE-LIB",
        file_name: "lib.pdf",
        file_size: 20,
        kind: "document",
        content_type: "application/pdf",
        is_private: true,
        file_url: "/private/files/lib.pdf",
      })
    );
    const drafts = api.getAttachmentDrafts();
    assert.strictEqual(drafts.length, 2);
    assert.strictEqual(drafts[0].source, "device");
    assert.strictEqual(drafts[1].source, "library");
    assert.strictEqual(drafts[1].libraryName, "FILE-LIB");
    assert.ok(drafts[1].hasFile);
    assert.ok(!drafts[1].previewUrl, "library never previews private URL");
    const n1 = drafts[0].nonce;
    const n2 = drafts[1].nonce;
    assert.ok(n1 && n2);
    assert.notStrictEqual(n1, n2);
    // Re-select same library file is duplicate — nonce preserved.
    assert.ok(
      api.selectLibraryAttachment({
        name: "FILE-LIB",
        file_name: "lib.pdf",
        file_size: 20,
        kind: "document",
        content_type: "application/pdf",
      })
    );
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.strictEqual(api.getAttachmentDrafts()[1].nonce, n2);

    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "device first");
    assert.strictEqual(gate.sendImage[0].client_nonce, n1);
    assert.strictEqual(gate.sendImageFromFile.length, 0, "library waits");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await waitUntil(() => gate.sendDocumentFromFile.length >= 1, "library second");
    assert.strictEqual(gate.sendDocumentFromFile[0].file, "FILE-LIB");
    assert.strictEqual(gate.sendDocumentFromFile[0].client_nonce, n2);
    assert.strictEqual(gate.send.length, 0);
    const settle = settlePostSendRefresh();
    gate.sendDocumentFromFile[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-2",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "text after files");
    assert.strictEqual(gate.send[0].text, "after mix");
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-3",
      deduplicated: false,
    });
    await p;
    await settle;
    assert.strictEqual(api.getState().attachmentCount, 0);
    assert.strictEqual(api.getState().draft, "");
    console.log("OK library_mixed_queue_send_and_nonces");
    return;
  }

  if (scenario === "library_failed_stops_and_preserves") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("keep text");
    assert.ok(
      api.selectLibraryAttachment({
        name: "FILE-A",
        file_name: "a.png",
        file_size: 10,
        kind: "image",
        content_type: "image/png",
      })
    );
    assert.ok(
      api.selectLibraryAttachment({
        name: "FILE-B",
        file_name: "b.pdf",
        file_size: 11,
        kind: "document",
        content_type: "application/pdf",
      })
    );
    const n1 = api.getAttachmentDrafts()[0].nonce;
    const n2 = api.getAttachmentDrafts()[1].nonce;
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImageFromFile.length >= 1, "lib fail first");
    gate.sendImageFromFile[0].d.resolve({
      ok: false,
      uncertain: false,
      delivery_status: "Failed",
      error: "page not allowed",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(gate.sendDocumentFromFile.length, 0, "stopped after failure");
    assert.strictEqual(gate.send.length, 0);
    assert.strictEqual(api.getState().attachmentCount, 2);
    assert.strictEqual(api.getAttachmentDrafts()[0].nonce, n1);
    assert.strictEqual(api.getAttachmentDrafts()[1].nonce, n2);
    assert.strictEqual(api.getState().draft, "keep text");
    console.log("OK library_failed_stops_and_preserves");
    return;
  }

  if (scenario === "library_unknown_blocks_and_preserves") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("maybe later");
    assert.ok(
      api.selectComposerAttachment(
        makeImageFile({ name: "d.png", type: "image/png", size: 9, lastModified: 3 })
      )
    );
    assert.ok(
      api.selectLibraryAttachment({
        name: "FILE-U",
        file_name: "u.pdf",
        file_size: 12,
        kind: "document",
        content_type: "application/pdf",
      })
    );
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "device first");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-D",
      deduplicated: false,
    });
    await waitUntil(() => gate.sendDocumentFromFile.length >= 1, "library unknown");
    gate.sendDocumentFromFile[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "idle");
    assert.strictEqual(gate.send.length, 0);
    assert.strictEqual(api.getState().attachmentCount, 1);
    assert.ok(api.getAttachmentDrafts()[0].blockResend);
    assert.strictEqual(api.getAttachmentDrafts()[0].source, "library");
    assert.ok(String(api.getState().error || "").toLowerCase().indexOf("unconfirmed") >= 0);
    assert.strictEqual(api.getState().canSend, false);
    await api.sendComposer();
    assert.strictEqual(gate.sendDocumentFromFile.length, 1, "no auto retry");
    console.log("OK library_unknown_blocks_and_preserves");
    return;
  }

  if (scenario === "upload_modal_escape_and_focus_trap") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    const attach = root.querySelector(".oc-composer-attach");
    assert.ok(api.openUploadModal(attach));
    const modal = sandbox.document.querySelector("#oc-upload-modal");
    assert.ok(modal);
    const focusables = Array.prototype.slice
      .call(modal.querySelectorAll("button, input, [tabindex]"))
      .filter((node) => {
        if (!node || node.disabled) return false;
        const cls = " " + String(node.className || "") + " ";
        if (cls.indexOf(" oc-upload-file ") >= 0) return false;
        if (node.getAttribute("tabindex") === "-1") return false;
        if (node.getAttribute("aria-hidden") === "true") return false;
        return true;
      });
    assert.ok(focusables.length >= 3, "modal has focusable controls");
    assert.strictEqual(sandbox.document.activeElement, focusables[0]);
    sandbox.document.activeElement = focusables[focusables.length - 1];
    dispatchDocumentKey("Tab", { shiftKey: false });
    assert.strictEqual(sandbox.document.activeElement, focusables[0], "Tab wraps to first");
    sandbox.document.activeElement = focusables[0];
    dispatchDocumentKey("Tab", { shiftKey: true });
    assert.strictEqual(
      sandbox.document.activeElement,
      focusables[focusables.length - 1],
      "Shift+Tab wraps to last"
    );
    dispatchDocumentKey("Escape");
    assert.strictEqual(api.isUploadModalOpen(), false);
    assert.strictEqual(sandbox.document.activeElement, attach);
    console.log("OK upload_modal_escape_and_focus_trap");
    return;
  }

  function sendButton() {
    return root.querySelector(".oc-composer-send");
  }

  if (scenario === "composer_reenables_after_text_send") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("first");
    assert.strictEqual(sendButton().disabled, false);
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send1");
    assert.strictEqual(api.getState().sending, true);
    assert.strictEqual(sendButton().disabled, true);
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await p;
    await settle;
    assert.strictEqual(api.getState().sending, false);
    assert.strictEqual(api.getState().draft, "");
    assert.strictEqual(sendButton().disabled, true, "empty draft disables send");
    api.setDraft("second");
    assert.strictEqual(api.getState().canSend, true);
    assert.strictEqual(sendButton().disabled, false, "typing re-enables without refresh");
    const p2 = api.sendMessage();
    await waitUntil(() => gate.send.length >= 2, "send2");
    assert.strictEqual(gate.send[1].text, "second");
    gate.send[1].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-2",
      deduplicated: false,
    });
    const settle2 = settlePostSendRefresh();
    await p2;
    await settle2;
    assert.strictEqual(api.getState().sending, false);
    console.log("OK composer_reenables_after_text_send");
    return;
  }

  if (scenario === "composer_reenables_after_combined_send") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    api.setDraft("with image");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "x.png", type: "image/png", size: 8 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "img");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "txt");
    const settle = settlePostSendRefresh();
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-TXT",
      deduplicated: false,
    });
    await p;
    await settle;
    assert.strictEqual(api.getState().sending, false);
    assert.strictEqual(api.getState().hasImageDraft, false);
    assert.strictEqual(api.getState().draft, "");
    assert.strictEqual(sendButton().disabled, true);
    api.setDraft("again");
    assert.strictEqual(sendButton().disabled, false);
    console.log("OK composer_reenables_after_combined_send");
    return;
  }

  if (scenario === "composer_unlocks_after_image_unknown") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, []);
    assert.ok(api.selectComposerImage(makeImageFile({ name: "u.png", type: "image/png", size: 8 })));
    const p = api.sendImageMessage();
    await waitUntil(() => gate.sendImage.length >= 1, "unknown");
    gate.sendImage[0].d.resolve({
      ok: false,
      uncertain: true,
      delivery_status: "Unknown",
      error: "timeout",
      deduplicated: false,
    });
    await p;
    await waitUntil(() => api.getState().sending === false, "unlocked");
    assert.strictEqual(api.getState().sending, false);
    assert.ok(api.getImageDraft().blockResend);
    assert.strictEqual(api.getState().canSend, false, "uncertain image still blocks send");
    api.removeComposerImage();
    api.setDraft("text only now");
    assert.strictEqual(api.getState().sending, false);
    assert.strictEqual(sendButton().disabled, false);
    console.log("OK composer_unlocks_after_image_unknown");
    return;
  }

  if (scenario === "composer_unlocks_on_switch_during_send") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(rowA, []);
    api.setDraft("for A");
    const pSend = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send A");
    assert.strictEqual(api.getState().sending, true);
    const msgBefore = gate.messages.length;
    const panelBefore = gate.panel.length;
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length > msgBefore, "open B");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBefore, "panel B");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-A",
      deduplicated: false,
    });
    await pSend;
    await waitUntil(() => api.getState().sending === false, "lock released");
    assert.strictEqual(api.getState().selected, "CONV-B");
    api.setDraft("for B");
    assert.strictEqual(sendButton().disabled, false);
    console.log("OK composer_unlocks_on_switch_during_send");
    return;
  }

  if (scenario === "combined_switch_during_image_defers_text") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(rowA, []);
    api.setDraft("text for A");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "a.png", type: "image/png", size: 20 })));
    const pSend = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "image A");
    const textNonce = api.getSendAttemptNonce();
    assert.ok(textNonce);
    const msgBefore = gate.messages.length;
    const panelBefore = gate.panel.length;
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length > msgBefore, "open B messages");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBefore, "open B panel");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    api.setDraft("text for B");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG-A",
      deduplicated: false,
    });
    await pSend;
    await waitUntil(() => api.getState().sending === false, "send finished");
    assert.strictEqual(gate.send.length, 0, "text deferred after switch");
    assert.strictEqual(api.getState().selected, "CONV-B");
    assert.strictEqual(api.getState().draft, "text for B");
    const deferred = api.getDeferredText("CONV-A");
    assert.ok(deferred);
    assert.strictEqual(deferred.text, "text for A");
    assert.strictEqual(deferred.nonce, textNonce);
    // Switching back restores deferred text; must not auto-send.
    const msgBefore2 = gate.messages.length;
    const panelBefore2 = gate.panel.length;
    const openA = api.openConversation(rowA);
    await waitUntil(() => gate.messages.length > msgBefore2, "reopen A");
    gate.messages[gate.messages.length - 1].d.resolve([]);
    await waitUntil(() => gate.panel.length > panelBefore2, "reopen A panel");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openA;
    assert.strictEqual(api.getState().draft, "text for A");
    assert.strictEqual(api.getSendAttemptNonce(), textNonce);
    assert.strictEqual(gate.send.length, 0, "no auto text on reopen");
    console.log("OK combined_switch_during_image_defers_text");
    return;
  }

  if (scenario === "send_success_keeps_messages_visible") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const prior = [
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "prior",
        sent_at: "1",
      },
    ];
    await openReadyConversation(row, prior);
    assert.strictEqual(api.getState().messageCount, 1);
    assert.ok(bubbleTexts().some((t) => t.indexOf("prior") !== -1));
    const panelAfterOpen = gate.panel.length;
    api.setDraft("hello");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send");
    const msgBeforeRefresh = gate.messages.length;
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBeforeRefresh, "soft refresh");
    assert.strictEqual(api.getState().loadingChat, false, "no loadingChat during refresh");
    assert.strictEqual(loadingEmptyVisible(), false, "no full-chat Loading");
    assert.ok(bubbleTexts().some((t) => t.indexOf("prior") !== -1), "old bubble stays");
    assert.strictEqual(gate.panel.length, panelAfterOpen, "no panel reload after send");
    const softEntry = gate.messages[gate.messages.length - 1];
    softEntry.d.resolve([
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "prior",
        sent_at: "1",
      },
      {
        name: "m-out",
        direction: "Outbound",
        message_type: "Text",
        text_content: "hello",
        sent_at: "2",
      },
    ]);
    const settle = settlePostSendRefresh();
    await p;
    await settle;
    assert.strictEqual(api.getState().loadingChat, false);
    assert.strictEqual(loadingEmptyVisible(), false);
    assert.strictEqual(api.getState().messageCount, 2);
    const texts = bubbleTexts();
    assert.strictEqual(texts.filter((t) => t.indexOf("prior") !== -1).length, 1, "no dup prior");
    assert.strictEqual(texts.filter((t) => t.indexOf("hello") !== -1).length, 1, "no dup hello");
    console.log("OK send_success_keeps_messages_visible");
    return;
  }

  if (scenario === "image_send_success_keeps_messages_visible") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, [
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "prior img",
        sent_at: "1",
      },
    ]);
    assert.ok(api.selectComposerImage(makeImageFile({ name: "p.png", type: "image/png", size: 9 })));
    const p = api.sendImageMessage();
    await waitUntil(() => gate.sendImage.length >= 1, "img send");
    const msgBefore = gate.messages.length;
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBefore, "img soft refresh");
    assert.strictEqual(api.getState().loadingChat, false);
    assert.strictEqual(loadingEmptyVisible(), false);
    assert.ok(bubbleTexts().some((t) => t.indexOf("prior img") !== -1));
    gate.messages[gate.messages.length - 1].d.resolve([
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "prior img",
        sent_at: "1",
      },
      {
        name: "m-img",
        direction: "Outbound",
        message_type: "Image",
        text_content: "",
        sent_at: "2",
      },
    ]);
    const settle = settlePostSendRefresh();
    await p;
    await settle;
    assert.strictEqual(api.getState().messageCount, 2);
    console.log("OK image_send_success_keeps_messages_visible");
    return;
  }

  if (scenario === "combined_send_no_loading_between_phases") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, [
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "prior combo",
        sent_at: "1",
      },
    ]);
    api.setDraft("caption");
    assert.ok(api.selectComposerImage(makeImageFile({ name: "c.png", type: "image/png", size: 11 })));
    const p = api.sendComposer();
    await waitUntil(() => gate.sendImage.length >= 1, "combo img");
    gate.sendImage[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-IMG",
      deduplicated: false,
    });
    await waitUntil(() => gate.send.length >= 1, "combo text");
    assert.strictEqual(api.getState().loadingChat, false, "no Loading between image and text");
    assert.strictEqual(loadingEmptyVisible(), false);
    assert.ok(bubbleTexts().some((t) => t.indexOf("prior combo") !== -1));
    const msgBefore = gate.messages.length;
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-TXT",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBefore, "combo soft");
    assert.strictEqual(api.getState().loadingChat, false);
    assert.strictEqual(loadingEmptyVisible(), false);
    assert.ok(bubbleTexts().some((t) => t.indexOf("prior combo") !== -1));
    gate.messages[gate.messages.length - 1].d.resolve([
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "prior combo",
        sent_at: "1",
      },
      {
        name: "m-img",
        direction: "Outbound",
        message_type: "Image",
        text_content: "",
        sent_at: "2",
      },
      {
        name: "m-txt",
        direction: "Outbound",
        message_type: "Text",
        text_content: "caption",
        sent_at: "3",
      },
    ]);
    const settle = settlePostSendRefresh();
    await p;
    await settle;
    assert.strictEqual(api.getState().messageCount, 3);
    console.log("OK combined_send_no_loading_between_phases");
    return;
  }

  if (scenario === "send_refresh_failure_keeps_messages") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, [
      {
        name: "m-old",
        direction: "Inbound",
        message_type: "Text",
        text_content: "keep me",
        sent_at: "1",
      },
    ]);
    api.setDraft("boom");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send fail-refresh");
    const msgBefore = gate.messages.length;
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-1",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBefore, "soft fail pending");
    assert.ok(bubbleTexts().some((t) => t.indexOf("keep me") !== -1));
    gate.messages[gate.messages.length - 1].d.reject(new Error("list_messages down"));
    const settle = settlePostSendRefresh();
    await p;
    await settle;
    assert.strictEqual(api.getState().loadingChat, false);
    assert.strictEqual(loadingEmptyVisible(), false);
    assert.strictEqual(api.getState().messageCount, 1, "messages preserved on refresh fail");
    assert.ok(bubbleTexts().some((t) => t.indexOf("keep me") !== -1));
    assert.ok(api.getState().error, "error surfaced");
    console.log("OK send_refresh_failure_keeps_messages");
    return;
  }

  if (scenario === "send_refresh_stale_switch_ignored") {
    const rowA = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const rowB = {
      name: "CONV-B",
      participant_name: "B",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(rowA, [
      {
        name: "a1",
        direction: "Inbound",
        message_type: "Text",
        text_content: "thread A",
        sent_at: "1",
      },
    ]);
    api.setDraft("from A");
    const p = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send A");
    const msgBefore = gate.messages.length;
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-A",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBefore, "soft A pending");
    const staleSoft = gate.messages[gate.messages.length - 1];
    const openB = api.openConversation(rowB);
    await waitUntil(() => gate.messages.length > msgBefore + 1, "open B messages");
    gate.messages[gate.messages.length - 1].d.resolve([
      {
        name: "b1",
        direction: "Inbound",
        message_type: "Text",
        text_content: "thread B",
        sent_at: "1",
      },
    ]);
    await waitUntil(() => gate.panel.length >= 2, "panel B");
    gate.panel[gate.panel.length - 1].d.resolve({ lead: null, notes: [] });
    await openB;
    assert.strictEqual(api.getState().selected, "CONV-B");
    // Stale soft refresh for A must not overwrite B.
    staleSoft.d.resolve([
      {
        name: "a-stale",
        direction: "Outbound",
        message_type: "Text",
        text_content: "should not appear",
        sent_at: "9",
      },
    ]);
    const settle = settlePostSendRefresh();
    await p;
    await settle;
    assert.strictEqual(api.getState().selected, "CONV-B");
    assert.ok(bubbleTexts().some((t) => t.indexOf("thread B") !== -1));
    assert.ok(!bubbleTexts().some((t) => t.indexOf("should not appear") !== -1));
    console.log("OK send_refresh_stale_switch_ignored");
    return;
  }

  if (scenario === "send_refresh_scroll_near_and_away") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    await openReadyConversation(row, [
      {
        name: "m1",
        direction: "Inbound",
        message_type: "Text",
        text_content: "one",
        sent_at: "1",
      },
      {
        name: "m2",
        direction: "Inbound",
        message_type: "Text",
        text_content: "two",
        sent_at: "2",
      },
    ]);
    function paintScroll(top, height, client) {
      const pane = root.querySelector(".oc-messages");
      assert.ok(pane, "messages pane");
      pane.scrollHeight = height;
      pane.clientHeight = client;
      pane.scrollTop = top;
      return pane;
    }

    paintScroll(40, 800, 200);
    api.setDraft("away");
    const pAway = api.sendMessage();
    await waitUntil(() => gate.send.length >= 1, "send away");
    // sendMessage render rebuilds the pane — restore reading position metrics.
    paintScroll(40, 800, 200);
    const msgBeforeAway = gate.messages.length;
    gate.send[0].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-AWAY",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBeforeAway, "soft away");
    paintScroll(40, 800, 200);
    gate.messages[gate.messages.length - 1].d.resolve([
      {
        name: "m1",
        direction: "Inbound",
        message_type: "Text",
        text_content: "one",
        sent_at: "1",
      },
      {
        name: "m2",
        direction: "Inbound",
        message_type: "Text",
        text_content: "two",
        sent_at: "2",
      },
      {
        name: "m3",
        direction: "Outbound",
        message_type: "Text",
        text_content: "away",
        sent_at: "3",
      },
    ]);
    const settleAway = settlePostSendRefresh();
    await pAway;
    await settleAway;
    let msgs = root.querySelector(".oc-messages");
    assert.strictEqual(msgs.scrollTop, 40, "away from bottom preserves scroll after send refresh");

    paintScroll(740, 800, 200);
    api.setDraft("near");
    const pNear = api.sendMessage();
    await waitUntil(() => gate.send.length >= 2, "send near");
    paintScroll(740, 800, 200);
    const msgBeforeNear = gate.messages.length;
    gate.send[1].d.resolve({
      ok: true,
      uncertain: false,
      delivery_status: "Sent",
      message: "MSG-NEAR",
      deduplicated: false,
    });
    await waitUntil(() => gate.messages.length > msgBeforeNear, "soft near");
    paintScroll(740, 800, 200);
    gate.messages[gate.messages.length - 1].d.resolve([
      {
        name: "m1",
        direction: "Inbound",
        message_type: "Text",
        text_content: "one",
        sent_at: "1",
      },
      {
        name: "m2",
        direction: "Inbound",
        message_type: "Text",
        text_content: "two",
        sent_at: "2",
      },
      {
        name: "m3",
        direction: "Outbound",
        message_type: "Text",
        text_content: "away",
        sent_at: "3",
      },
      {
        name: "m4",
        direction: "Outbound",
        message_type: "Text",
        text_content: "near",
        sent_at: "4",
      },
    ]);
    const settleNear = settlePostSendRefresh();
    await pNear;
    await settleNear;
    msgs = root.querySelector(".oc-messages");
    assert.strictEqual(
      msgs.scrollTop,
      msgs.scrollHeight,
      "near-bottom send refresh follows newest"
    );
    console.log("OK send_refresh_scroll_near_and_away");
    return;
  }

  if (scenario === "initial_open_still_shows_loading") {
    const row = {
      name: "CONV-A",
      participant_name: "A",
      provider: "Facebook",
      status: "Open",
      unread_count: 0,
    };
    const openP = api.openConversation(row);
    await waitUntil(() => api.getState().loadingChat === true, "loading on open");
    assert.ok(loadingEmptyVisible(), "Loading visible on initial open");
    await waitUntil(() => gate.messages.length >= 1, "open messages");
    gate.messages[0].d.resolve([
      {
        name: "m1",
        direction: "Inbound",
        message_type: "Text",
        text_content: "hi",
        sent_at: "1",
      },
    ]);
    await waitUntil(() => gate.panel.length >= 1, "panel");
    gate.panel[0].d.resolve({ lead: null, notes: [] });
    await openP;
    assert.strictEqual(api.getState().loadingChat, false);
    assert.strictEqual(loadingEmptyVisible(), false);
    console.log("OK initial_open_still_shows_loading");
    return;
  }

  throw new Error("unknown scenario " + scenario);
})().catch((err) => {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""

class TestRealtimeConcurrencyNodeHarness(unittest.TestCase):
	"""Execute published omnichannel.js under Node with a minimal DOM/fetch mock."""

	@classmethod
	def setUpClass(cls):
		cls.node = _find_node_executable()
		if not cls.node:
			raise unittest.SkipTest("node executable not available")

	def _run_scenario(self, scenario: str) -> str:
		import subprocess
		import tempfile

		with tempfile.TemporaryDirectory() as tmp:
			harness = Path(tmp) / "harness.js"
			harness.write_text(NODE_HARNESS, encoding="utf-8")
			proc = subprocess.run(
				[self.node, str(harness), str(PLAIN_JS), scenario],
				capture_output=True,
				text=True,
				timeout=30,
			)
			if proc.returncode != 0:
				self.fail(
					f"scenario {scenario} failed\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
				)
			return proc.stdout

	def test_soft_load_list_newest_query_wins(self):
		out = self._run_scenario("soft_list_newest_wins")
		self.assertIn("OK soft_list_newest_wins", out)

	def test_realtime_message_refresh_queued_during_open(self):
		out = self._run_scenario("queue_during_open")
		self.assertIn("OK queue_during_open", out)

	def test_stale_open_conversation_finalization_ignored(self):
		out = self._run_scenario("stale_open_finalization")
		self.assertIn("OK stale_open_finalization", out)

	def test_list_only_refresh_preserves_media_and_search_value(self):
		out = self._run_scenario("preserve_search_note_and_media")
		self.assertIn("OK preserve_search_note_and_media", out)

	def test_messages_gen_invalidate_during_open_clears_loading(self):
		out = self._run_scenario("open_gen_invalidate_clears_loading")
		self.assertIn("OK open_gen_invalidate_clears_loading", out)

	def test_scroll_open_and_soft_refresh(self):
		out = self._run_scenario("scroll_open_and_soft_refresh")
		self.assertIn("OK scroll_open_and_soft_refresh", out)

	def test_subscribe_waits_for_lazy_socket(self):
		out = self._run_scenario("subscribe_waits_for_socket")
		self.assertIn("OK subscribe_waits_for_socket", out)

	def test_lazy_connect_registers_single_listener(self):
		out = self._run_scenario("lazy_connect_registers_listener")
		self.assertIn("OK lazy_connect_registers_listener", out)

	def test_lazy_reconnect_does_not_duplicate_listeners(self):
		out = self._run_scenario("lazy_reconnect_no_duplicate_listeners")
		self.assertIn("OK lazy_reconnect_no_duplicate_listeners", out)

	def test_socket_replacement_rebinds_listeners(self):
		out = self._run_scenario("socket_replacement_rebinds_listeners")
		self.assertIn("OK socket_replacement_rebinds_listeners", out)

	def test_registration_error_keeps_retrying(self):
		out = self._run_scenario("registration_error_keeps_retrying")
		self.assertIn("OK registration_error_keeps_retrying", out)

	def test_send_double_click_one_request(self):
		out = self._run_scenario("send_double_click_one_request")
		self.assertIn("OK send_double_click_one_request", out)

	def test_send_success_clears_draft(self):
		out = self._run_scenario("send_success_clears_draft")
		self.assertIn("OK send_success_clears_draft", out)

	def test_send_failure_keeps_draft_and_nonce(self):
		out = self._run_scenario("send_failure_keeps_draft_and_nonce")
		self.assertIn("OK send_failure_keeps_draft_and_nonce", out)

	def test_send_uncertain_keeps_draft_no_autoresend(self):
		out = self._run_scenario("send_uncertain_keeps_draft_no_autoresend")
		self.assertIn("OK send_uncertain_keeps_draft_no_autoresend", out)

	def test_send_queued_dedupe_keeps_draft(self):
		out = self._run_scenario("send_queued_dedupe_keeps_draft")
		self.assertIn("OK send_queued_dedupe_keeps_draft", out)

	def test_send_switch_conversation_ignores_stale(self):
		out = self._run_scenario("send_switch_conversation_ignores_stale")
		self.assertIn("OK send_switch_conversation_ignores_stale", out)

	def test_image_select_preview_and_reject(self):
		out = self._run_scenario("image_select_preview_and_reject")
		self.assertIn("OK image_select_preview_and_reject", out)

	def test_image_send_multipart_csrf_and_dedupe(self):
		out = self._run_scenario("image_send_multipart_csrf_and_dedupe")
		self.assertIn("OK image_send_multipart_csrf_and_dedupe", out)

	def test_image_failed_keeps_selection(self):
		out = self._run_scenario("image_failed_keeps_selection")
		self.assertIn("OK image_failed_keeps_selection", out)

	def test_image_uncertain_blocks_resend(self):
		out = self._run_scenario("image_uncertain_blocks_resend")
		self.assertIn("OK image_uncertain_blocks_resend", out)

	def test_image_switch_conversation_ignores_stale(self):
		out = self._run_scenario("image_switch_conversation_ignores_stale")
		self.assertIn("OK image_switch_conversation_ignores_stale", out)

	def test_image_instagram_no_attach(self):
		out = self._run_scenario("image_instagram_no_attach")
		self.assertIn("OK image_instagram_no_attach", out)

	def test_combined_image_then_text_success(self):
		out = self._run_scenario("combined_image_then_text_success")
		self.assertIn("OK combined_image_then_text_success", out)

	def test_combined_image_failed_skips_text(self):
		out = self._run_scenario("combined_image_failed_skips_text")
		self.assertIn("OK combined_image_failed_skips_text", out)

	def test_combined_image_unknown_skips_text(self):
		out = self._run_scenario("combined_image_unknown_skips_text")
		self.assertIn("OK combined_image_unknown_skips_text", out)

	def test_combined_image_sent_text_failed_keeps_text(self):
		out = self._run_scenario("combined_image_sent_text_failed_keeps_text")
		self.assertIn("OK combined_image_sent_text_failed_keeps_text", out)

	def test_combined_image_sent_text_unknown_keeps_text(self):
		out = self._run_scenario("combined_image_sent_text_unknown_keeps_text")
		self.assertIn("OK combined_image_sent_text_unknown_keeps_text", out)

	def test_document_select_preview_and_reject(self):
		out = self._run_scenario("document_select_preview_and_reject")
		self.assertIn("OK document_select_preview_and_reject", out)

	def test_document_send_multipart_csrf_and_dedupe(self):
		out = self._run_scenario("document_send_multipart_csrf_and_dedupe")
		self.assertIn("OK document_send_multipart_csrf_and_dedupe", out)

	def test_document_failed_keeps_selection(self):
		out = self._run_scenario("document_failed_keeps_selection")
		self.assertIn("OK document_failed_keeps_selection", out)

	def test_document_uncertain_blocks_resend(self):
		out = self._run_scenario("document_uncertain_blocks_resend")
		self.assertIn("OK document_uncertain_blocks_resend", out)

	def test_combined_document_then_text_success(self):
		out = self._run_scenario("combined_document_then_text_success")
		self.assertIn("OK combined_document_then_text_success", out)

	def test_combined_document_failed_skips_text(self):
		out = self._run_scenario("combined_document_failed_skips_text")
		self.assertIn("OK combined_document_failed_skips_text", out)

	def test_combined_document_sent_text_failed_keeps_text(self):
		out = self._run_scenario("combined_document_sent_text_failed_keeps_text")
		self.assertIn("OK combined_document_sent_text_failed_keeps_text", out)

	def test_document_switch_conversation_ignores_stale(self):
		out = self._run_scenario("document_switch_conversation_ignores_stale")
		self.assertIn("OK document_switch_conversation_ignores_stale", out)

	def test_multi_attach_queue_preview_and_cap(self):
		out = self._run_scenario("multi_attach_queue_preview_and_cap")
		self.assertIn("OK multi_attach_queue_preview_and_cap", out)

	def test_multi_attach_sequential_send(self):
		out = self._run_scenario("multi_attach_sequential_send")
		self.assertIn("OK multi_attach_sequential_send", out)

	def test_multi_attach_failed_stops_and_preserves(self):
		out = self._run_scenario("multi_attach_failed_stops_and_preserves")
		self.assertIn("OK multi_attach_failed_stops_and_preserves", out)

	def test_multi_attach_unknown_blocks_and_preserves(self):
		out = self._run_scenario("multi_attach_unknown_blocks_and_preserves")
		self.assertIn("OK multi_attach_unknown_blocks_and_preserves", out)

	def test_multi_attach_then_text_success(self):
		out = self._run_scenario("multi_attach_then_text_success")
		self.assertIn("OK multi_attach_then_text_success", out)

	def test_five_attach_batch_shows_all_and_reopens_plus(self):
		out = self._run_scenario("five_attach_batch_shows_all_and_reopens_plus")
		self.assertIn("OK five_attach_batch_shows_all_and_reopens_plus", out)

	def test_five_attach_failed_unknown_and_switch(self):
		out = self._run_scenario("five_attach_failed_unknown_and_switch")
		self.assertIn("OK five_attach_failed_unknown_and_switch", out)

	def test_historical_arabic_pdf_open_link(self):
		out = self._run_scenario("historical_arabic_pdf_open_link")
		self.assertIn("OK historical_arabic_pdf_open_link", out)

	def test_mixed_image_pdf_open_links(self):
		out = self._run_scenario("mixed_image_pdf_open_links")
		self.assertIn("OK mixed_image_pdf_open_links", out)

	def test_mixed_pdf_image_sequential_send(self):
		out = self._run_scenario("mixed_pdf_image_sequential_send")
		self.assertIn("OK mixed_pdf_image_sequential_send", out)

	def test_upload_modal_open_close_preserves_queue(self):
		out = self._run_scenario("upload_modal_open_close_preserves_queue")
		self.assertIn("OK upload_modal_open_close_preserves_queue", out)

	def test_upload_modal_library_stub_and_device_drop(self):
		out = self._run_scenario("upload_modal_library_stub_and_device_drop")
		self.assertIn("OK upload_modal_library_stub_and_device_drop", out)

	def test_library_search_pagination_and_stale(self):
		out = self._run_scenario("library_search_pagination_and_stale")
		self.assertIn("OK library_search_pagination_and_stale", out)

	def test_library_permission_error_state(self):
		out = self._run_scenario("library_permission_error_state")
		self.assertIn("OK library_permission_error_state", out)

	def test_library_mixed_queue_send_and_nonces(self):
		out = self._run_scenario("library_mixed_queue_send_and_nonces")
		self.assertIn("OK library_mixed_queue_send_and_nonces", out)

	def test_library_failed_stops_and_preserves(self):
		out = self._run_scenario("library_failed_stops_and_preserves")
		self.assertIn("OK library_failed_stops_and_preserves", out)

	def test_library_unknown_blocks_and_preserves(self):
		out = self._run_scenario("library_unknown_blocks_and_preserves")
		self.assertIn("OK library_unknown_blocks_and_preserves", out)

	def test_upload_modal_escape_and_focus_trap(self):
		out = self._run_scenario("upload_modal_escape_and_focus_trap")
		self.assertIn("OK upload_modal_escape_and_focus_trap", out)

	def test_combined_switch_during_image_defers_text(self):
		out = self._run_scenario("combined_switch_during_image_defers_text")
		self.assertIn("OK combined_switch_during_image_defers_text", out)

	def test_composer_reenables_after_text_send(self):
		out = self._run_scenario("composer_reenables_after_text_send")
		self.assertIn("OK composer_reenables_after_text_send", out)

	def test_composer_reenables_after_combined_send(self):
		out = self._run_scenario("composer_reenables_after_combined_send")
		self.assertIn("OK composer_reenables_after_combined_send", out)

	def test_composer_unlocks_after_image_unknown(self):
		out = self._run_scenario("composer_unlocks_after_image_unknown")
		self.assertIn("OK composer_unlocks_after_image_unknown", out)

	def test_composer_unlocks_on_switch_during_send(self):
		out = self._run_scenario("composer_unlocks_on_switch_during_send")
		self.assertIn("OK composer_unlocks_on_switch_during_send", out)

	def test_send_success_keeps_messages_visible(self):
		out = self._run_scenario("send_success_keeps_messages_visible")
		self.assertIn("OK send_success_keeps_messages_visible", out)

	def test_image_send_success_keeps_messages_visible(self):
		out = self._run_scenario("image_send_success_keeps_messages_visible")
		self.assertIn("OK image_send_success_keeps_messages_visible", out)

	def test_combined_send_no_loading_between_phases(self):
		out = self._run_scenario("combined_send_no_loading_between_phases")
		self.assertIn("OK combined_send_no_loading_between_phases", out)

	def test_send_refresh_failure_keeps_messages(self):
		out = self._run_scenario("send_refresh_failure_keeps_messages")
		self.assertIn("OK send_refresh_failure_keeps_messages", out)

	def test_send_refresh_stale_switch_ignored(self):
		out = self._run_scenario("send_refresh_stale_switch_ignored")
		self.assertIn("OK send_refresh_stale_switch_ignored", out)

	def test_send_refresh_scroll_near_and_away(self):
		out = self._run_scenario("send_refresh_scroll_near_and_away")
		self.assertIn("OK send_refresh_scroll_near_and_away", out)

	def test_initial_open_still_shows_loading(self):
		out = self._run_scenario("initial_open_still_shows_loading")
		self.assertIn("OK initial_open_still_shows_loading", out)


if __name__ == "__main__":
	unittest.main()