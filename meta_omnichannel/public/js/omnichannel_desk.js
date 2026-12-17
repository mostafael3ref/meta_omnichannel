// Desk helpers for Omnichannel (inbox shortcut + Facebook OAuth prepare UX)
frappe.provide("meta_omnichannel");
frappe.provide("meta_omnichannel.facebook_oauth");

meta_omnichannel.open_inbox = function () {
	window.open("/omnichannel", "_blank");
};

(function (ns) {
	"use strict";

	// Idempotent init: safe if app_include and frappe.require both execute the bundle.
	var HELPERS_VERSION = 1;
	if (
		ns.__helpers_version__ === HELPERS_VERSION &&
		typeof ns.interpretPrepareResponse === "function" &&
		typeof ns.isPrepareInFlight === "function" &&
		typeof ns.setPrepareInFlight === "function" &&
		typeof ns.isApprovedMetaLoginUrl === "function"
	) {
		return;
	}

	// Keep host allowlist + path rules in sync with
	// meta_omnichannel.facebook_messenger.oauth.is_approved_meta_login_url
	var APPROVED_META_LOGIN_HOSTS = {
		"www.facebook.com": true,
		"facebook.com": true,
		"m.facebook.com": true,
		"mbasic.facebook.com": true,
	};
	// Confirmed Connector format: /v26.0/dialog/oauth (version optional for Graph bumps).
	var META_OAUTH_DIALOG_PATH = /^(\/v\d+(?:\.\d+)?)?\/dialog\/oauth\/?$/i;
	var FLOW_MODE_ERPNEXT_RETURN = "erpnext_return";

	var prepareInFlight = false;

	ns.isApprovedMetaLoginUrl = function (url) {
		if (!url || typeof url !== "string") {
			return false;
		}
		var text = url.trim();
		if (!text || text.length > 2048) {
			return false;
		}
		var parsed;
		try {
			parsed = new URL(text);
		} catch (e) {
			return false;
		}
		if ((parsed.protocol || "").toLowerCase() !== "https:") {
			return false;
		}
		if (parsed.username || parsed.password) {
			return false;
		}
		var host = (parsed.hostname || "").toLowerCase().replace(/\.$/, "");
		if (!APPROVED_META_LOGIN_HOSTS[host]) {
			return false;
		}
		var path = parsed.pathname || "";
		return META_OAUTH_DIALOG_PATH.test(path);
	};

	ns.shouldNavigateToLogin = function (payload) {
		if (!payload || typeof payload !== "object") {
			return false;
		}
		if (payload.erpnext_return_ready !== true) {
			return false;
		}
		if (payload.ok !== true) {
			return false;
		}
		var flow = String(payload.flow_mode || "")
			.trim()
			.toLowerCase();
		// Exact match only — missing/unknown/legacy must not navigate.
		if (flow !== FLOW_MODE_ERPNEXT_RETURN) {
			return false;
		}
		return ns.isApprovedMetaLoginUrl(payload.login_url);
	};

	ns.isPrepareInFlight = function () {
		return prepareInFlight === true;
	};

	ns.setPrepareInFlight = function (value) {
		prepareInFlight = value === true;
	};

	/**
	 * Handle begin_meta_connect response. Returns a decision object for tests:
	 * { navigate: bool, login_url: string|null, indicator, title, message }
	 */
	ns.interpretPrepareResponse = function (payload) {
		payload = payload || {};
		var message =
			payload.message ||
			payload.error ||
			__("Facebook authorization prepare finished");
		var flow = String(payload.flow_mode || "")
			.trim()
			.toLowerCase();

		if (
			payload.erpnext_return_ready !== true ||
			payload.ok !== true ||
			flow !== FLOW_MODE_ERPNEXT_RETURN
		) {
			var title = __("Facebook Authorization");
			if (flow === "legacy" || payload.error_code === "legacy_flow_mode") {
				title = __("ERPNext Return Not Enabled");
				message =
					payload.error ||
					__(
						"Facebook OAuth is running in legacy mode. Enable erpnext_return on the Connector and register this site's return URL before connecting from ERPNext."
					);
			} else if (flow && flow !== FLOW_MODE_ERPNEXT_RETURN) {
				title = __("ERPNext Return Not Enabled");
				message =
					payload.error ||
					__(
						"Unsupported Facebook OAuth flow mode. ERPNext return requires flow_mode=erpnext_return."
					);
			}
			return {
				navigate: false,
				login_url: null,
				indicator: "orange",
				title: title,
				message: message,
				page_connection_status: payload.page_connection_status || "not_connected",
			};
		}

		if (!ns.isApprovedMetaLoginUrl(payload.login_url)) {
			return {
				navigate: false,
				login_url: null,
				indicator: "red",
				title: __("Facebook Authorization"),
				message: __(
					"The Connector returned an invalid Facebook login URL. Navigation was blocked."
				),
				page_connection_status: payload.page_connection_status || "not_connected",
			};
		}

		return {
			navigate: true,
			login_url: String(payload.login_url).trim(),
			indicator: "green",
			title: __("Facebook Authorization"),
			message:
				payload.message ||
				__(
					"Continue in Facebook to authorize. You will return to this site afterward. A Facebook Page is not connected in this step."
				),
			page_connection_status: payload.page_connection_status || "not_connected",
		};
	};

	ns.__helpers_version__ = HELPERS_VERSION;
})(meta_omnichannel.facebook_oauth);

frappe.provide("meta_omnichannel.instagram_oauth");

(function (ns) {
	"use strict";

	var HELPERS_VERSION = 1;
	if (
		ns.__helpers_version__ === HELPERS_VERSION &&
		typeof ns.interpretPrepareResponse === "function" &&
		typeof ns.isPrepareInFlight === "function" &&
		typeof ns.setPrepareInFlight === "function" &&
		typeof ns.isApprovedInstagramLoginUrl === "function"
	) {
		return;
	}

	// Keep host allowlist + path rules in sync with
	// meta_omnichannel.instagram.oauth.is_approved_instagram_login_url
	var APPROVED_META_LOGIN_HOSTS = {
		"www.facebook.com": true,
		"facebook.com": true,
		"m.facebook.com": true,
		"mbasic.facebook.com": true,
	};
	var APPROVED_INSTAGRAM_LOGIN_HOSTS = {
		"www.instagram.com": true,
		"instagram.com": true,
	};
	var META_OAUTH_DIALOG_PATH = /^(\/v\d+(?:\.\d+)?)?\/dialog\/oauth\/?$/i;
	var INSTAGRAM_OAUTH_AUTHORIZE_PATH = /^\/oauth\/authorize\/?$/i;
	var FLOW_MODE_ERPNEXT_RETURN = "erpnext_return";
	var prepareInFlight = false;

	ns.isApprovedInstagramLoginUrl = function (url) {
		if (!url || typeof url !== "string") {
			return false;
		}
		var text = url.trim();
		if (!text || text.length > 2048) {
			return false;
		}
		var parsed;
		try {
			parsed = new URL(text);
		} catch (e) {
			return false;
		}
		if ((parsed.protocol || "").toLowerCase() !== "https:") {
			return false;
		}
		if (parsed.username || parsed.password) {
			return false;
		}
		var host = (parsed.hostname || "").toLowerCase().replace(/\.$/, "");
		var path = parsed.pathname || "";
		if (APPROVED_META_LOGIN_HOSTS[host] && META_OAUTH_DIALOG_PATH.test(path)) {
			return true;
		}
		if (APPROVED_INSTAGRAM_LOGIN_HOSTS[host] && INSTAGRAM_OAUTH_AUTHORIZE_PATH.test(path)) {
			return true;
		}
		return false;
	};

	ns.shouldNavigateToLogin = function (payload) {
		if (!payload || typeof payload !== "object") {
			return false;
		}
		if (payload.erpnext_return_ready !== true) {
			return false;
		}
		if (payload.ok !== true) {
			return false;
		}
		var flow = String(payload.flow_mode || "")
			.trim()
			.toLowerCase();
		if (flow !== FLOW_MODE_ERPNEXT_RETURN) {
			return false;
		}
		return ns.isApprovedInstagramLoginUrl(payload.login_url);
	};

	ns.isPrepareInFlight = function () {
		return prepareInFlight === true;
	};

	ns.setPrepareInFlight = function (value) {
		prepareInFlight = value === true;
	};

	ns.interpretPrepareResponse = function (payload) {
		payload = payload || {};
		var message =
			payload.message ||
			payload.error ||
			__("Instagram authorization prepare finished");
		var flow = String(payload.flow_mode || "")
			.trim()
			.toLowerCase();

		if (
			payload.erpnext_return_ready !== true ||
			payload.ok !== true ||
			flow !== FLOW_MODE_ERPNEXT_RETURN
		) {
			var title = __("Instagram Authorization");
			if (flow === "legacy" || payload.error_code === "legacy_flow_mode") {
				title = __("ERPNext Return Not Enabled");
				message =
					payload.error ||
					__(
						"Instagram OAuth is running in legacy mode. Enable ENABLE_INSTAGRAM_OAUTH_ERPNEXT_RETURN on the Connector and register this site's return URL before connecting from ERPNext."
					);
			} else if (flow && flow !== FLOW_MODE_ERPNEXT_RETURN) {
				title = __("ERPNext Return Not Enabled");
				message =
					payload.error ||
					__(
						"Unsupported Instagram OAuth flow mode. ERPNext return requires flow_mode=erpnext_return."
					);
			}
			return {
				navigate: false,
				login_url: null,
				indicator: "orange",
				title: title,
				message: message,
				account_connection_status: payload.account_connection_status || "not_connected",
			};
		}

		if (!ns.isApprovedInstagramLoginUrl(payload.login_url)) {
			return {
				navigate: false,
				login_url: null,
				indicator: "red",
				title: __("Instagram Authorization"),
				message: __(
					"The Connector returned an invalid Instagram login URL. Navigation was blocked."
				),
				account_connection_status: payload.account_connection_status || "not_connected",
			};
		}

		return {
			navigate: true,
			login_url: String(payload.login_url).trim(),
			indicator: "green",
			title: __("Instagram Authorization"),
			message:
				payload.message ||
				__(
					"Continue with Meta Unified Login. You will return to this site afterward to select an Instagram account. Messaging delivery is not verified in this step."
				),
			account_connection_status: payload.account_connection_status || "not_connected",
		};
	};

	ns.__helpers_version__ = HELPERS_VERSION;
})(meta_omnichannel.instagram_oauth);

frappe.provide("meta_omnichannel.whatsapp_signup");

(function (ns) {
	"use strict";

	var HELPERS_VERSION = 1;
	if (
		ns.__helpers_version__ === HELPERS_VERSION &&
		typeof ns.interpretPrepareResponse === "function" &&
		typeof ns.isPrepareInFlight === "function" &&
		typeof ns.setPrepareInFlight === "function" &&
		typeof ns.isApprovedWhatsAppLauncherUrl === "function"
	) {
		return;
	}

	// Keep host allowlist + path rules in sync with
	// meta_omnichannel.whatsapp.commercial_oauth.is_approved_whatsapp_launcher_url
	var APPROVED_LAUNCHER_HOSTS = {
		"connect.tarteebagency.com": true,
	};
	var LAUNCHER_PATH = /^\/api\/whatsapp\/commercial\/signup\/launcher\/?$/i;
	var prepareInFlight = false;

	ns.isApprovedWhatsAppLauncherUrl = function (url) {
		if (!url || typeof url !== "string") {
			return false;
		}
		var text = url.trim();
		if (!text || text.length > 2048) {
			return false;
		}
		var parsed;
		try {
			parsed = new URL(text);
		} catch (e) {
			return false;
		}
		if ((parsed.protocol || "").toLowerCase() !== "https:") {
			return false;
		}
		if (parsed.username || parsed.password) {
			return false;
		}
		var host = (parsed.hostname || "").toLowerCase().replace(/\.$/, "");
		if (!APPROVED_LAUNCHER_HOSTS[host]) {
			return false;
		}
		var path = parsed.pathname || "";
		if (!LAUNCHER_PATH.test(path)) {
			return false;
		}
		return String(parsed.search || "").toLowerCase().indexOf("ticket=") >= 0;
	};

	ns.shouldNavigateToLauncher = function (payload) {
		if (!payload || typeof payload !== "object") {
			return false;
		}
		if (payload.erpnext_return_ready !== true) {
			return false;
		}
		if (payload.ok !== true) {
			return false;
		}
		return ns.isApprovedWhatsAppLauncherUrl(payload.launcher_url);
	};

	ns.isPrepareInFlight = function () {
		return prepareInFlight === true;
	};

	ns.setPrepareInFlight = function (value) {
		prepareInFlight = value === true;
	};

	ns.interpretPrepareResponse = function (payload) {
		payload = payload || {};
		var message =
			payload.message ||
			payload.error ||
			__("WhatsApp signup prepare finished");

		if (payload.error_code === "feature_not_enabled") {
			return {
				navigate: false,
				launcher_url: null,
				indicator: "orange",
				title: __("WhatsApp Commercial Signup Not Enabled"),
				message:
					payload.error ||
					__(
						"WhatsApp commercial Embedded Signup is not enabled on the Connector (ENABLE_WHATSAPP_COMMERCIAL_SIGNUP). Existing Facebook and Instagram features are unchanged."
					),
			};
		}

		if (payload.error_code === "tenant_ineligible") {
			return {
				navigate: false,
				launcher_url: null,
				indicator: "orange",
				title: __("WhatsApp Signup Unavailable"),
				message:
					payload.error ||
					__("This tenant is not eligible for WhatsApp commercial signup."),
			};
		}

		if (payload.erpnext_return_ready !== true || payload.ok !== true) {
			return {
				navigate: false,
				launcher_url: null,
				indicator: "orange",
				title: __("WhatsApp Authorization"),
				message: message,
			};
		}

		if (!ns.isApprovedWhatsAppLauncherUrl(payload.launcher_url)) {
			return {
				navigate: false,
				launcher_url: null,
				indicator: "red",
				title: __("WhatsApp Authorization"),
				message: __(
					"The Connector returned an invalid WhatsApp launcher URL. Navigation was blocked."
				),
			};
		}

		return {
			navigate: true,
			launcher_url: String(payload.launcher_url).trim(),
			indicator: "green",
			title: __("WhatsApp Authorization"),
			message:
				payload.message ||
				__(
					"Continue in the secure Connector launcher. You will return to this site afterward to select a phone number. Messaging delivery is not verified in this step."
				),
		};
	};

	ns.openLauncher = function (launcherUrl) {
		var url = String(launcherUrl || "").trim();
		if (!ns.isApprovedWhatsAppLauncherUrl(url)) {
			return { opened: false, mode: "blocked" };
		}
		var win = null;
		try {
			win = window.open(url, "wa_commercial_signup_launcher", "noopener,noreferrer");
		} catch (e) {
			win = null;
		}
		if (win) {
			return { opened: true, mode: "popup", window: win };
		}
		window.location.assign(url);
		return { opened: true, mode: "navigate" };
	};

	ns.__helpers_version__ = HELPERS_VERSION;
})(meta_omnichannel.whatsapp_signup);
