#!/usr/bin/env python3
"""Local Git branch guard. Uses only Python standard library and Git."""
import argparse
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time

WINDOWS = os.name == 'nt'
if WINDOWS:
    import msvcrt
else:
    import fcntl

SCRIPT = Path(__file__).resolve()
ROOT = Path(os.environ.get('GIT_GUARD_RULES_ROOT', str(SCRIPT.parent))).expanduser().resolve()
WORKTREE_ROOT = Path(os.environ.get(
    'GIT_GUARD_WORKTREE_ROOT', str(Path.home() / '.local/share/git-branch-guard/worktrees')
)).expanduser().resolve()
MARKER = '# git-branch-guard-v1'
ZERO = '0' * 40
AI_SESSION_VARS = ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CLAUDECODE', 'CURSOR_TRACE_ID')
IDEA_EXECUTABLE = '/Applications/IntelliJ IDEA.app/Contents/MacOS/idea'
WEBSTORM_EXECUTABLE = '/Applications/WebStorm.app/Contents/MacOS/webstorm'
OPENIDEA_EXECUTABLE = '/Applications/OpenIDEA.app/Contents/MacOS/openidea'
TRUSTED_IDES = (IDEA_EXECUTABLE, WEBSTORM_EXECUTABLE, OPENIDEA_EXECUTABLE)


def process_parent(pid):
    # IDE exemptions are macOS-specific; Windows always runs the checks.
    if WINDOWS:
        return None
    result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'ppid=', '-o', 'comm='],
                            text=True, capture_output=True, timeout=2)
    if result.returncode:
        return None
    parts = result.stdout.strip().split(None, 1)
    if len(parts) != 2 or not parts[0].isdigit():
        return None
    return int(parts[0]), parts[1]


@contextmanager
def operation_lock(path):
    """Serialize worktree operations with the platform's native file lock."""
    with path.open('a+b') as lock:
        if WINDOWS:
            # Lock byte 0, including on an empty file. Hooks never take this lock.
            # LK_LOCK gives up after 10 attempts, so retry nonblocking acquisition
            # explicitly: a competing fetch/push can take longer than that.
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.05)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if WINDOWS:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def windows_shell(repo):
    """Find the shell shipped with the Git installation actually in use."""
    locations = [Path(out(repo, '--exec-path'))]
    executable = shutil.which('git')
    if executable:
        locations.append(Path(executable).resolve().parent)
    for location in locations:
        for root in (location, *location.parents):
            for relative in ('bin/sh.exe', 'usr/bin/sh.exe'):
                candidate = root / relative
                if candidate.is_file():
                    return str(candidate)
    raise Rejected('未找到 Git for Windows 自带的 sh.exe，请检查 Git 安装。')


def run_previous_hook(repo, previous, args, data):
    command = [str(previous.resolve()), *args]
    if WINDOWS:
        # Let Git's shell interpret the original shebang, just as Git does.
        command = [windows_shell(repo), '-c', 'exec "$@"', 'git-branch-guard',
                   previous.resolve().as_posix(), *args]
    # Binary input avoids Windows newline translation in the hook protocol.
    return subprocess.run(command, input=data.encode('utf-8'), cwd=repo)


def from_idea_git(pid=None, reader=None):
    # Only a direct chain of Git processes launched by a trusted IDE is trusted.
    # A shell, Python, agent or terminal between Git and the IDE is NOT trusted.
    pid = os.getppid() if pid is None else pid
    reader = process_parent if reader is None else reader
    seen = set()
    saw_git = False
    try:
        for _ in range(8):
            if pid <= 1 or pid in seen:
                return False
            seen.add(pid)
            row = reader(pid)
            if row is None:
                return False
            parent, executable = row
            if executable in TRUSTED_IDES:
                return saw_git
            if Path(executable).name != 'git':
                return False
            saw_git = True
            pid = parent
    except (OSError, subprocess.SubprocessError):
        return False
    return False


def enforce_hooks():
    # Default to checks, including terminals without any agent marker.
    if os.environ.get('GIT_GUARD_INTENT') or any(
            os.environ.get(key) for key in AI_SESSION_VARS):
        return True
    return not from_idea_git()


class Rejected(Exception):
    pass


def git(repo, *args, check=True, env=None, capture=True):
    result = subprocess.run(['git', '-C', str(repo), *args], text=True,
                            encoding='utf-8', errors='replace',
                            capture_output=capture, env=env)
    if check and result.returncode:
        raise Rejected((result.stderr or result.stdout or 'Git 操作失败').strip())
    return result


def out(repo, *args):
    return git(repo, *args).stdout.strip()


def feature(branch):
    # Unknown branch names are treated as feature branches, never as exemptions.
    return not (branch in {'master', 'main', 'test', 'test_branch', 'develop', 'dev'}
                or branch.startswith('rel/'))


def common(repo):
    return Path(out(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir'))


def state_dir(repo):
    return common(repo) / 'git-branch-guard'


def load_state(repo):
    file = state_dir(repo) / 'branches.json'
    return json.loads(file.read_text(encoding='utf-8')) if file.exists() else {}


def save_state(repo, state):
    directory = state_dir(repo)
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / ('state-' + secrets.token_hex(8))
    temp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    os.replace(temp, directory / 'branches.json')


def ancestor(repo, old, new):
    result = git(repo, 'merge-base', '--is-ancestor', old, new, check=False)
    if result.returncode not in (0, 1):
        raise Rejected(result.stderr.strip())
    return result.returncode == 0


def current(repo):
    branch = out(repo, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    if not branch:
        raise Rejected('不允许在 detached HEAD 下进行写操作。')
    return branch


def read_rules(repo):
    # Read every time, including nested worktree operations.
    paths = [ROOT / 'AGENTS.md', Path(out(repo, 'rev-parse', '--show-toplevel')) / 'AGENTS.md']
    for path in paths:
        if path.exists():
            path.read_text(encoding='utf-8')


def base_branch(repo):
    """探测本地 origin 跟踪引用：优先 master，无则回退 main。"""
    for name in ('master', 'main'):
        result = git(repo, 'rev-parse', '--verify', '--quiet',
                     f'refs/remotes/origin/{name}', check=False)
        if result.returncode == 0:
            return name
    raise Rejected('仓库既无 origin/master 也无 origin/main，无法确定基线分支。')


def fresh_base(repo):
    """获取最新基线引用。返回 (基线分支名, 基线SHA)。master 不存在时自动回退 main。"""
    branch = base_branch(repo)
    fetch = git(repo, 'fetch', '--no-tags', '--no-recurse-submodules', 'origin',
                f'+refs/heads/{branch}:refs/remotes/origin/{branch}', check=False)
    if fetch.returncode != 0:
        # 本地缓存可能缺失对应远端分支，按 ls-remote 实时确认
        live = out(repo, 'ls-remote', '--heads', 'origin', f'refs/heads/{branch}').split()
        if not live:
            raise Rejected(f'远端不存在基线分支 {branch}，无法创建特征分支。')
        git(repo, 'fetch', '--no-tags', '--no-recurse-submodules', 'origin',
            f'+refs/heads/{branch}:refs/remotes/origin/{branch}', capture=False)
    return branch, out(repo, 'rev-parse', f'refs/remotes/origin/{branch}')


def audit(repo, branch, tip=None, state=None):
    state = load_state(repo) if state is None else state
    entry = state.get(branch)
    if not entry:
        raise Rejected(f'{branch} 未登记基线；先执行 adopt，人工确认检查结果后再登记。')
    base = entry['base']
    tip = tip or out(repo, 'rev-parse', 'refs/heads/' + branch)
    if not ancestor(repo, base, tip):
        raise Rejected(f'{branch} 已丢失登记的基线 {base[:10]}。')
    # Allow historical merges already present on the base branch, but reject new merges.
    merges = out(repo, 'rev-list', '--merges', f'{base}..{tip}')
    if merges:
        raise Rejected(f'{branch} 含基线之后的合并提交，禁止自动操作：{merges.splitlines()[0][:10]}。')
    return base


def make_intent(repo, op, refs):
    directory = state_dir(repo) / 'intents'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / secrets.token_hex(24)
    path.write_text(json.dumps({'op': op, 'refs': refs}), encoding='utf-8')
    path.chmod(0o600)
    env = os.environ.copy()
    env['GIT_GUARD_INTENT'] = str(path)
    return path, env


def intent(repo):
    value = os.environ.get('GIT_GUARD_INTENT', '')
    if not value:
        return {}
    path = Path(value).resolve()
    if path.parent != (state_dir(repo) / 'intents').resolve() or not path.is_file():
        raise Rejected('无效的操作凭据。')
    return json.loads(path.read_text(encoding='utf-8'))


def guarded(repo, op, refs, args):
    read_rules(repo)
    path, env = make_intent(repo, op, refs)
    try:
        git(repo, *args, env=env, capture=False)
    finally:
        path.unlink(missing_ok=True)


def hook_refs(repo, phase, data):
    if phase != 'prepared':
        return
    state = load_state(repo)
    permit = intent(repo)
    for line in data.splitlines():
        old, new, ref = line.split()
        if not ref.startswith('refs/heads/'):
            continue
        branch = ref[len('refs/heads/'):]
        if not feature(branch):
            continue
        if old == new:
            # Worktree checkout may open a no-op transaction for an existing ref.
            continue
        if ref not in permit.get('refs', []):
            raise Rejected(f'禁止直接修改特征分支 {branch}；必须通过 guard.py 操作。')
        op = permit.get('op')
        if op == 'rename':
            continue
        if new == ZERO:
            raise Rejected('不支持通过此入口删除特征分支。')
        audit(repo, branch, new, state)
        if old == ZERO:
            if op != 'create' or new != state[branch]['base']:
                raise Rejected('新分支必须准确起于本次获取的基线分支（origin/master 或回退 origin/main）。')
        elif op not in {'commit', 'cherry-pick'} or not ancestor(repo, old, new):
            raise Rejected('特征分支只允许受检提交或精确 cherry-pick；禁止 reset/rebase/反向合并。')


def hook_push(repo, remote_name, remote_url, data):
    state = load_state(repo)
    expected = out(repo, 'remote', 'get-url', '--push', 'origin')
    if remote_name != 'origin' or remote_url != expected:
        raise Rejected('只允许推送到已配置的 origin。')
    for line in data.splitlines():
        local_ref, local_sha, remote_ref, remote_sha = line.split()
        if not remote_ref.startswith('refs/heads/') or local_sha == ZERO:
            raise Rejected('此守卫只支持分支推送，禁止自动删除远端分支或推送标签。')
        if not local_ref.startswith('refs/heads/'):
            raise Rejected('禁止用裸提交或表达式推送分支。')
        source = local_ref[len('refs/heads/'):]
        target = remote_ref[len('refs/heads/'):]
        if source != target:
            raise Rejected(f'禁止隐式跨分支推送：{source} -> {target}；请在目标分支完成集成。')
        # remote_sha comes from the actual push negotiation, not stale origin refs.
        if remote_sha != ZERO and not ancestor(repo, remote_sha, local_sha):
            raise Rejected('推送不是快进：可能存在远端改写或本地分叉，禁止强推。')
        if feature(source):
            audit(repo, source, local_sha, state)
            base = base_branch(repo)
            result = out(repo, 'ls-remote', '--heads', remote_url, f'refs/heads/{base}')
            if len(result.splitlines()) != 1:
                raise Rejected(f'无法确认远端基线分支 {base}，停止推送。')
            live_base = result.split()[0]
            cached_base = out(repo, 'rev-parse', f'refs/remotes/origin/{base}')
            if live_base != cached_base:
                raise Rejected(f'origin/{base} 已过期，请先 fetch 后重新检查。')
        print(f'[branch-guard] 推送检查通过：{source}', file=sys.stderr)


def hook_main(repo, args):
    name = args[0]
    data = sys.stdin.read() if name in {'pre-push', 'reference-transaction'} else ''
    enforce = enforce_hooks()
    if enforce and name == 'reference-transaction':
        hook_refs(repo, args[1], data)
    elif enforce and name == 'pre-push':
        hook_push(repo, args[1], args[2], data)
    elif enforce and name == 'pre-commit':
        branch = current(repo)
        if feature(branch):
            audit(repo, branch)
            if intent(repo).get('op') not in {'commit', 'cherry-pick'}:
                raise Rejected('特征分支提交必须通过 guard.py run。')
    # Preserve and execute the original hook after our checks.
    own_hook = Path(out(repo, 'rev-parse', '--git-path', 'hooks')) / name
    previous = own_hook.with_name(name + '.before-git-branch-guard')
    if previous.exists() and os.access(previous, os.X_OK):
        result = run_previous_hook(repo, previous, args[1:], data)
        if result.returncode:
            raise Rejected(f'原有 {name} hook 拒绝了操作。')


def install(repo):
    custom = git(repo, 'config', '--get', 'core.hooksPath', check=False).stdout.strip()
    if custom:
        raise Rejected(f'已有自定义 hooksPath={custom}，须人工合并，未覆盖。')
    hooks = common(repo) / 'hooks'
    hooks.mkdir(parents=True, exist_ok=True)
    for name in ['reference-transaction', 'pre-push', 'pre-commit']:
        path = hooks / name
        backup = hooks / (name + '.before-git-branch-guard')
        if path.exists() and MARKER not in path.read_text(encoding='utf-8', errors='replace'):
            if backup.exists():
                raise Rejected(f'已有 hook 备份 {backup}，停止覆盖。')
            shutil.copy2(path, backup)
        # Git for Windows provides /bin/sh. Pin the installing interpreter so
        # python3 need not be on PATH; forward arguments and stdin unchanged.
        interpreter = shlex.quote(Path(sys.executable).resolve().as_posix())
        script = shlex.quote(SCRIPT.as_posix())
        path.write_text('#!/bin/sh\n' + MARKER + '\n'
                        f'exec {interpreter} -X utf8 {script} hook {shlex.quote(name)} "$@"\n',
                        encoding='utf-8', newline='\n')
        path.chmod(0o755)
    print(f'已安装：{repo}（共享 worktree hooks）')


def operate(repo, args):
    command = args[0]
    state = load_state(repo)
    if command == 'install':
        install(repo)
    elif command == 'check':
        branch = args[1] if len(args) > 1 else current(repo)
        if feature(branch):
            base = audit(repo, branch)
            print('基线', base)
            print(out(repo, 'log', '--oneline', f'{base}..refs/heads/{branch}'))
            print(out(repo, 'diff', '--stat', f'{base}...refs/heads/{branch}'))
        else:
            print('环境分支：需在推送时核对实际远端快进关系。')
    elif command == 'create':
        if len(args) != 2 or not feature(args[1]):
            raise Rejected('用法：create <特征分支名>；起点固定为最新基线分支（origin/master，无则回退 origin/main），不能指定 test/develop。')
        branch = args[1]
        git(repo, 'check-ref-format', '--branch', branch)
        if git(repo, 'show-ref', '--verify', '--quiet', 'refs/heads/' + branch, check=False).returncode == 0:
            raise Rejected('分支已存在，禁止覆盖。')
        base_name, base = fresh_base(repo)
        state[branch] = {'base': base, 'source': f'fresh-origin-{base_name}'}
        save_state(repo, state)
        try:
            guarded(repo, 'create', ['refs/heads/' + branch], ['branch', '--no-track', branch, f'origin/{base_name}'])
        except BaseException:
            state.pop(branch, None)
            save_state(repo, state)
            raise
        audit(repo, branch)
        print(f'已创建 {branch}，基线 origin/{base_name} {base}')
    elif command == 'track-env':
        if len(args) != 2 or args[1] not in {'develop', 'dev', 'test', 'test_branch'}:
            raise Rejected('用法：track-env <已有远端环境分支>。')
        branch = args[1]
        if out(repo, 'status', '--porcelain'):
            raise Rejected('工作区必须干净才能切换到环境分支。')
        if git(repo, 'show-ref', '--verify', '--quiet', 'refs/heads/' + branch, check=False).returncode == 0:
            raise Rejected('本地分支已存在，请先核对后使用 run switch。')
        git(repo, 'fetch', '--no-tags', 'origin',
            f'refs/heads/{branch}:refs/remotes/origin/{branch}', capture=False)
        guarded(repo, 'switch', [], ['switch', '--track', '-c', branch, f'origin/{branch}'])
    elif command == 'adopt':
        if len(args) not in (2, 3) or (len(args) == 3 and args[2] != '--confirm-reviewed'):
            raise Rejected('用法：adopt <已有分支> [--confirm-reviewed]')
        branch = args[1]
        if not feature(branch) or branch in state:
            raise Rejected('只能登记尚未登记的特征分支。')
        base_name, _ = fresh_base(repo)
        base = out(repo, 'merge-base', f'origin/{base_name}', 'refs/heads/' + branch)
        candidate = dict(state)
        candidate[branch] = {'base': base, 'source': 'reviewed-existing'}
        audit(repo, branch, state=candidate)
        print(out(repo, 'log', '--oneline', f'{base}..refs/heads/{branch}'))
        print(out(repo, 'diff', '--stat', f'{base}...refs/heads/{branch}'))
        print(f'候选基线 origin/{base_name}：', base)
        if len(args) == 3:
            save_state(repo, candidate)
            print('已登记。此确认表示已人工核对全部提交及文件，不是自动证明历史创建来源。')
        else:
            print('仅展示，未登记。人工审查后添加 --confirm-reviewed。')
    elif command == 'backup':
        if len(args) != 2 or not feature(args[1]):
            raise Rejected('用法：backup <特征分支>；只允许改名为原名加 _bac，不改写提交。')
        branch = args[1]
        target = branch + '_bac'
        if git(repo, 'show-ref', '--verify', '--quiet', 'refs/heads/' + target, check=False).returncode == 0:
            raise Rejected('备份已存在，禁止覆盖。')
        guarded(repo, 'rename', ['refs/heads/' + branch, 'refs/heads/' + target],
                ['branch', '-m', branch, target])
        if branch in state:
            state[target] = state.pop(branch)
            save_state(repo, state)
    elif command == 'worktree':
        if len(args) != 3:
            raise Rejected('用法：worktree <已登记特征分支> <绝对路径>；新分支先执行 create。')
        branch, destination = args[1:]
        path = Path(destination)
        allowed = WORKTREE_ROOT
        if not path.is_absolute() or not path.resolve().is_relative_to(allowed):
            raise Rejected(f'worktree 必须放在 {allowed}/<名称>/<仓库>。')
        if not feature(branch):
            raise Rejected('此入口只创建已有特征分支的 worktree。')
        audit(repo, branch)
        guarded(repo, 'worktree', ['refs/heads/' + branch], ['worktree', 'add', str(path), branch])
    elif command == 'run':
        run(repo, args[1:])
    else:
        raise Rejected('支持：install / create / track-env / adopt / check / backup / worktree / run；详见 README.md。')


def run(repo, args):
    if not args or args[0] not in {'switch', 'commit', 'cherry-pick', 'reset', 'merge', 'pull', 'push'}:
        raise Rejected('只支持受检 switch/commit/cherry-pick/reset/merge/pull/push；其他写操作需扩展审查。')
    if any(a in {'--no-verify', '-n', '--force', '-f', '--force-with-lease', '--mirror', '--all', '--tags'}
           or a.startswith(('--force=', '--force-with-lease=')) for a in args):
        raise Rejected('禁止跳过 hook、强制操作或批量推送。')
    branch = current(repo)
    op = args[0]
    if op == 'switch':
        if len(args) != 2 or args[1].startswith('-'):
            raise Rejected('switch 仅允许切换已有本地分支；创建请使用 create。')
        target = args[1]
        git(repo, 'show-ref', '--verify', 'refs/heads/' + target)
        if feature(target):
            audit(repo, target)
        guarded(repo, op, [], args)
        return
    if op == 'push':
        # No arbitrary refspec: prevents accidentally pushing the wrong branch.
        if len(args) != 1:
            raise Rejected('run push 不接受参数，固定推送当前分支到 origin 同名分支。')
        if feature(branch):
            fresh_base(repo)
            audit(repo, branch)
        guarded(repo, op, [], ['push', '--set-upstream', 'origin', f'refs/heads/{branch}:refs/heads/{branch}'])
        return
    if feature(branch):
        audit(repo, branch)
        if op not in {'commit', 'cherry-pick'}:
            raise Rejected('禁止在特征分支 reset、merge 或 pull；不能重置到 test/develop。')
        if op == 'commit' and '--amend' in args:
            raise Rejected('禁止直接改写已有提交；请新增修复提交。')
        if op == 'cherry-pick':
            recovering = args[1:] in [['--continue'], ['--abort']]
            if recovering and not Path(out(repo, 'rev-parse', '--git-path', 'CHERRY_PICK_HEAD')).exists():
                # rev-parse may return a relative path, resolve against the repo.
                path = Path(out(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'CHERRY_PICK_HEAD'))
                if not path.exists():
                    raise Rejected('没有待处理的 cherry-pick。')
            if not recovering and (len(args) < 2 or any(a.startswith('-') or '..' in a for a in args[1:])):
                raise Rejected('cherry-pick 仅接受逐个明确的非合并提交号。')
            for rev in ([] if recovering else args[1:]):
                if not re.fullmatch(r'[0-9a-fA-F]{7,40}', rev):
                    raise Rejected('cherry-pick 只接受明确提交号，禁止分支名。')
                if len(out(repo, 'rev-list', '--parents', '-1', rev).split()) != 2:
                    raise Rejected('禁止 cherry-pick 合并提交或根提交。')
        guarded(repo, op, ['refs/heads/' + branch], args)
        audit(repo, branch)
    else:
        if op == 'reset':
            raise Rejected('环境分支 reset 需要专门修复流程，不通过通用入口执行。')
        if op == 'pull' and args != ['pull', '--ff-only']:
            raise Rejected('仅允许 pull --ff-only，分叉时停止。')
        guarded(repo, op, [], args)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == 'hook':
        hook_main(Path.cwd(), sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('args', nargs=argparse.REMAINDER)
    parsed = parser.parse_args()
    repo = Path(parsed.repo).resolve()
    read_rules(repo)
    if not parsed.args:
        raise Rejected('缺少子命令。')
    directory = state_dir(repo)
    directory.mkdir(parents=True, exist_ok=True)
    # Serialize wrapper operations across all worktrees. Hooks only read state.
    with operation_lock(directory / 'operation.lock'):
        operate(repo, parsed.args)


if __name__ == '__main__':
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace')
    try:
        main()
    except (Rejected, OSError, ValueError) as exc:
        print(f'[branch-guard] 拒绝：{exc}', file=sys.stderr)
        sys.exit(1)
