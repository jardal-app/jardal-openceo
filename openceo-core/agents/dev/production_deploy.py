"""Post-merge production step (TASK-2026-00415).

Publish the base, apply the project's deployment and verify the live SHA.
The callers persist a checkpoint so a pending delivery can resume after
the merge without executing the development session again.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

DEPLOY_MODES = ("none", "self", "command")
DEPLOY_REQUIRED_TAG = "deploy-required"

DEFAULT_DEPLOY: dict[str, Any] = {
    "mode": "none",
    "cmd": "",
    "verify_cmd": "",
    "timeout_minutes": 10,
}

Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass
class ProductionReceipt:
    """One-line outcome of the production step (goes to close summaries)."""

    ok: bool
    pushed: bool
    sha: str
    mode: str
    detail: str

    @property
    def summary(self) -> str:
        return self.detail[:200]


def normalize_deploy(raw: Any) -> dict[str, Any]:
    """Fail-closed ``dev.deploy`` plan: unknown shapes become ``none``."""
    plan = dict(DEFAULT_DEPLOY)
    if not isinstance(raw, Mapping):
        return plan
    mode = raw.get("mode", "none")
    plan["mode"] = mode if mode in DEPLOY_MODES else "none"
    cmd = raw.get("cmd", "")
    plan["cmd"] = cmd if isinstance(cmd, str) else ""
    verify_cmd = raw.get("verify_cmd")
    plan["verify_cmd"] = verify_cmd if isinstance(verify_cmd, str) else ""
    timeout = raw.get("timeout_minutes", 10)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        timeout = 10
    plan["timeout_minutes"] = timeout
    return plan


def validate_deploy_config(dev_cfg: Mapping[str, Any] | None) -> list[str]:
    """Human-readable errors for ``dev.deploy``; ``[]`` when valid/absent."""
    raw = (dev_cfg or {}).get("deploy")
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return ["dev.deploy must be a mapping {mode, cmd, timeout_minutes}"]
    errors: list[str] = []
    mode = raw.get("mode", "none")
    if mode not in DEPLOY_MODES:
        errors.append("dev.deploy.mode must be one of none, self, command")
    cmd = raw.get("cmd", "")
    if cmd is not None and not isinstance(cmd, str):
        errors.append("dev.deploy.cmd must be a string")
    elif mode == "command" and not str(cmd or "").strip():
        errors.append("dev.deploy.cmd is required when mode is command")
    elif isinstance(cmd, str) and len(cmd) > 512:
        errors.append("dev.deploy.cmd runs at most 512 characters")
    verify_cmd = raw.get("verify_cmd", "")
    if not isinstance(verify_cmd, str) or len(verify_cmd) > 512:
        errors.append("dev.deploy.verify_cmd must be a command of at most 512 characters")
    elif mode in ("command", "self") and not verify_cmd.strip():
        errors.append("dev.deploy.verify_cmd is required for a production target")
    elif mode in ("command", "self") and "{sha}" not in verify_cmd:
        errors.append("dev.deploy.verify_cmd must receive the published revision via {sha}")
    if mode in ("command", "self") and (dev_cfg or {}).get("auto_merge") is False:
        errors.append("dev.deploy with a production target requires dev.auto_merge")
    timeout = raw.get("timeout_minutes")
    if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, int)
            or timeout <= 0):
        errors.append("dev.deploy.timeout_minutes must be a positive integer")
    return errors


def deployment_problem(
    deploy: Mapping[str, Any] | None, tags: list[str] | None, auto_merge: bool,
) -> str:
    if DEPLOY_REQUIRED_TAG not in (tags or []):
        return ""
    if normalize_deploy(deploy)["mode"] == "none":
        return "deploy-required needs dev.deploy.mode command or self and a live verifier"
    if not auto_merge:
        return "deploy-required needs a delivery to the base branch (dev.auto_merge=true)"
    return ""


def production_wait(attempts: int, detail: str) -> tuple[str, datetime | None]:
    if attempts <= 3:
        due = datetime.now(timezone.utc) + timedelta(minutes=(2, 5, 15)[attempts - 1])
        return f"scheduled_wait: {detail}", due
    return detail, None


def _default_run(cmd: Any, *, shell: bool, cwd: Path, timeout: int,
                 ) -> subprocess.CompletedProcess[str]:
    if shell:
        return subprocess.run(
            cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=timeout, text=True,
            errors="replace")
    return subprocess.run(
        cmd, shell=False, cwd=cwd, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, timeout=timeout, text=True,
        errors="replace")


def _tail(text: str, limit: int = 160) -> str:
    flat = " ".join(str(text or "").split())
    return flat[-limit:] if len(flat) > limit else flat


def run_production_step(
    repo: Path | str,
    base_branch: str,
    deploy: Mapping[str, Any] | None,
    run: Runner | None = None,
    *,
    expected_sha: str = "",
    require_target: bool = False,
) -> ProductionReceipt:
    """Publish ``base_branch`` and apply the deploy mode. Never raises."""
    do_run = run or _default_run
    try:
        return _run_production_step(Path(repo), base_branch, deploy, do_run,
                                    expected_sha, require_target)
    except Exception as exc:  # noqa: BLE001 - the close must survive this step
        return ProductionReceipt(
            ok=False, pushed=False, sha="unknown", mode="none",
            detail=f"production_pending: production step crashed "
                   f"({_tail(f'{type(exc).__name__}: {exc}')}); the merge is "
                   f"safe locally")


def _run_production_step(
    repo: Path,
    base_branch: str,
    deploy: Mapping[str, Any] | None,
    do_run: Runner,
    expected_sha: str,
    require_target: bool,
) -> ProductionReceipt:
    plan = normalize_deploy(deploy)
    mode = str(plan["mode"])
    if require_target and mode == "none":
        return ProductionReceipt(
            ok=False, pushed=False, sha="unknown", mode=mode,
            detail="production_pending: the deployment target is missing from dev.deploy")
    head = do_run(["git", "rev-parse", f"refs/heads/{base_branch}"], shell=False, cwd=repo,
                  timeout=60)
    sha = head.stdout.strip() if head.returncode == 0 else "unknown"
    short = sha[:12] if sha != "unknown" else "unknown"
    if expected_sha and (sha == "unknown" or do_run(
        ["git", "merge-base", "--is-ancestor", expected_sha, sha],
        shell=False, cwd=repo, timeout=60,
    ).returncode != 0):
        return ProductionReceipt(
            ok=False, pushed=False, sha=sha, mode=mode,
            detail=f"production_pending: merged commit {expected_sha[:12]} is absent from {base_branch}")
    errors = validate_deploy_config({"deploy": plan})
    if errors:
        return ProductionReceipt(
            ok=False, pushed=False, sha=sha, mode=mode,
            detail=f"production_pending: {errors[0]}")
    origin = do_run(["git", "remote", "get-url", "origin"], shell=False,
                    cwd=repo, timeout=60)
    if origin.returncode != 0:
        return ProductionReceipt(
            ok=mode == "none", pushed=False, sha=sha, mode=mode,
            detail=(f"merged {base_branch}@{short} locally; no origin remote"
                    if mode == "none" else "production_pending: no origin remote"))
    ahead_out = do_run(
        ["git", "rev-list", "--count", f"origin/{base_branch}..{base_branch}"],
        shell=False, cwd=repo, timeout=60)
    try:
        ahead = int(ahead_out.stdout.strip())
    except ValueError:
        ahead = -1
    pushed = False
    if ahead != 0:
        push = do_run(["git", "push", "origin", base_branch], shell=False,
                      cwd=repo, timeout=300)
        if push.returncode != 0:
            pull = do_run(["git", "pull", "--ff-only", "origin", base_branch],
                          shell=False, cwd=repo, timeout=300)
            if pull.returncode == 0:
                push = do_run(["git", "push", "origin", base_branch],
                              shell=False, cwd=repo, timeout=300)
        if push.returncode != 0:
            return ProductionReceipt(
                ok=False, pushed=False, sha=sha, mode=mode,
                detail=f"production_pending: push to origin/{base_branch} "
                       f"failed ({_tail(push.stderr)}); the merge is safe "
                       f"locally and the next close retries the push")
        pushed = True
    where = (f"pushed {base_branch}@{short}" if pushed
             else f"{base_branch}@{short} already published")
    deployed_sha = do_run(["git", "rev-parse", f"refs/heads/{base_branch}"],
                          shell=False, cwd=repo, timeout=60) if pushed else head
    if deployed_sha.returncode == 0:
        sha = deployed_sha.stdout.strip()
    if mode != "none" and (deployed_sha.returncode != 0
                           or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha)):
        return ProductionReceipt(
            ok=False, pushed=pushed, sha=sha, mode=mode,
            detail=f"production_pending: cannot resolve the published Git revision; {where}")
    if mode == "command":
        try:
            done = do_run(plan["cmd"].replace("{sha}", sha), shell=True, cwd=repo,
                          timeout=int(plan["timeout_minutes"]) * 60)
        except subprocess.TimeoutExpired:
            return ProductionReceipt(
                ok=False, pushed=pushed, sha=sha, mode=mode,
                detail=f"production_pending: deploy cmd timed out after "
                       f"{plan['timeout_minutes']} min; {where}")
        if done.returncode != 0:
            return ProductionReceipt(
                ok=False, pushed=pushed, sha=sha, mode=mode,
                detail=f"production_pending: deploy cmd failed "
                       f"(rc={done.returncode}: {_tail(done.stdout)}); {where}")
    if mode != "none":
        try:
            verified = do_run(plan["verify_cmd"].replace("{sha}", sha), shell=True,
                              cwd=repo, timeout=int(plan["timeout_minutes"]) * 60)
        except subprocess.TimeoutExpired:
            return ProductionReceipt(
                ok=False, pushed=pushed, sha=sha, mode=mode,
                detail=f"production_pending: live verification timed out; {where}")
        if verified.returncode != 0:
            return ProductionReceipt(
                ok=False, pushed=pushed, sha=sha, mode=mode,
                detail=f"production_pending: live verification failed (rc={verified.returncode}); {where}")
        return ProductionReceipt(
            ok=True, pushed=pushed, sha=sha, mode=mode,
            detail=f"{where}; verified live revision {sha[:12]}")
    return ProductionReceipt(
        ok=True, pushed=pushed, sha=sha, mode=mode,
        detail=f"{where}; no production target configured")
