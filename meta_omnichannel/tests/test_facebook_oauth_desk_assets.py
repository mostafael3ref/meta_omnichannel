"""Executable Desk OAuth asset-loading tests (dukpy JS runtime + source contracts).

Browser E2E against live Desk is NOT TESTED here.
"""

from __future__ import annotations

import unittest
from pathlib import Path

try:
	import dukpy
except ImportError:  # pragma: no cover
	dukpy = None

ROOT = Path(__file__).resolve().parents[1]
DESK_JS = ROOT / "public" / "js" / "omnichannel_desk.js"
BUNDLE_JS = ROOT / "public" / "js" / "omnichannel_desk.bundle.js"
SETTINGS_JS = (
	ROOT
	/ "meta_omnichannel"
	/ "doctype"
	/ "omnichannel_settings"
	/ "omnichannel_settings.js"
)
HOOKS_PY = ROOT / "hooks.py"

LIVE_LOGIN_URL = "https://www.facebook.com/v26.0/dialog/oauth?client_id=1&state=abc"

HARNESS_PREAMBLE = r"""
var __logs = [];
var __msgprints = [];
var __alerts = [];
var __assigns = [];
var __rpc_calls = [];
var __require_impl = null;
var __require_fail = false;
var __require_delay_queue = null;
var __require_never_settle = false;
var __require_pending = null;
var __timers = [];
var __timer_seq = 1;
var __now_ms = 0;

function setTimeout(fn, ms) {
	var id = __timer_seq++;
	__timers.push({ id: id, fn: fn, due: __now_ms + (ms || 0), cleared: false });
	return id;
}
function clearTimeout(id) {
	for (var i = 0; i < __timers.length; i++) {
		if (__timers[i].id === id) {
			__timers[i].cleared = true;
		}
	}
}
function __advanceTimers(ms) {
	__now_ms += ms || 0;
	var guard = 0;
	while (guard++ < 100) {
		var due = null;
		for (var i = 0; i < __timers.length; i++) {
			var t = __timers[i];
			if (!t.cleared && t.due <= __now_ms) {
				if (due === null || t.due < due.due) due = t;
			}
		}
		if (!due) break;
		due.cleared = true;
		due.fn();
	}
}
function __activeTimerCount() {
	var n = 0;
	for (var i = 0; i < __timers.length; i++) {
		if (!__timers[i].cleared) n++;
	}
	return n;
}

function URL(text) {
	text = String(text);
	var m = text.match(/^(https?):\/\/(?:([^:\/?#@]+):([^:\/?#@]*)@)?([^\/?#]+)([^?#]*)/i);
	if (!m) { throw new Error("Invalid URL"); }
	this.href = text;
	this.protocol = m[1].toLowerCase() + ":";
	this.username = m[2] || "";
	this.password = m[3] || "";
	this.hostname = (m[4] || "").split(":")[0];
	this.pathname = m[5] || "";
}

function SyncPromise(executor) {
	var state = "pending";
	var value = null;
	var reason = null;
	var fulfilled = [];
	var rejected = [];

	function settleFulfilled(v) {
		if (state !== "pending") return;
		if (v && typeof v.then === "function") {
			v.then(settleFulfilled, settleRejected);
			return;
		}
		state = "fulfilled";
		value = v;
		for (var i = 0; i < fulfilled.length; i++) fulfilled[i](value);
	}
	function settleRejected(e) {
		if (state !== "pending") return;
		state = "rejected";
		reason = e;
		for (var i = 0; i < rejected.length; i++) rejected[i](reason);
	}

	this.then = function (ok, fail) {
		return new SyncPromise(function (resolve, reject) {
			function onOk(v) {
				if (typeof ok !== "function") { resolve(v); return; }
				try {
					resolve(ok(v));
				} catch (err) {
					reject(err);
				}
			}
			function onFail(e) {
				if (typeof fail !== "function") { reject(e); return; }
				try {
					resolve(fail(e));
				} catch (err) {
					reject(err);
				}
			}
			if (state === "fulfilled") onOk(value);
			else if (state === "rejected") onFail(reason);
			else {
				fulfilled.push(onOk);
				rejected.push(onFail);
			}
		});
	};
	this.catch = function (fail) { return this.then(null, fail); };
	this.finally = function (fn) {
		return this.then(
			function (v) { fn(); return v; },
			function (e) {
				fn();
				return new SyncPromise(function (resolve, reject) { reject(e); });
			}
		);
	};

	try {
		executor(settleFulfilled, settleRejected);
	} catch (e) {
		settleRejected(e);
	}
}
SyncPromise.resolve = function (v) {
	return new SyncPromise(function (resolve) { resolve(v); });
};
SyncPromise.reject = function (e) {
	return new SyncPromise(function (resolve, reject) { reject(e); });
};
Promise = SyncPromise;

var root = (typeof globalThis !== "undefined") ? globalThis : this;
root.root = root;
root.Promise = SyncPromise;
root.URL = URL;
root.__logs = __logs;
root.__msgprints = __msgprints;
root.__alerts = __alerts;
root.__assigns = __assigns;
root.__rpc_calls = __rpc_calls;
root.__require_impl = __require_impl;
root.__require_fail = __require_fail;
root.__require_delay_queue = __require_delay_queue;
root.__require_never_settle = __require_never_settle;
root.__require_pending = __require_pending;
root.__timers = __timers;
root.__advanceTimers = __advanceTimers;
root.__activeTimerCount = __activeTimerCount;
root.setTimeout = setTimeout;
root.clearTimeout = clearTimeout;

root.window = root;
root.open = function (url, target) {
	__logs.push({ type: "open", url: url, target: target });
	return true;
};
root.location = {
	assign: function (url) { __assigns.push(String(url)); }
};

root.__ = function (msg) { return msg; };
function __(msg) { return msg; }

var frappe = {
	provide: function (path) {
		var parts = String(path).split(".");
		var cur = root;
		for (var i = 0; i < parts.length; i++) {
			var key = parts[i];
			if (!cur[key] || typeof cur[key] !== "object") {
				cur[key] = {};
			}
			cur = cur[key];
		}
		return cur;
	},
	require: function (name, cb) {
		__logs.push({ type: "require", name: name });
		if (root.__require_fail) {
			var err = new Error("asset_load_failed");
			if (typeof cb === "function") {
				return;
			}
			return new SyncPromise(function (resolve, reject) { reject(err); });
		}
		function run() {
			if (typeof root.__require_impl === "function") {
				root.__require_impl(name);
			}
			if (typeof cb === "function") {
				cb();
			}
		}
		if (root.__require_never_settle) {
			return new SyncPromise(function (resolve, reject) {
				root.__require_pending = {
					resolve: function () { run(); resolve(); },
					reject: reject
				};
				// Intentionally never settles unless test resolves pending.
			});
		}
		if (root.__require_delay_queue === true) {
			return new SyncPromise(function (resolve, reject) {
				root.__require_delay_queue = {
					resolve: function () { run(); resolve(); },
					reject: reject
				};
			});
		}
		run();
		return new SyncPromise(function (resolve) { resolve(); });
	},
	call: function (opts) {
		__rpc_calls.push(opts);
		__logs.push({ type: "rpc", method: opts.method });
		return opts;
	},
	msgprint: function (opts) { __msgprints.push(opts); },
	show_alert: function (opts) { __alerts.push(opts); },
	utils: {
		escape_html: function (s) { return String(s == null ? "" : s); }
	},
	ui: { form: { on: function () {} } },
	user: { has_role: function () { return true; } }
};
root.frappe = frappe;
"""


def _load_sources() -> tuple[str, str]:
	return DESK_JS.read_text(encoding="utf-8"), SETTINGS_JS.read_text(encoding="utf-8")


@unittest.skipUnless(dukpy is not None, "dukpy is required for JS runtime asset tests")
class TestFacebookOAuthDeskAssetRuntime(unittest.TestCase):
	def setUp(self):
		self.interp = dukpy.JSInterpreter()
		self._desk_src, self._settings_src = _load_sources()

		def _py_load_desk_helpers():
			self.interp.evaljs(self._desk_src + "\ntrue;")
			return True

		self.interp.export_function("py_load_desk_helpers", _py_load_desk_helpers)

	def _setup_js(self, script: str, **kwargs):
		# dukpy cannot JSON-serialize a trailing function value from setup scripts.
		return self.interp.evaljs(script + "\ntrue;", **kwargs)

	def _js(self, script: str, **kwargs):
		return self.interp.evaljs(script, **kwargs)

	def _boot(self, *, load_desk: bool = True, stale_namespace: bool = False) -> None:
		self._setup_js(HARNESS_PREAMBLE)
		self._setup_js(
			"""
			__require_impl = function (name) {
				if (name !== meta_omnichannel.settings_form.DESK_OAUTH_BUNDLE) {
					throw new Error("unexpected bundle " + name);
				}
				call_python("py_load_desk_helpers");
			};
			root.__require_impl = __require_impl;
			"""
		)
		if stale_namespace:
			self._setup_js(
				"""
				frappe.provide("meta_omnichannel");
				meta_omnichannel.open_inbox = function () {
					window.open("/omnichannel-stale", "_blank");
				};
				"""
			)
		if load_desk:
			self._setup_js(self._desk_src)
		self._setup_js(self._settings_src)

	def test_1_normal_helper_initialization(self):
		self._boot(load_desk=True)
		self.assertTrue(
			self._js(
				"meta_omnichannel.settings_form.helpersReady(meta_omnichannel.facebook_oauth)"
			)
		)
		self.assertEqual(self._js("meta_omnichannel.facebook_oauth.__helpers_version__"), 1)
		self.assertTrue(
			self._js(
				"var live = dukpy.live_url; meta_omnichannel.facebook_oauth.isApprovedMetaLoginUrl(live)",
				live_url=LIVE_LOGIN_URL,
			)
		)

	def test_2_missing_helper_namespace_triggers_require(self):
		self._boot(load_desk=False)
		self.assertFalse(
			self._js(
				"meta_omnichannel.settings_form.helpersReady("
				"meta_omnichannel.settings_form.getFacebookOAuthHelpers())"
			)
		)
		result = self._js(
			"""
			var status = null;
			meta_omnichannel.settings_form.ensureFacebookOAuthHelpers().then(function (oauth) {
				status = meta_omnichannel.settings_form.helpersReady(oauth) ? "ready" : "bad";
			}).catch(function () { status = "err"; });
			status;
			"""
		)
		self.assertEqual(result, "ready")
		self.assertTrue(
			self._js(
				"__logs.some(function (l) {"
				" return l.type === 'require' && l.name === 'omnichannel_desk.bundle.js'; })"
			)
		)

	def test_3_delayed_asset_loading(self):
		self._boot(load_desk=False)
		status = self._js(
			"""
			__require_delay_queue = true;
			root.__require_delay_queue = true;
			var status = "pending";
			meta_omnichannel.settings_form.ensureFacebookOAuthHelpers().then(function () {
				status = "ready";
			}).catch(function () { status = "err"; });
			var mid = status;
			root.__require_delay_queue.resolve();
			[mid, status];
			"""
		)
		self.assertEqual(status, ["pending", "ready"])

	def test_4_stale_namespace_reinitialized_by_bundle(self):
		self._boot(load_desk=False, stale_namespace=True)
		self.assertTrue(self._js("typeof meta_omnichannel.open_inbox === 'function'"))
		self.assertFalse(
			self._js(
				"meta_omnichannel.settings_form.helpersReady("
				"meta_omnichannel.settings_form.getFacebookOAuthHelpers())"
			)
		)
		self._setup_js(
			"meta_omnichannel.settings_form.ensureFacebookOAuthHelpers().then(function () {});"
		)
		self.assertTrue(
			self._js(
				"meta_omnichannel.settings_form.helpersReady(meta_omnichannel.facebook_oauth)"
			)
		)
		self._setup_js("meta_omnichannel.open_inbox();")
		self.assertTrue(
			self._js(
				"__logs.some(function (l) { return l.type === 'open' && l.url === '/omnichannel'; })"
			)
		)

	def test_5_asset_loading_failure(self):
		self._boot(load_desk=False)
		status = self._js(
			"""
			__require_fail = true;
			root.__require_fail = true;
			var status = null;
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				status = r.status;
			});
			status;
			"""
		)
		self.assertEqual(status, "helpers_unavailable")
		self.assertTrue(
			self._js(
				"__msgprints.some(function (m) {"
				" return String(m.message).indexOf('could not be loaded') >= 0; })"
			)
		)
		self.assertEqual(self._js("__rpc_calls.length"), 0)

	def test_6_repeated_connect_clicks_do_not_double_prepare(self):
		self._boot(load_desk=True)
		out = self._js(
			"""
			var live = dukpy.live_url;
			meta_omnichannel.settings_form._resetConnectGateForTests();
			var statuses = [];
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				statuses.push(r.status);
			});
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				statuses.push(r.status);
			});
			var rpc_count = __rpc_calls.length;
			__rpc_calls[0].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: live,
					message: "ok"
				}
			});
			[rpc_count, statuses, __assigns.length];
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out[0], 1)
		# Second click may hit connectBusy ("busy") or prepareInFlight ("already_in_flight").
		self.assertTrue(any(s in ("busy", "already_in_flight") for s in out[1]))
		self.assertIn("prepared", out[1])
		self.assertEqual(out[2], 1)

	def test_7_successful_helper_load_and_one_prepare_rpc(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			var live = dukpy.live_url;
			meta_omnichannel.settings_form._resetConnectGateForTests();
			var result = null;
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				result = r;
			});
			__rpc_calls[0].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: live,
					api_key: "should-strip",
					message: "Continue"
				}
			});
			[
				result.status,
				__rpc_calls.length,
				__rpc_calls[0].method,
				result.decision.navigate,
				result.decision.login_url,
				result.decision.indicator,
				__assigns.length,
				__assigns[0] || null
			];
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out[0], "prepared")
		self.assertEqual(out[1], 1)
		self.assertEqual(out[2], "meta_omnichannel.onboarding.service.begin_meta_connect")
		self.assertTrue(out[3])
		self.assertEqual(out[4], LIVE_LOGIN_URL)
		self.assertEqual(out[5], "green")
		self.assertEqual(out[6], 1)
		self.assertEqual(out[7], LIVE_LOGIN_URL)

	def test_8_invalid_meta_login_url_rejection(self):
		self._boot(load_desk=True)
		out = self._js(
			"""
			meta_omnichannel.settings_form._resetConnectGateForTests();
			var decision = null;
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				decision = r.decision;
			});
			__rpc_calls[0].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: "https://evil.example/v26.0/dialog/oauth"
				}
			});
			[decision.navigate, decision.indicator, __assigns.length];
			"""
		)
		self.assertEqual(out, [False, "red", 0])

	def test_9_open_inbox_behavior(self):
		self._boot(load_desk=True)
		self._setup_js("meta_omnichannel.open_inbox();")
		self.assertTrue(
			self._js(
				"__logs.filter(function (l) { return l.type === 'open'; })"
				".slice(-1)[0].url === '/omnichannel'"
			)
		)

	def test_10_oauth_response_handling_legacy_mode(self):
		self._boot(load_desk=True)
		out = self._js(
			"""
			var live = dukpy.live_url;
			var d = meta_omnichannel.facebook_oauth.interpretPrepareResponse({
				ok: false,
				erpnext_return_ready: false,
				flow_mode: "legacy",
				error_code: "legacy_flow_mode",
				login_url: live
			});
			[d.navigate, d.indicator, d.title.indexOf("ERPNext Return") >= 0];
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out, [False, "orange", True])

	def test_idempotent_helper_reinit_preserves_inflight(self):
		self._boot(load_desk=True)
		self._setup_js("meta_omnichannel.facebook_oauth.setPrepareInFlight(true);")
		self._setup_js(self._desk_src)
		self.assertTrue(self._js("meta_omnichannel.facebook_oauth.isPrepareInFlight()"))

	def test_timeout_1_successful_load_before_timeout(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			var status = null;
			meta_omnichannel.settings_form.ensureFacebookOAuthHelpers({ timeoutMs: 50 }).then(function () {
				status = "ready";
			}).catch(function () { status = "err"; });
			[status, __activeTimerCount()];
			"""
		)
		self.assertEqual(out[0], "ready")
		self.assertEqual(out[1], 0)

	def test_timeout_2_require_rejection(self):
		self._boot(load_desk=False)
		status = self._js(
			"""
			root.__require_fail = true;
			var status = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 50 }).then(function (r) {
				status = r.status;
			});
			[status, meta_omnichannel.settings_form._getConnectBusyForTests(), __rpc_calls.length];
			"""
		)
		self.assertEqual(status[0], "helpers_unavailable")
		self.assertFalse(status[1])
		self.assertEqual(status[2], 0)

	def test_timeout_3_never_settling_require_times_out(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			root.__require_never_settle = true;
			var status = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 10 }).then(function (r) {
				status = r.status;
			});
			var before = status;
			var busy_before = meta_omnichannel.settings_form._getConnectBusyForTests();
			__advanceTimers(10);
			[before, busy_before, status, meta_omnichannel.settings_form._getConnectBusyForTests(), __rpc_calls.length];
			"""
		)
		self.assertIsNone(out[0])
		self.assertTrue(out[1])
		self.assertEqual(out[2], "helpers_timeout")
		self.assertFalse(out[3])
		self.assertEqual(out[4], 0)

	def test_timeout_4_releases_connect_busy(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			root.__require_never_settle = true;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 5 });
			__advanceTimers(5);
			meta_omnichannel.settings_form._getConnectBusyForTests();
			"""
		)
		self.assertFalse(out)

	def test_timeout_5_retry_after_timeout_succeeds(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			var live = dukpy.live_url;
			root.__require_never_settle = true;
			var first = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 5 }).then(function (r) {
				first = r.status;
			});
			__advanceTimers(5);
			root.__require_never_settle = false;
			root.__require_pending = null;
			var second = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 50 }).then(function (r) {
				second = r.status;
			});
			__rpc_calls[0].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: live,
					message: "ok"
				}
			});
			[first, second, __rpc_calls.length];
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out[0], "helpers_timeout")
		self.assertEqual(out[1], "prepared")
		self.assertEqual(out[2], 1)

	def test_timeout_6_late_resolution_after_timeout_does_not_rpc(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			root.__require_never_settle = true;
			var first = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 5 }).then(function (r) {
				first = r.status;
			});
			__advanceTimers(5);
			var busy_after_timeout = meta_omnichannel.settings_form._getConnectBusyForTests();
			root.__require_pending.resolve();
			[
				first,
				busy_after_timeout,
				meta_omnichannel.settings_form._getConnectBusyForTests(),
				__rpc_calls.length,
				meta_omnichannel.settings_form.helpersReady(meta_omnichannel.facebook_oauth)
			];
			"""
		)
		self.assertEqual(out[0], "helpers_timeout")
		self.assertFalse(out[1])
		self.assertFalse(out[2])
		self.assertEqual(out[3], 0)
		self.assertTrue(out[4])

	def test_timeout_7_late_resolution_during_newer_attempt(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			var live = dukpy.live_url;
			root.__require_never_settle = true;
			var first = null;
			var second = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 5 }).then(function (r) {
				first = r.status;
			});
			__advanceTimers(5);
			var pending_from_first = root.__require_pending;
			root.__require_never_settle = true;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 50 }).then(function (r) {
				second = r.status;
			});
			var pending_from_second = root.__require_pending;
			pending_from_first.resolve();
			var rpc_after_late_first = __rpc_calls.length;
			pending_from_second.resolve();
			__rpc_calls[0].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: live,
					message: "ok"
				}
			});
			[first, second, rpc_after_late_first, __rpc_calls.length];
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out[0], "helpers_timeout")
		self.assertEqual(out[1], "prepared")
		self.assertEqual(out[2], 0)
		self.assertEqual(out[3], 1)

	def test_timeout_8_late_rejection_after_timeout(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			root.__require_never_settle = true;
			var first = null;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 5 }).then(function (r) {
				first = r.status;
			});
			__advanceTimers(5);
			root.__require_pending.reject(new Error("late_fail"));
			[first, meta_omnichannel.settings_form._getConnectBusyForTests(), __rpc_calls.length];
			"""
		)
		self.assertEqual(out[0], "helpers_timeout")
		self.assertFalse(out[1])
		self.assertEqual(out[2], 0)

	def test_timeout_9_repeated_clicks_during_loading(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			root.__require_never_settle = true;
			var statuses = [];
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 20 }).then(function (r) {
				statuses.push(r.status);
			});
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 20 }).then(function (r) {
				statuses.push(r.status);
			});
			__advanceTimers(20);
			[statuses, __rpc_calls.length];
			"""
		)
		self.assertIn("busy", out[0])
		self.assertIn("helpers_timeout", out[0])
		self.assertEqual(out[1], 0)

	def test_timeout_10_one_prepare_rpc_after_successful_retry(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			var live = dukpy.live_url;
			root.__require_never_settle = true;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 5 }).then(function () {});
			__advanceTimers(5);
			root.__require_never_settle = false;
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 50 }).then(function () {});
			__rpc_calls[0].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: live
				}
			});
			__rpc_calls.length;
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out, 1)

	def test_timeout_11_timer_cleanup_after_success_and_failure(self):
		self._boot(load_desk=False)
		out = self._js(
			"""
			meta_omnichannel.settings_form.ensureFacebookOAuthHelpers({ timeoutMs: 50 }).then(function () {});
			var after_success = __activeTimerCount();
			root.__require_never_settle = true;
			meta_omnichannel.settings_form._resetConnectGateForTests();
			// Clear helpers to force another load.
			meta_omnichannel.facebook_oauth = {};
			meta_omnichannel.settings_form.runConnectMetaAccount({ timeoutMs: 8 }).then(function () {});
			var during = __activeTimerCount();
			__advanceTimers(8);
			var after_timeout = __activeTimerCount();
			[after_success, during, after_timeout];
			"""
		)
		self.assertEqual(out[0], 0)
		self.assertGreaterEqual(out[1], 1)
		self.assertEqual(out[2], 0)

	def test_timeout_12_invalid_meta_login_url_rejection(self):
		self.test_8_invalid_meta_login_url_rejection()

	def test_timeout_13_prepare_rpc_failure_and_retry(self):
		self._boot(load_desk=True)
		out = self._js(
			"""
			var live = dukpy.live_url;
			meta_omnichannel.settings_form._resetConnectGateForTests();
			var first = null;
			var second = null;
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				first = r.status;
			});
			__rpc_calls[0].error();
			meta_omnichannel.settings_form.runConnectMetaAccount().then(function (r) {
				second = r.status;
			});
			__rpc_calls[1].callback({
				message: {
					ok: true,
					erpnext_return_ready: true,
					flow_mode: "erpnext_return",
					login_url: live
				}
			});
			[first, second, __rpc_calls.length, meta_omnichannel.settings_form._getConnectBusyForTests()];
			""",
			live_url=LIVE_LOGIN_URL,
		)
		self.assertEqual(out[0], "rpc_error")
		self.assertEqual(out[1], "prepared")
		self.assertEqual(out[2], 2)
		self.assertFalse(out[3])

	def test_timeout_14_open_inbox_behavior(self):
		self.test_9_open_inbox_behavior()


class TestFacebookOAuthDeskAssetSourceContracts(unittest.TestCase):
	def test_hooks_use_versioned_bundle_not_long_cached_path(self):
		hooks = HOOKS_PY.read_text(encoding="utf-8")
		self.assertIn('app_include_js = "omnichannel_desk.bundle.js"', hooks)
		self.assertNotIn(
			'app_include_js = "/assets/meta_omnichannel/js/omnichannel_desk.js"',
			hooks,
		)

	def test_bundle_imports_shared_implementation(self):
		src = BUNDLE_JS.read_text(encoding="utf-8")
		self.assertIn('import "./omnichannel_desk"', src)
		self.assertNotIn("interpretPrepareResponse", src)

	def test_settings_requires_bundle_and_gates_connect(self):
		src = SETTINGS_JS.read_text(encoding="utf-8")
		self.assertIn("omnichannel_desk.bundle.js", src)
		self.assertIn("ensureFacebookOAuthHelpers", src)
		self.assertIn("runConnectMetaAccount", src)
		self.assertIn("frappe.require", src)
		self.assertIn("helpers_unavailable", src)
		self.assertIn("helpers_asset_load_timeout", src)
		self.assertIn("ASSET_LOAD_TIMEOUT_MS", src)
		self.assertIn("begin_meta_connect", src)
		self.assertNotIn("/assets/meta_omnichannel/js/omnichannel_desk.js", src)

	def test_settings_registers_three_connect_buttons(self):
		src = SETTINGS_JS.read_text(encoding="utf-8")
		self.assertIn('__("Connect Facebook")', src)
		self.assertIn('__("Connect Instagram")', src)
		self.assertIn('__("Connect WhatsApp")', src)
		self.assertIn('__("Connect")', src)
		self.assertNotIn('__("Connect Meta Account")', src)
		# Facebook alone reuses the existing OAuth entrypoint.
		self.assertIn(
			'__("Connect Facebook"),\n\t\t\t() => {\n\t\t\t\tmeta_omnichannel.settings_form.runConnectMetaAccount();',
			src,
		)
		self.assertIn("showConnectionComingSoon", src)
		self.assertIn("Connection setup coming soon.", src)
		self.assertIn("runConnectInstagramAccount", src)
		self.assertIn("begin_instagram_connect", src)
		self.assertIn("runConnectWhatsAppAccount", src)
		self.assertIn("begin_whatsapp_connect", src)
		# Instagram and WhatsApp each use dedicated entrypoints (not Facebook OAuth).
		instagram_block = src.split('__("Connect Instagram")', 1)[1].split(
			'__("Connect WhatsApp")', 1
		)[0]
		whatsapp_block = src.split('__("Connect WhatsApp")', 1)[1].split(
			'__("Rotate Inbound Notification Secret")', 1
		)[0]
		self.assertIn("runConnectInstagramAccount", instagram_block)
		self.assertNotIn("runConnectMetaAccount", instagram_block)
		self.assertNotIn("begin_meta_connect", instagram_block)
		self.assertNotIn("runConnectMetaAccount", whatsapp_block)
		self.assertNotIn("begin_meta_connect", whatsapp_block)
		self.assertNotIn("runConnectInstagramAccount", whatsapp_block)
		self.assertIn("runConnectWhatsAppAccount", whatsapp_block)
		self.assertNotIn("showConnectionComingSoon", whatsapp_block)
		# Preserve existing admin actions.
		self.assertIn('__("Open Inbox")', src)
		self.assertIn('__("Test Connection")', src)
		self.assertIn('__("Rotate Inbound Notification Secret")', src)
		self.assertIn("Omnichannel Administrator", src)

	def test_desk_helpers_are_idempotent(self):
		src = DESK_JS.read_text(encoding="utf-8")
		self.assertIn("__helpers_version__", src)
		self.assertIn("HELPERS_VERSION", src)


if __name__ == "__main__":
	unittest.main()
