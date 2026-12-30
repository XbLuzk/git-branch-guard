# Git Branch Guard

给终端和 AI 编程助手使用的本地 Git 分支守卫。单文件 Python 脚本，通过 Git hooks 和受检命令入口，减少分支基线混乱、反向合并、改写历史和推错分支等误操作。

A dependency-free local Git guard for terminal and AI-assisted workflows. Enforces registered feature-branch baselines and same-name, fast-forward pushes.

## 能做什么

- 创建功能或修复分支时，先获取最新 `origin/master`；本地没有该跟踪引用时，选择 `origin/main` 并获取更新。
- 记录每条特征分支的基线，提交前检查祖先关系，以及基线之后是否出现合并提交。
- 特征分支只接受普通提交和明确提交号的 cherry-pick，拒绝通过入口执行 reset、merge、pull 或 amend。
- 推送固定为当前分支到 `origin` 同名分支，检查实际远端提交是否为本地提交的祖先，拒绝非快进推送。
- 已有特征分支先展示差异，经过人工核对后登记。多个 worktree 共用 hooks、基线记录和操作锁。
- 保留已有 hooks，守卫检查通过后继续调用原 hook。

适合采用“功能分支从主分支创建，再向测试或开发分支集成”的工作方式。分支策略固定在脚本中；采用功能分支频繁 rebase 或 merge 主分支的项目，需要先调整策略。

## 环境要求

- Python **3.10+**，仅使用标准库，无须 `pip install`。
- Git **2.36+**。使用 `reference-transaction` hook、`--path-format=absolute` 和 `worktree`。
- macOS、Linux 或 **Windows 原生 Python + Git for Windows**。Windows 可在 PowerShell、CMD 或 Git Bash 中调用，无须 WSL。
- 目标仓库已有至少一个提交，已配置 `origin`，且存在本地 `origin/master` 或 `origin/main` 跟踪引用。

## 快速开始

把守卫克隆到一个长期保留的位置。安装后 hooks 会记录 `guard.py` 的绝对路径。

```sh
git clone https://github.com/XbLuzk/git-branch-guard.git "$HOME/tools/git-branch-guard"

# 改为你要保护的、已经克隆好的项目路径。
REPO="$HOME/projects/my-project"
GUARD="$HOME/tools/git-branch-guard/guard.py"

# 只读检查目标项目，确认仓库、分支、工作区和远端。
git -C "$REPO" status --short --branch
git -C "$REPO" remote -v

# 为该项目安装 hooks。每个独立仓库安装一次，已有 worktree 自动共用。
python3 "$GUARD" --repo "$REPO" install

# 创建并切换到功能分支。create 本身只建分支，不切换。
python3 "$GUARD" --repo "$REPO" create feat/example
python3 "$GUARD" --repo "$REPO" run switch feat/example

# 编辑项目文件后，检查差异并逐文件暂存。
git -C "$REPO" diff
git -C "$REPO" add -- path/to/changed-file

python3 "$GUARD" --repo "$REPO" check
python3 "$GUARD" --repo "$REPO" run commit -m "feat: describe your change"
python3 "$GUARD" --repo "$REPO" run push
```

`run push` 会设置 `origin` 同名 upstream，不接受额外参数。创建前必须成功获取基线，网络失败会停止。只有 `main` 的仓库也适用；如果远端已删除 `master`，本地仍缓存 `origin/master`，先执行 `git fetch --prune origin` 清理，再创建。

安装不改变分支、提交或 upstream，会写入共享 Git 目录中的 hooks 和状态目录。安装后，终端直接执行特征分支创建、提交或引用改写将被检查，日常操作请使用脚本入口。

### Windows 快速开始（PowerShell）

先安装 [Python 3.10+](https://www.python.org/downloads/windows/) 和 [Git for Windows](https://gitforwindows.org/)，确认 `py -3 --version` 与 `git --version` 可用。若未安装 Python Launcher，将下面的 `py -3` 换成可用的 `python` 或 Python 完整路径。

```powershell
git clone https://github.com/XbLuzk/git-branch-guard.git "$HOME\tools\git-branch-guard"
$Guard = "$HOME\tools\git-branch-guard\guard.py"
$Repo = "C:\projects\my-project"  # 换成已克隆的目标项目

git -C "$Repo" status --short --branch
git -C "$Repo" remote -v
py -3 "$Guard" --repo "$Repo" install
py -3 "$Guard" --repo "$Repo" create feat/example
py -3 "$Guard" --repo "$Repo" run switch feat/example

# 编辑代码并阅读 diff，然后逐文件暂存。
git -C "$Repo" diff
git -C "$Repo" add -- path/to/changed-file
py -3 "$Guard" --repo "$Repo" check
py -3 "$Guard" --repo "$Repo" run commit -m "feat: describe your change"
py -3 "$Guard" --repo "$Repo" run push

# 可选：指定 worktree 根目录。
$env:GIT_GUARD_WORKTREE_ROOT = "$HOME\worktrees"
py -3 "$Guard" --repo "$Repo" create fix/example
py -3 "$Guard" --repo "$Repo" worktree fix/example "$HOME\worktrees\fix-example\my-project"
```

在 CMD 中可直接执行 `py -3 "C:\tools\git-branch-guard\guard.py" --repo "C:\projects\my-project" install` 等命令；在 Git Bash 中使用前面的 shell 示例，选择本机可用的 Python 命令即可。路径包含空格或中文时保持引号。

Windows 使用标准库 `msvcrt` 文件锁，macOS / Linux 使用 `fcntl`。安装生成 LF 换行的 shell hook，固定调用安装时的 Python 可执行文件，并开启 UTF-8；无需为 hooks 单独配置 `python3` 命令。Git for Windows 自带的 shell 负责启动 hooks 和转交原有 hooks。

从旧版本升级后，对每个受保护的仓库重新执行一次 `install`，以更新 hook 启动方式。原有基线登记、hook 备份保持可用。更换 Python 安装位置后也需重新安装 hooks。

## 常用命令

以下命令均接在 `python3 "$GUARD" --repo "$REPO"` 后面：

| 命令 | 用途 |
| --- | --- |
| `install` | 安装三个 hooks，可重复执行 |
| `create feat/name` | 从本次获取的基线创建特征分支，不切换、不设置 upstream |
| `run switch feat/name` | 切换到已有本地分支；特征分支必须已登记 |
| `check [feat/name]` | 检查登记基线，显示新增提交和文件统计；默认当前分支 |
| `run commit -m "message"` | 提交已暂存的内容 |
| `run cherry-pick abc1234` | 迁移一个明确的非合并、非根提交；可依次传多个提交号 |
| `run cherry-pick --continue` | 解决冲突并暂存后继续 |
| `run cherry-pick --abort` | 中止正在进行的 cherry-pick |
| `run push` | 推送到 origin 同名分支，检查快进关系 |
| `track-env develop` | 获取已有远端环境分支并创建本地跟踪分支；要求工作区干净、本地无同名分支 |
| `adopt feat/existing` | 只展示已有特征分支的候选基线和变更，不登记 |
| `adopt feat/existing --confirm-reviewed` | 人工核对后登记该已有分支 |
| `backup feat/name` | 将本地分支改名为 `feat/name_bac`，保留历史；不会复制分支或改名远端 |
| `worktree feat/name /absolute/path` | 为已登记的特征分支创建 worktree，目标须在允许目录内 |

`master`、`main`、`test`、`test_branch`、`develop`、`dev` 和 `rel/*` 作为环境分支，其余名称一律作为特征分支。环境分支允许经入口 commit、merge、cherry-pick，以及 `run pull --ff-only`；通用入口拒绝环境分支 reset。所有受检推送仍要求 origin、同名和快进。脚本不提供 rebase、删除分支、推送标签或任意 refspec。

### 接管已有分支

```sh
python3 "$GUARD" --repo "$REPO" adopt fix/existing

# 审查上一步列出的提交，再阅读实际代码差异。
git -C "$REPO" diff origin/master...fix/existing
# main 仓库将上面的 origin/master 换成 origin/main。

# 确认提交和文件都属于这个需求后登记。
python3 "$GUARD" --repo "$REPO" adopt fix/existing --confirm-reviewed
python3 "$GUARD" --repo "$REPO" run switch fix/existing
```

接管以最新主分支与已有分支的共同祖先为候选基线，拒绝候选基线之后的合并提交。登记记录人工审查结果；业务改动是否属于同一需求仍需阅读 diff。

### 使用 worktree

默认允许目录为 `~/.local/share/git-branch-guard/worktrees`。可以用环境变量指定其他目录：

```sh
export GIT_GUARD_WORKTREE_ROOT="$HOME/worktrees"
python3 "$GUARD" --repo "$REPO" create fix/example
python3 "$GUARD" --repo "$REPO" worktree fix/example "$HOME/worktrees/fix-example/my-project"

# 后续 --repo 指向 worktree 即可。
python3 "$GUARD" --repo "$HOME/worktrees/fix-example/my-project" check
```

目标必须是允许目录内的绝对路径；路径中的符号链接也会解析后检查。新建分支用 `create`，`worktree` 只负责检出已登记分支。

## 和 AI 助手一起使用

可以在目标项目的 `AGENTS.md` 或 `CLAUDE.md` 中加入以下约定，并将路径换成实际位置：

```text
所有分支写操作使用：
python3 /absolute/path/git-branch-guard/guard.py --repo <仓库或 worktree> <操作>

新分支用 create，已有分支先 check；提交、切换、精确 cherry-pick 和推送用 run。
已有未登记特征分支先 adopt 展示差异，经人工审查后再确认登记。
提交前阅读实际 diff，逐文件暂存。需要用户批准的操作，先取得批准。
检查失败时查明原因；不得禁用 hooks、修改操作凭据或伪造进程来源绕过。
```

入口会读取目标仓库根目录的 `AGENTS.md`。还会读取守卫目录中的 `AGENTS.md`，或 `GIT_GUARD_RULES_ROOT` 指向目录中的文件。**读取文件只检查文件可读性，脚本不会解释或执行其中的自然语言规则**；这些规则需由 AI 或操作者遵守。

### IDE 操作规则

默认检查所有终端操作，包括 IDE 内置终端。macOS 下，以下安装路径的 IDE 内置 Git 直接调用可免检：

- `/Applications/IntelliJ IDEA.app/Contents/MacOS/idea`
- `/Applications/WebStorm.app/Contents/MacOS/webstorm`
- `/Applications/OpenIDEA.app/Contents/MacOS/openidea`

脚本沿父进程链检查：Git 到上述 IDE 之间只能有 Git 进程；出现 shell、Python、Node、终端，或查询失败，均继续执行检查。Windows、Linux 和其他安装路径默认受检，Windows IDE 操作同样使用守卫入口。

检测到 `CODEX_THREAD_ID`、`CODEX_SESSION_ID`、`CLAUDECODE`、`CURSOR_TRACE_ID` 任一非空变量，或 `GIT_GUARD_INTENT` 操作凭据时，即使由 IDE 发起，也执行检查。原有 hooks 始终继续执行。IDE 识别依据是程序来源，插件直接调用 Git 也可能免检；它不用于认证人的身份。

## 工作原理与文件位置

| 组件 | 检查内容 |
| --- | --- |
| `reference-transaction` | 特征分支引用更新前检查入口凭据、登记基线、祖先关系和新增合并提交；直接 `commit --no-verify` 仍受此检查 |
| `pre-commit` | 特征分支提交前检查登记和操作类型 |
| `pre-push` | 检查实际推送目标、同名分支与快进关系；拒绝标签和远端删除；特征分支还核对实时远端基线与本地缓存 |
| 命令入口 | 对所有 worktree 串行执行，预检查操作类型，创建并清理临时操作凭据 |

共享 Git 目录可通过以下命令找到，普通仓库通常为 `.git`：

```sh
git -C "$REPO" rev-parse --path-format=absolute --git-common-dir
```

其中 `hooks/` 保存 hooks 和 `*.before-git-branch-guard` 原 hook 备份；`git-branch-guard/branches.json` 保存基线登记；`git-branch-guard/intents/` 保存临时操作凭据；`git-branch-guard/operation.lock` 用于串行执行。已有 `core.hooksPath` 时安装会停止，需要先人工整合。

更新守卫目录中的脚本后，已安装 hooks 使用新版本。此次新增 Windows 支持改变了 hook 启动方式，从 v1.0.0 升级请重新执行 `install`。移动守卫或更换 Python 安装后，也须从新路径对每个目标仓库重新安装。

## 常见问题与恢复

| 提示或现象 | 处理 |
| --- | --- |
| 分支未登记基线 | 先 `adopt` 查看、审查，再以 `--confirm-reviewed` 登记 |
| origin 基线已过期 | `git fetch --prune origin` 后重新 `check`；`run push` 会先刷新基线 |
| 获取失败 | 检查网络、origin 和凭证；恢复后重试，不使用缓存冒充最新基线 |
| 含基线之后的合并提交 | 阅读完整历史，保留原分支，再从最新基线新建分支并精确迁移所需提交 |
| 已有自定义 hooksPath | 先确认现有 hook 管理方案，再人工整合，脚本不会覆盖该配置 |
| hook 找不到 guard.py | 恢复原脚本路径，或在新位置对目标仓库重新安装 |
| Windows 提示找不到 Python 或无法启动 hook | 确认所用 Python 可执行，再使用该 Python 重新执行 `install` |
| Windows 提示找不到 sh.exe | 确认正在使用完整的 Git for Windows 安装；脚本会从 Git 安装位置寻找自带的 shell |

本地 hooks 用于减少误操作；拥有本机写权限的人可以修改脚本或 hooks。团队协作仍应配置 GitHub 分支保护与评审。

引用 hook 拒绝发生在分支指针更新前。Git 可能已先修改工作区或暂存区，例如直接执行被拒绝的 `reset --hard` 后，文件也可能已变化。失败后先检查 `git status`、`git diff` 和 `git diff --cached`，再决定恢复方式。日常使用脚本预检查入口，避免先执行危险命令。

### 卸载

在每个目标仓库的共享 `hooks/` 中逐个检查 `reference-transaction`、`pre-commit`、`pre-push`：

1. 确认当前文件含 `# git-branch-guard-v1` 标记，避免覆盖后来安装的其他工具。
2. 若有同名的 `.before-git-branch-guard` 备份，用备份恢复该 hook；没有备份则移除本守卫生成的 hook。
3. 保留 `git-branch-guard/` 状态目录供核对；所有项目的 hooks 恢复后，再移除工具目录。

## 测试

```sh
python3 test_guard.py
```

测试使用临时仓库和本地 bare 远端，结束后清理，不操作现有项目。覆盖分支创建、master/main 基线、离线拒绝、提交与引用拦截、反向合并、同名推送、非快进拒绝、旧 hook 保留与参数/标准输入传递、已有分支接管、worktree 共用与目录限制，以及模拟 IDE 父进程链。新增跨进程文件锁排队、异常释放、中文及带空格/引号路径测试。

仓库包含 GitHub Actions 配置，矩阵包含 Ubuntu、macOS、Windows，以及 Python 3.10 和 3.14。IDE 真实界面的调用链需在对应安装环境中验证。

## License

[MIT](LICENSE)
