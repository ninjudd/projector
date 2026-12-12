from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from projector import codex_notice as notice


@unittest.skipUnless(hasattr(socket, "AF_UNIX") and hasattr(os, "getuid"),
                     "local Codex notices need Unix sockets and user ownership")
class NoticeTests(unittest.TestCase):
    @contextlib.contextmanager
    def server(self, respond, *, fragments=False):
        with tempfile.TemporaryDirectory(prefix="notice-", dir="/tmp") as temporary:
            path = Path(temporary) / "server.sock"
            calls, failures = [], []
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(3)

            def serve():
                try:
                    with listener.accept()[0] as connection:
                        connection.settimeout(3)
                        stream = connection.makefile("rb")
                        with stream:
                            headers = {}
                            while line := stream.readline():
                                if line == b"\r\n":
                                    break
                                if b":" in line:
                                    key, value = line.decode().split(":", 1)
                                    headers[key.lower()] = value.strip()
                            accept = base64.b64encode(hashlib.sha1(
                                (headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                            connection.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                                f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())

                            def frame(payload, opcode=1, final=True):
                                first = opcode | (128 if final else 0)
                                length = len(payload)
                                header = bytes([first, length]) if length < 126 else bytes([first, 126]) + struct.pack("!H", length)
                                connection.sendall(header + payload)

                            while prefix := stream.read(2):
                                first, second = prefix
                                if not second & 128:
                                    raise AssertionError("client did not mask its frame")
                                length = second & 127
                                if length == 126:
                                    length = struct.unpack("!H", stream.read(2))[0]
                                elif length == 127:
                                    length = struct.unpack("!Q", stream.read(8))[0]
                                mask = stream.read(4)
                                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(stream.read(length)))
                                if first & 15 == 10:
                                    self.assertEqual(b"ping", payload)
                                    continue
                                request = json.loads(payload)
                                calls.append(request)
                                if "id" not in request:
                                    continue
                                reply = respond(request)
                                if reply is None:
                                    return
                                payload = json.dumps({"id": request["id"], **reply}).encode()
                                if fragments:
                                    frame(payload[:7], final=False)
                                    frame(b"ping", opcode=9)
                                    frame(payload[7:], opcode=0)
                                else:
                                    frame(payload)
                except BaseException as error:
                    if not isinstance(error, TimeoutError) or calls:
                        failures.append(error)

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            try:
                yield path, calls
            finally:
                worker.join(4)
                listener.close()
                self.assertFalse(worker.is_alive(), "notice connection did not close")
                if failures:
                    raise failures[0]

    def send(self, path, text="Waiting: 1 inbox update. Please end your turn."):
        run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps({"socketPath": str(path)}), ""))
        result = notice.send({"executable": "codex", "cwd": str(path.parent), "thread_id": "fixture"}, text, run=run)
        self.assertEqual(["app-server", "daemon", "version"], run.call_args.args[0][1:])
        return result

    def responses(self, request):
        method = request["method"]
        if method == "thread/read":
            return {"result": {"thread": {"id": "fixture", "status": {"type": "active"}}}}
        if method == "thread/turns/list":
            return {"result": {"data": [{"id": "working-turn", "status": "inProgress"}]}}
        if method == "turn/steer":
            return {"result": {"turnId": request["params"]["expectedTurnId"]}}
        return {"result": {}}

    def test_active_turn_receives_only_a_notice_on_its_existing_server(self):
        with self.server(self.responses, fragments=True) as (path, calls):
            result = self.send(path, "Waiting: " + "update " * 80)
        self.assertEqual("accepted", result["state"])
        steer = [r for r in calls if r["method"] == "turn/steer"]
        self.assertEqual(1, len(steer))
        self.assertEqual("fixture", steer[0]["params"]["threadId"])
        self.assertEqual("working-turn", steer[0]["params"]["expectedTurnId"])
        self.assertFalse(any(r["method"] in ("thread/start", "thread/resume", "turn/start") for r in calls))

    def test_idle_and_wrong_server_sessions_are_never_steered_or_resumed(self):
        for thread in ({"id": "fixture", "status": {"type": "notLoaded"}},
                       {"id": "different", "status": {"type": "active"}}):
            with self.subTest(thread=thread):
                def respond(request):
                    return {"result": {"thread": thread}} if request["method"] == "thread/read" else self.responses(request)
                with self.server(respond) as (path, calls):
                    self.assertIn(self.send(path)["state"], ("idle", "unavailable"))
                self.assertFalse(any(r["method"] == "turn/steer" for r in calls))

    def test_rejected_turn_is_read_once_more_without_repeating_a_steer_to_that_turn(self):
        def respond(request):
            if request["method"] == "turn/steer":
                return {"error": {"code": -32600, "message": "stale turn"}}
            return self.responses(request)
        with self.server(respond) as (path, calls):
            self.assertEqual("rejected", self.send(path)["state"])
        self.assertEqual(1, sum(r["method"] == "turn/steer" for r in calls))
        self.assertEqual(2, sum(r["method"] == "thread/read" for r in calls))

    def test_lost_steer_response_is_uncertain_without_queue_fallback_or_second_send(self):
        def respond(request):
            return None if request["method"] == "turn/steer" else self.responses(request)
        with self.server(respond) as (path, calls):
            self.assertEqual("uncertain", self.send(path)["state"])
        self.assertEqual(1, sum(r["method"] == "turn/steer" for r in calls))

    def test_a_replacement_active_turn_gets_one_retry_after_definite_rejection(self):
        reads = 0
        def respond(request):
            nonlocal reads
            if request["method"] == "thread/turns/list":
                reads += 1
                return {"result": {"data": [{"id": f"turn-{reads}", "status": "inProgress"}]}}
            if request["method"] == "turn/steer" and reads == 1:
                return {"error": {"code": -32600, "message": "turn changed"}}
            return self.responses(request)
        with self.server(respond) as (path, calls):
            self.assertEqual("accepted", self.send(path)["state"])
        self.assertEqual(["turn-1", "turn-2"], [r["params"]["expectedTurnId"] for r in calls if r["method"] == "turn/steer"])

    def test_missing_socket_leaves_durable_delivery_alone(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.assertEqual("unavailable", self.send(Path(temporary) / "missing.sock")["state"])

    def test_native_locator_can_be_a_user_owned_symlink_to_the_daemon_socket(self):
        with self.server(self.responses) as (path, calls):
            alias = path.parent / "current.sock"
            alias.symlink_to(path)
            self.assertEqual("accepted", self.send(alias)["state"])
