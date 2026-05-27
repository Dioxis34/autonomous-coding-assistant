"""Implementations of the four tools Claude can call during the agent loop.

Each method maps 1:1 to a schema in ``tool_schemas.py``. ``dispatch`` is the
single entry point the agent loop calls for every ``tool_use`` block. Methods
return a ``(result_str, is_error, meta)`` triple:

* ``result_str`` — the text fed back to Claude as the tool result.
* ``is_error``   — sets ``is_error`` on the tool_result so Claude knows the call
                   failed and can adapt instead of assuming success.
* ``meta``       — out-of-band info for the loop/UI (e.g. ``all_passed`` for
                   run_tests, ``sandboxed`` so the UI can flag unisolated runs).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import sandbox
from tool_schemas import EXECUTE_CODE, READ_WRITE_FILE, RUN_TESTS, WEB_SEARCH

# Cap on tool-result text returned to Claude, to keep the context manageable.
# We preserve the head and tail (pytest puts failures/summary at the end).
_MAX_RESULT_CHARS = 12_000

ToolResult = tuple[str, bool, dict[str, Any]]


def _truncate(text: str, limit: int = _MAX_RESULT_CHARS) -> str:
    """Trim long output to head+tail so the failing assertion + summary survive."""
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-limit // 2 :]
    omitted = len(text) - limit
    return f"{head}\n... [{omitted} chars omitted] ...\n{tail}"


def _format_run(result: sandbox.SandboxResult) -> str:
    """Render a SandboxResult into the text block sent back to Claude."""
    parts = [f"exit_code: {result.exit_code}"]
    if result.timed_out:
        parts.append("(execution timed out)")
    if result.stdout.strip():
        parts.append(f"--- stdout ---\n{result.stdout}")
    if result.stderr.strip():
        parts.append(f"--- stderr ---\n{result.stderr}")
    if len(parts) == 1:
        parts.append("(no output)")
    return _truncate("\n".join(parts))


class ToolExecutor:
    """Holds per-session state (workspace dir, Tavily client) and runs tools."""

    def __init__(self, workspace: Path, tavily_client: Any) -> None:
        self.workspace = workspace.resolve()
        self.tavily = tavily_client

    # -- individual tools ---------------------------------------------------

    def execute_code(self, code: str) -> ToolResult:
        """Run a Python snippet in the sandbox so Claude can probe/reproduce."""
        result = sandbox.run_python(self.workspace, code=code)
        return _format_run(result), result.exit_code != 0, {"sandboxed": result.sandboxed}

    def web_search(self, query: str) -> ToolResult:
        """Look up docs/Stack Overflow/GitHub via Tavily to inform the diagnosis."""
        try:
            response = self.tavily.search(query, max_results=5)
        except Exception as exc:  # network/auth/quota — report, don't crash the loop
            return f"Web search failed: {exc}", True, {}
        results = response.get("results", []) if isinstance(response, dict) else []
        if not results:
            return f"No results for query: {query!r}", False, {}
        lines = []
        for r in results:
            lines.append(
                f"- {r.get('title', '(no title)')}\n  {r.get('url', '')}\n"
                f"  {r.get('content', '').strip()}"
            )
        return _truncate("\n".join(lines)), False, {}

    def read_write_file(
        self, mode: str, path: str, content: str | None = None
    ) -> ToolResult:
        """Read source before editing, or write a fix back. Confined to the workspace."""
        target = (self.workspace / path).resolve()
        if not target.is_relative_to(self.workspace):
            return (
                f"Refused: '{path}' resolves outside the workspace. "
                "Use a workspace-relative path.",
                True,
                {},
            )
        if mode == "read":
            if not target.exists():
                return f"File not found: {path}", True, {}
            try:
                return target.read_text(encoding="utf-8"), False, {}
            except OSError as exc:
                return f"Could not read {path}: {exc}", True, {}
        if mode == "write":
            if content is None:
                return "mode='write' requires `content`.", True, {}
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            except OSError as exc:
                return f"Could not write {path}: {exc}", True, {}
            return f"Wrote {len(content)} chars to {path}.", False, {"wrote": path}
        return f"Unknown mode: {mode!r} (expected 'read' or 'write').", True, {}

    def run_tests(self, test_path: str | None = None) -> ToolResult:
        """Run pytest and report pass/fail. ``meta['all_passed']`` drives iteration count."""
        # -q for a compact report; the target is the file or the whole workspace.
        args = ["-q", test_path] if test_path else ["-q"]
        result = sandbox.run_python(self.workspace, pytest_args=args, timeout=120)
        # pytest exit codes: 0 = all passed, 5 = no tests collected, else failures.
        all_passed = result.exit_code == 0
        text = _format_run(result)
        if result.exit_code == 5:
            text += (
                "\n\nNo tests were collected. If you haven't written a test file "
                "yet, create one (e.g. test_*.py) capturing the expected behavior, "
                "then run the tests again."
            )
        return text, (not all_passed), {"all_passed": all_passed, "sandboxed": result.sandboxed}

    # -- dispatch -----------------------------------------------------------

    def dispatch(self, name: str, tool_input: dict[str, Any]) -> ToolResult:
        """Route a tool_use block to its implementation, catching any failure."""
        try:
            if name == EXECUTE_CODE:
                return self.execute_code(tool_input["code"])
            if name == WEB_SEARCH:
                return self.web_search(tool_input["query"])
            if name == READ_WRITE_FILE:
                return self.read_write_file(
                    tool_input["mode"], tool_input["path"], tool_input.get("content")
                )
            if name == RUN_TESTS:
                return self.run_tests(tool_input.get("test_path"))
            return f"Unknown tool: {name}", True, {}
        except KeyError as exc:
            return f"Tool '{name}' missing required argument: {exc}", True, {}
        except Exception as exc:  # last-resort guard so the loop survives
            return f"Tool '{name}' raised an unexpected error: {exc}", True, {}
