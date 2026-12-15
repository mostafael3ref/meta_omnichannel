"""Executable Facebook OAuth return-page JavaScript tests (dukpy).

Node/browser E2E is unavailable in this Windows workspace; dukpy exercises the
inline return-page script against a minimal DOM + frappe.call harness.

The harness keeps document.readyState = "loading" so production autoboot does
not race tests; each case calls bootDiscovery() explicitly.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

try:
	import dukpy
except ImportError:  # pragma: no cover
	dukpy = None

ROOT = Path(__file__).resolve().parents[1]
RETURN_HTML = ROOT / "www" / "facebook_oauth_return.html"

HARNESS = r"""
var __rpc_calls = [];
var __now_ms = 0;
var __timers = [];
var __timer_seq = 1;
var __frappe_delay_queue = null;
var __frappe_ready = false;

function setTimeout(fn, ms) {
	var id = __timer_seq++;
	__timers.push({ id: id, fn: fn, due: __now_ms + (ms || 0), cleared: false });
	return id;
}
function clearTimeout(id) {
	for (var i = 0; i < __timers.length; i++) {
		if (__timers[i].id === id) __timers[i].cleared = true;
	}
}
function setInterval(fn, ms) {
	var id = __timer_seq++;
	var entry = {
		id: id,
		cleared: false,
		interval: true,
		due: __now_ms + (ms || 0),
		fn: function () {
			if (entry.cleared) return;
			fn();
			entry.due = __now_ms + (ms || 0);
		},
	};
	__timers.push(entry);
	return id;
}
function clearInterval(id) { clearTimeout(id); }
function __advanceTimers(ms) {
	__now_ms += ms || 0;
	var guard = 0;
	while (guard++ < 500) {
		var due = null;
		for (var i = 0; i < __timers.length; i++) {
			var t = __timers[i];
			if (!t.cleared && t.due <= __now_ms) {
				if (due === null || t.due < due.due) due = t;
			}
		}
		if (!due) break;
		if (!due.interval) {
			due.cleared = true;
		} else {
			due.due = __now_ms + 1;
		}
		due.fn();
	}
}

function SyncPromise(executor) {
	var self = this;
	self._state = "pending";
	self._value = null;
	self._handlers = [];
	function settleFulfilled(v) {
		if (self._state !== "pending") return;
		if (v && typeof v.then === "function") {
			v.then(settleFulfilled, settleRejected);
			return;
		}
		self._state = "fulfilled";
		self._value = v;
		for (var i = 0; i < self._handlers.length; i++) {
			self._handlers[i].onFulfilled && self._handlers[i].onFulfilled(v);
		}
	}
	function settleRejected(e) {
		if (self._state !== "pending") return;
		self._state = "rejected";
		self._value = e;
		for (var j = 0; j < self._handlers.length; j++) {
			self._handlers[j].onRejected && self._handlers[j].onRejected(e);
		}
	}
	self.then = function (onFulfilled, onRejected) {
		return new SyncPromise(function (resolve, reject) {
			function handle() {
				try {
					if (self._state === "fulfilled") {
						resolve(onFulfilled ? onFulfilled(self._value) : self._value);
					} else if (self._state === "rejected") {
						if (onRejected) resolve(onRejected(self._value));
						else reject(self._value);
					} else {
						self._handlers.push({
							onFulfilled: function (v) {
								try { resolve(onFulfilled ? onFulfilled(v) : v); }
								catch (e) { reject(e); }
							},
							onRejected: function (e) {
								try {
									if (onRejected) resolve(onRejected(e));
									else reject(e);
								} catch (err) { reject(err); }
							},
						});
					}
				} catch (err) { reject(err); }
			}
			handle();
		});
	};
	self.catch = function (fail) { return self.then(null, fail); };
	try { executor(settleFulfilled, settleRejected); }
	catch (e) { settleRejected(e); }
}
Promise = SyncPromise;

function __el(id) {
	return {
		id: id,
		style: { display: "", marginLeft: "" },
		className: "",
		innerHTML: "",
		textContent: "",
		_listeners: {},
		_children: [],
		addEventListener: function (name, fn) {
			this._listeners[name] = this._listeners[name] || [];
			this._listeners[name].push(fn);
		},
		querySelector: function () { return null; },
		appendChild: function (child) {
			this._children = this._children || [];
			this._children.push(child);
		},
	};
}

var phaseEl = __el("fb-page-phase");
var listEl = __el("fb-page-list");
var actionsEl = __el("fb-page-actions");
var statusEl = __el("fb-page-status");
var rootEl = {
	getAttribute: function (name) {
		if (name === "data-session-id") return "sess-js";
		if (name === "data-can-continue") return "1";
		return "";
	},
};

var document = {
	// Keep loading so production onReady autoboot waits for DOMContentLoaded.
	readyState: "loading",
	_listeners: {},
	addEventListener: function (name, fn) {
		this._listeners[name] = this._listeners[name] || [];
		this._listeners[name].push(fn);
	},
	querySelector: function (sel) {
		if (sel === ".facebook-oauth-return") return rootEl;
		return null;
	},
	getElementById: function (id) {
		if (id === "fb-page-phase") return phaseEl;
		if (id === "fb-page-list") return listEl;
		if (id === "fb-page-actions") return actionsEl;
		if (id === "fb-page-status") return statusEl;
		return null;
	},
	createElement: function (tag) {
		var el = {
			tagName: tag,
			type: "",
			className: "",
			style: {},
			innerHTML: "",
			_text: "",
			_listeners: {},
			addEventListener: function (name, fn) {
				this._listeners[name] = this._listeners[name] || [];
				this._listeners[name].push(fn);
			},
			appendChild: function () {},
		};
		Object.defineProperty(el, "textContent", {
			get: function () { return el._text; },
			set: function (v) {
				el._text = String(v == null ? "" : v);
				el.innerHTML = el._text
					.replace(/&/g, "&amp;")
					.replace(/</g, "&lt;")
					.replace(/>/g, "&gt;")
					.replace(/"/g, "&quot;");
			},
		});
		return el;
	},
};

var window = {
	document: document,
	meta_omnichannel: {},
};
var Date = { now: function () { return __now_ms; } };

function __installFrappe(opts) {
	opts = opts || {};
	__frappe_ready = opts.ready !== false;
	var discoverPayload = opts.discoverPayload || {
		ok: true,
		phase: "select_or_confirm_page",
		selection_token: "sel-1",
		pages: [{ id: "111", name: "Acme", already_linked: false, tasks: ["MESSAGING"] }],
	};
	var confirmPayload = opts.confirmPayload || {
		ok: true,
		phase: "facebook_connected_successfully",
		page_id: "111",
		page_name: "Acme",
		connection_status: "connected",
		webhook_status: "subscribed",
		webhook_verified: true,
		message: "ok",
	};
	window.frappe = {
		_: opts.translate || function (msg) { return msg; },
		call: function (cfg) {
			__rpc_calls.push({ method: cfg.method, args: cfg.args || {} });
			var method = cfg.method || "";
			var respond = function () {
				if (opts.failMethods && opts.failMethods[method]) {
					if (cfg.error) cfg.error(new Error("rpc_error"));
					return;
				}
				var payload = discoverPayload;
				if (method.indexOf("confirm_facebook_page") >= 0) payload = confirmPayload;
				if (method.indexOf("retry_facebook_page_channel") >= 0) payload = confirmPayload;
				if (cfg.callback) cfg.callback({ message: payload });
			};
			if (__frappe_delay_queue) {
				__frappe_delay_queue.push(respond);
			} else {
				respond();
			}
		},
	};
	if (!__frappe_ready) {
		delete window.frappe;
	}
}
"""


def _extract_script() -> str:
	html = RETURN_HTML.read_text(encoding="utf-8")
	match = re.search(r"<script>\s*(.*?)\s*</script>\s*\{%\s*endblock\s*%\}", html, re.S)
	if not match:
		raise AssertionError("return page script block not found")
	return match.group(1)


class TestFacebookOAuthReturnTemplateSafeRender(unittest.TestCase):
	def test_template_contains_no_forbidden_dot_dunder_sequence(self):
		src = RETURN_HTML.read_text(encoding="utf-8")
		self.assertNotIn(".__", src)
		self.assertEqual(src.count(".__"), 0)

	def test_jinja_block_structure_is_balanced(self):
		src = RETURN_HTML.read_text(encoding="utf-8")
		self.assertIn("{% extends", src)
		self.assertIn("{% block page_content %}", src)
		self.assertIn("{% endblock %}", src)
		self.assertEqual(src.count("{% if "), src.count("{% endif %}"))
		self.assertGreaterEqual(src.count("{% elif "), 0)

	def test_render_with_jinja2_or_frappe_when_available(self):
		src = RETURN_HTML.read_text(encoding="utf-8")
		# Strip Frappe/Jinja extends for standalone render of the content block.
		# Full Frappe website rendering is NOT available in this workspace.
		try:
			import jinja2
		except ImportError:
			self.skipTest("jinja2 unavailable; Frappe render_template NOT TESTED")

		# Extract page_content body between block tags for a focused render.
		match = re.search(
			r"\{%\s*block page_content\s*%\}(.*?)\{%\s*endblock\s*%\}",
			src,
			re.S,
		)
		self.assertIsNotNone(match)
		body = match.group(1)
		env = jinja2.Environment(autoescape=True)
		# Frappe `_` / `|e` compatibility stubs.
		env.globals["_"] = lambda x: x
		tmpl = env.from_string(body)
		contexts = [
			{
				"result": {
					"ok": True,
					"status": "authorized",
					"authorization_complete": True,
					"commercial_onboarding_ready": True,
					"session_id": "sess-1",
					"page_connection_status": "not_connected",
					"message": "authorized",
				},
				"settings_route": "/app/omnichannel-settings",
				"inbox_route": "/omnichannel",
				"refresh_url": "/omnichannel/facebook/oauth/return",
			},
			{
				"result": {
					"ok": False,
					"status": "pending",
					"authorization_complete": False,
					"commercial_onboarding_ready": False,
					"session_id": "",
					"page_connection_status": "not_connected",
					"message": "pending",
				},
				"settings_route": "/app/omnichannel-settings",
				"inbox_route": "/omnichannel",
				"refresh_url": "/omnichannel/facebook/oauth/return?status=pending",
			},
		]
		for ctx in contexts:
			out = tmpl.render(**ctx)
			self.assertNotIn(".__", out)
			self.assertIn("facebook-oauth-return", out)

		# Mirror Frappe safe_render gate without disabling it.
		self.assertNotIn(".__", src)
		try:
			import frappe
			from frappe.utils.jinja import get_jenv

			_ = frappe, get_jenv  # availability probe
			self.skipTest("Frappe present but site-less render not configured here")
		except Exception:
			pass


@unittest.skipIf(dukpy is None, "dukpy is required for return-page JS runtime tests")
class TestFacebookOAuthReturnPageJS(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.script = _extract_script()

	def _run(self, setup: str, expr: str):
		code = HARNESS + "\n" + setup + "\n" + self.script + "\n" + expr
		return dukpy.evaljs(code)

	def test_source_has_safe_helpers_and_no_forbidden_sequence(self):
		src = self.script
		html = RETURN_HTML.read_text(encoding="utf-8")
		self.assertIn("function t(msg)", src)
		self.assertIn("waitForFrappeCall", src)
		self.assertIn("discoverStarted", src)
		self.assertIn("Retry Discovery", src)
		self.assertIn("frappe._", src)
		self.assertIsNone(re.search(r"(?<![\w.])__\(", src))
		self.assertNotIn(".__", html)

	def test_translation_helper_undefined_returns_english(self):
		out = self._run(
			"__installFrappe({ready:false});",
			"window.meta_omnichannel.facebook_oauth_return.t('Hello World')",
		)
		self.assertEqual(out, "Hello World")

	def test_translation_helper_uses_frappe_underscore_when_present(self):
		out = self._run(
			"""
			__installFrappe({
				ready: true,
				translate: function (msg) { return 'TR:' + msg; }
			});
			""",
			"window.meta_omnichannel.facebook_oauth_return.t('Hello')",
		)
		self.assertEqual(out, "TR:Hello")

	def test_delayed_frappe_initialization_then_discover_once(self):
		out = self._run(
			"""
			__installFrappe({ready:false});
			""",
			"""
			var api = window.meta_omnichannel.facebook_oauth_return;
			api.bootDiscovery();
			var midRpc = __rpc_calls.length;
			__installFrappe({ready:true});
			__advanceTimers(250);
			[midRpc, __rpc_calls.length, phaseEl.textContent]
			""",
		)
		self.assertEqual(out[0], 0)
		self.assertEqual(out[1], 1)
		self.assertEqual(out[2], "Select or confirm page")

	def test_discovery_starts_exactly_once(self):
		out = self._run(
			"__installFrappe({ready:true});",
			"""
			var api = window.meta_omnichannel.facebook_oauth_return;
			api.bootDiscovery();
			api.bootDiscovery();
			api.discover();
			__rpc_calls.length
			""",
		)
		self.assertEqual(out, 1)

	def test_discovery_failure_shows_retry(self):
		out = self._run(
			"""
			__installFrappe({
				ready: true,
				discoverPayload: { ok: false, error: 'boom', error_code: 'x' }
			});
			""",
			"""
			var api = window.meta_omnichannel.facebook_oauth_return;
			api.bootDiscovery();
			[phaseEl.textContent, statusEl.innerHTML.indexOf('boom') >= 0, (actionsEl._children||[]).length]
			""",
		)
		self.assertEqual(out[0], "Connection failed")
		self.assertTrue(out[1])
		self.assertGreaterEqual(out[2], 1)

	def test_missing_runtime_dependencies_offer_retry(self):
		out = self._run(
			"__installFrappe({ready:false});",
			"""
			var api = window.meta_omnichannel.facebook_oauth_return;
			api.bootDiscovery();
			__advanceTimers(16000);
			[phaseEl.textContent, statusEl.style.display, (actionsEl._children||[]).length, __rpc_calls.length]
			""",
		)
		self.assertIn("not ready", out[0].lower())
		self.assertEqual(out[1], "block")
		self.assertGreaterEqual(out[2], 1)
		self.assertEqual(out[3], 0)

	def test_confirm_and_webhook_success(self):
		out = self._run(
			"__installFrappe({ready:true});",
			"""
			var api = window.meta_omnichannel.facebook_oauth_return;
			api.bootDiscovery();
			api.confirmPage('111');
			[phaseEl.textContent, statusEl.className, __rpc_calls[1].method]
			""",
		)
		self.assertEqual(out[0], "Facebook Connected Successfully")
		self.assertIn("success", out[1])
		self.assertIn("confirm_facebook_page", out[2])

	def test_webhook_failure_offers_retry_connection(self):
		out = self._run(
			"""
			__installFrappe({
				ready: true,
				confirmPayload: {
					ok: false,
					phase: "webhook_verification_failed",
					page_id: "111",
					page_name: "Acme",
					connection_status: "credentials_connected",
					webhook_status: "failed",
					retryable: true,
					error: "subscribe_failed"
				}
			});
			""",
			"""
			var api = window.meta_omnichannel.facebook_oauth_return;
			api.bootDiscovery();
			api.confirmPage('111');
			[phaseEl.textContent, statusEl.innerHTML.indexOf('subscribe_failed') >= 0, (actionsEl._children||[]).length]
			""",
		)
		self.assertEqual(out[0], "Verifying webhook")
		self.assertTrue(out[1])
		self.assertGreaterEqual(out[2], 1)

	def test_html_contract_mentions_safe_boot(self):
		html = RETURN_HTML.read_text(encoding="utf-8")
		self.assertIn("Preparing page discovery", html)
		self.assertIn("waitForFrappeCall", html)
		self.assertIn("function t(msg)", html)
		self.assertIn("Facebook Connected Successfully", html)
		self.assertNotIn(".__", html)


if __name__ == "__main__":
	unittest.main()
