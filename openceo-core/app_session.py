"""One Musej session for a local application: a JSON request on stdin, a JSON answer on stdout.

The caller starts it as a child process with this repo's interpreter. The session only thinks
and answers; mode "web" adds web search and reading public pages, and nothing else.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from orchestration.agent_sandbox import plan_agent
from orchestration.engines import ENGINE_SPECS
from orchestration.provider_recovery import transient_provider_error
from orchestration.role_muse import SETTINGS_OVERLAY_RELPATH, RoleProfileError, load_global_settings
from research.runtimes.base import IsolationUnavailable
from research.runtimes.isolation import IsolationPlan

_FLAGS = (
    "--disable-shell", "--disable-write", "--disable-reminders", "--disable-request-user-input",
    "--no-foreign-personal-context", "--no-session-log",
    "-c", 'run.workflow_trigger_mode="off"', "-c", 'run.subagent_delegation_mode="off"',
)
#: Muse keeps its file-reading and account tools whatever the flags say, and it reads text that
#: strangers wrote: a session that reaches for any other tool is stopped before it can use it.
_TOOLS = {"closed": frozenset({"write_todos", "nothing_to_do"}),
          "web": frozenset({"write_todos", "nothing_to_do", "web_search", "web_fetch"})}
_SOURCE = re.compile(r"^Source: (\S+)$", re.MULTILINE)
_FOLDER = "app-session-"
_STALE_SECONDS = 2 * 60 * 60


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["closed", "web"] = "closed"
    prompt: str = Field(min_length=1)
    output_schema: dict[str, Any] = Field(alias="schema")
    timeout_seconds: int = Field(default=900, ge=30, le=1800)


def _private_base() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    return Path(runtime) if runtime and os.path.isdir(runtime) else Path(tempfile.gettempdir())


def _drop_stale(base: Path) -> None:
    """A caller killed with SIGKILL leaves its folder, with the prompt, behind."""
    for folder in base.glob(f"{_FOLDER}*"):
        try:
            if folder.stat().st_uid == os.getuid() and time.time() - folder.stat().st_mtime > _STALE_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def _event(line: str) -> tuple[str, dict[str, Any]]:
    try:
        event = json.loads(line)
    except ValueError:
        return "", {}
    payload = event.get("payload") if isinstance(event, dict) else None
    return (str(event.get("payload_type") or ""), payload) if isinstance(payload, dict) else ("", {})


def _tool_of(kind: str, payload: dict[str, Any]) -> str:
    """The tool a session is about to use, announced before it runs."""
    event = payload.get("event")
    if kind != "task.lifecycle.side_effect_intent" or not isinstance(event, dict):
        return ""
    operation = str(event.get("operation") or "")
    return operation.removeprefix("tool:") if operation.startswith("tool:") else ""


def _is_local_page(kind: str, payload: dict[str, Any]) -> bool:
    """A page served by this host or its network: no stranger's text may send a session there."""
    facts = payload.get("correlation_facts")
    if kind != "tool.result" or not isinstance(facts, dict) or facts.get("tool_name") != "web_fetch":
        return False
    for address in _SOURCE.findall(str(payload.get("text") or ""))[-1:]:
        try:
            found = {item[4][0] for item in socket.getaddrinfo(urlsplit(address).hostname, None)}
            return any(not ipaddress.ip_address(ip.partition("%")[0]).is_global for ip in found)
        except (OSError, ValueError):
            return False
    return False


def session_argv(request: Request, prompt: Path, schema: Path) -> list[str]:
    argv = [*ENGINE_SPECS["muse-code"].command, "--json",
            "--output-schema", str(schema), "--prompt-file", str(prompt), *_FLAGS]
    return argv if request.mode == "web" else [*argv, "--disable-web-tools"]


def _watch(plan: IsolationPlan, request: Request, errors: Path) -> dict[str, Any]:
    """Run the session and follow its events until it ends, runs out of time or is stopped."""
    seen: dict[str, Any] = {"end": {}, "usage": {}, "stopped": "", "late": False}
    with open(errors, "w", encoding="utf-8") as stderr, subprocess.Popen(
            plan.argv, cwd=plan.cwd, env=plan.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=stderr, encoding="utf-8", errors="replace") as process:

        def give_up() -> None:
            seen["late"] = True
            process.kill()

        timer = threading.Timer(request.timeout_seconds, give_up)
        timer.start()
        try:
            for line in process.stdout or ():
                kind, payload = _event(line)
                tool = _tool_of(kind, payload)
                if tool and tool not in _TOOLS[request.mode]:
                    seen["stopped"] = f"it tried to use {tool}"
                    break
                if _is_local_page(kind, payload):
                    seen["stopped"] = "it read a page of this host or its network"
                    break
                if kind.startswith("run.terminal."):
                    seen["end"] = payload
                elif kind == "run.usage":
                    seen["usage"] = payload
        except BaseException:
            process.kill()
            raise
        finally:
            timer.cancel()
        if seen["stopped"]:
            process.kill()
        seen["code"] = process.wait()
    return seen


def run(request: Request) -> dict[str, Any]:
    started = time.monotonic()

    def answer(**fields: Any) -> dict[str, Any]:
        return {**fields, "seconds": round(time.monotonic() - started, 1)}

    base = _private_base()
    _drop_stale(base)
    with tempfile.TemporaryDirectory(prefix=_FOLDER, dir=base) as folder:
        prompt, schema, errors = (Path(folder, name) for name in ("prompt.md", "schema.json", "stderr.txt"))
        prompt.write_text(request.prompt, encoding="utf-8")
        schema.write_text(json.dumps(request.output_schema), encoding="utf-8")
        try:
            settings = {**load_global_settings(Path.home()), "mcpServers": {}}
            plan = plan_agent(argv=session_argv(request, prompt, schema), workspace=folder,
                              base=os.environ, home_profile="muse",
                              home_file_overlays={SETTINGS_OVERLAY_RELPATH: json.dumps(settings)})
            seen = _watch(plan, request, errors)
        except (IsolationUnavailable, RoleProfileError, OSError, ValueError) as exc:
            return answer(ok=False, reason="failed", detail=str(exc)[-500:])
        stderr = errors.read_text(encoding="utf-8", errors="replace").strip()
    spent = {"allowance": seen["usage"].get("allowance"), "models": seen["usage"].get("models")}
    if seen["late"]:
        return answer(ok=False, reason="timeout", detail=f"no answer in {request.timeout_seconds} s", **spent)
    if seen["stopped"]:
        return answer(ok=False, reason="stopped", detail=seen["stopped"], **spent)
    text = str(seen["end"].get("text") or "")
    if seen["code"] or seen["end"].get("terminal") != "completed" or not text.strip():
        error = str(seen["end"].get("error") or stderr or f"musej ended with code {seen['code']}")
        reason = "busy" if transient_provider_error(error) else "failed"
        return answer(ok=False, reason=reason, detail=error[-500:], **spent)
    try:
        result = json.loads(text)
        jsonschema.validate(result, request.output_schema)
    except jsonschema.ValidationError as exc:
        return answer(ok=False, reason="bad_answer", detail=f"{exc.json_path}: {exc.validator}", **spent)
    except ValueError:
        return answer(ok=False, reason="bad_answer", detail="the answer is not JSON", **spent)
    return answer(ok=True, result=result, **spent)


def main() -> int:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        request = Request.model_validate_json(sys.stdin.buffer.read())
        jsonschema.validators.validator_for(request.output_schema).check_schema(request.output_schema)
    except ValidationError as exc:
        # Never the input itself: it is personal data and callers keep this text.
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'request'}: {e['msg']}"
                             for e in exc.errors(include_input=False, include_url=False, include_context=False))
        result = {"ok": False, "reason": "bad_request", "detail": problems[:500], "seconds": 0.0}
    except jsonschema.SchemaError as exc:
        result = {"ok": False, "reason": "bad_request", "detail": f"schema: {exc.message}"[:500], "seconds": 0.0}
    else:
        result = run(request)
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
