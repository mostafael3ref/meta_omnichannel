"""Permanent Facebook Account & Data Deletion — durable job orchestration tests."""

from __future__ import annotations

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from meta_omnichannel.facebook_messenger.oauth import (
	normalize_page_delete_operation_payload,
	normalize_page_delete_payload,
	normalize_page_delete_preview_payload,
)
from meta_omnichannel.meta_connectors.errors import (
	ConnectorForbiddenError,
	ConnectorUnreachableError,
)


class RedisCompatibleCache:
	def __init__(self):
		self.redis: dict = {}
		self.ttls: dict = {}
		self.pickled: dict = {}
		self.local: dict = {}
		self.get_returns_bytes = True

	def make_key(self, key, user=None, shared=False):
		return f"site|{key}"

	def set(self, key, value, nx=False, ex=None, **_kwargs):
		if nx and key in self.redis:
			return False
		self.redis[key] = value
		if ex is not None:
			self.ttls[key] = ex
		return True

	def get(self, key):
		value = self.redis.get(key)
		if value is None:
			return None
		if self.get_returns_bytes and isinstance(value, str):
			return value.encode("utf-8")
		return value

	def eval(self, script, numkeys, key, *args):
		token = args[0] if args else None
		if self.redis.get(key) == token:
			self.redis.pop(key, None)
			return 1
		return 0

	def set_value(self, key, value, expires_in_sec=None, user=None):
		raw = self.make_key(key, user=user)
		self.pickled[raw] = value
		self.ttls[raw] = expires_in_sec

	def get_value(self, key, user=None, shared=False, generator=None):
		raw = self.make_key(key, user=user, shared=shared)
		if raw in self.local:
			return self.local[raw]
		if raw in self.pickled:
			val = self.pickled[raw]
			self.local[raw] = val
			return val
		self.local[raw] = None
		return None

	def delete_value(self, key, user=None):
		raw = self.make_key(key, user=user)
		self.pickled.pop(raw, None)
		self.local.pop(raw, None)


def _install_fake_frappe() -> MagicMock:
	frappe = MagicMock()
	frappe.PermissionError = type("PermissionError", (Exception,), {})
	frappe.ValidationError = type("ValidationError", (Exception,), {})

	def throw(msg, exc=None):
		raise (exc or Exception)(msg)

	frappe.throw.side_effect = throw
	frappe.whitelist = lambda *a, **k: (lambda fn: fn)
	frappe._ = lambda x: x
	frappe.session.user = "Administrator"
	frappe.db = MagicMock()
	frappe.get_all = MagicMock(return_value=[])
	frappe.get_doc = MagicMock()
	frappe.get_roles = MagicMock(return_value=["System Manager"])
	frappe._redis_cache = RedisCompatibleCache()
	frappe.cache = lambda: frappe._redis_cache
	frappe.db.exists = MagicMock(return_value=False)
	frappe.db.count = MagicMock(return_value=0)
	frappe.db.commit = MagicMock()
	frappe.db.rollback = MagicMock()
	frappe.db.sql = MagicMock()
	frappe.delete_doc = MagicMock()
	frappe.utils = types.ModuleType("frappe.utils")
	frappe.utils.cint = lambda x: int(x or 0)
	frappe.utils.now_datetime = MagicMock(return_value="2026-12-16 12:00:00")

	settings = MagicMock()
	settings.connector_tenant_id = "tenant-1"
	frappe.get_single = MagicMock(return_value=settings)

	utils = types.ModuleType("frappe.utils")
	utils.cint = lambda x: int(x or 0)
	utils.now_datetime = MagicMock(return_value="2026-12-16 12:00:00")
	frappe.utils = utils
	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils
	return frappe


class TestDeletePayloadNormalize(unittest.TestCase):
	def test_preview_normalize(self):
		out = normalize_page_delete_preview_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "9001",
				"confirmation_token": "tok-abc",
				"generation": "g1",
				"expires_in": 900,
				"counts": {"profiles": 2, "credentials": 1},
			},
			context="t",
		)
		self.assertEqual(out["confirmation_token"], "tok-abc")
		self.assertEqual(out["counts"]["profiles"], 2)

	def test_delete_and_operation_normalize(self):
		deleted = normalize_page_delete_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "9001",
				"deletion_operation_id": "op-1",
				"lifecycle_status": "connector_purged",
				"cross_system_complete": False,
				"reconnect_allowed": False,
			},
			context="t",
		)
		self.assertEqual(deleted["deletion_operation_id"], "op-1")
		op = normalize_page_delete_operation_payload(
			{
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "9001",
				"deletion_operation_id": "op-1",
				"lifecycle_status": "completed",
				"cross_system_complete": True,
				"reconnect_allowed": True,
			},
			context="t",
		)
		self.assertTrue(op["cross_system_complete"])


class TestFacebookAccountDeletionService(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.frappe = _install_fake_frappe()

	def setUp(self):
		self.frappe._redis_cache = RedisCompatibleCache()
		self.frappe.session.user = "Administrator"
		self.frappe.get_roles.return_value = ["System Manager"]
		settings = MagicMock()
		settings.connector_tenant_id = "tenant-1"
		self.frappe.get_single.return_value = settings
		self.frappe.db.exists.side_effect = None
		self.frappe.db.exists.return_value = False
		self.frappe.db.count.side_effect = None
		self.frappe.db.count.return_value = 0
		self.frappe.get_all.side_effect = None
		self.frappe.get_all.return_value = []
		self.frappe.db.get_value.side_effect = None
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-SANDBOX",
			channel_name="Sandbox Page",
			external_account_name="Sandbox Page",
			status="Disconnected",
			is_enabled=0,
			external_account_id="9001",
			provider="Facebook",
		)
		self.frappe.db.set_value.reset_mock(side_effect=True, return_value=True)
		self.frappe.db.commit = MagicMock()
		self.frappe.delete_doc.reset_mock()

		import meta_omnichannel.meta_connectors.permissions as permissions
		import meta_omnichannel.onboarding.facebook_account_deletion as deletion
		import meta_omnichannel.onboarding.facebook_accounts as accounts
		import meta_omnichannel.onboarding.facebook_pages as pages
		import meta_omnichannel.onboarding.service as service

		importlib.reload(permissions)
		importlib.reload(service)
		importlib.reload(pages)
		importlib.reload(deletion)
		importlib.reload(accounts)
		self.deletion = deletion
		self.accounts = accounts
		self.pages = pages

		job_doc = MagicMock()
		job_doc.name = "JOB-1"
		job_doc.insert = MagicMock(return_value=job_doc)
		self.frappe.get_doc.return_value = job_doc

	def test_preview_requires_admin(self):
		self.frappe.session.user = "agent@example.com"
		self.frappe.get_roles.return_value = ["Omnichannel Agent"]
		with self.assertRaises(self.frappe.PermissionError):
			self.deletion.preview_facebook_account_deletion(page_id="9001")

	def test_preview_rejects_connected_channel(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="CH-1",
			channel_name="Sandbox Page",
			status="Connected",
			is_enabled=1,
			external_account_id="9001",
		)
		out = self.deletion.preview_facebook_account_deletion(page_id="9001")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "channel_not_disconnected")

	def test_preview_feature_disabled(self):
		with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"connections": [
					{
						"page_id": "9001",
						"page_name": "Sandbox Page",
						"connection_status": "revoked",
					}
				],
			}
			oauth_cls.return_value.preview_page_delete.side_effect = ConnectorForbiddenError(
				"feature disabled"
			)
			out = self.deletion.preview_facebook_account_deletion(page_id="9001")
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "deletion_feature_disabled")
		self.frappe.db.set_value.assert_not_called()

	def test_preview_rejects_active_remote(self):
		with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"connections": [
					{
						"page_id": "9001",
						"page_name": "Sandbox Page",
						"connection_status": "active",
					}
				],
			}
			out = self.deletion.preview_facebook_account_deletion(page_id="9001")
		self.assertEqual(out["error_code"], "account_still_active")

	def test_preview_ok_stores_opaque_ref_without_token_in_response(self):
		with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.list_connections.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"connections": [
					{
						"page_id": "9001",
						"page_name": "Sandbox Page",
						"connection_status": "revoked",
					}
				],
			}
			oauth_cls.return_value.preview_page_delete.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "9001",
				"page_name": "Sandbox Page",
				"confirmation_token": "secret-token",
				"generation": "gen-1",
				"expires_in": 900,
				"counts": {"profiles": 1},
			}
			out = self.deletion.preview_facebook_account_deletion(page_id="9001")
		self.assertTrue(out["ok"])
		self.assertTrue(out.get("preview_ref"))
		self.assertNotIn("confirmation_token", out)
		self.assertNotIn("secret-token", str(out))
		self.assertEqual(out["typed_confirmation_required"], "Sandbox Page")
		self.assertTrue(out["shared_data"]["contacts_preserved"])
		self.assertTrue(out["shared_data"]["leads_preserved"])

	def test_confirm_typed_mismatch(self):
		binding = {
			"user": "Administrator",
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": "9001",
			"page_name": "Sandbox Page",
			"channel_name": "CH-SANDBOX",
			"generation": "g1",
			"confirmation_token": "tok",
			"local_counts": {},
			"connector_counts": {},
		}
		with patch.object(self.deletion, "_load_preview_binding", return_value=binding):
			out = self.deletion.confirm_facebook_account_deletion(
				page_id="9001",
				preview_ref="ref",
				typed_confirmation="Wrong Name",
			)
		self.assertEqual(out["error_code"], "typed_confirmation_mismatch")

	def test_confirm_persists_job_before_pipeline(self):
		order: list[str] = []
		binding = {
			"user": "Administrator",
			"tenant_id": "tenant-1",
			"provider": "facebook",
			"page_id": "9001",
			"page_name": "Sandbox Page",
			"channel_name": "CH-SANDBOX",
			"generation": "g1",
			"confirmation_token": "tok",
			"local_counts": {"messages": 1},
			"connector_counts": {"profiles": 1},
		}

		job = MagicMock()
		job.name = "JOB-1"

		def _insert(*_a, **_k):
			order.append("job_insert")
			return job

		job.insert.side_effect = _insert

		def _commit():
			order.append("commit")

		self.frappe.db.commit.side_effect = _commit
		self.frappe.get_doc.return_value = job

		def _pipeline(job_name, confirmation_token=None):
			order.append("pipeline")
			self.assertEqual(confirmation_token, "tok")
			return {"ok": True, "job": {"name": job_name}}

		with patch.object(self.deletion, "_load_preview_binding", return_value=binding):
			with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
				oauth_cls.return_value.list_connections.return_value = {
					"tenant_id": "tenant-1",
					"provider": "facebook",
					"connections": [
						{
							"page_id": "9001",
							"connection_status": "revoked",
							"page_name": "Sandbox Page",
						}
					],
				}
				with patch.object(
					self.deletion, "_run_deletion_pipeline", side_effect=_pipeline
				):
					out = self.deletion.confirm_facebook_account_deletion(
						page_id="9001",
						preview_ref="ref",
						typed_confirmation="Sandbox Page",
					)
		self.assertTrue(out["ok"])
		self.assertEqual(order, ["job_insert", "commit", "pipeline"])
		job_fields = self.frappe.get_doc.call_args.args[0]
		self.assertEqual(job_fields["provider"], "Facebook")
		self.assertNotEqual(job_fields["provider"], "facebook")
		self.assertIn(job_fields["provider"], self.deletion.DOCTYPE_PROVIDER_OPTIONS)

	def test_doctype_provider_rejects_connector_lowercase(self):
		"""Reproduce live Frappe Select validation for provider='facebook'."""
		allowed = self.deletion.DOCTYPE_PROVIDER_OPTIONS
		invalid = "facebook"
		self.assertNotIn(invalid, allowed)
		self.assertEqual(self.deletion._doctype_provider_facebook(), "Facebook")
		self.assertTrue(self.deletion._connector_provider_is_facebook("facebook"))
		self.assertTrue(self.deletion._connector_provider_is_facebook("Facebook"))

		def _fake_select_validate(provider: str) -> None:
			if provider not in allowed:
				raise self.frappe.ValidationError(
					f'Provider cannot be "{provider}". It should be one of '
					f'"Facebook", "Instagram", "WhatsApp"'
				)

		with self.assertRaises(self.frappe.ValidationError) as ctx:
			_fake_select_validate("facebook")
		self.assertIn("should be one of", str(ctx.exception))
		_fake_select_validate("Facebook")  # does not raise

	def test_job_insert_provider_validation_skips_connector_delete(self):
		binding = {
			"user": "Administrator",
			"tenant_id": "tenant-1",
			"provider": "Facebook",
			"page_id": "9001",
			"page_name": "Sandbox Page",
			"channel_name": "CH-SANDBOX",
			"generation": "g1",
			"confirmation_token": "tok",
			"local_counts": {},
			"connector_counts": {},
		}
		job = MagicMock()
		job.name = "JOB-FAIL"
		job.insert.side_effect = self.frappe.ValidationError(
			'Provider cannot be "facebook". It should be one of '
			'"Facebook", "Instagram", "WhatsApp"'
		)
		self.frappe.get_doc.return_value = job

		with patch.object(self.deletion, "_load_preview_binding", return_value=binding):
			with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
				oauth_cls.return_value.list_connections.return_value = {
					"tenant_id": "tenant-1",
					"provider": "facebook",
					"connections": [
						{
							"page_id": "9001",
							"connection_status": "revoked",
							"page_name": "Sandbox Page",
						}
					],
				}
				with patch.object(self.deletion, "_run_deletion_pipeline") as pipeline:
					out = self.deletion.confirm_facebook_account_deletion(
						page_id="9001",
						preview_ref="ref",
						typed_confirmation="Sandbox Page",
					)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "provider_validation_failed")
		pipeline.assert_not_called()
		oauth_cls.return_value.delete_page.assert_not_called()
		self.frappe.db.rollback.assert_called()

	def test_active_job_lookup_uses_canonical_provider(self):
		captured = {}

		def _exists(doctype, filters=None):
			captured["exists"] = filters
			return False

		def _get_all(doctype, filters=None, **_kwargs):
			captured["get_all"] = filters
			return []

		self.frappe.db.exists.side_effect = _exists
		self.frappe.get_all.side_effect = _get_all
		self.assertFalse(self.deletion.page_has_active_deletion_job("9001"))
		self.assertEqual(captured["exists"]["provider"], "Facebook")
		self.assertEqual(captured["get_all"]["provider"], "Facebook")

	def test_write_blocked_during_active_job(self):
		self.frappe.db.exists.return_value = True
		self.assertTrue(self.deletion.facebook_page_write_blocked("9001"))

	def test_outbound_blocked_during_deletion(self):
		import meta_omnichannel.facebook_messenger.outbound as outbound

		importlib.reload(outbound)
		self.frappe.get_doc.return_value = SimpleNamespace(
			name="CONV-1",
			provider="Facebook",
			page_id="9001",
			participant_id="PSID-1",
			channel="CH-1",
		)
		with patch(
			"meta_omnichannel.onboarding.facebook_account_deletion.facebook_page_write_blocked",
			return_value=True,
		):
			with self.assertRaises(self.frappe.ValidationError):
				outbound.send_facebook_text(
					conversation_name="CONV-1",
					text="hello",
					client_nonce="n1",
				)

	def test_reconnect_blocked_during_deletion(self):
		with patch(
			"meta_omnichannel.onboarding.facebook_account_deletion.page_has_active_deletion_job",
			return_value=True,
		):
			out = self.accounts.assert_page_reconnect_allowed("9001")
		self.assertEqual(out["error_code"], "deletion_in_progress")

	def test_lost_delete_recovers_via_operation(self):
		doc = MagicMock()
		doc.name = "JOB-1"
		doc.page_id = "9001"
		doc.tenant_id = "tenant-1"
		doc.channel_name = "CH-SANDBOX"
		doc.lifecycle_status = "confirmed"
		doc.connector_deletion_operation_id = None
		doc.connector_generation = "g1"
		doc.checkpoint = "confirmed"
		doc.file_cleanup_manifest = "[]"

		with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.delete_page.side_effect = ConnectorUnreachableError(
				"timeout"
			)
			oauth_cls.return_value.get_page_delete_operation.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "9001",
				"deletion_operation_id": "op-recovered",
				"lifecycle_status": "connector_purged",
				"generation": "g1",
				"counts": {},
			}
			out = self.deletion._ensure_connector_purged(doc, confirmation_token="tok")
		self.assertTrue(out["ok"])

	def test_generation_mismatch_rejects_old_operation(self):
		doc = MagicMock()
		doc.name = "JOB-1"
		doc.page_id = "9001"
		doc.tenant_id = "tenant-1"
		doc.connector_deletion_operation_id = "op-old"
		doc.connector_generation = "gen-new"
		doc.lifecycle_status = "confirmed"
		with patch.object(self.deletion, "FacebookOAuthConnector") as oauth_cls:
			oauth_cls.return_value.get_page_delete_operation.return_value = {
				"tenant_id": "tenant-1",
				"provider": "facebook",
				"page_id": "9001",
				"deletion_operation_id": "op-old",
				"lifecycle_status": "connector_purged",
				"generation": "gen-old",
				"counts": {},
			}
			out = self.deletion._ensure_connector_purged(doc, confirmation_token=None)
		self.assertFalse(out["ok"])
		self.assertEqual(out["error_code"], "generation_mismatch")

	def test_file_exclusive_fails_closed_on_shared_url(self):
		self.frappe.db.get_value.return_value = SimpleNamespace(
			name="FILE-1",
			file_url="/private/files/a.png",
			attached_to_doctype="Omnichannel Message",
			attached_to_name="MSG-1",
			is_private=1,
		)
		self.frappe.get_all.side_effect = [
			[],  # attachment children
			["FILE-2"],  # twin File with same URL
		]
		self.assertFalse(
			self.deletion._file_is_exclusive("FILE-1", channel_message_names={"MSG-1"})
		)

	def test_contacts_and_leads_preserved_in_summary(self):
		self.frappe.get_all.return_value = [
			SimpleNamespace(crm_contact="CT-1", crm_lead="LEAD-1"),
			SimpleNamespace(crm_contact="CT-1", crm_lead=None),
		]
		out = self.deletion._shared_preservation_summary("CH-SANDBOX")
		self.assertEqual(out["contacts_linked"], 1)
		self.assertEqual(out["leads_linked"], 1)
		self.assertTrue(out["contacts_preserved"])
		self.assertTrue(out["leads_preserved"])

	def test_ui_source_has_delete_account_actions(self):
		from pathlib import Path

		src = (
			Path(__file__)
			.resolve()
			.parents[1]
			.joinpath(
				"meta_omnichannel",
				"doctype",
				"omnichannel_settings",
				"omnichannel_settings.js",
			)
			.read_text(encoding="utf-8")
		)
		self.assertIn("Delete Account & Data", src)
		self.assertIn("preview_facebook_account_deletion", src)
		self.assertIn("confirm_facebook_account_deletion", src)
		self.assertIn("list_facebook_account_deletion_jobs", src)
		self.assertIn("Pending Account Deletions", src)
		self.assertIn("renderConnectorDeletionCounts", src)
		self.assertIn("Webhook Events", src)
		self.assertIn("Customer Profiles", src)
		self.assertIn("overflow-x:hidden", src)
		self.assertNotIn("JSON.stringify(remote)", src)
		self.assertNotIn("confirmation_token", src)


if __name__ == "__main__":
	unittest.main()
