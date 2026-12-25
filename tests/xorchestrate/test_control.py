"""Exercise durable requests and lifecycle decisions across separate host invocations."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tools.xorchestrate.control import Session
from tools.xorchestrate.transport import RemoteError


class ControlTest(unittest.TestCase):
    def setUp(self):
        self.identity, self.project, self.key = (str(uuid4()) for _ in range(3))
        self.directory = Path(self.enterContext(TemporaryDirectory())) / self.identity
        self.directory.mkdir(mode=0o700)
        setup = json.dumps({"orchestration_id": self.identity})
        (self.directory / "binding.json").write_text(json.dumps(
            {"project": self.project, "request": {"orchestration_id": self.identity}}))
        (self.directory / "setup.json").write_text(setup)
        (self.directory / "secrets.json").write_text("{}")
        self.snapshot = {"removed": False, "stale": False, "positions": {"events": 0, "telemetry": 0},
                         "setup_sha256": hashlib.sha256(setup.encode()).hexdigest(), "termination": None}
        self.registry = self.enterContext(patch.object(Session, "store", return_value=self.snapshot))
        self.worker = Mock()

    def reopen(self):
        session = Session(self.directory, self.project)
        session.worker = self.worker
        return session

    def test_retry_after_lost_result_and_local_replay_preserve_request_identity(self):
        response = {"work": {"id": "work1"}, "request_id": self.key}
        self.worker.call.side_effect = [RemoteError(), response]
        args = ("work", {"goal": "Review"}, self.key, {"accepting_work": True})
        with self.assertRaises(RemoteError):
            self.reopen().submit(*args)
        self.snapshot["stale"] = True
        with self.assertRaisesRegex(RuntimeError, "admission"):
            self.reopen().submit(*args)
        self.snapshot["stale"] = False
        for _ in range(2):
            self.assertEqual(response, self.reopen().submit(*args))
        calls = self.worker.call.call_args_list
        self.assertEqual(2, len(calls))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(self.key, calls[0].args[1]["request_id"])
        with self.assertRaises(ValueError):
            self.reopen().submit("assign", {}, self.key, {})
        with self.assertRaises(ValueError):
            self.reopen().submit(*args, origin={"human": "other"})

    def test_only_pending_requests_can_recover_lost_receipts_during_shutdown(self):
        work = ("work", {"goal": "Review"}, self.key)
        receipt = {"request_id": self.key, "work": {"id": "work1"}}
        drain_key = str(uuid4())
        running = {"state": "running", "accepting_work": True, "operations": ["terminate"]}
        draining = {"state": "draining", "accepting_work": False, "ready": False}
        self.worker.call.side_effect = [RemoteError(), {"request_id": drain_key}, RemoteError(503), receipt]
        with self.assertRaises(RemoteError):
            self.reopen().submit(*work, running)
        self.reopen().submit("terminate", {"deadline": "2026-12-26T18:30:00Z"}, drain_key, running)

        # Neither local intent nor a storage outage guarantees receipt-only replay.
        for status in (running, {**running, "ready": False, "accepting_work": False}):
            with self.assertRaisesRegex(RuntimeError, "admission"):
                self.reopen().submit(*work, status)
        with self.assertRaisesRegex(RuntimeError, "admission"):
            self.reopen().submit("work", work[1], str(uuid4()), draining)
        with self.assertRaises(RemoteError) as pending:
            self.reopen().submit(*work, draining)
        self.assertEqual(503, pending.exception.status)

        self.snapshot["termination"] = {"state": "terminated", "outcome": "confirmed", "request_id": drain_key}
        terminated = {**draining, "state": "terminated"}
        self.assertEqual(receipt, self.reopen().submit(*work, terminated))
        self.assertEqual(receipt, self.reopen().submit(*work, terminated))
        initial, _, retry, recovered = self.worker.call.call_args_list
        self.assertEqual(initial, retry)
        self.assertEqual(initial, recovered)

    def test_routed_message_rejects_unrelated_receipt_and_retries_under_original_key(self):
        self.worker.call.side_effect = [{"request_id": "unrelated"}, {"request_id": self.key}]
        args = ("route", {"body": "Review", "destination": {"actor": "primary"}}, self.key, {})
        with self.assertRaises(RemoteError):
            self.reopen().submit(*args)
        self.assertEqual({"request_id": self.key}, self.reopen().submit(*args))
        self.assertEqual(self.key, self.worker.call.call_args.args[1]["request_id"])

    def test_drain_survives_reopen_and_removal_waits_for_both_feeds(self):
        closing = {"deadline": "2026-12-26T18:30:00Z", "reason": "assignment_complete"}
        self.worker.call.return_value = {"request_id": self.key, "state": "draining"}
        self.reopen().submit("terminate", closing, self.key, {"operations": ["terminate"]})
        receipt = {"request_id": self.key, "state": "terminated", "outcome": "confirmed", "orchestration_id": self.identity,
                   "durable_positions": {"events": 1, "telemetry": 17}, "publication_pending": True}
        session = self.reopen()
        with self.assertRaisesRegex(RuntimeError, "admission"):
            session.submit("work", {"goal": "More work"}, str(uuid4()), {})
        with patch("tools.xorchestrate.docker.remove") as remove:
            self.worker.call.side_effect = [receipt, {"events": []}]
            with self.assertRaisesRegex(RuntimeError, "pending"):
                session.termination()
            with self.assertRaisesRegex(RuntimeError, "confirmed"):
                session.remove(False)
            remove.assert_not_called()
            calls = []

            def store(action, **data):
                calls.append(action)
                if action == "ingest":
                    self.snapshot["positions"][data["stream"]] = data["next"]
                    return self.snapshot["positions"]
                return self.snapshot

            self.registry.side_effect = store
            self.worker.call.side_effect = [receipt, {"events": [{"seq": 1, "type": "work.created"}]},
                                            {"events": [], "next_after": 17}]
            self.assertEqual(receipt, session.termination())
            session.remove(False)
            self.assertEqual(["session", "ingest", "ingest", "receipt", "removed"], calls)
            self.assertEqual(receipt["durable_positions"], self.snapshot["positions"])
            remove.assert_called_once_with(self.directory, force=False)

    def test_expired_uncommitted_drain_releases_admission_only_after_definitive_rejection(self):
        new_key = str(uuid4())
        old = {"deadline": "2026-12-26T12:00:00Z"}
        fresh = {"deadline": "2026-12-26T12:10:00Z"}
        status = {"operations": ["terminate"]}
        self.worker.call.side_effect = [RemoteError(), RemoteError(400), {"state": "draining", "request_id": new_key}]
        with self.assertRaises(RemoteError):
            self.reopen().submit("terminate", old, self.key, status)
        with self.assertRaisesRegex(RuntimeError, "already requested"):
            self.reopen().submit("terminate", fresh, new_key, status)
        with self.assertRaises(RemoteError) as rejection:
            self.reopen().submit("terminate", old, self.key, status)
        self.assertEqual(400, rejection.exception.status)
        result = self.reopen().submit("terminate", fresh, new_key, status)
        self.assertEqual(new_key, result["request_id"])

    def test_wrong_session_receipt_cannot_authorize_cleanup(self):
        self.worker.call.return_value = {"state": "terminated", "outcome": "confirmed",
                                         "orchestration_id": "other", "durable_positions": {"events": 0, "telemetry": 0}}
        with self.assertRaises(RemoteError):
            self.reopen().termination()
        self.assertIsNone(self.snapshot["termination"])
