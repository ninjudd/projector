from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import config, recaps, runtime, runtime_backends, session_metadata, watch
from .inbox import locked, read_json, write_json


def source(root: Path, name: str, backend: str, metadata: session_metadata.SessionMetadata) -> session_metadata.Conversation:
    metadata.read({name: backend})
    return metadata.conversation(root, name, backend)


def wanted(root: Path, name: str, request: dict, current: session_metadata.Conversation, now: float, generation: str) -> bool:
    folder = watch.session_folder(root, name)
    pending = recaps.load(folder / "recap-request.json") or {}
    attempt = recaps.load(folder / "recap-attempt.json") or {}
    try:
        enabled = config.load(Path(request["cwd"])).setting("console.recaps.generate") is not False
    except (config.ConfigError, OSError, ValueError):
        return False
    return (attempt.get("generation") == generation and attempt.get("lease_until", 0) > now
            and pending.get("expires_at", 0) > now and enabled and current.ready and current.idle
            and current.session == request["session"] and current.backend == request["backend"]
            and current.epoch == request["epoch"] and current.revision == request["revision"])


async def run(root: Path, name: str, generation: str) -> None:
    folder = watch.session_folder(root, name)
    request = recaps.load(folder / "recap-request.json") or {}
    metadata = session_metadata.SessionMetadata()
    backend = request.get("backend")
    if backend not in ("claude", "codex"):
        return
    started = time.monotonic()
    task = None
    try:
        current = source(root, name, backend, metadata)
        while not current.ready and time.monotonic() - started < recaps.LIFETIME:
            before = [(key, item.reader.offset) for key, item in metadata.conversations.items()]
            current = source(root, name, backend, metadata)
            if before == [(key, item.reader.offset) for key, item in metadata.conversations.items()]:
                break
            await asyncio.sleep(0)
        if not wanted(root, name, request, current, time.time(), generation):
            raise recaps.InvalidRecap("Recap demand or source changed")
        cached = recaps.load(folder / "recap.json") or {}
        if recaps.valid(cached, current) and cached.get("revision") == current.revision:
            recaps.finish(root, name, generation, time.time())
            return
        options = {"cwd": request["cwd"], "model": current.model, "provider": current.provider}
        native = runtime.record(folder)
        if native.get("executable"):
            options["executable"] = native["executable"]
        generate = runtime_backends.recap_claude if backend == "claude" else runtime_backends.recap_codex
        task = asyncio.create_task(generate(options, recaps.prompt(current), recaps.SCHEMA))
        while not task.done():
            remaining = recaps.LIFETIME - (time.monotonic() - started)
            if remaining <= 0:
                raise runtime_backends.RecapError("Recap request exceeded 40 seconds")
            await asyncio.wait({task}, timeout=min(.5, remaining))
            latest = source(root, name, backend, metadata)
            if not wanted(root, name, request, latest, time.time(), generation):
                raise recaps.InvalidRecap("Recap demand or source changed")
        result = recaps.output(task.result())
        with locked(folder):
            latest = source(root, name, backend, metadata)
            if not wanted(root, name, request, latest, time.time(), generation):
                raise recaps.InvalidRecap("Recap source changed before publication")
            attempt = recaps.load(folder / "recap-attempt.json") or {}
            if attempt.get("generation") != generation:
                return
            chosen = (latest.native if latest.native and latest.native["revision"] == latest.revision else
                      {"source": "generated", "revision": latest.revision, "through_at": latest.through_at,
                       "generated_at": time.time(), **result})
            write_json(folder / "recap.json", recaps.recap(latest, chosen))
        recaps.finish(root, name, generation, time.time())
    except (Exception, asyncio.CancelledError) as error:
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(task, recaps.CLEANUP - .5)
        # Provider exceptions can contain conversation text and credentials.
        diagnostic = str(error) if isinstance(error, (recaps.InvalidRecap, runtime_backends.RecapError)) else "Provider request failed; check native CLI sign-in and usage"
        recaps.finish(root, name, generation, time.time(), error=diagnostic or "Recap cancelled", retry_at=getattr(error, "retry_at", 0))


def main() -> None:
    root, name, generation = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
    with runtime.worker_lock(root / "recaps", "worker.lock") as held:
        if held is None:
            return
        timer = None
        # SDK cleanup shields cancellation. A hard deadline stops the owned
        # process group when normal cleanup stalls.
        if hasattr(os, "getpgrp") and os.getpgrp() == os.getpid():
            timer = threading.Timer(recaps.LIFETIME + recaps.CLEANUP, lambda: os.killpg(os.getpgrp(), signal.SIGKILL))
            timer.daemon = True
            timer.start()
        try:
            asyncio.run(run(root, name, generation))
        finally:
            if timer is not None:
                timer.cancel()


if __name__ == "__main__":
    main()
