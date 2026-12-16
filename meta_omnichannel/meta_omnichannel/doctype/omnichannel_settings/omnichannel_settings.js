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
					var args = {};
					if (opts.page_id) {
						args.page_id = String(opts.page_id);
					}
					frappe.call({
						method: "meta_omnichannel.onboarding.service.begin_meta_connect",
						args: args,
						freeze: true,
						freeze_message: opts.page_id
							? __("Preparing Facebook reconnect...")
							: __("Preparing Facebook authorization..."),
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

	sf.escape = function (value) {
		return frappe.utils.escape_html(value == null ? "" : String(value));
	};

	sf.formatUnix = function (value) {
		if (value == null || value === "") {
			return __("Unknown");
		}
		var sec = Number(value);
		if (!isFinite(sec) || sec <= 0) {
			return __("Unknown");
		}
		if (sec > 1e12) {
			sec = Math.floor(sec / 1000);
		}
		try {
			return frappe.datetime.str_to_user(
				frappe.datetime.unix_to_datetime
					? frappe.datetime.unix_to_datetime(sec)
					: new Date(sec * 1000).toISOString().slice(0, 19).replace("T", " ")
			);
		} catch (e) {
			return new Date(sec * 1000).toLocaleString();
		}
	};

	sf.renderConnectedAccounts = function (frm) {
		var wrap = frm.$wrapper.find(".mo-connected-accounts");
		if (!wrap.length) {
			wrap = $(
				'<div class="mo-connected-accounts form-section" style="margin-top: 1.5rem;">' +
					'<div class="section-head">' +
					'<h3 class="mo-connected-accounts-title"></h3>' +
					"</div>" +
					'<div class="mo-connected-accounts-toolbar" style="margin: 0.5rem 0;"></div>' +
					'<div class="mo-connected-accounts-body"></div>' +
					"</div>"
			);
			frm.$wrapper.find(".form-layout").append(wrap);
		}
		wrap.find(".mo-connected-accounts-title").text(__("Connected Accounts"));
		var toolbar = wrap.find(".mo-connected-accounts-toolbar");
		toolbar.empty();
		var refreshBtn = $(
			'<button type="button" class="btn btn-default btn-sm"></button>'
		).text(__("Refresh"));
		refreshBtn.on("click", function () {
			sf.loadConnectedAccounts(frm, { force: true });
		});
		toolbar.append(refreshBtn);
		var syncBtn = $(
			'<button type="button" class="btn btn-default btn-sm" style="margin-left:0.35rem;"></button>'
		).text(__("Sync Connection Status"));
		syncBtn.on("click", function () {
			sf.confirmSyncConnectionStatus(frm);
		});
		toolbar.append(syncBtn);
		// Settings load/refresh: read-only inventory only (no Channel writes).
		sf.loadConnectedAccounts(frm);
	};

	sf.loadConnectedAccounts = function (frm, opts) {
		opts = opts || {};
		var body = frm.$wrapper.find(".mo-connected-accounts-body");
		if (!body.length) {
			return;
		}
		body.html(
			'<p class="text-muted mo-ca-loading">' +
				sf.escape(__("Loading connected Facebook Pages…")) +
				"</p>"
		);
		frappe.call({
			method: "meta_omnichannel.onboarding.facebook_accounts.list_facebook_connections",
			args: {},
			callback: function (r) {
				var payload = (r && r.message) || {};
				sf.renderConnectedAccountsBody(frm, payload);
			},
			error: function () {
				sf.renderConnectedAccountsBody(frm, {
					ok: false,
					error: __("Could not load connected accounts."),
					error_code: "rpc_error",
					retryable: true,
				});
			},
		});
	};

	sf.confirmSyncConnectionStatus = function (frm) {
		frappe.confirm(
			__(
				"Sync Connection Status updates local Facebook Channel status from the Connector inventory. This does not disconnect Pages or delete history. Continue?"
			),
			function () {
				frappe.call({
					method:
						"meta_omnichannel.onboarding.facebook_accounts.reconcile_facebook_connections",
					args: {},
					freeze: true,
					freeze_message: __("Synchronizing connection status…"),
					callback: function (r) {
						var payload = (r && r.message) || {};
						if (!payload.ok) {
							frappe.msgprint({
								title: __("Sync failed"),
								indicator: "red",
								message: sf.escape(
									payload.error ||
										__("Could not synchronize connection status.")
								),
							});
							return;
						}
						frappe.show_alert({
							message:
								payload.message ||
								__("Local Channel status was synchronized with the Connector."),
							indicator: "green",
						});
						sf.loadConnectedAccounts(frm, { force: true });
					},
					error: function () {
						frappe.msgprint({
							title: __("Sync failed"),
							indicator: "red",
							message: __("Could not synchronize connection status."),
						});
					},
				});
			}
		);
	};

	sf.renderConnectedAccountsBody = function (frm, payload) {
		var body = frm.$wrapper.find(".mo-connected-accounts-body");
		if (!body.length) {
			return;
		}
		body.empty();
		sf.loadDeletionJobs(frm);
		if (!payload || !payload.ok) {
			var err =
				(payload && (payload.error || payload.message)) ||
				__("Could not load connected accounts.");
			body.append(
				$('<div class="alert alert-danger" role="alert"></div>').text(err)
			);
			if (payload && payload.retryable !== false) {
				var retry = $('<button type="button" class="btn btn-primary btn-sm"></button>').text(
					__("Retry")
				);
				retry.on("click", function () {
					sf.loadConnectedAccounts(frm, { force: true });
				});
				body.append(retry);
			}
			return;
		}
		var rows = payload.connections || [];
		if (!rows.length) {
			body.append(
				$('<div class="alert alert-info" role="status"></div>').text(
					__(
						"No Facebook Pages are connected yet. Use Connect Facebook to authorize a Page."
					)
				)
			);
			return;
		}
		rows.forEach(function (row) {
			body.append(sf.buildConnectionCard(frm, row));
		});
	};

	sf.buildConnectionCard = function (frm, row) {
		var card = $(
			'<div class="mo-ca-card" style="border: 1px solid var(--border-color, #d1d8dd); border-radius: 6px; padding: 0.85rem 1rem; margin: 0.75rem 0;"></div>'
		);
		var head = $(
			'<div class="mo-ca-card-head" style="display:flex; flex-wrap:wrap; gap:0.75rem; align-items:flex-start; justify-content:space-between;"></div>'
		);
		var meta = $('<div class="mo-ca-meta" style="min-width:12rem; flex:1;"></div>');
		meta.append(
			$('<div style="display:flex; align-items:center; gap:0.5rem;"></div>')
				.append(
					$(
						'<span class="mo-ca-fb-icon" aria-hidden="true" style="display:inline-flex; width:1.35rem; height:1.35rem; border-radius:3px; background:#1877f2; color:#fff; font-weight:700; font-size:0.85rem; align-items:center; justify-content:center;">f</span>'
					)
				)
				.append($("<strong></strong>").text(row.page_name || row.page_id || ""))
		);
		meta.append(
			$('<div class="text-muted" style="margin-top:0.25rem;"></div>').html(
				__("Page ID") + ": <code>" + sf.escape(row.page_id || "") + "</code>"
			)
		);
		meta.append(
			$("<div></div>").text(
				__("Status") + ": " + __(row.connection_label || row.connection_status || "")
			)
		);
		meta.append(
			$('<div class="text-muted"></div>').text(
				__("Connected") + ": " + sf.formatUnix(row.connected_at)
			)
		);
		meta.append(
			$("<div></div>").text(
				__("Token health") + ": " + __(String(row.token_health || "not_verified"))
			)
		);
		meta.append(
			$("<div></div>").text(
				__("Webhook") + ": " + __(String(row.webhook_status || "not_verified"))
			)
		);
		if (row.reconnection_required) {
			meta.append(
				$('<div class="text-warning" style="margin-top:0.35rem;"></div>').text(
					__("Reconnection required")
				)
			);
		}
		head.append(meta);

		var actions = $('<div class="mo-ca-actions" style="display:flex; gap:0.35rem; flex-wrap:wrap;"></div>');
		var manage = $(
			'<button type="button" class="btn btn-default btn-sm dropdown-toggle" data-toggle="dropdown" aria-haspopup="true" aria-expanded="false"></button>'
		).text(__("Manage"));
		var menu = $('<div class="dropdown-menu dropdown-menu-right"></div>');
		var details = $('<a class="dropdown-item" href="#"></a>').text(__("Connection Details"));
		details.on("click", function (e) {
			e.preventDefault();
			sf.showConnectionDetails(row);
		});
		menu.append(details);

		var reconnect = $('<a class="dropdown-item" href="#"></a>').text(__("Reconnect Account"));
		if (!row.can_reconnect) {
			reconnect.addClass("disabled text-muted");
			reconnect.attr("aria-disabled", "true");
		} else {
			reconnect.on("click", function (e) {
				e.preventDefault();
				sf.startReconnect(frm, row);
			});
		}
		menu.append(reconnect);

		var disconnect = $('<a class="dropdown-item text-danger" href="#"></a>').text(
			__("Disconnect Account")
		);
		if (!row.can_disconnect) {
			disconnect.addClass("disabled text-muted");
			disconnect.removeClass("text-danger");
			disconnect.attr("aria-disabled", "true");
		} else {
			disconnect.on("click", function (e) {
				e.preventDefault();
				sf.confirmDisconnect(frm, row);
			});
		}
		menu.append(disconnect);

		var deleteAccount = $('<a class="dropdown-item text-danger" href="#"></a>').text(
			__("Delete Account & Data")
		);
		if (!row.can_delete_account) {
			deleteAccount.addClass("disabled text-muted");
			deleteAccount.removeClass("text-danger");
			deleteAccount.attr("aria-disabled", "true");
		} else {
			deleteAccount.on("click", function (e) {
				e.preventDefault();
				sf.beginAccountDeletion(frm, row);
			});
		}
		menu.append(deleteAccount);

		var dropdown = $('<div class="dropdown" style="display:inline-block;"></div>');
		dropdown.append(manage).append(menu);
		actions.append(dropdown);
		head.append(actions);
		card.append(head);
		if (row.deletion_pending) {
			card.append(
				$('<div class="text-warning" style="margin-top:0.5rem;"></div>').text(
					__("Permanent deletion in progress")
				)
			);
		}
		return card;
	};

	sf.beginAccountDeletion = function (frm, row) {
		if (!row || !row.page_id || !row.can_delete_account) {
			return;
		}
		frappe.call({
			method:
				"meta_omnichannel.onboarding.facebook_account_deletion.preview_facebook_account_deletion",
			args: { page_id: row.page_id },
			freeze: true,
			freeze_message: __("Preparing deletion preview…"),
			callback: function (r) {
				var payload = (r && r.message) || {};
				if (!payload.ok) {
					frappe.msgprint({
						title: __("Deletion preview failed"),
						indicator: "orange",
						message: sf.escape(
							payload.error || __("Could not prepare permanent deletion.")
						),
					});
					return;
				}
				sf.showAccountDeletionPreview(frm, payload);
			},
			error: function () {
				frappe.msgprint({
					title: __("Deletion preview failed"),
					indicator: "red",
					message: __("Could not prepare permanent deletion."),
				});
			},
		});
	};

	sf.connectorDeletionCountLabel = function (key) {
		var map = {
			webhook_events: __("Webhook Events"),
			webhook_event: __("Webhook Events"),
			notification_outbox: __("Notification Outbox"),
			notifications_outbox: __("Notification Outbox"),
			outbound_messages: __("Outbound Messages"),
			outbound: __("Outbound Messages"),
			customer_profiles: __("Customer Profiles"),
			profiles: __("Customer Profiles"),
			page_tokens: __("Page Tokens"),
			tokens: __("Page Tokens"),
			meta_accounts: __("Meta Accounts"),
			asset_subscriptions: __("Asset Subscriptions"),
			subscriptions: __("Asset Subscriptions"),
		};
		var normalized = String(key || "")
			.trim()
			.toLowerCase()
			.replace(/[\s-]+/g, "_");
		if (map[normalized]) {
			return map[normalized];
		}
		return String(key || "")
			.replace(/_/g, " ")
			.replace(/\b\w/g, function (ch) {
				return ch.toUpperCase();
			});
	};

	sf.renderConnectorDeletionCounts = function (remote) {
		var counts = remote && typeof remote === "object" ? remote : {};
		var preferred = [
			"webhook_events",
			"notification_outbox",
			"outbound_messages",
			"customer_profiles",
			"page_tokens",
			"meta_accounts",
			"asset_subscriptions",
		];
		var seen = {};
		var rows = [];
		preferred.forEach(function (key) {
			if (Object.prototype.hasOwnProperty.call(counts, key)) {
				seen[key] = true;
				rows.push({
					label: sf.connectorDeletionCountLabel(key),
					value: counts[key],
				});
			}
		});
		Object.keys(counts).forEach(function (key) {
			if (seen[key]) {
				return;
			}
			rows.push({
				label: sf.connectorDeletionCountLabel(key),
				value: counts[key],
			});
		});
		if (!rows.length) {
			return (
				"<p class=\"text-muted\" style=\"margin: 0.5rem 0 0;\">" +
				sf.escape(__("No Connector scoped records reported for this Page.")) +
				"</p>"
			);
		}
		var html =
			'<table class="table table-bordered table-condensed" style="width:100%;margin:0.5rem 0 0;table-layout:fixed;">' +
			"<thead><tr><th style=\"width:70%\">" +
			sf.escape(__("Connector data")) +
			"</th><th style=\"width:30%;text-align:right\">" +
			sf.escape(__("Count")) +
			"</th></tr></thead><tbody>";
		rows.forEach(function (row) {
			html +=
				"<tr><td style=\"word-break:break-word;\">" +
				sf.escape(row.label) +
				"</td><td style=\"text-align:right;white-space:nowrap;\">" +
				sf.escape(String(row.value == null ? 0 : row.value)) +
				"</td></tr>";
		});
		html += "</tbody></table>";
		return html;
	};

	sf.showAccountDeletionPreview = function (frm, preview) {
		var local = preview.local_counts || {};
		var remote = preview.connector_counts || {};
		var html =
			'<div class="mo-delete-preview" style="max-width:100%;overflow-x:hidden;word-break:break-word;">' +
			"<p><strong>" +
			sf.escape(__("Page")) +
			":</strong> " +
			sf.escape(preview.page_name || preview.page_id) +
			"</p>" +
			'<p class="text-danger"><strong>' +
			sf.escape(
				__(
					"Permanent deletion warning: this removes the Facebook Channel and its exclusive ERPNext conversations, messages, notes, and attachments. Disconnect keeps history; this does not."
				)
			) +
			"</strong></p>" +
			"<p><strong>" +
			sf.escape(__("Local ERPNext records")) +
			"</strong></p>" +
			"<ul>" +
			"<li>" +
			sf.escape(__("Conversations")) +
			": " +
			sf.escape(String(local.conversations || 0)) +
			"</li>" +
			"<li>" +
			sf.escape(__("Messages")) +
			": " +
			sf.escape(String(local.messages || 0)) +
			"</li>" +
			"<li>" +
			sf.escape(__("Notes")) +
			": " +
			sf.escape(String(local.notes || 0)) +
			"</li>" +
			"<li>" +
			sf.escape(__("Attachments")) +
			": " +
			sf.escape(String(local.attachments || 0)) +
			"</li>" +
			"</ul>" +
			"<p><strong>" +
			sf.escape(__("Connector records to delete")) +
			"</strong></p>" +
			sf.renderConnectorDeletionCounts(remote) +
			"<p>" +
			sf.escape(
				__(
					"Shared files and physical storage used by other documents are preserved. Manually linked Contacts and all CRM Leads are preserved."
				)
			) +
			"</p>" +
			"<p>" +
			sf.escape(
				__(
					"Original Messenger messages are not deleted from Meta. Connector backup retention is separate from this action."
				)
			) +
			"</p>" +
			"<p class=\"text-danger\"><strong>" +
			sf.escape(__("Type the Page name to confirm permanent deletion:")) +
			"</strong> " +
			sf.escape(preview.typed_confirmation_required || "") +
			"</p></div>";

		var d = new frappe.ui.Dialog({
			title: __("Delete Account & Data"),
			fields: [
				{ fieldtype: "HTML", options: html },
				{
					fieldname: "typed_confirmation",
					fieldtype: "Data",
					label: __("Page name confirmation"),
					reqd: 1,
				},
			],
			primary_action_label: __("Permanently Delete"),
			primary_action: function (values) {
				d.hide();
				frappe.call({
					method:
						"meta_omnichannel.onboarding.facebook_account_deletion.confirm_facebook_account_deletion",
					args: {
						page_id: preview.page_id,
						preview_ref: preview.preview_ref,
						typed_confirmation: values.typed_confirmation,
					},
					freeze: true,
					freeze_message: __("Deleting account and data…"),
					callback: function (r) {
						var payload = (r && r.message) || {};
						if (!payload.ok) {
							frappe.msgprint({
								title: __("Deletion incomplete"),
								indicator: "orange",
								message: sf.escape(
									payload.error ||
										__("Deletion did not finish. You can retry from Pending Deletions.")
								),
							});
							sf.loadConnectedAccounts(frm, { force: true });
							sf.loadDeletionJobs(frm);
							return;
						}
						frappe.show_alert({
							message:
								payload.message ||
								__("Account and data deletion completed."),
							indicator: "green",
						});
						sf.loadConnectedAccounts(frm, { force: true });
						sf.loadDeletionJobs(frm);
					},
					error: function () {
						frappe.msgprint({
							title: __("Deletion failed"),
							indicator: "red",
							message: __("Could not complete permanent deletion."),
						});
						sf.loadDeletionJobs(frm);
					},
				});
			},
		});
		d.show();
	};

	sf.loadDeletionJobs = function (frm) {
		var wrap = frm.$wrapper.find(".mo-deletion-jobs");
		if (!wrap.length) {
			wrap = $(
				'<div class="mo-deletion-jobs" style="margin-top:1rem;"></div>'
			);
			frm.$wrapper.find(".mo-connected-accounts-body").after(wrap);
		}
		frappe.call({
			method:
				"meta_omnichannel.onboarding.facebook_account_deletion.list_facebook_account_deletion_jobs",
			args: {},
			callback: function (r) {
				var payload = (r && r.message) || {};
				sf.renderDeletionJobs(frm, payload);
			},
		});
	};

	sf.renderDeletionJobs = function (frm, payload) {
		var wrap = frm.$wrapper.find(".mo-deletion-jobs");
		if (!wrap.length) {
			return;
		}
		wrap.empty();
		var jobs = (payload && payload.jobs) || [];
		var pending = jobs.filter(function (j) {
			return j && j.lifecycle_status && j.lifecycle_status !== "completed";
		});
		if (!pending.length) {
			return;
		}
		wrap.append(
			$("<h4></h4>").text(__("Pending Account Deletions"))
		);
		pending.forEach(function (job) {
			var row = $(
				'<div class="mo-deletion-job" style="padding:0.5rem 0;border-bottom:1px solid var(--border-color);"></div>'
			);
			row.append(
				$("<div></div>").text(
					(job.page_name || job.page_id || "") +
						" — " +
						(job.lifecycle_status || "")
				)
			);
			if (job.error_summary) {
				row.append(
					$('<div class="text-muted"></div>').text(job.error_summary)
				);
			}
			if (job.lifecycle_status === "failed_retryable") {
				var resume = $(
					'<button type="button" class="btn btn-xs btn-default" style="margin-top:0.35rem;"></button>'
				).text(__("Retry / Resume"));
				resume.on("click", function () {
					frappe.call({
						method:
							"meta_omnichannel.onboarding.facebook_account_deletion.resume_facebook_account_deletion",
						args: { job_name: job.name },
						freeze: true,
						freeze_message: __("Resuming deletion…"),
						callback: function () {
							sf.loadConnectedAccounts(frm, { force: true });
							sf.loadDeletionJobs(frm);
						},
					});
				});
				row.append(resume);
			}
			wrap.append(row);
		});
	};

	sf.showConnectionDetails = function (row) {
		var lines = [
			__("Page name") + ": " + (row.page_name || ""),
			__("Page ID") + ": " + (row.page_id || ""),
			__("Status") + ": " + (row.connection_label || row.connection_status || ""),
			__("Token health") + ": " + (row.token_health || ""),
			__("Webhook") + ": " + (row.webhook_status || ""),
			__("Reconnection required") +
				": " +
				(row.reconnection_required ? __("Yes") : __("No")),
		];
		if (row.channel && row.channel.name) {
			lines.push(__("Local channel") + ": " + row.channel.name);
		}
		frappe.msgprint({
			title: __("Connection Details"),
			indicator: "blue",
			message: lines
				.map(function (line) {
					return "<div>" + sf.escape(line) + "</div>";
				})
				.join(""),
		});
	};

	sf.startReconnect = function (frm, row) {
		if (!row || !row.page_id || !row.can_reconnect) {
			return;
		}
		frappe.confirm(
			__(
				"Reconnect Facebook Page {0}? You will authorize Meta again and must confirm the same Page. Historical conversations are preserved.",
				[row.page_name || row.page_id]
			),
			function () {
				sf.runConnectMetaAccount({ page_id: row.page_id });
			}
		);
	};

	sf.confirmDisconnect = function (frm, row) {
		if (!row || !row.page_id || !row.can_disconnect) {
			return;
		}
		var pageName = row.page_name || row.page_id;
		frappe.confirm(
			__(
				"Disconnect Facebook Page {0}?\n\n• New messaging for this Page will stop.\n• Historical conversations remain available.\n• Other connected accounts are unaffected.",
				[pageName]
			),
			function () {
				frappe.call({
					method:
						"meta_omnichannel.onboarding.facebook_accounts.disconnect_facebook_page",
					args: { page_id: row.page_id },
					freeze: true,
					freeze_message: __("Disconnecting Facebook Page…"),
					callback: function (r) {
						var payload = (r && r.message) || {};
						if (!payload.ok) {
							frappe.msgprint({
								title: __("Disconnect failed"),
								indicator: "red",
								message: sf.escape(
									payload.error || __("Could not disconnect the Facebook Page.")
								),
							});
							return;
						}
						var msg = payload.message || __("Facebook Page disconnected.");
						if (payload.warning) {
							msg += "<br><br>" + sf.escape(payload.warning);
						}
						frappe.msgprint({
							title: __("Disconnected"),
							indicator: payload.warning ? "orange" : "green",
							message: msg,
						});
						sf.loadConnectedAccounts(frm, { force: true });
					},
					error: function () {
						frappe.msgprint({
							title: __("Disconnect failed"),
							indicator: "red",
							message: __(
								"Could not disconnect the Facebook Page. Refresh Connected Accounts before retrying."
							),
						});
					},
				});
			}
		);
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

		meta_omnichannel.settings_form.renderConnectedAccounts(frm);
	},
});
