"""The execution boundary for the agent.

Every piece of code the agent runs — both ``execute_code`` snippets and the
``run_tests`` pytest invocation — flows through ``run_python`` here. Two backends:

1. **Docker** (preferred): an ephemeral, network-isolated, resource-capped
   container. This is the safe path and the one the README recommends.
2. **Subprocess fallback**: a plain ``subprocess.run`` on the host with a
   timeout. Used only when Docker isn't available. This is NOT isolated — the
   UI surfaces a prominent warning so the user knows code runs on their machine.

Failures (missing Docker, timeouts, crashes) are returned as structured
``SandboxResult`` values rather than raised, so the agent loop can feed them
back to Claude as tool results instead of crashing.
"""

from __future__ import annotations

import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

# Built once via the Dockerfile (`docker build -t coding-agent-sandbox .`).
# Has pytest preinstalled so test runs don't pay an install cost each time.
IMAGE_NAME = "coding-agent-sandbox"

# Name of the scratch file an execute_code snippet is written to inside the
# workspace. Deliberately not matching pytest's test_*/*_test discovery glob.
_SNIPPET_FILE = "_agent_snippet.py"

# How long (seconds) a probe of the Docker daemon stays cached, so the poll-rerun
# UI loop and repeated tool calls don't shell out to `docker` constantly.
_PROBE_TTL = 5.0

_probe_cache = {"checked_at": 0.0, "available": False, "image": False}


@dataclass
class SandboxResult:
    """Outcome of a single sandboxed execution, fed back to Claude as a tool result."""

    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    sandboxed: bool  # True => ran in Docker; False => ran on the host (unisolated)


def _probe(cmd: list[str]) -> bool:
    """Run a short command and report whether it exited 0. Used for daemon checks."""
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False


def _refresh_probe() -> None:
    """Refresh the cached Docker daemon / image state if the TTL has elapsed."""
    now = time.monotonic()
    if now - _probe_cache["checked_at"] < _PROBE_TTL:
        return
    available = _probe(["docker", "version"])
    image = available and _probe(["docker", "image", "inspect", IMAGE_NAME])
    _probe_cache.update(checked_at=now, available=available, image=image)


def docker_available() -> bool:
    """True if the Docker daemon responds (independent of whether the image exists)."""
    _refresh_probe()
    return _probe_cache["available"]


def image_present() -> bool:
    """True if the prebuilt sandbox image exists locally."""
    _refresh_probe()
    return _probe_cache["image"]


def sandbox_active() -> bool:
    """True only when both the daemon is up and the sandbox image is built.

    The UI uses this to decide between the green 'sandboxed' badge and the
    yellow 'NOT isolated' fallback warning.
    """
    _refresh_probe()
    return _probe_cache["available"] and _probe_cache["image"]


def _build_command(code: str | None, pytest_args: list[str] | None) -> list[str]:
    """Translate the requested action into a Python argv (no shell involved)."""
    if code is not None:
        return ["python", _SNIPPET_FILE]
    return ["python", "-m", "pytest", *(pytest_args or [])]


def _run_in_docker(workspace: Path, inner: list[str], timeout: int) -> SandboxResult:
    """Run ``inner`` argv inside an ephemeral, isolated container over the workspace."""
    container = f"agent-{uuid.uuid4().hex[:8]}"
    docker_cmd = [
        "docker", "run", "--rm",
        "--name", container,
        "--network", "none",      # no internet inside the sandbox
        "--memory", "512m",
        "--cpus", "1",
        "-v", f"{workspace.resolve()}:/work",
        "-w", "/work",
        IMAGE_NAME,
        *inner,
    ]
    try:
        result = subprocess.run(
            docker_cmd, capture_output=True, text=True, timeout=timeout
        )
        return SandboxResult(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.returncode,
            timed_out=False,
            sandboxed=True,
        )
    except subprocess.TimeoutExpired as exc:
        # The `docker run` client was killed; make sure the container dies too.
        subprocess.run(["docker", "rm", "-f", container], capture_output=True)
        return SandboxResult(
            stdout=exc.stdout or "",
            stderr=(exc.stderr or "") + f"\n[timed out after {timeout}s]",
            exit_code=-1,
            timed_out=True,
            sandboxed=True,
        )


def _run_in_subprocess(workspace: Path, inner: list[str], timeout: int) -> SandboxResult:
    """Run ``inner`` argv on the host (no isolation) as the Docker fallback."""
    # Replace the bare "python" with the current interpreter for the host path.
    argv = [sys.executable, *inner[1:]]
    try:
        result = subprocess.run(
            argv, cwd=workspace, capture_output=True, text=True, timeout=timeout
        )
        return SandboxResult(
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.returncode,
            timed_out=False,
            sandboxed=False,
        )
    except subprocess.TimeoutExpired as exc:
        return SandboxResult(
            stdout=exc.stdout or "",
            stderr=(exc.stderr or "") + f"\n[timed out after {timeout}s]",
            exit_code=-1,
            timed_out=True,
            sandboxed=False,
        )
    except FileNotFoundError as exc:
        return SandboxResult(
            stdout="",
            stderr=f"Failed to launch interpreter: {exc}",
            exit_code=-1,
            timed_out=False,
            sandboxed=False,
        )


def run_python(
    workspace: Path,
    *,
    code: str | None = None,
    pytest_args: list[str] | None = None,
    timeout: int = 60,
) -> SandboxResult:
    """Run either a code snippet or pytest in the workspace, Docker-first.

    Exactly one of ``code`` or ``pytest_args`` must be provided. The snippet, if
    given, is written to a scratch file in the workspace so it can be executed
    by path (never interpolated into a shell string). Returns a structured
    result; never raises for execution failures.
    """
    if (code is None) == (pytest_args is None):
        raise ValueError("Provide exactly one of `code` or `pytest_args`.")

    if code is not None:
        (workspace / _SNIPPET_FILE).write_text(code, encoding="utf-8")

    inner = _build_command(code, pytest_args)

    if sandbox_active():
        return _run_in_docker(workspace, inner, timeout)
    return _run_in_subprocess(workspace, inner, timeout)
