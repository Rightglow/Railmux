from __future__ import annotations

import json
from pathlib import Path
import threading
from unittest.mock import Mock

import pytest
import urwid

from railmux import prompt_search
from railmux.models import Project, SessionMeta
from railmux.prompt_search import PromptSource
from railmux.ui.app import App, _Running
from railmux.ui.quick_open import QuickOpen, SessionChoice
from railmux.ui.running_pane import RunningSessionsPane


def test_quick_open_search_and_views_use_the_selected_exact_action():
    open_claude, open_devin, close = Mock(), Mock(), Mock()
    choices = [
        SessionChoice(("saved", "claude", "old"), "Settings", "Claude Code",
                      "Railmux", "Saved", open_claude, starred=True),
        SessionChoice(("running", "devin", "dv-work"), "Upgrade", "Devin",
                      "Railmux", "Running in pane 2", open_devin),
    ]
    modal = QuickOpen(choices, close, "Pane 1")
    size = (55, 12)
    assert b"Saved sessions open in Pane 1" in b"\n".join(modal.render(size).text)
    for char in "devin":
        modal.keypress(size, char)
    assert b"Settings" not in b"\n".join(modal.render(size).text)
    modal.keypress(size, "tab")
    modal.keypress(size, "enter")
    close.assert_called_once_with()
    open_devin.assert_called_once_with()
    open_claude.assert_not_called()


def test_quick_open_marks_keyboard_and_wheel_selection_while_search_has_focus():
    open_first, open_second = Mock(), Mock()
    modal = QuickOpen([
        SessionChoice(("saved", "codex", "first"), "First", "Codex",
                      "Railmux", "Saved", open_first),
        SessionChoice(("saved", "codex", "second"), "Second", "Codex",
                      "Railmux", "Saved", open_second),
    ], Mock(), "Pane 1")
    size = (55, 12)

    def marked_result():
        canvas = modal.render(size, focus=True)
        assert canvas.cursor is not None and canvas.cursor[1] == 2
        rows = [row.decode() for row in canvas.text]
        marked, = (line for line in rows if "› [Codex · Saved]" in line)
        return marked, next(index for index, line in enumerate(rows) if line == marked)

    assert "First" in marked_result()[0]
    modal.keypress(size, "down")
    assert "Second" in marked_result()[0]
    modal.keypress(size, "up")
    line, index = marked_result()
    assert "First" in line
    assert modal.mouse_event(size, "mouse press", 5, 10, index, True)
    assert "Second" in marked_result()[0]

    modal.keypress(size, "enter")
    open_first.assert_not_called()
    open_second.assert_called_once_with()


def test_running_scope_and_quick_open_keep_foreign_and_unavailable_live_agents():
    app = App.__new__(App)
    app._active_mode_key = "codex"
    app._running_pane = RunningSessionsPane(Mock())
    app._set_status = Mock()
    app._on_running_select = Mock()
    app._on_session_select = Mock()
    app._favorite_ids_for_view = lambda: {"starred"}
    app._launchable_mode_keys = lambda: ("claude",)
    app._renames = Mock()
    app._renames.get.return_value = None
    app._codex_lineage_ids = lambda key: {key}
    project = Project(Path("/project"), "project", Path("/hist"), 2, 0)
    devin = _Running("live", "dv-live", "project/Live", project=project, session_type="devin")
    codex = _Running("other", "cx-other", "project/Other", project=project, session_type="codex")
    app._running = {"live": devin, "other": codex}
    star = SessionMeta(project, "starred", Path("/hist/starred.jsonl"), "Starred", 1, 0, 12)

    app._render_running_pane()
    assert app._running_pane.section_count == "1"
    app._toggle_running_scope()
    assert app._running_pane.sidebar_scope == "All"
    assert app._running_pane.section_count == "2"

    choices = app._quick_open_choices((star,))
    assert [choice.provider for choice in choices] == ["Devin", "Codex", "Claude"]
    assert choices[-1].starred
    choices[-1].on_open()
    app._on_session_select.assert_called_once_with(star)
    choices[0].on_open()
    assert app._on_running_select.call_args.args[0].tmux_name == "dv-live"
    del app._running["live"]
    choices[0].on_open()
    assert app._on_running_select.call_count == 1


def test_quick_open_highlights_provider_workspace_state_and_matched_terms():
    from railmux.fuzzy import fuzzy_match_positions

    assert fuzzy_match_positions(["fp8"], "flash fp8 kernel") == {6, 7, 8}
    assert fuzzy_match_positions(["f8"], "fp8") == {0, 2}

    choices = [
        SessionChoice(("running", "devin", "dv-1"), "Tune fp8 kernel", "Devin",
                      "workspace", "Running", Mock(), starred=True),
        SessionChoice(("saved", "codex", "cx-1"), "Review fp8 patch", "Codex",
                      "railmux", "Saved", Mock()),
    ]
    modal = QuickOpen(choices, Mock(), "Pane 1")
    size = (64, 14)
    for ch in "fp8":
        modal.keypress(size, ch)

    canvas = modal.render(size, focus=True)
    attrs_by_text: dict[str, set[str]] = {}
    for row in canvas.content():
        for attr, _cs, chunk in row:
            text = chunk.decode("utf-8", errors="replace")
            if attr is not None:
                attrs_by_text.setdefault(text, set()).add(str(attr))

    # Active first row uses search_match_focus on "fp8".
    assert "search_match_focus" in attrs_by_text.get("fp8", set())
    # Inactive second row uses provider tint, workspace tint, and search_match on "fp8".
    assert "search_match" in attrs_by_text.get("fp8", set())
    assert "search_provider_codex" in attrs_by_text.get("Codex", set())
    assert "search_workspace" in attrs_by_text.get("railmux", set())


def test_quick_open_command_palette_triggers_on_gt_and_executes_selected():
    from railmux.ui.quick_open import CommandChoice

    ran: list[str] = []
    close = Mock()
    commands = [
        CommandChoice("Toggle left sidebar", "F9", "Hide or show sidebar", lambda: ran.append("sidebar")),
        CommandChoice("Cycle layout", "F8", "Single or split", lambda: ran.append("layout")),
    ]
    choices = [
        SessionChoice(("saved", "devin", "dv-1"), "Tune fp8", "Devin", "workspace", "Saved", Mock()),
    ]
    modal = QuickOpen(choices, close, "Pane 1", commands=commands)
    size = (70, 14)

    # Empty query shows hint row while keeping the first real session selectable.
    initial = b"\n".join(modal.render(size, focus=True).text).decode()
    assert "Tip: type >" in initial
    assert "› [Devin · Saved]" in initial

    # Typing ">" immediately switches into command palette (no space required).
    for ch in ">lay":
        modal.keypress(size, ch)
    palette = b"\n".join(modal.render(size, focus=True).text).decode()
    assert "Cycle layout" in palette
    assert "Toggle left sidebar" not in palette

    modal.keypress(size, "enter")
    close.assert_called_once_with()
    assert ran == ["layout"]


def test_quick_open_ranks_results_and_shows_truncation_footer():
    choices = [
        SessionChoice(("saved", "devin", "s-fuzzy"), "f_o_o_p_8 misc", "Devin", "ws", "Saved", Mock()),
        SessionChoice(("saved", "devin", "s-sub"), "tune fp8 kernel", "Devin", "ws", "Saved", Mock()),
        SessionChoice(("saved", "devin", "s-prefix"), "fp8 bench", "Devin", "ws", "Saved", Mock()),
        SessionChoice(("saved", "devin", "s-star"), "other fp8 note", "Devin", "ws", "Saved", Mock(), starred=True),
        SessionChoice(("running", "devin", "r-live"), "live fp8 run", "Devin", "ws", "Running", Mock()),
    ]
    modal = QuickOpen(choices, Mock(), "Pane 1")
    size = (70, 14)
    for ch in "fp8":
        modal.keypress(size, ch)
    assert [c.identity[2] for c in modal._shown] == [
        "s-prefix", "r-live", "s-star", "s-sub", "s-fuzzy",
    ]

    # >80 matches appends a transparent truncation footer row.
    many = [
        SessionChoice(("saved", "devin", f"s-{i}"), f"fp8 session {i}", "Devin", "ws", "Saved", Mock())
        for i in range(95)
    ]
    modal_many = QuickOpen(many, Mock(), "Pane 1")
    for ch in "fp8":
        modal_many.keypress(size, ch)
    assert len(modal_many._shown) == 80
    last_row_text = b"".join(modal_many._rows[-1].render((70,)).text).decode()
    assert "Showing 80 of 95" in last_row_text


def test_query_selects_exact_title_but_refresh_keeps_manual_selection():
    choices = [
        SessionChoice(("running", "cursor", "live"), "Build logs review", "Cursor",
                      "work", "Running", Mock(), starred=True),
        SessionChoice(("saved", "codex", "exact"), "Build logs", "Codex",
                      "work", "Saved", Mock()),
    ]
    modal = QuickOpen(choices, Mock(), "Pane 1")
    size = (50, 12)
    assert modal._selected() == choices[0]
    for ch in "build LOGS":
        modal.keypress(size, ch)
    assert modal._selected() == choices[1]
    modal.keypress(size, "down")
    modal.set_choices(choices, loading=False)
    modal.keypress(size, "enter")
    choices[0].on_open.assert_called_once()
    choices[1].on_open.assert_not_called()


@pytest.mark.parametrize("width", [15, 16, 17, 21, 22, 49])
def test_quick_open_renders_cjk_query_and_keeps_scope_after_resize(width, tmp_path):
    source = PromptSource("cursor", "demo", tmp_path / "demo")
    choice = SessionChoice(("running", "cursor", "demo"), "Review", "Cursor",
                           "app", "Running", Mock(), source=source)
    modal = QuickOpen([choice], Mock(), "Pane 1")
    text = "如何调整终端配色和字号"
    modal._prompts[source] = prompt_search.Prompts((text,), text.lower())
    size = (width, 15)
    modal.render(size, True)
    for key in "终端配色":
        modal.keypress(size, key)
        assert modal.render(size, True).cursor is not None
    assert modal._selected() == choice
    modal.keypress(size, "tab")
    assert modal._selected() == choice  # Running
    wide = b"\n".join(modal.render((52, 15), True).text)
    assert b"< Running" in wide
    modal.render(size, True)
    assert modal._edit.edit_text == "终端配色"
    modal.keypress(size, "enter")
    choice.on_open.assert_called_once()


def test_input_hits_rank_after_titles_and_open_exact_live_pane(tmp_path, monkeypatch):
    app = App.__new__(App)
    app._active_mode_key = "cursor"
    app._favorite_ids_for_view = lambda: {"middle"}
    app._launchable_mode_keys = lambda: ("cursor",)
    app._renames = Mock()
    app._renames.get.return_value = None
    app._on_running_select = Mock()
    app._on_session_select = Mock()
    project = Project(tmp_path, "demo", Path(), 4, 0)
    app._running = {"first": _Running("first", "cu-live", "demo/Keyboard", project, session_type="cursor")}
    inputs = {"first": ["请核对这个很长的例子：光标定位", "done"], "last": ["begin", "光标定位"],
              "middle": ["start", "光标定位", "finish"], "title": ["unrelated"]}
    rows = []
    for key, texts in inputs.items():
        path = tmp_path / f"{key}.jsonl"
        path.write_text("".join(json.dumps({"role": "user", "message": {
            "content": [{"type": "text", "text": text}]}}) + "\n" for text in texts))
        rows.append(SessionMeta(project, key, path, "光标定位" if key == "title" else key,
                                1, 0, 1, session_type="cursor"))
    app._cursor_sessions = lambda: rows
    choices = app._quick_open_choices(())
    assert len(choices) == 4
    reads = []
    load = prompt_search.load_prompts

    def record(source, **kwargs):
        reads.append(threading.current_thread())
        return load(source, **kwargs)

    monkeypatch.setattr(prompt_search, "load_prompts", record)
    loop = urwid.MainLoop(urwid.SolidFill())
    modal = QuickOpen(choices, Mock(), "Pane 1", loop=loop)
    loop.widget = urwid.Overlay(modal, loop.widget, "center", 60, "middle", 18)
    assert not reads
    modal._edit.set_edit_text("光标")
    modal._edit.set_edit_text("光标定位")
    assert [c.identity[2] for c in modal._shown] == ["title"]

    def wait_for_scan(loop, _):
        if modal._searching:
            loop.set_alarm_in(0.02, wait_for_scan)
        else:
            raise urwid.ExitMainLoop()

    loop.set_alarm_in(0.02, wait_for_scan)
    loop.set_alarm_in(3, lambda *_: pytest.fail("prompt worker timed out"))
    loop.event_loop.run()
    # A title match never needs its transcript for this query.
    assert len(reads) == 3 and all(t is not threading.current_thread() for t in reads)
    assert [c.identity[2] for c in modal._shown] == ["title", "cu-live", "last", "middle"]
    size = (60, 18)
    modal._edit.set_edit_text("Cursor 光标定位")
    modal.keypress(size, "tab")
    assert [c.identity[2] for c in modal._shown] == ["cu-live"]
    canvas = modal.render(size, focus=True)
    assert any(attr == "search_match_focus" and text.decode() == "光标定位"
               for row in canvas.content() for attr, _, text in row)
    narrow = b"\n".join(modal.render((29, 13), focus=True).text).decode()
    assert "Keyboard" in narrow and "You:" in narrow and "光标定位" in narrow
    modal.keypress(size, "tab")
    assert [c.identity[2] for c in modal._shown] == ["middle"]
    modal.keypress(size, "tab")
    modal.keypress(size, "home")
    modal.keypress(size, "down")
    modal.keypress(size, "enter")
    assert app._on_running_select.call_args.args[0].tmux_name == "cu-live"
    app._on_session_select.assert_not_called()
    app._running["duplicate"] = _Running("first", "cu-other", "demo/Other", project, session_type="cursor")
    ambiguous = app._quick_open_choices(())
    assert all(c.source is None for c in ambiguous if c.identity[0] == "running")
    assert not any(c.identity == ("saved", "cursor", "first") for c in ambiguous)


def test_stale_prompt_scan_cannot_repopulate_commands_or_replacement_snapshot(tmp_path, monkeypatch):
    from queue import SimpleQueue
    from types import SimpleNamespace
    from railmux.ui.quick_open import CommandChoice

    source = PromptSource("cursor", "old", tmp_path / "old")
    choice = SessionChoice(("saved", "cursor", "old"), "Old", "Cursor", "demo", "Saved", Mock(), source=source)
    loop = Mock()
    scan = SimpleNamespace(results=SimpleQueue(), cancelled=threading.Event(), total=1)
    start = Mock(return_value=scan)
    monkeypatch.setattr("railmux.ui.quick_open.PromptScan", start)
    modal = QuickOpen([choice], Mock(), "Pane 1", commands=[CommandChoice("Help", "?", "", Mock())], loop=loop)
    loop.widget.top_w = modal
    modal._edit.set_edit_text(">help")
    start.assert_not_called()
    modal._edit.set_edit_text("needle")
    scan.results.put(prompt_search.PromptBatch(1, (), ((0, 0, "needle"),)))
    modal._edit.set_edit_text(">help")
    modal._poll_prompts(loop, scan)
    assert modal._selected_command().name == "Help" and not modal._shown
    modal.set_choices([], loading=False)
    assert scan.cancelled.is_set()
    modal._edit.set_edit_text("needle")
    modal._poll_prompts(loop, scan)
    assert not modal._shown and not modal._prompts


def test_old_input_results_are_progressive_bounded_and_keep_selection(tmp_path, monkeypatch):
    choices = [
        SessionChoice(("saved", "cursor", str(i)), f"Title {i}", "Cursor", "demo", "Saved",
                      Mock(), source=PromptSource("cursor", str(i), tmp_path / str(i)))
        for i in range(620)
    ]
    release = threading.Event()
    cold = []

    def read(source, *, cache):
        i = int(source.session_id)
        if i >= 512:
            cold.append(i)
            assert not cache and release.wait(3)
        if i in (0, 1, 512, 619):
            lines = ("needle",) if i >= 512 else ("opening", "needle")
            return prompt_search.Prompts(lines, "\n".join(lines))
        return None

    monkeypatch.setattr(prompt_search, "load_prompts", read)
    loop = urwid.MainLoop(urwid.SolidFill())
    modal = QuickOpen(choices, Mock(), "Pane 1", loop=loop)
    loop.widget = urwid.Overlay(modal, loop.widget, "center", 60, "middle", 18)
    modal._edit.set_edit_text("needle")

    def check(loop, _):
        if not modal._searching:
            raise urwid.ExitMainLoop()
        if modal._shown and not release.is_set():
            assert modal._shown == choices[:2]
            modal.keypress((60, 18), "down")
            release.set()
        loop.set_alarm_in(0.02, check)

    loop.set_alarm_in(0.02, check)
    loop.set_alarm_in(3, lambda *_: pytest.fail("scan stalled"))
    loop.event_loop.run()
    assert modal._shown == [choices[512], choices[619], *choices[:2]]
    assert modal._selected() == choices[1]
    assert cold == list(range(512, 620))
    assert len(modal._prompts) == 512
    for width in (29, 34, 42, 64, 78, 29):
        canvas = modal.render((width, 13), focus=True)
        assert canvas.cursor[1] == 2 and canvas.rows() == 13
        assert b"You: needle" in b"\n".join(canvas.text)


def test_late_batch_cannot_evict_selected_action_or_leak_across_text_edits(tmp_path, monkeypatch):
    from queue import SimpleQueue
    from types import SimpleNamespace

    choices = [SessionChoice(("saved", "cursor", str(i)), str(i), "Cursor", "demo", "Saved",
                             Mock(), source=PromptSource("cursor", str(i), tmp_path / str(i)))
               for i in range(100)]
    loop = Mock()
    monkeypatch.setattr("railmux.ui.quick_open.PromptScan", lambda requests: SimpleNamespace(
        results=SimpleQueue(), cancelled=threading.Event(), total=len(requests)))
    modal = QuickOpen(choices, Mock(), "Pane 1", loop=loop)
    loop.widget.top_w = modal
    modal._edit.set_edit_text("stale")
    stale = modal._scan
    stale.results.put(prompt_search.PromptBatch(1, (), ((0, 0, "stale"),)))
    modal._edit.set_edit_text("needle")
    modal._poll_prompts(loop, stale)
    assert not modal._shown and stale.cancelled.is_set()
    current = modal._scan
    current.results.put(prompt_search.PromptBatch(2, (), ((0, 2, "needle"), (1, 2, "needle"))))
    modal._poll_prompts(loop, current)
    modal.keypress((60, 18), "down")
    current.results.put(prompt_search.PromptBatch(100, (), tuple((i, 0, "needle") for i in range(2, 100))))
    current.results.put(None)
    modal._poll_prompts(loop, current)
    assert modal._total == 100 and len(modal._shown) == 80
    assert modal._shown[0] == choices[2]
    modal.keypress((60, 18), "enter")
    choices[1].on_open.assert_called_once()


def test_peek_is_explicit_three_lines_and_does_not_replace_open_or_search_space(tmp_path):
    source = PromptSource("cursor", "demo", tmp_path / "demo")
    choice = SessionChoice(("saved", "cursor", "demo"), "Example", "Cursor", "app",
                           "Saved", Mock(), source=source)
    modal = QuickOpen([choice], Mock(), "Pane 1")
    lines = ("first", "修改 光标", "next", "newer")
    modal._prompts[source] = prompt_search.Prompts(lines, "\n".join(lines))
    size = (29, 13)
    for key in "Cursor 光标":
        modal.keypress(size, key)
    assert modal._edit.edit_text == "Cursor 光标"
    assert "Before:" not in b"\n".join(modal.render(size, True).text).decode()
    modal.keypress(size, "f3")
    for width in (29, 64, 34):
        canvas = modal.render((width, 13), True)
        rows = [row.decode() for row in canvas.text]
        assert "Match: 修改 光标" in rows[-4]
        assert "Before: first" in rows[-3] and "After: next" in rows[-2]
        assert canvas.cursor[1] == 2 and "newer" not in "\n".join(rows)
    modal.keypress(size, "f3")
    assert b"Before:" not in b"\n".join(modal.render(size, True).text)
    modal.keypress(size, "f3")
    modal.keypress(size, "enter")
    choice.on_open.assert_called_once()


def test_peek_loads_only_requested_title_in_worker_and_discards_stale_reads(tmp_path, monkeypatch):
    reads = []
    choices = [
        SessionChoice(("saved", "cursor", key), key, "Cursor", "app", "Saved", Mock(),
                      source=PromptSource("cursor", key, tmp_path / key))
        for key in ("alpha", "beta")
    ]

    def read(source, *, cache):
        assert threading.current_thread() is not threading.main_thread()
        assert not cache
        reads.append(source.session_id)
        return prompt_search.Prompts(("old", "new"), "old\nnew")

    monkeypatch.setattr("railmux.ui.quick_open.load_prompts", read)
    loop = Mock()
    modal = QuickOpen(choices, Mock(), "Pane 1", loop=loop)
    loop.widget.top_w = modal
    size = (42, 14)
    modal.keypress(size, "down")
    modal.keypress(size, "up")
    loop.set_alarm_in.assert_not_called()
    modal.keypress(size, "f3")
    poll = loop.set_alarm_in.call_args.args[1]
    poll(loop, None)
    modal._preview_reader.join(2)
    modal.keypress(size, "down")
    poll(loop, None)
    assert reads == ["alpha"] and b"Latest:" not in b"\n".join(modal.render(size, True).text)
    modal.keypress(size, "f3")
    poll = loop.set_alarm_in.call_args.args[1]
    poll(loop, None)
    modal._preview_reader.join(2)
    poll(loop, None)
    assert reads == ["alpha", "beta"]
    assert b"Latest: new" in b"\n".join(modal.render(size, True).text)
    modal.keypress(size, "tab")
    assert b"Latest:" not in b"\n".join(modal.render(size, True).text)
    assert not any(c.on_open.called for c in choices)


def test_peek_unbound_pane_does_not_guess_history_from_its_title():
    loop = Mock()
    open_pane = Mock()
    modal = QuickOpen([SessionChoice(("running", "cursor", "pane"), "Unverified", "Cursor",
                                     "demo", "Running", open_pane)], Mock(), "Pane 1", loop=loop)
    size = (46, 14)
    modal.keypress(size, "f3")
    assert b"No saved inputs available" in b"\n".join(modal.render(size, True).text)
    loop.set_alarm_in.assert_not_called()
    open_pane.assert_not_called()


def test_app_quick_open_commands_all_bind_existing_methods():
    from unittest.mock import MagicMock

    app = App.__new__(App)
    app._active_mode_key = "devin"
    app._launchable_mode_keys = lambda: ("claude", "codex", "devin")
    app._running = {}
    app._settings = MagicMock(notification_sound_policy="off")
    app._settings.set_notification_sound_policy.return_value = True
    app._set_status = MagicMock()
    app._switch_mode = MagicMock()
    app._toggle_agent_fullscreen = MagicMock()
    app._rotate_split = MagicMock()
    app._launch_new_session = MagicMock()
    app._open_options_modal = MagicMock()
    app._toggle_sessions_scope = MagicMock()
    app._toggle_running_scope = MagicMock()
    app._toggle_sidebar_pane_zoom = MagicMock()
    app._open_help_modal = MagicMock()
    app._open_quit_confirm = MagicMock()

    commands = app._quick_open_commands()
    assert any(c.name == "Switch mode: Claude" for c in commands)
    assert any(c.name == "Switch mode: Codex" for c in commands)
    for cmd in commands:
        cmd.on_run()
    app._switch_mode.assert_any_call("claude")
    app._switch_mode.assert_any_call("codex")

    # Unavailable modes (e.g. Devin on native Windows) are omitted from > commands.
    app._active_mode_key = "claude"
    app._launchable_mode_keys = lambda: ("claude", "codex")
    win_commands = app._quick_open_commands()
    assert any(c.name == "Switch mode: Codex" for c in win_commands)
    assert not any(c.name == "Switch mode: Devin" for c in win_commands)


def test_overview_filters_and_details_are_shared_without_opening_sessions():
    from railmux.models import AttentionCategory, AttentionState
    from railmux.ui.running_pane import RunningEntry

    alert = AttentionState(AttentionCategory.UNKNOWN_ERROR, "Check account permissions")
    entries = [
        RunningEntry("cc-a", "a", "done", alert),
        RunningEntry("cx-b", "b", "done"),
        RunningEntry("dv-c", "c", "busy"),
    ]
    choices = [
        SessionChoice(("running", "agent", e.tmux_name), e.label, "Agent", "demo",
                      "Running", Mock(), running=e) for e in entries
    ]
    modal = QuickOpen(choices, Mock(), "Pane 1")
    size = (72, 20)
    modal.keypress(size, "f2")
    assert modal._shown == choices[:1]
    assert b"Check account permissions" in b"".join(modal.render(size).text)
    modal._edit.set_edit_text("notfound")
    empty = b"".join(modal.render(size).text)
    assert b"Check account" not in empty and b"Needs you (0)" in empty
    modal._edit.set_edit_text("")
    modal.set_choices(choices[::-1], loading=False)
    assert modal._selected() == choices[0]
    for width in (40, 24, 72):
        modal.render((width, 10), focus=True)
    lines = [row.decode() for row in modal.render(size, focus=True).text]
    y = next(i for i, row in enumerate(lines) if "F2 Needs you" in row)
    for action in ("mouse press", "mouse release"):
        modal.mouse_event(size, action, 1, lines[y].index("F2"), y, True)
    modal.keypress(size, "b")
    assert modal._edit.get_edit_text() == "b"
    assert modal._shown == choices[1:2]
    assert b"Unread" in b"".join(modal.render(size).text)
    for c in choices:
        c.on_open.assert_not_called()
    modal.keypress(size, "enter")
    choices[1].on_open.assert_called_once_with()
