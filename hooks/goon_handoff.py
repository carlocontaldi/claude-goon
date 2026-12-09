"""What a fresh session needs from one that stopped at Timelord's Last call: a transcript digest and a prompt."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from limitwatch import tail_rows

FIRST_PROMPT_CHARS = 2000
PROMPT_CHARS = 800
LAST_PROMPTS = 8
REPLY_CHARS = 3000
STATUS_LINES = 30
COMMITS = 5
MAX_REPOS = 5
EDIT_TOOLS = {'Write': 'file_path', 'Edit': 'file_path', 'MultiEdit': 'file_path', 'NotebookEdit': 'notebook_path'}
# Claude Code's own wrappers, reminders and Timelord's note are rows of the user's, but not requests.
NOT_TYPED = (
    '<system-reminder',
    '<ide_',
    '<local-command',
    '<command-',
    '<task-notification',
    'Last call, a note from the user sent by Timelord',
)


def read_rows(path: Path) -> list[dict]:
    """The main conversation's rows, oldest first; unreadable lines are skipped."""
    rows = []
    try:
        with path.open(encoding='utf-8', errors='replace') as lines:
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and not row.get('isSidechain'):
                    rows.append(row)
    except OSError:
        pass
    return rows


def prompt_text(row: dict) -> str | None:
    """What the person typed in a user row; None for tool results, meta rows and Claude Code's own wrappers."""
    message = row.get('message')
    if row.get('type') != 'user' or row.get('isMeta') or not isinstance(message, dict):
        return None
    content = message.get('content')
    blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
    if not isinstance(blocks, list) or any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in blocks):
        return None
    texts = [b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text']
    text = '\n'.join(t.strip() for t in texts if isinstance(t, str) and not t.strip().startswith(NOT_TYPED)).strip()
    return text or None


def prompted_after(path: Path, after_ms: float) -> bool:
    """Whether the person typed into the session after `after_ms` (epoch ms): then it has gone on without Goon."""
    for row in tail_rows(path):
        if prompt_text(row) and stamp_ms(row) > after_ms:
            return True
    return False


def stamp_ms(row: dict) -> float:
    try:
        return datetime.fromisoformat(str(row.get('timestamp')).replace('Z', '+00:00')).timestamp() * 1000
    except ValueError:
        return 0.0


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + '…'


def changed_files(rows: list[dict]) -> list[tuple[str, int]]:
    """Files the session wrote or edited, with how many times, the most recently changed last."""
    counts: dict[str, int] = {}
    for row in rows:
        content = (row.get('message') or {}).get('content') if row.get('type') == 'assistant' else None
        for block in content if isinstance(content, list) else []:
            key = (
                EDIT_TOOLS.get(block.get('name'))
                if isinstance(block, dict) and block.get('type') == 'tool_use'
                else None
            )
            path = (block.get('input') or {}).get(key) if key else None
            if isinstance(path, str):
                counts[path] = counts.pop(path, 0) + 1  # re-inserted, so the order is by last change
    return list(counts.items())


def last_reply(rows: list[dict]) -> str:
    for row in reversed(rows):
        content = (row.get('message') or {}).get('content') if row.get('type') == 'assistant' else None
        texts = (
            [b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text']
            if isinstance(content, list)
            else []
        )
        if any(t.strip() for t in texts):
            return '\n'.join(texts).strip()
    return ''


def git_states(folders: list[Path]) -> list[tuple[str, str]]:
    """Status and latest commits of each repository the folders are in, at most MAX_REPOS of them."""
    states: dict[str, str] = {}
    for folder in folders:
        if len(states) >= MAX_REPOS or not folder.is_dir():
            continue
        try:
            top = subprocess.run(
                ['git', '-C', str(folder), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=10
            )
            root = top.stdout.strip()
            if top.returncode != 0 or root in states:
                continue
            status = subprocess.run(
                ['git', '-C', root, 'status', '--short', '--branch'], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            continue
        lines = status.stdout.splitlines()
        more = [f'... and {len(lines) - STATUS_LINES} more lines'] if len(lines) > STATUS_LINES else []
        commits = latest_commits(root)
        states[root] = '\n'.join(
            [*lines[:STATUS_LINES], *more, *(['', 'Latest commits:', *commits] if commits else [])]
        )
    return list(states.items())


def latest_commits(root: str) -> list[str]:
    """The repository's newest commits, one line each; none for a repository with no commits or a git that fails."""
    try:
        log = subprocess.run(
            ['git', '-C', root, 'log', f'-{COMMITS}', '--format=%h %ad %s', '--date=short'],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return log.stdout.splitlines()  # empty when git fails, as for a repository with no commits


def digest(record: dict, last_call: dict) -> str:
    """Facts a script can take from the transcript with no model: requests, files changed, the last reply, git state."""
    rows = read_rows(Path(record['transcript_path']))
    prompts = [text for text in map(prompt_text, rows) if text]
    files = changed_files(rows)
    noted = datetime.fromtimestamp(last_call.get('noted_at', 0) / 1000, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    lines = [
        f'# Handoff from Claude Code session {record["session_id"]}',
        '',
        f"Made by Goon from that session's transcript, with no model. The session stopped at Timelord's Last call "
        f'({record.get("limit", "usage limit")}) on {noted}. Working directory: {record["cwd"]}.',
        '',
        '## Requests, oldest first',
    ]
    shown = list(enumerate(prompts, 1))
    if len(shown) > LAST_PROMPTS + 1:
        lines.append(f'1. {cut(prompts[0], FIRST_PROMPT_CHARS)}')
        lines.append(f'({len(shown) - LAST_PROMPTS - 1} requests in between left out)')
        shown = shown[-LAST_PROMPTS:]
    lines += [f'{n}. {cut(text, FIRST_PROMPT_CHARS if n == 1 else PROMPT_CHARS)}' for n, text in shown]
    lines += ['', '## Files changed, most recent last']
    lines += [f'- {path} ({count} edit{"s" if count > 1 else ""})' for path, count in files] or ['- none']
    lines += ['', "## Claude's last message", cut(last_reply(rows), REPLY_CHARS) or '(none)', '', '## Git state']
    folders = [Path(record['cwd']), *(Path(path).parent for path, _ in reversed(files))]
    for root, status in git_states(folders) or [('', '')]:
        lines += [f'### {root}', '```', status, '```'] if root else ['No git repository found.']
    return '\n'.join(lines) + '\n'


def handoff_prompt(record: dict, last_call: dict, digest_path: Path) -> str:
    """The first message of the fresh session."""
    progress = last_call.get('progress_path')
    first = (
        f"1. Read {progress}: that session's own handoff (done, next, decisions, what did not work, open questions)."
        if progress
        else '1. That session named no progress file: its last message, in the digest, may hold the progress; '
        'otherwise look for a PROGRESS.md among the files the digest lists.'
    )
    return '\n'.join(
        [
            f'You are continuing the work of an earlier Claude Code session ({record["session_id"]}), which stopped '
            "at Timelord's Last call and saved its progress.",
            first,
            f'2. Read {digest_path}: facts a script took from its transcript (the requests, files changed, its last '
            'message, git state).',
            f'3. Trust the code, the commits and the files on disk over both. The full transcript is '
            f'{record["transcript_path"]}: search it only '
            'for a detail these miss; do not read it whole.',
            '4. Go on with the first item under Next. Do not redo what is listed as done.',
        ]
    )
