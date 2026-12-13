"""Unified sidebar chrome, focus, title, and wheel-routing coverage."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import urwid

from railmux.models import Project, SessionMeta
from railmux.ui.projects_pane import ProjectsPane
from railmux.ui.running_pane import RunningEntry, RunningSessionsPane
from railmux.ui.sessions_pane import SessionsPane
from railmux.ui.sidebar import (
    SidebarSection,
    StableWeightedPile,
    UnifiedSidebarFrame,
)


def _sidebar():
    project = Project(
        Path("/work/a-project-name-that-is-long"),
        "project",
        Path("/metadata/project"),
        1,
        1.0,
    )
    session = SessionMeta(
        project,
        "s" * 36,
        Path("/metadata/project/session.jsonl"),
        "A session",
        1,
        1,
        1.0,
    )
    projects = ProjectsPane(
        [project], lambda *_: None, boxed=False)
    sessions = SessionsPane(
        lambda *_a, **_k: None, lambda *_: None, boxed=False)
    sessions.set_sessions(
        project, [session], running_ids=set(), favorite_ids=set())
    running = RunningSessionsPane(
        lambda *_a, **_k: None, boxed=False)
    running.set_running([RunningEntry("cx-one", "project/agent")])
    pile = StableWeightedPile([
        ("weight", 2, SidebarSection(
            projects,
            lambda: projects.section_title,
            lambda: projects.section_count,
        )),
        ("weight", 4, SidebarSection(
            sessions,
            lambda: sessions.section_title,
            lambda: sessions.section_count,
        )),
        ("weight", 2, SidebarSection(
            running,
            lambda: running.sidebar_title,
            lambda: running.section_count,
        )),
    ])
    frame = UnifiedSidebarFrame(pile, (projects, sessions, running))
    return frame, pile, (projects, sessions, running)


def _populate(panes, *, projects=1, sessions=20, running=1, prefix="sample"):
    top, middle, bottom = panes
    items = [Project(Path(f"/{prefix}-{i}"), f"{prefix}-{i}", Path("/metadata"), sessions, 1.0)
             for i in range(projects)]
    top.set_projects(items)
    middle.set_sessions(items[0], [
        SessionMeta(items[0], f"s{i}", Path(), f"Chat {i}", 1, 0, 100 - i)
        for i in range(sessions)
    ])
    bottom.set_running([RunningEntry(f"cx-{i}", f"agent {i}") for i in range(running)])


@pytest.mark.parametrize("projects,sessions,running,expected", [
    (20, 20, 20, [8, 16, 8]),
    (1, 20, 20, [4, 20, 8]),
    (20, 20, 1, [8, 20, 4]),
    (1, 20, 1, [4, 24, 4]),
    (3, 20, 5, [6, 20, 6]),  # title plus two pinned controls, vs title only
    (1, 7, 1, [8, 17, 7]),  # borrow exactly one row to finish the last entry
    (1, 6, 1, [8, 16, 8]),  # no overflow
])
def test_sidebar_lends_only_spare_rows_to_overflowing_sessions(projects, sessions, running, expected):
    frame, pile, panes = _sidebar()
    _populate(panes, projects=projects, sessions=sessions, running=running)
    canvas = frame.render((44, 33), focus=True)
    assert pile.get_item_rows((44, 32), True) == expected
    assert "SESSIONS" in _row_text(canvas, expected[0])
    assert "RUNNING" in _row_text(canvas, sum(expected[:2]))
    assert canvas.rows() == 33


def test_sidebar_fit_survives_polling_focus_filter_and_footer_but_remeasures_on_resize():
    frame, pile, panes = _sidebar()
    _populate(panes)
    _, sessions, running = panes
    assert pile.get_item_rows((44, 32), True) == [4, 24, 4]
    _populate(panes, projects=20, running=20)
    sessions.set_filter("Chat 1")
    for i in range(3):
        pile.focus_position = i
        canvas = frame.render((44, 33), focus=True)
        assert "SESSIONS" in _row_text(canvas, 4)
        assert "RUNNING" in _row_text(canvas, 28)
    pile.set_bottom_row_debt(1)
    assert pile.get_item_rows((44, 31), False) == [4, 24, 3]
    pile.set_bottom_row_debt(0)
    sessions.set_filter("")
    assert pile.get_item_rows((44, 32), False) == [4, 24, 4]
    assert pile.get_item_rows((45, 32), False) == [8, 16, 8]
    _populate(panes, prefix="another")
    assert pile.get_item_rows((45, 32), False) == [4, 24, 4]
    _populate(panes, projects=20, running=20, prefix="another")
    running.set_all_agents(True)
    assert pile.get_item_rows((45, 32), False) == [8, 16, 8]


def test_deferred_fit_respects_manual_layout_and_routes_wheel_to_rendered_rows():
    frame, pile, panes = _sidebar()
    _populate(panes)
    projects, sessions, running = panes
    sessions.set_loading(True)
    assert pile.get_item_rows((40, 32), True) == [8, 16, 8]
    sessions.set_loading(False)
    size = (40, 33)
    frame.render(size, focus=True)
    for pane in panes:
        pane._listbox.keypress = MagicMock()
    for row in (4, 27, 28):
        assert frame.mouse_event(size, "mouse press", 5, 1, row, True)
    projects._listbox.keypress.assert_not_called()
    assert sessions._listbox.keypress.call_count == 2
    running._listbox.keypress.assert_called_once_with((40, 3), "down")
    sections = [widget for widget, _ in pile.contents]
    pile.contents[:] = [(s, pile.options("weight", w)) for s, w in zip(sections, (3, 2, 3))]
    assert pile.get_item_rows((40, 32), True) == [12, 8, 12]
    sections[2].set_collapsed(True)
    pile.contents[:] = [(sections[0], pile.options("weight", 2)),
                        (sections[1], pile.options("weight", 4)), (sections[2], pile.options("pack"))]
    assert pile.get_item_rows((40, 31), True) == [10, 20, 1]


def test_footer_expansion_charges_only_the_running_section():
    _frame, pile, _panes = _sidebar()
    collapsed = pile.get_item_rows((60, 24), focus=False)

    pile.set_bottom_row_debt(1)
    expanded = pile.get_item_rows((60, 23), focus=False)

    assert expanded[:2] == collapsed[:2]
    assert expanded[2] == collapsed[2] - 1


def _row_attrs(canvas, row_index: int) -> set[str | None]:
    return {
        attr
        for attr, _charset, text in list(canvas.content())[row_index]
        for _ in text
    }


def _row_text(canvas, row_index: int) -> str:
    return canvas.text[row_index].decode()


def _column_attr(canvas, row_index: int, column: int) -> str | None:
    remaining = column
    for attr, _charset, text in list(canvas.content())[row_index]:
        width = urwid.str_util.calc_width(text, 0, len(text))
        if remaining < width:
            return attr
        remaining -= width
    raise AssertionError(f"column {column} is outside row {row_index}")


def _inner_row_attrs(canvas, row_index: int) -> set[str | None]:
    maxcol = canvas.cols()
    return {
        _column_attr(canvas, row_index, column)
        for column in range(1, maxcol - 1)
    }


def test_narrow_shared_frame_keeps_every_stable_section_name_visible():
    frame, _pile, _panes = _sidebar()

    text = b"\n".join(frame.render((24, 16), focus=True).text).decode()

    assert "PROJECTS" in text
    assert "SESSIONS" in text
    assert "RUNNING" in text
    assert "SESSIONS (" in text
    assert " 1 ─" in text
    assert "…" in text
    assert all(urwid.calc_width(line, 0, len(line)) == 24
               for line in text.splitlines())
    assert not any(char in text for char in "│┌┐└┘├┤")


def test_filtered_section_count_shows_visible_over_total():
    frame, _pile, (projects, sessions, running) = _sidebar()
    projects.set_filter("no-match")
    sessions.set_filter("no-match")
    running.set_filter("no-match")

    text = b"\n".join(frame.render((32, 18), focus=True).text).decode()

    assert text.count("0/1") == 3
    assert "PROJECTS [filtered]" in text
    assert "SESSIONS (a-project" in text
    assert "[filtered]" in text
    assert "RUNNING [filtered]" in text


def test_flat_sidebar_forwards_right_click_to_the_visible_session_row():
    frame, pile, (_projects, sessions, _running) = _sidebar()
    calls: list[str] = []
    session_row = next(
        row for row in sessions._walker
        if hasattr(row, "session")
    )
    session_row._on_right_click = lambda: calls.append("context")
    size = (32, 18)
    project_rows = pile.get_item_rows((size[0], size[1] - 1), True)[0]
    # Sessions spends its title, New row, and divider before the first item.
    session_item_row = project_rows + 3

    handled = frame.mouse_event(
        size, "mouse press", 3, 5, session_item_row, True
    )

    assert handled is True
    assert calls == ["context"]


def test_flat_sidebar_forwards_right_click_to_the_visible_project_row():
    frame, _pile, (projects, _sessions, _running) = _sidebar()
    calls: list[str] = []
    project_row = next(
        row for row in projects._walker
        if hasattr(row, "project")
    )
    project_row._on_right_click = lambda: calls.append("project-context")

    handled = frame.mouse_event(
        (32, 18), "mouse press", 3, 5, 3, True
    )

    assert handled is True
    assert calls == ["project-context"]


def test_section_headers_expose_distinct_focus_chrome():
    frame, pile, _panes = _sidebar()
    size = (32, 18)

    pile.focus_position = 0
    projects_canvas = frame.render(size, focus=True)
    inner_rows = pile.get_item_rows((30, 17), True)
    assert _inner_row_attrs(projects_canvas, 0) == {"pane_focus"}
    assert _inner_row_attrs(projects_canvas, inner_rows[0]) == {
        "pane", "pane_focus"}
    assert "─ PROJECTS " in _row_text(projects_canvas, 0)
    assert "─ SESSIONS " in _row_text(projects_canvas, inner_rows[0])
    assert "pane_focus" not in _inner_row_attrs(
        projects_canvas, size[1] - 1)
    assert "pane_focus" not in _inner_row_attrs(projects_canvas, 1)

    pile.focus_position = 1
    inner_rows = pile.get_item_rows((30, 17), True)
    sessions_canvas = frame.render(size, focus=True)
    sessions_header = inner_rows[0]
    running_header = inner_rows[0] + inner_rows[1]
    assert "pane_focus" not in _inner_row_attrs(sessions_canvas, 0)
    assert _inner_row_attrs(
        sessions_canvas, sessions_header) == {"pane_focus"}
    assert _inner_row_attrs(sessions_canvas, running_header) == {
        "pane", "pane_focus"}
    assert "─ SESSIONS " in _row_text(sessions_canvas, sessions_header)
    assert "─ RUNNING " in _row_text(sessions_canvas, running_header)
    assert "pane_focus" not in _inner_row_attrs(
        sessions_canvas, size[1] - 1)

    pile.focus_position = 2
    inner_rows = pile.get_item_rows((30, 17), True)
    running_canvas = frame.render(size, focus=True)
    running_header = inner_rows[0] + inner_rows[1]
    assert _inner_row_attrs(
        running_canvas, running_header) == {"pane_focus"}
    assert _inner_row_attrs(
        running_canvas, size[1] - 1) == {"pane_focus"}
    assert "─ RUNNING " in _row_text(running_canvas, running_header)
    assert set(_row_text(running_canvas, size[1] - 1)[1:-1]) == {"─"}


def test_flat_sidebar_focus_uses_only_the_selected_horizontal_boundaries():
    frame, pile, _panes = _sidebar()
    size = (32, 18)
    rows = pile.get_item_rows((32, 17), True)
    headers = (0, rows[0], rows[0] + rows[1])

    for focus_position in range(3):
        pile.focus_position = focus_position
        canvas = frame.render(size, focus=True)
        upper = headers[focus_position]
        lower = (
            headers[focus_position + 1]
            if focus_position < 2 else size[1] - 1
        )
        assert "pane_focus" in _row_attrs(canvas, upper)
        assert "pane_focus" in _row_attrs(canvas, lower)
        assert all(
            "pane_focus" not in _row_attrs(canvas, row)
            for row in range(upper + 1, lower)
        )
        assert _row_text(canvas, upper).startswith("─ ")
        assert _row_text(canvas, upper).endswith("─")
        assert _row_text(canvas, lower).startswith("─")
        assert _row_text(canvas, lower).endswith("─")

    canvas = frame.render(size, focus=False)
    assert all(
        "pane_focus" not in _row_attrs(canvas, row)
        for row in range(size[1])
    )
    assert not any(
        char in b"\n".join(canvas.text).decode()
        for char in "│┌┐└┘├┤"
    )


def test_agent_focus_uses_the_title_rule_colour_on_the_bottom_rule():
    frame, _pile, _panes = _sidebar()
    size = (32, 18)

    canvas = frame.render(size, focus=False)

    assert _inner_row_attrs(canvas, size[1] - 1) == {"pane"}


def test_unfocused_sidebar_retains_titles_but_subdues_pinned_dividers():
    frame, pile, _panes = _sidebar()
    size = (32, 18)
    rows = pile.get_item_rows((30, 17), False)

    canvas = frame.render(size, focus=False)
    headers = (0, rows[0], rows[0] + rows[1])
    for header in headers:
        assert _inner_row_attrs(canvas, header) == {"pane"}
        assert _row_text(canvas, header).startswith("─ ")
        assert "━" not in _row_text(canvas, header)

    # Projects and Sessions each pin a New row directly below their title.
    # Their following separators are intentionally secondary chrome.
    assert _inner_row_attrs(canvas, 2) == {"dim"}
    assert _inner_row_attrs(canvas, rows[0] + 2) == {"dim"}
    assert all(
        "pane_focus" not in _row_attrs(canvas, row)
        for row in range(size[1])
    )


def test_weighted_section_heights_do_not_change_with_focus():
    _frame, pile, _panes = _sidebar()
    allocations = []

    for focus_position in range(3):
        pile.focus_position = focus_position
        allocations.append(pile.get_item_rows((30, 17), True))

    assert allocations[0] == allocations[1] == allocations[2]
    assert allocations[0] == [4, 9, 4]


def test_wheel_routes_by_pointer_section_including_shared_chrome():
    frame, pile, panes = _sidebar()
    size = (32, 18)
    rows = pile.get_item_rows((30, 17), True)
    for pane in panes:
        pane._listbox.keypress = MagicMock(return_value=None)

    assert frame.mouse_event(size, "mouse press", 5, 0, 0, True)
    panes[0]._listbox.keypress.assert_called_once()

    sessions_header = rows[0]
    assert frame.mouse_event(
        size, "mouse press", 5, 10, sessions_header, True)
    panes[1]._listbox.keypress.assert_called_once()

    running_header = rows[0] + rows[1]
    assert frame.mouse_event(
        size, "mouse press", 4, 31, running_header, True)
    panes[2]._listbox.keypress.assert_called_once()

    assert frame.mouse_event(size, "mouse press", 5, 10, 17, True)
    assert panes[2]._listbox.keypress.call_count == 2


def test_sidebar_section_click_toggles_collapse_and_scope_independently():
    project = Project(Path("/tmp/workspace"), "-tmp-workspace", Path("/tmp/p"), 1, 100.0)
    sessions = SessionsPane(
        on_select=lambda *_a, **_kw: None, provider_label="Devin", boxed=False,
    )
    sessions.set_sessions(project, [
        SessionMeta(project, "s-1", Path(), "Chat one", 2, 100, 100.0, session_type="devin"),
    ])
    state = {"collapsed": False, "all": False}

    def toggle_collapse():
        state["collapsed"] = not state["collapsed"]
        section.set_collapsed(state["collapsed"])

    def toggle_scope():
        state["all"] = not state["all"]
        sessions.set_all_agents(state["all"])

    section = SidebarSection(
        sessions,
        lambda: sessions.sidebar_title,
        lambda: sessions.section_count,
        scope_toggle=(lambda: sessions.sidebar_scope, toggle_scope),
        collapse_toggle=(lambda: state["collapsed"], toggle_collapse),
    )
    size = (42, 8)
    header = _row_text(section.render(size, focus=True), 0)
    assert header.startswith("─ SESSIONS  Devin  workspace")
    assert "▾ ─" in header

    # Clicking the scope pill toggles scope to All without collapsing.
    scope_col = header.index(" Devin ") + 2
    assert section.mouse_event(size, "mouse press", 1, scope_col, 0, True) is True
    assert state == {"collapsed": False, "all": True}
    header_all = _row_text(section.render(size, focus=True), 0)
    assert header_all.startswith("─ SESSIONS  All  workspace")

    # Clicking the right-edge collapse button collapses to 1 row.
    collapse_col = header_all.index("▾")
    assert section.mouse_event(size, "mouse press", 1, collapse_col, 0, True) is True
    assert state == {"collapsed": True, "all": True}
    assert section.collapsed is True
    collapsed_header = _row_text(section.render((42, 1), focus=True), 0)
    assert collapsed_header.startswith("─ SESSIONS  All  workspace")
    assert "▸ ─" in collapsed_header


def test_stable_weighted_pile_gives_collapsed_sections_one_row_and_expands_others():
    _frame, pile, panes = _sidebar()
    sections = [widget for widget, _opt in pile.contents]
    sections[0].set_collapsed(True)
    pile.contents[:] = [
        (sections[0], pile.options("pack")),
        (sections[1], pile.options("weight", 4)),
        (sections[2], pile.options("weight", 2)),
    ]
    rows = pile.get_item_rows((36, 19), True)
    assert rows[0] == 1
    assert sum(rows) == 19
    assert rows[1] == 12 and rows[2] == 6


def test_app_sidebar_collapse_zoom_and_tab_skip_collapsed():
    from railmux.ui.app import App

    frame, pile, panes = _sidebar()
    sections = tuple(widget for widget, _opt in pile.contents)
    app = App.__new__(App)
    app._sidebar = pile
    app._sidebar_sections = sections
    app._sidebar_weights = (2, 4, 2)
    app._sidebar_collapsed = [False, False, False]
    app._hint_bar = MagicMock()
    app._help_context = lambda: "projects"
    statuses = []
    app._set_status = lambda text, level="info", **_kw: statuses.append((text, level))

    # Zoom on Sessions (index 1) collapses Projects and Running.
    pile.focus_position = 1
    app._toggle_sidebar_pane_zoom()
    assert app._sidebar_collapsed == [True, False, True]
    assert pile.focus_position == 1
    # Refuses to collapse the last remaining expanded section.
    app._toggle_sidebar_section(1)
    assert app._sidebar_collapsed == [True, False, True]
    assert any("at least one" in text for text, _ in statuses)

    # Second zoom restores all three panes.
    app._toggle_sidebar_pane_zoom()
    assert app._sidebar_collapsed == [False, False, False]

    # Collapsing Projects skips Projects on Tab.
    app._toggle_sidebar_section(0)
    assert app._sidebar_collapsed == [True, False, False]
    pile.focus_position = 1
    app._rotate_focus()
    assert pile.focus_position == 2
    app._rotate_focus()
    assert pile.focus_position == 1

    # Esc from Running skips collapsed Sessions and lands on expanded Projects.
    app._sidebar_collapsed = [False, True, False]
    app._apply_sidebar_collapse_state()
    app._loop = None
    pile.focus_position = 2
    app._on_input("esc")
    assert pile.focus_position == 0


def test_narrow_23col_sidebar_keeps_claude_scope_and_collapse_clickable():
    project = Project(Path("/tmp/workspace"), "-tmp-workspace", Path("/tmp/p"), 2, 100.0)
    sessions = SessionsPane(
        on_select=lambda *_a, **_kw: None, provider_label="Claude Code", boxed=False,
    )
    sessions.set_sessions(project, [
        SessionMeta(project, "s-1", Path(), "Chat one", 2, 100, 100.0, session_type="claude"),
    ])
    toggled = []
    section = SidebarSection(
        sessions,
        lambda: sessions.sidebar_title,
        lambda: sessions.section_count,
        scope_toggle=(lambda: sessions.sidebar_scope, lambda: toggled.append("scope")),
        collapse_toggle=(lambda: False, lambda: toggled.append("collapse")),
    )
    size = (23, 6)
    header = _row_text(section.render(size, focus=True), 0)
    assert " Claude " in header
    assert "▾" in header
    assert section.mouse_event(size, "mouse press", 1, header.index(" Claude ") + 1, 0, True)
    assert section.mouse_event(size, "mouse press", 1, header.index("▾"), 0, True)
    assert toggled == ["scope", "collapse"]

    # At 22 columns the Claude pill cannot fit; keep the session count intact.
    header_22 = _row_text(section.render((22, 6), focus=True), 0)
    assert " 1 ▾ ─" in header_22
