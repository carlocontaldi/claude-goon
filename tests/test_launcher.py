import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / 'hooks'
SCRIPT = 'goon.py'


def commands(node, shell=None):
    """Every hook command line in hooks.json that runs under `shell` (None: the default shell)."""
    if isinstance(node, dict):
        if 'command' in node and node.get('shell') == shell:
            yield node['command']
        node = list(node.values())
    if isinstance(node, list):
        for child in node:
            yield from commands(child, shell)


def powershells():
    """The PowerShell programs on this machine: Windows PowerShell 5.1 and PowerShell 7, where present."""
    return [path for path in (shutil.which('powershell'), shutil.which('pwsh')) if path]


@unittest.skipIf(os.name == 'nt', 'the hook command is a POSIX shell line')
class LauncherTest(unittest.TestCase):
    """The hook runs the first of `python3`, `python` and `py -3` that runs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name, 'bin')
        self.bin.mkdir()
        self.plugin = Path(tmp.name, 'plugin')
        (self.plugin / 'hooks').mkdir(parents=True)
        (self.plugin / 'hooks' / SCRIPT).write_text("import os, sys\nprint(os.environ['WHICH'], sys.stdin.read())\n")
        [self.command] = commands(json.loads((HOOKS / 'hooks.json').read_text())['hooks'])

    def install(self, name, works=True):
        """A stand-in for the interpreter `name`; a broken one exits at once, as the Windows Store stub does."""
        stub = self.bin / name
        # The Windows launcher `py` takes the version flag first; the stub refuses a call without it.
        flag = '[ "$1" = -3 ] || exit 8\nshift\n' if name == 'py' else ''
        stub.write_text(
            f'#!/bin/sh\n{flag}WHICH={name} exec "{sys.executable}" "$@"\n' if works else '#!/bin/sh\nexit 9\n'
        )
        stub.chmod(0o755)

    def run_hook(self):
        env = {'PATH': str(self.bin), 'CLAUDE_PLUGIN_ROOT': str(self.plugin)}
        return subprocess.run(['/bin/sh', '-c', self.command], input='payload', capture_output=True, text=True, env=env)

    def test_python3_is_used_when_it_runs(self):
        self.install('python3')
        self.install('python')
        self.assertEqual(self.run_hook().stdout, 'python3 payload\n')

    def test_python_is_used_when_python3_is_missing(self):
        self.install('python')
        self.assertEqual(self.run_hook().stdout, 'python payload\n')

    def test_python_is_used_when_python3_does_not_run(self):
        self.install('python3', works=False)
        self.install('python')
        self.assertEqual(self.run_hook().stdout, 'python payload\n')

    def test_py_is_used_when_neither_python3_nor_python_runs(self):
        self.install('python3', works=False)
        self.install('python', works=False)
        self.install('py')
        self.assertEqual(self.run_hook().stdout, 'py payload\n')

    def test_the_hook_fails_loudly_when_none_runs(self):
        self.install('python3', works=False)
        self.install('py', works=False)
        done = self.run_hook()
        self.assertEqual(done.returncode, 1)
        self.assertIn('no working python3, python or py', done.stderr)


@unittest.skipUnless(powershells(), 'no PowerShell on this machine')
class PowerShellLauncherTest(unittest.TestCase):
    """The PowerShell copy of the hook, for Windows without Git for Windows, runs as Claude Code starts it."""

    PAYLOAD = '{"cwd": "C:/Users/zoë/città", "session_id": "s-1"}'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name, 'bin')
        self.bin.mkdir()
        self.plugin = Path(tmp.name, 'plugin')
        (self.plugin / 'hooks').mkdir(parents=True)
        script = (
            "import os, sys\nsys.stdout.buffer.write(os.environ['WHICH'].encode() + b' ' + sys.stdin.buffer.read())\n"
        )
        (self.plugin / 'hooks' / SCRIPT).write_text(script)
        [self.command] = commands(json.loads((HOOKS / 'hooks.json').read_text())['hooks'], 'powershell')

    def install(self, name, works=True):
        """A stand-in for the interpreter `name`; a broken one exits at once, as the Windows Store stub does."""
        if os.name == 'nt':
            flag = '@if not "%~1"=="-3" exit /b 8\r\n' if name == 'py' else ''
            args = '%2 %3 %4 %5' if name == 'py' else '%*'
            body = f'{flag}@set WHICH={name}\r\n@"{sys.executable}" {args}\r\n' if works else '@exit /b 9\r\n'
            (self.bin / f'{name}.cmd').write_text(body)
            return
        stub = self.bin / name
        flag = '[ "$1" = -3 ] || exit 8\nshift\n' if name == 'py' else ''
        stub.write_text(
            f'#!/bin/sh\n{flag}WHICH={name} exec "{sys.executable}" "$@"\n' if works else '#!/bin/sh\nexit 9\n'
        )
        stub.chmod(0o755)

    def run_hook(self, shell):
        # The flags and the encoded command are the ones Claude Code passes to a `shell: powershell` hook.
        encoded = base64.b64encode(self.command.encode('utf-16-le')).decode()
        argv = [shell, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded]
        env = {**os.environ, 'PATH': str(self.bin), 'CLAUDE_PLUGIN_ROOT': str(self.plugin)}
        return subprocess.run(argv, input=self.PAYLOAD.encode(), capture_output=True, env=env)

    def test_the_input_reaches_python3_intact(self):
        self.install('python3')
        for shell in powershells():
            with self.subTest(shell=shell):
                received = self.run_hook(shell).stdout.decode().split(' ', 1)[1]
                # Windows PowerShell 5.1 pipes a BOM first; the hook scripts drop it, the rest must arrive intact.
                self.assertEqual(json.loads(received.removeprefix('\ufeff')), json.loads(self.PAYLOAD))

    def test_py_is_used_when_neither_python3_nor_python_runs(self):
        self.install('python3', works=False)
        self.install('py')
        for shell in powershells():
            with self.subTest(shell=shell):
                self.assertEqual(self.run_hook(shell).stdout.decode().split(' ', 1)[0], 'py')

    def test_the_hook_fails_loudly_when_none_runs(self):
        self.install('python3', works=False)
        for shell in powershells():
            with self.subTest(shell=shell):
                done = self.run_hook(shell)
                self.assertEqual(done.returncode, 1)
                self.assertIn(b'no working python3, python or py', done.stderr)
