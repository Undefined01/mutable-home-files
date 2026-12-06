import json
import subprocess
from pathlib import Path

from mutable_file_runtime.git_state import GitStateRepo, target_to_repo_path
from mutable_file_runtime.main import main


def _write_task_file(root: Path, target: Path, state_dir: Path, value: dict) -> Path:
    task_path = root / "task.json"
    payload = {
        "version": 5,
        "documents": [
            {
                "target": str(target),
                "format": "toml",
                "create": True,
                "mode": "0600",
                "state_dir": str(state_dir),
                "ownership": {
                    "default": "declared",
                    "rules": [{"path": ["projects"], "mode": "local"}],
                },
                "layers": [
                    {
                        "name": "defaults",
                        "source": {"kind": "inline", "value": value},
                        "from": [],
                        "to": [],
                        "required": True,
                    }
                ],
            }
        ],
    }
    task_path.write_text(json.dumps(payload, indent=2) + "\n")
    return task_path


def _commit_worktree(worktree: Path, rel_path: str, content: str, msg: str) -> None:
    file_path = worktree / rel_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content)
    subprocess.run(["git", "-C", str(worktree), "add", rel_path], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(worktree),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            msg,
        ],
        check=True,
    )


def test_cli_full_conflict_continue_force_and_subcommands(runtime_env, capsys):
    root = runtime_env["root"]
    state_dir = runtime_env["state_dir"]
    target = root / "target" / ".config/codex/config.toml"
    task_file = _write_task_file(
        root, target, state_dir, {"model": "o3", "approval": "never"}
    )

    # 1. Backward-compatible --task-file initial apply
    assert main(["--task-file", str(task_file)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["document_count"] == 1

    # 2. Simulate codex editing config.toml locally
    target.write_text(
        'model = "gpt-5"\napproval = "on-request"\n\n[projects."/a"]\ntrust = true\n'
    )

    # 3. apply detects conflict and returns exit code 1
    assert main(["apply", "--task-file", str(task_file)]) == 1
    err = capsys.readouterr().err
    assert "Conflict detected" in err

    # 4. status --json reports merge_in_progress
    assert main(["status", "--state-dir", str(state_dir), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["session_state"] == "merge_in_progress"
    assert status["has_pending_task"] is True

    # 5. path prints resolve worktree
    assert main(["path", "--state-dir", str(state_dir)]) == 0
    worktree = Path(capsys.readouterr().out.strip())
    assert worktree == state_dir / "resolve"

    # 6. diff shows unstaged ours -> theirs changes
    assert main(["diff", "--state-dir", str(state_dir)]) == 0
    diff_out = capsys.readouterr().out
    assert '-model = "gpt-5"' in diff_out
    assert '+model = "o3"' in diff_out

    # 7. User commits keeping model = "gpt-5" and accepting approval = "never"
    rel = target_to_repo_path(str(target))
    _commit_worktree(
        worktree,
        rel,
        'model = "gpt-5"\napproval = "never"\n\n[projects."/a"]\ntrust = true\n',
        "Keep gpt-5",
    )

    # 8. check fails (exit 1) because model differs from tasks
    assert main(["check", "--state-dir", str(state_dir)]) == 1
    check_out = capsys.readouterr().out
    assert "model" in check_out

    # 9. continue without --force fails (exit 1)
    assert main(["continue", "--state-dir", str(state_dir)]) == 1
    capsys.readouterr()

    # 10. continue --force succeeds (exit 0) and writes user's choice!
    assert main(["continue", "--state-dir", str(state_dir), "--force"]) == 0
    cont_out = json.loads(capsys.readouterr().out)
    assert cont_out["force"] is True
    assert 'model = "gpt-5"' in target.read_text()
    assert 'approval = "never"' in target.read_text()
    assert '[projects."/a"]' in target.read_text()

    # 11. log shows preserved conflict trace on live branch
    assert main(["log", "--state-dir", str(state_dir), "--branch", "live"]) == 0
    log_out = capsys.readouterr().out
    assert "Keep gpt-5" in log_out
    assert "Apply resolved state" in log_out


def test_cli_abort_flags_and_subcommand(runtime_env, capsys):
    root = runtime_env["root"]
    state_dir = runtime_env["state_dir"]
    target = root / "target" / ".config/app/config.toml"
    task_file = _write_task_file(root, target, state_dir, {"model": "o3"})

    assert main(["--task-file", str(task_file)]) == 0
    capsys.readouterr()

    target.write_text('model = "gpt-5"\n')
    assert main(["--task-file", str(task_file)]) == 1
    capsys.readouterr()

    repo = GitStateRepo(state_dir)
    assert repo.session_state() == "merge_in_progress"

    # Legacy --abort flag works
    assert main(["--abort", "--state-dir", str(state_dir)]) == 0
    assert "Aborted" in capsys.readouterr().out
    assert repo.session_state() == "none"

    # Trigger again and test `abort` subcommand with --task-file
    assert main(["--task-file", str(task_file)]) == 1
    capsys.readouterr()
    assert main(["abort", "--task-file", str(task_file)]) == 0
    assert "Aborted" in capsys.readouterr().out
    assert repo.session_state() == "none"
