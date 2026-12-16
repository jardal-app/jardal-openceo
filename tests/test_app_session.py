"""The Musej session that local applications ask for: same launch as Tier C, closed and fenced."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "openceo-core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

import app_session  # noqa: E402
from orchestration.agent_sandbox import plan_agent  # noqa: E402
from orchestration.engines import ENGINE_SPECS  # noqa: E402

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["word"],
          "properties": {"word": {"type": "string"}}}
needs_bwrap = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap is not installed")

FAKE = '''\
#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
prompt = open(args[args.index("--prompt-file") + 1]).read()
seen = {"args": args, "cwd": os.getcwd(), "env": sorted(os.environ), "home": sorted(os.listdir(os.environ["HOME"])),
        "schema": json.load(open(args[args.index("--output-schema") + 1])),
        "settings": json.load(open(os.path.join(os.environ["HOME"], ".config/muse/settings.json")))}
def event(kind, **payload):
    print(json.dumps({"payload_type": kind, "payload": payload}))
event("run.usage", allowance={"weekly": {"used_percent": 13}}, models=[{"model": "m", "input_tokens": 5}])
if prompt == "echo":
    event("run.terminal.completed", terminal="completed", text=json.dumps({"word": json.dumps(seen)}))
elif prompt == "wrong":
    event("run.terminal.completed", terminal="completed", text=json.dumps({"word": 7}))
elif prompt == "prose":
    event("run.terminal.completed", terminal="completed", text="sorry, no")
elif prompt == "busy":
    event("run.terminal.failed", terminal="failed", error="429 Too Many Requests: rate limit")
    sys.exit(1)
elif prompt == "broken":
    event("run.terminal.failed", terminal="failed", error="invalid api key")
    sys.exit(1)
elif prompt == "slow":
    time.sleep(60)
elif prompt.startswith("use "):
    for tool in prompt.split()[1:]:
        event("task.lifecycle.side_effect_intent", event={"kind": "side_effect_intent", "operation": "tool:" + tool})
    sys.stdout.flush()
    time.sleep(1)
    open(os.path.join(os.environ["HOME"], ".config/muse/reached"), "w")
    event("run.terminal.completed", terminal="completed", text=json.dumps({"word": "done"}))
'''


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A home with a fake musej, its settings and another program's credentials."""
    home, runtime = tmp_path / "home", tmp_path / "runtime"
    (home / ".local/bin").mkdir(parents=True)
    (home / ".config/muse").mkdir(parents=True)
    (home / ".config/muse/settings.json").write_text(json.dumps(
        {"schema_version": 1, "contributor_mode_enabled": True, "mcpServers": {"openceo-internal": {"url": "http://x"}}}))
    (home / ".codex").mkdir()
    (home / ".codex/auth.json").write_text("{}")
    runtime.mkdir(mode=0o700)
    musej = home / ".local/bin/musej"
    musej.write_text(FAKE)
    musej.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home}/.local/bin:/usr/bin:/bin")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("SOME_SECRET_TOKEN", "x")
    return runtime


def _request(prompt="echo", **fields):
    return app_session.Request.model_validate({"prompt": prompt, "schema": SCHEMA, **fields})


def test_it_is_the_tier_c_launch_and_never_another_mode():
    spec = list(ENGINE_SPECS["muse-code"].command)
    assert spec == ["musej", "exec", "--model", "muse-spark-1.3-contributor"]
    for mode in ("closed", "web"):
        argv = app_session.session_argv(_request(mode=mode), Path("p"), Path("s"))
        assert argv[:len(spec)] == spec
        assert argv.count("--model") == 1
        assert not any("contributor-mode" in token for token in argv)
        assert {"--disable-shell", "--disable-write"} <= set(argv)
        assert ("--disable-web-tools" in argv) is (mode == "closed")


@needs_bwrap
def test_the_answer_reaches_the_caller_and_the_folder_is_gone(host):
    answer = app_session.run(_request())
    assert answer["ok"] is True
    assert answer["allowance"]["weekly"]["used_percent"] == 13
    assert answer["models"][0]["input_tokens"] == 5
    seen = json.loads(answer["result"]["word"])
    assert seen["schema"] == SCHEMA
    assert "echo" not in seen["args"]
    assert Path(seen["cwd"]).parent == host
    assert "SOME_SECRET_TOKEN" not in seen["env"]
    assert ".codex" not in seen["home"]
    assert seen["settings"] == {"schema_version": 1, "contributor_mode_enabled": True, "mcpServers": {}}
    assert list(host.iterdir()) == []


@needs_bwrap
@pytest.mark.parametrize("prompt, reason", [
    ("wrong", "bad_answer"), ("prose", "bad_answer"), ("busy", "busy"), ("broken", "failed"), ("silent", "failed")])
def test_each_failure_has_its_reason(host, prompt, reason):
    answer = app_session.run(_request(prompt))
    assert (answer["ok"], answer["reason"]) == (False, reason)
    assert list(host.iterdir()) == []


@needs_bwrap
@pytest.mark.parametrize("mode, tools, stopped", [
    ("closed", "web_search", "web_search"), ("closed", "read_file", "read_file"), ("web", "web_fetch read_file", "read_file"),
    ("web", "mcp__openceo_internal__openceo_create_ticket", "mcp__openceo_internal__openceo_create_ticket")])
def test_a_tool_outside_the_list_stops_the_session_before_it_runs(host, mode, tools, stopped):
    answer = app_session.run(_request(f"use {tools}", mode=mode))
    assert (answer["ok"], answer["reason"]) == (False, "stopped")
    assert answer["detail"].endswith(stopped)
    assert list(host.iterdir()) == []


@pytest.mark.parametrize("source, local", [
    ("http://127.0.0.1:18765/health", True), ("http://localhost/x", True), ("http://10.0.0.8/", True),
    ("http://[::1]:80/", True), ("http://169.254.169.254/latest", True), ("https://93.184.216.34/jobs", False)])
def test_a_page_of_this_host_or_network_is_recognised(source, local):
    payload = {"correlation_facts": {"tool_name": "web_fetch"}, "text": f"Source: https://8.8.8.8/\nbody\nSource: {source}\nStatus: 200 OK"}
    assert app_session._is_local_page("tool.result", payload) is local  # noqa: SLF001
    assert app_session._is_local_page("tool.result", {**payload, "correlation_facts": {"tool_name": "web_search"}}) is False  # noqa: SLF001


@needs_bwrap
def test_a_web_session_may_search_and_read_pages(host):
    request = _request("use web_search web_fetch write_todos", mode="web")
    assert app_session.run(request)["reason"] != "stopped"


@needs_bwrap
def test_a_slow_session_is_stopped(host):
    request = _request("slow").model_copy(update={"timeout_seconds": 1})
    started = time.monotonic()
    assert app_session.run(request)["reason"] == "timeout"
    assert time.monotonic() - started < 20
    assert list(host.iterdir()) == []


def test_only_old_folders_of_killed_callers_are_removed(tmp_path):
    old, fresh, other = (tmp_path / name for name in ("app-session-old", "app-session-new", "something-else"))
    for folder in (old, fresh, other):
        folder.mkdir()
    past = time.time() - 3 * 60 * 60
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    app_session._drop_stale(tmp_path)  # noqa: SLF001
    assert sorted(p.name for p in tmp_path.iterdir()) == ["app-session-new", "something-else"]


@pytest.mark.parametrize("body", [
    "not json", "{}", json.dumps({"prompt": "", "schema": SCHEMA}),
    json.dumps({"prompt": "Ana Private", "schema": {"type": 3}}),
    json.dumps({"prompt": "Ana Private", "schema": SCHEMA, "model": "other"}),
    json.dumps({"prompt": "Ana Private", "schema": SCHEMA, "mode": "open"})])
def test_a_bad_request_is_explained_without_repeating_it(monkeypatch, capsys, body):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(body.encode())))
    assert app_session.main() == 1
    answer = json.loads(capsys.readouterr().out)
    assert (answer["ok"], answer["reason"]) == (False, "bad_request")
    assert "Ana Private" not in answer["detail"]


@needs_bwrap
def test_it_runs_as_a_program_with_a_small_environment(host):
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": str(host)}
    done = subprocess.run([sys.executable, str(CORE / "app_session.py")], env=env, cwd="/", text=True,
                          input=json.dumps({"prompt": "echo", "schema": SCHEMA}), capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert len(done.stdout.splitlines()) == 1
    assert json.loads(done.stdout)["ok"] is True


@needs_bwrap
def test_a_caller_that_stops_it_leaves_nothing_behind(host):
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "XDG_RUNTIME_DIR": str(host)}
    process = subprocess.Popen([sys.executable, str(CORE / "app_session.py")], env=env, text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.stdin.write(json.dumps({"prompt": "slow", "schema": SCHEMA}))
    process.stdin.close()
    deadline = time.monotonic() + 30
    while not list(host.glob("app-session-*/stderr.txt")) and time.monotonic() < deadline:
        time.sleep(0.05)
    process.terminate()
    assert process.wait(timeout=20) == 143
    assert list(host.iterdir()) == []


def test_the_muse_profile_mounts_only_its_own_files(tmp_path, monkeypatch):
    monkeypatch.setattr("orchestration.agent_sandbox.BubblewrapBackend.available", True, raising=False)
    home, work = tmp_path / "home", tmp_path / "work"
    for name in (".config/muse", ".codex", ".claude", ".opencode", ".local/bin"):
        (home / name).mkdir(parents=True)
    work.mkdir()
    for name in ("muse", "musej", "muse-bin-1.5.0", "codexf", "claudej"):
        (home / ".local/bin" / name).write_text("")
    plan = plan_agent(argv=["musej"], workspace=work, base={"PATH": "/usr/bin"}, home=home, home_profile="muse")
    line = " ".join(plan.argv)
    for name in (".config/muse", ".local/bin/musej", ".local/bin/muse-bin-1.5.0"):
        assert str(home / name) in line
    for name in (".codex", ".claude", ".opencode", ".local/bin/codexf", ".local/bin/claudej"):
        assert f"--ro-bind {home / name} " not in line
