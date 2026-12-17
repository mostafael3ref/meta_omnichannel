"""WhatsApp Business provider — commercial onboarding gated; messaging pending."""

from __future__ import annotations

from meta_omnichannel.providers.base import ChannelProvider, ProviderCapability


class WhatsAppProvider(ChannelProvider):
	provider_name = "WhatsApp"
	capabilities = {
		# Messaging contracts remain pending until a dedicated messaging phase.
		ProviderCapability.LIST_CONVERSATIONS: None,
		ProviderCapability.GET_MESSAGES: None,
		ProviderCapability.SEND_TEXT: None,
		ProviderCapability.SEND_MEDIA: None,
		ProviderCapability.SEND_TEMPLATE: None,
		# Commercial Embedded Signup is implemented in ERPNext; Connector feature
		# flag may still be OFF (prepare returns 404).
		ProviderCapability.OAUTH_CONNECT: "/api/whatsapp/commercial/signup/prepare",
	}

	# Design note: 24-hour customer service window should be enforced once send APIs exist.
	customer_service_window_hours = 24

	def is_external_enabled(self) -> bool:
		"""Messaging is not enabled until send/sync contracts are wired."""
		return False

	def is_onboarding_implemented(self) -> bool:
		"""True when ERPNext commercial onboarding client exists (feature may be OFF)."""
		return True

	def is_within_service_window(self, last_inbound_at) -> bool | None:
		"""Return None until WhatsApp messaging APIs are available."""
		return None

	def status(self) -> dict:
		base = super().status()
		base["onboarding_implemented"] = self.is_onboarding_implemented()
		base["messaging_available"] = False
		base["messaging_delivery_tested"] = False
		base["coexistence_available"] = False
		return base
