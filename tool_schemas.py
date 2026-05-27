"""JSON Schemas for the four tools exposed to Claude via the Messages API.

These schemas are passed verbatim as the ``tools`` parameter of
``client.messages.create``. Claude reads each ``description`` to decide which
tool to call next as it works through the agentic loop in ``agent.py`` — so the
descriptions are written to be unambiguous about *when* each tool applies.

The names here MUST match the dispatch keys in ``tools.ToolExecutor.dispatch``.
"""

# Single source of truth for tool names, so agent.py / tools.py can reference
# them without risking a typo drifting out of sync with the schemas below.
EXECUTE_CODE = "execute_code"
WEB_SEARCH = "web_search"
READ_WRITE_FILE = "read_write_file"
RUN_TESTS = "run_tests"

TOOL_SCHEMAS: list[dict] = [
    {
        "name": EXECUTE_CODE,
        "description": (
            "Execute a standalone Python snippet in the sandboxed workspace and "
            "return its stdout, stderr, and exit code. Use this to reproduce the "
            "bug, probe behavior, or check a hypothesis before committing to a "
            "fix. The snippet runs from the workspace directory, so it can import "
            "the buggy module by name. It does NOT have internet access — use "
            "web_search for documentation lookups instead."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The Python source to execute.",
                }
            },
            "required": ["code"],
        },
    },
    {
        "name": WEB_SEARCH,
        "description": (
            "Search the web (documentation, Stack Overflow, GitHub issues) for "
            "information that helps diagnose or fix the bug. Use this when the "
            "error involves an unfamiliar library, a confusing traceback, or an "
            "API whose correct usage you are unsure of. Returns the top results "
            "as title / URL / snippet text."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query.",
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": READ_WRITE_FILE,
        "description": (
            "Read a file from the workspace or write content back to it. Use "
            "mode='read' to inspect the current source before editing, and "
            "mode='write' to save a fix (this overwrites the entire file, so "
            "write the complete updated contents). All paths are relative to the "
            "workspace root; you cannot read or write outside it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["read", "write"],
                    "description": "Whether to read the file or overwrite it.",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Workspace-relative path, e.g. 'buggy.py' or "
                        "'test_buggy.py'."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "Full file contents to write. Required when mode='write'; "
                        "ignored when mode='read'."
                    ),
                },
            },
            "required": ["mode", "path"],
        },
    },
    {
        "name": RUN_TESTS,
        "description": (
            "Run the pytest test suite in the workspace and return whether it "
            "passed along with the captured output. Call this after writing a "
            "fix to verify it works. If no test file was provided by the user, "
            "first create one with read_write_file (mode='write') that captures "
            "the expected correct behavior described in the bug report, then run "
            "it. Keep iterating fix -> run_tests until the suite passes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "test_path": {
                    "type": "string",
                    "description": (
                        "Optional workspace-relative path to a specific test "
                        "file. If omitted, pytest discovers all tests in the "
                        "workspace."
                    ),
                }
            },
            "required": [],
        },
    },
]
