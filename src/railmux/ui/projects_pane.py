"""Top sidebar pane: projects for the currently browsed agent provider."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from railmux.fuzzy import fuzzy_match

import urwid

from railmux.models import Project
from railmux.ui._widgets import (
    ClickableRow,
    ScrollableSidebarPane,
    remember_focus,
    restore_focus,
)


class _ProjectRow(ClickableRow):
    def __init__(self, project: Project, selected: bool = False,
                 is_favorite: bool = False,
                 on_click: "Callable[[], None] | None" = None,
                 on_double_click: "Callable[[], None] | None" = None,
                 on_right_click: "Callable[[], None] | None" = None) -> None:
        self.project = project
        # Keep the count in a fixed right-hand column.  An inline ``[12]``
        # makes project names jitter as counts change and becomes difficult to
        # scan once names have different lengths.
        count = str(project.session_count)
        marker = "★ " if is_favorite else ""
        label = urwid.Columns([
            urwid.Text(f"  {marker}{project.display_name}", wrap="ellipsis"),
            ("fixed", max(3, len(count) + 1),
             urwid.Text(f"{count} ", align="right", wrap="clip")),
        ], dividechars=0)
        attr = "selected" if selected else None
        super().__init__(urwid.AttrMap(label, attr, focus_map="focus"),
                         on_click, on_double_click, on_right_click,
                         click_key=project.encoded_name,
                         immediate_click=True)


class _NewProjectRow(ClickableRow):
    def __init__(self, on_click: "Callable[[], None] | None" = None) -> None:
        super().__init__(
            urwid.AttrMap(urwid.Text("+ New project", align="left"), "dim", focus_map="focus"),
            on_click,
        )


class ProjectsPane(ScrollableSidebarPane, urwid.WidgetWrap):
    """Pinned + New project header + scrollable list of projects below it.

    Layout:
        Pile([
            ("pack", new_project_row),
            ("pack", Divider),
            ("weight", 1, ListBox(projects)),
        ])

    Focus moves within the ListBox naturally; pressing up at the top of
    the ListBox bubbles to the Divider (non-selectable, auto-skipped) and
    then to the new_project_row. Pressing down at the bottom is consumed
    so focus does not escape into a sibling sidebar pane.
    """

    def __init__(self, projects: list[Project],
                 on_select: Callable[[Project | None], None],
                 on_double_click: Callable[[Project | None], None] | None = None,
                 provider_label: str = "Agent",
                 *, on_context: Callable[[Project], None] | None = None,
                 favorite_paths: set[Path] | None = None,
                 boxed: bool = True) -> None:
        self._all_projects = projects
        self._on_select = on_select
        self._on_double_click = on_double_click
        self._on_context = on_context
        self._provider_label = provider_label
        self._boxed = boxed
        self._filter = ""
        self._loading = False
        self._selected_encoded_name: str | None = None
        self._context_encoded_name: str | None = None
        self._favorite_paths = set(favorite_paths or ())

        self._new_row = _NewProjectRow(on_click=lambda: self._on_select(None))
        self._walker = urwid.SimpleFocusListWalker(self._build_rows(projects))
        self._listbox = urwid.ListBox(self._walker)
        self._pile = urwid.Pile([
            ("pack", self._new_row),
            ("pack", urwid.AttrMap(urwid.Divider("─"), "dim")),
            ("weight", 1, self._listbox),
        ])
        # Start with focus on the ListBox so j/k works immediately.
        if self._walker:
            self._pile.focus_position = 2
        # Give body cells an explicit attribute so App's outer pane-focus map
        # colours only the LineBox chrome (border/title), never ordinary rows.
        self._body = urwid.AttrMap(self._pile, "body")
        self._linebox = (
            urwid.LineBox(self._body, title="Projects") if boxed else None)
        super().__init__(self._linebox or self._body)

    def _wheel_chrome_rows(self) -> int:
        # LineBox borders plus the pinned New Project row and divider.
        return 4 if self._boxed else 2

    def _wheel_border_columns(self) -> int:
        return 2 if self._boxed else 0

    def _build_rows(self, projects: list[Project]) -> list:
        sel = self._selected_encoded_name
        context = self._context_encoded_name
        rows = [
            _ProjectRow(
                p,
                selected=(p.encoded_name in {sel, context}),
                is_favorite=p.real_path in self._favorite_paths,
                on_click=lambda p=p: self._on_select(p),
                on_double_click=(lambda p=p: self._on_double_click(p))
                                if self._on_double_click else None,
                on_right_click=(lambda p=p: self._on_context(p))
                               if self._on_context else None,
            )
            for p in self._visible_projects(projects)
        ]
        if not rows:
            text = (
                f"Indexing {self._provider_label} sessions…"
                if self._loading
                else "  (no matches — press / to edit, Ctrl-U to clear)"
                if self._filter
                else (
                    f"No {self._provider_label} projects yet\n"
                    "↑ to + New project, Enter\n? Mouse and copy help"
                )
            )
            rows = [urwid.Text(text, align="center")]
        return rows

    def _visible_projects(
        self, projects: list[Project] | None = None,
    ) -> list[Project]:
        needle = self._filter.lower()
        visible = [
            project for project in (
                self._all_projects if projects is None else projects
            )
            if fuzzy_match(needle, str(project.real_path))
        ]
        # Discovery already orders projects by recent activity. A stable sort
        # moves favorites to the front without disturbing that order within
        # either group.
        return sorted(
            visible,
            key=lambda project: project.real_path not in self._favorite_paths,
        )

    def set_provider_label(self, label: str) -> None:
        """Update provider-specific empty text, including empty-to-empty switches."""
        if self._provider_label == label:
            return
        self._provider_label = label
        self._refresh_rows()

    def set_projects(self, projects: list[Project]) -> None:
        if self._all_projects == projects:
            return
        self._all_projects = projects
        self._refresh_rows()

    def set_loading(self, loading: bool) -> None:
        """Distinguish an unpublished provider index from a real empty list."""
        if self._loading == loading:
            return
        self._loading = loading
        self._refresh_rows()

    def set_selected(self, encoded_name: str | None) -> None:
        if self._selected_encoded_name == encoded_name:
            return
        self._selected_encoded_name = encoded_name
        self._refresh_rows()

    def set_context_selected(self, encoded_name: str | None) -> None:
        if self._context_encoded_name == encoded_name:
            return
        self._context_encoded_name = encoded_name
        self._refresh_rows()

    def set_favorite_paths(self, paths: set[Path]) -> None:
        if self._favorite_paths == paths:
            return
        self._favorite_paths = set(paths)
        self._refresh_rows()

    def set_filter(self, needle: str) -> None:
        if self._filter == needle:
            return
        self._filter = needle
        if self._linebox is not None:
            self._linebox.set_title(self.section_title)
        self._refresh_rows()

    @property
    def filter_text(self) -> str:
        return self._filter

    @property
    def section_title(self) -> str:
        """Expose otherwise-hidden restored filter state in the pane chrome."""
        return "Projects [filtered]" if self._filter else "Projects"

    @property
    def section_count(self) -> str:
        if self._loading:
            return "…"
        total = len(self._all_projects)
        if not self._filter:
            return str(total)
        return f"{len(self._visible_projects())}/{total}"

    def _refresh_rows(self) -> None:
        # Remember the currently-focused row's identity (project encoded_name).
        prior_focus = self._remember_focus()

        new_rows = self._build_rows(self._all_projects)
        self._walker[:] = new_rows

        self._restore_focus(prior_focus)

    @staticmethod
    def _row_key(row: "_ProjectRow") -> str:
        return row.project.encoded_name

    def _remember_focus(self) -> str | None:
        return remember_focus(self._walker, _ProjectRow, self._row_key)

    def _restore_focus(self, encoded_name: str | None) -> None:
        restore_focus(self._walker, _ProjectRow, encoded_name, self._row_key)

    def focused_project(self) -> Project | None:
        if self._pile.focus_position == 0:
            return None
        if not self._walker:
            return None
        focus_w, _ = self._walker.get_focus()
        if isinstance(focus_w, _ProjectRow):
            return focus_w.project
        return None

    def is_focus_new_project(self) -> bool:
        return self._pile.focus_position == 0

    def keypress(self, size, key):
        if key == "enter":
            if self.is_focus_new_project():
                self._on_select(None)
                return None
            proj = self.focused_project()
            if proj is not None:
                # Enter = double-click equivalent (steals focus to sessions).
                if self._on_double_click:
                    self._on_double_click(proj)
                else:
                    self._on_select(proj)
                return None
        # Consume up/down at pane boundaries — Tab/Shift-Tab is the only way
        # to switch panes, preventing accidental overscroll into sibling panes.
        if key == "up" and self._pile.focus_position == 0:
            return None
        if key == "down" and self._pile.focus_position == 2 and self._walker:
            cur = self._walker.focus
            last = None
            for i, w in enumerate(self._walker):
                if isinstance(w, _ProjectRow):
                    last = i
            if last is not None and cur == last:
                return None
        return super().keypress(size, key)
