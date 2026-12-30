"""Pure text slicing, line numbering, strict patching, and paste verification helpers for GUI editors."""

from __future__ import annotations

import difflib
from typing import Any


def slice_and_number_text(
    text: str,
    *,
    line_numbers: bool = False,
    start_line: int | None = None,
    end_line: int | None = None,
) -> dict[str, Any]:
    """Optionally slice a 1-indexed inclusive line range and/or prefix 1-indexed line numbers."""
    lines = text.splitlines()
    total_lines = len(lines)

    if not line_numbers and start_line is None and end_line is None:
        return {
            "text": text,
            "total_lines": total_lines,
            "start_line": 1 if total_lines > 0 else 0,
            "end_line": total_lines,
            "line_numbers": False,
        }

    if total_lines == 0:
        return {
            "text": "",
            "total_lines": 0,
            "start_line": 0,
            "end_line": 0,
            "line_numbers": bool(line_numbers),
        }

    s = max(1, int(start_line)) if start_line is not None else 1
    e = min(total_lines, int(end_line)) if end_line is not None else total_lines
    if s > e:
        return {
            "text": "",
            "total_lines": total_lines,
            "start_line": 0,
            "end_line": 0,
            "line_numbers": bool(line_numbers),
        }

    sliced = lines[s - 1 : e]
    if line_numbers:
        formatted = "\n".join(f"{idx}: {ln}" for idx, ln in enumerate(sliced, start=s))
    else:
        formatted = "\n".join(sliced)

    return {
        "text": formatted,
        "total_lines": total_lines,
        "start_line": s,
        "end_line": e,
        "line_numbers": bool(line_numbers),
    }


def apply_window_text_edits(
    original: str,
    *,
    edits: list[dict[str, Any]] | None = None,
    full_text: str | None = None,
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Validate and apply atomic edits (or full replacement) to a document copied from a GUI window."""
    has_edits = edits is not None and len(edits) > 0
    has_full = full_text is not None
    if has_edits and has_full:
        raise ValueError("Specify either `edits` or `full_text`, not both.")
    if not has_edits and not has_full:
        raise ValueError("Specify non-empty `edits` or `full_text`.")

    if original == "" and not allow_empty:
        raise ValueError(
            "Window copy returned empty text (the editor pane may not be focused, or the document is empty). "
            "Focus the editor pane first, or pass allow_empty=true to edit an empty buffer."
        )

    eol = "\r\n" if "\r\n" in original else "\n"
    orig_lf = original.replace("\r\n", "\n")
    cur = orig_lf
    applied_count = 0

    if has_full:
        cur = str(full_text).replace("\r\n", "\n")
        applied_count = 1
    else:
        for idx, item in enumerate(edits or []):
            if not isinstance(item, dict):
                raise ValueError(f"edit[{idx}] must be an object.")

            if "old_text" in item and item["old_text"] is not None:
                old_s = str(item["old_text"]).replace("\r\n", "\n")
                new_s = str(item.get("new_text", "")).replace("\r\n", "\n")
                replace_all = bool(item.get("replace_all", False))
                if old_s == "":
                    raise ValueError(f"edit[{idx}]: old_text must be non-empty.")
                cnt = cur.count(old_s)
                if cnt == 0:
                    raise ValueError(f"edit[{idx}]: old_text not found in window text.")
                if cnt > 1 and not replace_all:
                    raise ValueError(
                        f"edit[{idx}]: old_text matched {cnt} times; provide more surrounding context "
                        "or set replace_all=true."
                    )
                cur = cur.replace(old_s, new_s) if replace_all else cur.replace(old_s, new_s, 1)
                applied_count += 1
            elif "start_line" in item and item["start_line"] is not None:
                has_trailing_nl = cur.endswith("\n")
                lines = cur.splitlines()
                total = len(lines)
                s = int(item["start_line"])
                e = int(item["end_line"]) if item.get("end_line") is not None else s
                if s < 1 or e < s or e > total:
                    raise ValueError(f"edit[{idx}]: line range {s}..{e} out of bounds (1..{total}).")
                new_s = str(item.get("new_text", "")).replace("\r\n", "\n")
                rep_lines = [] if new_s == "" else new_s.splitlines()
                lines[s - 1 : e] = rep_lines
                cur = "\n".join(lines) + ("\n" if has_trailing_nl and lines else "")
                applied_count += 1
            elif "insert_at_line" in item and item["insert_at_line"] is not None:
                has_trailing_nl = cur.endswith("\n")
                lines = cur.splitlines()
                total = len(lines)
                pos = int(item["insert_at_line"])
                if pos < 1 or pos > total + 1:
                    raise ValueError(
                        f"edit[{idx}]: insert_at_line {pos} out of bounds (1..{total + 1})."
                    )
                raw_ins = item["text"] if "text" in item and item["text"] is not None else item.get("new_text", "")
                ins_s = str(raw_ins).replace("\r\n", "\n")
                ins_lines = [""] if ins_s == "" else ins_s.splitlines()
                lines[pos - 1 : pos - 1] = ins_lines
                cur = "\n".join(lines) + ("\n" if has_trailing_nl and lines else "")
                applied_count += 1
            else:
                raise ValueError(
                    f"edit[{idx}]: must specify `old_text`, `start_line`, or `insert_at_line`."
                )

    final_text = cur.replace("\n", "\r\n") if eol == "\r\n" else cur
    orig_lines = orig_lf.splitlines()
    new_lines = cur.splitlines()

    diff_lines = list(
        difflib.unified_diff(
            orig_lines,
            new_lines,
            fromfile="before",
            tofile="after",
            lineterm="",
            n=2,
        )
    )
    added = sum(1 for d in diff_lines if d.startswith("+") and not d.startswith("+++"))
    removed = sum(1 for d in diff_lines if d.startswith("-") and not d.startswith("---"))
    diff_preview = "\n".join(diff_lines[:40])
    if len(diff_lines) > 40:
        diff_preview += f"\n... ({len(diff_lines) - 40} more diff lines)"

    return {
        "new_text": final_text,
        "changed": final_text != original,
        "applied_edits": applied_count,
        "lines_before": len(orig_lines),
        "lines_after": len(new_lines),
        "added_lines": added,
        "removed_lines": removed,
        "diff_preview": diff_preview,
    }


def verify_pasted_text(expected: str, actual: str, original: str) -> dict[str, Any]:
    """Compare re-copied buffer against expected patched document (normalizing CRLF/LF)."""
    exp_n = expected.replace("\r\n", "\n")
    act_n = actual.replace("\r\n", "\n")
    orig_n = original.replace("\r\n", "\n")

    if act_n == exp_n:
        return {"verified": True}
    if act_n == orig_n and exp_n != orig_n:
        return {
            "verified": False,
            "mismatch_reason": "unchanged_buffer",
            "expected_chars": len(exp_n),
            "actual_chars": len(act_n),
        }
    if act_n == "" and exp_n != "":
        return {
            "verified": False,
            "mismatch_reason": "empty_verify_copy",
            "expected_chars": len(exp_n),
            "actual_chars": 0,
        }
    return {
        "verified": False,
        "mismatch_reason": "content_differs",
        "expected_chars": len(exp_n),
        "actual_chars": len(act_n),
    }
