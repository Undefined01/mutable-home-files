from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator, Literal


INTERNAL_TASK_PATH = ".mutable-file/task.json"
PENDING_TASK_FILENAME = "pending-task.json"
_LOCK_FILENAME = ".lock"
_COMMIT_NAME = "mutable-file-runtime"
_COMMIT_EMAIL = "mutable-file-runtime@localhost"
_CONFLICT_BRANCHES = ("ours", "theirs", "resolve")
_LEGACY_CONFLICT_BRANCHES = ("desired", "local")

SessionState = Literal["none", "merge_in_progress", "aborted", "dirty", "ready"]


class GitStateRepo:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.repo_dir = self.state_dir / "repo.git"
        self.resolve_worktree_path = self.state_dir / "resolve"
        self.pending_task_path = self.state_dir / PENDING_TASK_FILENAME
        self._lock_path = self.state_dir / _LOCK_FILENAME

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def exists(self) -> bool:
        return self.repo_dir.exists()

    def ensure_initialized(self) -> None:
        if self.repo_dir.exists():
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", str(self.repo_dir)],
            check=True,
            capture_output=True,
            text=True,
        )
        empty_tree = self._write_tree({})
        initial_commit = self._commit_tree(
            empty_tree, (), "Initialize mutable-file runtime state"
        )
        self._update_ref("live", initial_commit)
        self._update_ref("applied", initial_commit)

    def ref_oid(self, name: str) -> str | None:
        if not self.repo_dir.exists():
            return None
        result = self._git(["rev-parse", "--verify", f"refs/heads/{name}"], check=False)
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def list_paths(self, name: str) -> tuple[str, ...]:
        if not self.repo_dir.exists():
            return ()
        result = self._git(
            ["ls-tree", "-r", "--name-only", f"refs/heads/{name}"], check=False
        )
        if result.returncode != 0:
            return ()
        return tuple(line for line in result.stdout.splitlines() if line)

    def read_target_text(self, name: str, target: str) -> str | None:
        return self._read_path(name, target_to_repo_path(target))

    def read_internal_text(self, name: str, path: str) -> str | None:
        return self._read_path(name, path)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        result = self._git(
            ["merge-base", "--is-ancestor", ancestor, descendant], check=False
        )
        return result.returncode == 0

    def persist_success(
        self,
        *,
        live_texts: dict[str, str],
        applied_texts: dict[str, str],
        task_text: str,
        removed_targets: tuple[str, ...] = (),
        session_id: str | None = None,
        live_parent: str | None = None,
    ) -> tuple[str, str]:
        self.ensure_initialized()

        live_tree = self._tree_texts("live")
        applied_tree = self._tree_texts("applied")

        for target in removed_targets:
            repo_path = target_to_repo_path(target)
            live_tree.pop(repo_path, None)
            applied_tree.pop(repo_path, None)

        for target, text in live_texts.items():
            live_tree[target_to_repo_path(target)] = text
        for target, text in applied_texts.items():
            applied_tree[target_to_repo_path(target)] = text
        applied_tree[INTERNAL_TASK_PATH] = task_text

        prev_live = self.ref_oid("live")
        prev_applied = self.ref_oid("applied")

        if live_parent is not None:
            if prev_live is not None and self.is_ancestor(prev_live, live_parent):
                live_parents: tuple[str, ...] = (live_parent,)
            elif prev_live is not None:
                live_parents = (prev_live, live_parent)
            else:
                live_parents = (live_parent,)
        else:
            live_parents = (prev_live,) if prev_live is not None else ()

        applied_parents = (prev_applied,) if prev_applied is not None else ()

        live_message = (
            f"Apply resolved state {session_id}"
            if session_id is not None
            else "Update live state"
        )
        applied_message = (
            f"Update applied state {session_id}"
            if session_id is not None
            else "Update applied state"
        )
        live_commit = self._commit_from_texts(live_message, live_tree, live_parents)
        applied_commit = self._commit_from_texts(
            applied_message, applied_tree, applied_parents
        )
        self._update_ref("live", live_commit)
        self._update_ref("applied", applied_commit)
        return live_commit, applied_commit

    def start_conflict_session(
        self,
        *,
        ours_texts: dict[str, str],
        theirs_texts: dict[str, str],
        task_text: str,
        session_id: str | None = None,
    ) -> str:
        self.ensure_initialized()
        self.clear_conflict_session()

        sid = session_id or self.new_session_id()
        live_oid = self.ref_oid("live")
        live_parents = (live_oid,) if live_oid is not None else ()

        ours_tree = {
            target_to_repo_path(target): text for target, text in ours_texts.items()
        }
        theirs_tree = {
            target_to_repo_path(target): text for target, text in theirs_texts.items()
        }

        ours_commit = self._commit_from_texts(
            f"Local state before reconcile (ours) {sid}", ours_tree, live_parents
        )
        theirs_commit = self._commit_from_texts(
            f"Expected task-overridden state (theirs) {sid}",
            theirs_tree,
            (ours_commit,),
        )

        self._update_ref("ours", ours_commit)
        self._update_ref("theirs", theirs_commit)
        self._update_ref("resolve", ours_commit)

        self.resolve_worktree_path.parent.mkdir(parents=True, exist_ok=True)
        self._git(
            ["worktree", "add", "--force", str(self.resolve_worktree_path), "resolve"]
        )

        merge = self._git_in_worktree(
            ["merge", "--no-commit", "--no-ff", "theirs"], check=False
        )
        if merge.returncode not in (0, 1):
            detail = merge.stderr.strip() or merge.stdout.strip() or "unknown Git error"
            raise RuntimeError(
                f"Failed to create resolve worktree merge state: {detail}"
            )

        # Unstage all merged changes while preserving MERGE_HEAD so hunk tools
        # (git add -p, git checkout -p, lazygit, editor hunks) work directly.
        self._git_in_worktree(["read-tree", "HEAD"])

        self.pending_task_path.write_text(task_text)
        return sid

    def clear_conflict_session(self) -> bool:
        had_session = self.has_conflict_session()
        if not self.repo_dir.exists():
            if self.pending_task_path.exists():
                self.pending_task_path.unlink(missing_ok=True)
            return had_session

        if self.resolve_worktree_path.exists():
            self._git(
                ["worktree", "remove", "--force", str(self.resolve_worktree_path)],
                check=False,
            )
        if self.resolve_worktree_path.exists():
            shutil.rmtree(self.resolve_worktree_path, ignore_errors=True)
        self._git(["worktree", "prune"], check=False)

        for branch in (*_CONFLICT_BRANCHES, *_LEGACY_CONFLICT_BRANCHES):
            self._git(["update-ref", "-d", f"refs/heads/{branch}"], check=False)

        if self.pending_task_path.exists():
            self.pending_task_path.unlink(missing_ok=True)
        return had_session

    def has_conflict_session(self) -> bool:
        if not self.repo_dir.exists():
            return False
        return any(
            self.ref_oid(branch) is not None for branch in _CONFLICT_BRANCHES
        ) or self.resolve_worktree_path.exists()

    def worktree_merge_in_progress(self) -> bool:
        if not self.resolve_worktree_path.exists():
            return False
        result = self._git_in_worktree(
            ["rev-parse", "-q", "--verify", "MERGE_HEAD"], check=False
        )
        return result.returncode == 0

    def worktree_status_porcelain(self) -> str:
        if not self.resolve_worktree_path.exists():
            return ""
        result = self._git_in_worktree(["status", "--porcelain"], check=False)
        if result.returncode != 0:
            return ""
        return result.stdout.strip()

    def worktree_is_dirty(self) -> bool:
        return bool(self.worktree_status_porcelain())

    def resolve_merged_theirs(self) -> bool:
        theirs_oid = self.ref_oid("theirs")
        resolve_oid = self.ref_oid("resolve")
        if theirs_oid is None or resolve_oid is None:
            return False
        return self.is_ancestor(theirs_oid, resolve_oid)

    def session_state(self) -> SessionState:
        if not self.has_conflict_session():
            return "none"
        if self.worktree_merge_in_progress():
            return "merge_in_progress"
        if not self.resolve_merged_theirs():
            return "aborted"
        if self.worktree_is_dirty():
            return "dirty"
        return "ready"

    def resolve_commit_count(self) -> int:
        ours_oid = self.ref_oid("ours")
        resolve_oid = self.ref_oid("resolve")
        if ours_oid is None or resolve_oid is None:
            return 0
        result = self._git(
            ["rev-list", "--first-parent", "--count", f"{ours_oid}..{resolve_oid}"],
            check=False,
        )
        if result.returncode != 0:
            return 0
        return int(result.stdout.strip() or "0")

    def diff_text(
        self,
        mode: Literal["auto", "working", "ours-theirs", "resolve-ours", "resolve-theirs"] = "auto",
    ) -> str:
        state = self.session_state()
        if state == "none":
            return ""
        if mode == "auto":
            if state in ("merge_in_progress", "dirty"):
                mode = "working"
            else:
                mode = "resolve-ours"
        if mode == "working":
            if not self.resolve_worktree_path.exists():
                return ""
            return self._git_in_worktree(["diff", "HEAD"], check=False).stdout
        if mode == "ours-theirs":
            return self._git(
                ["diff", "refs/heads/ours", "refs/heads/theirs"], check=False
            ).stdout
        if mode == "resolve-ours":
            return self._git(
                ["diff", "refs/heads/ours", "refs/heads/resolve"], check=False
            ).stdout
        if mode == "resolve-theirs":
            return self._git(
                ["diff", "refs/heads/theirs", "refs/heads/resolve"], check=False
            ).stdout
        raise ValueError(f"Unsupported diff mode: {mode}")

    def log_text(self, branch: str = "live", limit: int = 20) -> str:
        if not self.repo_dir.exists() or self.ref_oid(branch) is None:
            return ""
        result = self._git(
            [
                "log",
                "--graph",
                "--oneline",
                "--decorate",
                f"-n{limit}",
                f"refs/heads/{branch}",
            ],
            check=False,
        )
        return result.stdout

    def new_session_id(self) -> str:
        return secrets.token_hex(4)

    def commit_subject(self, revision: str) -> str:
        return self._git_stdout(["log", "-1", "--format=%s", revision]).strip()

    def session_id_for_ref(self, name: str) -> str | None:
        oid = self.ref_oid(name)
        if oid is None:
            return None
        return _extract_session_id(self.commit_subject(oid))

    def _tree_texts(self, name: str) -> dict[str, str]:
        texts: dict[str, str] = {}
        for path in self.list_paths(name):
            content = self._read_path(name, path)
            if content is not None:
                texts[path] = content
        return texts

    def _read_path(self, name: str, path: str) -> str | None:
        if not self.repo_dir.exists():
            return None
        result = self._git(["show", f"refs/heads/{name}:{path}"], check=False)
        if result.returncode != 0:
            return None
        return result.stdout

    def _commit_from_texts(
        self, message: str, texts: dict[str, str], parents: tuple[str, ...]
    ) -> str:
        tree = self._write_tree(texts)
        return self._commit_tree(tree, parents, message)

    def _write_tree(self, texts: dict[str, str]) -> str:
        if not texts:
            return self._git_stdout(["mktree"], input_text="").strip()

        fd, index_path = tempfile.mkstemp(dir=self.state_dir)
        os.close(fd)
        os.unlink(index_path)
        try:
            index_env = {"GIT_INDEX_FILE": index_path}
            update_lines: list[str] = []
            for path, text in sorted(texts.items()):
                blob = self._git_stdout(
                    ["hash-object", "-w", "--stdin"], input_text=text
                ).strip()
                update_lines.append(f"100644 {blob} 0\t{path}\n")
            self._git(
                ["update-index", "--index-info"],
                input_text="".join(update_lines),
                extra_env=index_env,
            )
            return self._git_stdout(["write-tree"], extra_env=index_env).strip()
        finally:
            if os.path.exists(index_path):
                os.unlink(index_path)

    def _commit_tree(
        self, tree: str, parents: tuple[str, ...], message: str
    ) -> str:
        args = ["commit-tree", tree]
        for parent in parents:
            args.extend(["-p", parent])
        args.extend(["-m", message])
        return self._git_stdout(args).strip()

    def _update_ref(self, name: str, commit: str) -> None:
        self._git(["update-ref", f"refs/heads/{name}", commit])

    def _git_stdout(
        self,
        args: list[str],
        input_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> str:
        return self._git(args, input_text=input_text, extra_env=extra_env).stdout

    def _git(
        self,
        args: list[str],
        *,
        input_text: str | None = None,
        check: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "GIT_DIR": str(self.repo_dir),
                "GIT_AUTHOR_NAME": _COMMIT_NAME,
                "GIT_AUTHOR_EMAIL": _COMMIT_EMAIL,
                "GIT_COMMITTER_NAME": _COMMIT_NAME,
                "GIT_COMMITTER_EMAIL": _COMMIT_EMAIL,
            }
        )
        if extra_env is not None:
            env.update(extra_env)
        return subprocess.run(
            ["git", *args],
            check=check,
            capture_output=True,
            text=True,
            input=input_text,
            env=env,
        )

    def _git_in_worktree(
        self, args: list[str], *, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "GIT_AUTHOR_NAME": _COMMIT_NAME,
                "GIT_AUTHOR_EMAIL": _COMMIT_EMAIL,
                "GIT_COMMITTER_NAME": _COMMIT_NAME,
                "GIT_COMMITTER_EMAIL": _COMMIT_EMAIL,
            }
        )
        return subprocess.run(
            ["git", "-C", str(self.resolve_worktree_path), *args],
            check=check,
            capture_output=True,
            text=True,
            env=env,
        )


def _extract_session_id(message: str) -> str | None:
    match = re.search(r"([0-9a-f]{8})$", message)
    if match is None:
        return None
    return match.group(1)


def target_to_repo_path(target: str) -> str:
    if not target.startswith("/"):
        raise ValueError(f"target must be absolute: {target}")
    repo_path = target[1:]
    if (
        repo_path == ""
        or repo_path.startswith(".mutable-file/")
        or repo_path == ".mutable-file"
    ):
        raise ValueError(f"target path is reserved for runtime state: {target}")
    return repo_path
