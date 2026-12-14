// Copyright (c) 2026, Meta Omnichannel and contributors
// License: MIT. See license.txt

frappe.ui.form.on("Omnichannel Settings", {
	refresh(frm) {
		const can_admin =
			frappe.user.has_role("System Manager") ||
			frappe.user.has_role("Omnichannel Administrator");

		if (!can_admin) {
			return;
		}

		frm.add_custom_button(__("Open Inbox"), () => {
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

		frm.add_custom_button(__("Connect Meta Account"), () => {
			const oauth = meta_omnichannel.facebook_oauth;
			if (!oauth) {
				frappe.msgprint({
					title: __("Facebook Authorization"),
					indicator: "red",
					message: __("Facebook OAuth Desk helpers are not loaded."),
				});
				return;
			}
			if (oauth.isPrepareInFlight()) {
				frappe.show_alert({
					message: __("Facebook authorization prepare is already in progress."),
					indicator: "orange",
				});
				return;
			}

			oauth.setPrepareInFlight(true);
			frappe.call({
				method: "meta_omnichannel.onboarding.service.begin_meta_connect",
				freeze: true,
				freeze_message: __("Preparing Facebook authorization..."),
				callback(r) {
					oauth.setPrepareInFlight(false);
					const payload = (r && r.message) || {};
					// Never surface secrets if a future payload includes them.
					if (payload.api_key || payload.connector_api_key) {
						delete payload.api_key;
						delete payload.connector_api_key;
					}
					const decision = oauth.interpretPrepareResponse(payload);
					frappe.msgprint({
						title: decision.title,
						indicator: decision.indicator,
						message: frappe.utils.escape_html(decision.message),
					});
					if (decision.navigate && decision.login_url) {
						// Full navigation so Meta redirect can return to this site.
						window.location.assign(decision.login_url);
					}
				},
				error() {
					oauth.setPrepareInFlight(false);
					frappe.msgprint({
						title: __("Facebook Authorization"),
						indicator: "red",
						message: __("Could not prepare Facebook authorization."),
					});
				},
			});
		});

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
