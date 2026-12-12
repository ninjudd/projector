"""Advisory steering through the existing local Codex daemon."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import stat
import struct
import subprocess
import time
from pathlib import Path


class Rejected(Exception):
    pass


class Connection:
    def __init__(self, path: str, deadline: float):
        self.deadline = deadline
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.stream = None
        self.sequence = 0
        try:
            self.timeout()
            self.socket.connect(path)
            self.stream = self.socket.makefile("rb")
            key = base64.b64encode(os.urandom(16)).decode()
            self.socket.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
                                 f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                                 "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            response = self.line()
            headers = {}
            size = len(response)
            while line := self.line():
                size += len(line)
                if size > 16384:
                    raise ValueError("oversized handshake")
                if line == b"\r\n":
                    break
                name, value = line.decode("ascii").split(":", 1)
                headers[name.lower()] = value.strip()
            expected = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            if (response.split()[1:2] != [b"101"] or headers.get("sec-websocket-accept") != expected
                    or headers.get("upgrade", "").lower() != "websocket"):
                raise ValueError("invalid WebSocket handshake")
        except BaseException:
            self.close()
            raise

    def timeout(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.socket.settimeout(remaining)

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()
        self.socket.close()

    def send(self, value: dict | bytes, opcode: int = 1) -> None:
        payload = value if isinstance(value, bytes) else json.dumps(value).encode()
        size = len(payload)
        if size < 126:
            length = bytes([size])
        elif size < 65536:
            length = b"\x7e" + struct.pack("!H", size)
        else:
            length = b"\x7f" + struct.pack("!Q", size)
        mask = os.urandom(4)
        frame = bytes([0x80 | opcode, length[0] | 0x80]) + length[1:] + mask
        self.timeout()
        self.socket.sendall(frame + bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload)))

    def read(self, size: int) -> bytes:
        result = bytearray()
        while len(result) < size:
            self.timeout()
            value = self.stream.read1(size - len(result))
            if not value:
                raise EOFError
            result.extend(value)
        return bytes(result)

    def line(self) -> bytes:
        result = bytearray()
        while len(result) < 4096:
            result.extend(self.read(1))
            if result.endswith(b"\n"):
                return bytes(result)
        raise ValueError("oversized handshake line")

    def receive(self) -> dict:
        message = bytearray()
        started = False
        while True:
            first, second = self.read(2)
            opcode, final = first & 15, bool(first & 128)
            if first & 112 or second & 128:
                raise ValueError("invalid server frame")
            length = second & 127
            if length == 126:
                length = struct.unpack("!H", self.read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self.read(8))[0]
            if length + len(message) > 2 * 1024 * 1024:
                raise ValueError("oversized server message")
            payload = self.read(length)
            if opcode == 8:
                raise EOFError
            if opcode in (9, 10):
                if not final or length > 125:
                    raise ValueError("invalid control frame")
                if opcode == 9:
                    self.send(payload, 10)
                continue
            if opcode != (0 if started else 1):
                raise ValueError("invalid message frame")
            started = True
            message.extend(payload)
            if final:
                result = json.loads(message)
                if not isinstance(result, dict):
                    raise ValueError("expected RPC object")
                return result

    def call(self, method: str, params: dict) -> dict:
        self.sequence += 1
        self.send({"id": self.sequence, "method": method, "params": params})
        while True:
            reply = self.receive()
            if reply.get("id") == self.sequence:
                if "error" in reply:
                    raise Rejected
                return reply["result"]

    def turn(self, session: str) -> str | None:
        thread = self.call("thread/read", {"threadId": session, "includeTurns": False})["thread"]
        if thread.get("id") != session:
            raise ValueError("wrong thread")
        if thread["status"]["type"] != "active":
            return None
        turns = self.call("thread/turns/list", {"threadId": session, "limit": 1,
                                               "sortDirection": "desc", "itemsView": "notLoaded"})["data"]
        if turns and turns[0].get("status") == "inProgress" and isinstance(turns[0].get("id"), str):
            return turns[0]["id"]
        return None


def send(record: dict, text: str, *, run=subprocess.run, connect=Connection, timeout: float = 5) -> dict:
    deadline = time.monotonic() + timeout
    connection = None
    written = False
    stage = "daemon discovery"
    try:
        result = run([record["executable"], "app-server", "daemon", "version"], cwd=record["cwd"],
                     capture_output=True, text=True, timeout=min(2, timeout))
        if result.returncode:
            return {"state": "unavailable", "reason": "daemon discovery failed"}
        path = Path(json.loads(result.stdout)["socketPath"])
        if not path.is_absolute() or not hasattr(os, "getuid"):
            return {"state": "unavailable", "reason": "local Unix socket unavailable"}
        info = path.lstat()
        if info.st_uid != os.getuid():
            return {"state": "unavailable", "reason": "socket locator has another owner"}
        path = path.resolve(strict=True)
        info = path.stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            return {"state": "unavailable", "reason": "socket has another owner or type"}
        stage = "local connection"
        connection = connect(str(path), deadline)
        stage = "initialization"
        connection.call("initialize", {"clientInfo": {"name": "projector-notice", "version": "1"},
                                        "capabilities": {"experimentalApi": True}})
        connection.send({"method": "initialized", "params": {}})
        previous = None
        for _ in range(2):
            stage = "active turn lookup"
            turn = connection.turn(record["thread_id"])
            if not turn:
                return {"state": "idle"}
            if turn == previous:
                return {"state": "rejected", "turn_id": turn}
            written = True
            stage = "steering"
            try:
                result = connection.call("turn/steer", {"threadId": record["thread_id"], "expectedTurnId": turn,
                                                        "input": [{"type": "text", "text": text}]})
            except Rejected:
                written = False
                previous = turn
                continue
            return {"state": "accepted" if result.get("turnId") == turn else "uncertain", "turn_id": turn}
        return {"state": "rejected"}
    except (OSError, ValueError, KeyError, TypeError, EOFError, Rejected, subprocess.TimeoutExpired) as error:
        return {"state": "uncertain" if written else "unavailable",
                "reason": f"{stage}: {type(error).__name__}"}
    finally:
        if connection is not None:
            connection.close()
