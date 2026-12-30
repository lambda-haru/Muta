"""Unit tests for per-session window context and Global window persistence in ChatStore."""

from __future__ import annotations

from pathlib import Path

from muta_daemon.chat_store import ChatStore


def test_chat_store_per_thread_and_global_window_persistence(tmp_path: Path) -> None:
    store_path = tmp_path / "chats.json"
    store = ChatStore(path=store_path)

    t1 = store.create_thread(driver="gemini-api", model="gemini-2.5-flash")
    assert t1.window_contexts == []

    ok = store.set_thread_windows(
        t1.id,
        [
            {
                "window_id": 101,
                "owner": "OWNER_SHARED",
                "readable": True,
                "app_id": "com.microsoft.VSCode",
                "title": "slide.tex",
                "login_session": "boot1:sess1:1000:42",
            },
            # Unshared OWNER_USER entry must be filtered out
            {
                "window_id": 102,
                "owner": "OWNER_USER",
                "readable": False,
                "app_id": "org.gnome.Nautilus",
                "title": "Files",
                "login_session": "boot1:sess1:1000:42",
            },
            # Read-only OWNER_USER entry is preserved
            {
                "window_id": 103,
                "owner": "OWNER_USER",
                "readable": True,
                "app_id": "org.mozilla.firefox",
                "title": "Docs",
                "login_session": "boot1:sess1:1000:42",
            },
        ],
    )
    assert ok is True

    # Creating a new thread does NOT reuse t1 because t1 already has window_contexts
    t2 = store.create_thread(driver="gemini-api", model="gemini-2.5-flash")
    assert t2.id != t1.id
    assert t2.window_contexts == []

    # Same window_id can be attached to multiple threads independently
    assert store.set_thread_windows(
        t2.id,
        [
            {
                "window_id": 101,
                "owner": "OWNER_AI",
                "readable": True,
                "app_id": "com.microsoft.VSCode",
                "title": "slide.tex",
                "login_session": "boot1:sess1:1000:42",
            }
        ],
    )

    # Global windows are stored separately at root level
    saved_globals = store.set_global_windows([
        {
            "window_id": 200,
            "owner": "OWNER_SHARED",
            "readable": True,
            "app_id": "com.mitchellh.ghostty",
            "title": "Terminal",
            "login_session": "boot1:sess1:1000:42",
        }
    ])
    assert len(saved_globals) == 1
    assert saved_globals[0]["window_id"] == 200

    # Reload from disk and verify full fidelity + summary window_count
    reloaded = ChatStore(path=store_path)
    assert reloaded.get_global_windows() == saved_globals

    rt1 = reloaded.get_thread(t1.id)
    rt2 = reloaded.get_thread(t2.id)
    assert rt1 is not None and len(rt1["window_contexts"]) == 2
    assert rt1["window_contexts"][0]["owner"] == "OWNER_SHARED"
    assert rt1["window_contexts"][1]["owner"] == "OWNER_USER"
    assert rt1["window_contexts"][1]["readable"] is True
    assert rt2 is not None and len(rt2["window_contexts"]) == 1
    assert rt2["window_contexts"][0]["owner"] == "OWNER_AI"

    summaries = {s["id"]: s for s in reloaded.list_threads()["threads"]}
    assert summaries[t1.id]["window_count"] == 2
    assert summaries[t2.id]["window_count"] == 1
