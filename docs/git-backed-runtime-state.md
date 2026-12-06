# Git-Backed Runtime State Design

## Scope

This document defines the Git-backed runtime state and conflict-resolution model for `mutable-file`.

## Goals

The runtime state model satisfies the following goals:

- keep a full raw history of target files on disk (`live`), including conflict resolution traces
- keep a separate history of prettified managed views and task snapshots (`applied`)
- present conflicts as an **unstaged Git merge** so users can resolve hunks interactively (`git add -p`, `git checkout -p`, `lazygit`, editor hunk actions)
- keep `ours` as the full current on-disk file and `theirs` as the full expected file after task overrides (order-aligned with the local file and managed view for minimal, readable diffs)
- support multiple follow-up commits on `resolve` after initial rejection
- enforce declarative consistency by default, with explicit `--force` override when desired
- provide first-class CLI commands (`apply`, `continue`, `abort`, `status`, `diff`, `check`, `path`, `log`)
- guard every state-repository operation with an exclusive file lock per `state_dir`

## Repository Layout

Each `state_dir` contains:

- `state_dir/repo.git`: dedicated bare Git repository
- `state_dir/resolve`: fixed linked worktree created during an active conflict session
- `state_dir/pending-task.json`: snapshot of the task file that initiated the active conflict session (used by `continue` and `check`)
- `state_dir/.lock`: exclusive `flock` lock file guarding all state operations

### Persistent branches

- `live`: raw full target file text as written on disk after each successful apply. When a conflict session completes, `live` advances with `resolve` as its parent, preserving the full conflict & resolution commit graph in `git log live`.
- `applied`: prettified managed-view text in each file's declared format, plus `.mutable-file/task.json`.

### Conflict-session branches

- `ours`: full current on-disk target files at the time the conflict session was created (parent: `live`).
- `theirs`: full expected target files after the task file overrides the managed regions of `ours` (parent: `ours`). Existing keys, comments, and local/undeclared sections stay in place; modified/removed/added managed fields align cleanly for minimal `git diff`.
- `resolve`: checked out in `state_dir/resolve`, starting at `ours` with `git merge --no-commit --no-ff theirs` followed by `git read-tree HEAD`.

Target files are mapped into Git paths by stripping the leading `/` from the absolute target path. `.mutable-file/` is reserved.

## Commit Graph Trace

Normal successful run:

```
* (live) Update live state
* (prev live) ...

* (applied) Update applied state
* (prev applied) ...
```

Conflict session created and resolved (with 1 or more commits on `resolve`):

```
* (live) Apply resolved state <session-id>
* User follow-up commit (optional, multiple commits allowed)
*   Resolve conflict (user merge commit)
|\
| * (theirs) Expected task-overridden state (theirs) <session-id>
|/
* (ours) Local state before reconcile (ours) <session-id>
* (prev live) Update live state
```

Once the session finishes, `ours`, `theirs`, and `resolve` refs and the worktree are removed, while the entire resolution history remains reachable from `live`.

## Unstaged Hunk-Mode Merge Workflow

When a conflict is detected:

1. `live` and `applied` remain unchanged.
2. `ours` is committed on top of `live` with the full current on-disk files.
3. `theirs` is committed on top of `ours` with the full task-overridden files.
4. `resolve` is checked out at `ours` in `state_dir/resolve`.
5. The runtime runs `git merge --no-commit --no-ff theirs` and then `git read-tree HEAD`.

Because `git read-tree HEAD` resets the index to `HEAD` (`ours`) without removing `MERGE_HEAD` (`theirs`):

- **nothing is staged/cached** (`git diff --cached` is empty)
- **every `ours -> theirs` change is unstaged** in the working tree (`git diff` shows clean hunks)
- `git add -p`, `git checkout -p`, `lazygit`, and editor hunk controls work directly out of the box
- `git commit` creates a real merge commit with parents `(ours, theirs)` (even if the user kept all of `ours`)
- `git merge --abort` works natively, or the user can run `mutable-file-runtime abort` (or `--abort`) from anywhere

## Session State Machine

The runtime classifies `state_dir` into five explicit states:

1. `none`: no active conflict session.
2. `merge_in_progress`: `MERGE_HEAD` exists in `state_dir/resolve`. The runtime refuses to apply until the user commits or aborts.
3. `aborted`: `MERGE_HEAD` is gone and `theirs` is not an ancestor of `resolve` (e.g., user ran `git merge --abort`). The next `apply` cleans up the aborted session and reconciles freshly.
4. `dirty`: `theirs` is an ancestor of `resolve`, but the worktree has uncommitted staged/unstaged/untracked changes. The runtime refuses to ignore uncommitted work.
5. `ready`: `theirs` is an ancestor of `resolve` (regardless of whether the user made 1 or many commits on `resolve`) and the worktree is clean.

## Validation & Apply Rules for `ready` Sessions

When `session_state == "ready"`:

1. Parse every target in `resolve` through its format adapter (rejects syntax errors or leftover conflict markers; user can fix with another commit).
2. Verify the target set matches the current task file.
3. Verify freshness: the current on-disk managed projection still matches `ours`'s managed projection (unrelated changes in `local` or undeclared fields on disk do not invalidate the session).
4. **Rule check**:
   - **Normal mode**: require `project_local(resolve) == desired_managed` for every target. If it differs, reject with a field-level diff. The user may:
     - update their declarative config / task file and re-run,
     - add more commits to `resolve` and re-run,
     - run with `--force`, or
     - run `mutable-file-runtime abort`.
   - **`--force` mode**: skip the `project_local(resolve) == desired_managed` check and apply the committed `resolve` content as-is.
5. Render final file text:
   - If the on-disk file is byte-identical to `ours`, write `resolve`'s text directly (preserving any comments/formatting edits made in the worktree).
   - If the on-disk file changed in ignored/`local` regions during the session, apply `diff(ours, resolve)` onto the current on-disk file via the format adapter.
6. Verify the rendered file semantically, atomically write all targets, advance `live` (with parent `resolve`) and `applied` (with `desired_managed` + `.mutable-file/task.json`), and clean up the conflict session.

Note on `--force` and `applied`: `applied` always records `desired_managed` from the task file, while `live` records the actual file written on disk. Thus `--force` applies the user's choice immediately without silently clobbering it on future runs (the next run will succeed cleanly if tasks were updated to match, or detect the remaining divergence again if not).

## CLI Commands

All management commands default `--state-dir` to `$XDG_STATE_HOME/mutable-file` (or `~/.local/state/mutable-file`).

- `mutable-file-runtime --task-file <path> [--force]` (Home Manager compatible entrypoint)
- `mutable-file-runtime --abort [--state-dir <dir>] [--task-file <path>]`
- `mutable-file-runtime apply --task-file <path> [--force]`
- `mutable-file-runtime continue [--force] [--task-file <path>] [--state-dir <dir>]`
- `mutable-file-runtime abort [--state-dir <dir>] [--task-file <path>]`
- `mutable-file-runtime status [--state-dir <dir>] [--json]`
- `mutable-file-runtime diff [--state-dir <dir>] [--mode auto|working|ours-theirs|resolve-ours|resolve-theirs]`
- `mutable-file-runtime check [--state-dir <dir>] [--task-file <path>] [--json]`
- `mutable-file-runtime path [--state-dir <dir>]`
- `mutable-file-runtime log [--state-dir <dir>] [--branch live|applied|resolve] [-n N]`
