from __future__ import annotations

import textwrap
from pathlib import Path


class MutableFileError(RuntimeError):
    """Base error for all user-facing runtime failures."""


class ConflictError(MutableFileError):
    """Raised when local changes conflict with declarative intent."""


class SessionError(MutableFileError):
    """Raised when an active conflict session cannot proceed."""


class ConfigError(MutableFileError):
    """Raised when task-file inputs or layer configurations are invalid."""


class FormatError(MutableFileError):
    """Raised when parsing or rendering a target document fails."""


def _dedent(text: str) -> str:
    return textwrap.dedent(text).strip()


def resolve_worktree_merge_in_progress(worktree: str | Path) -> str:
    return _dedent(f"""
        Conflict resolution is still in progress (unresolved Git merge).

        Why: a previous conflict session is active in {worktree}, and its merge
        has not been committed or aborted yet.

        How to resolve:
          cd {worktree}
          git diff                          # inspect unstaged task changes
          git add -p                        # stage hunks you want to accept
          git checkout -p                   # discard hunks you want to keep as ours
          git commit -m "Resolve conflict"

        Then apply your resolution:
          mutable-file-runtime continue
          # or force-accept even if it differs from tasks:
          mutable-file-runtime continue --force

        Or abort the conflict session:
          mutable-file-runtime abort
    """)


def resolve_worktree_dirty(worktree: str | Path, status_summary: str) -> str:
    return _dedent(f"""
        The resolve worktree has uncommitted changes.

        Why: {worktree} contains staged, unstaged, or untracked changes that
        have not been committed. The runtime refuses to ignore uncommitted work.

        Worktree status:
        {status_summary}

        How to fix (choose one):
          cd {worktree}
          git add . && git commit -m "Update resolution"   # commit your changes
          # or discard them:
          git checkout -- . && git clean -fd

        Or abort the conflict session:
          mutable-file-runtime abort
    """)


def conflict_detected(
    worktree: str | Path,
    state_dir: str | Path,
    target: str,
    num_conflicts: int,
    conflict_details: str,
) -> str:
    return _dedent(f"""
        Conflict detected: {num_conflicts} semantic conflict(s) (first in {target}).

        A Git merge conflict session has been created in unstaged mode:
          - ours   : full current on-disk file(s)
          - theirs : expected file(s) after task overrides
          - resolve: worktree at {worktree} (all ours -> theirs diffs are unstaged)

        Conflict details:
        {conflict_details}

        How to resolve (hunk mode):
          cd {worktree}
          git diff                          # view all unstaged diffs (ours -> theirs)
          git add -p                        # interactively stage hunks to accept
          git checkout -p                   # interactively discard hunks to keep ours
          git commit -m "Resolve conflict"

        Useful CLI commands:
          mutable-file-runtime status       # inspect session state
          mutable-file-runtime diff         # view diff without cd
          mutable-file-runtime check        # validate your commit(s) before applying
          mutable-file-runtime continue     # apply committed resolution (add --force to override task check)
          mutable-file-runtime abort        # abort merge and clean up session

        Repository: {state_dir}/repo.git
    """)


def resolve_mismatches_tasks(details: str, worktree: str | Path) -> str:
    return _dedent(f"""
        The resolve branch does not match the current task file.

        Why: the managed view of your committed resolution differs from what
        the current declarative tasks expect.

        Differences:
        {details}

        How to fix (choose one):

        Option A — update your declarative config / task file to match your resolution,
                   then rerun activation.

        Option B — make another commit on the resolve branch (multiple commits are supported):
          cd {worktree}
          # edit files or accept theirs: git checkout theirs -- <file>
          git add .
          git commit -m "Align resolution with tasks"
          mutable-file-runtime continue

        Option C — force-accept your committed resolution as-is:
          mutable-file-runtime continue --force
          # or: mutable-file-runtime --task-file <path> --force

        Option D — abort the session and start over:
          mutable-file-runtime abort
    """)


def resolve_parse_failed(target: str, detail: str, worktree: str | Path) -> str:
    return _dedent(f"""
        Failed to parse resolved file for {target}.

        Why: the committed version on the resolve branch is not valid syntax
        (for example, leftover conflict markers or invalid formatting):
          {detail}

        How to fix:
          cd {worktree}
          # fix the syntax error, then add another commit:
          git add .
          git commit -m "Fix syntax error"
          mutable-file-runtime continue
    """)


def resolve_mismatches_target_set(worktree: str | Path) -> str:
    return _dedent(f"""
        The resolve session's target set does not match the current task file.

        Why: targets were added or removed in the task file since the conflict
        session was created.

        How to fix:
          mutable-file-runtime abort

        Then rerun the runtime to create a fresh conflict session.
    """)


def local_changed_since_resolve(target: str, worktree: str | Path) -> str:
    return _dedent(f"""
        The local file {target} changed on disk since the conflict session started.

        Why: managed fields in the on-disk target file were modified after the
        conflict session was created, so the committed resolution may be stale.

        How to fix:
          mutable-file-runtime abort

        Then rerun the runtime. If conflicts remain, a fresh merge session will
        be created from the current on-disk state.
    """)


def target_disappeared(target_path: str | Path) -> str:
    return _dedent(f"""
        Target file disappeared since the last successful apply.

        Why: {target_path} existed during the previous run but is now missing
        from disk. The runtime refuses to silently recreate a deleted file.

        How to fix:
          1. restore the file from backup or from the live branch:
             git -C <state_dir>/repo.git show live:<repo-path> > {target_path}
          2. or remove the target from the task file and rerun
    """)


def target_not_found(target_path: str | Path) -> str:
    return _dedent(f"""
        Target file does not exist and create is disabled.

        Why: {target_path} does not exist on disk and the task has create=false.

        How to fix (choose one):
          1. set "create": true in the task file for this target
          2. create the file manually: touch {target_path}
    """)


def render_verification_failed(target: str = "") -> str:
    suffix = f" for {target}" if target else ""
    return _dedent(f"""
        Rendered output did not match the planned semantic result{suffix}.

        Why: the format adapter produced text that, when parsed back, differs
        from the expected semantic object.
    """)


def resolved_render_mismatch(target: str = "") -> str:
    suffix = f" for {target}" if target else ""
    return _dedent(f"""
        Resolved render did not match the resolve branch semantic output{suffix}.

        Why: after applying the resolution diff to the real file, its parsed
        managed view differs from the resolve branch.
    """)


def multiple_state_dirs(got: set[str]) -> str:
    return _dedent(f"""
        Documents span multiple state directories.

        Why: all documents passed to reconcile_documents must share exactly
        one state_dir. Got state_dirs: {sorted(got)}
    """)


def root_not_object() -> str:
    return _dedent("""
        Root layer projection requires an object value.

        Why: a layer targets the document root (to=[]) with a non-object value.
    """)


def layer_overlap(path: tuple[str, ...], layer_name: str) -> str:
    return _dedent(f"""
        Incompatible layer overlap at {'.'.join(path) or '<root>'}.

        Why: layer '{layer_name}' tried to merge a non-object value onto an
        existing value. Only objects can be recursively merged across layers.
    """)


def required_layer_source_missing(layer_name: str, source_path: str) -> str:
    return _dedent(f"""
        Required layer source file is missing.

        Why: layer '{layer_name}' has required=true but {source_path} does not exist.
    """)


def layer_targets_local(layer_name: str, to_path: tuple[str, ...]) -> str:
    return _dedent(f"""
        Layer targets a local-ownership subtree.

        Why: layer '{layer_name}' projects to {list(to_path)}, which is covered
        by a local ownership rule.
    """)


def required_layer_path_missing(layer_name: str, from_path: tuple[str, ...]) -> str:
    return _dedent(f"""
        Required layer path missing in source.

        Why: layer '{layer_name}' has required=true but path {list(from_path)}
        does not exist in its source document.
    """)


def cannot_insert_at_root() -> str:
    return "Cannot insert at the document root."


def insert_requires_array_index(path: tuple[object, ...]) -> str:
    return f"Insert operation requires an integer array index, got {list(path)}."


def no_active_conflict_session(state_dir: str | Path) -> str:
    return f"No active conflict session in {state_dir}."


def missing_pending_task(state_dir: str | Path) -> str:
    return _dedent(f"""
        No saved pending task file found in {state_dir}.

        Pass --task-file <path> explicitly to continue or check this session.
    """)
