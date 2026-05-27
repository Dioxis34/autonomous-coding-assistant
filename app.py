"""Streamlit UI for the Autonomous Coding Assistant.

Three phases, driven by ``st.session_state``:

1. **Setup wizard** — first launch with no keys: collect + validate the Anthropic
   and Tavily keys with real API calls, persist to ``.env``. Skipped forever after.
2. **Main UI** — upload/paste the buggy file, describe the bug, optionally attach
   a pytest file, and run the agent.
3. **Live run + results** — the agent runs on a background thread; this script
   polls a queue (re-running every ~0.4s) so the log streams in and the Stop
   button stays clickable. When it finishes, a diff + test results render.

The poll-rerun pattern is necessary because Streamlit runs a script top-to-bottom
on a single thread — a synchronous in-script loop would block the Stop button. So
the agent runs in a thread and communicates only via a queue + a stop Event.
"""

from __future__ import annotations

import difflib
import os
import queue
import tempfile
import threading
import time
from pathlib import Path

import anthropic
import streamlit as st
from dotenv import load_dotenv
from tavily import TavilyClient

import sandbox
from agent import CodingAgent, LogEvent
from tools import ToolExecutor

ENV_PATH = Path(__file__).parent / ".env"

st.set_page_config(page_title="Autonomous Coding Assistant", page_icon="🛠️", layout="wide")
load_dotenv(ENV_PATH)


# --------------------------------------------------------------------------- #
# Key handling + validation
# --------------------------------------------------------------------------- #
def current_keys() -> tuple[str | None, str | None]:
    return os.getenv("ANTHROPIC_API_KEY"), os.getenv("TAVILY_API_KEY")


def validate_anthropic(key: str) -> tuple[bool, str]:
    """Confirm the Anthropic key works via a real, token-free call (models.list)."""
    try:
        anthropic.Anthropic(api_key=key).models.list()
        return True, ""
    except anthropic.AuthenticationError:
        return False, "Invalid Anthropic API key."
    except anthropic.APIError as exc:
        return False, f"Anthropic API error: {exc}"
    except Exception as exc:  # noqa: BLE001 - surface anything unexpected to the user
        return False, f"Could not reach Anthropic: {exc}"


def validate_tavily(key: str) -> tuple[bool, str]:
    """Confirm the Tavily key works via a minimal 1-result search."""
    try:
        TavilyClient(api_key=key).search("ping", max_results=1)
        return True, ""
    except Exception as exc:  # noqa: BLE001 - tavily raises various error types
        return False, f"Invalid or unreachable Tavily key: {exc}"


def persist_keys(anthropic_key: str, tavily_key: str) -> None:
    """Write both keys to .env and into the live process environment."""
    ENV_PATH.write_text(
        f"ANTHROPIC_API_KEY={anthropic_key}\nTAVILY_API_KEY={tavily_key}\n",
        encoding="utf-8",
    )
    os.environ["ANTHROPIC_API_KEY"] = anthropic_key
    os.environ["TAVILY_API_KEY"] = tavily_key


if "keys_ready" not in st.session_state:
    a_key, t_key = current_keys()
    st.session_state.keys_ready = bool(a_key and t_key)


# --------------------------------------------------------------------------- #
# Phase 1: first-run setup wizard
# --------------------------------------------------------------------------- #
def render_setup_wizard() -> None:
    st.title("🛠️ Autonomous Coding Assistant — Setup")
    st.write(
        "Enter your API keys to get started. They're validated with a live call "
        "and saved to a local `.env` file, so you'll only see this screen once."
    )
    st.markdown(
        "- **Anthropic key** — create one at [console.anthropic.com]"
        "(https://console.anthropic.com/).\n"
        "- **Tavily key** — create one at [tavily.com](https://tavily.com/) "
        "(free tier is fine)."
    )
    with st.form("setup"):
        anthropic_key = st.text_input("ANTHROPIC_API_KEY", type="password")
        tavily_key = st.text_input("TAVILY_API_KEY", type="password")
        submitted = st.form_submit_button("Validate & save")

    if not submitted:
        return
    if not anthropic_key or not tavily_key:
        st.error("Both keys are required.")
        return

    with st.spinner("Validating keys…"):
        a_ok, a_msg = validate_anthropic(anthropic_key)
        t_ok, t_msg = validate_tavily(tavily_key)
    if not a_ok:
        st.error(a_msg)
        return
    if not t_ok:
        st.error(t_msg)
        return

    persist_keys(anthropic_key, tavily_key)
    st.session_state.keys_ready = True
    st.success("Keys validated and saved. Loading the app…")
    st.rerun()


# --------------------------------------------------------------------------- #
# Phase 3 helpers: running the agent
# --------------------------------------------------------------------------- #
def start_run(source_name: str, source_text: str, bug_desc: str,
              test_name: str | None, test_text: str | None) -> None:
    """Create a workspace, write the files, and spawn the agent thread."""
    workspace = Path(tempfile.mkdtemp(prefix="agent_ws_"))
    (workspace / source_name).write_text(source_text, encoding="utf-8")
    if test_name and test_text is not None:
        (workspace / test_name).write_text(test_text, encoding="utf-8")

    client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    tavily = TavilyClient(api_key=os.getenv("TAVILY_API_KEY"))
    executor = ToolExecutor(workspace, tavily)
    agent = CodingAgent(client, executor, bug_desc, source_name, test_name)

    out_queue: "queue.Queue[LogEvent]" = queue.Queue()
    stop_event = threading.Event()
    thread = threading.Thread(target=agent.run, args=(out_queue, stop_event), daemon=True)

    st.session_state.update(
        running=True, log=[], outcome=None,
        agent_queue=out_queue, stop_event=stop_event, agent_thread=thread,
        workspace=str(workspace), source_name=source_name, original_source=source_text,
    )
    thread.start()
    st.rerun()


def drain_queue() -> None:
    """Move any available log events from the queue into session_state.log."""
    q: "queue.Queue[LogEvent]" = st.session_state.agent_queue
    while True:
        try:
            event = q.get_nowait()
        except queue.Empty:
            break
        st.session_state.log.append(event)
        if event.kind == "status" and "outcome" in event.meta:
            st.session_state.outcome = event.meta


_KIND_ICON = {
    "thinking": "💭", "assistant_text": "💬", "tool_call": "🔧",
    "tool_result": "📤", "status": "ℹ️", "error": "❌",
}


def render_log() -> None:
    """Render the scrollable live agent log."""
    st.subheader("Agent log")
    with st.expander("Tool calls & reasoning (live)", expanded=True):
        box = st.container(height=420)
        for ev in st.session_state.get("log", []):
            icon = _KIND_ICON.get(ev.kind, "•")
            box.markdown(f"**{icon} `{ev.timestamp}` {ev.title}**")
            if ev.body:
                if ev.kind in ("tool_call", "tool_result"):
                    box.code(ev.body)
                else:
                    box.write(ev.body)


def render_final_panel() -> None:
    """Show the success/failure banner, before/after diff, and test output."""
    outcome = st.session_state.get("outcome") or {}
    code = outcome.get("outcome", "ended")

    st.subheader("Result")
    if code == "success" or (code == "ended" and outcome.get("success")):
        st.success("✅ Tests passed — the agent fixed the bug.")
    elif code == "max_iterations":
        st.warning("⚠️ Max iterations reached — tests still failing.")
    elif code == "max_turns":
        st.warning("⚠️ Turn limit reached before the tests passed.")
    elif code == "stopped":
        st.info("⏹ Run stopped by user.")
    elif code == "error":
        st.error("❌ The run ended with an API error (see the log).")
    else:
        st.info("Agent ended its turn. See the log and test output below.")

    if outcome.get("sandboxed") is False:
        st.warning(
            "Code ran via the **subprocess fallback — NOT isolated**. It executed "
            "directly on this machine. Review every tool call before trusting it."
        )

    # Before/after diff of the source file.
    workspace = Path(st.session_state.get("workspace", ""))
    source_name = st.session_state.get("source_name", "")
    original = st.session_state.get("original_source", "")
    final_path = workspace / source_name
    final = final_path.read_text(encoding="utf-8") if final_path.exists() else original

    st.markdown(f"**Diff — `{source_name}` (before → after)**")
    if final == original:
        st.caption("No changes were written to the source file.")
    else:
        diff = difflib.unified_diff(
            original.splitlines(), final.splitlines(),
            fromfile=f"{source_name} (original)", tofile=f"{source_name} (fixed)",
            lineterm="",
        )
        st.code("\n".join(diff), language="diff")
        st.download_button(
            label=f"Download fixed {source_name}",
            data=final.encode("utf-8"),
            file_name=source_name,
            mime="text/x-python",
        )

    if outcome.get("last_test_output"):
        st.markdown("**Final test output**")
        st.code(outcome["last_test_output"])


# --------------------------------------------------------------------------- #
# Phase 2: main input UI
# --------------------------------------------------------------------------- #
def render_sidebar() -> None:
    with st.sidebar:
        st.header("Status")
        if sandbox.sandbox_active():
            st.success("Docker sandbox active.")
        elif sandbox.docker_available():
            st.warning(
                "Docker is running but the `coding-agent-sandbox` image isn't built. "
                "Run `docker build -t coding-agent-sandbox .` for isolation, or "
                "continue with the unisolated subprocess fallback."
            )
        else:
            st.warning(
                "Docker not detected — using the **subprocess fallback (NOT "
                "isolated)**. Code will run directly on this machine."
            )
        with st.expander("Reset API keys"):
            st.caption("Removes the saved .env and returns to the setup screen.")
            if st.button("Reset API keys"):
                ENV_PATH.unlink(missing_ok=True)
                for k in ("ANTHROPIC_API_KEY", "TAVILY_API_KEY"):
                    os.environ.pop(k, None)
                st.session_state.clear()
                st.rerun()


def render_inputs() -> None:
    st.title("🛠️ Autonomous Coding Assistant")
    st.write(
        "Upload or paste a buggy Python file and describe the bug. The agent will "
        "diagnose it, write a fix, run tests, and iterate until they pass."
    )

    upload_tab, paste_tab = st.tabs(["Upload a .py file", "Paste source"])
    with upload_tab:
        uploaded = st.file_uploader("Buggy Python file", type=["py"], key="src_upload")
    with paste_tab:
        pasted = st.text_area("Paste Python source", height=200, key="src_paste")
        pasted_name = st.text_input("Filename", value="buggy.py", key="src_name")

    bug_desc = st.text_area("Describe the bug (plain English)", height=120, key="bug_desc")

    st.markdown("**Optional:** attach a pytest file. If omitted, the agent writes its own tests.")
    test_upload = st.file_uploader("pytest file", type=["py"], key="test_upload")

    # Resolve the source from whichever tab was used.
    source_name = source_text = None
    if uploaded is not None:
        source_name = Path(uploaded.name).name
        source_text = uploaded.getvalue().decode("utf-8", errors="replace")
    elif pasted.strip():
        source_name = Path(pasted_name or "buggy.py").name
        source_text = pasted

    test_name = test_text = None
    if test_upload is not None:
        test_name = Path(test_upload.name).name
        test_text = test_upload.getvalue().decode("utf-8", errors="replace")

    ready = bool(source_text and bug_desc.strip())
    if st.button("▶ Run agent", type="primary", disabled=not ready):
        start_run(source_name, source_text, bug_desc.strip(), test_name, test_text)

    if not ready:
        st.caption("Provide a source file (upload or paste) and a bug description to run.")


def render_running() -> None:
    st.title("🛠️ Autonomous Coding Assistant")
    st.button("⏹ Stop agent", on_click=st.session_state.stop_event.set)

    drain_queue()
    render_log()

    thread: threading.Thread = st.session_state.agent_thread
    if not thread.is_alive():
        drain_queue()  # final flush after the thread exits
        st.session_state.running = False
        st.rerun()
    else:
        time.sleep(0.4)
        st.rerun()


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #
def main() -> None:
    if not st.session_state.keys_ready:
        render_setup_wizard()
        return

    render_sidebar()

    if st.session_state.get("running"):
        render_running()
        return

    render_inputs()
    if st.session_state.get("log"):  # a completed run is on screen
        render_log()
        render_final_panel()


main()
