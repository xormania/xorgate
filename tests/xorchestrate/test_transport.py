"""Exercise stdlib HTTP and SSE framing without a daemon or a live bearer credential."""
import io
import json
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

from tools.xorchestrate.transport import RemoteError, Worker, normalize, subscribe

HUB = "http://127.0.0.1:8081/.well-known/mercure"
TOPIC = "https://control.example.test/runs/review-42"


class Socket:
    def __init__(self, status, body, media="application/json", headers=""):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = f"HTTP/1.1 {status} Reply\r\n{headers}Content-Type: {media}\r\nContent-Length: {len(raw)}\r\n\r\n"
        self.response = io.BytesIO(headers.encode() + raw)
        self.sent = bytearray()

    def sendall(self, data):
        self.sent.extend(data)

    def makefile(self, mode):
        return self.response

    def close(self):
        pass


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.worker = Worker("http://127.0.0.1:8080", "test-token", "review-42")
        self.replies = []
        connection = patch.object(HTTPConnection, "connect", lambda conn: setattr(conn, "sock", self.replies.pop(0)))
        connection.start()
        self.addCleanup(connection.stop)

    def test_legacy_probe_is_limited_to_missing_status_and_does_not_claim_readiness(self):
        probe = Socket(200, {"events": []})
        self.replies.extend([Socket(404, {}), probe, Socket(401, {"error": "private"}), Socket(200, {"events": []})])
        response = self.worker.call("status", {})
        self.assertIsNone(response["ready"])
        self.assertTrue(response["legacy"])
        self.assertIn(b"GET /v1/events?after=0&limit=1 ", probe.sent)
        self.assertIn(b"Authorization: Bearer test-token", probe.sent)
        with self.assertRaises(RemoteError) as error:
            self.worker.call("status", {})
        self.assertEqual(401, error.exception.status)
        self.assertNotIn("private", str(error.exception))

    def test_identity_and_types_checked_before_trusting_readiness(self):
        status = dict(orchestration_id="review-42", state="running", ready=True, accepting_work=True,
                      publication="pending", operations=["create_work"])
        self.replies.extend([Socket(200, {**status, "orchestration_id": "other"}),
                             Socket(200, {**status, "ready": "false"}), Socket(200, status)])
        for _ in range(2):
            with self.assertRaises(RemoteError):
                self.worker.call("status", {})
        self.assertEqual(status, self.worker.call("status", {}))

    def test_addressed_turn_and_lost_response_retry_keep_the_wire_key(self):
        turn = Socket(200, {"operation_id": "op1"})
        turn.response = io.BytesIO()  # Command sent, no reply. Only a caller can choose to replay.
        retry = Socket(200, {"operation_id": "op1"})
        self.replies.extend([turn, retry, Socket(202, b"")])
        payload = dict(session_id="982e40ca3419487ab5d81fa885b8a42d", message={"text": "Check rollback."},
                       idempotency_key="turn-18")
        with self.assertRaises(RemoteError) as error:
            self.worker.call("send", payload)
        self.assertEqual(0, error.exception.status)
        self.assertIn(b"POST /v1/sessions/982e40ca3419487ab5d81fa885b8a42d/messages ", turn.sent)
        self.assertEqual({"message": payload["message"], "idempotency_key": "turn-18"},
                         json.loads(turn.sent.split(b"\r\n\r\n")[1]))
        self.assertEqual({"operation_id": "op1"}, self.worker.call("send", payload))
        self.assertEqual(turn.sent, retry.sent)
        self.assertEqual({}, self.worker.call("terminate", {"idempotency_key": "end-19"}))

    def test_path_injection_redirect_and_oversize_response_do_not_reach_another_target(self):
        self.replies.append(Socket(200, {}))
        with self.assertRaises(ValueError):
            self.worker.call("inspect", {"work_id": "../status"})
        self.replies = [Socket(307, {}, headers="Location: https://other.example.test/\r\n"),
                        Socket(200, b"{}" + b" " * (4 * 1024 * 1024))]
        for code in (307, 0):
            with self.assertRaises(RemoteError) as error:
                self.worker.call("inspect", {"work_id": "W"})
            self.assertEqual(code, error.exception.status)

    def test_private_stream_replay_joins_observation_id_and_rejects_wrong_orchestration(self):
        fields = {"event_type": "native.native_notification", "text": "echo:Check rollback."}
        history = dict(fields, sequence=48, event_id="native:c118", context={"actor": "primary"})
        live = dict(fields, seq=48, type="telemetry", observation_id="native:c118", actor="primary",
                    event_id="urn:xorchestrate:48c2", orchestration_id="review-42")
        raw = b": keepalive\n\n" + b"".join(
            b"data: " + json.dumps(row).encode().replace(b", ", b",\r\ndata: ") + b"\r\n\r\n"
            for row in (live, {**live, "orchestration_id": "other"}))
        stream = Socket(200, raw, "text/event-stream; charset=utf-8")
        self.replies.append(stream)
        opening = []
        updates = subscribe(HUB, TOPIC, "subscriber", "review-42", on_open=lambda: opening.append(bytes(stream.sent)))
        self.addCleanup(updates.close)
        first = next(updates)
        self.assertIn(b"GET /.well-known/mercure?topic=https%3A%2F%2Fcontrol.example.test%2Fruns%2Freview-42 ", opening[0])
        self.assertIn(b"Authorization: Bearer subscriber", stream.sent)
        self.assertEqual(normalize("review-42", "telemetry", history),
                         normalize("review-42", "telemetry", first, live=True))
        with self.assertRaises(RemoteError):
            next(updates)

    def test_partial_frame_cannot_advance_history(self):
        self.replies.append(Socket(200, b'data: {"orchestration_id":"review-42","event_id":"evt"}\n',
                                   "text/event-stream"))
        self.assertEqual([], list(subscribe(HUB, TOPIC, "subscriber", "review-42")))
        event = {"seq": 3, "type": "work.created", "work_id": "W"}
        self.assertEqual(normalize("review-42", "events", event),
                         normalize("review-42", "events", dict(event, orchestration_id="review-42",
                                   event_id="urn:xorchestrate:2f71"), live=True))
        with self.assertRaises(RemoteError):
            normalize("review-42", "events", dict(event, seq=True))
