import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from prototype.wf_observe.execution.coding_adapter import execute_coding


STUB = """
import json
import os
from pathlib import Path
import subprocess
import sys
import time

mode = sys.argv[1]
args = sys.argv[2:]
if args[0] == 'sandbox':
    assert args[:6] == ['sandbox', '-P', ':workspace', '-C', str(Path.cwd()), '--'], args
    assert Path(os.environ['CODEX_HOME']).parent == Path.cwd().parent
    if mode == 'sandbox_unavailable':
        sys.exit(17)
    check = args[6:]
    if len(check) == 5:
        # 替身只模拟探针回执。真实的 Windows 写权限由独立环境探针核对。
        inside, outside = map(Path, check[-2:])
        inside.touch()
        if mode == 'sandbox_open':
            outside.touch()
        sys.exit(0)
    sys.exit(subprocess.run(check).returncode)
assert args == [
    '-a', 'never', 'exec', '--json', '--ephemeral', '--ignore-user-config', '--ignore-rules',
    '--disable', 'hooks', '--disable', 'plugins', '--disable', 'apps', '-c', 'mcp_servers={}',
    '--sandbox', 'workspace-write', '--cd', str(Path.cwd()), '-',
], args
prompt = sys.stdin.read()
assert 'code.txt' in prompt.lower() and 'coding-canary' in prompt
assert 'Refer to the frozen requirement' in prompt
assert 'WF_CODING_TEST_SECRET' not in os.environ
print('unexpected raw provider output')
if mode == 'success':
    print(json.dumps({'type': 'item.completed', 'usage': {'input_tokens': 9900}}))
    print('x' * 100000)
    print(json.dumps({'type': 'turn.completed', 'usage': {
        'input_tokens': 123, 'output_tokens': 45, 'cached_input_tokens': True,
        'reasoning_output_tokens': -8, 'provider_secret': 'cannot enter the result',
    }}))
if mode in ('success', 'check_failed', 'check_modified'):
    Path('code.txt').write_bytes(b'new value\\n')
    Path('extra.bin').write_bytes(b'\\x00\\xff\\x02' * 12)
    Path('obsolete.txt').unlink()
    subprocess.run(['git', 'add', '--', 'code.txt'], check=True)
if mode == 'escaped':
    Path('outside.txt').write_text('out of scope')
if mode == 'ignored':
    Path('ignored.tmp').write_text('out of scope')
if mode == 'committed':
    subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-m', 'invalid head'], check=True)
if mode == 'staged_gitlink':
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    subprocess.run(['git', 'update-index', '--cacheinfo', f'160000,{base},code.txt'], check=True)
    Path('extra.bin').write_bytes(b'\\x00\\xff')
if mode == 'link':
    outside = Path(__file__).parent / 'external'
    if os.name == 'nt':
        from _winapi import CreateJunction
        CreateJunction(str(outside), str(Path.cwd() / 'linked'))
    else:
        Path('linked').symlink_to(outside, target_is_directory=True)
if mode == 'oversized':
    Path('code.txt').write_bytes(b'x' * (5 * 1024 * 1024))
if mode == 'provider_failed':
    sys.exit(13)
if mode in ('timeout', 'cancel'):
    marker = Path(__file__).parent / 'orphan-marker'
    subprocess.Popen([sys.executable, '-c', 'import sys,time; from pathlib import Path; time.sleep(1.4); Path(sys.argv[1]).touch()', str(marker)])
    (Path(__file__).parent / 'agent-started').touch()
    time.sleep(20)
"""


class CodingAdapterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.repo = self.root / 'target'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'core.autocrlf', 'false')
        (self.repo / 'code.txt').write_bytes(b'old value\n')
        (self.repo / 'obsolete.txt').write_bytes(b'old file\n')
        (self.repo / '.gitignore').write_text('ignored.tmp\n', encoding='utf-8')
        self.git('add', '--all')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'baseline')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.stub = self.root / 'codex_stub.py'
        self.stub.write_text(STUB, encoding='utf-8')
        self.workspace_root = self.root / 'workspaces'
        self.output = self.root / 'outputs'
        self.output.mkdir()

    def git(self, *arguments):
        return subprocess.check_output(['git', *arguments], cwd=self.repo, text=True)

    def execute(self, mode, *, timeout=10.0, cancel_event=None, paths=None, base_commit=None):
        return execute_coding(
            {
                'run_id': 'run-1', 'task_id': 'task-1', 'attempt_id': 'attempt-1',
                'attempt_no': 1, 'executor_id': 'coding.codex', 'target_id': 'todo',
                'base_commit': base_commit or self.base, 'output_dir': str(self.output),
                'timeout_seconds': timeout, 'task': {'name': 'coding-canary'},
                'spec_context': {'requirements': ['Refer to the frozen requirement']},
                'binding': {
                    'write_paths': paths if paths is not None else ['code.txt', 'extra.bin', 'obsolete.txt'],
                    'check_ids': ['canary'],
                    'outputs': [{'deliverable_id': 'canary-patch', 'kind': 'patch'}],
                },
                'inputs': [],
            },
            target={
                'repo': str(self.repo), 'base_commit': self.base,
                'codex_command': [sys.executable, str(self.stub), mode],
                'check_commands': {'canary': [sys.executable, '-c', {
                    'check_failed': 'raise SystemExit(9)',
                    'check_modified': 'from pathlib import Path; Path("code.txt").write_text("surprise")',
                }.get(mode, 'from pathlib import Path; assert Path("code.txt").read_bytes() == b"new value\\n"')]},
            },
            workspace_root=self.workspace_root,
            cancel_event=cancel_event or threading.Event(),
        )

    def assert_clean(self):
        self.assertEqual(self.git('status', '--porcelain', '--untracked-files=all'), '')
        self.assertEqual(self.git('worktree', 'list', '--porcelain').count('worktree '), 1)
        self.assertEqual(list(self.workspace_root.glob('*')), [])

    def test_patch_contains_staged_binary_untracked_and_deleted_files(self):
        os.environ['WF_CODING_TEST_SECRET'] = 'should not be inherited'
        self.addCleanup(os.environ.pop, 'WF_CODING_TEST_SECRET', None)
        result = self.execute('success', paths=['CODE.TXT', 'extra.bin', 'obsolete.txt'])
        self.assertEqual(result['status'], 'SUCCEEDED', result)
        self.assertEqual(result['exit_code'], 0)
        self.assertEqual(result['run_id'], 'run-1')
        self.assertEqual(result['task_id'], 'task-1')
        self.assertEqual(result['attempt_id'], 'attempt-1')
        self.assertIsNone(result['error'])
        self.assertEqual(result['usage'], {'input_tokens': 123, 'output_tokens': 45})
        self.assertNotIn('raw provider output', str(result))
        self.assertEqual([(check['check_id'], check['exit_code']) for check in result['checks']], [('canary', 0)])
        self.assertGreaterEqual(result['checks'][0]['duration_ms'], 0)
        [artifact] = result['artifacts']
        self.assertEqual((artifact['deliverable_id'], artifact['kind'], artifact['source_commit']), ('canary-patch', 'patch', self.base))
        patch = Path(artifact['path'])
        self.assertTrue(patch.is_relative_to(self.output))
        self.assert_clean()
        self.git('apply', '--check', str(patch))
        self.git('apply', str(patch))
        self.assertEqual((self.repo / 'code.txt').read_bytes(), b'new value\n')
        self.assertEqual((self.repo / 'extra.bin').read_bytes(), b'\x00\xff\x02' * 12)
        self.assertFalse((self.repo / 'obsolete.txt').exists())

    def test_rejects_invalid_changes_and_preserves_original_repository(self):
        for mode, reason in (
            ('escaped', 'WRITE_SCOPE_VIOLATION'), ('ignored', 'WRITE_SCOPE_VIOLATION'),
            ('committed', 'BASE_MISMATCH'), ('staged_gitlink', 'WRITE_SCOPE_VIOLATION'),
            ('oversized', 'PATCH_TOO_LARGE'),
            ('provider_failed', 'EXECUTOR_FAILED'), ('idle', 'NO_CHANGES'),
            ('check_failed', 'TEST_FAILED'), ('check_modified', 'TEST_FAILED'),
            ('sandbox_unavailable', 'CHECK_SANDBOX_UNAVAILABLE'), ('sandbox_open', 'CHECK_SANDBOX_UNAVAILABLE'),
        ):
            with self.subTest(mode=mode):
                result = self.execute(mode)
                self.assertEqual(result['status'], 'FAILED', result)
                self.assertEqual(result['error']['code'], reason, result)
                self.assertEqual(result['artifacts'], [])
                self.assertIsNone(result['usage'])
                if mode == 'check_failed':
                    self.assertEqual([(check['check_id'], check['exit_code']) for check in result['checks']], [('canary', 9)])
                if mode.startswith('sandbox_'):
                    self.assertEqual(result['checks'], [])
                self.assertEqual(list(self.output.iterdir()), [])
                self.assert_clean()

    def test_rejects_link_without_cleaning_its_external_destination(self):
        outside = self.root / 'external'
        outside.mkdir()
        keep = outside / 'keep.txt'
        keep.write_text('untouched', encoding='utf-8')
        result = self.execute('link')
        self.assertEqual(result['error']['code'], 'WRITE_SCOPE_VIOLATION', result)
        self.assertEqual(keep.read_text(encoding='utf-8'), 'untouched')
        self.assert_clean()

    def test_rejects_relative_traversal_and_requested_base_mismatch(self):
        result = self.execute('idle', paths=['../target/code.txt'])
        self.assertEqual(result['error']['code'], 'INVALID_BINDING', result)
        result = self.execute('idle', base_commit='a' * 40)
        self.assertEqual(result['error']['code'], 'BASE_MISMATCH', result)
        self.assert_clean()

    def test_timeout_terminates_development_process_tree(self):
        result = self.execute('timeout', timeout=1.5)
        self.assertEqual(result['status'], 'TIMED_OUT', result)
        self.assertEqual(result['error']['code'], 'HOST_TIMEOUT')
        self.assertEqual(result['artifacts'], [])
        self.assertTrue((self.root / 'agent-started').exists())
        time.sleep(1.6)
        self.assertFalse((self.root / 'orphan-marker').exists())
        self.assert_clean()

    def test_cancel_terminates_development_process_tree(self):
        cancel = threading.Event()

        def cancel_after_launch():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not (self.root / 'agent-started').exists():
                time.sleep(0.025)
            time.sleep(0.1)
            cancel.set()

        thread = threading.Thread(target=cancel_after_launch)
        thread.start()
        try:
            result = self.execute('cancel', cancel_event=cancel)
        finally:
            thread.join()
        self.assertTrue((self.root / 'agent-started').exists())
        self.assertEqual(result['status'], 'ABANDONED', result)
        self.assertEqual(result['error']['code'], 'WORKSPACE_INTERRUPTED')
        time.sleep(1.6)
        self.assertFalse((self.root / 'orphan-marker').exists())
        self.assert_clean()
