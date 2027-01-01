"""Sidebar pane: chat sessions currently opened in this railmux instance."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import urwid

from railmux.fuzzy import fuzzy_match
from railmux.models import AttentionCategory, AttentionState
from railmux.ui._widgets import (
    ClickableRow,
    ScrollableSidebarPane,
    remember_focus,
    restore_focus,
)
from railmux.ui.sessions_pane import (
    STATUS_GLYPHS,
    _ATTENTION_MARK,
    _FOCUS_REMAP,
    _SELECTED_MAP,
)


# The scope (which CLIs) and task view (which outcomes) are independent.
TASK_VIEWS = ("Any status", "Needs you", "Unread", "Working", "Idle", "Checking")


@dataclass(frozen=True)
class RunningEntry:
    tmux_name: str  # detached tmux session name (cc-<id>)
    label: str      # display label, e.g. "ger-lang/Refactor X" or "claude-chat/(new)"
    status: str = "idle"  # idle | busy | blocked | done | checking
    attention: AttentionState | None = None
    project_label: str = ""
    provider_label: str = "Agent"
    # Immutable launch token carried by callbacks so a stale row cannot act on
    # a different tmux session that later reused the same human-readable name.
    identity_token: str | None = None
    legacy: bool = False
    lease_warning: str | None = None
    project_path: Path | None = None
    updated: str = ""  # Display precision avoids rebuilding rows on every output write.

    @property
    def task_view(self) -> str:
        # A live retry supersedes a previous alert. Never present an error
        # as an unread success, even during a busy -> done transition.
        if self.status == "checking":
            return "Checking"
        if self.status == "busy":
            return "Working"
        if self.status == "blocked" or self.attention is not None:
            return "Needs you"
        return "Unread" if self.status == "done" else "Idle"

    @property
    def activity(self) -> str:
        if self.status == "blocked":
            return "Blocked"
        if self.attention is not None and self.task_view == "Needs you":
            return "Aborted" if self.attention.category == AttentionCategory.ABORTED else "Error"
        return self.task_view

    def detail(self) -> str:
        if self.status == "blocked":
            return "Check for a question or approval request"
        if self.attention is not None and self.task_view == "Needs you":
            return " ".join(self.attention.summary.split())[:180]
        return {
            "Checking": "Verifying session metadata",
            "Unread": "Finished in the background · open to mark read",
            "Working": "In progress",
            "Idle": "Ready for input",
        }[self.task_view]

    @staticmethod
    def provider_prefix(provider_label: str) -> str:
        return f"[{provider_label}]".ljust(8) + " "


class _RunningRow(ClickableRow):
    def __init__(self, entry: RunningEntry,
                 is_selected: bool = False,
                 on_click: "Callable[[], None] | None" = None,
                 on_double_click: "Callable[[], None] | None" = None,
                 on_right_click: "Callable[[], None] | None" = None,
                 *, shared_project: str = "", align_attention: bool = False) -> None:
        self.entry = entry
        marker = STATUS_GLYPHS.get(entry.status, ("dim", "◦"))
        markup: list = [marker, " "]
        if entry.attention is not None:
            markup.extend([_ATTENTION_MARK, " "])
        elif align_attention:
            markup.append("  ")
        if entry.status == "checking":
            markup.append(("dim", "Checking… "))
        if shared_project:
            # Keep the original label for filtering, actions and status messages.
            prefix = entry.provider_prefix(entry.provider_label)
            title = entry.label.removeprefix(prefix).removeprefix(f"{shared_project}/")
            markup.extend([prefix, title])
        else:
            markup.append(entry.label)
        if entry.legacy:
            markup.extend([("legacy", "  legacy · restart recommended")])
        if entry.lease_warning:
            markup.extend([("status_blocked", "  ⚠ "),
                           ("legacy", entry.lease_warning)])
        self._markup = markup
        self._text = urwid.Text(markup, wrap="ellipsis")
        self._metadata = urwid.Text("", align="right", wrap="clip")
        self._columns = urwid.Columns([self._text])
        self._level = 0
        # Map the status colour onto the selected background, too.
        row_attr = _SELECTED_MAP if is_selected else "live"
        super().__init__(urwid.AttrMap(self._columns, row_attr, focus_map=_FOCUS_REMAP),
                         on_click, on_double_click, on_right_click,
                         click_key=entry.tmux_name,
                         immediate_click=True)

    def set_opening(self, active: bool) -> None:
        self._text.set_text([("title", "Opening… "), *self._markup] if active else self._markup)

    def render(self, size, focus=False):
        # Keep a fixed one-row hit target. Never wrap metadata below a title.
        level = 2 if size[0] >= 70 else 1 if size[0] >= 52 else 0
        if level != self._level:
            self._level = level
            del self._columns.contents[1:]
            if level:
                self._columns.contents.append((self._metadata, self._columns.options(
                    "given", 21 if level == 2 else 10)))
        if level:
            label = self.entry.activity
            if level == 2:
                label += f"  {self.entry.updated:>10}"
            if label != self._metadata.text:
                self._metadata.set_text(("dim", label))
        return super().render(size, focus)


class RunningSessionsPane(ScrollableSidebarPane, urwid.WidgetWrap):
    """Lists every agent session this Railmux instance has opened.

    Single-click switches the remembered display; Enter/double-click also
    transfers keyboard focus to the detached agent.
    """

    def __init__(self, on_select: Callable[[RunningEntry], None],
                 on_context: "Callable[[RunningEntry], None] | None" = None,
                 on_double_detected: "Callable[[], None] | None" = None,
                 provider_label: str = "Agent",
                 *, boxed: bool = True) -> None:
        self._on_select = on_select
        self._on_context = on_context
        self._on_double_detected = on_double_detected
        self._provider_label = provider_label
        self._all_agents = False
        self._boxed = boxed
        self._section_title = "Running"
        self._visible_count = 0
        self._entries: list[RunningEntry] = []
        self._filter = ""
        self.task_filter = TASK_VIEWS[0]
        self.task_counts = dict.fromkeys(TASK_VIEWS, 0)
        self._before_task_filter: str | None = None
        self._pre_filter_focus: str | None = None
        self._opening: _RunningRow | None = None
        self._active_tmux_name: str | None = None
        self._selected_tmux_name: str | None = None
        self._rendered_data: tuple | None = None
        self._walker = urwid.SimpleFocusListWalker(
            [urwid.Text(("dim", "  (no running sessions on this host)"), align="left")]
        )
        self._listbox = urwid.ListBox(self._walker)
        # Keep App's pane-focus colour on chrome instead of leaking it into
        # unstyled running-session text.
        self._body = urwid.AttrMap(self._listbox, "body")
        self._linebox = (
            urwid.LineBox(self._body, title=self._section_title)
            if boxed else None
        )
        super().__init__(self._linebox or self._body)

    def _wheel_chrome_rows(self) -> int:
        return 2 if self._boxed else 0

    def _wheel_border_columns(self) -> int:
        return 2 if self._boxed else 0

    @property
    def section_title(self) -> str:
        count = f" ({self.section_count})" if self._entries or self._filter else ""
        suffix = " [filtered]" if self._filter else ""
        return self._section_title + count + suffix

    @property
    def sidebar_title(self) -> str:
        """Unified-sidebar title with a separate scope and count."""
        return self._section_title + (" [filtered]" if self._filter else "")

    @property
    def sidebar_scope(self) -> str:
        return "All" if self._all_agents else self._provider_label

    @property
    def section_count(self) -> str:
        total = len(self._entries)
        if not self._filter and self.task_filter == TASK_VIEWS[0]:
            return str(total)
        return f"{self._visible_count}/{total}"

    def status_label(self) -> str:
        if self.task_filter != TASK_VIEWS[0]:
            return self.task_filter
        needs = self.task_counts["Needs you"]
        return f"Status !{needs}" if needs else "Status"

    def set_task_filter(self, view: str) -> None:
        if view not in TASK_VIEWS or view == self.task_filter:
            return
        if self.task_filter == TASK_VIEWS[0]:
            self._before_task_filter = self._remember_focus()
        self.task_filter = view
        self._rerender()
        if view == TASK_VIEWS[0]:
            self._restore_focus(self._before_task_filter)
            self._before_task_filter = None

    def set_opening(self, tmux_name: str | None) -> None:
        if self._opening is not None:
            self._opening.set_opening(False)
            self._opening = None
        if tmux_name is not None:
            for row in self._walker:
                if isinstance(row, _RunningRow) and row.entry.tmux_name == tmux_name:
                    self._opening = row
                    row.set_opening(True)
                    break

    def set_active(self, tmux_name: str | None) -> None:
        """Persistently highlight the session attached in the right pane."""
        if self._active_tmux_name == tmux_name:
            return
        self._active_tmux_name = tmux_name
        self._rerender()

    def set_selected(self, tmux_name: str | None) -> None:
        """Temporarily highlight a context-menu target."""
        if self._selected_tmux_name == tmux_name:
            return
        self._selected_tmux_name = tmux_name
        self._rerender()

    def _rerender(self) -> None:
        self._rendered_data = None
        self.set_running(self._entries)

    @property
    def filter_text(self) -> str:
        return self._filter

    def set_provider_label(self, label: str) -> None:
        if self._provider_label == label:
            return
        self._provider_label = label
        self._rerender()

    def set_all_agents(self, enabled: bool) -> None:
        if enabled != self._all_agents:
            self._all_agents = enabled
            self._rerender()

    def set_filter(self, needle: str, *, capture_focus: bool = True) -> None:
        # Loading another provider's saved query is not an interactive filter
        # transition. Drop the outgoing provider's anchor even when both query
        # strings happen to be equal, so clearing cannot target a foreign row.
        if not capture_focus:
            self._pre_filter_focus = None
            self._before_task_filter = None
        if self._filter == needle:
            return
        previous = self._filter
        if capture_focus and not previous and needle:
            self._pre_filter_focus = self._remember_focus()
        prior = self._remember_focus()
        self._filter = needle
        restore_key = (
            self._pre_filter_focus if previous and not needle else prior
        )
        self._rendered_data = None
        self.set_running(self._entries)
        if previous and not needle:
            self._restore_focus(restore_key)
            self._pre_filter_focus = None

    def _visible_entries(self) -> list[RunningEntry]:
        """Return an in-memory filtered view without touching provider data."""
        tokens = self._filter.split()
        if not tokens:
            return list(self._entries)
        project_terms: list[str] = []
        text_terms: list[str] = []
        for token in tokens:
            key, separator, value = token.partition(":")
            if separator and key.lower() == "project":
                # A half-typed ``project:`` must not blank the pane while the
                # user is still entering its value.
                if value:
                    project_terms.append(value)
            else:
                # Unknown key:value tokens deliberately remain ordinary text.
                text_terms.append(token)

        visible: list[RunningEntry] = []
        text_needle = " ".join(text_terms)
        for entry in self._entries:
            if any(not fuzzy_match(term, entry.project_label)
                   for term in project_terms):
                continue
            searchable = " ".join((
                entry.label, entry.project_label, entry.provider_label,
                "" if self._all_agents else self._provider_label))
            if fuzzy_match(text_needle, searchable):
                visible.append(entry)
        return visible

    def _on_double_select(self, entry: RunningEntry) -> None:
        # Paint right focus before attach; the real select-pane stays delayed.
        if self._on_double_detected is not None:
            self._on_double_detected()
        self._on_select(entry, steal_focus=False, from_double=True)

    def set_running(self, entries: list[RunningEntry]) -> None:
        rendered_data = (
            tuple(entries), self._active_tmux_name, self._selected_tmux_name,
            self._filter, self._provider_label)
        if self._rendered_data == rendered_data:
            return
        self._rendered_data = rendered_data

        prior = self._remember_focus()
        self._entries = list(entries)
        visible = self._visible_entries()
        self.task_counts = dict.fromkeys(TASK_VIEWS, 0)
        self.task_counts[TASK_VIEWS[0]] = len(visible)
        for entry in visible:
            self.task_counts[entry.task_view] += 1
        if self.task_filter != TASK_VIEWS[0]:
            visible = [entry for entry in visible if entry.task_view == self.task_filter]
        self._visible_count = len(visible)
        shared_project = ""
        if self._all_agents and visible:
            # Equal basenames in different directories are not a shared project.
            first = visible[0]
            if all(e.project_path == first.project_path and e.project_label == first.project_label
                   for e in visible):
                shared_project = first.project_label
        self._section_title = f"Running {shared_project}" if shared_project else "Running"
        if self._linebox is not None:
            self._linebox.set_title(self.section_title)
        if not visible:
            scope = "agent" if self._all_agents else self._provider_label
            if self.task_filter != TASK_VIEWS[0]:
                text = f"  No matches · f for status ({self.task_filter})"
            elif self._filter:
                text = (
                    f"  (no matching {scope} sessions — "
                    "press / to edit, Ctrl-U to clear)"
                )
            else:
                text = f"  (no running {scope} sessions on this host)"
            self._walker[:] = [urwid.Text(("dim", text), align="left")]
            return
        align_attention = self._all_agents and any(e.attention is not None for e in visible)
        self._walker[:] = [
            _RunningRow(
                e,
                shared_project=shared_project,
                align_attention=align_attention,
                is_selected=(e.tmux_name
                             == (self._selected_tmux_name or self._active_tmux_name)),
                on_click=lambda e=e: self._on_select(
                    e, steal_focus=False),
                on_double_click=lambda e=e: self._on_double_select(e),
                on_right_click=(lambda e=e: self._on_context(e))
                               if self._on_context else None,
            )
            for e in visible
        ]
        self._restore_focus(prior)

    @staticmethod
    def _row_key(row: "_RunningRow") -> str:
        return row.entry.tmux_name

    def _remember_focus(self) -> str | None:
        return remember_focus(self._walker, _RunningRow, self._row_key)

    def _restore_focus(self, tmux_name: str | None) -> None:
        restore_focus(self._walker, _RunningRow, tmux_name, self._row_key)

    def keypress(self, size, key):
        if key == "enter":
            if not self._walker:
                return key
            focus_w, _ = self._walker.get_focus()
            if isinstance(focus_w, _RunningRow):
                self._on_select(focus_w.entry)
                return None
        # Consume up/down at pane boundaries — Tab/Shift-Tab is the only way
        # to switch panes, preventing accidental overscroll into sibling panes.
        if self._walker:
            if key == "up" and self._walker.focus == 0:
                return None
            if key == "down":
                cur = self._walker.focus
                last = None
                for i, w in enumerate(self._walker):
                    if isinstance(w, _RunningRow):
                        last = i
                if last is not None and cur == last:
                    return None
        return super().keypress(size, key)
