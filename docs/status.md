# Status

## Current implementation status

### Home Manager module

Implemented:

- `home.mutableFile` option surface for layered mutable-file definitions
- `home.mutableFileRuntime.package` for explicit runtime package injection
- top-level `value` and `source` shortcuts that normalize to a single default layer
- option validation for file-level `value` / `source` / `layers` exclusivity
- normalized absolute target generation with target defaulting to the attribute name
- aggregated JSON task-file generation for schema version `5`
- ordered `layers` support with `from` -> `to` mappings
- switch-time activation hook through `home.activation = lib.hm.dag.entryAfter [ "writeBoundary" ]`
- flake-level default Home Manager module wiring that injects the packaged runtime automatically
- Home Manager eval tests for normalized task payloads, defaults, ordering, flake-module wiring, activation-block generation, and assertion failures

Not implemented yet:

- optional persistent Linux or Darwin integrations
- array-addressing support in declarative `from` / `to` paths

### Runtime

Implemented:

- task-file loading and serialization for schema version `5`
- ordered layer loading from `inline`, `store_path`, and `runtime_path` sources with strict overlap validation
- ownership-aware projections and merge planning (`declared`, `sealed`, `local`) with strict `bool` vs `int` equality
- ordered semantic operations (`set`, `remove`, `insert`) with safe non-creating `RemoveOp` traversal
- JSON, YAML (`ruamel.yaml`), and TOML (`tomlkit`) round-trip format adapters
- per-`state_dir` exclusive `flock` locking
- git-backed runtime state (`live`, `applied`) preserving full conflict resolution history on `live`
- unstaged hunk-mode Git merge conflict sessions (`ours` = full on-disk files, `theirs` = full task-overridden files, `resolve` worktree with `MERGE_HEAD` intact and index unstaged via `git read-tree HEAD`)
- multi-commit resolution support on `resolve` (`is_ancestor(theirs, resolve)`)
- worktree cleanliness and parse validation before applying resolutions
- `--force` override for accepting committed resolutions that differ from tasks
- CLI subcommands: `apply`, `continue`, `abort`, `status`, `diff`, `check`, `path`, `log` (plus backward-compatible `--task-file` and `--abort` flags)
- comprehensive unit and CLI test suite covering schema, assembly, diff, merge, git state, formats, conflict sessions, multi-commit resolution, `--force`, and CLI commands

Not implemented yet:

- multiple simultaneous conflict sessions in one state repository
- declarative array path support in layer projection
- advanced merge strategies beyond strict object/object layer overlap

## Verification targets

- `nix develop path:. -c python -m pytest runtime/tests -q`
- `nix build path:.#mutable-file-runtime`
- `nix build path:.#test-home-manager-eval`
- `nix build path:.#test-all`
- `nix run path:.#tests`
