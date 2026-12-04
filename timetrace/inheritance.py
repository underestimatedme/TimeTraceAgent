"""Verified Git version inheritance for task jobs.

Valley may name on a task job the exact version the work has to build on:
`required_base_commit`, a full commit id. Only when it is set, the runner

1. starts the run there. A fresh task worktree is created at that commit; an
   existing one (a rework turn, a resumed run) is fast-forwarded to it with
   `git merge --ff-only`, from the exact HEAD that was checked and only when
   the worktree is clean. A worktree whose work already sits on top of it
   (first-parent) is never moved back, and legitimate partial work of a
   resumed checkpoint stays where it is. Anything else fails before the AI
   starts, with nothing moved.
2. records the HEAD the run actually started from (`input_head`).
3. before it reports success, reads the commit objects itself and requires
   the delivered commit (`output_commit`) to be a strict first-parent
   descendant of the required one: one or many commits on top of it, never
   the version itself, never work from another base that merged it in.
4. only then puts `verified_base_commit` on the completion.

Every git command here runs with replace refs, grafts, the commit-graph and
lazy fetching switched off, and the proof walk hashes every commit it reads
again. Nothing the model can write -- a `refs/replace` entry, a commit-graph
or a rewritten loose object in the shared object store, its result.json --
can make work on the wrong base pass.
"""
import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from timetrace import worktree

FIELD = "required_base_commit"
PROOF_FIELD = "verified_base_commit"
FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# First-parent steps from a delivery (or a starting HEAD) down to the base,
# and commits visited to confirm that a fast-forward only moves forward.
MAX_STEPS = 20000
SHOWN = 12  # characters of a commit id in a message
DIRTY_SHOWN = 5  # paths named in a message

# Variables that would point git at another repository, object store or index.
_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
              "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
              "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE")
HARDENED = ("--no-replace-objects",) + worktree.SAFE_GIT + (
    "-c", "core.commitGraph=false", "-c", "merge.autoStash=false", "-c", "merge.verifySignatures=false")
# Per-worktree state files of an operation that has not finished.
_OPERATIONS = (("MERGE_HEAD", "合并"), ("CHERRY_PICK_HEAD", "拣选"), ("REVERT_HEAD", "撤销提交"),
               ("REBASE_HEAD", "变基"), ("rebase-merge", "变基"), ("rebase-apply", "变基"),
               ("BISECT_LOG", "二分查找"))

NOT_STARTED = "这次没有启动 AI。"
BAD_VALUE = ("任务要求继承的版本编号无效：required_base_commit 必须是完整的提交 SHA（40 或 64 位小写十六进制），"
             "不能是分支名或缩写。请在刻迹里重新选择要继承的版本后重试；" + NOT_STARTED)
FOLDER = ("这个任务要求在指定的 Git 版本之上继续，但它的项目是普通文件夹，不是 Git 仓库，无法核验版本继承。"
          "请把项目改为 Git 仓库，或取消版本继承要求后重试；" + NOT_STARTED)
NOT_MANAGED = ("版本继承只在 Runner 管理的任务副本里进行，不会移动项目主目录或其他目录里的版本；" + NOT_STARTED
               + "请重试；若仍出现，请删除这个任务副本后重新开始任务。")
METADATA = ("任务副本的 Git 元数据与 Runner 创建时不一致（%s），不能在里面移动版本；" + NOT_STARTED
            + "请检查或删除这个任务副本后重新开始任务。")
NOT_ON_BRANCH = ("任务副本没有停在任务分支 %s 上（可能是分离 HEAD、切换了分支或正在变基），无法确定从哪个版本开始；"
                 + NOT_STARTED + "请在任务副本中切回 %s 后重试。")
MISSING_BASE = ("本机仓库里找不到要求继承的版本 %s，无法从它开始；" + NOT_STARTED
                + "请在项目目录执行 git fetch（或先把产生这个版本的分支同步到这台电脑）后重试。")
NOT_COMMIT = "要求继承的版本 %s 在本机仓库里不是一个提交；" + NOT_STARTED + "请在刻迹里重新选择要继承的版本后重试。"
TAMPERED = ("提交对象 %s 的内容与它的编号不符，无法核验版本继承；本机仓库可能已损坏或被改动。"
            "请在项目目录运行 git fsck 检查修复后重试。")
UNREADABLE = "读取提交 %s 失败，无法核验版本继承。请在项目目录运行 git fsck 检查后重试。"
SHALLOW = ("本机仓库缺少提交 %s（可能是浅克隆），无法沿第一父提交链核验版本继承。"
           "请在项目目录执行 git fetch --unshallow 后重试。")
TOO_LONG = ("从 %s 沿第一父提交向下检查了 %d 个提交仍未找到要求继承的版本 %s，无法核验版本继承。"
            "请确认要求继承的版本是否正确后重试。")
REACH_TOO_LONG = ("从要求继承的版本 %s 向下检查了 %d 个提交，仍未确认任务副本的当前版本 %s 在它之前，"
                  "不能安全快进；" + "这次没有启动 AI。请从该版本重新开始这个任务。")
OPERATION = ("任务副本（分支 %s）里有未完成的%s，不能安全地移动版本；" + NOT_STARTED
             + "请在任务副本中完成或中止它（例如 git merge --abort、git rebase --abort）后重试。")
DIRTY_FRESH = ("任务副本（分支 %s）里有未提交的改动：%s。新的运行必须从干净的任务副本开始；"
               "Runner 不会丢弃或覆盖这些改动，" + NOT_STARTED + "请在任务副本中提交或清理它们后重试。")
DIRTY_MOVE = ("任务副本（分支 %s）里有未提交的改动：%s，不能安全地快进到要求继承的版本 %s；"
              "Runner 不会丢弃或覆盖这些改动，" + NOT_STARTED + "请在任务副本中提交或清理它们后重试。")
DIVERGED = ("任务分支 %s 当前在 %s，与要求继承的版本 %s 已经分叉：既不在它之上，也不能快进到它。"
            "Runner 不会回退或重置任务副本，" + NOT_STARTED
            + "请在任务副本中把改动变基到该版本之上（git rebase %s），或从该版本重新开始这个任务。")
MERGED_ONLY = ("任务分支 %s 当前版本 %s 只是通过合并带入了要求继承的版本 %s，并不是在它之上继续开发"
               "（它不在第一父提交链上），不能证明版本继承；" + NOT_STARTED
               + "请在任务副本中把改动变基到该版本之上（git rebase %s），或从该版本重新开始这个任务。")
FF_FAILED = "快进到要求继承的版本 %s 失败：%s。任务副本保持原样，" + NOT_STARTED + "请检查任务副本后重试。"
START_OFF_LINE = ("准备好的起点 %s 没有沿第一父提交继承要求的版本 %s（某个工作流输入是在其他版本上开发、"
                  "再把它合并进来的）；" + NOT_STARTED + "请确认工作流输入都基于 %s 后重试。")
MOVED = ("任务副本在准备好之后、AI 启动之前被改动了（起点从 %s 变成了 %s），无法确认这次运行从哪个版本开始；"
         + NOT_STARTED + "请确认没有其他程序在改动任务副本后重试。")
NO_OUTPUT = "无法确定交付的提交，不能核验版本继承。请在任务副本中提交改动后重试。"
UNCHANGED = ("这次运行没有在要求继承的版本 %s 之上产生新的提交（交付的版本就是它本身），不能作为继承它的新成果。"
             "请让 AI 在任务副本中完成改动并提交后重试。")
# The same refusal when the run's own result.json, read and checked by results.reported_blocked, says it was blocked.
# Fixed words: the run's own account (free text) is not relayed, and no reason is guessed for it.
UNCHANGED_BLOCKED = ("AI 主动报告这一步受阻（结构化结果 report.verdict = blocked），没有在要求继承的版本 %s 之上产生新的提交"
                     "（交付的版本仍是它本身），所以没有可验收的新成果。受阻原因请查看执行日志（电脑端未核验），"
                     "检查依赖或运行环境后重试。")
WRONG_BASE = ("交付的提交 %s 不是在要求继承的版本 %s 之上开发的：沿第一父提交找不到该版本，不能作为继承它的成果。"
              "改动保留在任务分支 %s；请让 AI 基于 %s 重新完成并提交（不要切换或重置到其他版本）。")
LAUNDERED = ("交付的提交 %s 只是把要求继承的版本 %s 合并了进来，实际是在其他版本上开发的"
             "（该版本不在第一父提交链上），不能作为继承它的成果。"
             "改动保留在任务分支 %s；请让 AI 基于 %s 重新提交，不要用合并补上版本。")
NO_PROOF = "版本继承没有核验成功，不能交付。请重试。"


class InheritanceError(ValueError):
    """Why the run cannot start or its delivery cannot be accepted: Chinese,
    with what the person can do about it."""


class Unchanged(InheritanceError):
    """The delivery is the required version itself: the run made no new
    commit on top of it."""


def short(sha: str) -> str:
    return (sha or "")[:SHOWN]


def required_base(job) -> str:
    """The job's required base commit, "" when the job names none (absent,
    null or empty). Anything else that is not a full lowercase commit id is
    refused: a branch name or an abbreviation can change under the run."""
    value = job.get(FIELD) if isinstance(job, dict) else None
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not FULL_SHA.fullmatch(value):
        raise InheritanceError(BAD_VALUE)
    return value


def _env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in _REDIRECTS}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_GRAFT_FILE=os.devnull,
               GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    env.update(extra)
    return env


def _git(path: str, *args: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *HARDENED, "-C", path, *args], capture_output=True, env=env or _env())


def _out(path: str, *args: str) -> str:
    done = _git(path, *args)
    if done.returncode:
        raise InheritanceError(UNREADABLE % "HEAD")
    return done.stdout.decode("utf-8", errors="replace").strip()


class _Objects:
    """Commit objects read straight from the repository (`git cat-file
    --batch`, replace refs off) and hashed again here: a commit is believed
    only when its content hashes to its id."""

    def __init__(self, repo: str):
        self.proc = subprocess.Popen(["git", *HARDENED, "-C", repo, "cat-file", "--batch"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=_env())
        self.cache = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()

    def _read(self, size: int) -> bytes:
        chunks, left = [], size
        while left > 0:
            chunk = self.proc.stdout.read(left)
            if not chunk:
                raise EOFError
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def parents(self, sha: str) -> Optional[List[str]]:
        """The parents of commit `sha`, in order; None when this repository
        does not have the object."""
        if sha in self.cache:
            return self.cache[sha]
        if not FULL_SHA.fullmatch(sha or ""):
            raise InheritanceError(UNREADABLE % short(sha))
        try:
            self.proc.stdin.write(sha.encode("ascii") + b"\n")
            self.proc.stdin.flush()
            header = self.proc.stdout.readline().split()
            if len(header) == 2 and header[1] == b"missing":
                return None
            if len(header) != 3 or header[0] != sha.encode("ascii") or not header[2].isdigit():
                raise InheritanceError(UNREADABLE % short(sha))
            size = int(header[2])
            body = self._read(size)
            self._read(1)
        except (OSError, EOFError, ValueError) as exc:
            if isinstance(exc, InheritanceError):
                raise
            raise InheritanceError(UNREADABLE % short(sha))
        if header[1] != b"commit":
            raise InheritanceError(NOT_COMMIT % short(sha))
        algorithm = "sha1" if len(sha) == 40 else "sha256"
        if hashlib.new(algorithm, b"commit %d\0" % size + body).hexdigest() != sha:
            raise InheritanceError(TAMPERED % short(sha))
        # Git's own reading: a tree line, then the parent lines right after it.
        lines = body.split(b"\n")
        if not lines[0].startswith(b"tree "):
            raise InheritanceError(TAMPERED % short(sha))
        found = []
        for line in lines[1:]:
            if not line.startswith(b"parent "):
                break
            parent = line[len(b"parent "):].decode("ascii", errors="replace")
            if not FULL_SHA.fullmatch(parent) or len(parent) != len(sha):
                raise InheritanceError(TAMPERED % short(sha))
            found.append(parent)
        self.cache[sha] = found
        return found

    def commit(self, sha: str) -> bool:
        return self.parents(sha) is not None

    def first_parent_reaches(self, start: str, target: str) -> bool:
        """Whether `target` is `start` or on its first-parent chain."""
        current, steps = start, 0
        while current != target:
            parents = self.parents(current)
            if parents is None:
                raise InheritanceError(SHALLOW % short(current))
            if not parents:
                return False
            current = parents[0]
            steps += 1
            if steps > MAX_STEPS:
                raise InheritanceError(TOO_LONG % (short(start), MAX_STEPS, short(target)))
        return True

    def reaches(self, start: str, target: str) -> bool:
        """Whether `target` is reachable from `start` through any parents
        (bounded; raises when the walk is longer than MAX_STEPS)."""
        pending, seen = [start], {start}
        while pending:
            current = pending.pop(0)
            if current == target:
                return True
            if len(seen) > MAX_STEPS:
                raise InheritanceError(REACH_TOO_LONG % (short(start), MAX_STEPS, short(target)))
            parents = self.parents(current)
            if parents is None:
                raise InheritanceError(SHALLOW % short(current))
            for parent in parents:
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
        return False


def _is_ancestor(path: str, older: str, newer: str) -> bool:
    """git's own answer (replace refs, grafts and commit-graph off); only used
    to choose a message or to decide whether an independent walk is worth it."""
    return _git(path, "merge-base", "--is-ancestor", older, newer).returncode == 0


def _require_commit(objects: _Objects, required: str) -> None:
    if not objects.commit(required):
        raise InheritanceError(MISSING_BASE % short(required))


def require_available(repo: str, required: str) -> None:
    """The required base is a commit this repository has (checked before a
    worktree is created from it)."""
    with _Objects(repo) as objects:
        _require_commit(objects, required)


def _admin_dir(path: str) -> Path:
    return Path(_out(path, "rev-parse", "--absolute-git-dir"))


def _operation(path: str) -> str:
    admin = _admin_dir(path)
    for name, label in _OPERATIONS:
        if os.path.lexists(str(admin / name)):
            return label
    return ""


def dirty_paths(path: str) -> List[str]:
    """Changed, staged, conflicted or untracked paths of a worktree, without
    the runner's own result directories."""
    done = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".",
                ":(top,exclude).timetrace/out", ":(top,exclude).timetrace/out.prev-*")
    if done.returncode:
        raise InheritanceError(UNREADABLE % "HEAD")
    names = []
    entries = done.stdout.split(b"\0")
    skip = False
    for entry in entries:
        if skip:
            skip = False
            continue
        if len(entry) < 4:
            continue
        if entry[:1] in (b"R", b"C"):
            skip = True  # a rename or copy names its source next
        names.append(entry[3:].decode("utf-8", errors="replace"))
    return names


def _named(paths: List[str]) -> str:
    shown = "、".join(paths[:DIRTY_SHOWN])
    return shown + ("等 %d 个文件" % len(paths) if len(paths) > DIRTY_SHOWN else "")


def _head(path: str) -> str:
    head = _out(path, "rev-parse", "--verify", "HEAD^{commit}")
    if not FULL_SHA.fullmatch(head):
        raise InheritanceError(UNREADABLE % "HEAD")
    return head


def _on_branch(path: str, branch: str) -> bool:
    done = _git(path, "symbolic-ref", "--quiet", "HEAD")
    return done.returncode == 0 and done.stdout.decode("utf-8", errors="replace").strip() == "refs/heads/" + branch


def _managed(repo: str, path: str, branch: str) -> None:
    """`path` is a linked worktree of the registered repository, made by the
    runner, on the task branch."""
    if not worktree.valid_task_branch(branch) or Path(path).resolve() == Path(repo).resolve():
        raise InheritanceError(NOT_MANAGED)
    try:
        # Metadata first: git runs unsandboxed in a directory the model could write (H-2).
        worktree.verify_metadata(path, repo)
        if not worktree.same_repository(path, repo):
            raise InheritanceError(NOT_MANAGED)
    except worktree.MetadataTampered as exc:
        raise InheritanceError(METADATA % exc)
    except (OSError, subprocess.CalledProcessError):
        raise InheritanceError(NOT_MANAGED)
    if not _on_branch(path, branch):
        raise InheritanceError(NOT_ON_BRANCH % (branch, branch))


def ensure_base(repo: str, path: str, branch: str, required: str, *, may_be_dirty: bool = False) -> Tuple[str, bool]:
    """Bring the task worktree at `path` (branch `branch`) to the required
    base before a run: (the HEAD the run will start from, whether it moved).

    * HEAD is the base or has it on its first-parent chain: nothing moves
      (never backwards). Uncommitted changes or an unfinished operation are
      accepted only when `may_be_dirty` -- the caller has matched them to a
      resumed checkpoint; a fresh run needs a clean worktree.
    * HEAD is an ancestor of the base: a clean worktree with no unfinished
      operation is fast-forwarded (`merge --ff-only`) from exactly that HEAD.
    * Otherwise (diverged, or the base only merged in): refused, nothing moves.
    """
    _managed(repo, path, branch)
    with _Objects(repo) as objects:
        _require_commit(objects, required)
        head = _head(path)
        operation = _operation(path)
        dirty = dirty_paths(path)
        if not may_be_dirty:
            if operation:
                raise InheritanceError(OPERATION % (branch, operation))
            if dirty:
                raise InheritanceError(DIRTY_FRESH % (branch, _named(dirty)))
        if objects.first_parent_reaches(head, required):
            return head, False
        if not (_is_ancestor(path, head, required) and objects.reaches(required, head)):
            if _is_ancestor(path, required, head):
                raise InheritanceError(MERGED_ONLY % (branch, short(head), short(required), short(required)))
            raise InheritanceError(DIVERGED % (branch, short(head), short(required), short(required)))
    if operation:
        raise InheritanceError(OPERATION % (branch, operation))
    if dirty:
        raise InheritanceError(DIRTY_MOVE % (branch, _named(dirty), short(required)))
    # From the exact HEAD that was checked: anything that moved it since is a refusal, not a merge.
    if _head(path) != head or not _on_branch(path, branch):
        raise InheritanceError(NOT_ON_BRANCH % (branch, branch))
    moved = _git(path, "merge", "--ff-only", "--no-stat", "--quiet", required,
                 env=_env(GIT_REFLOG_ACTION="timetrace: fast-forward to required base"))
    if moved.returncode:
        reason = (moved.stderr or moved.stdout).decode("utf-8", errors="replace").strip().splitlines()
        raise InheritanceError(FF_FAILED % (short(required), (reason[-1] if reason else "git merge --ff-only")[:200]))
    if _head(path) != required or not _on_branch(path, branch):
        raise InheritanceError(FF_FAILED % (short(required), "快进后的版本与预期不符"))
    left = dirty_paths(path)
    if left:
        raise InheritanceError(DIRTY_MOVE % (branch, _named(left), short(required)))
    return required, True


def start_head(repo: str, path: str, required: str) -> str:
    """The HEAD the run starts from, after the runner's own preparation
    (including merged workflow inputs): it must still be the base or have it
    on its first-parent chain."""
    head = _head(path)
    with _Objects(repo) as objects:
        if not objects.first_parent_reaches(head, required):
            raise InheritanceError(START_OFF_LINE % (short(head), short(required), short(required)))
    return head


def verify_output(repo: str, required: str, output: str, branch: str = "") -> None:
    """The delivery check, made from the commit objects themselves: `output`
    is a strict first-parent descendant of `required`. Raises
    InheritanceError (with what to do) otherwise."""
    if not isinstance(output, str) or not FULL_SHA.fullmatch(output):
        raise InheritanceError(NO_OUTPUT)
    branch = branch or "（任务分支）"
    with _Objects(repo) as objects:
        _require_commit(objects, required)
        if not objects.commit(output):
            raise InheritanceError(UNREADABLE % short(output))
        if output == required:
            raise Unchanged(UNCHANGED % short(required))
        if objects.first_parent_reaches(output, required):
            return
    if _is_ancestor(repo, required, output):
        raise InheritanceError(LAUNDERED % (short(output), short(required), branch, short(required)))
    raise InheritanceError(WRONG_BASE % (short(output), short(required), branch, short(required)))
