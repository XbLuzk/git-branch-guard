#!/usr/bin/env python3
"""Integration tests using disposable repositories; no existing user repository is changed."""
import errno
import os
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

GUARD = Path(__file__).with_name('guard.py').resolve()
SESSION_VARS = ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CLAUDECODE', 'CURSOR_TRACE_ID')
spec = importlib.util.spec_from_file_location('branch_guard', GUARD)
guard_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard_module)


class OriginTests(unittest.TestCase):
    def check_chain(self, rows):
        return guard_module.from_idea_git(10, rows.get)

    def test_direct_idea_git_allowed(self):
        self.assertTrue(self.check_chain({10: (11, '/usr/bin/git'),
                                         11: (1, guard_module.IDEA_EXECUTABLE)}))

    def test_webstorm_git_allowed_and_terminal_blocked(self):
        ide = guard_module.WEBSTORM_EXECUTABLE
        self.assertTrue(self.check_chain({10: (11, '/usr/bin/git'), 11: (1, ide)}))
        self.assertFalse(self.check_chain({10: (11, '/usr/bin/git'),
                                          11: (12, '/bin/zsh'), 12: (1, ide)}))

    def test_openidea_git_allowed_and_terminal_blocked(self):
        ide = guard_module.OPENIDEA_EXECUTABLE
        self.assertTrue(self.check_chain({10: (11, '/usr/bin/git'), 11: (1, ide)}))
        self.assertTrue(self.check_chain({10: (11, '/usr/bin/git'),
                                          11: (12, '/opt/homebrew/bin/git'),
                                          12: (1, ide)}))
        self.assertFalse(self.check_chain({10: (11, '/usr/bin/git'),
                                          11: (12, '/bin/zsh'), 12: (1, ide)}))
        self.assertFalse(self.check_chain({10: (11, '/usr/bin/git'),
                                          11: (12, '/usr/local/bin/node'), 12: (1, ide)}))

    def test_nested_git_from_idea_allowed(self):
        self.assertTrue(self.check_chain({10: (11, '/usr/bin/git'),
                                         11: (12, '/opt/homebrew/bin/git'),
                                         12: (1, guard_module.IDEA_EXECUTABLE)}))

    def test_idea_terminal_and_agent_blocked(self):
        for executable in ['/bin/zsh', '/bin/bash', '/bin/sh', '/usr/bin/python3',
                           '/usr/local/bin/node', '/Applications/Other.app/Contents/MacOS/idea']:
            with self.subTest(executable=executable):
                self.assertFalse(self.check_chain({10: (11, '/usr/bin/git'),
                                                  11: (12, executable),
                                                  12: (1, guard_module.IDEA_EXECUTABLE)}))

    def test_missing_or_cyclic_parent_blocked(self):
        self.assertFalse(self.check_chain({}))
        self.assertFalse(self.check_chain({10: (10, '/usr/bin/git')}))
        self.assertFalse(self.check_chain({10: (1, '/usr/bin/git')}))

    def test_process_lookup_denied_blocks(self):
        with patch.object(guard_module, 'process_parent', side_effect=PermissionError):
            self.assertFalse(guard_module.from_idea_git(10))

    def test_ai_marker_overrides_idea(self):
        for key in (*SESSION_VARS, 'GIT_GUARD_INTENT'):
            with patch.dict(os.environ, {key: 'present'}, clear=True), \
                    patch.object(guard_module, 'from_idea_git', return_value=True):
                self.assertTrue(guard_module.enforce_hooks())

    def test_unmarked_terminal_checked_and_idea_exempt(self):
        with patch.dict(os.environ, {}, clear=True):
            for is_idea in (False, True):
                with patch.object(guard_module, 'from_idea_git', return_value=is_idea):
                    self.assertEqual(guard_module.enforce_hooks(), not is_idea)

    def test_windows_does_not_probe_unix_processes(self):
        with patch.object(guard_module, 'WINDOWS', True), \
                patch.object(guard_module.subprocess, 'run') as run:
            self.assertIsNone(guard_module.process_parent(10))
            run.assert_not_called()


class LockTests(unittest.TestCase):
    def test_competing_process_waits_until_lock_is_released(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code = ('import sys; from pathlib import Path; '
                    'sys.path.insert(0, sys.argv[1]); import guard; '
                    'root = Path(sys.argv[2]); '
                    '(root / "started").touch(); '
                    'exec("with guard.operation_lock(root / \'lock\'):\\n '
                    '(root / \'acquired\').touch()")')
            with guard_module.operation_lock(root / 'lock'):
                child = subprocess.Popen([sys.executable, '-c', code, str(GUARD.parent), str(root)],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    deadline = time.monotonic() + 10
                    while not (root / 'started').exists() and time.monotonic() < deadline:
                        if child.poll() is not None:
                            self.fail(child.communicate()[1].decode('utf-8', errors='replace'))
                        time.sleep(0.05)
                    self.assertTrue((root / 'started').exists())
                    time.sleep(0.2)
                    self.assertFalse((root / 'acquired').exists())
                except BaseException:
                    child.kill()
                    child.communicate()
                    raise
            try:
                _, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, stderr.decode('utf-8', errors='replace'))
                self.assertTrue((root / 'acquired').exists())
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()

    def test_lock_released_when_operation_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'lock'
            with self.assertRaises(ValueError):
                with guard_module.operation_lock(path):
                    raise ValueError('failed operation')
            with guard_module.operation_lock(path):
                pass

    def test_windows_lock_retries_contention_and_unlocks_after_failure(self):
        api = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=0,
                              locking=Mock(side_effect=[OSError(errno.EACCES, 'busy'), None, None]))
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(guard_module, 'WINDOWS', True), \
                patch.object(guard_module, 'msvcrt', api, create=True), \
                patch.object(guard_module.time, 'sleep') as sleep:
            with self.assertRaises(ValueError):
                with guard_module.operation_lock(Path(directory) / 'lock'):
                    raise ValueError('failed operation')
            sleep.assert_called_once()
            self.assertEqual([call.args[1:] for call in api.locking.call_args_list],
                             [(1, 1), (1, 1), (0, 1)])

    def test_windows_lock_propagates_other_errors(self):
        api = SimpleNamespace(LK_NBLCK=1, locking=Mock(side_effect=OSError(errno.EBADF, 'bad fd')))
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(guard_module, 'WINDOWS', True), \
                patch.object(guard_module, 'msvcrt', api, create=True), \
                patch.object(guard_module.time, 'sleep') as sleep:
            with self.assertRaises(OSError):
                with guard_module.operation_lock(Path(directory) / 'lock'):
                    self.fail('operation must not run without its lock')
            sleep.assert_not_called()


class WindowsHookTests(unittest.TestCase):
    def test_finds_shell_in_git_installation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'Git with spaces'
            shell = root / 'usr/bin/sh.exe'
            shell.parent.mkdir(parents=True)
            shell.touch()
            with patch.object(guard_module, 'out', return_value=str(root / 'mingw64/libexec/git-core')), \
                    patch.object(guard_module.shutil, 'which', return_value=None):
                self.assertEqual(guard_module.windows_shell(root), str(shell))

    def test_missing_shell_is_rejected(self):
        with patch.object(guard_module, 'out', return_value='/missing/git-core'), \
                patch.object(guard_module.shutil, 'which', return_value=None), \
                patch.object(Path, 'is_file', return_value=False):
            with self.assertRaises(guard_module.Rejected):
                guard_module.windows_shell(GUARD.parent)

    def test_original_hook_preserves_special_arguments_and_stdin(self):
        shell = guard_module.windows_shell(GUARD.parent) if os.name == 'nt' else shutil.which('sh')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hook = root / "原 hook with spaces ' $.before-git-branch-guard"
            hook.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > args\ncat > stdin\n',
                            encoding='utf-8', newline='\n')
            hook.chmod(0o755)
            args = ['origin', "路径 with ' spaces $HOME", '--literal']
            data = 'one two\nthree four\n'
            with patch.object(guard_module, 'WINDOWS', True), \
                    patch.object(guard_module, 'windows_shell', return_value=shell):
                result = guard_module.run_previous_hook(root, hook, args, data)
            self.assertEqual(result.returncode, 0)
            self.assertEqual((root / 'args').read_text(encoding='utf-8').splitlines(), args)
            self.assertEqual((root / 'stdin').read_bytes(), data.encode('utf-8'))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='git-branch-guard-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / 'origin.git'
        self.repo = self.root / 'repo'
        self.git(self.root, 'init', '--bare', '--initial-branch=master', str(self.remote))
        self.git(self.root, 'clone', str(self.remote), str(self.repo))
        self.git(self.repo, 'config', 'core.autocrlf', 'false')
        self.git(self.repo, 'config', 'user.name', 'guard-test')
        self.git(self.repo, 'config', 'user.email', 'guard-test@example.invalid')
        self.file('base', 'master')
        self.git(self.repo, 'add', 'base')
        self.git(self.repo, 'commit', '-m', 'base')
        self.git(self.repo, 'push', 'origin', 'master')
        self.master = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.git(self.repo, 'switch', '-c', 'test')
        self.file('unrelated', 'test-only')
        self.git(self.repo, 'add', 'unrelated')
        self.git(self.repo, 'commit', '-m', 'unrelated test change')
        self.git(self.repo, 'push', 'origin', 'test')
        self.git(self.repo, 'switch', 'master')
        self.git(self.repo, 'branch', 'legacy-safe', 'master')
        merged = self.git(self.repo, 'commit-tree', 'master^{tree}', '-p', 'master', '-p', 'test',
                          '-m', 'legacy merged test history').stdout.strip()
        self.git(self.repo, 'branch', 'legacy-merged', merged)
        self.guard('install')

    def git(self, repo, *args, ok=True, **kwargs):
        kwargs.setdefault('env', dict(os.environ, CODEX_THREAD_ID='guard-integration-test'))
        r = subprocess.run(['git', '-C', str(repo), *args], text=True, encoding='utf-8', capture_output=True, **kwargs)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def guard(self, *args, ok=True):
        r = subprocess.run([sys.executable, str(GUARD), '--repo', str(self.repo), *args],
                           text=True, encoding='utf-8', capture_output=True)
        if ok:
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r

    def file(self, name, text):
        (self.repo / name).write_text(text, encoding='utf-8')

    def create(self):
        self.guard('create', 'fix/safe')
        self.assertEqual(self.git(self.repo, 'rev-parse', 'fix/safe').stdout.strip(), self.master)
        self.guard('run', 'switch', 'fix/safe')

    def commit(self, name='safe'):
        self.file(name, 'safe change')
        self.git(self.repo, 'add', name)
        self.guard('run', 'commit', '-m', name)

    def test_create_fetches_master_and_no_upstream(self):
        self.create()
        self.assertEqual(self.git(self.repo, 'config', '--get', 'branch.fix/safe.merge', ok=False).returncode, 1)
        self.assertFalse((self.repo / 'unrelated').exists())

    def test_unicode_paths_rules_and_pinned_hook_interpreter(self):
        new_repo = self.root / "项目 with spaces ' $"
        self.repo.rename(new_repo)
        self.repo = new_repo
        tools = self.root / "工具 with spaces ' $"
        tools.mkdir()
        script = tools / 'guard.py'
        script.write_bytes(GUARD.read_bytes())
        (self.repo / 'AGENTS.md').write_text('规则：使用守卫。\n', encoding='utf-8')
        # Install from the relocated script; all subsequent Git hook invocations
        # must successfully handle both Unicode and shell metacharacters.
        result = subprocess.run([sys.executable, str(script), '--repo', str(self.repo), 'install'],
                                text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.guard('create', 'feat/中文')
        self.guard('run', 'switch', 'feat/中文')
        self.commit()
        self.guard('check')
        self.guard('run', 'push')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'refs/heads/feat/中文').stdout,
                         self.git(self.repo, 'rev-parse', 'HEAD').stdout)
        for name in ('pre-commit', 'pre-push', 'reference-transaction'):
            self.assertNotIn(b'\r', (self.repo / '.git/hooks' / name).read_bytes())

    def test_original_push_hook_receives_arguments_and_stdin(self):
        hook = self.repo / '.git/hooks/pre-push.before-git-branch-guard'
        hook.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > .git/original-args\n'
                        'cat > .git/original-stdin\n', encoding='utf-8', newline='\n')
        hook.chmod(0o755)
        self.create()
        self.commit()
        self.guard('run', 'push')
        args = (self.repo / '.git/original-args').read_text(encoding='utf-8').splitlines()
        self.assertEqual(args, ['origin', self.git(self.repo, 'remote', 'get-url', '--push', 'origin').stdout.strip()])
        line = (self.repo / '.git/original-stdin').read_text(encoding='utf-8').split()
        self.assertEqual(line, ['refs/heads/fix/safe',
                               self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(),
                               'refs/heads/fix/safe', '0' * 40])

    def test_main_only_origin_creation_commit_and_push(self):
        self.git(self.remote, 'update-ref', 'refs/heads/main', self.master)
        self.git(self.remote, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        self.git(self.remote, 'update-ref', '-d', 'refs/heads/master')
        self.git(self.repo, 'fetch', '--prune', 'origin')
        self.guard('create', 'feat/main-base')
        self.guard('run', 'switch', 'feat/main-base')
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), self.master)
        self.commit()
        self.guard('run', 'push')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'feat/main-base').stdout,
                         self.git(self.repo, 'rev-parse', 'HEAD').stdout)

    def test_configured_worktree_root(self):
        self.guard('create', 'fix/safe')
        destination = self.root / 'allowed' / 'repo'
        env = dict(os.environ, GIT_GUARD_WORKTREE_ROOT=str(self.root / 'allowed'))
        result = subprocess.run(
            [sys.executable, str(GUARD), '--repo', str(self.repo), 'worktree',
             'fix/safe', str(destination)], env=env, text=True, encoding='utf-8', capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.git(destination, 'branch', '--show-current').stdout.strip(), 'fix/safe')
        self.assertNotEqual(self.git(destination, 'reset', '--hard', 'origin/test', ok=False).returncode, 0)

    def test_worktree_rejects_path_outside_configured_root(self):
        self.guard('create', 'fix/safe')
        allowed = self.root / 'allowed'
        allowed.mkdir()
        try:
            (allowed / 'escape').symlink_to(self.root, target_is_directory=True)
        except OSError:
            if os.name != 'nt':
                raise
            subprocess.run(['cmd', '/c', 'mklink', '/J', str(allowed / 'escape'),
                            str(self.root)], check=True, capture_output=True)
        env = dict(os.environ, GIT_GUARD_WORKTREE_ROOT=str(allowed))
        for destination in (self.root / 'outside', allowed / 'escape' / 'outside'):
            result = subprocess.run(
                [sys.executable, str(GUARD), '--repo', str(self.repo), 'worktree',
                 'fix/safe', str(destination)], env=env, text=True, encoding='utf-8', capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(destination.exists())

    def test_track_existing_environment_branch(self):
        self.git(self.remote, 'update-ref', 'refs/heads/develop', self.master)
        self.guard('track-env', 'develop')
        self.assertEqual(self.git(self.repo, 'branch', '--show-current').stdout.strip(), 'develop')
        self.assertEqual(self.git(self.repo, 'rev-parse', '--abbrev-ref', '@{upstream}').stdout.strip(),
                         'origin/develop')
        self.assertNotEqual(self.guard('track-env', 'develop', ok=False).returncode, 0)

    def test_track_environment_rejects_dirty_or_feature(self):
        self.git(self.remote, 'update-ref', 'refs/heads/develop', self.master)
        self.file('dirty', 'uncommitted')
        self.assertNotEqual(self.guard('track-env', 'develop', ok=False).returncode, 0)
        self.assertNotEqual(self.guard('track-env', 'fix/other', ok=False).returncode, 0)

    def manual_env(self):
        return {key: value for key, value in os.environ.items()
                if key not in (*SESSION_VARS, 'GIT_GUARD_INTENT')}

    def test_unmarked_terminal_branch_and_commit_blocked(self):
        env = self.manual_env()
        self.assertNotEqual(self.git(self.repo, 'branch', 'feat/manual', 'master',
                                    env=env, ok=False).returncode, 0)
        self.git(self.repo, 'switch', 'legacy-safe', env=env)
        self.file('manual', 'manual change')
        self.git(self.repo, 'add', 'manual', env=env)
        self.assertNotEqual(self.git(self.repo, 'commit', '-m', 'manual',
                                    env=env, ok=False).returncode, 0)
        self.assertNotEqual(self.git(self.repo, 'push', 'origin', 'legacy-safe',
                                    env=env, ok=False).returncode, 0)

    def test_unmarked_terminal_reset_blocked(self):
        env = self.manual_env()
        self.git(self.repo, 'switch', 'legacy-safe', env=env)
        self.assertNotEqual(self.git(self.repo, 'reset', '--hard', 'origin/test',
                                    env=env, ok=False).returncode, 0)
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout,
                         self.git(self.repo, 'rev-parse', 'master').stdout)

    def test_wrapper_still_enforces_without_ai_session(self):
        result = subprocess.run(
            [sys.executable, str(GUARD), '--repo', str(self.repo), 'create',
             'feat/wrong', 'origin/test'], env=self.manual_env(), text=True, encoding='utf-8', capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_original_hook_still_runs_after_wrapper_checks(self):
        hook = self.repo / '.git/hooks/pre-commit.before-git-branch-guard'
        hook.write_text('#!/bin/sh\necho original-hook-rejected >&2\nexit 1\n', encoding='utf-8', newline='\n')
        hook.chmod(0o755)
        self.create()
        self.file('manual', 'change')
        self.git(self.repo, 'add', 'manual')
        result = self.guard('run', 'commit', '-m', 'manual', ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('original-hook-rejected', result.stderr)

    def test_create_rejects_test_start_argument(self):
        self.assertNotEqual(self.guard('create', 'fix/bad', 'origin/test', ok=False).returncode, 0)
        self.assertNotEqual(self.git(self.repo, 'show-ref', '--verify', 'refs/heads/fix/bad', ok=False).returncode, 0)

    def test_raw_branch_and_checkout_creation_blocked(self):
        for args in [('branch', 'fix/bad', 'origin/test'),
                     ('switch', '-c', 'fix/bad', 'origin/test')]:
            self.assertNotEqual(self.git(self.repo, *args, ok=False).returncode, 0)

    def test_wrapper_and_raw_reset_blocked(self):
        self.create()
        self.commit()
        before = self.git(self.repo, 'rev-parse', 'HEAD').stdout
        for args in [('reset', '--hard', 'origin/test'), ('reset', '--hard', 'origin/master')]:
            self.assertNotEqual(self.guard('run', *args, ok=False).returncode, 0)
            self.assertNotEqual(self.git(self.repo, *args, ok=False).returncode, 0)
            self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout, before)

    def test_reverse_merge_blocked(self):
        self.create()
        self.assertNotEqual(self.guard('run', 'merge', 'origin/test', ok=False).returncode, 0)
        # This is a fast-forward, so merge-commit heuristics alone would miss it.
        self.assertNotEqual(self.git(self.repo, 'merge', '--ff-only', 'origin/test', ok=False).returncode, 0)
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip(), self.master)

    def test_commit_requires_wrapper_even_no_verify(self):
        self.create()
        self.file('safe', 'change')
        self.git(self.repo, 'add', 'safe')
        self.assertNotEqual(self.git(self.repo, 'commit', '--no-verify', '-m', 'bypass', ok=False).returncode, 0)
        self.guard('run', 'commit', '-m', 'safe')

    def test_cherry_pick_specific_commit_only(self):
        self.create()
        self.assertNotEqual(self.guard('run', 'cherry-pick', 'origin/test', ok=False).returncode, 0)
        sha = self.git(self.repo, 'rev-parse', 'origin/test').stdout.strip()
        self.guard('run', 'cherry-pick', sha)
        self.guard('check')

    def test_push_wrong_target_and_good_same_name(self):
        self.create()
        self.commit()
        r = self.git(self.repo, 'push', 'origin', 'fix/safe:master', ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('跨分支', r.stderr)
        self.assertEqual(self.git(self.remote, 'rev-parse', 'master').stdout.strip(), self.master)
        self.guard('run', 'push')
        self.assertEqual(self.git(self.remote, 'rev-parse', 'fix/safe').stdout,
                         self.git(self.repo, 'rev-parse', 'fix/safe').stdout)

    def test_non_fast_forward_environment_push_blocked(self):
        # Force-push an older test ref; pre-push must reject using live remote SHA.
        self.git(self.repo, 'switch', 'test')
        self.git(self.repo, 'reset', '--hard', self.master)
        r = self.git(self.repo, 'push', '--force', 'origin', 'test', ok=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('不是快进', r.stderr)

    def test_offline_creation_fails_closed(self):
        self.git(self.repo, 'remote', 'set-url', 'origin', str(self.root / 'missing.git'))
        self.assertNotEqual(self.guard('create', 'fix/offline', ok=False).returncode, 0)
        self.assertNotEqual(self.git(self.repo, 'show-ref', '--verify', 'refs/heads/fix/offline', ok=False).returncode, 0)

    def test_shared_worktree_hooks_and_registry(self):
        self.guard('create', 'fix/safe')
        worktree = self.root / 'worktree'
        self.git(self.repo, 'worktree', 'add', str(worktree), 'fix/safe')
        r = self.git(worktree, 'reset', '--hard', 'origin/test', ok=False)
        self.assertNotEqual(r.returncode, 0)

    def test_existing_hook_preserved_and_install_idempotent(self):
        hook = self.repo / '.git/hooks/pre-commit'
        # Simulate an older hook in a fresh location, then install again.
        hook.write_text('#!/bin/sh\necho invoked >> "$(git rev-parse --git-common-dir)/old-hook.log"\n', encoding='utf-8', newline='\n')
        hook.chmod(0o755)
        self.guard('install')
        self.guard('install')
        self.create()
        self.commit()
        self.assertEqual((self.repo / '.git/old-hook.log').read_text().strip(), 'invoked')

    def test_backup_keeps_history_and_recreate_uses_master(self):
        self.create()
        self.commit()
        old = self.git(self.repo, 'rev-parse', 'fix/safe').stdout
        self.guard('backup', 'fix/safe')
        self.assertEqual(self.git(self.repo, 'rev-parse', 'fix/safe_bac').stdout, old)
        self.guard('create', 'fix/safe')
        self.assertEqual(self.git(self.repo, 'rev-parse', 'fix/safe').stdout.strip(), self.master)

    def test_direct_update_ref_creation_blocked(self):
        # Test is an environment branch: normal test development may include merges.
        self.git(self.repo, 'switch', 'test')
        self.file('test2', 'second test change')
        self.git(self.repo, 'add', 'test2')
        self.git(self.repo, 'commit', '-m', 'test2')
        self.git(self.repo, 'switch', 'master')
        # Unknown features cannot be created via direct update-ref either.
        self.assertNotEqual(self.git(self.repo, 'update-ref', 'refs/heads/legacy', 'test', ok=False).returncode, 0)

    def test_existing_branch_adoption_is_explicit(self):
        self.guard('adopt', 'legacy-safe')
        self.assertNotEqual(self.guard('check', 'legacy-safe', ok=False).returncode, 0)
        self.guard('adopt', 'legacy-safe', '--confirm-reviewed')
        self.guard('run', 'switch', 'legacy-safe')
        self.commit()
        self.guard('check')

    def test_adoption_rejects_merged_test_history(self):
        result = self.guard('adopt', 'legacy-merged', '--confirm-reviewed', ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('合并提交', result.stderr)
        self.assertNotEqual(self.guard('check', 'legacy-merged', ok=False).returncode, 0)

    def test_push_stale_master_rejected(self):
        self.create()
        self.commit()
        # Advance live origin/master without changing this clone's cached ref.
        sha = self.git(self.repo, 'commit-tree', 'master^{tree}', '-p', 'master',
                       '-m', 'remote master advanced').stdout.strip()
        self.git(self.remote, 'fetch', str(self.repo), sha)
        self.git(self.remote, 'update-ref', 'refs/heads/master', sha)
        result = self.git(self.repo, 'push', 'origin', 'fix/safe', ok=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('已过期', result.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
