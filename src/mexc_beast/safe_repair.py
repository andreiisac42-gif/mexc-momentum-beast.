"""AI repair patch generation and secret-free CI validation."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

from mexc_beast.ai_model import request_chat

_ALLOWED_PREFIXES = ("src/mexc_beast/", "tests/", "docs/")
_DIFF_PATH = re.compile(r"^(?:\+\+\+|---) [ab]/([^\s]+)")
_DIFF_HEADER = re.compile(r"^diff --git a/([^\s]+) b/([^\s]+)")
_RENAME_PATH = re.compile(r"^(?:rename|copy) (?:from|to) (.+)$")


class RepairError(RuntimeError):
    pass


def _run(command, cwd, timeout=900, env=None):
    return subprocess.run(command, cwd=cwd, text=True, capture_output=True,
                          timeout=timeout, check=False, env=env)


def validate_patch_scope(patch):
    paths = set()

    def add_path(path):
        if path == "/dev/null":
            return
        if path.startswith("/") or "\\" in path or ".." in Path(path).parts:
            raise RepairError("Patch contains an unsafe path")
        if not path.startswith(_ALLOWED_PREFIXES):
            raise RepairError("Patch touches a protected path")
        paths.add(path)

    for line in patch.splitlines():
        header = _DIFF_HEADER.match(line)
        if header:
            add_path(header.group(1))
            add_path(header.group(2))
            continue
        match = _DIFF_PATH.match(line)
        if match:
            add_path(match.group(1))
            continue
        renamed = _RENAME_PATH.match(line)
        if renamed:
            add_path(renamed.group(1))
    if not paths:
        raise RepairError("Model did not return a unified diff")
    return sorted(paths)


def generate_repair_patch(failure_log: str, *, model_request=request_chat) -> str:
    """Generate a bounded patch. This function does not execute generated code."""
    if not isinstance(failure_log, str) or not failure_log.strip():
        raise RepairError("A non-empty failure log is required")
    if len(failure_log) > 20000:
        raise RepairError("Failure log exceeds 20 KB")
    # Redact common credential-bearing log fields before sending diagnostics out.
    redacted = re.sub(
        r"(?i)(api[_-]?key|secret|token|authorization|password)(\s*[:=]\s*)[^\s,;]+",
        r"\1\2[REDACTED]", failure_log,
    )
    redacted = re.sub(r"(?i)Bearer\s+\S+", "Bearer [REDACTED]", redacted)
    prompt = [
        {"role": "system", "content": (
            "You are a senior Python repair engineer. Return ONLY a unified git diff. "
            "Make the smallest fix for the supplied failing tests. Do not alter risk limits, "
            "exchange endpoints, credential handling, CI permissions, or trading safety gates. "
            "Do not add dependencies. Include regression tests. Never claim tests passed."
        )},
        {"role": "user", "content": redacted},
    ]
    patch = model_request(prompt, json_mode=False)
    if not isinstance(patch, str) or not patch.strip() or len(patch) > 50000:
        raise RepairError("Model patch is empty or exceeds 50 KB")
    validate_patch_scope(patch)
    return patch


def validate_repair_patch(patch: str, *, repository: str = ".") -> dict:
    """Test a generated patch on a secret-free ephemeral CI runner.

    This validation job must not receive provider/API credentials or a write
    token. It only emits a review artifact; it never updates the active tree.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RepairError("AI patch validation is restricted to an ephemeral GitHub Actions runner")
    paths = validate_patch_scope(patch)
    root = Path(repository).resolve()
    status = _run(["git", "status", "--porcelain"], root, timeout=30)
    head = _run(["git", "rev-parse", "HEAD"], root, timeout=30)
    if status.returncode or status.stdout.strip() or head.returncode:
        raise RepairError("Repository must be a clean Git worktree")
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
                raise RepairError("Generated patch could not be applied in worktree")
            isolated_home = Path(folder) / "home"
            isolated_home.mkdir()
            # This job has no provider key or write token; tests receive only a clean environment.
            test_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(isolated_home),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PYTHONPATH": str(worktree / "src"),
            }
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
                "automatic_application": False,
                "automatic_deployment": False,
            }
        finally:
            _run(["git", "worktree", "remove", "--force", str(worktree)], root, 60)
