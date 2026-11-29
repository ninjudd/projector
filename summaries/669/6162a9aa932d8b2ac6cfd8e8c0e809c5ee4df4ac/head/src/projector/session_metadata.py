"""Read native session metadata and bounded recap history."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from . import config, watch

READ_BYTES = 256 * 1024
LOOKBACK_BYTES = 2 * 1024 * 1024


def clean(text: str) -> str:
    text = re.sub(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])", "", text)
    return " ".join("".join(c for c in text if c.isprintable() or c.isspace()).split())


def visible(text: str) -> str:
    text = without_markup(text)
    text = re.sub(r"(?i)\b(?:sk-(?:ant-)?|gh[opusr]_)[a-z0-9_-]{12,}|\bBearer\s+\S+", "[redacted]", text)
    text = re.sub(r"(?i)\b(api[_-]?key|password|access[_-]?token|secret)\s*[:=]\s*[^\s,;]+", r"\1=[redacted]", text)
    return clean(text)


def without_markup(text: str) -> str:
    if "<" not in text and "[Image #" not in text:
        return text
    parts: list[str] = []
    stack: list[tuple[str, int]] = []
    openings: dict[str, list[int]] = {}
    end = 0
    for tag in re.finditer(r"<(/?)([A-Za-z][A-Za-z0-9_.:-]*)([^<>]*)>", text):
        parts.append(text[end:tag.start()])
        name = tag[2].casefold()
        if tag[1] and name in openings:
            position = openings[name][-1]
            del parts[stack[position][1]:]
            while len(stack) > position:
                removed, _ = stack.pop()
                openings[removed].pop()
                if not openings[removed]:
                    del openings[removed]
        elif not tag[1] and not tag[3].rstrip().endswith("/"):
            openings.setdefault(name, []).append(len(stack))
            stack.append((name, len(parts)))
        end = tag.end()
    parts.append(text[end:])
    if not end and re.fullmatch(r"\s*<[A-Za-z][A-Za-z0-9_.:-]*\s+[^<>]*[\"'][^<>]*", text):
        return ""
    result = " ".join(parts)
    return re.sub(r"\[Image #\d+\]", "", result) if end or "<" not in text else result


def injected(text: str) -> bool:
    injections = ("PROJECTOR WATCH", "PEER MESSAGE", "PEER REPLY", "ANSWER ", "DONE ", "STARTED ", "UNCLEAR ",
                  "DECLINED ", "# AGENTS.md instructions", "You are performing a CONTEXT",
                  "Another Claude session sent a message:")
    return text.lstrip().startswith(injections) or bool(text.strip() and "<" in text and not without_markup(text).strip())


def user_text(text: str) -> str:
    text = without_markup(text)
    if injected(text):
        return ""
    return visible(text)[:8192]


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


@dataclass
class Conversation:
    session: str
    backend: str
    epoch: str = ""
    revision: str = ""
    through_at: float = 0
    idle: bool = False
    ready: bool = False
    request: str = ""
    reply: str = ""
    model: str = ""
    provider: str = ""
    history: list[list[dict]] = field(default_factory=list)
    revisions: dict[str, int] = field(default_factory=dict)
    native: dict | None = None


class Transcript:
    def __init__(self, session: str, backend: str) -> None:
        self.session, self.backend = session, backend
        self.reader = MetadataFile(recent=True)
        self.path: Path | None = None
        self.reset()

    def reset(self) -> None:
        self.value = Conversation(self.session, self.backend)
        self.identity = self.session
        self.pending: list[dict] = []
        self.turn = ""
        self.valid = self.backend != "codex"
        self.parents: set[str] = set()
        self.last_message = ""

    def update_epoch(self) -> None:
        signature = self.reader.signature
        if signature is not None:
            self.value.epoch = digest((str(self.path), signature[:2], self.identity))
            self.value.ready = self.valid and self.reader.offset >= signature[2] and not self.reader.partial and not self.reader.buffer

    def start(self, text: str, turn: str) -> None:
        self.value.idle = False
        self.turn = turn
        if text := user_text(text):
            self.value.request = text
            self.pending = [{"role": "user", "text": text}]

    def rewind(self, identity: str) -> None:
        self.identity = identity
        self.value.revisions.clear()
        self.value.history.clear()
        self.value.native = None
        self.value.revision = self.value.request = self.value.reply = ""
        self.value.idle = False
        self.pending = []

    def answer(self, text: str) -> None:
        text = visible(text)
        if not text:
            return
        self.value.reply = text[-8192:]
        if self.pending and self.pending[-1]["role"] == "assistant":
            self.pending[-1]["text"] = (self.pending[-1]["text"] + " " + text)[-8192:]
        else:
            self.pending.append({"role": "assistant", "text": text[-8192:]})

    def finish(self, marker: str, at: object) -> None:
        self.value.idle = True
        if not self.pending or not any(one["role"] == "assistant" for one in self.pending):
            return
        revision = digest((self.identity, marker, self.pending))
        self.value.revision = revision
        self.value.revisions[revision] = len(self.value.revisions)
        self.value.through_at = watch.seconds_of(at) or 0
        self.value.history = (self.value.history + [self.pending])[-8:]
        self.pending = []

    def consume(self, record: dict) -> None:
        if record.get("isSidechain") is True:
            return
        kind = record.get("type")
        marker = str(record.get("uuid") or record.get("timestamp") or "")
        if self.backend == "claude":
            if record.get("sessionId", self.session) != self.session:
                return
            message = record.get("message", {})
            if not isinstance(message, dict):
                message = {}
            self.value.model = message.get("model") or self.value.model
            content = message.get("content", [])
            text = content if isinstance(content, str) else "\n".join(
                block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")
            if kind == "user" and (record.get("isMeta") or injected(text)):
                if not record.get("isMeta"):
                    self.value.idle = False
                if marker:
                    self.parents.add(marker)
                return
            if kind == "user" and text:
                parent = record.get("parentUuid")
                if parent and self.last_message and parent not in self.parents:
                    self.rewind(digest((self.identity, "branch", parent, marker)))
                self.start(text, marker)
            elif kind == "assistant":
                self.answer(text)
                if message.get("stop_reason") == "end_turn":
                    self.finish(marker, record.get("timestamp"))
            elif kind == "system" and record.get("subtype") == "turn_duration":
                self.finish(marker, record.get("timestamp"))
            elif kind == "system" and record.get("subtype") == "away_summary":
                content = record.get("content")
                content = clean(without_markup(content)) if isinstance(content, str) else ""
                if content and not injected(content) and self.value.revision:
                    self.value.native = {"source": "claude-native", "revision": self.value.revision,
                        "through_at": self.value.through_at, "generated_at": watch.seconds_of(record.get("timestamp")) or 0,
                        "summary": content[:700], "next_action": None}
            elif kind == "system" and record.get("subtype") == "compact_boundary":
                self.rewind(marker)
            if marker:
                if kind in ("user", "assistant") and visible(text):
                    self.parents = {marker}
                    self.last_message = marker
                else:
                    self.parents.add(marker)
        else:
            payload = record.get("payload", {})
            if not isinstance(payload, dict):
                return
            event = payload.get("type")
            if kind == "session_meta":
                self.identity = str(payload.get("id", ""))
                self.valid = self.identity == self.session and not isinstance(payload.get("source"), dict)
                self.value.provider = payload.get("model_provider") or ""
            elif kind == "turn_context":
                self.value.model = payload.get("model") or self.value.model
                self.value.provider = payload.get("model_provider") or self.value.provider
            elif kind == "event_msg" and event in ("task_started", "turn_started"):
                self.value.idle = False
                self.turn = str(payload.get("turn_id") or marker)
                self.pending = []
            elif kind == "event_msg" and event == "user_message":
                self.start(payload.get("message", ""), self.turn or marker)
            elif kind == "response_item" and event == "message" and payload.get("role") == "user":
                text = "\n".join(block.get("text", "") for block in payload.get("content", [])
                                 if isinstance(block, dict) and block.get("type") == "input_text")
                if text:
                    self.start(text, self.turn or marker)
            elif kind == "response_item" and event == "message" and payload.get("role") == "assistant":
                text = "\n".join(block.get("text", "") for block in payload.get("content", [])
                                 if isinstance(block, dict) and block.get("type") == "output_text")
                self.answer(text)
            elif kind == "event_msg" and event in ("task_complete", "turn_complete"):
                self.finish(str(payload.get("turn_id") or self.turn or marker), record.get("timestamp"))
            elif kind == "event_msg" and event in ("turn_aborted", "thread_rolled_back"):
                self.pending = []
                self.value.idle = event == "turn_aborted"
                if event == "thread_rolled_back":
                    self.rewind(digest((self.identity, marker, payload)))

    def read(self, path: Path, keys: tuple[str, ...] = ()) -> Conversation:
        if not path.is_file():
            return replace(self.value, ready=False, idle=False)
        self.path = path
        self.reader.read(path, "sessionId", keys, self.consume, self.reset)
        if self.reader.jumped and not (self.value.request or self.value.reply or self.value.native):
            self.reader = MetadataFile(recent=True, records=self.reader.records)
            self.reset()
            self.reader.read(path, "sessionId", keys, self.consume, self.reset, limit=LOOKBACK_BYTES)
        self.update_epoch()
        return self.value


@dataclass
class MetadataFile:
    recent: bool = False
    jumped: bool = False
    signature: tuple | None = None
    offset: int = 0
    partial: bool = False
    skipping: bool = False
    buffer: bytes = b""
    anchor: bytes = b""
    records: dict[str, dict[str, str]] = field(default_factory=dict)

    def read(self, path: Path, identifier: str, keys: tuple[str, ...],
             consume: Callable[[dict], None] | None = None, reset: Callable[[], None] | None = None,
             *, limit: int | None = None) -> dict[str, dict[str, str]]:
        self.jumped = False
        header: list[bytes] = []
        try:
            stat = path.stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if signature == self.signature and (self.offset >= stat.st_size or self.partial):
                return self.records
            replaced = self.signature is not None and signature != self.signature and (
                signature[:2] != self.signature[:2] or stat.st_size <= self.signature[2])
            with path.open("rb") as stream:
                budget = READ_BYTES if limit is None else limit
                if not replaced and signature != self.signature and self.anchor:
                    stream.seek(self.offset - len(self.anchor))
                    replaced = stream.read(len(self.anchor)) != self.anchor
                    budget -= len(self.anchor)
                if replaced:
                    self.offset = 0
                    self.skipping = False
                    self.buffer = self.anchor = b""
                    self.records.clear()
                    if reset is not None:
                        reset()
                if self.recent and stat.st_size - self.offset > budget:
                    self.jumped = True
                    stream.seek(0)
                    first = stream.read(min(64 * 1024, budget // 4))
                    header = first.split(b"\n")[:-1]
                    budget -= len(first) + 1
                    self.offset = stat.st_size - budget
                    stream.seek(self.offset - 1)
                    self.skipping = stream.read(1) != b"\n"
                    self.buffer = self.anchor = b""
                    if reset is not None:
                        reset()
                stream.seek(self.offset)
                chunk = stream.read(max(1, budget))
                self.anchor = chunk[-min(64, READ_BYTES // 2):] or self.anchor
        except OSError:
            return self.records
        self.signature = signature
        self.offset += len(chunk)
        data = self.buffer + chunk
        lines = data.split(b"\n")
        self.buffer = lines.pop()
        if self.skipping:
            if lines:
                lines = lines[1:]
                self.skipping = False
            else:
                self.buffer = b""
        if len(self.buffer) > 8 * 1024 * 1024:
            self.buffer = b""
            self.skipping = True
        self.partial = self.offset >= stat.st_size and bool(self.buffer or self.skipping)
        markers = [('"' + key + '"').encode() for key in keys]
        for index, line in enumerate([*header, *lines]):
            if consume is None and not any(marker in line for marker in markers):
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict):
                continue
            if consume is not None and (index >= len(header) or record.get("type") == "session_meta"):
                try:
                    consume(record)
                except (ValueError, TypeError, AttributeError):
                    continue
            name = record.get(identifier)
            if not isinstance(name, str) or record.get("isSidechain") is True:
                continue
            for key in keys:
                value = record.get(key)
                if isinstance(value, str) and value.strip():
                    if index >= len(header) or key not in self.records.get(name, {}):
                        self.records.setdefault(name, {})[key] = value
        return self.records


@dataclass(frozen=True)
class Metadata:
    title: str
    host: str
    cwd: str = ""


class SessionMetadata:
    def __init__(self) -> None:
        self.files: dict[Path, MetadataFile] = {}
        self.claude_paths: dict[str, Path] = {}
        self.conversations: dict[str, Transcript] = {}
        self.managed: dict[str, tuple[tuple, Conversation]] = {}

    def conversation(self, root: Path, name: str, backend: str) -> Conversation:
        from . import agents, codex_watch, runtime
        from .inbox import read_json
        folder = watch.session_folder(root, name)
        current = runtime.record(folder)
        database = folder / "runtime.sqlite"
        if current.get("owner") == "managed" and current.get("backend") != backend:
            return Conversation(name, current.get("backend") or "unknown")
        if current.get("owner") == "managed" and database.is_file():
            try:
                stat = database.stat()
            except OSError:
                return Conversation(name, backend)
            model = current.get("model") or (agents.record(root, name) or {}).get("model") or ""
            signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, current.get("state"), current.get("generation"), model)
            if name in self.managed and self.managed[name][0] == signature:
                return self.managed[name][1]
            value = Conversation(name, backend, epoch=digest((stat.st_ino, current.get("launch"), current.get("generation"))),
                                 model=model, provider=current.get("provider") or "")
            try:
                with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.1) as db:
                    db.row_factory = sqlite3.Row
                    generation = current.get("generation")
                    fields = "SELECT id,state,outcome,substr(text,1,4096) AS text,generation FROM commands"
                    where = " WHERE generation=?" if generation else " WHERE 1"
                    parameters = (generation,) if generation else ()
                    commands = db.execute(fields + where + " AND state='finished' AND outcome='completed' ORDER BY sequence DESC LIMIT 8", parameters).fetchall()
                    placeholders = ",".join("?" for _ in commands)
                    events = db.execute("SELECT command,kind,payload,at FROM ("
                        "SELECT command,kind,payload,at,sequence,SUM(size) OVER (ORDER BY sequence DESC) AS bytes "
                        "FROM events WHERE command IN (" + placeholders + ") AND kind IN ('text','turn_end')) "
                        "WHERE bytes<=131072 ORDER BY sequence", [one["id"] for one in commands]).fetchall()
                    cached = read_json(folder / "recap.json") or {}
                    old_revision = cached.get("revision")
                    if isinstance(old_revision, str) and ":" in old_revision:
                        old = db.execute(fields + " WHERE id=?", (old_revision.rsplit(":", 1)[0],)).fetchone()
                        if old and old["state"] == "finished" and old["outcome"] == "completed" and (not generation or old["generation"] == generation):
                            if old_revision == old["id"] + ":" + digest((old["generation"], old["text"])):
                                value.revisions[old_revision] = -1
                    for command in reversed(commands):
                        text = user_text(command["text"])
                        if text:
                            value.request = text
                        ident = command["id"] + ":" + digest((command["generation"], command["text"]))
                        value.revisions[ident] = len(value.revisions)
                        relevant = [event for event in events if event["command"] == command["id"]]
                        replies = [json.loads(event["payload"]).get("text", "") for event in relevant if event["kind"] == "text"]
                        if text and replies:
                            value.history.append([{"role": "user", "text": text},
                                                  {"role": "assistant", "text": visible("".join(replies))[-8192:]}])
                            value.revision = ident
                            value.through_at = relevant[-1]["at"] if relevant else 0
                    latest_where = " WHERE generation=? OR generation IS NULL" if generation else ""
                    latest = db.execute(fields + latest_where + " ORDER BY sequence DESC LIMIT 1", parameters).fetchone()
                    if latest and (text := user_text(latest["text"])):
                        value.request = text
                    active = db.execute("SELECT 1 FROM commands WHERE state IN ('submitting','accepted','uncertain') LIMIT 1").fetchone()
                    value.ready = True
                    value.idle = current.get("state") == "ready" and active is None
            except (sqlite3.Error, ValueError, TypeError):
                value.ready = False
            self.managed[name] = (signature, value)
            return value
        transcript = self.conversations.get(name)
        path = self.claude_paths.get(name) if backend == "claude" else None
        if backend == "codex":
            registered = codex_watch.registration(folder).get("transcript_path")
            if registered and codex_watch.own_transcript(name, registered):
                path = Path(registered)
        if transcript is None or transcript.backend != backend:
            transcript = self.conversations[name] = Transcript(name, backend)
        value = transcript.read(path) if path is not None and backend == "codex" else transcript.value
        if path is None or not path.is_file():
            value = replace(value, ready=False, idle=False)
        activity = read_json(folder / "recap-activity.json") or {}
        if activity.get("working"):
            # A prompt hook can arrive before its transcript record reaches disk.
            return replace(value, idle=False)
        return value

    def read(self, sessions: dict[str, str]) -> dict[str, Metadata]:
        found: dict[str, Metadata] = {}
        active_paths: set[Path] = set()
        if "codex" in sessions.values():
            home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            path = home / "session_index.jsonl"
            active_paths.add(path)
            records = self.files.setdefault(path, MetadataFile()).read(path, "id", ("thread_name",))
            found.update({name: Metadata(record["thread_name"].strip(), "codex") for name, record in records.items()
                          if sessions.get(name) == "codex"})
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        for name, host in sessions.items():
            if host == "codex" or not watch.SESSION.fullmatch(name):
                continue
            path = self.claude_paths.get(name)
            if path is None or not path.is_file():
                try:
                    path = max(root.glob(f"*/{name}.jsonl"), key=lambda one: one.stat().st_mtime_ns, default=None)
                except OSError:
                    path = None
                if path is None:
                    continue
                self.claude_paths[name] = path
            active_paths.add(path)
            if name not in self.conversations or self.conversations[name].backend != "claude":
                self.conversations[name] = Transcript(name, "claude")
            transcript = self.conversations[name]
            transcript.read(path, ("customTitle", "aiTitle", "agentName", "cwd"))
            records = transcript.reader.records
            record = records.get(name)
            if record:
                title = record.get("customTitle") or record.get("aiTitle") or record.get("agentName", "")
                cwd = record.get("cwd", "")
                found[name] = Metadata(title.strip(), "claude", cwd if "\0" not in cwd and Path(cwd).is_absolute() else "")
        self.files = {path: data for path, data in self.files.items() if path in active_paths}
        self.claude_paths = {name: path for name, path in self.claude_paths.items() if name in sessions}
        self.conversations = {name: data for name, data in self.conversations.items() if name in sessions}
        self.managed = {name: data for name, data in self.managed.items() if name in sessions}
        return found


class SessionDirectories:
    def __init__(self) -> None:
        self.checkouts: dict[Path, str | None] = {}

    def read(self, sessions: dict[str, str]) -> dict[str, str]:
        """The main checkout for each session, falling back to its recorded directory."""
        found = dict(sessions)
        trees: dict[str, config.WorkingTree] = {}
        active: set[Path] = set()
        for name, cwd in sessions.items():
            try:
                directory = Path(cwd)
                if not cwd or not directory.is_absolute() or not directory.is_dir():
                    continue
                tree = config.working_tree(directory)
                if tree is None:
                    continue
                common = tree.common.resolve()
                active.add(common)
                trees[name] = tree
                # A separate Git directory has no reverse pointer to its primary checkout.
                if tree.git_dir.resolve() == common:
                    self.checkouts[common] = str(tree.top.resolve())
            except (OSError, ValueError, RuntimeError, config.ConfigError):
                continue
        for name, tree in trees.items():
            try:
                common = tree.common.resolve()
                if common not in self.checkouts:
                    listed = config.git_output(["worktree", "list", "--porcelain", "-z"], cwd=tree.top)
                    primary = listed.split(b"\0\0", 1)[0].split(b"\0")
                    path = Path(os.fsdecode(primary[0].removeprefix(b"worktree ")))
                    main = config.working_tree(path) if b"bare" not in primary and path.is_absolute() else None
                    self.checkouts[common] = str(path) if (main is not None and main.top.resolve() == path
                        and main.common.resolve() == common) else None
                checkout = self.checkouts[common]
                if checkout and Path(checkout).is_dir():
                    found[name] = checkout
            except (OSError, ValueError, RuntimeError, config.ConfigError):
                continue
        self.checkouts = {common: path for common, path in self.checkouts.items() if common in active}
        return found
