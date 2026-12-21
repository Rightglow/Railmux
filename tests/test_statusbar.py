"""Status-bar state machine (level classification, TTL expiry, idle tips) plus
the HintBar/ButtonBar footer widgets. The status text itself is rendered into
the outer tmux bar (see test_tmux_status.py), not an in-pane widget."""
from unittest.mock import MagicMock

import pytest
import urwid

from railmux.config import Config
from railmux.ui import app as app_mod
from railmux.ui.statusbar import TIPS, ButtonBar, HintBar


@pytest.fixture
def app(tmp_path, monkeypatch):
    from railmux import restart_state
    ch = tmp_path / ".claude"
    (ch / "projects").mkdir(parents=True)
    # App startup normally re-adopts real detached tmux sessions. Status tests
    # must not inherit the developer machine's external tmux/Codex state or
    # depend on which optional command-line tools the test runner installed.
    monkeypatch.setattr(
        app_mod.App, "_discover_orphans",
        lambda self, state=None, **kwargs: True)
    monkeypatch.setattr(
        app_mod.App, "_discover_legacy_running", lambda self, **kwargs: 0)
    monkeypatch.setattr(restart_state, "capture_outer_identity", lambda: None)
    monkeypatch.setattr(
        app_mod.App, "_portable_state_path",
        staticmethod(lambda: tmp_path / "portable.json"),
    )
    monkeypatch.setattr(
        restart_state, "legacy_state_path", lambda: tmp_path / "legacy.json")
    monkeypatch.setattr(app_mod.tmux_ctl, "has_tmux", lambda: True)
    real_which = app_mod.shutil.which
    monkeypatch.setattr(
        app_mod.shutil,
        "which",
        lambda command: "/test/bin/claude"
        if command == "claude" else real_which(command),
    )
    return app_mod.App(
        claude_home=ch,
        config=Config(codex_home=str(tmp_path / ".codex")),
        auto_launched=False,
    )


@pytest.fixture
def clock(monkeypatch):
    """A controllable monotonic clock for railmux.ui.app."""
    now = {"t": 1000.0}
    monkeypatch.setattr(app_mod.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def shown(app, monkeypatch):
    """Record the text handed to the tmux status renderer — railmux's only status
    surface now that the in-pane StatusBar widget is gone. ``shown[-1]`` is what
    the bar currently displays."""
    seen: list[str] = []
    monkeypatch.setattr(
        app, "_render_status_to_tmux",
        lambda text, level="info", refresh=True: seen.append(text))
    return seen


# ── level auto-classification ────────────────────────────────────────────

def test_set_status_classifies_error(app, clock):
    app._set_status("ERROR: tmux not found")
    assert app._status_level == "error"


def test_set_status_classifies_warn(app, clock):
    app._set_status("WARNING: claude not on PATH")
    assert app._status_level == "warn"
    app._set_status("Failed to rename: boom")
    assert app._status_level == "warn"
    app._set_status("failed to re-attach")
    assert app._status_level == "warn"


def test_set_status_classifies_info(app, clock):
    app._set_status("→ new session in proj")
    assert app._status_level == "info"


def test_set_status_explicit_level_overrides_prefix(app, clock):
    app._set_status("ERROR-looking but forced tip", level="tip")
    assert app._status_level == "tip"


def test_success_status_has_a_short_acknowledgement_ttl(app, clock):
    app._set_status("Copied title", level="success")

    assert app._status_level == "success"
    assert app._STATUS_TTL["success"] < app._STATUS_TTL["info"]


# ── TTL expiry → idle tips ───────────────────────────────────────────────

def test_info_message_holds_then_falls_back_to_tip(app, clock, shown):
    app._set_status("→ opened session X")
    # Within TTL: message is held, not clobbered.
    clock["t"] += app._STATUS_TTL["info"] - 0.1
    app._update_status()
    assert app._status_text == "→ opened session X"
    # Past TTL: drops to idle, shows a tip.
    clock["t"] += 1.0
    app._update_status()
    assert app._status_text is None
    assert shown[-1] in TIPS


def test_deleting_info_does_not_expire_while_worker_is_pending(
        app, clock, shown):
    worker = MagicMock()
    worker.is_alive.return_value = True
    app._delete_thread = worker
    app._delete_result = None
    app._delete_progress_text = "Deleting “Windows railmux support”…"
    app._set_status(app._delete_progress_text)

    clock["t"] += app._STATUS_TTL["info"] + 100.0
    app._update_status()

    assert app._status_text == "Deleting “Windows railmux support”…"
    assert app._status_since == clock["t"]
    assert shown[-1] == "Deleting “Windows railmux support”…"


def test_deleting_status_normalizes_and_bounds_session_name():
    assert app_mod.App._deleting_status("  standard   railmux  ") == (
        "Deleting “standard railmux”…"
    )
    rendered = app_mod.App._deleting_status("x" * 80)
    assert rendered == f"Deleting “{'x' * 39}…”…"


def test_error_is_sticky(app, clock):
    app._set_status("ERROR: tmux missing")
    clock["t"] += 10_000
    app._update_status()
    assert app._status_text == "ERROR: tmux missing"  # never expires on its own


def test_refresh_does_not_clobber_fresh_message(app, clock):
    """Regression: a refresh tick used to overwrite one-shot messages with the
    focus hint before the user could read them. It must now leave a still-valid
    message untouched."""
    app._set_status("→ opened session X")
    app._refresh()
    assert app._status_text == "→ opened session X"


def test_warn_holds_past_info_ttl(app, clock):
    app._set_status("Failed to do the thing")
    clock["t"] += app._STATUS_TTL["info"] + 0.1  # past info TTL...
    app._update_status()
    assert app._status_text == "Failed to do the thing"  # ...but warn still holds


# ── minimum-hold: severity floor against clobbering ──────────────────────

def test_error_not_clobbered_by_info_within_hold(app, clock):
    app._set_status("ERROR: tmux gone")
    clock["t"] += app._STATUS_MIN_HOLD["error"] - 0.1
    app._set_status("Project: foo (3 sessions)")  # lower severity, too soon
    assert app._status_text == "ERROR: tmux gone"
    assert app._status_level == "error"


def test_error_replaceable_by_info_after_hold(app, clock):
    app._set_status("ERROR: tmux gone")
    clock["t"] += app._STATUS_MIN_HOLD["error"] + 0.1
    app._set_status("Project: foo (3 sessions)")
    assert app._status_text == "Project: foo (3 sessions)"


def test_warn_hold_is_shorter_than_error(app, clock):
    # warn clears sooner than error would: info replaces it past the warn hold
    # but (by construction) still within the error hold window.
    assert app._STATUS_MIN_HOLD["warn"] < app._STATUS_MIN_HOLD["error"]
    app._set_status("Failed to X")
    clock["t"] += app._STATUS_MIN_HOLD["warn"] + 0.1
    app._set_status("routine info")
    assert app._status_text == "routine info"


def test_higher_severity_overrides_immediately(app, clock):
    app._set_status("routine info")
    app._set_status("ERROR: boom")  # same tick, no time passes
    assert app._status_text == "ERROR: boom"
    assert app._status_level == "error"


def test_first_tip_after_expiry_lasts_one_interval(app, clock, shown):
    """Regression: the post-message tip used to linger ~2× the interval because
    the expiry path showed a tip without advancing the rotation clock."""
    app._set_status("info msg")
    clock["t"] += app._STATUS_TTL["info"] + 0.1  # expire → first idle tip
    app._update_status()
    first = shown[-1]
    clock["t"] += app._TIP_INTERVAL - 0.1
    app._update_status()
    assert shown[-1] == first                    # keep it for the full interval
    clock["t"] += 0.2                           # exactly one interval later
    app._update_status()
    assert shown[-1] != first                    # advanced, not stuck at 2×


# ── one status surface ───────────────────────────────────────────────────

def test_error_status_does_not_add_an_in_pane_footer_row(app, clock, shown):
    footer_widgets = [widget for widget, _options in app._footer.contents]
    rows = app._footer.rows((100,))

    app._set_status("Launch failed", "error")

    assert [widget for widget, _options in app._footer.contents] == footer_widgets
    assert app._footer.rows((100,)) == rows
    assert shown[-1] == "Launch failed"


# ── idle tip rotation ────────────────────────────────────────────────────

def test_idle_tips_are_unique_single_line_content():
    assert len(TIPS) == len(set(TIPS))
    assert all(tip and tip == tip.strip() and "\n" not in tip for tip in TIPS)
    assert all(urwid.calc_width(tip, 0, len(tip)) <= 68 for tip in TIPS)


def test_tips_rotate_on_interval(app, clock, shown):
    # First idle update shows a tip immediately.
    app._update_status()
    first = shown[-1]
    assert first in TIPS
    # Before the interval elapses, the tip does not change.
    clock["t"] += app._TIP_INTERVAL - 0.1
    app._update_status()
    assert shown[-1] == first
    # After the interval, it advances to the next tip.
    clock["t"] += 0.2
    app._update_status()
    assert shown[-1] != first
    assert shown[-1] in TIPS


def test_explicit_message_interrupts_tips(app, clock, shown):
    app._update_status()  # show a tip
    app._set_status("→ opened X")
    assert shown[-1] == "→ opened X"
    assert app._status_text == "→ opened X"


@pytest.mark.parametrize(
    ("sidebar_index", "pane_name"),
    (
        (0, "_projects_pane"),
        (1, "_sessions_pane"),
        (2, "_running_pane"),
    ),
)
def test_filter_editor_prefills_restored_value_and_ctrl_u_clears(
        app, sidebar_index, pane_name):
    pane = getattr(app, pane_name)
    pane.set_filter("restored-filter")
    app._sidebar.focus_position = sidebar_index

    app._enter_filter_mode()

    footer = app._frame.contents["footer"][0]
    edit = footer.contents[1][0]
    assert isinstance(edit, urwid.Edit)
    assert edit.edit_text == "restored-filter"
    assert "filtered" in pane.section_title.lower()

    assert edit.keypress((80,), "ctrl u") is None
    assert edit.edit_text == ""
    assert pane.filter_text == ""
    assert "filtered" not in pane.section_title.lower()

    assert edit.keypress((80,), "enter") is None
    assert footer.contents[1][0] is app._button_bar


def test_running_filter_is_included_in_soft_restart_view(app):
    app._running_pane.set_filter("active-agent")

    assert app._view_state_data()["running_filter"] == "active-agent"


# ── HintBar: context-sensitive, two-line wrap, overflow paging ──────────

from railmux.ui import keymap  # noqa: E402


def _hint_rows(bar: HintBar, width: int) -> list[str]:
    canvas = bar.render((width,), False)
    return [t.decode() for t in canvas.text]


def test_long_running_title_never_displaces_shortcuts(app):
    from railmux.ui.running_pane import RunningEntry

    title = "排查会话切换时的终端标题显示问题以及后台刷新后的焦点恢复"
    entries = [RunningEntry("a", title), RunningEntry("b", "short")]
    pane, bar = app._running_pane, app._hint_bar
    pane.set_running(entries)
    bar.set_context(keymap.CTX_RUNNING)

    def page():
        rows = _hint_rows(bar, 20)
        assert len(rows) == 2 and all(_cols(row) <= 20 for row in rows)
        return "".join(row.rstrip() for row in rows)

    assert page().startswith("↵ open · a agents")
    bar._on_page_tick(None, None)
    second = page()
    pane.set_active("b")
    assert page() == second
    pane._walker.set_focus(1)
    assert page() == second
    bar.set_context(keymap.CTX_PROJECTS)
    assert page().startswith("n new · / filter")


def test_session_hints_follow_live_selection_and_keep_all_actions(app, tmp_path):
    from railmux.models import Project, SessionMeta

    project = Project(tmp_path, "p", tmp_path, 2, 0)
    sessions = [
        SessionMeta(project=project, session_id=name, jsonl_path=tmp_path / name,
                    title=name, message_count=1, token_total=1, last_mtime=1, size_bytes=1)
        for name in ("saved", "live")
    ]
    pane, bar = app._sessions_pane, app._hint_bar
    pane.set_sessions(project, sessions, running_ids={"live"})
    bar.set_context(keymap.CTX_SESSIONS)
    saved = _hint_rows(bar, 200)[0].strip()
    pane._walker.set_focus(1)
    live = _hint_rows(bar, 200)[0].strip()
    assert saved.startswith("↵ open · n new · r rename")
    assert live.startswith("↵ open · ␣ preview · i info")
    assert sorted(saved.split(" · ")) == sorted(live.split(" · "))


# ── idle tip focus guard (regression for CJK IME flicker) ─────────────────

def test_idle_tip_skips_tmux_repaint_while_agent_pane_focused(app, clock, shown):
    """When the right agent pane has focus, idle tip rotation must NOT repaint
    the shared tmux status bar — ``refresh-client -S`` inside the repaint
    path makes the CJK preedit box jump (regression of 18f8c18, re-introduced
    when the status line moved into the outer tmux bar)."""
    app._railmux_has_focus = False
    app._tip_since = 0.0  # tip is due immediately
    shown.clear()
    app._update_status()
    assert shown == [], "must not repaint tmux bar while agent pane focused"


def test_idle_tip_repaints_when_railmux_focused(app, clock, shown):
    """When railmux has focus the idle tip rotation repaints the tmux status
    bar normally — the focus guard only suppresses repaints while the user
    is typing in the agent pane."""
    app._railmux_has_focus = True
    app._tip_since = 0.0  # tip is due immediately
    shown.clear()
    app._update_status()
    assert len(shown) == 1
    assert shown[0] in TIPS


def _cols(s: str) -> int:
    import urwid
    return urwid.calc_width(s, 0, len(s))


def test_hintbar_wide_shows_all_keys_no_ellipsis():
    bar = HintBar()
    bar.set_context(keymap.CTX_SESSIONS)
    rows = _hint_rows(bar, 180)  # wider than the full sessions hint
    joined = "".join(rows)
    assert "…" not in joined
    assert "F9 sidebar" in joined  # last key is present
    assert "m Mode" not in joined  # dedicated Button Bar action


def test_hintbar_narrow_still_two_lines_height():
    bar = HintBar()
    bar.set_context(keymap.CTX_SESSIONS)  # widest context
    rows = _hint_rows(bar, 30)
    assert len(rows) == 2                 # fixed two-line height
    assert all(_cols(r) <= 30 for r in rows)


def test_hintbar_narrow_splits_into_multiple_pages():
    """When the text overflows 2 lines it's split into pages (no ellipsis)."""
    bar = HintBar()
    bar.set_context(keymap.CTX_SESSIONS)
    bar._reflow(30)
    assert len(bar._pages) >= 2, "narrow width should need multiple pages"


def test_hintbar_keeps_each_shortcut_whole_during_page_flip():
    bar = HintBar()
    bar.set_context(keymap.CTX_AGENT_P1_SIDE_BY_SIDE)
    bar._reflow(30)

    page_text = [" ".join(page) for page in bar._pages]
    for hint in (
        "F8 layout",
        "F9 sidebar",
        "C-b Tab/← Sidebar",
        "C-b → Pane 2",
    ):
        assert any(hint in page for page in page_text)


def test_hintbar_no_paging_when_text_fits():
    """Single page when the full hint fits in 2 lines — no timer needed."""
    bar = HintBar()
    bar.set_context(keymap.CTX_SESSIONS)
    bar._reflow(120)
    assert len(bar._pages) == 1


def test_hintbar_context_switch_resets_to_first_page():
    bar = HintBar()
    bar.set_context(keymap.CTX_SESSIONS)
    bar._reflow(30)
    bar._show_page(1)  # flip to page 2
    assert bar._page_idx == 1
    # Context switch resets.
    bar.set_context(keymap.CTX_RUNNING)
    assert bar._page_idx == 0


def test_hintbar_context_switch_changes_keys():
    bar = HintBar()
    bar.set_context(keymap.CTX_RUNNING)
    running = "".join(_hint_rows(bar, 120))
    bar.set_context(keymap.CTX_SESSIONS)
    sessions = "".join(_hint_rows(bar, 120))
    # Running hides rename/star but supports the same filter entry point.
    assert "rename" not in running
    assert "rename" in sessions
    assert "filter" in running


def test_hintbar_always_two_lines_even_when_short():
    bar = HintBar()
    bar.set_context(keymap.CTX_PROJECTS)
    rows = _hint_rows(bar, 200)  # everything fits on line 1
    assert len(rows) == 2        # height stays fixed
    assert rows[1].strip() == ""


# ── ButtonBar: constant utility row ──────────────────────────────────────

def test_buttonbar_lists_help_quit_detach():
    calls = []
    bar = ButtonBar(
        on_help=lambda: calls.append("help"),
        on_quit=lambda: calls.append("quit"),
        on_detach=lambda: calls.append("detach"),
    )
    canvas = bar.render((60,), False)
    text = "".join(t.decode() for t in canvas.text)
    assert "Help" in text and "Quit" in text and "Detach" in text


def test_buttonbar_button_format():
    """Each wide button uses a padded split-tone keycap plus its action label."""
    bar = ButtonBar(on_help=lambda: None, on_quit=lambda: None, on_detach=lambda: None)
    canvas = bar.render((60,), False)
    text = "".join(t.decode() for t in canvas.text)
    assert " ?  Help " in text
    assert " q  Quit " in text
    assert " C-b d  Detach " in text
    attrs = {
        attr for attr, _charset, _text in next(iter(canvas.content()))
    }
    assert {"btn_key", "btn_label"} <= attrs
    assert "btn_bracket" not in attrs


def test_buttonbar_mouse_click_hits_button():
    """Mouse click on a button's column range fires the right callback."""
    calls = []
    bar = ButtonBar(
        on_help=lambda: calls.append("help"),
        on_quit=lambda: calls.append("quit"),
        on_detach=lambda: calls.append("detach"),
    )
    bar.render((60,), False)
    # The first hit area (lowest start column) is ? help.
    _row, help_start, help_end, _index, _callback = bar._hit_areas[0]
    mid = (help_start + help_end) // 2
    bar.mouse_event((60,), "mouse press", 1, mid, 0, False)
    assert calls == ["help"]


def test_buttonbar_mouse_click_miss_does_nothing():
    """Clicking between buttons does not fire any callback."""
    calls = []
    bar = ButtonBar(
        on_help=lambda: calls.append("help"),
        on_quit=lambda: calls.append("quit"),
        on_detach=lambda: calls.append("detach"),
    )
    bar.render((60,), False)
    # Click the one-column gap between the first two visible buttons.
    first = bar._hit_areas[0]
    second = bar._hit_areas[1]
    gap_col = first[2]
    assert gap_col < second[1]
    bar.mouse_event((60,), "mouse press", 1, gap_col, 0, False)
    assert calls == []


def test_buttonbar_not_selectable():
    """ButtonBar must not steal keyboard focus from the sidebar."""
    bar = ButtonBar(on_help=lambda: None, on_quit=lambda: None, on_detach=lambda: None)
    assert bar.selectable() is False


def test_buttonbar_uses_responsive_labels_without_losing_actions():
    bar = ButtonBar(
        on_help=lambda: None,
        on_quit=lambda: None,
        on_detach=lambda: None,
        on_mode_toggle=lambda: None,
    )

    expected = {
        12: "? Quit Det +",
        20: "? Quit Det +",
        24: "Help Quit Detach More",
        36: "? Help q Quit C-b d Detach + More",
        44: "? Help q Quit C-b d Detach + More",
    }
    for width, label in expected.items():
        text = "".join(
            line.decode() for line in bar.render((width,), False).text)
        assert text.rstrip() == label
        assert len(bar._hit_areas) == 4


def test_buttonbar_more_expands_actions_then_less_collapses():
    calls = []
    expansion = []
    bar = ButtonBar(
        on_help=lambda: None,
        on_quit=lambda: None,
        on_detach=lambda: None,
        on_mode_toggle=lambda: calls.append("mode"),
        on_layout=lambda: calls.append("layout"),
        on_search=lambda: calls.append("search"),
        on_options=lambda: calls.append("options"),
        on_expanded_change=expansion.append,
    )
    bar.render((60,), False)
    row, start, end, _index, _callback = bar._hit_areas[-1]
    assert bar.mouse_event(
        (60,), "mouse press", 1, (start + end) // 2, row, False)

    text = "\n".join(
        line.decode() for line in bar.render((60,), False).text)
    assert "Less" in text
    assert " m  Mode   F8  Layout   g  Search   o  Options " in text
    assert bar.rows((60,)) == 2
    assert bar.extra_rows == 1
    assert expansion == [True]

    secondary = [area for area in bar._hit_areas if area[0] == 1]
    for hit_row, hit_start, hit_end, _index, _callback in secondary:
        bar.mouse_event(
            (60,), "mouse press", 1,
            (hit_start + hit_end) // 2, hit_row, False)
    assert calls == ["mode", "layout", "search", "options"]

    row, start, end, _index, _callback = next(
        area for area in bar._hit_areas if area[0] == 0 and area[3] == 3)
    bar.mouse_event((60,), "mouse press", 1, (start + end) // 2, row, False)
    assert bar.rows((60,)) == 1
    assert bar.extra_rows == 0
    assert expansion == [True, False]


@pytest.mark.parametrize(("key", "label", "title"), [
    ("m", "m Mode", b"Mode"),
    ("g", "g Search", b"Search sessions"),
])
def test_sidebar_shortcut_and_button_open_the_same_picker(app, key, label, title):
    app._railmux_pane_id = None
    app._loop = MagicMock(widget=app._frame)
    app._show_overlay = MagicMock()
    app._probe_mode_availability = lambda: frozenset({"claude"})
    app._mode_availability = app._probe_mode_availability()
    app._project_snapshot = []
    app._switch_mode = MagicMock()

    app._on_input(key)
    keyboard_picker, = app._show_overlay.call_args.args
    assert title in keyboard_picker.render((60, 12)).text[0]

    bar = app._button_bar
    bar.set_expanded(True)
    button_line = bar.render((40,)).text[1].decode()
    assert bar.mouse_event((40,), "mouse press", 1, button_line.index(label), 1, False)
    mouse_picker, = app._show_overlay.call_args.args
    assert app._show_overlay.call_count == 2
    assert mouse_picker.render((60, 12)).text == keyboard_picker.render((60, 12)).text
    app._switch_mode.assert_not_called()


def test_plus_and_minus_expand_and_collapse_the_app_button_bar(app):
    app._on_input("+")

    assert app._button_bar.extra_rows == 1
    assert app._sidebar._bottom_row_debt == 1

    # Repeating either directional action is deliberately idempotent.
    app._on_input("+")
    assert app._button_bar.extra_rows == 1

    app._on_input("-")
    assert app._button_bar.extra_rows == 0
    assert app._sidebar._bottom_row_debt == 0


def test_running_title_scope_and_keyboard_toggle_share_the_running_projection(app):
    app._active_mode_key = "codex"
    app._set_mode_pane_context(app._active_mode())
    app._railmux_has_focus = True
    app._sidebar.focus_position = 0
    app._running = {
        "own": app_mod._Running("own", "cx-own", "project/Codex task", None,
                                session_type="codex"),
        "other": app_mod._Running("other", "dv-other", "project/Devin task", None,
                                  session_type="devin"),
    }
    app._running_pane.set_filter("project")
    app._render_running_pane()
    size = (40, 26)

    def render_sidebar():
        canvas = app._sidebar_body.render(size, focus=True)
        lines = [line.decode() for line in canvas.text]
        header_row = next(i for i, line in enumerate(lines) if line.startswith("─ RUNNING "))
        return lines, header_row

    lines, row = render_sidebar()
    assert "RUNNING  Codex  [filtered]" in lines[row]
    assert "1/1" in lines[row]
    assert not any("Devin task" in line for line in lines)
    scope_col = lines[row].index(" Codex ")

    scroll = MagicMock(return_value=None)
    app._running_pane._listbox.keypress = scroll
    assert app._sidebar_body.mouse_event(size, "mouse press", 5, scope_col, row, True)
    assert scroll.call_args.args[1] == "down"
    assert app._sidebar.focus_position == 0
    assert app._running_pane.sidebar_scope == "Codex"

    app._sidebar_body.mouse_event(size, "mouse press", 1, scope_col - 1, row, True)
    assert app._running_pane.sidebar_scope == "Codex"
    assert app._sidebar_body.mouse_event(size, "mouse press", 1, scope_col, row, True)
    lines, row = render_sidebar()
    assert "RUNNING  All  [filtered]" in lines[row]
    assert "2/2" in lines[row]
    assert any("Devin task" in line for line in lines)
    assert app._current_mode_key() == "codex"

    app._on_input("a")
    lines, row = render_sidebar()
    assert "RUNNING  Codex  [filtered]" in lines[row]
    assert "1/1" in lines[row]
    assert not any("Devin task" in line for line in lines)


def test_buttonbar_compact_hit_areas_match_visible_actions():
    calls = []
    bar = ButtonBar(
        on_help=lambda: calls.append("help"),
        on_quit=lambda: calls.append("quit"),
        on_detach=lambda: calls.append("detach"),
        on_mode_toggle=lambda: calls.append("mode"),
        on_layout=lambda: calls.append("layout"),
        on_search=lambda: calls.append("search"),
        on_options=lambda: calls.append("options"),
    )
    bar.set_expanded(True)
    for width, labels in (
        (30, ("Help Quit Detach Less", "Mode Layout Search Options")),
        (12, ("? Quit Det -", "CLI ↔ Find ⚙")),
    ):
        canvas = bar.render((width,), False)
        assert tuple(line.decode().rstrip() for line in canvas.text) == labels
        areas = list(bar._hit_areas)
        for row, start, end, index, _cb in areas:
            if index == 3:
                continue  # Test the collapse action separately.
            assert end <= width
            assert bar.mouse_event((width,), "mouse press", 1, (start + end) // 2, row, False)
        assert calls == ["help", "quit", "detach", "mode", "layout", "search", "options"]
        calls.clear()

    assert bar.mouse_event((30,), "mouse press", 1, "Help Quit Detach Less".index("Less"), 0, False)
    assert bar.extra_rows == 0


def test_buttonbar_pressed_frame_precedes_callback_and_clears():
    events = []
    bar = ButtonBar(
        on_help=lambda: events.append(("callback", bar._pressed_index)),
        on_quit=lambda: None,
        on_detach=lambda: None,
    )
    loop = MagicMock()
    alarm = object()
    loop.draw_screen.side_effect = lambda: events.append(("draw", bar._pressed_index))
    loop.set_alarm_in.return_value = alarm
    bar.set_loop(loop)
    bar.render((60,), False)
    row, start, end, _index, _cb = bar._hit_areas[0]

    assert bar.mouse_event(
        (60,), "mouse press", 1, (start + end) // 2, row, False)

    assert events == [("draw", 0), ("callback", 0)]
    delay, clear = loop.set_alarm_in.call_args.args
    assert delay == ButtonBar._PRESS_HOLD_SECONDS
    assert bar._pressed_index == 0

    clear(loop, None)

    assert bar._pressed_index is None


def test_running_status_menu_pointer_and_keyboard_do_not_change_scope(app):
    app._railmux_has_focus = True
    app._sidebar.focus_position = 2
    app._running_all_agents = True
    app._running_pane.set_all_agents(True)
    app._running = {
        "wait": app_mod._Running("wait", "cx-wait", "demo/Wait", status="blocked"),
        "read": app_mod._Running("read", "dv-read", "demo/Read", status="done"),
    }
    app._render_running_pane()
    app._show_overlay = MagicMock()
    app._close_modal = MagicMock()
    size = (46, 26)
    lines = [line.decode() for line in app._sidebar_body.render(size, focus=True).text]
    y = next(i for i, row in enumerate(lines) if "RUNNING" in row)
    assert app._sidebar_body.mouse_event(size, "mouse press", 1, lines[y].index("Status"), y, True)
    menu = app._show_overlay.call_args.args[0]
    menu.keypress((23, 8), "down")
    menu.keypress((23, 8), "enter")
    assert app._running_pane.task_filter == "Needs you"
    assert app._running_pane.section_count == "1/2"
    assert app._running_all_agents
    app._on_input("f")
    assert app._show_overlay.call_count == 2
    menu = app._show_overlay.call_args.args[0]
    menu.keypress((23, 8), "down")
    menu.keypress((23, 8), "enter")
    assert app._running_pane._remember_focus() == "dv-read"


def test_failed_turn_does_not_create_a_second_unread_task(app):
    from railmux.models import AttentionCategory, AttentionState

    app._railmux_has_focus = True
    running = app_mod._Running("one", "cx-one", "tools/Example", session_type="codex")
    app._record_live_status_transition(running, "busy")
    running.attention = AttentionState(AttentionCategory.UNKNOWN_ERROR, "Check account")
    assert app._record_live_status_transition(running, "idle") == "idle"
    assert not app._unread_finished
    running.attention = None
    app._record_live_status_transition(running, "busy")
    assert app._record_live_status_transition(running, "idle") == "done"
    assert app._unread_finished == {"cx-one"}
