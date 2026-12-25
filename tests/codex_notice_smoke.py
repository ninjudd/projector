"""Run an opt-in advisory-steer and queued-follow-up test on a disposable local Codex thread.

Requires a running native Codex daemon. Starts two short model turns in a temporary directory,
archives the thread afterward, and changes no hook trust or installed configuration.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time

from projector.codex_notice import Connection, send


def main() -> None:
    executable = shutil.which("codex")
    if executable is None:
        raise RuntimeError("native Codex is required")
    version = subprocess.run([executable, "app-server", "daemon", "version"], check=True,
                             capture_output=True, text=True, timeout=5)
    path = json.loads(version.stdout)["socketPath"]
    connection = Connection(path, time.monotonic() + 15)
    thread = None
    try:
        connection.call("initialize", {"clientInfo": {"name": "projector-notice-smoke", "version": "1"},
                                        "capabilities": {"experimentalApi": True}})
        connection.send({"method": "initialized", "params": {}})
        with tempfile.TemporaryDirectory(prefix="projector-notice-smoke-") as directory:
            thread = connection.call("thread/start", {"cwd": directory, "sandbox": "read-only",
                                                       "approvalPolicy": "never"})["thread"]["id"]
            first = connection.call("turn/start", {"threadId": thread, "input": [{"type": "text", "text":
                "This is a disposable queue-delivery test. Use a tool to wait 15 seconds, then finish this turn. "
                "If an advisory notice arrives, acknowledge it and end the turn. Do not read project files, "
                "use the network, change files, or start other work."}]})["turn"]["id"]
            payload = "PROJECTOR_SMOKE_QUEUED_PAYLOAD: reply only QUEUE_DELIVERED and finish."
            subprocess.run([executable, "queue", "--thread", thread, "--message", payload, "--resume"],
                           check=True, capture_output=True, timeout=10)
            result = send({"executable": executable, "cwd": directory, "thread_id": thread},
                          "PROJECTOR_SMOKE_QUEUE_NOTICE: a test message is queued. Please end your turn to receive it.")
            if result != {"state": "accepted", "turn_id": first}:
                raise RuntimeError(f"active notice not accepted: {result}")
            print("PASS: notice accepted by the original active turn", flush=True)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                connection.deadline = time.monotonic() + 5
                turns = connection.call("thread/turns/list", {"threadId": thread, "limit": 2,
                                                               "sortDirection": "desc", "itemsView": "full"})["data"]
                if len(turns) >= 2 and all(turn["status"] == "completed" for turn in turns):
                    if (turns[0]["id"] != first and payload in json.dumps(turns[0])
                            and "PROJECTOR_SMOKE_QUEUE_NOTICE" in json.dumps(turns[1])):
                        print("PASS: original turn ended and full queued input arrived in the next turn", flush=True)
                        return
                    raise RuntimeError("notice and queued input did not occupy their expected turns")
                time.sleep(0.25)
            raise RuntimeError("queued follow-up did not complete within two minutes")
    finally:
        try:
            if thread is not None:
                connection.deadline = time.monotonic() + 10
                connection.call("thread/archive", {"threadId": thread})
        finally:
            connection.close()


if __name__ == "__main__":
    main()
