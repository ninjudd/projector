"""Run one live recap against disposable execution state using native authentication."""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from projector import recap_worker, recaps, runtime, session_metadata, watch
from projector.inbox import read_json, write_json
from projector.runtime_store import Store


def main():
    backend = sys.argv[1]
    if backend not in ('claude', 'codex'):
        raise SystemExit('Choose claude or codex')
    if backend == 'claude' and importlib.util.find_spec('claude_agent_sdk') is None:
        environments = watch.state_root().parent / 'runtimes'
        for ready in sorted(environments.glob('*/ready.json')):
            if (read_json(ready) or {}).get('sdk') == runtime.SDK:
                python = ready.parent / 'bin/python'
                if python.is_file():
                    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}
                    os.execve(python, [str(python), str(Path(__file__).resolve()), backend], env)
        raise SystemExit('Run projector setup first; this probe never installs dependencies')
    native = (Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
              if backend == 'claude' else Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions')
    before = set(native.rglob('*.jsonl'))
    with tempfile.TemporaryDirectory(prefix='projector-recap-smoke-') as temporary:
        root = Path(temporary) / 'watch'
        name = 'disposable-source'
        folder = watch.session_folder(root, name)
        store = Store(folder)
        write_json(folder / 'runtime.json', {'owner': 'managed', 'backend': backend, 'state': 'ready', 'launch': 'probe'})
        store.enqueue('prompt', 'Build a clock.', [])
        store.begin('prompt', 'source-worker')
        store.event('text', {'text': 'The clock is implemented and its tests pass.'}, 'prompt')
        store.finish('prompt', 'source-worker', 'completed')
        commands, events = store.commands(), store.events()
        metadata = session_metadata.SessionMetadata()
        source = metadata.conversation(root, name, backend)
        now = time.time()
        write_json(folder / 'recap-request.json', {'session': name, 'backend': backend, 'cwd': temporary,
            'epoch': source.epoch, 'revision': source.revision, 'expires_at': now + 60, 'pending': True})
        write_json(folder / 'recap-attempt.json', {'generation': 'probe', 'revision': source.revision,
                                                'started_at': now, 'lease_until': now + 50})
        asyncio.run(asyncio.wait_for(recap_worker.run(root, name, 'probe'), 45))
        cached = read_json(folder / 'recap.json') or {}
        if not recaps.valid(cached, source):
            raise SystemExit('No recap: ' + (read_json(folder / 'recap-attempt.json') or {}).get('error', 'unknown failure'))
        assert (commands, events) == (store.commands(), store.events()), 'The source conversation changed'
        assert watch.session_names(root) == [name], 'An auxiliary Projector session was registered'
        assert set(native.rglob('*.jsonl')) == before, 'A native session was persisted'
        print(json.dumps({'provider': backend, 'summary': cached['summary'], 'source_unchanged': True,
                          'session_list_unchanged': True, 'elapsed_seconds': round(time.time() - now, 1)}))


if __name__ == '__main__':
    main()
