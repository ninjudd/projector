import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch

from projector import agent_console, console, recaps, recap_worker, runtime, runtime_backends, session_metadata, watch
from projector.inbox import read_json, write_json
from projector.runtime_store import Store
from tests.test_console import ConsoleCase


class RecapCase(ConsoleCase):
    def transcript(self, name='s1', backend='claude'):
        if backend == 'claude':
            self.claude(name)
            path = self.home / '.claude/projects/app' / (name + '.jsonl')
        else:
            path = self.home / '.codex/sessions' / ('rollout-' + name + '.jsonl')
            self.codex(name, cwd=str(self.home), transcript_path=str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        write_json(self.folder(name) / 'agent.json', {'schema_version': 1, 'summary': 'Registered goal',
                                                     'host': backend, 'cwd': str(self.home)})
        return path

    def append(self, path, *records):
        with path.open('a') as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')

    def exchange(self, path, name='s1', prompt='Build a clock', reply='The clock works.', turn='one'):
        self.append(path, {'sessionId': name, 'uuid': turn, 'type': 'user', 'message': {'content': prompt}},
                    {'sessionId': name, 'uuid': turn + '-reply', 'type': 'assistant', 'timestamp': watch.stamp(self.clock.now),
                     'message': {'model': 'native-model', 'content': [{'type': 'text', 'text': reply}], 'stop_reason': 'end_turn'}})

    def source(self, name='s1', backend='claude'):
        self.console.metadata.read({name: backend})
        return self.console.metadata.conversation(self.root, name, backend)


    @contextmanager
    def transcript_reads(self, path):
        original = Path.open
        sizes = []
        class Counted:
            def __init__(self, stream): self.stream = stream
            def __enter__(self): self.stream.__enter__(); return self
            def __exit__(self, *args): return self.stream.__exit__(*args)
            def __getattr__(self, name): return getattr(self.stream, name)
            def read(self, size=-1):
                value = self.stream.read(size)
                sizes.append(len(value))
                return value
        def opened(value, *args, **kwargs):
            stream = original(value, *args, **kwargs)
            return Counted(stream) if value == path else stream
        with patch.object(Path, 'open', opened):
            yield sizes


class RecapInstructionFiltering(RecapCase):
    def test_skipped_parent_records_do_not_rewind_completed_history(self):
        for name, records, parent in (
                ('direct-parent', [], 'one-reply'),
                ('metadata-parent', [{'uuid': 'metadata', 'parentUuid': 'one-reply', 'type': 'user',
                                      'isMeta': True, 'message': {'content': 'Context metadata'}}], 'metadata'),
                ('system-parent', [{'uuid': 'duration', 'parentUuid': 'one-reply', 'type': 'system',
                                    'subtype': 'turn_duration'}], 'duration'),
                ('slash-parent', [
                    {'uuid': 'caveat', 'parentUuid': 'one-reply', 'type': 'user',
                     'message': {'content': '<local-command-caveat>Local command output</local-command-caveat>'}},
                    {'uuid': 'command', 'parentUuid': 'caveat', 'type': 'user',
                     'message': {'content': '<command-name>/model</command-name><command-args>chosen-model</command-args>'}},
                    {'uuid': 'stdout', 'parentUuid': 'command', 'type': 'user',
                     'message': {'content': '<local-command-stdout>Model changed.</local-command-stdout>'}}], 'stdout')):
            with self.subTest(name=name):
                path = self.transcript(name)
                self.exchange(path, name=name)
                self.append(path, {'sessionId': name, 'type': 'system', 'subtype': 'away_summary', 'content': 'Clock complete.'})
                before = self.source(name).revision
                for record in records:
                    self.append(path, {'sessionId': name, **record})
                self.append(path, {'sessionId': name, 'uuid': 'next', 'parentUuid': parent, 'type': 'user',
                                   'message': {'content': 'Add alarms'}})
                source = self.source(name)
                result = self.console.recaps.read(name, 'claude', str(self.home), self.clock.now)
                self.assertEqual(('Clock complete.', before, 1), (result.text, source.revision, len(source.history)))
                self.append(path, {'sessionId': name, 'uuid': 'next-reply', 'parentUuid': 'next', 'type': 'assistant',
                                   'message': {'content': [{'type': 'text', 'text': 'Alarms added.'}], 'stop_reason': 'end_turn'}})
                self.assertEqual(['Build a clock', 'Add alarms'],
                                 [exchange[0]['text'] for exchange in self.source(name).history])

    def test_an_earlier_or_outside_parent_invalidates_recaps_from_an_abandoned_branch(self):
        for name, parent in (('earlier-parent', 'one-reply'), ('outside-parent', 'outside-the-tail'),
                             ('older-skipped-parent', 'older-metadata')):
            with self.subTest(name=name):
                path = self.transcript(name)
                self.exchange(path, name=name)
                self.append(path, {'sessionId': name, 'uuid': 'older-metadata', 'parentUuid': 'one-reply',
                                   'type': 'user', 'isMeta': True, 'message': {'content': 'Earlier context metadata'}})
                self.exchange(path, name=name, prompt='Add alarms', turn='two')
                self.append(path, {'sessionId': name, 'type': 'system', 'subtype': 'away_summary', 'content': 'Alarms added.'})
                source = self.source(name)
                cached = recaps.recap(source, source.native)
                self.append(path, {'sessionId': name, 'uuid': 'branch', 'parentUuid': parent, 'type': 'user',
                                   'message': {'content': 'Add a stopwatch instead'}})
                source = self.source(name)
                self.assertEqual(('Add a stopwatch instead', [], None), (source.request, source.history, source.native))
                self.assertFalse(recaps.valid(cached, source))

    def test_registered_summaries_drop_tagged_payloads_for_generic_processes(self):
        write_json(self.folder('generic') / 'agent.json', {
            'schema_version': 1, 'summary': 'Current work <unknown-event>opaque-id</unknown-event> continues.'})
        result = self.console.recaps.read('generic', 'shell', str(self.home), self.clock.now)
        self.assertEqual('Current work continues.', result.text)

    def test_unknown_tagged_blocks_drop_their_payload_and_keep_surrounding_prose(self):
        path = self.transcript()
        self.exchange(path, prompt='Fix this. <new-host-event><opaque-id>synthetic-id</opaque-id>Old task</new-host-event> The labels overlap.')
        self.console.tick()
        self.assertEqual(('Fix this. The labels overlap.', 'Fix this. The labels overlap.'),
                         (self.console.sessions['s1'].description.text, self.source().history[0][0]['text']))

    def test_injected_claude_prompts_pause_recaps_but_metadata_does_not_start_a_turn(self):
        working = 'agent working or completion unknown'
        for name, text, meta, state, pending in (
                ('watch', 'PROJECTOR WATCH updated pull request', False, working, False),
                ('answer', 'ANSWER 3.a', False, working, False),
                ('command', '<command-message>review</command-message>', False, working, False),
                ('skill', '<skill>Loaded instructions</skill>', False, working, False),
                ('notification', '<task-notification><task-id>example-task</task-id><tool-use-id>example-tool</tool-use-id><summary>Old work</summary></task-notification>', False, working, False),
                ('metadata', '<skill>Loaded instructions</skill>', True, 'refresh queued', True)):
            with self.subTest(name=name):
                path = self.transcript(name)
                self.exchange(path, name=name)
                revision = self.source(name).revision
                result = self.console.recaps.read(name, 'claude', str(self.home), self.clock.now)
                self.assertEqual('refresh queued', result.state)
                self.append(path, {'sessionId': name, 'uuid': 'injected', 'parentUuid': 'one',
                                   'type': 'user', 'isMeta': meta, 'message': {'content': text}})
                self.clock.now += recaps.RENEW
                current = self.source(name)
                result = self.console.recaps.read(name, 'claude', str(self.home), self.clock.now)
                self.assertEqual((state, 'Build a clock', revision),
                                 (result.state, result.text, current.revision))
                self.assertEqual(pending, read_json(self.folder(name) / 'recap-request.json')['pending'])
                self.append(path, {'sessionId': name, 'type': 'system', 'subtype': 'turn_duration'})
                self.clock.now += recaps.RENEW
                self.source(name)
                result = self.console.recaps.read(name, 'claude', str(self.home), self.clock.now)
                self.assertEqual('refresh queued', result.state)
                self.assertTrue(read_json(self.folder(name) / 'recap-request.json')['pending'])

    def test_codex_skill_instructions_do_not_replace_the_request_or_enter_recap_history(self):
        path = self.transcript(backend='codex')
        self.append(path, {'type': 'session_meta', 'payload': {'id': 's1', 'source': 'cli'}},
                    {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn'}},
                    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                        {'type': 'input_text', 'text': 'Review the changes'}]}},
                    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                        {'type': 'input_text', 'text': '<skill> <name>example:review</name> <path>/plugins/example/SKILL.md</path>Review instructions</skill>'}]}},
                    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [
                        {'type': 'output_text', 'text': 'Reviewed the changes.'}]}},
                    {'type': 'event_msg', 'timestamp': watch.stamp(self.clock.now),
                     'payload': {'type': 'task_complete', 'turn_id': 'turn'}})
        self.console.tick()
        source = self.source(backend='codex')
        self.assertEqual('Review the changes', self.console.sessions['s1'].description.text)
        self.assertEqual([{'role': 'user', 'text': 'Review the changes'},
                          {'role': 'assistant', 'text': 'Reviewed the changes.'}], source.history[0])
        self.assertNotIn('SKILL.md', recaps.prompt(source))

    def test_claude_skill_instructions_cannot_rewind_the_visible_conversation(self):
        path = self.transcript()
        self.exchange(path)
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary', 'content': 'Clock complete.'})
        self.console.tick()
        before = self.source().revision
        self.append(path, {'sessionId': 's1', 'uuid': 'injected', 'parentUuid': 'one', 'type': 'user',
                          'message': {'content': '<skills_instructions>Loaded skill instructions</skills_instructions>'}})
        self.clock.now += 1
        self.console.tick()
        self.assertEqual((before, 'Clock complete.'),
                         (self.source().revision, self.console.sessions['s1'].description.text))
        self.append(path, {'sessionId': 's1', 'uuid': 'next', 'parentUuid': 'one-reply', 'type': 'user',
                           'message': {'content': 'Add alarms'}})
        self.clock.now += 1
        self.console.tick()
        self.assertEqual('Clock complete.', self.console.sessions['s1'].description.text)

    def test_existing_instruction_only_recaps_fall_back_to_the_real_request(self):
        path = self.transcript()
        self.exchange(path)
        source = self.source()
        for summary, action in (('<skill> <name>example:review</name> <path>/plugins/example/SKILL.md</path></skill>', None),
                                ('Clock complete.', '<skill>Loaded instructions</skill>')):
            with self.subTest(summary=summary, action=action):
                cached = recaps.recap(source, {'source': 'generated', 'revision': source.revision,
                                               'summary': summary, 'next_action': action})
                write_json(self.folder('s1') / 'recap.json', cached)
                self.clock.now += 1
                self.console.tick()
                self.assertEqual('Build a clock', self.console.sessions['s1'].description.text)
                self.assertTrue(read_json(self.folder('s1') / 'recap-request.json')['pending'])

    def test_instruction_only_native_recaps_do_not_replace_the_last_good_recap(self):
        path = self.transcript()
        self.exchange(path)
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary', 'content': 'Clock complete.'})
        self.console.tick()
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary',
                          'content': '<skill>Loaded instructions</skill>'})
        self.clock.now += 1
        self.console.tick()
        self.assertEqual(('Clock complete.', 'Clock complete.'),
                         (self.console.sessions['s1'].description.text, read_json(self.folder('s1') / 'recap.json')['summary']))

    def test_generated_recaps_drop_tagged_actions_and_reject_tag_only_summaries(self):
        with self.assertRaises(recaps.InvalidRecap):
            recaps.output(json.dumps({'summary': '<skill>Loaded instructions</skill>', 'next_action': None}))
        result = recaps.output(json.dumps({'summary': 'Review complete.',
                                          'next_action': '<skills_instructions>Loaded instructions</skills_instructions>'}))
        self.assertEqual({'summary': 'Review complete.', 'next_action': None}, result)

    def test_tagged_user_content_is_omitted_while_surrounding_prose_remains(self):
        path = self.transcript()
        self.exchange(path, prompt='Inspect <widget><name>Clock</name></widget> and fix the layout.')
        self.console.tick()
        self.assertEqual('Inspect and fix the layout.', self.console.sessions['s1'].description.text)


class RecapAttachments(RecapCase):
    image = '<image name=[Image #1] path="/attachments/example.png">image data</image>[Image #1]'

    def test_requests_quoting_attachment_syntax_keep_their_explanation(self):
        for name, text, expected in (
                ('prefix', 'Explain the pattern <image name=[Image #1] path= that the recap strips', 'Explain the pattern <image name=[Image #1] path= that the recap strips'),
                ('opening', 'Explain <image name=[Image #1] path="example"> as a literal tag', 'Explain as a literal tag')):
            with self.subTest(name=name):
                path = self.transcript(name)
                self.exchange(path, name=name, prompt=text)
                source = self.source(name)
                result = self.console.recaps.read(name, 'claude', str(self.home), self.clock.now)
                self.assertEqual((expected, expected), (result.text, source.history[0][0]['text']))

    def test_image_attachments_keep_the_caption_in_requests_and_recap_history(self):
        prompt = 'Compare this.\n' + self.image + '\nThe labels overlap.'
        for name, backend in (('claude-image', 'claude'), ('codex-image', 'codex')):
            with self.subTest(backend=backend):
                path = self.transcript(name, backend)
                if backend == 'claude':
                    self.exchange(path, name=name, prompt=prompt)
                else:
                    self.append(path, {'type': 'session_meta', 'payload': {'id': name, 'source': 'cli'}},
                                {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'turn'}},
                                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
                                    {'type': 'input_text', 'text': 'Compare this.\n<image name=[Image #1] path="/attachments/example.png">'},
                                    {'type': 'input_image', 'image_url': 'data:image/png;base64,aW1hZ2U='},
                                    {'type': 'input_text', 'text': '</image>[Image #1]\nThe labels overlap.'}]}},
                                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [
                                    {'type': 'output_text', 'text': 'The labels are fixed.'}]}},
                                {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'turn'}})
                source = self.source(name, backend)
                result = self.console.recaps.read(name, backend, str(self.home), self.clock.now)
                self.assertEqual(('Compare this. The labels overlap.', 'Compare this. The labels overlap.'),
                                 (result.text, source.history[0][0]['text']))
                self.assertNotIn('/attachments/', recaps.prompt(source))
                self.assertNotIn('<image', recaps.prompt(source))

    def test_image_only_and_truncated_attachments_keep_the_previous_request(self):
        for name, text in (('image-only', self.image),
                           ('truncated-image', '<image name=[Image #1] path="/attachments/partial')):
            with self.subTest(name=name):
                path = self.transcript(name)
                self.exchange(path, name=name)
                before = self.source(name).revision
                self.append(path, {'sessionId': name, 'uuid': 'next', 'type': 'user', 'message': {'content': text}})
                source = self.source(name)
                result = self.console.recaps.read(name, 'claude', str(self.home), self.clock.now)
                self.assertEqual(('Build a clock', before, False), (result.text, source.revision, source.idle))

    def test_cached_attachment_markup_falls_back_to_the_real_request(self):
        path = self.transcript()
        self.exchange(path)
        source = self.source()
        for summary, action in ((self.image + ' Clock complete.', None),
                                ('Clock complete.', self.image + ' Add alarms.')):
            with self.subTest(summary=summary, action=action):
                cached = recaps.recap(source, {'source': 'generated', 'revision': source.revision,
                                              'summary': summary, 'next_action': action})
                write_json(self.folder('s1') / 'recap.json', cached)
                self.clock.now += recaps.RENEW
                result = self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
                self.assertEqual('Build a clock', result.text)
                self.assertTrue(read_json(self.folder('s1') / 'recap-request.json')['pending'])

    def test_native_recaps_drop_attachment_metadata_and_keep_the_caption(self):
        path = self.transcript()
        self.exchange(path)
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary',
                          'content': self.image + ' Clock complete.'})
        self.console.tick()
        self.assertEqual(('Clock complete.', 'Clock complete.'),
                         (self.console.sessions['s1'].description.text, read_json(self.folder('s1') / 'recap.json')['summary']))

    def test_generated_recaps_keep_captions_but_reject_attachment_only_summaries(self):
        result = recaps.output(json.dumps({'summary': self.image + ' Clock complete.',
                                          'next_action': self.image + ' Add alarms.'}))
        self.assertEqual({'summary': 'Clock complete.', 'next_action': 'Add alarms.'}, result)
        with self.assertRaises(recaps.InvalidRecap):
            recaps.output(json.dumps({'summary': self.image, 'next_action': None}))


class RecentRecapHistory(RecapCase):
    def test_replacing_rewriting_or_truncating_the_file_does_not_restore_old_display_metadata(self):
        for name in ('replaced', 'rewritten', 'truncated'):
            with self.subTest(name=name):
                path = self.transcript(name)
                registered = read_json(self.folder(name) / 'agent.json')
                registered['name'] = 'Registered session'
                write_json(self.folder(name) / 'agent.json', registered)
                directory = self.home / name
                directory.mkdir()
                self.append(path, {'type': 'tool', 'content': 'x' * (80 * 1024)},
                            {'sessionId': name, 'customTitle': 'Renamed task', 'cwd': str(directory)})
                self.clock.now += 1
                self.console.tick()
                self.assertEqual(('Renamed task', str(directory)),
                                 (self.console.sessions[name].label, self.console.sessions[name].cwd))
                replacement = json.dumps({'type': 'api-request', 'content': 'x' * (3 * 1024 * 1024)}) + '\n'
                if name == 'replaced':
                    candidate = path.with_suffix('.replacement')
                    candidate.write_text(replacement)
                    candidate.replace(path)
                else:
                    path.write_text('{}\n' if name == 'truncated' else replacement)
                self.clock.now += 1
                self.console.tick()
                self.assertEqual(('Registered session', str(self.home)),
                                 (self.console.sessions[name].label, self.console.sessions[name].cwd))

    def test_a_tool_only_jump_preserves_a_warm_rename_and_directory_outside_the_header(self):
        path = self.transcript()
        directory = self.home / 'renamed-project'
        directory.mkdir()
        self.append(path, {'sessionId': 's1', 'customTitle': 'Original task', 'cwd': str(self.home)},
                    {'type': 'tool', 'content': 'x' * (80 * 1024)},
                    {'sessionId': 's1', 'customTitle': 'Renamed task', 'cwd': str(directory)})
        self.console.tick()
        self.assertEqual(('Renamed task', str(directory)),
                         (self.console.sessions['s1'].label, self.console.sessions['s1'].cwd))
        self.append(path, {'type': 'api-request', 'content': 'x' * (3 * 1024 * 1024)})
        self.clock.now += 1
        with self.transcript_reads(path) as sizes:
            self.console.tick()
            self.assertEqual(('Renamed task', str(directory)),
                             (self.console.sessions['s1'].label, self.console.sessions['s1'].cwd))
            self.assertLessEqual(sum(sizes), session_metadata.READ_BYTES + session_metadata.LOOKBACK_BYTES)
            before = sum(sizes)
            self.clock.now += 1
            self.console.tick()
            self.assertEqual(before, sum(sizes))

    def test_tool_heavy_cold_and_jumped_tails_find_own_updates_without_generating(self):
        for name, warm in (('cold-heavy', False), ('jumped-heavy', True)):
            with self.subTest(name=name):
                path = self.transcript(name)
                self.append(path, {'sessionId': name, 'customTitle': 'Current task'},
                            {'type': 'tool', 'content': 'x' * (3 * 1024 * 1024)},
                            {'sessionId': name, 'uuid': 'own-update', 'type': 'assistant', 'message': {
                                'content': [{'type': 'text', 'text': 'I am checking the latest labels.'}], 'stop_reason': 'tool_use'}})
                if warm:
                    self.source(name)
                peer = 'Another Claude session sent a message: <peer-message>Unrelated task update.</peer-message>'
                self.append(path, {'type': 'api-request', 'content': 'x' * (1536 * 1024)},
                            {'sessionId': name, 'type': 'last-prompt', 'lastPrompt': peer, 'leafUuid': 'peer'})
                if warm:
                    self.append(path, {'sessionId': name, 'uuid': 'peer', 'type': 'user', 'message': {'content': peer}})
                self.clock.now += 1
                with self.transcript_reads(path) as sizes:
                    self.console.tick()
                    result = self.console.sessions[name].description
                    self.assertEqual(('I am checking the latest labels.', 'latest agent update', 'Current task'),
                                     (result.text, result.source, self.console.sessions[name].label))
                    self.assertLessEqual(sum(sizes), session_metadata.READ_BYTES + 2 * 1024 * 1024)
                    self.assertFalse(read_json(self.folder(name) / 'recap-request.json')['pending'])
                    before = sum(sizes)
                    self.clock.now += 1
                    self.console.tick()
                    self.assertEqual(before, sum(sizes))

    def test_a_tool_only_lookback_stops_at_the_cap_and_preserves_the_registered_fallback(self):
        path = self.transcript()
        self.append(path, {'type': 'api-request', 'content': 'x' * (4 * 1024 * 1024)})
        with self.transcript_reads(path) as sizes:
            self.console.tick()
            self.assertEqual('Registered goal', self.console.sessions['s1'].description.text)
            self.assertLessEqual(sum(sizes), session_metadata.READ_BYTES + 2 * 1024 * 1024)
            before = sum(sizes)
            self.clock.now += 1
            self.console.tick()
            self.assertEqual(before, sum(sizes))
        self.assertFalse(read_json(self.folder('s1') / 'recap-request.json')['pending'])

    def test_a_recent_completed_reply_is_usable_when_its_request_is_outside_the_tail(self):
        path = self.transcript()
        self.append(path, {'sessionId': 's1', 'uuid': 'old-request', 'type': 'user', 'message': {'content': 'Ancient goal'}},
                    {'type': 'tool', 'content': 'x' * 1024 * 1024},
                    {'sessionId': 's1', 'uuid': 'recent-reply', 'type': 'assistant', 'message': {
                        'content': [{'type': 'text', 'text': '<private-payload>opaque-id</private-payload>The latest labels are fixed.'}], 'stop_reason': 'end_turn'}})
        self.console.tick()
        source = self.source()
        self.assertEqual(('The latest labels are fixed.', 'latest agent update', True),
                         (self.console.sessions['s1'].description.text, self.console.sessions['s1'].description.source, source.idle))
        self.assertEqual([[{'role': 'assistant', 'text': 'The latest labels are fixed.'}]], source.history)
        self.assertTrue(read_json(self.folder('s1') / 'recap-request.json')['pending'])

    def test_cold_consoles_start_with_recent_turns_within_the_read_budget(self):
        for name, backend in (('recent-claude', 'claude'), ('recent-codex', 'codex')):
            with self.subTest(backend=backend):
                path = self.transcript(name, backend)
                if backend == 'claude':
                    self.exchange(path, name=name, prompt='Ancient goal', turn='old')
                else:
                    self.append(path, {'type': 'session_meta', 'payload': {'id': name, 'source': 'cli', 'model_provider': 'openai'}})
                with path.open('a') as stream:
                    stream.write((json.dumps({'type': 'tool', 'content': 'x' * 1000}) + '\n') * 4000)
                if backend == 'claude':
                    self.exchange(path, name=name, prompt='Fix the latest labels', turn='latest')
                    self.append(path, {'sessionId': name, 'type': 'system', 'subtype': 'away_summary', 'content': 'Latest labels fixed.'})
                    expected = 'Latest labels fixed.'
                else:
                    self.append(path, {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'latest'}},
                                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'Fix the latest labels'}]}},
                                {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'Latest labels fixed.'}]}},
                                {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'latest'}})
                    expected = 'Fix the latest labels'
                self.clock.now += 1
                with self.transcript_reads(path) as sizes:
                    self.console.tick()
                source = self.console.metadata.conversation(self.root, name, backend)
                self.assertEqual((expected, 'Fix the latest labels', True),
                                 (self.console.sessions[name].description.text, source.request, source.ready))
                self.assertLessEqual(sum(sizes), session_metadata.READ_BYTES)
                self.assertNotIn('Ancient goal', recaps.prompt(source))

    def test_cached_completed_revision_survives_a_different_cold_tail_window(self):
        path = self.transcript()
        with path.open('a') as stream:
            stream.write(json.dumps({'type': 'tool', 'content': 'x' * 1024 * 1024}) + '\n')
        self.exchange(path, prompt='Earlier work', turn='earlier')
        self.append(path, {'type': 'tool', 'content': 'x' * 160000})
        self.exchange(path, prompt='Latest work', turn='latest')
        source = self.source()
        cached = recaps.recap(source, {'source': 'generated', 'revision': source.revision,
                                      'summary': 'Latest progress.', 'next_action': None})
        write_json(self.folder('s1') / 'recap.json', cached)
        self.append(path, {'type': 'tool', 'content': 'x' * 64000})
        cold = self.new_console()
        cold.tick()
        self.assertEqual('Latest progress.', cold.sessions['s1'].description.text)

    def test_a_large_append_jumps_to_the_latest_completed_turn(self):
        path = self.transcript()
        self.exchange(path, prompt='Earlier work')
        self.console.tick()
        self.append(path, {'type': 'tool', 'content': 'x' * 1024 * 1024})
        self.exchange(path, prompt='New work', turn='new')
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary', 'content': 'New work complete.'})
        self.clock.now += 1
        self.console.tick()
        self.assertEqual('New work complete.', self.console.sessions['s1'].description.text)


class RecapFiles(RecapCase):
    def test_native_recaps_wait_for_complete_records_and_never_cover_later_work(self):
        path = self.transcript()
        self.exchange(path)
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary', 'content': 'Clock complete.'})
        self.console.tick()
        self.assertEqual('Clock complete.', self.console.sessions['s1'].description.text)
        self.exchange(path, turn='two', prompt='Add alarms')
        with path.open('a') as stream:
            stream.write('{"sessionId":"s1","type":"system","subtype":"away_summary","content":"Alarms')
        self.clock.now += 1
        self.console.tick()
        self.assertEqual('Clock complete.', self.console.sessions['s1'].description.text)
        with path.open('a') as stream:
            stream.write(' complete."}\n')
        self.clock.now += 1
        self.console.tick()
        self.assertEqual('Alarms complete.', self.console.sessions['s1'].description.text)
        self.assertEqual('native-model', self.source().model)

    def test_a_cold_partial_tail_keeps_the_newer_saved_recap(self):
        path = self.transcript()
        self.exchange(path)
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary', 'content': 'Old recap'})
        self.exchange(path, turn='new', prompt='Add alarms')
        source = self.source()
        cached = recaps.recap(source, {'source': 'generated', 'revision': source.revision,
                                      'summary': 'New progress.', 'next_action': None})
        write_json(self.folder('s1') / 'recap.json', cached)
        with path.open('a') as stream:
            stream.write('{"sessionId":"s1","type":"system","subtype":"away_summary","content":"New')
        cold = self.new_console()
        cold.tick()
        self.assertEqual(('New progress.', cached),
                         (cold.sessions['s1'].description.text, read_json(self.folder('s1') / 'recap.json')))
        with path.open('a') as stream:
            stream.write(' recap"}\n')
        self.clock.now += 1
        cold.tick()
        self.assertEqual('New recap', cold.sessions['s1'].description.text)

    def test_tool_output_does_not_advance_a_revision_and_replacement_invalidates_the_cache(self):
        path = self.transcript()
        self.exchange(path)
        original = self.source().revision
        cached = recaps.recap(self.source(), {'source': 'generated', 'revision': original,
            'through_at': self.clock.now, 'generated_at': self.clock.now, 'summary': 'Original work', 'next_action': None})
        write_json(self.folder('s1') / 'recap.json', cached)
        self.append(path, {'sessionId': 's1', 'type': 'tool', 'content': 'large output'})
        self.assertEqual(original, self.source().revision)
        path.unlink()
        self.exchange(path, turn='new', prompt='Different work')
        self.assertFalse(recaps.valid(cached, self.source()))
        self.assertEqual('Different work', self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now).text)

    def test_recent_utf8_turns_skip_old_partial_records_sidechains_and_injections(self):
        path = self.transcript()
        self.exchange(path, prompt='時計' * 1000)
        self.append(path, {'sessionId': 's1', 'isSidechain': True, 'type': 'user', 'message': {'content': 'Secret side task'}},
                    {'sessionId': 's1', 'isSidechain': True, 'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Secret side result'}], 'stop_reason': 'end_turn'}},
                    {'sessionId': 's1', 'type': 'user', 'isMeta': True, 'message': {'content': 'PROJECTOR WATCH event'}})
        self.exchange(path, prompt='Fix 時計 labels', turn='latest')
        with patch.object(session_metadata, 'READ_BYTES', 2048):
            value = self.source()
        self.assertTrue(value.ready)
        request = recaps.prompt(value)
        self.assertIn('時計', request)
        self.assertNotIn('Secret side task', request)
        self.assertNotIn('PROJECTOR WATCH', request)
        self.assertLessEqual(len(request.encode()), 32768)
        with patch.object(Path, 'open', side_effect=AssertionError('unchanged history must not be read')):
            # The reader itself performs only a stat on the hot path.
            self.console.metadata.conversations['s1'].read(path)

    def test_codex_requires_a_completed_turn_and_rollback_invalidates_old_recaps(self):
        path = self.transcript(backend='codex')
        self.append(path, {'type': 'session_meta', 'payload': {'id': 's1', 'source': 'cli', 'model_provider': 'openai'}},
                    {'type': 'turn_context', 'payload': {'model': 'native-model'}},
                    {'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 'first'}},
                    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                     'content': [{'type': 'input_text', 'text': 'Make it work'}]}},
                    {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                     'content': [{'type': 'output_text', 'text': 'It works'}]}})
        self.assertEqual(('', False), (self.source(backend='codex').revision, self.source(backend='codex').idle))
        self.append(path, {'type': 'event_msg', 'timestamp': watch.stamp(self.clock.now),
                          'payload': {'type': 'task_complete', 'turn_id': 'first'}})
        value = self.source(backend='codex')
        self.assertEqual(('native-model', 'openai', True), (value.model, value.provider, value.idle))
        cached = recaps.recap(value, {'revision': value.revision, 'summary': 'Done'})
        self.append(path, {'type': 'event_msg', 'timestamp': '2026-01-01T00:00:00Z',
                          'payload': {'type': 'thread_rolled_back', 'num_turns': 1}})
        self.assertFalse(recaps.valid(cached, self.source(backend='codex')))

    def test_failed_and_disabled_refreshes_keep_the_last_valid_recap(self):
        path = self.transcript()
        self.exchange(path)
        value = self.source()
        cached = recaps.recap(value, {'source': 'generated', 'revision': value.revision, 'through_at': self.clock.now,
                                     'summary': 'Clock complete.', 'next_action': None})
        write_json(self.folder('s1') / 'recap.json', cached)
        self.exchange(path, turn='two', prompt='Now add alarms')
        value = self.source()
        write_json(self.folder('s1') / 'recap-attempt.json', {'generation': 'attempt', 'revision': value.revision})
        recaps.finish(self.root, 's1', 'attempt', self.clock.now, error='Usage limited')
        result = self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        self.assertEqual(('Clock complete.', 'refresh failed'), (result.text, result.state))
        self.assertIn('Usage limited', result.details(self.clock.now))
        (self.home / '.projector.toml').write_text('[console.recaps]\ngenerate = false\n')
        self.clock.now += recaps.RENEW
        result = self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        self.assertEqual(('Clock complete.', 'generation disabled'), (result.text, result.state))
        self.assertFalse(read_json(self.folder('s1') / 'recap-request.json')['pending'])

    def test_managed_completion_uses_execution_outcomes_without_adding_commands(self):
        folder = self.folder('managed')
        store = Store(folder)
        write_json(folder / 'agent.json', {'schema_version': 1, 'model': 'chosen-model'})
        write_json(folder / 'runtime.json', {'owner': 'managed', 'backend': 'codex', 'state': 'ready', 'launch': 'launch'})
        store.enqueue('one', 'Build a clock', [])
        store.begin('one', 'worker')
        store.event('text', {'text': 'The clock works'}, 'one')
        before = store.commands()
        self.assertFalse(self.source('managed', 'codex').revision)
        store.finish('one', 'worker', 'completed')
        value = self.source('managed', 'codex')
        self.assertTrue(value.idle)
        self.assertEqual('chosen-model', value.model)
        self.assertEqual('The clock works', value.history[0][1]['text'])
        self.console.recaps.read('managed', 'codex', str(self.home), self.clock.now)
        self.assertEqual([command['id'] for command in before], [command['id'] for command in store.commands()])

    def test_old_managed_recaps_survive_new_turns_but_not_a_new_history_owner(self):
        folder = self.folder('managed')
        current = {'owner': 'managed', 'backend': 'codex', 'state': 'ready', 'generation': 'worker'}
        write_json(folder / 'runtime.json', current)
        store = Store(folder)
        store.enqueue('first', 'Build a clock', [])
        store.begin('first', 'worker')
        store.event('text', {'text': 'Clock complete.'}, 'first')
        store.finish('first', 'worker', 'completed')
        value = self.source('managed', 'codex')
        cached = recaps.recap(value, {'revision': value.revision, 'summary': 'Earlier progress', 'next_action': None})
        write_json(folder / 'recap.json', cached)
        for index in range(9):
            ident = 'later-' + str(index)
            store.enqueue(ident, 'Add another feature', [])
            store.begin(ident, 'worker')
            store.event('text', {'text': 'Feature complete.'}, ident)
            store.finish(ident, 'worker', 'completed')
        self.assertEqual('Earlier progress', self.console.recaps.read('managed', 'codex', str(self.home), self.clock.now).text)
        write_json(folder / 'runtime.json', {**current, 'generation': 'new-owner'})
        value = self.source('managed', 'codex')
        self.assertEqual('', value.revision)
        self.assertFalse(recaps.valid(cached, value))

    def test_scheduler_shares_attempts_between_consoles_and_honors_crash_backoff_and_expiry(self):
        path = self.transcript(backend='codex')
        folder = self.folder('s1')
        request = {'session': 's1', 'backend': 'codex', 'cwd': str(self.home), 'revision': 'first',
                   'epoch': 'epoch', 'expires_at': self.clock.now + 10000, 'pending': True, 'enqueued_at': self.clock.now}
        write_json(folder / 'recap-request.json', request)
        spawned = []
        spawn = lambda command, **kwargs: spawned.append(command)
        recaps.coordinate(self.root, self.clock.now, spawn=spawn)
        recaps.coordinate(self.root, self.clock.now, spawn=spawn)
        self.assertEqual(1, len(spawned))
        recaps.coordinate(self.root, self.clock.now + 301, spawn=spawn)
        recaps.coordinate(self.root, self.clock.now + 302, spawn=spawn)
        self.assertEqual(1, len(spawned))
        request['revision'] = 'newer'
        write_json(folder / 'recap-request.json', request)
        recaps.coordinate(self.root, self.clock.now + 303, spawn=spawn)
        self.assertEqual(2, len(spawned))
        recaps.coordinate(self.root, self.clock.now + 20000, spawn=spawn)
        self.assertEqual(2, len(spawned))

    def test_missing_optional_support_backs_off_without_installing_or_erasing_the_cache(self):
        path = self.transcript()
        self.exchange(path)
        value = self.source()
        cached = recaps.recap(value, {'revision': value.revision, 'summary': 'Clock complete.', 'next_action': None})
        write_json(self.folder('s1') / 'recap.json', cached)
        self.exchange(path, turn='new', prompt='Add alarms')
        self.source()
        self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        started = []
        recaps.coordinate(self.root, self.clock.now, spawn=lambda *args, **kwargs: started.append(args))
        self.assertEqual([], started)
        self.assertEqual(cached, read_json(self.folder('s1') / 'recap.json'))
        attempt = read_json(self.folder('s1') / 'recap-attempt.json')
        self.assertIn('Optional agent environment unavailable', attempt['error'])
        self.assertGreater(attempt['retry_at'], self.clock.now)
        self.assertFalse(runtime.environment(self.root).exists())

    def test_generic_processes_never_queue_generation(self):
        write_json(self.folder('generic') / 'agent.json', {'schema_version': 1, 'summary': 'Build process'})
        result = self.console.recaps.read('generic', 'process', str(self.home), self.clock.now)
        self.assertEqual('Build process', result.text)
        self.assertFalse((self.folder('generic') / 'recap-request.json').exists())

    def test_details_follow_keyboard_and_mouse_selection_without_changing_the_body(self):
        for name in ('s1', 's2'):
            path = self.transcript(name)
            self.exchange(path, name=name)
        self.console.tick()
        self.console.selected = 's1'
        before = self.screen()
        self.press('p')
        self.assertEqual(before, self.screen())
        self.assertEqual(1, len(self.console.footer(90)))
        for key in ('down', 'k', 'end', 'home', 'pagedown', 'pageup', 'j', 'g', 'G'):
            self.press('right', key)
            self.console.footer(90)
            self.assertEqual((self.console.viewed().name, 'home'), self.console.recap_owner)
            self.assertEqual(0, self.console.recap_page)
        self.console.click(console.Target('s1'))
        self.console.footer(90)
        self.assertEqual(('s1', 'home'), self.console.recap_owner)
        self.press('esc', 'enter', 'p')
        self.assertEqual('panel', self.console.view)
        self.press('esc')
        self.assertEqual('panel', self.console.view)

    def test_a_complete_native_recap_survives_a_partial_trailing_record_on_first_read(self):
        path = self.transcript()
        self.exchange(path)
        self.append(path, {'sessionId': 's1', 'type': 'system', 'subtype': 'away_summary', 'content': 'Clock complete.'})
        with path.open('a') as stream:
            stream.write('{"type":')
        self.console.tick()
        self.assertEqual('Clock complete.', self.console.sessions['s1'].description.text)

    def test_rewriting_a_transcript_in_place_cannot_reuse_a_removed_revision(self):
        path = self.transcript()
        self.exchange(path)
        value = self.source()
        cached = recaps.recap(value, {'revision': value.revision, 'summary': 'Original work'})
        path.write_text('')
        self.exchange(path, prompt='Replacement goal ' * 200, turn='replacement')
        self.assertFalse(recaps.valid(cached, self.source()))

    def test_machine_spacing_and_fifo_survive_a_coalesced_revision(self):
        path = self.transcript(backend='codex')
        now = self.clock.now
        for name, enqueued in (('s1', now), ('s2', now + 1)):
            write_json(self.folder(name) / 'recap-request.json', {'session': name, 'backend': 'codex',
                'revision': 'one', 'epoch': 'epoch', 'cwd': str(self.home), 'pending': True, 'enqueued_at': enqueued, 'expires_at': now + 1000})
        spawned = []
        spawn = lambda command, **kwargs: spawned.append(command[-2])
        recaps.coordinate(self.root, now, spawn=spawn)
        attempt = read_json(self.folder('s1') / 'recap-attempt.json')
        recaps.finish(self.root, 's1', attempt['generation'], now)
        recaps.coordinate(self.root, now + 59, spawn=spawn)
        self.assertEqual(['s1'], spawned)
        recaps.coordinate(self.root, now + 60, spawn=spawn)
        self.assertEqual(['s1', 's2'], spawned)

    def test_a_generic_selection_restores_hints_and_managed_details_preserve_a_draft(self):
        self.console = agent_console.Console(self.root, clock=self.clock, gh=self.gh)
        self.transcript()
        watch.renew(self.root, 'other', 'stream', self.clock.now)
        write_json(self.folder('other') / 'agent.json', {'schema_version': 1, 'host': 'process', 'summary': 'Build'})
        self.console.tick()
        self.console.selected = 's1'
        self.press('p')
        self.console.click(console.Target('other'))
        self.assertNotIn('p recap', self.console.footer(120)[0].text)
        self.console.click(console.Target('s1'))
        self.assertIn('p recap', self.console.footer(120)[0].text)
        folder = self.folder('managed')
        write_json(folder / 'runtime.json', {'owner': 'managed', 'state': 'ready', 'backend': 'codex',
                   'cwd': str(self.home), 'renewed_at': self.clock.now})
        Store(folder)
        self.clock.now += 1
        self.console.tick()
        self.console.selected = 's1'
        self.press('p')
        self.console.click(console.Target('managed'))
        self.assertEqual('home', self.console.view)
        self.assertIn('Recap:', self.console.footer(1000)[0].text)
        self.press('esc')
        self.console.open_panel('managed')
        self.type('keep this draft')
        before = self.console.lines(100)[0]
        self.press('up', 'p', 'right')
        self.assertEqual(1, len(self.console.footer(80)))
        self.assertIn('Recap:', ''.join(self.console.recap_line(1000).text))
        self.press('esc')
        self.assertEqual('keep this draft', self.console.field.text)
        self.assertEqual([one.text for one in before], [one.text for one in self.console.lines(100)[0]])


class OutputTests(unittest.TestCase):
    def test_malformed_or_oversized_output_is_rejected_and_terminal_controls_are_removed(self):
        for value in ('not JSON', '[]', '{"summary":"", "next_action":null}',
                      json.dumps({'summary': 'x' * 701, 'next_action': None})):
            with self.subTest(value=value[:30]), self.assertRaises(ValueError):
                recaps.output(value)
        self.assertEqual({'summary': 'Work done', 'next_action': None},
                         recaps.output('{"summary":"\\u001b[31mWork\\n done\\u001b[0m", "next_action":null}'))
        source = session_metadata.Conversation('s', 'codex', history=[[{'role': 'user', 'text': 'api_key=sk-secret-secret-secret 時計' * 40000}]])
        self.assertNotIn('sk-secret-secret-secret', recaps.prompt(source))
        self.assertLessEqual(len(recaps.prompt(source).encode()), 32768)


class WorkerTests(RecapCase, unittest.IsolatedAsyncioTestCase):
    async def test_a_new_turn_cancels_generation_and_cannot_publish_an_obsolete_response(self):
        path = self.transcript()
        self.exchange(path)
        value = self.source()
        self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        folder = self.folder('s1')
        write_json(folder / 'recap-attempt.json', {'generation': 'g', 'revision': value.revision, 'started_at': self.clock.now, 'lease_until': self.clock.now + 50})
        async def provider(*args):
            self.append(path, {'sessionId': 's1', 'type': 'user', 'uuid': 'later', 'message': {'content': 'New work'}})
            return '{"summary":"obsolete", "next_action":null}'
        with patch.object(runtime_backends, 'recap_claude', provider):
            await recap_worker.run(self.root, 's1', 'g')
        self.assertFalse((folder / 'recap.json').exists())
        self.assertIn('changed', read_json(folder / 'recap-attempt.json')['error'])

    async def test_success_is_published_only_by_the_worker_generation_that_owns_the_lease(self):
        path = self.transcript()
        self.exchange(path)
        self.source()
        self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        folder = self.folder('s1')
        write_json(folder / 'recap-attempt.json', {'generation': 'new-worker', 'lease_until': self.clock.now + 50})
        calls = []
        async def provider(*args):
            calls.append(True)
            return '{"summary":"Clock complete.", "next_action":null}'
        with patch.object(runtime_backends, 'recap_claude', provider):
            await recap_worker.run(self.root, 's1', 'old-worker')
            self.assertFalse((folder / 'recap.json').exists())
            await recap_worker.run(self.root, 's1', 'new-worker')
        self.assertEqual('Clock complete.', read_json(folder / 'recap.json')['summary'])
        self.assertEqual(1, len(calls))

    async def test_an_inflight_request_is_cancelled_when_the_user_starts_new_work(self):
        path = self.transcript()
        self.exchange(path)
        self.source()
        self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        folder = self.folder('s1')
        write_json(folder / 'recap-attempt.json', {'generation': 'g', 'lease_until': self.clock.now + 50})
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def provider(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        with patch.object(runtime_backends, 'recap_claude', provider):
            task = asyncio.create_task(recap_worker.run(self.root, 's1', 'g'))
            await asyncio.wait_for(started.wait(), 2)
            self.append(path, {'sessionId': 's1', 'type': 'user', 'uuid': 'new', 'message': {'content': 'New task'}})
            try:
                done, _ = await asyncio.wait({task}, timeout=2)
                self.assertIn(task, done, 'The worker kept running after a new user turn')
            finally:
                if not task.done():
                    task.cancel()
                    await task
        self.assertTrue(cancelled.is_set())
        self.assertFalse((folder / 'recap.json').exists())

    async def test_provider_reset_backoff_preserves_the_last_good_cache(self):
        path = self.transcript()
        self.exchange(path)
        value = self.source()
        cached = recaps.recap(value, {'revision': value.revision, 'summary': 'Original recap', 'next_action': None})
        folder = self.folder('s1')
        write_json(folder / 'recap.json', cached)
        self.exchange(path, turn='next', prompt='Add alarms')
        self.source()
        self.console.recaps.read('s1', 'claude', str(self.home), self.clock.now)
        write_json(folder / 'recap-attempt.json', {'generation': 'g', 'lease_until': self.clock.now + 50})
        async def provider(*args):
            raise runtime_backends.RecapError('Usage limited', self.clock.now + 7200)
        with patch.object(runtime_backends, 'recap_claude', provider):
            await recap_worker.run(self.root, 's1', 'g')
        self.assertEqual(cached, read_json(folder / 'recap.json'))
        self.assertEqual(self.clock.now + 7200, read_json(folder / 'recap-attempt.json')['retry_at'])


RPC_PEER = r'''
import json, os, sys
from pathlib import Path
cwd = Path.cwd()
(cwd / 'peer.pid').write_text(str(os.getpid()))

def emit(value):
    print(json.dumps(value), flush=True)

for line in sys.stdin:
    value = json.loads(line)
    with (cwd / 'rpc.jsonl').open('a') as log:
        log.write(json.dumps(value) + '\n')
    method = value.get('method')
    if method == 'initialize':
        emit({'id': value['id'], 'result': {'userAgent': 'projector/0.172.0'}})
    elif method == 'config/read':
        emit({'id': value['id'], 'result': {'config': {'mcp_servers': {'outside': {}}}}})
    elif method == 'thread/start':
        emit({'id': value['id'], 'result': {'thread': {'id': 'temporary'}, 'sandbox': {'type': 'readOnly'}}})
    elif method == 'turn/start':
        emit({'method': 'turn/started', 'params': {'threadId': 'temporary', 'turn': {'id': 'turn'}}})
        emit({'id': value['id'], 'result': {'turn': {'id': 'turn'}}})
        if (cwd / 'hang').exists():
            continue
        emit({'method': 'item/completed', 'params': {'threadId': 'temporary', 'turnId': 'turn',
              'item': {'type': 'agentMessage', 'id': 'answer', 'text': '{"summary":"Clock complete.","next_action":null}'}}})
        emit({'method': 'turn/completed', 'params': {'threadId': 'temporary', 'turn': {'id': 'turn', 'status': 'completed'}}})
    elif method in ('turn/interrupt', 'thread/unsubscribe'):
        emit({'id': value['id'], 'result': {}})
(cwd / 'closed').touch()
'''


@unittest.skipIf(os.name == 'nt', 'The terminal runtime uses POSIX executables')
class CodexIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.executable = self.folder / 'codex-peer'
        self.executable.write_text('#!' + sys.executable + '\n' + RPC_PEER)
        self.executable.chmod(0o755)
        self.options = {'cwd': str(self.folder), 'executable': str(self.executable), 'session': 'source-thread',
                        'model': 'source-model', 'provider': 'source-provider'}

    def calls(self):
        return [json.loads(line) for line in (self.folder / 'rpc.jsonl').read_text().splitlines()]

    async def test_codex_uses_a_new_ephemeral_thread_without_source_resume_tools_or_persistence(self):
        result = await asyncio.wait_for(runtime_backends.recap_codex(self.options, 'Summarize\n[]', recaps.SCHEMA), 3)
        self.assertEqual('Clock complete.', recaps.output(result)['summary'])
        calls = self.calls()
        self.assertNotIn('thread/resume', [one.get('method') for one in calls])
        start = next(one['params'] for one in calls if one.get('method') == 'thread/start')
        self.assertEqual(('source-model', 'source-provider', True, [], [], [], 'never'),
                         (start['model'], start['modelProvider'], start['ephemeral'], start['environments'],
                          start['dynamicTools'], start['runtimeWorkspaceRoots'], start['approvalPolicy']))
        self.assertEqual(':read-only', start['config']['default_permissions'])
        self.assertEqual({'outside': {'enabled': False}}, start['config']['mcp_servers'])
        self.assertFalse(start['config']['features.hooks'])
        self.assertFalse(start['config']['features.plugins'])
        self.assertFalse(start['config']['features.shell_tool'])
        self.assertEqual('thread/unsubscribe', calls[-1]['method'])
        self.assertTrue((self.folder / 'closed').exists())

    async def test_unsupported_codex_versions_start_no_model_turn(self):
        self.executable.write_text('#!' + sys.executable + '\n' + RPC_PEER.replace('projector/0.172.0', 'projector/0.100.0'))
        with self.assertRaisesRegex(runtime_backends.RecapError, '0.172.0'):
            await runtime_backends.recap_codex(self.options, 'Summarize\n[]', recaps.SCHEMA)
        self.assertNotIn('thread/start', [one.get('method') for one in self.calls()])
        self.assertTrue((self.folder / 'closed').exists())

    async def test_cancelling_an_acknowledged_turn_interrupts_detaches_and_reaps_the_peer(self):
        (self.folder / 'hang').touch()
        ready = asyncio.Event()
        original = runtime_backends.Codex.notification
        def notification(client, method, params):
            original(client, method, params)
            if method == 'turn/started':
                ready.set()
        with patch.object(runtime_backends.Codex, 'notification', notification):
            task = asyncio.create_task(runtime_backends.recap_codex(self.options, 'Summarize\n[]', recaps.SCHEMA))
            await asyncio.wait_for(ready.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
        calls = self.calls()
        self.assertEqual(['turn/interrupt', 'thread/unsubscribe'], [one.get('method') for one in calls][-2:])
        self.assertTrue((self.folder / 'closed').exists())


class ClaudeIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_claude_allows_only_its_schema_tool_and_closes_the_query_without_resuming(self):
        import types
        seen = {}
        async def query(*, prompt, options):
            seen.update(vars(options))
            try:
                block = type('ToolUseBlock', (), {})()
                block.name = 'StructuredOutput'
                assistant = type('AssistantMessage', (), {})()
                assistant.content = [block]
                yield assistant
                result = type('ResultMessage', (), {})()
                result.is_error, result.structured_output = False, {'summary': 'Clock complete.', 'next_action': None}
                yield result
            finally:
                seen['closed'] = True
        sdk = types.SimpleNamespace(ClaudeAgentOptions=lambda **kwargs: types.SimpleNamespace(**kwargs), query=query)
        with patch.dict(sys.modules, {'claude_agent_sdk': sdk}), patch.object(runtime_backends.shutil, 'which', return_value='/native/claude'):
            result = await runtime_backends.recap_claude({'cwd': '/work', 'session': 'source', 'model': 'source-model'}, 'Summarize\n[]', recaps.SCHEMA)
        self.assertEqual('Clock complete.', recaps.output(result)['summary'])
        self.assertEqual(([], [], {}, [], True, 'source-model', True),
                         (seen['tools'], seen['setting_sources'], seen['mcp_servers'], seen['plugins'],
                          seen['strict_mcp_config'], seen['model'], seen['closed']))
        self.assertNotIn('resume', seen)
        self.assertIn('no-session-persistence', seen['extra_args'])
