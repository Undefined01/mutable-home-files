from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mutable_file_runtime.errors import (
    MutableFileError,
    SessionError,
    missing_pending_task,
)
from mutable_file_runtime.git_state import GitStateRepo
from mutable_file_runtime.reconcile import (
    abort_session,
    check_resolution,
    inspect_status,
    reconcile_documents,
)
from mutable_file_runtime.task_schema import load_task_file


_SUBCOMMANDS = {"apply", "continue", "abort", "status", "diff", "check", "path", "log"}


def default_state_dir() -> Path:
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state) / "mutable-file"
    return Path.home() / ".local" / "state" / "mutable-file"


def _resolve_state_dirs(state_dir: str | None, task_file: str | None) -> list[Path]:
    if task_file is not None:
        loaded = load_task_file(task_file)
        dirs = sorted({Path(doc.state_dir) for doc in loaded.documents})
        return dirs or [Path(state_dir) if state_dir else default_state_dir()]
    if state_dir is not None:
        return [Path(state_dir)]
    return [default_state_dir()]


def _cmd_apply(task_file_path: str, *, force: bool = False) -> int:
    task_file = load_task_file(task_file_path)
    groups = defaultdict(list)
    for document in task_file.documents:
        groups[document.state_dir].append(document)

    for documents in groups.values():
        reconcile_documents(documents, force=force)

    summary = {
        "document_count": len(task_file.documents),
        "targets": [document.target for document in task_file.documents],
        "force": force,
    }
    print(json.dumps(summary))
    return 0


def _cmd_continue(
    state_dir: str | None, task_file_path: str | None, *, force: bool = False
) -> int:
    if task_file_path is not None:
        return _cmd_apply(task_file_path, force=force)

    resolved_dir = Path(state_dir) if state_dir else default_state_dir()
    repo = GitStateRepo(resolved_dir)
    if not repo.pending_task_path.exists():
        raise SessionError(missing_pending_task(resolved_dir))
    return _cmd_apply(str(repo.pending_task_path), force=force)


def _cmd_abort(state_dir: str | None, task_file_path: str | None) -> int:
    dirs = _resolve_state_dirs(state_dir, task_file_path)
    aborted_any = False
    for d in dirs:
        if abort_session(d):
            print(f"Aborted conflict session in {d}")
            aborted_any = True
        else:
            print(f"No active conflict session in {d}")
    return 0 if aborted_any or dirs else 0


def _cmd_status(state_dir: str | None, *, as_json: bool = False) -> int:
    resolved_dir = Path(state_dir) if state_dir else default_state_dir()
    info = inspect_status(resolved_dir)
    if as_json:
        print(json.dumps(info, indent=2))
        return 0

    print(f"State dir : {info['state_dir']}")
    print(f"Session   : {info['session_state']}")
    if info["session_state"] != "none":
        print(f"Worktree  : {info['worktree']}")
        if info["session_id"]:
            print(f"Session ID: {info['session_id']}")
        print(f"Commits   : {info['resolve_commits']}")
        if info["worktree_status"]:
            print("Worktree status:")
            for line in str(info["worktree_status"]).splitlines():
                print(f"  {line}")
    targets = info["managed_targets"]
    if targets:
        print(f"Managed targets ({len(targets)}):")
        for target in targets:
            print(f"  {target}")
    else:
        print("Managed targets: (none)")
    return 0


def _cmd_diff(state_dir: str | None, mode: str) -> int:
    resolved_dir = Path(state_dir) if state_dir else default_state_dir()
    repo = GitStateRepo(resolved_dir)
    output = repo.diff_text(mode)  # type: ignore[arg-type]
    if output:
        sys.stdout.write(output)
    else:
        print(f"No diff to display in {resolved_dir} (session: {repo.session_state()}).")
    return 0


def _cmd_check(
    state_dir: str | None, task_file_path: str | None, *, as_json: bool = False
) -> int:
    if task_file_path is None:
        resolved_dir = Path(state_dir) if state_dir else default_state_dir()
        repo = GitStateRepo(resolved_dir)
        if not repo.pending_task_path.exists():
            raise SessionError(missing_pending_task(resolved_dir))
        task_file_path = str(repo.pending_task_path)

    task_file = load_task_file(task_file_path)
    groups = defaultdict(list)
    for document in task_file.documents:
        groups[document.state_dir].append(document)

    results = [check_resolution(docs) for docs in groups.values()]
    all_ok = all(r.ok for r in results)

    if as_json:
        print(
            json.dumps(
                [
                    {
                        "ok": r.ok,
                        "session_state": r.session_state,
                        "resolve_commits": r.resolve_commits,
                        "mismatches": r.mismatches,
                        "message": r.message,
                    }
                    for r in results
                ],
                indent=2,
            )
        )
    else:
        for r in results:
            print(r.message)
    return 0 if all_ok else 1


def _cmd_path(state_dir: str | None) -> int:
    resolved_dir = Path(state_dir) if state_dir else default_state_dir()
    repo = GitStateRepo(resolved_dir)
    print(repo.resolve_worktree_path)
    return 0


def _cmd_log(state_dir: str | None, branch: str, limit: int) -> int:
    resolved_dir = Path(state_dir) if state_dir else default_state_dir()
    repo = GitStateRepo(resolved_dir)
    output = repo.log_text(branch=branch, limit=limit)
    if output:
        sys.stdout.write(output)
    else:
        print(f"No commits on branch '{branch}' in {resolved_dir}.")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mutable-file-runtime",
        description="Reconcile layered mutable files with Git-backed state and hunk-friendly conflict resolution.",
    )
    subparsers = parser.add_subparsers(dest="command")

    p_apply = subparsers.add_parser(
        "apply", help="Reconcile targets from a task file (or apply committed resolution)."
    )
    p_apply.add_argument("--task-file", required=True, help="Path to schema v5 task JSON.")
    p_apply.add_argument(
        "--force",
        action="store_true",
        help="Accept committed resolve branch even when it differs from tasks.",
    )

    p_continue = subparsers.add_parser(
        "continue", help="Apply a committed conflict resolution using the saved or given task file."
    )
    p_continue.add_argument("--state-dir", default=None, help="Runtime state directory.")
    p_continue.add_argument("--task-file", default=None, help="Optional task JSON override.")
    p_continue.add_argument(
        "--force",
        action="store_true",
        help="Accept committed resolve branch even when it differs from tasks.",
    )

    p_abort = subparsers.add_parser(
        "abort", help="Abort the active conflict merge session and clean up its worktree."
    )
    p_abort.add_argument("--state-dir", default=None, help="Runtime state directory.")
    p_abort.add_argument("--task-file", default=None, help="Optional task JSON to locate state dirs.")

    p_status = subparsers.add_parser(
        "status", help="Show current runtime state and active conflict session status."
    )
    p_status.add_argument("--state-dir", default=None, help="Runtime state directory.")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_diff = subparsers.add_parser(
        "diff", help="Show git diff for the active conflict session."
    )
    p_diff.add_argument("--state-dir", default=None, help="Runtime state directory.")
    p_diff.add_argument(
        "--mode",
        choices=("auto", "working", "ours-theirs", "resolve-ours", "resolve-theirs"),
        default="auto",
        help="Which diff to display (default: auto).",
    )

    p_check = subparsers.add_parser(
        "check", help="Validate committed resolution against rules without writing files."
    )
    p_check.add_argument("--state-dir", default=None, help="Runtime state directory.")
    p_check.add_argument("--task-file", default=None, help="Optional task JSON override.")
    p_check.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_path = subparsers.add_parser(
        "path", help="Print the resolve worktree path (for `cd \"$(mutable-file-runtime path)\"`)."
    )
    p_path.add_argument("--state-dir", default=None, help="Runtime state directory.")

    p_log = subparsers.add_parser(
        "log", help="Show Git history of the runtime state repository."
    )
    p_log.add_argument("--state-dir", default=None, help="Runtime state directory.")
    p_log.add_argument(
        "--branch",
        default="live",
        help="Branch to inspect (default: live; e.g. live, applied, resolve).",
    )
    p_log.add_argument("-n", "--limit", type=int, default=20, help="Max commits to show.")

    return parser


def _parse_legacy_or_subcommand(argv: list[str]) -> argparse.Namespace:
    # Support direct top-level flags for backward compatibility and quick CLI use:
    #   mutable-file-runtime --task-file <path> [--force]
    #   mutable-file-runtime --abort [--state-dir <dir>] [--task-file <path>]
    if argv and argv[0] not in _SUBCOMMANDS and argv[0] not in ("-h", "--help"):
        legacy = argparse.ArgumentParser(prog="mutable-file-runtime")
        legacy.add_argument("--task-file", default=None)
        legacy.add_argument("--state-dir", default=None)
        legacy.add_argument("--force", action="store_true")
        legacy.add_argument("--abort", action="store_true")
        args = legacy.parse_args(argv)
        if args.abort:
            args.command = "abort"
            return args
        if args.task_file is None:
            legacy.error("either a subcommand, --task-file, or --abort is required")
        args.command = "apply"
        return args

    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        raise SystemExit(2)
    return args


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _parse_legacy_or_subcommand(raw_argv)

    try:
        if args.command == "apply":
            return _cmd_apply(args.task_file, force=args.force)
        if args.command == "continue":
            return _cmd_continue(args.state_dir, args.task_file, force=args.force)
        if args.command == "abort":
            return _cmd_abort(args.state_dir, args.task_file)
        if args.command == "status":
            return _cmd_status(args.state_dir, as_json=args.as_json)
        if args.command == "diff":
            return _cmd_diff(args.state_dir, args.mode)
        if args.command == "check":
            return _cmd_check(args.state_dir, args.task_file, as_json=args.as_json)
        if args.command == "path":
            return _cmd_path(args.state_dir)
        if args.command == "log":
            return _cmd_log(args.state_dir, args.branch, args.limit)
    except MutableFileError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
