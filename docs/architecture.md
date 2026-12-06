# Architecture

## Split responsibilities

### Home Manager module

The Home Manager side remains pure Nix.

Responsibilities:

- define `home.mutableFile`
- define `home.mutableFileRuntime.package`
- validate target, ownership, and layer options
- normalize file definitions into runtime task files (schema v5)
- normalize top-level `value` and `source` into default layers
- register switch-time activation hooks via `home.activation`
- invoke the packaged runtime binary exported by the flake or explicitly injected by callers

### Runtime

The runtime is a Python CLI with a semantic core, Git-backed state repository, file locking, and format-specific round-trip editors.

Responsibilities:

- decode and serialize schema v5 task files
- load ordered layers from `inline`, `store_path`, and `runtime_path` sources
- assemble layers into one desired object while rejecting ambiguous overlap
- project desired and local data through ownership into managed views
- manage per-`state_dir` bare Git repository (`live`, `applied`, `ours`, `theirs`, `resolve`) under an exclusive file lock
- detect ownership-aware conflicts before editing files
- create unstaged Git merge conflict sessions for hunk-mode resolution (`ours` = full local file, `theirs` = full task-overridden file)
- support multi-commit resolutions on `resolve`, dry-run `check`, `--force` override, and `abort` / `continue` / `status` / `diff` / `path` / `log` CLI commands
- apply edits through JSON, YAML, and TOML implementations
- verify semantic correctness after render
- atomically write targets and advance runtime state

## Core design constraints

- layer overlap must be explicit and deterministic
- local edits and layer edits must be evaluated separately
- local state must not be silently taken over when a layer starts managing a path
- unchanged managed fields should not be rewritten just because they are managed
- YAML and TOML comments and key order should survive outside the edited write set whenever possible
- runtime state preserves both raw local history (with full conflict traces) and managed declarative history
- conflict resolution uses an unstaged Git merge worktree so standard hunk tools work natively

## Runtime state model

Each `state_dir` contains one bare Git repository (`repo.git`), a lock file (`.lock`), and during conflicts a fixed worktree (`resolve/`) plus `pending-task.json`.

Persistent branches:

- `live`: raw full target text from the last successful apply (retaining conflict merge traces)
- `applied`: prettified managed-view text plus `.mutable-file/task.json`

Conflict-session branches:

- `ours`: full current on-disk target files (parent: `live`)
- `theirs`: full expected target files after task overrides (parent: `ours`)
- `resolve`: fixed merge branch in `state_dir/resolve` with unstaged `ours -> theirs` diffs

## Semantic model

For each target the runtime reasons about:

- `previous_applied`: parsed managed view from `applied`
- `current_local`: parsed current file on disk
- `current_desired`: assembled desired object from layers
- `desired_managed`: ownership-projected managed view of `current_desired`
- `current_local_view`: ownership-projected managed view of `current_local`

Structural equality (`values_equal`) strictly distinguishes booleans from integers (`True != 1`, `False != 0`).

## Ownership model

- `declared`: only layer-declared fields are managed; undeclared fields are ignored
- `sealed`: the whole subtree participates in conflict detection; undeclared fields are conflicts
- `local`: the subtree is entirely local and runtime-transparent

The effective mode is resolved by longest matching rule, falling back to `default`.

## Layer assembly model

Allowed merge:

- object with object, merged recursively

Rejected merge (configuration error):

- any overlap involving scalars or arrays

## Conflict model

When local changes conflict with declarative intent, the runtime creates an unstaged Git merge session:

- `ours` records the full on-disk file(s)
- `theirs` records the full expected file(s) after task overrides (preserving comments, local/undeclared sections, and key alignment)
- `resolve` checks out `ours`, merges `theirs` with `--no-commit --no-ff`, and unstages via `git read-tree HEAD`

Users resolve hunks (`git add -p`, `git checkout -p`, `lazygit`, etc.) and commit (1 or more commits are supported).
On `continue` / `apply`, the runtime validates parseability, freshness, and declarative consistency (unless `--force` is passed), then atomically writes files and advances `live` (parented on `resolve`) and `applied`.

## Operation & Format model

Ordered semantic edit operations: `set`, `remove`, `insert`.

Format implementations:

- JSON: ordered-object editing and deterministic dump
- YAML: `ruamel.yaml` round-trip editing
- TOML: `tomlkit` round-trip editing
