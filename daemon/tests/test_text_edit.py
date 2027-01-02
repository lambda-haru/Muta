"""Unit tests for GUI text slicing, line numbering, strict editing, verification, and GUI-first prompts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from muta_daemon.agent_driver import (
    MUTA_API_TOOL_SPECS,
    _build_api_system_prompt,
    _build_desktop_prompt,
)
from muta_daemon.audit import AuditLogger
from muta_daemon.dbus_service import MutaDaemonService
from muta_daemon.policy import PolicyEngine
from muta_daemon.text_edit import (
    apply_window_text_edits,
    slice_and_number_text,
    verify_pasted_text,
)


def test_slice_and_number_text_variants() -> None:
    doc = "alpha\nbeta\ngamma\ndelta\n"

    plain = slice_and_number_text(doc)
    assert plain["text"] == doc
    assert plain["total_lines"] == 4
    assert plain["start_line"] == 1
    assert plain["end_line"] == 4
    assert plain["line_numbers"] is False

    numbered = slice_and_number_text(doc, line_numbers=True, start_line=2, end_line=3)
    assert numbered["text"] == "2: beta\n3: gamma"
    assert numbered["total_lines"] == 4
    assert numbered["start_line"] == 2
    assert numbered["end_line"] == 3
    assert numbered["line_numbers"] is True

    empty_slice = slice_and_number_text(doc, start_line=10, end_line=20)
    assert empty_slice["text"] == ""
    assert empty_slice["start_line"] == 0
    assert empty_slice["end_line"] == 0

    empty_doc = slice_and_number_text("", line_numbers=True)
    assert empty_doc["text"] == ""
    assert empty_doc["total_lines"] == 0


def test_apply_window_text_edits_all_modes_and_guards() -> None:
    doc = "line 1\nfoo bar\nfoo baz\nline 4\n"

    # 1. Exact single match
    r1 = apply_window_text_edits(doc, edits=[{"old_text": "foo bar", "new_text": "FOO BAR"}])
    assert r1["changed"] is True
    assert r1["applied_edits"] == 1
    assert "FOO BAR\nfoo baz" in r1["new_text"]
    assert r1["added_lines"] == 1
    assert r1["removed_lines"] == 1

    # 2. Ambiguous match rejected without replace_all
    with pytest.raises(ValueError, match="matched 2 times"):
        apply_window_text_edits(doc, edits=[{"old_text": "foo", "new_text": "qux"}])

    # 3. replace_all=True succeeds
    r_all = apply_window_text_edits(
        doc, edits=[{"old_text": "foo", "new_text": "qux", "replace_all": True}]
    )
    assert r_all["new_text"] == "line 1\nqux bar\nqux baz\nline 4\n"

    # 4. Line-range replacement + insert_at_line sequentially
    r_seq = apply_window_text_edits(
        doc,
        edits=[
            {"start_line": 2, "end_line": 3, "new_text": "replaced 2-3"},
            {"insert_at_line": 1, "text": "header"},
            {"insert_at_line": 5, "text": "footer"},
        ],
    )
    assert r_seq["new_text"] == "header\nline 1\nreplaced 2-3\nline 4\nfooter\n"
    assert r_seq["applied_edits"] == 3

    # 5. Empty buffer guard refuses unless allow_empty=True
    with pytest.raises(ValueError, match="empty text"):
        apply_window_text_edits("", full_text="hello")
    r_empty = apply_window_text_edits("", full_text="hello", allow_empty=True)
    assert r_empty["new_text"] == "hello"

    # 6. CRLF preservation
    crlf_doc = "a\r\nb\r\nc\r\n"
    r_crlf = apply_window_text_edits(crlf_doc, edits=[{"old_text": "b", "new_text": "B"}])
    assert r_crlf["new_text"] == "a\r\nB\r\nc\r\n"

    # 7. Verify helper
    assert verify_pasted_text("a\r\nB\r\n", "a\nB\n", "a\nb\n") == {"verified": True}
    assert verify_pasted_text("new", "old", "old")["mismatch_reason"] == "unchanged_buffer"
    assert verify_pasted_text("new", "", "old")["mismatch_reason"] == "empty_verify_copy"
    assert verify_pasted_text("new", "other", "old")["mismatch_reason"] == "content_differs"


def test_direct_api_desktop_edit_window_text_and_gui_first_prompts(tmp_path: Path) -> None:
    engine = PolicyEngine(tmp_path / "policy.toml")
    engine.set_profile("autonomous")
    audit = AuditLogger(tmp_path / "audit.jsonl")
    daemon = MutaDaemonService(policy=engine, audit=audit, allow_headless_fallback=True)
    daemon.compositor.is_available = lambda: False  # type: ignore[method-assign]

    # Simulated editor buffer
    editor_state: dict[str, Any] = {
        "text": "\\section{Intro}\nHello world\n\\end{document}\n",
        "selected_all": False,
        "keys": [],
        "commits": [],
        "ignore_commit": False,
    }

    def fake_copy(wid: int, select_all: bool = False) -> str:
        return str(editor_state["text"])

    def fake_call(method: str, params: Any = None, timeout_ms: int = 10000) -> tuple[Any, ...]:
        if method == "InjectKeyEvent":
            _wid, kv, pressed = params.unpack()
            editor_state["keys"].append((kv, pressed))
            if kv == ord("a") and pressed:
                editor_state["selected_all"] = True
            return ()
        if method == "CommitText":
            _wid, txt = params.unpack()
            editor_state["commits"].append(txt)
            if not editor_state["ignore_commit"]:
                editor_state["text"] = txt
            return ()
        return ()

    daemon.compositor.copy_text_from_window = fake_copy  # type: ignore[method-assign]
    daemon.compositor._call = fake_call  # type: ignore[method-assign]

    # 1. Read with line_numbers + range via desktop_clipboard
    clip = daemon._execute_agent_tool(
        "desktop_clipboard",
        {
            "mode": "copy_from_window",
            "window_id": 7,
            "select_all": True,
            "line_numbers": True,
            "start_line": 2,
            "end_line": 3,
        },
    )
    assert clip["text"] == "2: Hello world\n3: \\end{document}"
    assert clip["total_lines"] == 3

    # 2. Failed validation performs ZERO GUI mutations
    bad = daemon._execute_agent_tool(
        "desktop_edit_window_text",
        {"window_id": 7, "edits": [{"old_text": "NONEXISTENT", "new_text": "X"}]},
    )
    assert bad["error_code"] == "ERR_INVALID_ARGUMENT"
    assert editor_state["keys"] == []
    assert editor_state["commits"] == []

    # 3. Successful partial edit (default save=False -> no Ctrl+S; verify=True -> verified)
    res = daemon._execute_agent_tool(
        "desktop_edit_window_text",
        {
            "window_id": 7,
            "edits": [
                {"old_text": "Hello world", "new_text": "Hello Muta"},
                {"insert_at_line": 3, "text": "Extra line"},
            ],
        },
    )
    assert res["ok"] is True
    assert res["verified"] is True
    assert res["saved"] is False
    assert res["applied_edits"] == 2
    assert editor_state["text"] == "\\section{Intro}\nHello Muta\nExtra line\n\\end{document}\n"
    assert (ord("s"), True) not in editor_state["keys"]

    # 4. save=True injects Ctrl+S when verified
    res_save = daemon._execute_agent_tool(
        "desktop_edit_window_text",
        {
            "window_id": 7,
            "edits": [{"start_line": 2, "end_line": 2, "new_text": "Saved line"}],
            "save": True,
        },
    )
    assert res_save["ok"] is True
    assert res_save["verified"] is True
    assert res_save["saved"] is True
    assert (ord("s"), True) in editor_state["keys"]

    # 5. If paste fails to update buffer, verify catches it and refuses to Ctrl+S
    editor_state["keys"].clear()
    editor_state["ignore_commit"] = True
    res_fail = daemon._execute_agent_tool(
        "desktop_edit_window_text",
        {
            "window_id": 7,
            "edits": [{"old_text": "Saved line", "new_text": "Never applied"}],
            "save": True,
        },
    )
    assert res_fail["ok"] is False
    assert res_fail["verified"] is False
    assert res_fail["mismatch_reason"] == "unchanged_buffer"
    assert res_fail["saved"] is False
    assert (ord("s"), True) not in editor_state["keys"]

    # 6. Prompts reflect GUI-first principle and expose desktop_edit_window_text
    api_prompt = _build_api_system_prompt([7])
    cli_prompt = _build_desktop_prompt("edit slide", [7])
    assert "GUI-first" in api_prompt
    assert "desktop_edit_window_text" in api_prompt
    assert "GUI-FIRST" in cli_prompt
    assert "desktop_edit_window_text" in cli_prompt
    assert any(s["name"] == "desktop_edit_window_text" for s in MUTA_API_TOOL_SPECS)
