from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .assemble import assemble_document
from .diff import diff_documents, format_ops_for_error
from .errors import (
    ConflictError,
    FormatError,
    SessionError,
    conflict_detected,
    local_changed_since_resolve,
    multiple_state_dirs,
    no_active_conflict_session,
    render_verification_failed,
    resolve_mismatches_target_set,
    resolve_mismatches_tasks,
    resolve_parse_failed,
    resolve_worktree_dirty,
    resolve_worktree_merge_in_progress,
    resolved_render_mismatch,
    target_disappeared,
    target_not_found,
)
from .formats import get_format
from .git_state import GitStateRepo, INTERNAL_TASK_PATH, target_to_repo_path
from .merge import merge_documents
from .model import DocumentSpec, MISSING, values_equal
from .projection import materialize_resolved, project_desired, project_local
from .task_schema import serialize_task_documents


@dataclass(frozen=True)
class DocumentRun:
    document: DocumentSpec
    adapter: object
    desired_managed: object
    previous_applied: object
    current_text: str | None
    current_local: object
    current_local_view: object
    merge_result: object


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    session_state: str
    resolve_commits: int
    mismatches: dict[str, str]
    message: str


def _atomic_write(path: Path, text: str, mode: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as handle:
        handle.write(text)
        handle.flush()
        os.fchmod(handle.fileno(), int(mode, 8))
        os.fsync(handle.fileno())
        temp_path = Path(handle.name)
    temp_path.replace(path)


def _load_current_text_and_value(document: DocumentSpec, adapter, previous_live_text: str | None):
    target_path = Path(document.target)
    if target_path.exists():
        current_text = target_path.read_text()
        current_local = adapter.load_text(current_text)
        return current_text, current_local
    if previous_live_text is not None:
        raise SessionError(target_disappeared(target_path))
    if not document.create:
        raise FileNotFoundError(target_not_found(target_path))
    return None, {}


def _normalize_projection(value):
    if value is MISSING:
        return {}
    return value


def _current_target_paths(documents: Sequence[DocumentSpec]) -> set[str]:
    return {target_to_repo_path(document.target) for document in documents}


def _removed_targets(repo: GitStateRepo, documents: Sequence[DocumentSpec]) -> tuple[str, ...]:
    current_paths = _current_target_paths(documents)
    previous_paths = set(repo.list_paths("live")) | set(repo.list_paths("applied"))
    removed = []
    for path in sorted(previous_paths):
        if path == INTERNAL_TASK_PATH:
            continue
        if path not in current_paths:
            removed.append("/" + path)
    return tuple(removed)


def _prepare_run(document: DocumentSpec, repo: GitStateRepo) -> DocumentRun:
    adapter = get_format(document.format)
    desired = assemble_document(document)
    desired_managed = _normalize_projection(project_desired(desired, document.ownership))

    previous_applied_text = repo.read_target_text("applied", document.target)
    previous_live_text = repo.read_target_text("live", document.target)
    previous_applied = (
        adapter.load_text(previous_applied_text)
        if previous_applied_text is not None
        else MISSING
    )
    current_text, current_local = _load_current_text_and_value(
        document, adapter, previous_live_text
    )
    current_local_view = _normalize_projection(
        project_local(current_local, previous_applied, desired_managed, document.ownership)
    )
    merge_result = merge_documents(
        previous_applied=previous_applied,
        previous_desired=previous_applied,
        current_local=current_local,
        current_desired=desired_managed,
        ownership=document.ownership,
    )
    return DocumentRun(
        document=document,
        adapter=adapter,
        desired_managed=desired_managed,
        previous_applied=previous_applied,
        current_text=current_text,
        current_local=current_local,
        current_local_view=current_local_view,
        merge_result=merge_result,
    )


def _render_success(run: DocumentRun) -> str:
    if run.current_text is None:
        rendered = run.adapter.dump_new(run.merge_result.final_document)
    elif not run.merge_result.planned_ops:
        rendered = run.current_text
    else:
        rendered = run.adapter.apply_ops(run.current_text, run.merge_result.planned_ops)

    verified = run.adapter.load_text(rendered)
    if not values_equal(verified, run.merge_result.final_document):
        raise FormatError(render_verification_failed(run.document.target))
    return rendered


def _render_theirs_text(run: DocumentRun) -> str:
    """Render the full expected target file after task overrides are applied to current_local."""
    expected_doc = _normalize_projection(
        materialize_resolved(
            run.current_local,
            run.desired_managed,
            run.previous_applied,
            run.desired_managed,
            run.document.ownership,
        )
    )
    if run.current_text is None:
        rendered = run.adapter.dump_new(expected_doc)
    else:
        ops = diff_documents(run.current_local, expected_doc)
        if not ops:
            rendered = run.current_text
        else:
            rendered = run.adapter.apply_ops(run.current_text, ops)

    verified = run.adapter.load_text(rendered)
    if not values_equal(verified, expected_doc):
        raise FormatError(render_verification_failed(run.document.target))
    return rendered


def _validate_and_render_resolution(
    run: DocumentRun, repo: GitStateRepo, *, force: bool
) -> str:
    resolve_text = repo.read_target_text("resolve", run.document.target)
    if resolve_text is None:
        raise SessionError(resolve_mismatches_target_set(repo.resolve_worktree_path))

    try:
        resolve_doc = run.adapter.load_text(resolve_text)
    except FormatError as exc:
        raise FormatError(
            resolve_parse_failed(run.document.target, str(exc), repo.resolve_worktree_path)
        ) from exc

    ours_text = repo.read_target_text("ours", run.document.target)
    ours_doc = run.adapter.load_text(ours_text) if ours_text is not None else {}
    ours_local_view = _normalize_projection(
        project_local(
            ours_doc,
            run.previous_applied,
            run.desired_managed,
            run.document.ownership,
        )
    )
    if not values_equal(run.current_local_view, ours_local_view):
        raise SessionError(
            local_changed_since_resolve(run.document.target, repo.resolve_worktree_path)
        )

    resolve_managed = _normalize_projection(
        project_local(
            resolve_doc,
            run.previous_applied,
            run.desired_managed,
            run.document.ownership,
        )
    )

    if not force and not values_equal(resolve_managed, run.desired_managed):
        details = format_ops_for_error(
            "resolve",
            "tasks",
            diff_documents(resolve_managed, run.desired_managed),
            resolve_managed,
            run.desired_managed,
        )
        raise SessionError(
            resolve_mismatches_tasks(details, repo.resolve_worktree_path)
        )

    if run.current_text is None:
        rendered = resolve_text
    elif ours_text is not None and run.current_text == ours_text:
        rendered = resolve_text
    else:
        resolution_ops = diff_documents(ours_doc, resolve_doc)
        if not resolution_ops:
            rendered = run.current_text
        else:
            rendered = run.adapter.apply_ops(run.current_text, resolution_ops)

    verified = run.adapter.load_text(rendered)
    verified_managed = _normalize_projection(
        project_local(
            verified,
            run.previous_applied,
            run.desired_managed,
            run.document.ownership,
        )
    )
    if not values_equal(verified_managed, resolve_managed):
        raise FormatError(resolved_render_mismatch(run.document.target))
    return rendered


def reconcile_documents(
    documents: Sequence[DocumentSpec], *, force: bool = False
) -> None:
    documents = tuple(documents)
    if not documents:
        return

    state_dirs = {document.state_dir for document in documents}
    if len(state_dirs) != 1:
        raise ValueError(multiple_state_dirs(state_dirs))

    repo = GitStateRepo(documents[0].state_dir)
    with repo.lock():
        repo.ensure_initialized()

        state = repo.session_state()
        if state == "merge_in_progress":
            raise SessionError(
                resolve_worktree_merge_in_progress(repo.resolve_worktree_path)
            )
        if state == "dirty":
            raise SessionError(
                resolve_worktree_dirty(
                    repo.resolve_worktree_path, repo.worktree_status_porcelain()
                )
            )
        if state == "aborted":
            repo.clear_conflict_session()
            state = "none"

        runs = tuple(_prepare_run(document, repo) for document in documents)
        task_text = serialize_task_documents(documents)
        removed_targets = _removed_targets(repo, documents)

        if state == "ready":
            resolve_paths = set(repo.list_paths("resolve"))
            theirs_paths = set(repo.list_paths("theirs"))
            current_paths = _current_target_paths(documents)
            if resolve_paths != current_paths or theirs_paths != current_paths:
                raise SessionError(
                    resolve_mismatches_target_set(repo.resolve_worktree_path)
                )

            rendered_texts = {
                run.document.target: _validate_and_render_resolution(
                    run, repo, force=force
                )
                for run in runs
            }
            for run in runs:
                _atomic_write(
                    Path(run.document.target),
                    rendered_texts[run.document.target],
                    run.document.mode,
                )

            session_id = repo.session_id_for_ref("ours")
            resolve_oid = repo.ref_oid("resolve")
            repo.persist_success(
                live_texts=rendered_texts,
                applied_texts={
                    run.document.target: run.adapter.dump_new(run.desired_managed)
                    for run in runs
                },
                task_text=task_text,
                removed_targets=removed_targets,
                session_id=session_id,
                live_parent=resolve_oid,
            )
            repo.clear_conflict_session()
            return

        first_conflict = next((run for run in runs if run.merge_result.conflicts), None)
        if first_conflict is not None:
            ours_texts = {
                run.document.target: run.current_text
                for run in runs
                if run.current_text is not None
            }
            theirs_texts = {
                run.document.target: _render_theirs_text(run) for run in runs
            }
            repo.start_conflict_session(
                ours_texts=ours_texts,
                theirs_texts=theirs_texts,
                task_text=task_text,
            )
            conflict_lines: list[str] = []
            for run in runs:
                for conflict in run.merge_result.conflicts:
                    path_str = ".".join(str(s) for s in conflict.path) or "<root>"
                    conflict_lines.append(
                        f"  {run.document.target}: {path_str} — {conflict.reason}"
                    )
            raise ConflictError(
                conflict_detected(
                    worktree=repo.resolve_worktree_path,
                    state_dir=repo.state_dir,
                    target=first_conflict.document.target,
                    num_conflicts=sum(len(run.merge_result.conflicts) for run in runs),
                    conflict_details="\n".join(conflict_lines),
                )
            )

        rendered_texts = {run.document.target: _render_success(run) for run in runs}
        for run in runs:
            _atomic_write(
                Path(run.document.target),
                rendered_texts[run.document.target],
                run.document.mode,
            )
        repo.persist_success(
            live_texts=rendered_texts,
            applied_texts={
                run.document.target: run.adapter.dump_new(run.desired_managed)
                for run in runs
            },
            task_text=task_text,
            removed_targets=removed_targets,
        )
        repo.clear_conflict_session()


def reconcile_document(document: DocumentSpec, *, force: bool = False) -> None:
    reconcile_documents((document,), force=force)


def check_resolution(documents: Sequence[DocumentSpec]) -> CheckResult:
    documents = tuple(documents)
    if not documents:
        return CheckResult(
            ok=True,
            session_state="none",
            resolve_commits=0,
            mismatches={},
            message="No documents to check.",
        )

    state_dirs = {document.state_dir for document in documents}
    if len(state_dirs) != 1:
        raise ValueError(multiple_state_dirs(state_dirs))

    repo = GitStateRepo(documents[0].state_dir)
    with repo.lock():
        state = repo.session_state()
        if state == "none":
            raise SessionError(no_active_conflict_session(repo.state_dir))
        if state == "merge_in_progress":
            raise SessionError(
                resolve_worktree_merge_in_progress(repo.resolve_worktree_path)
            )
        if state == "dirty":
            raise SessionError(
                resolve_worktree_dirty(
                    repo.resolve_worktree_path, repo.worktree_status_porcelain()
                )
            )
        if state == "aborted":
            return CheckResult(
                ok=False,
                session_state="aborted",
                resolve_commits=0,
                mismatches={},
                message="Merge was aborted; run apply to start a fresh reconciliation.",
            )

        runs = tuple(_prepare_run(document, repo) for document in documents)
        resolve_paths = set(repo.list_paths("resolve"))
        theirs_paths = set(repo.list_paths("theirs"))
        current_paths = _current_target_paths(documents)
        if resolve_paths != current_paths or theirs_paths != current_paths:
            raise SessionError(
                resolve_mismatches_target_set(repo.resolve_worktree_path)
            )

        mismatches: dict[str, str] = {}
        for run in runs:
            resolve_text = repo.read_target_text("resolve", run.document.target)
            if resolve_text is None:
                raise SessionError(
                    resolve_mismatches_target_set(repo.resolve_worktree_path)
                )
            try:
                resolve_doc = run.adapter.load_text(resolve_text)
            except FormatError as exc:
                raise FormatError(
                    resolve_parse_failed(
                        run.document.target, str(exc), repo.resolve_worktree_path
                    )
                ) from exc

            ours_text = repo.read_target_text("ours", run.document.target)
            ours_doc = run.adapter.load_text(ours_text) if ours_text is not None else {}
            ours_local_view = _normalize_projection(
                project_local(
                    ours_doc,
                    run.previous_applied,
                    run.desired_managed,
                    run.document.ownership,
                )
            )
            if not values_equal(run.current_local_view, ours_local_view):
                raise SessionError(
                    local_changed_since_resolve(
                        run.document.target, repo.resolve_worktree_path
                    )
                )

            resolve_managed = _normalize_projection(
                project_local(
                    resolve_doc,
                    run.previous_applied,
                    run.desired_managed,
                    run.document.ownership,
                )
            )
            if not values_equal(resolve_managed, run.desired_managed):
                mismatches[run.document.target] = format_ops_for_error(
                    "resolve",
                    "tasks",
                    diff_documents(resolve_managed, run.desired_managed),
                    resolve_managed,
                    run.desired_managed,
                )

        commits = repo.resolve_commit_count()
        if mismatches:
            detail_lines = [f"  {t}: {d}" for t, d in mismatches.items()]
            return CheckResult(
                ok=False,
                session_state="ready",
                resolve_commits=commits,
                mismatches=mismatches,
                message=(
                    "Resolution differs from tasks (commit more fixes, update tasks, "
                    "or use --force):\n" + "\n".join(detail_lines)
                ),
            )
        return CheckResult(
            ok=True,
            session_state="ready",
            resolve_commits=commits,
            mismatches={},
            message=f"Resolution is valid ({commits} commit(s) on resolve) and ready to apply.",
        )


def abort_session(state_dir: str | Path) -> bool:
    repo = GitStateRepo(state_dir)
    with repo.lock():
        return repo.clear_conflict_session()


def inspect_status(state_dir: str | Path) -> dict[str, object]:
    repo = GitStateRepo(state_dir)
    state = repo.session_state()
    managed = [
        "/" + p
        for p in repo.list_paths("applied")
        if p != INTERNAL_TASK_PATH
    ]
    return {
        "state_dir": str(repo.state_dir),
        "repo_dir": str(repo.repo_dir),
        "initialized": repo.exists(),
        "session_state": state,
        "session_id": repo.session_id_for_ref("ours") if state != "none" else None,
        "worktree": str(repo.resolve_worktree_path),
        "resolve_commits": repo.resolve_commit_count() if state != "none" else 0,
        "worktree_status": repo.worktree_status_porcelain() if state != "none" else "",
        "has_pending_task": repo.pending_task_path.exists(),
        "managed_targets": managed,
    }
