"""Measure console input and unchanged history reads with ten disposable sessions."""

import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

from projector import session_metadata
from tests.test_recaps import RecapCase


def main():
    case = RecapCase()
    case.setUp()
    try:
        (case.home / '.projector.toml').write_text('[console.recaps]\ngenerate=false\n')
        heavy_path = None
        for index in range(10):
            name = 'clock-' + str(index)
            path = case.transcript(name)
            if index == 0:
                case.append(path, {'type': 'tool', 'content': 'x' * (10 * 1024 * 1024)})
            case.exchange(path, name=name)
            case.append(path, {'sessionId': name, 'type': 'system', 'subtype': 'away_summary',
                               'content': 'Clock complete.'})
            if index == 0:
                heavy_path = path
                case.append(path, {'sessionId': name, 'uuid': 'update', 'type': 'assistant', 'message': {
                    'content': [{'type': 'text', 'text': 'Checking the latest labels.'}], 'stop_reason': 'tool_use'}},
                    {'type': 'api-request', 'content': 'x' * (1536 * 1024)},
                    {'sessionId': name, 'uuid': 'peer', 'type': 'user', 'message': {
                        'content': 'Another Claude session sent a message: <peer-message>Unrelated work.</peer-message>'}})
        original = Path.open
        reads, pass_bytes = [], {}
        pass_number = [0]
        class Counted:
            def __init__(self, stream, path):
                self.stream, self.path = stream, path
            def __enter__(self):
                self.stream.__enter__()
                return self
            def __exit__(self, *args):
                return self.stream.__exit__(*args)
            def __getattr__(self, name):
                return getattr(self.stream, name)
            def read(self, size=-1):
                value = self.stream.read(size)
                key = (pass_number[0], self.path)
                pass_bytes[key] = pass_bytes.get(key, 0) + len(value)
                return value
        def opened(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            if path.suffix == '.jsonl':
                reads.append(path)
                return Counted(stream, path)
            return stream
        finished = threading.Event()
        startup = []
        def load():
            try:
                for _ in range(50):
                    pass_number[0] += 1
                    case.clock.now += 1
                    started = time.perf_counter()
                    case.console.tick()
                    if pass_number[0] == 1:
                        assert len(case.console.sessions) == 10
                        assert all(one.description.text == 'Clock complete.' for one in case.console.sessions.values()), 'Startup displayed old transcript checkpoints'
                        startup.append((time.perf_counter() - started) * 1000)
            finally:
                finished.set()
        latencies = []
        with patch.object(Path, 'open', opened):
            worker = threading.Thread(target=load)
            worker.start()
            while not finished.is_set():
                start = time.perf_counter()
                case.console.key('down')
                case.console.key('up')
                case.console.footer(120)
                latencies.append((time.perf_counter() - start) * 1000)
                finished.wait(.001)
            worker.join()
            before = len(reads)
            for _ in range(100):
                pass_number[0] += 1
                case.clock.now += 1
                case.console.tick()
            idle_reads = len(reads) - before
        assert idle_reads == 0, 'Unchanged histories were opened'
        assert max(pass_bytes.values()) <= session_metadata.READ_BYTES + session_metadata.LOOKBACK_BYTES, 'A metadata pass exceeded its exceptional read budget'
        normal = [value for (_, path), value in pass_bytes.items() if path != heavy_path]
        assert max(normal) <= session_metadata.READ_BYTES, 'A normal metadata pass exceeded its read budget'
        assert all(one.description.text == 'Clock complete.' for one in case.console.sessions.values())
        latencies.sort()
        print(json.dumps({'sessions': len(case.console.sessions), 'large_transcript_mib': round(heavy_path.stat().st_size / (1024 * 1024), 1),
                          'startup_ms': round(startup[0], 3),
                          'startup_max_bytes_per_file': max(value for (number, _), value in pass_bytes.items() if number == 1),
                          'idle_passes': 100, 'idle_history_opens': idle_reads,
                          'max_bytes_per_file_per_pass': max(pass_bytes.values()),
                          'normal_max_bytes_per_file': max(normal),
                          'input_samples': len(latencies),
                          'input_p95_ms': round(latencies[int(len(latencies) * .95)], 3),
                          'input_max_ms': round(max(latencies), 3)}))
    finally:
        case.doCleanups()


if __name__ == '__main__':
    main()
