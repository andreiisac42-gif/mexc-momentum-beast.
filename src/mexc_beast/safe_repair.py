"""Isolated AI-assisted repair candidate generation; never edits the active worktree."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

from mexc_beast.ai_model import request_chat

_ALLOWED_PREFIXES = ("src/mexc_beast/", "tests/", "docs/")
_DIFF_PATH = re.compile(r"^(?:\+\+\+|---) [ab]/([^\s]+)")


class RepairError(RuntimeError):
    pass


def _run(command, cwd, timeout=900, env=None):
    return subprocess.run(command, cwd=cwd, text=True, capture_output=True,
                          timeout=timeout, check=False, env=env)


def _validate_patch_scope(patch):
    paths = []
    for line in patch.splitlines():
        match = _DIFF_PATH.match(line)
        if match:
            path = match.group(1)
            if path == "/dev/null":
                continue
            if path.startswith("/") or ".." in Path(path).parts:
                raise RepairError("Patch contains an unsafe path")
            if not path.startswith(_ALLOWED_PREFIXES):
                raise RepairError("Patch touches a protected path")
            paths.append(path)
    if not paths:
        raise RepairError("Model did not return a unified diff")
    return sorted(set(paths))


def prepare_repair_candidate(failure_log: str, *, repository: str = ".",
                             model_request=request_chat) -> dict:
    """Generate a patch in a detached temporary worktree and run the full tests.

    A passing patch is returned as a review artifact only. It is never copied
    into the user's checkout, committed, merged, or deployed automatically.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RepairError("AI patch execution is restricted to an ephemeral GitHub Actions runner")
    if not isinstance(failure_log, str) or not failure_log.strip():
        raise RepairError("A non-empty failure log is required")
    if len(failure_log) > 20000:
        raise RepairError("Failure log exceeds 20 KB")
    root = Path(repository).resolve()
    status = _run(["git", "status", "--porcelain"], root, timeout=30)
    head = _run(["git", "rev-parse", "HEAD"], root, timeout=30)
    if status.returncode or status.stdout.strip() or head.returncode:
        raise RepairError("Repository must be a clean Git worktree")
    prompt = [
        {"role": "system", "content": (
            "You are a senior Python repair engineer. Return ONLY a unified git diff. "
            "Make the smallest fix for the supplied failing tests. Do not alter risk limits, "
            "exchange endpoints, credential handling, CI permissions, or trading safety gates. "
            "Do not add dependencies. Include regression tests. Never claim tests passed."
        )},
        {"role": "user", "content": failure_log},
    ]
    patch = model_request(prompt, json_mode=False)
    if not isinstance(patch, str) or len(patch) > 50000:
        raise RepairError("Model patch is empty or exceeds 50 KB")
    paths = _validate_patch_scope(patch)
    with tempfile.TemporaryDirectory(prefix="beast-ai-repair-") as folder:
        worktree = Path(folder) / "worktree"
        added = _run(["git", "worktree", "add", "--detach", str(worktree), "HEAD"], root, 60)
        if added.returncode:
            raise RepairError("Could not create isolated repair worktree")
        try:
            patch_file = Path(folder) / "candidate.patch"
            patch_file.write_text(patch, encoding="utf-8")
            check = _run(["git", "apply", "--check", str(patch_file)], worktree, 60)
            if check.returncode:
                raise RepairError("Generated patch does not apply cleanly")
            applied = _run(["git", "apply", str(patch_file)], worktree, 60)
            if applied.returncode:
                raise RepairError("Generated patch could not be applied in sandbox")
            isolated_home = Path(folder) / "home"
            isolated_home.mkdir()
            # Pass no API keys, GitHub tokens, or caller HOME to code under test.
            test_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(isolated_home),
                        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                        "PYTHONPATH": str(worktree / "src")}
            compile_result = _run(["python", "-m", "compileall", "-q", "src"], worktree, 180, env=test_env)
            if compile_result.returncode:
                raise RepairError("Candidate failed compileall")
            tests = _run(["python", "-m", "unittest", "discover", "-s", "tests"], worktree, 900, env=test_env)
            if tests.returncode:
                raise RepairError("Candidate failed unit tests")
            return {
                "status": "VALIDATED_REVIEW_CANDIDATE",
                "base_commit": head.stdout.strip(),
                "changed_paths": paths,
                "compileall": "passed",
                "unit_tests": "passed",
                "patch": patch,
                "automatic_application": False,
                "automatic_deployment": False,
            }
        finally:
            _run(["git", "worktree", "remove", "--force", str(worktree)], root, 60)
