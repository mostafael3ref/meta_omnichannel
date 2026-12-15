// Copyright (c) 2026, Meta Omnichannel and contributors
// License: MIT. See license.txt

frappe.provide("meta_omnichannel");
frappe.provide("meta_omnichannel.settings_form");

(function (sf) {
	"use strict";

	// Logical bundle name — Frappe resolves to the content-hashed dist path.
	sf.DESK_OAUTH_BUNDLE = "omnichannel_desk.bundle.js";
	// Bound pending frappe.require() which may never settle on network failure (Frappe v15).
	sf.ASSET_LOAD_TIMEOUT_MS = 15000;

	var ensureInFlight = null;
	var connectBusy = false;
	var activeConnectToken = null;

	sf.helpersReady = function (oauth) {
		return !!(
			oauth &&
			typeof oauth.interpretPrepareResponse === "function" &&
			typeof oauth.isPrepareInFlight === "function" &&
			typeof oauth.setPrepareInFlight === "function" &&
			typeof oauth.isApprovedMetaLoginUrl === "function"
		);
	};

	sf.getFacebookOAuthHelpers = function () {
		var root = window.meta_omnichannel;
		return (root && root.facebook_oauth) || null;
	};

	/**
	 * Ensure Desk OAuth helpers are present. Loads the versioned bundle via
	 * frappe.require when app_include did not initialize them (or left a stale
	 * namespace without helpers).
	 *
	 * Frappe v15 note: frappe.require() returns a Promise that resolves on
	 * success but may never settle if the asset fetch hangs/fails. This wrapper
	 * applies a bounded timeout so callers can retry. A late require completion
	 * after timeout is ignored for the timed-out attempt (helpers may still
	 * become available for a later click).
	 */
	sf.ensureFacebookOAuthHelpers = function (opts) {
		opts = opts || {};
		var timeoutMs =
			typeof opts.timeoutMs === "number" ? opts.timeoutMs : sf.ASSET_LOAD_TIMEOUT_MS;

		var existing = sf.getFacebookOAuthHelpers();
		if (sf.helpersReady(existing)) {
			return Promise.resolve(existing);
		}
		if (ensureInFlight) {
			return ensureInFlight;
		}

		var pending = new Promise(function (resolve, reject) {
			var settled = false;
			var timer = null;

			var clearTimer = function () {
				if (timer != null) {
					clearTimeout(timer);
					timer = null;
				}
			};

			var releasePending = function () {
				if (ensureInFlight === pending) {
					ensureInFlight = null;
				}
			};

			var finishOk = function () {
				if (settled) {
					// Late completion after timeout/reject: do not resolve this
					// attempt or touch a newer attempt's busy/ensure state.
					return;
				}
				clearTimer();
				var oauth = sf.getFacebookOAuthHelpers();
				if (sf.helpersReady(oauth)) {
					settled = true;
					releasePending();
					resolve(oauth);
					return;
				}
				settled = true;
				releasePending();
				reject(new Error("helpers_missing_after_load"));
			};

			var finishErr = function (err) {
				if (settled) {
					// Late rejection after timeout: swallow to avoid unhandled rejection.
					return;
				}
				clearTimer();
				settled = true;
				releasePending();
				reject(err || new Error("helpers_asset_load_failed"));
			};

			timer = setTimeout(function () {
				if (settled) {
					return;
				}
				settled = true;
				timer = null;
				releasePending();
				reject(new Error("helpers_asset_load_timeout"));
			}, timeoutMs);

			try {
				var req = frappe.require(sf.DESK_OAUTH_BUNDLE);
				if (req && typeof req.then === "function") {
					req
						.then(function () {
							finishOk();
						})
						.catch(function (err) {
							finishErr(err);
						});
				} else if (typeof frappe.require === "function") {
					frappe.require(sf.DESK_OAUTH_BUNDLE, function () {
						finishOk();
					});
				} else {
					finishErr(new Error("frappe_require_unavailable"));
				}
			} catch (e) {
				finishErr(e);
			}
		});

		ensureInFlight = pending;
		return pending;
	};

	sf._resetConnectGateForTests = function () {
		connectBusy = false;
		ensureInFlight = null;
		activeConnectToken = null;
	};

	sf._getConnectBusyForTests = function () {
		return connectBusy === true;
	};

	sf._getEnsureInFlightForTests = function () {
		return ensureInFlight;
	};

	sf.runConnectMetaAccount = function (opts) {
		opts = opts || {};
		var ready = sf.getFacebookOAuthHelpers();
		if (sf.helpersReady(ready) && ready.isPrepareInFlight()) {
			frappe.show_alert({
				message: __("Facebook authorization prepare is already in progress."),
				indicator: "orange",
			});
			return Promise.resolve({ status: "already_in_flight" });
		}
		if (connectBusy) {
			frappe.show_alert({
				message: __("Facebook authorization prepare is already in progress."),
				indicator: "orange",
			});
			return Promise.resolve({ status: "busy" });
		}

		connectBusy = true;
		var connectToken = {};
		activeConnectToken = connectToken;

		return sf
			.ensureFacebookOAuthHelpers({ timeoutMs: opts.timeoutMs })
			.then(function (oauth) {
				// Timed-out attempts never reach here. If a newer click replaced
				// the token, do not start prepare for the stale chain.
				if (activeConnectToken !== connectToken) {
					return { status: "superseded" };
				}
				if (oauth.isPrepareInFlight()) {
					frappe.show_alert({
						message: __("Facebook authorization prepare is already in progress."),
						indicator: "orange",
					});
					return { status: "already_in_flight" };
				}

				oauth.setPrepareInFlight(true);
				return new Promise(function (resolve) {
					frappe.call({
						method: "meta_omnichannel.onboarding.service.begin_meta_connect",
						freeze: true,
						freeze_message: __("Preparing Facebook authorization..."),
						callback: function (r) {
							oauth.setPrepareInFlight(false);
							var payload = (r && r.message) || {};
							// Never surface secrets if a future payload includes them.
							if (payload.api_key || payload.connector_api_key) {
								delete payload.api_key;
								delete payload.connector_api_key;
							}
							var decision = oauth.interpretPrepareResponse(payload);
							frappe.msgprint({
								title: decision.title,
								indicator: decision.indicator,
								message: frappe.utils.escape_html(decision.message),
							});
							if (decision.navigate && decision.login_url) {
								// Full navigation so Meta redirect can return to this site.
								window.location.assign(decision.login_url);
							}
							resolve({ status: "prepared", decision: decision, payload: payload });
						},
						error: function () {
							oauth.setPrepareInFlight(false);
							frappe.msgprint({
								title: __("Facebook Authorization"),
								indicator: "red",
								message: __("Could not prepare Facebook authorization."),
							});
							resolve({ status: "rpc_error" });
						},
					});
				});
			})
			.catch(function (err) {
				var timedOut =
					err &&
					(err.message === "helpers_asset_load_timeout" ||
						String(err.message || err).indexOf("helpers_asset_load_timeout") >= 0);
				frappe.msgprint({
					title: __("Facebook Authorization"),
					indicator: "red",
					message: timedOut
						? __(
								"Facebook OAuth Desk helpers timed out while loading. Click Connect Facebook again to retry. If this continues, rebuild meta_omnichannel assets (bench build --app meta_omnichannel)."
						  )
						: __(
								"Facebook OAuth Desk helpers could not be loaded. Hard-reload Desk, then try again. If this continues, rebuild meta_omnichannel assets (bench build --app meta_omnichannel)."
						  ),
				});
				return {
					status: timedOut ? "helpers_timeout" : "helpers_unavailable",
				};
			})
			.finally(function () {
				// Only the active attempt may clear the gate (late/stale chains no-op).
				if (activeConnectToken === connectToken) {
					connectBusy = false;
					activeConnectToken = null;
				}
			});
	};

	sf.showConnectionComingSoon = function (channelLabel) {
		frappe.msgprint({
			title: __(channelLabel),
			indicator: "blue",
			message: __("Connection setup coming soon."),
		});
	};
})(meta_omnichannel.settings_form);

frappe.ui.form.on("Omnichannel Settings", {
	refresh(frm) {
		const can_admin =
			frappe.user.has_role("System Manager") ||
			frappe.user.has_role("Omnichannel Administrator");

		if (!can_admin) {
			return;
		}

		frm.add_custom_button(__("Open Inbox"), () => {
			if (window.meta_omnichannel && typeof meta_omnichannel.open_inbox === "function") {
				meta_omnichannel.open_inbox();
				return;
			}
			window.open("/omnichannel", "_blank");
		});

		frm.add_custom_button(__("Test Connection"), () => {
			frappe.call({
				method: "meta_omnichannel.api.connector.test_connector_connection",
				freeze: true,
				freeze_message: __("Testing connector connection..."),
				callback(r) {
					frm.reload_doc();
					const message =
						(r && r.message && r.message.message) || __("Connection test finished");
					frappe.show_alert({
						message,
						indicator: r && r.message && r.message.ok ? "green" : "red",
					});
				},
			});
		});

		const connect_group = __("Connect");

		frm.add_custom_button(
			__("Connect Facebook"),
			() => {
				meta_omnichannel.settings_form.runConnectMetaAccount();
			},
			connect_group
		);

		frm.add_custom_button(
			__("Connect Instagram"),
			() => {
				meta_omnichannel.settings_form.showConnectionComingSoon("Connect Instagram");
			},
			connect_group
		);

		frm.add_custom_button(
			__("Connect WhatsApp"),
			() => {
				meta_omnichannel.settings_form.showConnectionComingSoon("Connect WhatsApp");
			},
			connect_group
		);

		frm.add_custom_button(__("Rotate Inbound Notification Secret"), () => {
			frappe.confirm(
				__(
					"Generate a new inbound HMAC secret? The previous secret will stop working immediately. Copy the new value into the Meta Connector for this tenant."
				),
				() => {
					frappe.call({
						method: "meta_omnichannel.facebook_messenger.api.rotate_inbound_notification_secret",
						freeze: true,
						freeze_message: __("Generating secret..."),
						callback(r) {
							frm.reload_doc();
							const secret = r && r.message && r.message.secret;
							if (!secret) {
								frappe.msgprint({
									title: __("Inbound Secret"),
									indicator: "red",
									message: __("Could not generate inbound notification secret."),
								});
								return;
							}
							frappe.msgprint({
								title: __("Inbound Notification Secret"),
								indicator: "green",
								message: __(
									"Store this secret on the Meta Connector now. It will not be shown again:<br><br><code>{0}</code>",
									[frappe.utils.escape_html(secret)]
								),
							});
						},
					});
				}
			);
		});
	},
});
