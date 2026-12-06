import json
import subprocess

from mutable_file_runtime.git_state import GitStateRepo, INTERNAL_TASK_PATH


def test_repo_initializes_live_and_applied_heads(runtime_env):
    repo = GitStateRepo(runtime_env["state_dir"])

    repo.ensure_initialized()

    live_head = repo.ref_oid("live")
    applied_head = repo.ref_oid("applied")
    assert live_head is not None
    assert applied_head == live_head
    assert repo.list_paths("live") == ()
    assert repo.list_paths("applied") == ()
    assert repo.session_state() == "none"


def test_repo_persists_live_and_applied_trees(runtime_env):
    repo = GitStateRepo(runtime_env["state_dir"])
    target = "/home/tester/.config/app/config.json"
    raw_text = '{"app":{"name":"demo"}}\n'
    applied_text = json.dumps({"app": {"name": "demo"}}, indent=2) + "\n"
    task_text = json.dumps({"version": 5, "documents": []}, indent=2) + "\n"

    repo.ensure_initialized()
    live_commit, applied_commit = repo.persist_success(
        live_texts={target: raw_text},
        applied_texts={target: applied_text},
        task_text=task_text,
    )

    assert repo.ref_oid("live") == live_commit
    assert repo.ref_oid("applied") == applied_commit
    assert repo.read_target_text("live", target) == raw_text
    assert repo.read_target_text("applied", target) == applied_text
    assert repo.read_internal_text("applied", INTERNAL_TASK_PATH) == task_text
    assert repo.list_paths("live") == ("home/tester/.config/app/config.json",)
    assert repo.list_paths("applied") == (
        ".mutable-file/task.json",
        "home/tester/.config/app/config.json",
    )


def test_conflict_session_creates_unstaged_merge_and_preserves_live_trace(runtime_env):
    repo = GitStateRepo(runtime_env["state_dir"])
    target = "/home/tester/.config/app/config.toml"
    initial_live = 'model = "o3"\napproval = "never"\n'
    ours_text = 'model = "gpt-5"\napproval = "on-request"\n'
    theirs_text = 'model = "o3"\napproval = "never"\n'
    task_text = json.dumps({"version": 5, "documents": []}, indent=2) + "\n"

    repo.ensure_initialized()
    repo.persist_success(
        live_texts={target: initial_live},
        applied_texts={target: initial_live},
        task_text=task_text,
    )
    live_before = repo.ref_oid("live")
    applied_before = repo.ref_oid("applied")

    session_id = repo.start_conflict_session(
        ours_texts={target: ours_text},
        theirs_texts={target: theirs_text},
        task_text=task_text,
    )

    # live and applied must NOT move when conflict starts
    assert repo.ref_oid("live") == live_before
    assert repo.ref_oid("applied") == applied_before
    assert repo.session_id_for_ref("ours") == session_id
    assert repo.session_id_for_ref("theirs") == session_id
    assert repo.session_state() == "merge_in_progress"
    assert repo.pending_task_path.read_text() == task_text

    # Nothing staged (cached), diffs are unstaged in working tree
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

    # Commit the merge in worktree
    subprocess.run(
        ["git", "-C", str(repo.resolve_worktree_path), "add", "."], check=True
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
            "-m",
            "Resolve merge",
        ],
        check=True,
    )
    assert repo.session_state() == "ready"
    assert repo.resolve_commit_count() == 1

    resolve_oid = repo.ref_oid("resolve")
    live_commit, _ = repo.persist_success(
        live_texts={target: theirs_text},
        applied_texts={target: theirs_text},
        task_text=task_text,
        session_id=session_id,
        live_parent=resolve_oid,
    )
    repo.clear_conflict_session()

    # Full trace preserved in live history
    assert repo.is_ancestor(live_before, live_commit)
    assert repo.is_ancestor(resolve_oid, live_commit)
    assert repo.session_state() == "none"
    assert not repo.pending_task_path.exists()
