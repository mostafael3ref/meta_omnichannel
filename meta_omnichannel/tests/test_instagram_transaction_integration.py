"""Executable MariaDB integration tests for Instagram transaction safety.

This suite is opt-in and must run only on an explicitly marked disposable site.
Connector transport is mocked; no real external HTTP requests are allowed.
"""

from __future__ import annotations

import os
import queue
import threading
import unittest
import uuid
from contextlib import ExitStack
from urllib.parse import urlparse
from unittest.mock import patch

try:
	import frappe
except Exception:  # pragma: no cover
	frappe = None  # type: ignore[assignment]


_PROD_SITE = "crm.entishar-logistics.com"
_SITE_ENV = "META_IG_DB_TEST_SITE"
_ENABLE_ENV = "META_IG_DB_INTEGRATION_OK"
_SITE_MARKER_KEY = "meta_ig_disposable_test_site"


def _assert_integration_environment() -> str:
	if frappe is None:
		raise unittest.SkipTest("frappe is not available in this environment")
	if os.environ.get(_ENABLE_ENV) != "1":
		raise unittest.SkipTest(f"Set {_ENABLE_ENV}=1 to run MariaDB integration tests")
	expected_site = str(os.environ.get(_SITE_ENV) or "").strip()
	if not expected_site:
		raise unittest.SkipTest(f"Set {_SITE_ENV} to the disposable site name")
	current_site = str(getattr(getattr(frappe, "local", None), "site", "") or "")
	if current_site == _PROD_SITE:
		raise RuntimeError("Refusing to run integration tests on production site")
	if current_site != expected_site:
		raise unittest.SkipTest(
			f"Current site '{current_site}' does not match expected '{expected_site}'"
		)
	if not bool(getattr(getattr(frappe, "conf", None), "allow_tests", 0)):
		raise unittest.SkipTest("frappe.conf.allow_tests must be enabled")
	if str(getattr(getattr(frappe, "conf", None), _SITE_MARKER_KEY, "")).lower() not in (
		"1",
		"true",
		"yes",
	):
		raise unittest.SkipTest(
			f"Set site config '{_SITE_MARKER_KEY}'=1 on a disposable test site"
		)
	return current_site


def _worker_run(site: str, sites_path: str, out_q: queue.Queue, func, *args, **kwargs) -> None:
	"""Run callable in isolated frappe context + DB connection."""
	try:
		frappe.init(site=site, sites_path=sites_path)
		frappe.connect()
		frappe.db.sql("SET innodb_lock_wait_timeout = 5")
		conn_id_row = frappe.db.sql("SELECT CONNECTION_ID() AS cid", as_dict=True)
		conn_id = int((conn_id_row[0] or {}).get("cid") or 0)
		result = func(*args, **kwargs)
		frappe.db.commit()
		out_q.put(("ok", {"result": result, "connection_id": conn_id}))
	except Exception as exc:  # pragma: no cover - exercised only in integration env
		out_q.put(("err", exc))
	finally:
		try:
			frappe.db.rollback()
		except Exception:
			pass
		try:
			frappe.destroy()
		except Exception:
			pass


def _block_external_http(*args, **kwargs):
	url = ""
	if len(args) > 1:
		url = str(args[1] or "")
	elif kwargs.get("url"):
		url = str(kwargs.get("url") or "")
	host = (urlparse(url).hostname or "").lower() if url else ""
	if host in ("", "127.0.0.1", "localhost"):
		raise RuntimeError("unexpected local HTTP request in integration tests")
	raise RuntimeError("external HTTP blocked in integration tests")


class _AdapterStub:
	def __init__(self, call_counter: dict, lock: threading.Lock):
		self._counter = call_counter
		self._lock = lock

	def send_text(self, **kwargs):
		with self._lock:
			self._counter["count"] += 1
		return {
			"status": "sent",
			"message_id": kwargs.get("message_id_override") or "mid-int-send",
			"account_id": kwargs["account_id"],
		}


class TestInstagramTransactionIntegration(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.site = _assert_integration_environment()
		cls.sites_path = os.path.abspath(str(getattr(frappe.local, "sites_path", "") or ""))
		from meta_omnichannel.instagram import outbound as ig_outbound
		from meta_omnichannel.instagram import sync as ig_sync

		cls.ig_outbound = ig_outbound
		cls.ig_sync = ig_sync

	def setUp(self):
		self.run_id = uuid.uuid4().hex[:12]
		self._created_messages: list[str] = []
		self._created_conversations: list[str] = []
		self._created_channels: list[str] = []
		self._created_files: list[str] = []
		self._http_patch = patch("requests.sessions.Session.request", side_effect=_block_external_http)
		self._http_patch.start()
		self._create_instagram_fixture()
		self.main_connection_id = self._current_connection_id()
		self._assert_fixture_visible_from_worker()

	def tearDown(self):
		self._http_patch.stop()
		failures: list[str] = []
		conversation_names = [
			row.get("name")
			for row in frappe.get_all(
				"Omnichannel Conversation",
				filters={"external_thread_key": ["like", f"ig:{self.account_id}:%"]},
				fields=["name"],
				limit_page_length=0,
			)
		]
		for name in conversation_names:
			msg_rows = frappe.get_all(
				"Omnichannel Message",
				filters={"conversation": name},
				fields=["name"],
				limit_page_length=0,
			)
			for msg in msg_rows:
				try:
					frappe.delete_doc("Omnichannel Message", msg["name"], ignore_permissions=True)
				except Exception as exc:
					failures.append(f"delete message {msg['name']}: {exc}")
		for name in reversed(self._created_files):
			if not frappe.db.exists("File", name):
				continue
			try:
				frappe.delete_doc("File", name, ignore_permissions=True)
			except Exception as exc:
				failures.append(f"delete file {name}: {exc}")
		for name in conversation_names:
			if not frappe.db.exists("Omnichannel Conversation", name):
				continue
			try:
				frappe.delete_doc("Omnichannel Conversation", name, ignore_permissions=True)
			except Exception as exc:
				failures.append(f"delete conversation {name}: {exc}")
		channel_rows = frappe.get_all(
			"Omnichannel Channel",
			filters={"external_account_id": self.account_id},
			fields=["name"],
			limit_page_length=0,
		)
		for row in channel_rows:
			name = row["name"]
			if not frappe.db.exists("Omnichannel Channel", name):
				continue
			try:
				frappe.delete_doc("Omnichannel Channel", name, ignore_permissions=True)
			except Exception as exc:
				failures.append(f"delete channel {name}: {exc}")
		frappe.db.commit()
		if failures:
			self.fail("cleanup failures:\n" + "\n".join(failures))

	def _create_instagram_fixture(self) -> None:
		ch = frappe.get_doc(
			{
				"doctype": "Omnichannel Channel",
				"channel_name": f"IG TXN INT {self.run_id}",
				"provider": "Instagram",
				"external_account_id": f"IG_ACCT_{self.run_id}",
				"status": "Connected",
				"is_enabled": 1,
			}
		)
		ch.insert(ignore_permissions=True)
		self._created_channels.append(ch.name)

		cv = frappe.get_doc(
			{
				"doctype": "Omnichannel Conversation",
				"channel": ch.name,
				"provider": "Instagram",
				"external_thread_key": f"ig:{ch.external_account_id}:IGSID_{self.run_id}",
				"page_id": ch.external_account_id,
				"participant_id": f"IGSID_{self.run_id}",
				"participant_name": f"IGSID_{self.run_id}",
				"status": "Open",
			}
		)
		cv.insert(ignore_permissions=True)
		self._created_conversations.append(cv.name)
		self.channel_name = ch.name
		self.account_id = ch.external_account_id
		self.sender_id = cv.participant_id
		self.conversation_name = cv.name
		frappe.db.commit()

	def _current_connection_id(self) -> int:
		rows = frappe.db.sql("SELECT CONNECTION_ID() AS cid", as_dict=True)
		return int((rows[0] or {}).get("cid") or 0)

	def _run_worker(self, func, *args, **kwargs):
		out_q: queue.Queue = queue.Queue()
		th = threading.Thread(
			target=_worker_run,
			args=(self.site, self.sites_path, out_q, func, *args),
			kwargs=kwargs,
			daemon=True,
		)
		th.start()
		th.join(timeout=20)
		self.assertFalse(th.is_alive(), "worker thread timed out")
		status, payload = out_q.get(timeout=5)
		if status == "err":
			raise payload
		return payload

	def _assert_fixture_visible_from_worker(self):
		def _check():
			conv = frappe.db.get_value(
				"Omnichannel Conversation",
				self.conversation_name,
				["name", "channel", "provider"],
				as_dict=True,
			)
			return {
				"conversation": conv,
				"channel_exists": bool(frappe.db.exists("Omnichannel Channel", self.channel_name)),
			}

		payload = self._run_worker(_check)
		self.assertNotEqual(payload["connection_id"], self.main_connection_id)
		self.assertEqual(payload["result"]["conversation"]["name"], self.conversation_name)
		self.assertTrue(payload["result"]["channel_exists"])

	def _insert_message(
		self,
		*,
		conversation_name: str | None = None,
		direction: str,
		text: str,
		external_id: str | None = None,
		idempotency_key: str | None = None,
		delivery_status: str = "Queued",
	) -> str:
		conv_name = conversation_name or self.conversation_name
		doc = frappe.get_doc(
			{
				"doctype": "Omnichannel Message",
				"conversation": conv_name,
				"channel": self.channel_name,
				"provider": "Instagram",
				"direction": direction,
				"message_type": "Text",
				"text_content": text,
				"content": text,
				"delivery_status": delivery_status,
				"external_message_id": external_id,
				"idempotency_key": idempotency_key,
				"sender_external_id": self.account_id if direction == "Outbound" else self.sender_id,
				"sent_at": frappe.utils.now_datetime(),
			}
		)
		doc.insert(ignore_permissions=True)
		self._created_messages.append(doc.name)
		return doc.name

	def _fresh_message(self, name: str):
		def _read():
			return frappe.db.get_value(
				"Omnichannel Message",
				name,
				[
					"name",
					"conversation",
					"external_message_id",
					"idempotency_key",
					"delivery_status",
					"attachment_url",
					"attachment_mime",
				],
				as_dict=True,
			)

		main_site = str(getattr(frappe.local, "site", "") or "")
		payload = self._run_worker(_read)
		self.assertEqual(str(getattr(frappe.local, "site", "") or ""), main_site)
		self.assertNotEqual(payload["connection_id"], self.main_connection_id)
		return payload["result"]

	# --- constraint + canonical reconciliation ---

	def test_unique_external_message_id_constraint_enforced(self):
		self._insert_message(direction="Outbound", text="a", external_id=f"meta-{self.run_id}")
		with self.assertRaises(Exception) as cm:
			self._insert_message(direction="Outbound", text="b", external_id=f"meta-{self.run_id}")
		msg = str(cm.exception).lower()
		self.assertTrue("duplicate" in msg or "unique" in msg or "integrity" in msg)

	def test_early_echo_then_confirmed_history_reconcile_canonical_row(self):
		res_name = self._insert_message(
			direction="Outbound",
			text="hello",
			idempotency_key=f"oc-ig:int:{self.run_id}:001",
			delivery_status="Queued",
		)
		echo_name = self._insert_message(
			direction="Outbound",
			text="hello",
			external_id=f"mid-{self.run_id}",
			delivery_status="Sent",
		)
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"ig-int-{self.run_id}.txt",
				"attached_to_doctype": "Omnichannel Message",
				"attached_to_name": echo_name,
				"is_private": 1,
				"content": "integration-test",
			}
		)
		file_doc.insert(ignore_permissions=True)
		self._created_files.append(file_doc.name)
		owner_doc = frappe.get_doc("Omnichannel Message", echo_name)
		owner_doc.append(
			"attachments",
			{
				"attachment_index": 0,
				"attachment_type": "file",
				"mime_type": "text/plain",
				"file": file_doc.name,
				"status": "Ready",
			},
		)
		owner_doc.save(ignore_permissions=True)
		frappe.db.commit()

		out = self.ig_sync.upsert_instagram_message_from_connector(
			account_id=self.account_id,
			sender_id=self.sender_id,
			row={
				"direction": "outbound",
				"text": "hello",
				"message_id": f"mid-{self.run_id}",
				"idempotency_key": f"oc-ig:int:{self.run_id}:001",
				"timestamp": "2026-11-29T00:00:00Z",
				"attachments": [],
			},
		)
		self.assertEqual(out, {"name": res_name, "status": "duplicate"})

		rows = frappe.get_all(
			"Omnichannel Message",
			filters={"conversation": self.conversation_name},
			fields=["name", "external_message_id", "idempotency_key"],
			limit_page_length=0,
		)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["name"], res_name)
		self.assertEqual(rows[0]["external_message_id"], f"mid-{self.run_id}")
		self.assertEqual(rows[0]["idempotency_key"], f"oc-ig:int:{self.run_id}:001")
		self.assertFalse(frappe.db.exists("Omnichannel Message", echo_name))

		file_after = frappe.db.get_value(
			"File",
			file_doc.name,
			["attached_to_doctype", "attached_to_name"],
			as_dict=True,
		)
		self.assertEqual(file_after.attached_to_doctype, "Omnichannel Message")
		self.assertEqual(file_after.attached_to_name, res_name)

		# Repeated synchronization should stay duplicate and not add rows.
		out2 = self.ig_sync.upsert_instagram_message_from_connector(
			account_id=self.account_id,
			sender_id=self.sender_id,
			row={
				"direction": "outbound",
				"text": "hello",
				"message_id": f"mid-{self.run_id}",
				"idempotency_key": f"oc-ig:int:{self.run_id}:001",
				"timestamp": "2026-11-29T00:00:00Z",
				"attachments": [],
			},
		)
		self.assertEqual(out2, {"name": res_name, "status": "duplicate"})
		self.assertEqual(
			frappe.db.count("Omnichannel Message", {"conversation": self.conversation_name}), 1
		)

	# --- rollback fault injection ---

	def _prepare_reconcile_pair(self, suffix: str) -> tuple[str, str]:
		res_name = self._insert_message(
			direction="Outbound",
			text="hello",
			idempotency_key=f"oc-ig:int:{self.run_id}:{suffix}",
			delivery_status="Queued",
		)
		owner_name = self._insert_message(
			direction="Outbound",
			text="hello",
			external_id=f"mid-{self.run_id}-{suffix}",
			delivery_status="Sent",
		)
		frappe.db.commit()
		return res_name, owner_name

	def _run_reconcile_with_injected_failure(
		self,
		*,
		suffix: str,
		sql_after: str | None = None,
		patch_target=None,
		prepare_fn=None,
	):
		res_name, owner_name = self._prepare_reconcile_pair(suffix)
		if callable(prepare_fn):
			prepare_fn(res_name, owner_name)
			frappe.db.commit()
		row = {
			"direction": "outbound",
			"text": "hello",
			"message_id": f"mid-{self.run_id}-{suffix}",
			"idempotency_key": f"oc-ig:int:{self.run_id}:{suffix}",
			"timestamp": "2026-11-29T00:00:00Z",
			"attachments": [],
		}
		patches = []
		reached = {"hit": False}
		if sql_after is not None:
			orig_sql = self.ig_sync.frappe.db.sql

			def _sql_wrapper(query, values=None, *args, **kwargs):
				out = orig_sql(query, values, *args, **kwargs)
				if sql_after in str(query):
					reached["hit"] = True
					raise RuntimeError(f"injected failure after: {sql_after}")
				return out

			patches.append(patch.object(self.ig_sync.frappe.db, "sql", side_effect=_sql_wrapper))
		if patch_target is not None:
			patches.append(patch_target)

		with ExitStack() as stack:
			for patcher in patches:
				stack.enter_context(patcher)
			with self.assertRaises(RuntimeError):
				self.ig_sync.upsert_instagram_message_from_connector(
					account_id=self.account_id, sender_id=self.sender_id, row=row
				)
		if sql_after is not None:
			self.assertTrue(reached["hit"], f"fault injection was not reached for {sql_after}")
		owner = self._fresh_message(owner_name)
		res = self._fresh_message(res_name)
		self.assertEqual(owner.external_message_id, f"mid-{self.run_id}-{suffix}")
		self.assertEqual(res.external_message_id, None)
		# Prove savepoint rollback survives a later caller commit.
		frappe.db.commit()
		owner_after_commit = self._fresh_message(owner_name)
		res_after_commit = self._fresh_message(res_name)
		self.assertEqual(owner_after_commit.external_message_id, f"mid-{self.run_id}-{suffix}")
		self.assertEqual(res_after_commit.external_message_id, None)

	def test_rollback_after_owner_release_failure(self):
		self._run_reconcile_with_injected_failure(
			suffix="rel", sql_after="SET external_message_id = NULL"
		)

	def test_rollback_after_reservation_attach_failure(self):
		self._run_reconcile_with_injected_failure(
			suffix="attach", sql_after="SET external_message_id = %(external_id)s"
		)

	def test_rollback_during_duplicate_delete_failure(self):
		patch_target = patch.object(
			self.ig_sync.frappe, "delete_doc", side_effect=RuntimeError("inject delete failure")
		)
		self._run_reconcile_with_injected_failure(suffix="delete", patch_target=patch_target)

	def test_rollback_during_metadata_transfer_failure(self):
		reached = {"hit": False}

		def _set_value_wrapper(doctype, name, values=None, **kwargs):
			if doctype == "Omnichannel Message" and isinstance(values, dict):
				reached["hit"] = True
				raise RuntimeError("inject metadata merge failure")
			return original_set_value(doctype, name, values, **kwargs)

		original_set_value = self.ig_sync.frappe.db.set_value
		patch_target = patch.object(
			self.ig_sync.frappe.db, "set_value", side_effect=_set_value_wrapper
		)

		def _prepare_merge(_res_name, owner_name):
			frappe.db.set_value(
				"Omnichannel Message",
				owner_name,
				{"attachment_url": f"https://cdn.example/{self.run_id}.png", "attachment_mime": "image/png"},
				update_modified=False,
			)

		self._run_reconcile_with_injected_failure(
			suffix="merge",
			patch_target=patch_target,
			prepare_fn=_prepare_merge,
		)
		self.assertTrue(reached["hit"], "metadata transfer injection was not reached")

	def test_rollback_during_timestamp_repair_failure(self):
		patch_target = patch.object(
			self.ig_sync,
			"_maybe_repair_null_sent_at",
			side_effect=RuntimeError("inject timestamp repair failure"),
		)
		self._run_reconcile_with_injected_failure(suffix="ts", patch_target=patch_target)

	# --- real threaded concurrency ---

	def _threaded_send(self, text: str, nonce: str, start_barrier: threading.Barrier, out_q: queue.Queue):
		def _worker():
			start_barrier.wait(timeout=5)
			return self.ig_outbound.send_instagram_text(
				conversation_name=self.conversation_name, text=text, client_nonce=nonce
			)

		_worker_run(self.site, self.sites_path, out_q, _worker)

	def _join_workers(self, workers: list[threading.Thread], timeout: float = 20.0) -> None:
		for th in workers:
			th.join(timeout=timeout)
			self.assertFalse(th.is_alive(), f"worker {th.name} timed out")

	def test_concurrent_same_nonce_same_text(self):
		call_counter = {"count": 0}
		lock = threading.Lock()
		barrier = threading.Barrier(2)
		out_q: queue.Queue = queue.Queue()
		adapter = _AdapterStub(call_counter, lock)

		with patch.object(self.ig_outbound, "ensure_omnichannel_agent", return_value=None), patch.object(
			self.ig_outbound, "has_conversation_permission", return_value=True
		), patch.object(self.ig_outbound, "InstagramConnectorAdapter", return_value=adapter):
			t1 = threading.Thread(
				target=self._threaded_send, args=("hello", f"nonce-{self.run_id}", barrier, out_q), daemon=True
			)
			t2 = threading.Thread(
				target=self._threaded_send, args=("hello", f"nonce-{self.run_id}", barrier, out_q), daemon=True
			)
			t1.start()
			t2.start()
			self._join_workers([t1, t2], timeout=15)

		results = [out_q.get(timeout=5), out_q.get(timeout=5)]
		payloads = []
		for status, payload in results:
			if status == "err":
				raise payload
			payloads.append(payload["result"])
		msg_count = frappe.db.count(
			"Omnichannel Message",
			{
				"conversation": self.conversation_name,
				"idempotency_key": self.ig_outbound.build_instagram_text_reservation_key(
					conversation_name=self.conversation_name, client_nonce=f"nonce-{self.run_id}"
				),
			},
		)
		self.assertEqual(msg_count, 1)
		self.assertEqual(call_counter["count"], 1)
		self.assertTrue(any(p.get("ok") for p in payloads))
		message_names = {p.get("message") for p in payloads}
		self.assertEqual(len([m for m in message_names if m]), 1)
		winner = frappe.db.get_value(
			"Omnichannel Message",
			{"conversation": self.conversation_name},
			["idempotency_key", "text_content"],
			as_dict=True,
		)
		self.assertEqual(winner.text_content, "hello")

	def test_concurrent_same_nonce_different_text(self):
		call_counter = {"count": 0}
		lock = threading.Lock()
		barrier = threading.Barrier(2)
		out_q: queue.Queue = queue.Queue()
		adapter = _AdapterStub(call_counter, lock)

		with patch.object(self.ig_outbound, "ensure_omnichannel_agent", return_value=None), patch.object(
			self.ig_outbound, "has_conversation_permission", return_value=True
		), patch.object(self.ig_outbound, "InstagramConnectorAdapter", return_value=adapter):
			t1 = threading.Thread(
				target=self._threaded_send, args=("hello-1", f"nonce-diff-{self.run_id}", barrier, out_q), daemon=True
			)
			t2 = threading.Thread(
				target=self._threaded_send, args=("hello-2", f"nonce-diff-{self.run_id}", barrier, out_q), daemon=True
			)
			t1.start()
			t2.start()
			self._join_workers([t1, t2], timeout=15)

		results = [out_q.get(timeout=5), out_q.get(timeout=5)]
		payloads = []
		for status, payload in results:
			if status == "err":
				payloads.append({"ok": False, "exception": str(payload)})
			else:
				payloads.append(payload["result"])
		conflicts = [p for p in payloads if p.get("conflict")]
		self.assertTrue(conflicts or any("in progress" in str(p) for p in payloads))
		self.assertLessEqual(call_counter["count"], 1)
		msg_count = frappe.db.count(
			"Omnichannel Message",
			{
				"conversation": self.conversation_name,
				"idempotency_key": self.ig_outbound.build_instagram_text_reservation_key(
					conversation_name=self.conversation_name, client_nonce=f"nonce-diff-{self.run_id}"
				),
			},
		)
		self.assertEqual(msg_count, 1)
		winner = frappe.db.get_value(
			"Omnichannel Message",
			{"conversation": self.conversation_name},
			["idempotency_key", "text_content"],
			as_dict=True,
		)
		self.assertIn(winner.text_content, ("hello-1", "hello-2"))

	def _assert_single_canonical(self, *, reservation_name: str, ext_id: str, idem: str):
		rows = frappe.get_all(
			"Omnichannel Message",
			filters={"conversation": self.conversation_name},
			fields=["name", "external_message_id", "idempotency_key", "delivery_status"],
			limit_page_length=0,
		)
		self.assertEqual(len(rows), 1)
		self.assertEqual(rows[0]["name"], reservation_name)
		self.assertEqual(rows[0]["idempotency_key"], idem)
		self.assertEqual(rows[0]["external_message_id"], ext_id)
		self.assertIn(rows[0]["delivery_status"], ("Sent", "Delivered", "Read"))
		self.assertEqual(
			frappe.db.count("Omnichannel Message", {"external_message_id": ext_id}),
			1,
		)
		self.assertEqual(
			frappe.db.count("Omnichannel Message", {"idempotency_key": idem}),
			1,
		)

	def _prepare_race_fixture(self, suffix: str):
		idem = f"oc-ig:int:{self.run_id}:{suffix}"
		ext_id = f"mid-{self.run_id}-{suffix}"
		res_name = self._insert_message(
			direction="Outbound",
			text="hello",
			idempotency_key=idem,
			delivery_status="Queued",
		)
		self._insert_message(
			direction="Outbound",
			text="hello",
			external_id=ext_id,
			delivery_status="Delivered",
		)
		frappe.db.commit()
		return res_name, idem, ext_id

	def test_history_adoption_first_then_outbound_finalization(self):
		res_name, idem, ext_id = self._prepare_race_fixture("hist-first")
		history_result = self.ig_sync.upsert_instagram_message_from_connector(
			account_id=self.account_id,
			sender_id=self.sender_id,
			row={
				"direction": "outbound",
				"text": "hello",
				"message_id": ext_id,
				"idempotency_key": idem,
				"timestamp": "2026-11-29T00:00:00Z",
				"attachments": [],
			},
		)
		finalize_result = self.ig_outbound._finalize_after_accept(
			msg_name=res_name,
			conversation_name=self.conversation_name,
			text="hello",
			sent_at=frappe.utils.now_datetime(),
			raw_message_id=ext_id,
		)
		self.assertEqual(history_result, {"name": res_name, "status": "duplicate"})
		self.assertTrue(finalize_result.get("ok") or finalize_result.get("uncertain") is True)
		self._assert_single_canonical(reservation_name=res_name, ext_id=ext_id, idem=idem)

	def test_outbound_finalization_first_then_history_adoption(self):
		res_name, idem, ext_id = self._prepare_race_fixture("finalize-first")
		finalize_result = self.ig_outbound._finalize_after_accept(
			msg_name=res_name,
			conversation_name=self.conversation_name,
			text="hello",
			sent_at=frappe.utils.now_datetime(),
			raw_message_id=ext_id,
		)
		history_result = self.ig_sync.upsert_instagram_message_from_connector(
			account_id=self.account_id,
			sender_id=self.sender_id,
			row={
				"direction": "outbound",
				"text": "hello",
				"message_id": ext_id,
				"idempotency_key": idem,
				"timestamp": "2026-11-29T00:00:00Z",
				"attachments": [],
			},
		)
		self.assertTrue(finalize_result.get("ok") or finalize_result.get("uncertain") is True)
		self.assertEqual(history_result, {"name": res_name, "status": "duplicate"})
		self._assert_single_canonical(reservation_name=res_name, ext_id=ext_id, idem=idem)

	def test_concurrent_history_adoption_and_outbound_finalization(self):
		res_name, idem, ext_id = self._prepare_race_fixture("concurrent")
		out_q: queue.Queue = queue.Queue()
		finalize_entered = threading.Event()
		history_can_run = threading.Event()

		def _history():
			history_can_run.wait(timeout=8)
			return self.ig_sync.upsert_instagram_message_from_connector(
				account_id=self.account_id,
				sender_id=self.sender_id,
				row={
					"direction": "outbound",
					"text": "hello",
					"message_id": ext_id,
					"idempotency_key": idem,
					"timestamp": "2026-11-29T00:00:00Z",
					"attachments": [],
				},
			)

		def _finalize():
			orig = self.ig_outbound._safe_set_message_delivery

			def _wrapped(msg_name, values, **kwargs):
				finalize_entered.set()
				history_can_run.set()
				return orig(msg_name, values, **kwargs)

			with patch.object(self.ig_outbound, "_safe_set_message_delivery", side_effect=_wrapped):
				return self.ig_outbound._finalize_after_accept(
					msg_name=res_name,
					conversation_name=self.conversation_name,
					text="hello",
					sent_at=frappe.utils.now_datetime(),
					raw_message_id=ext_id,
				)

		t1 = threading.Thread(
			target=_worker_run,
			args=(self.site, self.sites_path, out_q, _history),
			daemon=True,
		)
		t2 = threading.Thread(
			target=_worker_run,
			args=(self.site, self.sites_path, out_q, _finalize),
			daemon=True,
		)
		t1.start()
		t2.start()
		self.assertTrue(finalize_entered.wait(timeout=8), "finalization boundary was not reached")
		self._join_workers([t1, t2], timeout=20)

		worker_results = []
		for _ in range(2):
			status, payload = out_q.get(timeout=5)
			if status == "err":
				raise payload
			worker_results.append(payload["result"])
		self.assertEqual(len(worker_results), 2)
		self._assert_single_canonical(reservation_name=res_name, ext_id=ext_id, idem=idem)

