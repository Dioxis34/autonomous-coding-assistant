# CLAUDE.md — Autonomous Coding Assistant

## What this project does

A Streamlit app backed by Claude's native tool-use API. The user uploads a buggy
Python file and describes the bug in plain English. Claude then autonomously
diagnoses the bug, writes a fix, runs the test suite, reads the failures, and
iterates — deciding which tool to call next based on each result. This is a
genuine agentic loop, not a hardcoded script.

## Architecture

```
app.py (Streamlit UI)
  └── spawns a daemon thread running CodingAgent.run()
        ├── calls client.messages.create() in a manual tool-use loop
        └── dispatches tool_use blocks to ToolExecutor (tools.py)
              ├── execute_code   → sandbox.py (Docker or subprocess)
              ├── web_search     → Tavily API
              ├── read_write_file → pathlib (confined to workspace)
              └── run_tests      → sandbox.py (pytest)
```

## File roles

| File | Role |
|------|------|
| `app.py` | Streamlit UI: setup wizard, inputs, live log, diff/results |
| `agent.py` | CodingAgent: manual agentic loop, LogEvent emission |
| `tools.py` | ToolExecutor: four tool implementations + dispatch() |
| `tool_schemas.py` | JSON schemas passed to Claude's `tools=` parameter |
| `sandbox.py` | Docker-primary / subprocess-fallback execution backend |
| `Dockerfile` | `coding-agent-sandbox` image (python:3.11-slim + pytest) |
| `requirements.txt` | Pinned: anthropic==0.104.1, streamlit==1.57.0, etc. |
| `.env.example` | Template for ANTHROPIC_API_KEY and TAVILY_API_KEY |
| `examples/` | Demo fixtures for manual verification |

## Key design decisions

### Model and API
- **Model:** `claude-sonnet-4-6`
- **Adaptive thinking:** `thinking={"type":"adaptive"}` — do NOT use `budget_tokens` (deprecated on 4.6)
- **Effort:** `output_config={"effort":"high"}` — do NOT use `temperature` or `top_p`
- **Manual loop** (not SDK tool-runner): required for per-tool logging, Stop button, and iteration accounting
- **Prompt caching:** `cache_control: {"type":"ephemeral"}` on the last system block — caches tools + system across all ~5 iterations
- Always append full `response.content` to history (preserves thinking block signatures)
- Tool inputs are already-parsed dicts (`block.input`) — never string-match serialized JSON

### Iteration accounting
- `MAX_ITERATIONS = 5`: failing `run_tests` cycles before "max iterations reached"
- `MAX_TURNS = 20`: hard safety cap on API round-trips (prevents infinite loops if agent avoids testing)
- `success = True` when `run_tests` returns `meta["all_passed"] == True`

### Threading model
- Agent loop runs on a `threading.Thread(daemon=True)`
- Communicates via `queue.Queue[LogEvent]` and `threading.Event` (stop signal)
- UI polls the queue every 0.4s and calls `st.rerun()` — this keeps the Stop button clickable
- Agent **never** touches Streamlit directly

### Sandbox
- **Docker:** `docker run --rm --network none --memory 512m --cpus 1 -v {workspace}:/work -w /work coding-agent-sandbox`
- **Subprocess fallback:** `subprocess.run([sys.executable, ...], cwd=workspace, timeout=60)` — no `shell=True`
- Code is written to a file and executed by path — never interpolated into a shell string
- `docker_available()` / `image_present()` results cached for 5s to avoid hammering the CLI

### Security
- `read_write_file` rejects path traversal: `Path.resolve()` + `.is_relative_to(workspace)`
- All subprocess/docker calls use list args (no `shell=True`)
- Keys stored only in `.env` (gitignored); never logged
- Tool errors returned as `is_error=True` tool_results (loop survives failures without crashing)

## Commands

```powershell
# First-time setup (venv + dependencies)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Build the sandbox image — run once from the project root (no venv needed)
docker build -t coding-agent-sandbox .

# Verify the image works
docker run --rm coding-agent-sandbox python -c "import pytest; print('sandbox OK')"

# Run the app (with venv activated)
streamlit run app.py

# Run the app (without activating — useful when venv isn't on PATH)
.\.venv\Scripts\python.exe -m streamlit run app.py
```

## Environment variables

Both are required. Set via the in-app first-run wizard (writes `.env`) or manually:

```
ANTHROPIC_API_KEY=sk-ant-...   # console.anthropic.com → API Keys
TAVILY_API_KEY=tvly-...        # tavily.com (free tier is sufficient)
```

## Adding a tool

1. Add the JSON schema to `TOOL_SCHEMAS` in `tool_schemas.py` and export a name constant.
2. Implement the method in `ToolExecutor` in `tools.py` and add a branch in `dispatch()`.
3. No changes needed in `agent.py` — Claude sees the new schema automatically on the next run.

## Verification fixtures

These files live in `examples/` (gitignored — local only).

| File | Purpose |
|------|---------|
| `examples/buggy_stats.py` | Two deliberate bugs: stray `- 1` in `average()`, reversed comparison in `maximum()` |
| `examples/test_buggy_stats.py` | Correct pytest suite — use to verify "agent runs provided tests and fixes bugs" |
| `examples/test_contradictory.py` | Unsatisfiable tests — forces the agent to exhaust 5 iterations and report "max iterations reached" |

## Download fixed file

After a run that changes the source, a **Download fixed file** button appears below
the diff. The agent always works on an isolated copy in a temp workspace — the
original upload is never modified. The download button is how the user retrieves
the fixed version.

## Where the Docker build command runs

The `docker` CLI is a **system command** — it does not need the venv activated. Open any terminal (PowerShell, cmd, or a new shell), `cd` to the project root, and run:

```powershell
cd "C:\Users\CameronCutler\OneDrive - Stellar USA\Desktop\Projects\Coding Assistant Agent"
docker build -t coding-agent-sandbox .
```

The `.` is the build context (the directory containing `Dockerfile`). Run this once; the image persists until explicitly deleted. To rebuild after modifying `Dockerfile`: re-run the same command.
