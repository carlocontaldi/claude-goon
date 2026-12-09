import json
import os
import subprocess
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_goon import NOW, SESSION, WithDirs, chat_row, stamp  # noqa: E402

HOOKS = Path(__file__).resolve().parent.parent / 'hooks'
sys.path.insert(0, str(HOOKS))
import goon  # noqa: E402
import goon_handoff as handoff  # noqa: E402

RESET = NOW + timedelta(hours=4)
EPOCH = int(RESET.timestamp())
ANSWERED_MS = (NOW + timedelta(minutes=1)).timestamp() * 1000


def user_row(text, at=NOW):
    return {'type': 'user', 'timestamp': stamp(at), 'message': {'role': 'user', 'content': text}}


def edit_row(path, at=NOW):
    block = {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': path}}
    return {'type': 'assistant', 'timestamp': stamp(at), 'message': {'role': 'assistant', 'content': [block]}}


def reply_row(text, at=NOW):
    block = {'type': 'text', 'text': text}
    return {'type': 'assistant', 'timestamp': stamp(at), 'message': {'role': 'assistant', 'content': [block]}}


class WithLastCall(WithDirs):
    """A Last call marker written by Timelord for SESSION, with Goon's marker folder pointed at it."""

    def setUp(self):
        super().setUp()
        self.markers = self.claude / 'last-call'
        self.markers.mkdir()
        patcher = mock.patch.object(goon, 'LAST_CALL_DIR', self.markers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def mark(self, choice, path, **extra):
        marker = {
            'sessionId': SESSION,
            'cwd': str(self.cwd),
            'transcriptPath': str(path),
            'kind': 'five_hour',
            'percentUsed': 99,
            'resetsAt': RESET.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
            'notedAt': NOW.timestamp() * 1000,
            'choice': choice,
            'answeredAt': ANSWERED_MS,
            **extra,
        }
        (self.markers / f'{SESSION}.json').write_text(json.dumps(marker))

    def last_call_record(self, path, choice):
        last = {'choice': choice, 'answered_at': ANSWERED_MS, 'noted_at': NOW.timestamp() * 1000}
        return {**self.record(path), 'limit': '5-hour limit', 'last_call': last}


class LastCallRegisterTest(WithLastCall):
    def test_a_choice_is_registered_for_its_reset_and_a_watcher_waits_for_it(self):
        path = self.transcript(user_row('fix the importer'))
        self.mark('fresh', path, progressPath='/w/PROGRESS.md')
        with mock.patch.object(goon, 'spawn_detached') as spawn:
            reply = goon.last_call(SESSION, '')
        [record] = goon.take_pending(EPOCH)
        self.assertEqual(
            record['last_call'],
            {**self.last_call_record(path, 'fresh')['last_call'], 'progress_path': '/w/PROGRESS.md'},
        )
        self.assertEqual(record['limit'], '5-hour limit')
        spawn.assert_called_once_with('wait', json.dumps({'epoch': EPOCH, 'label': '5-hour limit'}).encode())
        self.assertEqual(reply, {'resetAt': EPOCH, 'resumeAt': EPOCH + 60})

    def test_an_unanswered_or_left_last_call_registers_nothing(self):
        path = self.transcript(user_row('fix the importer'))
        for choice in ('ask', 'leave'):
            with self.subTest(choice=choice):
                self.mark(choice, path)
                with mock.patch.object(goon, 'spawn_detached') as spawn:
                    self.assertIsNone(goon.last_call(SESSION, ''))
                spawn.assert_not_called()
                self.assertFalse(goon.has_pending(EPOCH))

    def test_a_marker_without_a_readable_reset_time_registers_nothing(self):
        self.mark('here', self.transcript(user_row('fix the importer')), resetsAt='')
        with mock.patch.object(goon, 'spawn_detached') as spawn:
            self.assertIsNone(goon.last_call(SESSION, ''))
        spawn.assert_not_called()


class DecideLastCallTest(WithLastCall):
    def test_a_fresh_choice_starts_a_new_session_even_while_the_old_one_is_open(self):
        self.open_session()
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        self.assertEqual(goon.decide(self.last_call_record(path, 'fresh')), 'fresh')

    def test_resume_here_is_left_to_the_mod_while_open_and_resumed_once_closed(self):
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        self.assertEqual(goon.decide(self.last_call_record(path, 'here')), 'resume')
        self.open_session()
        self.assertEqual(goon.decide(self.last_call_record(path, 'here')), 'open')

    def test_a_prompt_typed_after_the_answer_means_the_person_went_on(self):
        later = NOW + timedelta(minutes=5)
        path = self.transcript(user_row('fix the importer'), reply_row('saved'), user_row('one more thing', later))
        for choice in ('here', 'fresh'):
            with self.subTest(choice=choice):
                self.assertEqual(goon.decide(self.last_call_record(path, choice)), 'continued')

    def test_a_background_task_reporting_back_after_the_answer_is_not_the_person_going_on(self):
        later = NOW + timedelta(minutes=5)
        notice = '<task-notification>\n<task-id>a8ba</task-id>\n<status>completed</status>\n</task-notification>'
        path = self.transcript(user_row('fix the importer'), reply_row('saved'), user_row(notice, later))
        self.assertEqual(goon.decide(self.last_call_record(path, 'fresh')), 'fresh')

    def test_a_fresh_choice_is_not_started_for_a_session_switched_off(self):
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        goon.choose(goon.DIR, SESSION, enabled=False)
        self.assertEqual(goon.decide(self.last_call_record(path, 'fresh')), 'session-off')


class CancelledLastCallTest(WithLastCall):
    """Timelord's bell rewrites the marker to Leave it: Goon reads it again where it acts."""

    def cancelled_record(self, choice='here'):
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        self.mark('leave', path)
        return self.last_call_record(path, choice)

    def test_a_cancelled_continuation_is_not_resumed_or_started_fresh(self):
        for choice in ('here', 'fresh'):
            with self.subTest(choice=choice):
                self.assertEqual(goon.decide(self.cancelled_record(choice)), 'session-off')

    def test_an_answer_that_still_says_continue_is_acted_on(self):
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        self.mark('here', path)
        self.assertEqual(goon.decide(self.last_call_record(path, 'here')), 'resume')

    def test_a_leave_it_marker_of_another_last_call_does_not_cancel_this_one(self):
        record = self.cancelled_record()
        self.mark('leave', record['transcript_path'], notedAt=NOW.timestamp() * 1000 + 1)
        self.assertEqual(goon.decide(record), 'resume')

    def test_a_session_with_no_last_call_is_not_cancelled_by_an_old_marker(self):
        path = self.transcript(user_row('fix the importer'))
        self.mark('leave', path)
        self.assertFalse(goon.last_call_cancelled(self.record(path)))

    def test_the_mod_gets_no_plan_for_a_cancelled_session_and_one_for_any_other(self):
        record = self.cancelled_record()
        payload = {key: record[key] for key in ('session_id', 'cwd', 'transcript_path')}
        goon.register(EPOCH, payload, {'last_call': record['last_call']})
        self.assertIsNone(goon.plan(SESSION))
        self.mark('here', record['transcript_path'])
        self.assertIsNotNone(goon.plan(SESSION))

    def test_the_list_says_it_was_cancelled(self):
        text = goon.describe(EPOCH, self.cancelled_record())
        self.assertIn('Last call cancelled in Timelord: nothing will be sent', text)
        self.assertNotIn('will send', text)


class DescribeLastCallTest(WithLastCall):
    def test_a_last_call_session_is_listed_as_waiting_not_as_continued(self):
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        text = goon.describe(EPOCH, self.last_call_record(path, 'here'))
        self.assertNotIn('already continued', text)

    def test_a_last_call_session_typed_into_after_the_answer_is_listed_as_continued(self):
        later = NOW + timedelta(minutes=5)
        path = self.transcript(user_row('fix the importer'), reply_row('saved'), user_row('one more thing', later))
        text = goon.describe(EPOCH, self.last_call_record(path, 'here'))
        self.assertIn('already continued: Goon will leave it alone', text)

    def test_a_fresh_choice_is_listed_as_a_fresh_session(self):
        path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        text = goon.describe(EPOCH, self.last_call_record(path, 'fresh'))
        self.assertIn('will continue in a fresh session in the same folder', text)
        self.assertNotIn('will send', text)


class ContinueByHandTest(WithLastCall):
    OTHER = '99999999-2222-3333-4444-555555555555'

    def setUp(self):
        super().setUp()
        self.path = self.transcript(user_row('fix the importer'), reply_row('/w/PROGRESS.md'))
        self.mark('leave', self.path, progressPath='/w/PROGRESS.md')
        other = self.root / 'other.jsonl'
        other.write_text(json.dumps(user_row('fix the exporter', NOW - timedelta(hours=1))) + '\n')
        older = {
            'sessionId': self.OTHER,
            'cwd': str(self.cwd),
            'transcriptPath': str(other),
            'notedAt': NOW.timestamp() * 1000,
        }
        (self.markers / f'{self.OTHER}.json').write_text(json.dumps(older))

    def test_the_latest_last_call_is_handed_over_with_its_progress_file_and_a_fresh_digest(self):
        reply = goon.continue_by_hand('this-session', '')
        [digest] = (self.dir / 'handoff').glob(f'{SESSION}-*.md')
        self.assertEqual(reply['sessionId'], SESSION)
        self.assertIn('1. Read /w/PROGRESS.md', reply['prompt'])
        self.assertIn(f'2. Read {digest}', reply['prompt'])
        self.assertIn('fix the importer', digest.read_text())

    def test_a_last_call_already_continued_is_passed_over_for_an_older_one(self):
        (self.dir / 'resumes').mkdir()
        (self.dir / 'resumes' / f'{SESSION}.json').write_text(json.dumps([(NOW + timedelta(hours=4)).isoformat()]))
        self.assertEqual(goon.continue_by_hand('this-session', '')['sessionId'], self.OTHER)

    def test_a_last_call_handed_over_once_is_not_offered_again_unless_named(self):
        first = goon.continue_by_hand('this-session', '')['sessionId']
        self.assertEqual((first, goon.continue_by_hand('this-session', '')['sessionId']), (SESSION, self.OTHER))
        self.assertEqual(goon.continue_by_hand('this-session', SESSION[:4])['sessionId'], SESSION)

    def test_a_session_typed_into_after_its_answer_is_passed_over(self):
        self.transcript(user_row('fix the importer'), user_row('one more thing', NOW + timedelta(minutes=5)))
        self.assertEqual(goon.continue_by_hand('this-session', '')['sessionId'], self.OTHER)

    def test_an_id_start_picks_an_older_last_call(self):
        self.assertEqual(goon.continue_by_hand('this-session', '9999')['sessionId'], self.OTHER)

    def test_the_session_asking_is_never_its_own_handover(self):
        self.assertEqual(goon.continue_by_hand(SESSION, '')['sessionId'], self.OTHER)

    def test_no_match_says_so_and_writes_nothing(self):
        self.assertEqual(
            goon.continue_by_hand('this-session', 'ffff'), {'said': 'No Last call of a session starting with ffff.'}
        )
        self.assertFalse((self.dir / 'handoff').exists())


class LaunchFreshTest(WithLastCall):
    def test_a_fresh_session_starts_in_the_folder_with_the_progress_file_and_a_digest(self):
        path = self.transcript(
            user_row('fix the importer'),
            edit_row('/w/importer.py'),
            edit_row('/w/PROGRESS.md'),
            edit_row('/w/importer.py'),
            reply_row('Saved.\n/w/PROGRESS.md'),
        )
        record = self.last_call_record(path, 'fresh')
        record['last_call']['progress_path'] = '/w/PROGRESS.md'
        with mock.patch.object(goon, 'claude_binary', return_value='/bin/claude'):
            with mock.patch.object(goon, 'start_supervisor') as start:
                self.assertEqual(goon.launch_fresh(record, EPOCH), 'fresh-started')
        [[job]] = [call.args for call in start.call_args_list]
        digest_path = self.dir / 'handoff' / f'{SESSION}-{EPOCH}.md'
        self.assertTrue(job['fresh'])
        self.assertEqual(job['cwd'], str(self.cwd))
        self.assertIn('1. Read /w/PROGRESS.md', job['message'])
        self.assertIn(f'2. Read {digest_path}', job['message'])
        digest = digest_path.read_text(encoding='utf-8')
        self.assertIn('1. fix the importer', digest)
        self.assertIn('- /w/PROGRESS.md (1 edit)\n- /w/importer.py (2 edits)', digest)
        self.assertIn("## Claude's last message\nSaved.\n/w/PROGRESS.md", digest)

    def test_with_no_progress_file_named_the_fresh_session_is_pointed_at_the_last_message_first(self):
        record = self.last_call_record(self.transcript(reply_row('Done: A. Next: B.')), 'fresh')
        with mock.patch.object(goon, 'claude_binary', return_value='/bin/claude'):
            with mock.patch.object(goon, 'start_supervisor') as start:
                goon.launch_fresh(record, EPOCH)
        [[job]] = [call.args for call in start.call_args_list]
        self.assertIn('its last message, in the digest, may hold the progress', job['message'])

    def test_a_fresh_session_is_named_after_the_old_one_and_given_its_id_up_front(self):
        record = self.last_call_record(self.transcript(reply_row('Saved.')), 'fresh')
        record['title'] = 'Fix the importer'
        with mock.patch.object(goon, 'claude_binary', return_value='/bin/claude'):
            with mock.patch.object(goon, 'can_name_sessions', return_value=True):
                with (
                    mock.patch.object(goon, 'start_supervisor') as start,
                    self.assertLogs(goon.logger, 'INFO') as logged,
                ):
                    goon.launch_fresh(record, EPOCH)
        [[job]] = [call.args for call in start.call_args_list]
        new_id, name = job['naming']
        self.assertEqual(name, 'Follow-up: Fix the importer')
        self.assertEqual(str(uuid.UUID(new_id)), new_id)
        self.assertEqual(record['fresh_name'], 'Follow-up: Fix the importer')
        self.assertIn(f'{SESSION[:8]}: fresh session {new_id}, "Follow-up: Fix the importer"', '\n'.join(logged.output))

    def test_each_further_continuation_is_numbered(self):
        name = goon.fresh_name
        self.assertEqual(
            name({'session_id': SESSION, 'title': 'Follow-up: Fix the importer'}), 'Follow-up #2: Fix the importer'
        )
        self.assertEqual(
            name({'session_id': SESSION, 'title': 'Follow-up #2: Fix the importer'}), 'Follow-up #3: Fix the importer'
        )
        self.assertEqual(name({'session_id': SESSION, 'title': 'Follow-up #9: Fix it'}), 'Follow-up #10: Fix it')

    def test_a_claude_without_the_naming_flags_starts_the_session_unnamed(self):
        record = self.last_call_record(self.transcript(reply_row('Saved.')), 'fresh')
        with mock.patch.object(goon, 'claude_binary', return_value='/bin/claude'):
            with mock.patch.object(goon, 'can_name_sessions', return_value=False):
                with mock.patch.object(goon, 'start_supervisor') as start:
                    self.assertEqual(goon.launch_fresh(record, EPOCH), 'fresh-started')
        [[job]] = [call.args for call in start.call_args_list]
        self.assertNotIn('naming', job)
        self.assertNotIn('fresh_name', record)

    def test_a_named_fresh_run_passes_its_id_and_name(self):
        argv = goon.resume_argv('/bin/claude', None, {'resume_permission_mode': ''}, ('1f2e', 'Follow-up: Fix it'))
        self.assertEqual(argv[4:8], ['--session-id', '1f2e', '--name', 'Follow-up: Fix it'])

    def test_naming_is_used_only_when_claude_lists_both_flags(self):
        def helped(text):
            return mock.patch.object(
                goon.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout=text)
            )

        with helped('  --session-id <uuid>\n  -n, --name <name>\n'):
            self.assertTrue(goon.can_name_sessions('/bin/claude'))
        with helped('  --session-id <uuid>\n'):
            self.assertFalse(goon.can_name_sessions('/bin/claude'))
        with mock.patch.object(goon.subprocess, 'run', side_effect=OSError):
            self.assertFalse(goon.can_name_sessions('/bin/claude'))

    def test_the_push_names_the_fresh_session(self):
        record = {'session_id': SESSION, 'title': 'Fix the importer', 'fresh_name': 'Follow-up: Fix the importer'}
        self.assertEqual(
            goon.session_lines([(record, 'fresh-started')]),
            '- Fix the importer: continued in a fresh session, "Follow-up: Fix the importer"',
        )

    def test_a_fresh_run_has_no_resume_flag(self):
        argv = goon.resume_argv('/bin/claude', None, {'resume_permission_mode': ''})
        self.assertEqual(argv[:4], ['/bin/claude', '-p', '--input-format', 'stream-json'])
        self.assertNotIn('--resume', argv)


class PromptTextTest(WithDirs):
    def test_only_what_the_person_typed_counts_as_a_request(self):
        rows = [
            user_row('fix the importer'),
            user_row(
                [
                    {'type': 'text', 'text': '<system-reminder>x</system-reminder>'},
                    {'type': 'text', 'text': 'and test it'},
                ]
            ),
            user_row([{'type': 'tool_result', 'tool_use_id': 't', 'content': 'ok'}]),
            user_row('Last call, a note from the user sent by Timelord: usage limit almost reached.\nStop.'),
            {**user_row('meta'), 'isMeta': True},
            chat_row('assistant'),
            user_row('<task-notification>\n<task-id>b0m7</task-id>\n</task-notification>'),
        ]
        self.assertEqual(
            [handoff.prompt_text(row) for row in rows],
            ['fix the importer', 'and test it', None, None, None, None, None],
        )

    def test_many_requests_keep_the_first_and_the_last_eight(self):
        path = self.transcript(*(user_row(f'request {n}') for n in range(1, 13)))
        text = handoff.digest(self.record(path), {'noted_at': 0})
        self.assertIn('1. request 1\n(3 requests in between left out)\n5. request 5', text)
        self.assertNotIn('request 4\n', text)

    def test_the_digest_shows_the_status_and_latest_commits_of_the_repository(self):
        env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com'}
        env.update(GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.com')
        for argv in (['init', '-q'], ['commit', '-q', '--allow-empty', '-m', 'add the importer']):
            subprocess.run(['git', '-C', str(self.cwd), *argv], check=True, env=env)
        (self.cwd / 'new.py').write_text('x = 1\n')
        text = handoff.digest(self.record(self.transcript(user_row('fix the importer'))), {'noted_at': 0})
        self.assertIn('?? new.py', text)
        self.assertRegex(text, r'Latest commits:\n[0-9a-f]+ \d{4}-\d\d-\d\d add the importer')

    def test_a_repository_with_no_commits_shows_its_status_and_no_commit_list(self):
        subprocess.run(['git', '-C', str(self.cwd), 'init', '-q'], check=True)
        (self.cwd / 'new.py').write_text('x = 1\n')
        text = handoff.digest(self.record(self.transcript(user_row('fix the importer'))), {'noted_at': 0})
        self.assertIn('?? new.py', text)
        self.assertNotIn('Latest commits:', text)
