import importlib.util
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "test-changed.py"
SPEC = importlib.util.spec_from_file_location("test_changed_runner", SCRIPT)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


def git(repo, *args):
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, check=True)


def write(repo, name, content=""):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    for path in ("tests/test_staged.py", "tests/test_edited.py", "tests/test_deleted.py",
                 "tests/test_moves.py", "tests/test_module_123.py", "tests/test_unrelated.py",
                 "tests/test_tier_s_config_validation.py", "openceo-core/module.py",
                 "tests/test_horizon_capture.py", "openceo-core/horizon/capture.py"):
        write(tmp_path, path)
    write(tmp_path, ".gitignore", "tests/test_ignored.py\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    return tmp_path


def test_selects_staged_edited_renamed_new_and_related_files(repo):
    write(repo, "tests/test_staged.py", "# staged")
    git(repo, "add", "tests/test_staged.py")
    git(repo, "mv", "tests/test_moves.py", "tests/test_renamed with spaces.py")
    write(repo, "tests/test_edited.py", "# edited")
    write(repo, "tests/test_new.py")
    write(repo, "tests/test_ignored.py")
    write(repo, "openceo-core/module.py", "# code-only change")
    write(repo, "openceo-core/horizon/capture.py", "# package-qualified test")
    write(repo, runner.PROJECT_CONFIG)
    (repo / "tests/test_deleted.py").unlink()

    assert runner.select_tests(repo, runner.changed_paths(repo, None)) == [
        "tests/test_edited.py", "tests/test_horizon_capture.py", "tests/test_module_123.py", "tests/test_new.py",
        "tests/test_renamed with spaces.py", "tests/test_staged.py",
        "tests/test_tier_s_config_validation.py",
    ]


def test_base_includes_branch_commit_without_including_main_only_changes(repo):
    git(repo, "checkout", "-qb", "feature")
    write(repo, "tests/test_edited.py", "# feature")
    git(repo, "commit", "-qam", "feature change")
    git(repo, "checkout", "-q", "main")
    write(repo, "tests/test_unrelated.py", "# main")
    git(repo, "commit", "-qam", "main change")
    git(repo, "checkout", "-q", "feature")

    assert runner.changed_paths(repo, None) == set()
    assert runner.changed_paths(repo, "main") == {"tests/test_edited.py"}


def test_empty_selection_never_invokes_pytest(repo, monkeypatch, capsys):
    execute = subprocess.run

    def git_only(command, **kwargs):
        assert command[0] == "git"
        return execute(command, **kwargs)

    monkeypatch.setattr(runner, "ROOT", repo)
    monkeypatch.setattr(runner.subprocess, "run", git_only)
    assert runner.main([]) == 0
    assert "Git no seleccionó pruebas" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="2"):
        runner.main(["--base", "missing-ref"])


def test_explicit_node_narrows_file_and_pytest_failure_propagates(repo, monkeypatch):
    monkeypatch.setattr(runner, "ROOT", repo)
    write(repo, "tests/test_edited.py", "# changed")
    monkeypatch.setenv("PYTEST_ADDOPTS", "tests/")

    def fake_pytest(command, *, cwd, env):
        assert command[1:] == [
            "-m", "pytest", "-q", "-m", "not live and not e2e", "--", node,
        ]
        assert cwd == repo
        assert "PYTEST_ADDOPTS" not in env
        return SimpleNamespace(returncode=1)

    node = "tests/test_edited.py::test_something"
    monkeypatch.setattr(runner, "git", lambda *_: b"tests/test_edited.py\0")
    monkeypatch.setattr(runner.subprocess, "run", fake_pytest)
    assert runner.main([node]) == 1
