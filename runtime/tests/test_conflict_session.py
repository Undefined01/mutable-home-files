import json
import subprocess
from pathlib import Path

import pytest

from mutable_file_runtime.formats import get_format
from mutable_file_runtime.git_state import GitStateRepo, target_to_repo_path
from mutable_file_runtime.reconcile import abort_session, check_resolution, reconcile_document
from mutable_file_runtime.task_schema import decode_task_file


def make_document(tmp_path, target=None, **overrides):
    if target is None:
        target = str(tmp_path / "target" / ".config/app/config.json")
    payload = {
        "version": 5,
        "documents": [
            {
                "target": target,
                "format": "json",
                "create": True,
                "mode": "0600",
                "state_dir": str(tmp_path / "state"),
                "ownership": {
                    "default": "declared",
                    "rules": [],
                },
                "layers": [
                    {
                        "name": "defaults",
                        "source": {
                            "kind": "inline",
                            "value": {"app": {"name": "demo"}},
                        },
                        "from": [],
                        "to": [],
                        "required": True,
                    }
                ],
            }
        ],
    }
    payload["documents"][0].update(overrides)
    return decode_task_file(payload).documents[0]


def seed_repo_success(
    document, *, live_text, applied_object, task_text='{"version":5,"documents":[]}\n'
):
    repo = GitStateRepo(Path(document.state_dir))
    repo.ensure_initialized()
    repo.persist_success(
        live_texts={document.target: live_text},
        applied_texts={
            document.target: get_format(document.format).dump_new(applied_object)
        },
        task_text=task_text,
    )
    return repo


def commit_resolve(repo, target, text, message="Resolve mutable-file conflict"):
    repo_path = target_to_repo_path(target)
    file_path = repo.resolve_worktree_path / repo_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(text)
    subprocess.run(
        ["git", "-C", str(repo.resolve_worktree_path), "add", repo_path], check=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo.resolve_worktree_path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            message,
        ],
        check=True,
    )


def test_conflict_session_creates_unstaged_git_merge_with_full_ours_and_theirs(runtime_env):
    target = runtime_env["root"] / "target" / ".config/codex/config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    local_text = (
        "# user comment\n"
        'model = "gpt-5"\n'
        'approval = "on-request"\n'
        "\n"
        '[projects."/home/user/repo"]\n'
        'trust_level = "trusted"\n'
    )
    target.write_text(local_text)

    document = make_document(
        runtime_env["root"],
        target=str(target),
        format="toml",
        ownership={
            "default": "declared",
            "rules": [{"path": ["projects"], "mode": "local"}],
        },
        layers=[
            {
                "name": "defaults",
                "source": {
                    "kind": "inline",
                    "value": {"model": "o3", "approval": "never"},
                },
                "from": [],
                "to": [],
                "required": True,
            }
        ],
    )
    repo = seed_repo_success(
        document,
        live_text='model = "o3"\napproval = "never"\n',
        applied_object={"model": "o3", "approval": "never"},
    )

    with pytest.raises(RuntimeError, match="resolve"):
        reconcile_document(document)

    # ours = exact full local file; theirs = full file overridden by task with comments preserved
    assert repo.read_target_text("ours", document.target) == local_text
    theirs_text = repo.read_target_text("theirs", document.target)
    assert "# user comment" in theirs_text
    assert 'model = "o3"' in theirs_text
    assert 'approval = "never"' in theirs_text
    assert '[projects."/home/user/repo"]' in theirs_text
    assert repo.ref_oid("resolve") == repo.ref_oid("ours")

    # MERGE_HEAD points to theirs
    merge_head = subprocess.run(
        ["git", "-C", str(repo.resolve_worktree_path), "rev-parse", "MERGE_HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert merge_head == repo.ref_oid("theirs")

    # Index is clean (nothing cached/staged), diff is unstaged for hunk mode!
    cached_diff = subprocess.run(
        ["git", "-C", str(repo.resolve_worktree_path), "diff", "--cached"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    unstaged_diff = subprocess.run(
        ["git", "-C", str(repo.resolve_worktree_path), "diff"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert cached_diff == ""
    assert '-model = "gpt-5"' in unstaged_diff
    assert '+model = "o3"' in unstaged_diff
    assert '-approval = "on-request"' in unstaged_diff
    assert '+approval = "never"' in unstaged_diff
    assert '-trust_level' not in unstaged_diff
    assert '+trust_level' not in unstaged_diff
    assert repo.session_state() == "merge_in_progress"


def test_multiple_commits_on_resolve_succeed_after_rejection(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('model = "gpt-5"\napproval = "on-request"\n')

    document = make_document(
        runtime_env["root"],
        target=str(target),
        format="toml",
        layers=[
            {
                "name": "defaults",
                "source": {
                    "kind": "inline",
                    "value": {"model": "o3", "approval": "never"},
                },
                "from": [],
                "to": [],
                "required": True,
            }
        ],
    )
    repo = seed_repo_success(
        document,
        live_text='model = "o3"\napproval = "never"\n',
        applied_object={"model": "o3", "approval": "never"},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    # Commit 1 (merge commit): only fix approval, keep model = "gpt-5"
    commit_resolve(
        repo,
        document.target,
        'model = "gpt-5"\napproval = "never"\n',
        message="Commit 1: accept approval only",
    )
    assert repo.session_state() == "ready"
    assert repo.resolve_commit_count() == 1

    # Rejected because model != "o3"
    with pytest.raises(RuntimeError, match="model"):
        reconcile_document(document)

    # Commit 2 (non-merge follow-up commit): still wrong value
    commit_resolve(
        repo,
        document.target,
        'model = "o4-mini"\napproval = "never"\n',
        message="Commit 2: try o4-mini",
    )
    assert repo.session_state() == "ready"
    assert repo.resolve_commit_count() == 2

    with pytest.raises(RuntimeError, match="model"):
        reconcile_document(document)

    # Commit 3 (another follow-up commit): aligns with task
    commit_resolve(
        repo,
        document.target,
        'model = "o3"\napproval = "never"\n',
        message="Commit 3: align with task",
    )
    assert repo.session_state() == "ready"
    assert repo.resolve_commit_count() == 3

    reconcile_document(document)

    assert get_format("toml").load_text(target.read_text()) == {
        "model": "o3",
        "approval": "never",
    }
    assert repo.session_state() == "none"
    assert repo.ref_oid("ours") is None
    assert repo.ref_oid("theirs") is None
    assert repo.ref_oid("resolve") is None


def test_force_accepts_committed_resolution_differing_from_tasks(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('model = "gpt-5"\napproval = "on-request"\n')

    document = make_document(
        runtime_env["root"],
        target=str(target),
        format="toml",
        layers=[
            {
                "name": "defaults",
                "source": {
                    "kind": "inline",
                    "value": {"model": "o3", "approval": "never"},
                },
                "from": [],
                "to": [],
                "required": True,
            }
        ],
    )
    repo = seed_repo_success(
        document,
        live_text='model = "o3"\napproval = "never"\n',
        applied_object={"model": "o3", "approval": "never"},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    # User keeps model = "gpt-5" and accepts approval = "never"
    commit_resolve(
        repo,
        document.target,
        'model = "gpt-5"\napproval = "never"\n',
        message="Keep gpt-5",
    )

    # Normal apply rejects
    with pytest.raises(RuntimeError, match="--force"):
        reconcile_document(document)

    # --force accepts!
    reconcile_document(document, force=True)

    assert get_format("toml").load_text(target.read_text()) == {
        "model": "gpt-5",
        "approval": "never",
    }
    assert repo.session_state() == "none"

    # Next run with same task (model=o3) does NOT silently clobber gpt-5; it conflicts again
    with pytest.raises(RuntimeError, match="Conflict"):
        reconcile_document(document)


def test_dirty_worktree_is_rejected_until_clean(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"app": {"name": "manual"}}, indent=2) + "\n")
    document = make_document(runtime_env["root"], target=str(target))
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    commit_resolve(repo, document.target, json.dumps({"app": {"name": "demo"}}, indent=2) + "\n")

    # Leave an uncommitted edit in the worktree
    worktree_file = repo.resolve_worktree_path / target_to_repo_path(document.target)
    worktree_file.write_text(json.dumps({"app": {"name": "uncommitted"}}, indent=2) + "\n")

    assert repo.session_state() == "dirty"
    with pytest.raises(RuntimeError, match="uncommitted"):
        reconcile_document(document)


def test_syntax_error_in_resolve_commit_gives_clear_error_and_allows_fix_commit(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"app": {"name": "manual"}}, indent=2) + "\n")
    document = make_document(runtime_env["root"], target=str(target))
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    commit_resolve(repo, document.target, "{ invalid json")
    with pytest.raises(RuntimeError, match="Failed to parse"):
        reconcile_document(document)

    # Fix with a second commit
    commit_resolve(
        repo,
        document.target,
        json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        message="Fix JSON syntax",
    )
    reconcile_document(document)
    assert json.loads(target.read_text()) == {"app": {"name": "demo"}}


def test_git_merge_abort_and_runtime_abort_clean_up_session(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"app": {"name": "manual"}}, indent=2) + "\n")
    document = make_document(runtime_env["root"], target=str(target))
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    # 1. git merge --abort inside worktree
    subprocess.run(
        ["git", "-C", str(repo.resolve_worktree_path), "merge", "--abort"],
        check=True,
    )
    assert repo.session_state() == "aborted"

    # Next reconcile starts a fresh session
    with pytest.raises(RuntimeError, match="Conflict"):
        reconcile_document(document)
    assert repo.session_state() == "merge_in_progress"

    # 2. abort_session cleans everything up
    assert abort_session(document.state_dir) is True
    assert repo.session_state() == "none"
    assert not repo.resolve_worktree_path.exists()
    assert abort_session(document.state_dir) is False


def test_pending_resolution_requires_finish_or_abort(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"app": {"name": "manual"}}, indent=2) + "\n")
    document = make_document(runtime_env["root"], target=str(target))
    seed_repo_success(
        document,
        live_text=json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    with pytest.raises(RuntimeError, match="abort"):
        reconcile_document(document)


def test_pending_resolution_applies_sealed_field_deletion_from_live_document(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"credentials": {"api": {"token": "x"}, "extra": True}}, indent=2)
        + "\n"
    )
    document = make_document(
        runtime_env["root"],
        target=str(target),
        ownership={
            "default": "declared",
            "rules": [{"path": ["credentials"], "mode": "sealed"}],
        },
        layers=[
            {
                "name": "defaults",
                "source": {
                    "kind": "inline",
                    "value": {"credentials": {"api": {"token": "x"}}},
                },
                "from": [],
                "to": [],
                "required": True,
            }
        ],
    )
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"credentials": {"api": {"token": "x"}}}, indent=2) + "\n",
        applied_object={"credentials": {"api": {"token": "x"}}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    assert json.loads(repo.read_target_text("ours", document.target)) == {
        "credentials": {"api": {"token": "x"}, "extra": True}
    }
    assert json.loads(repo.read_target_text("theirs", document.target)) == {
        "credentials": {"api": {"token": "x"}}
    }

    commit_resolve(
        repo,
        document.target,
        json.dumps({"credentials": {"api": {"token": "x"}}}, indent=2) + "\n",
    )

    reconcile_document(document)

    assert json.loads(target.read_text()) == {"credentials": {"api": {"token": "x"}}}
    assert repo.session_state() == "none"


def test_pending_resolution_allows_deleted_managed_subtree(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"service": {"enabled": False}}, indent=2) + "\n")
    document = make_document(
        runtime_env["root"],
        target=str(target),
        layers=[
            {
                "name": "defaults",
                "source": {"kind": "inline", "value": {}},
                "from": [],
                "to": [],
                "required": True,
            }
        ],
    )
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"service": {"enabled": True}}, indent=2) + "\n",
        applied_object={"service": {"enabled": True}},
    )

    with pytest.raises(RuntimeError, match="resolve"):
        reconcile_document(document)

    commit_resolve(repo, document.target, json.dumps({}, indent=2) + "\n")
    reconcile_document(document)

    assert json.loads(target.read_text()) == {}
    assert repo.session_state() == "none"


def test_pending_resolution_preserves_unrelated_local_edits_made_during_session(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('[app]\nname = "manual"\n\n[runtime]\ncache = true # keep\n')
    document = make_document(
        runtime_env["root"],
        target=str(target),
        format="toml",
        ownership={
            "default": "declared",
            "rules": [{"path": ["runtime"], "mode": "local"}],
        },
        layers=[
            {
                "name": "defaults",
                "source": {
                    "kind": "inline",
                    "value": {"app": {"name": "declared"}},
                },
                "from": [],
                "to": [],
                "required": True,
            }
        ],
    )
    repo = seed_repo_success(
        document,
        live_text='[app]\nname = "demo"\n\n[runtime]\ncache = true # keep\n',
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    # Accept theirs in resolve worktree
    theirs_text = repo.read_target_text("theirs", document.target)
    commit_resolve(repo, document.target, theirs_text)

    # Meanwhile, app updates [runtime] (local ownership) on disk!
    target.write_text(
        '[app]\nname = "manual"\n\n[runtime]\ncache = false # keep\nlast_run = 42\n'
    )

    reconcile_document(document)

    rendered = target.read_text()
    assert 'name = "declared"' in rendered
    assert "cache = false # keep" in rendered
    assert "last_run = 42" in rendered


def test_pending_resolution_rejects_changed_local_projection(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"app": {"name": "manual"}}, indent=2) + "\n")
    document = make_document(runtime_env["root"], target=str(target))
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    commit_resolve(
        repo, document.target, json.dumps({"app": {"name": "demo"}}, indent=2) + "\n"
    )
    target.write_text(json.dumps({"app": {"name": "changed-again"}}, indent=2) + "\n")

    with pytest.raises(RuntimeError, match="abort"):
        reconcile_document(document)


def test_check_resolution_reports_ok_and_mismatches(runtime_env):
    target = runtime_env["root"] / "target" / ".config/app/config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"app": {"name": "manual"}}, indent=2) + "\n")
    document = make_document(runtime_env["root"], target=str(target))
    repo = seed_repo_success(
        document,
        live_text=json.dumps({"app": {"name": "demo"}}, indent=2) + "\n",
        applied_object={"app": {"name": "demo"}},
    )

    with pytest.raises(RuntimeError):
        reconcile_document(document)

    commit_resolve(
        repo, document.target, json.dumps({"app": {"name": "manual"}}, indent=2) + "\n"
    )
    res_bad = check_resolution((document,))
    assert not res_bad.ok
    assert document.target in res_bad.mismatches

    commit_resolve(
        repo, document.target, json.dumps({"app": {"name": "demo"}}, indent=2) + "\n"
    )
    res_ok = check_resolution((document,))
    assert res_ok.ok
    assert res_ok.resolve_commits == 2
