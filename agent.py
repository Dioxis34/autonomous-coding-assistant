"""The autonomous debugging agent: a manual Claude tool-use loop.

``CodingAgent.run`` drives the agentic loop — Claude decides which tool to call
next based on prior results (nothing here hardcodes a fixed read->fix->test
sequence). The loop is written to run on a **background thread**: it emits
``LogEvent``s onto a ``queue.Queue`` and checks a ``threading.Event`` to support
the UI's live log and Stop button, and never touches Streamlit itself.

We use the manual loop rather than the SDK tool-runner because the portfolio
requirements — per-call logging, mid-run stop, and "max iterations" accounting —
all need to intercept each turn.
"""

from __future__ import annotations

import json
import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import anthropic

from tool_schemas import RUN_TESTS, TOOL_SCHEMAS
from tools import ToolExecutor

MODEL = "claude-sonnet-4-6"
MAX_ITERATIONS = 5   # failing run_tests cycles allowed before we give up
MAX_TURNS = 20       # hard safety cap on API round-trips (runaway guard)
MAX_TOKENS = 16_000  # non-streaming: keep responses under SDK HTTP timeouts
_LOG_BODY_LIMIT = 2_000  # chars shown per log entry (Claude still gets the full text)

SYSTEM_PROMPT = (
    "You are an autonomous Python debugging agent. A user has given you a buggy "
    "Python file and a plain-English description of the bug. Your job is to make "
    "the failing behavior correct and prove it with a passing pytest suite.\n\n"
    "Work autonomously — do not ask the user questions. Use your tools to:\n"
    "1. Read the buggy source (read_write_file, mode='read').\n"
    "2. Diagnose the root cause. Reproduce it with execute_code if helpful, and "
    "use web_search if you need documentation for an unfamiliar API or error.\n"
    "3. If a test file was provided, run it to see the failure. If NO test file "
    "exists, first write one (read_write_file, mode='write', name it test_*.py) "
    "that encodes the correct behavior described in the bug report.\n"
    "4. Write the fix back to the source file (read_write_file, mode='write', "
    "full file contents).\n"
    "5. Run the suite (run_tests). If it fails, read the output, revise, and try "
    "again. Keep iterating until the tests pass.\n\n"
    "IMPORTANT: You MUST call run_tests after writing any fix and confirm the tests "
    "pass before giving your summary. Never stop without having run the tests at "
    "least once after the fix.\n\n"
    "Prefer a minimal fix that addresses the root cause. When the tests pass, "
    "give a one-paragraph summary of what was wrong and how you fixed it."
)


@dataclass
class LogEvent:
    """One entry in the live agent log. ``kind`` tells the UI how to render it."""

    # kind: thinking | assistant_text | tool_call | tool_result | status | error
    kind: str
    title: str
    body: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now().strftime("%H:%M:%S"))


def _truncate_log(text: str, limit: int = _LOG_BODY_LIMIT) -> str:
    """Shorten a value for display in the log (the model still sees the full text)."""
    text = text or ""
    return text if len(text) <= limit else text[:limit] + f"\n... [+{len(text) - limit} chars]"


def _format_inputs(tool_input: dict[str, Any]) -> str:
    """Render tool inputs for the log, truncating large code/content fields."""
    shown = {
        k: (_truncate_log(v, 600) if isinstance(v, str) else v)
        for k, v in tool_input.items()
    }
    return json.dumps(shown, indent=2)


class CodingAgent:
    """Runs the diagnose -> fix -> test loop for one debugging session."""

    def __init__(
        self,
        client: anthropic.Anthropic,
        executor: ToolExecutor,
        bug_description: str,
        source_filename: str,
        test_filename: str | None,
    ) -> None:
        self.client = client
        self.executor = executor
        self.bug_description = bug_description
        self.source_filename = source_filename
        self.test_filename = test_filename

    def _initial_messages(self) -> list[dict[str, Any]]:
        """The opening user turn: bug report + what's in the workspace."""
        if self.test_filename:
            files = (
                f"The workspace contains the buggy file '{self.source_filename}' "
                f"and a pytest file '{self.test_filename}'."
            )
        else:
            files = (
                f"The workspace contains the buggy file '{self.source_filename}'. "
                "No test file was provided — you must write one."
            )
        return [
            {
                "role": "user",
                "content": (
                    f"{files}\n\nBug description:\n{self.bug_description}\n\n"
                    "Diagnose and fix the bug, then make the tests pass."
                ),
            }
        ]

    def run(self, out_queue: "queue.Queue[LogEvent]", stop_event: threading.Event) -> None:
        """Execute the agentic loop, emitting LogEvents until done/stopped/failed."""

        def emit(kind: str, title: str, body: str = "", meta: dict | None = None) -> None:
            out_queue.put(LogEvent(kind=kind, title=title, body=body, meta=meta or {}))

        messages = self._initial_messages()
        system = [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]

        test_runs = 0
        success = False
        last_test_output = ""
        sandboxed = True

        emit("status", "Agent started",
             f"Model {MODEL} · max {MAX_ITERATIONS} fix/test cycles.")

        for _turn in range(MAX_TURNS):
            if stop_event.is_set():
                emit("status", "Stopped", "Run halted by user.", {"outcome": "stopped"})
                return

            try:
                response = self.client.messages.create(
                    model=MODEL,
                    max_tokens=MAX_TOKENS,
                    system=system,
                    tools=TOOL_SCHEMAS,
                    thinking={"type": "adaptive"},
                    output_config={"effort": "high"},
                    messages=messages,
                )
            except anthropic.APIError as exc:
                emit("error", "Claude API error", str(exc), {"outcome": "error"})
                return

            # Preserve the full content (incl. thinking blocks w/ signatures) in history.
            messages.append({"role": "assistant", "content": response.content})

            for block in response.content:
                if block.type == "thinking":
                    emit("thinking", "Reasoning", _truncate_log(block.thinking))
                elif block.type == "text":
                    emit("assistant_text", "Claude", _truncate_log(block.text))

            if response.stop_reason != "tool_use":
                # Claude stopped without requesting a tool — it considers itself done.
                _outcome = "success" if success else "ended"
                _title = "Tests passed" if success else "Finished"
                _body = (
                    f"All tests green after {test_runs} test run(s)."
                    if success else
                    "Agent ended its turn without further tool calls."
                )
                emit("status", _title, _body,
                     {"outcome": _outcome, "success": success, "test_runs": test_runs,
                      "last_test_output": last_test_output, "sandboxed": sandboxed})
                return

            tool_results: list[dict[str, Any]] = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                if stop_event.is_set():
                    emit("status", "Stopped", "Run halted by user.", {"outcome": "stopped"})
                    return

                emit("tool_call", f"Tool call: {block.name}", _format_inputs(block.input))
                result_str, is_error, meta = self.executor.dispatch(block.name, block.input)

                if "sandboxed" in meta:
                    sandboxed = meta["sandboxed"]
                if block.name == RUN_TESTS:
                    test_runs += 1
                    last_test_output = result_str
                    if meta.get("all_passed"):
                        success = True

                emit("tool_result",
                     f"Result: {block.name}" + (" (error)" if is_error else ""),
                     _truncate_log(result_str))
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": result_str,
                    "is_error": is_error,
                })

            messages.append({"role": "user", "content": tool_results})

            if success:
                emit("status", "Tests passed",
                     f"All tests green after {test_runs} test run(s).",
                     {"outcome": "success", "success": True, "test_runs": test_runs,
                      "last_test_output": last_test_output, "sandboxed": sandboxed})
                return

            if test_runs >= MAX_ITERATIONS:
                emit("status", "Max iterations reached",
                     f"Stopped after {test_runs} failing test cycles without success.",
                     {"outcome": "max_iterations", "success": False, "test_runs": test_runs,
                      "last_test_output": last_test_output, "sandboxed": sandboxed})
                return

        emit("status", "Turn limit reached",
             f"Hit the {MAX_TURNS}-turn safety cap.",
             {"outcome": "max_turns", "success": success, "test_runs": test_runs,
              "last_test_output": last_test_output, "sandboxed": sandboxed})
