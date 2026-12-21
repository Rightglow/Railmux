"""Modal overlay widgets."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path

import urwid
from packaging.version import InvalidVersion, Version

from railmux import __version__
from railmux.models import AttentionState, Project, SessionMeta
from railmux.ssh_connections import Connection
from railmux.ui._widgets import ClickableRow
from railmux.ui.sessions_pane import STATUS_GLYPHS


_READING_MODAL_HORIZONTAL_PADDING = 1


def _modal_box(
    widget,
    *,
    title: str,
    border_attr: str | None = None,
    pad_x: int = 1,
) -> urwid.Widget:
    """Wrap dialog content in a modern rounded border with horizontal breathing room."""
    inner = (
        urwid.Padding(widget, left=pad_x, right=pad_x)
        if pad_x > 0 else widget
    )
    box = urwid.LineBox(
        inner,
        title=title,
        title_attr=border_attr or "title",
        tlcorner="╭",
        tline="─",
        lline="│",
        trcorner="╮",
        blcorner="╰",
        rline="│",
        bline="─",
        brcorner="╯",
    )
    if border_attr is not None:
        return urwid.AttrMap(box, border_attr)
    return box


def _reading_modal_box(widget, *, title: str) -> urwid.Widget:
    """Give long-form modal content one cell of breathing room per side."""
    return _modal_box(widget, title=title, pad_x=_READING_MODAL_HORIZONTAL_PADDING)


def _reading_modal_inner_cols(maxcol: int) -> int:
    """Width received by content inside a padded reading modal."""
    return max(1, maxcol - 2 - 2 * _READING_MODAL_HORIZONTAL_PADDING)


def _action_legend(
    actions: list[tuple[str, str]],
    *,
    align: str = "left",
    separator: str = "\n",
    wrap: str = "clip",
) -> urwid.Text:
    """Render modal actions with Option C1 split-tone keycaps."""
    markup: list = []
    for index, (keys, description) in enumerate(actions):
        if index:
            markup.append(separator)
        markup.extend([("btn_key", f" {keys} "), ("body", f" {description}")])
    return urwid.Text(markup, align=align, wrap=wrap)


def _action_button(
    keys: str,
    description: str,
    *,
    on_click: Callable[[], None],
    click_key: str,
) -> ClickableRow:
    """Render a terminal-safe split-tone keycap action row with a mouse target."""
    label = urwid.Text(
        [
            ("btn_key", f" {keys} "),
            ("btn_label", f" {description} "),
        ],
        align="center",
        wrap="space",
    )
    return ClickableRow(
        urwid.AttrMap(label, "btn_label"),
        on_click=on_click,
        click_key=click_key,
    )


def _attention_lines(attention: AttentionState | None) -> list:
    """Compact, generic rendering for known and future attention categories."""
    if attention is None:
        return []
    raw_category = getattr(attention.category, "value", attention.category)
    category = str(raw_category).replace("_", " ")
    lines = [
        urwid.Divider(),
        urwid.Text(("attention", f"! attention: {category}"), wrap="clip"),
        urwid.Text(f"  {attention.summary}", wrap="clip"),
    ]
    if attention.retryable is True:
        lines.append(urwid.Text(("dim", "  Retrying is likely safe."), wrap="clip"))
    elif attention.retryable is False:
        lines.append(urwid.Text(("dim", "  Retry is unlikely to help."), wrap="clip"))
    return lines


class _ReadOnlyInfoModal(urwid.WidgetWrap):
    """Scrollable details with an always-visible close legend."""

    _NAV_KEYS = {"up", "down", "page up", "page down", "home", "end"}

    def __init__(self, rows: list, *, title: str,
                 on_close: Callable[[], None],
                 footer_actions: tuple[tuple[str, str], ...] = (("↵ / Esc", "close"),)) -> None:
        self._on_close = on_close
        self._listbox = urwid.ListBox(urwid.SimpleFocusListWalker(rows))
        footer = urwid.Pile([
            urwid.Divider(),
            _action_legend(list(footer_actions), separator=" · ", wrap="space"),
        ])
        self._footer = footer
        frame = urwid.AttrMap(urwid.Frame(
            body=self._listbox,
            footer=footer,
            focus_part="body",
        ), "body")
        super().__init__(_modal_box(frame, title=title, pad_x=0))

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("enter", "esc"):
            self._on_close()
            return None
        if key in self._NAV_KEYS:
            inner_cols = max(1, size[0] - 2)
            footer_rows = self._footer.rows((inner_cols,))
            inner_rows = max(1, size[1] - 2 - footer_rows)
            self._listbox.keypress((inner_cols, inner_rows), key)
            return None
        return key


class LaunchNotesModal(_ReadOnlyInfoModal):
    """Short release highlights with a persistent continue instruction."""

    def __init__(
        self,
        version: str,
        sections: tuple[tuple[str, tuple[str, ...]], ...],
        *,
        on_continue: Callable[[], None],
    ) -> None:
        rows: list[urwid.Widget] = []
        for release, highlights in sections:
            if rows:
                rows.append(urwid.Divider())
            rows.append(urwid.Text(("title", release)))
            rows.extend(
                urwid.Padding(urwid.Text(f"• {highlight}"), left=1, right=1)
                for highlight in highlights
            )
        super().__init__(rows, title=f"What’s new in Railmux {version}",
                         on_close=on_continue,
                         footer_actions=(("↑↓", "scroll"), ("Enter / Esc", "continue")))


class ProjectInfoModal(_ReadOnlyInfoModal):
    """Read-only popup with details of the focused project."""

    def __init__(self, project: Project | None, on_close: Callable[[], None]) -> None:
        if project is None:
            body_lines = [urwid.Text("No project selected.")]
        else:
            from datetime import datetime, timezone
            ts = (
                datetime.fromtimestamp(project.last_activity_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if project.last_activity_ts > 0 else "—"
            )
            body_lines = [
                urwid.Text(("title", project.display_name)),
                urwid.Divider(),
                urwid.Text(f"path:           {project.real_path}"),
                urwid.Text(f"encoded:        {project.encoded_name}"),
                urwid.Text(f"sessions:       {project.session_count}"),
                urwid.Text(f"last activity:  {ts}"),
            ]
        super().__init__(body_lines, title="Project info", on_close=on_close)


class QuitConfirmModal(urwid.WidgetWrap):
    """Confirm-quit popup.  y=kill-all, s=soft (keep sessions), n=cancel."""

    def __init__(self, on_confirm: Callable[[], None],
                 on_soft_quit: Callable[[], None] | None = None,
                 on_cancel: Callable[[], None] | None = None,
                 running_count: int = 0,
                 attached_clients: int = 1) -> None:
        self._on_confirm = on_confirm
        self._on_soft_quit = on_soft_quit
        self._on_cancel = on_cancel

        if running_count > 0:
            session_word = "session" if running_count == 1 else "sessions"
            summary = f"{running_count} agent {session_word} still running."
        else:
            summary = "No running sessions."

        action_rows: list[urwid.Widget] = [
            _action_button(
                "y / ↵",
                "hard quit (requires final confirmation)",
                on_click=on_confirm,
                click_key="quit:hard",
            ),
        ]
        if on_soft_quit is not None:
            action_rows.extend([
                urwid.Divider(),
                _action_button(
                    "s",
                    "soft quit (keep sessions alive)",
                    on_click=on_soft_quit,
                    click_key="quit:soft",
                ),
            ])
        action_rows.append(urwid.Divider())
        if on_cancel is not None:
            action_rows.append(_action_button(
                "n / Esc",
                "cancel",
                on_click=on_cancel,
                click_key="quit:cancel",
            ))
        else:
            action_rows.append(_action_legend(
                [("n / Esc", "cancel")],
                align="center",
                wrap="space",
            ))
        self._title = urwid.Text(("title", "Quit railmux?"), align="center")
        self._summary = urwid.Text(("live", summary), align="center")
        self._shared_notice = (
            urwid.Text(
                ("warn", f"Shared by {attached_clients} attached terminals; "
                 "quitting closes this UI in all of them."),
                align="center",
            )
            if attached_clients > 1 else None
        )
        self._actions = urwid.Pile(action_rows)
        body_widgets: list[urwid.Widget] = [
            self._title,
            urwid.Divider(),
            self._summary,
        ]
        if self._shared_notice is not None:
            body_widgets.extend([urwid.Divider(), self._shared_notice])
        body_widgets.extend([
            urwid.Divider(),
            urwid.AttrMap(urwid.Divider("─"), "pane"),
            urwid.Divider(),
            self._actions,
        ])
        body = urwid.AttrMap(urwid.Pile(body_widgets), "body")
        super().__init__(_modal_box(
            urwid.Filler(body, valign="middle"),
            title="Confirm quit",
        ))

    def preferred_height(self, maxcol: int) -> int:
        """Fit every wrapped choice while keeping the confirmation compact."""
        inner = _reading_modal_inner_cols(maxcol)
        body_rows = (
            self._title.rows((inner,))
            + 1
            + self._summary.rows((inner,))
            + 3
            + self._actions.rows((inner,))
        )
        if self._shared_notice is not None:
            body_rows += 1 + self._shared_notice.rows((inner,))
        return max(10, body_rows + 4)  # LineBox borders + vertical breathing room

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("y", "Y", "enter"):
            self._on_confirm()
            return None
        if key in ("s", "S") and self._on_soft_quit is not None:
            self._on_soft_quit()
            return None
        if key in ("n", "N", "esc"):
            if self._on_cancel is not None:
                self._on_cancel()
            return None
        return key


class HardQuitConfirmModal(urwid.WidgetWrap):
    """Final hard-quit warning. y/Y/Enter confirms; n/N/Esc goes back."""

    def __init__(
        self,
        on_confirm: Callable[[], None],
        on_cancel: Callable[[], None],
        running_count: int,
    ) -> None:
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel
        if running_count > 0:
            session_word = "session" if running_count == 1 else "sessions"
            consequence = (
                f"This will stop {running_count} running agent {session_word}."
            )
        else:
            consequence = "No agent sessions are currently running."
        self._title = urwid.Text(
            ("status_blocked", "Confirm hard quit"), align="center"
        )
        self._consequence = urwid.Text(("title", consequence), align="center")
        self._history_notice = urwid.Text(
            ("dim", "Saved conversation history remains, but live agent processes will exit."),
            align="center",
        )
        hard_action = _action_legend(
            [("y / ↵", "quit and stop all sessions")],
            align="center",
            wrap="space",
        )
        back_action = ClickableRow(
            _action_legend(
                [("n / Esc", "back")],
                align="center",
                wrap="space",
            ),
            on_click=on_cancel,
            click_key="quit:hard-back",
        )
        self._actions = urwid.Pile([hard_action, urwid.Divider(), back_action])
        body = urwid.AttrMap(urwid.Pile([
            self._title,
            urwid.Divider(),
            self._consequence,
            self._history_notice,
            urwid.Divider(),
            urwid.AttrMap(urwid.Divider("─"), "pane"),
            urwid.Divider(),
            self._actions,
        ]), "body")
        super().__init__(_modal_box(
            urwid.Filler(body, valign="middle"),
            title="Final confirmation",
            border_attr="status_blocked",
        ))

    def preferred_height(self, maxcol: int) -> int:
        """Fit the warning and both actions at narrow sidebar widths."""
        inner = _reading_modal_inner_cols(maxcol)
        body_rows = (
            self._title.rows((inner,))
            + 1
            + self._consequence.rows((inner,))
            + self._history_notice.rows((inner,))
            + 3
            + self._actions.rows((inner,))
        )
        return max(11, body_rows + 4)

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("y", "Y", "enter"):
            self._on_confirm()
            return None
        if key in ("n", "N", "esc"):
            self._on_cancel()
            return None
        return key


class ExitProgressModal(urwid.WidgetWrap):
    """Non-interactive status shown while synchronous teardown completes."""

    def __init__(self, running_count: int, *, soft: bool) -> None:
        if soft:
            detail = (
                f"Keeping {running_count} agent session"
                f"{'s' if running_count != 1 else ''} running."
            )
        else:
            detail = (
                f"Stopping {running_count} agent session"
                f"{'s' if running_count != 1 else ''}."
            )
        body = urwid.AttrMap(urwid.Filler(urwid.Pile([
            urwid.Text(("title", "Exiting…"), align="center"),
            urwid.Divider(),
            urwid.Text(("dim", detail), align="center"),
        ]), valign="middle"), "body")
        super().__init__(_modal_box(body, title="Railmux"))


class _Selectable(urwid.WidgetWrap):
    """Tiny wrapper that makes any widget selectable for ListBox navigation."""
    def __init__(self, widget):
        super().__init__(widget)

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        return key


class HelpModal(urwid.WidgetWrap):
    """Read-only help plus an explicit entry into a separate support agent."""

    SECTIONS: list[tuple[str, list[tuple[str, str]]]] = [
        ("Mouse and copy", [
            ("Click Help", "If clicks fail, enable mouse reporting. Use ? in the sidebar for Help."),
            ("Right-click", "The terminal may keep this click. Use i for info or s to star."),
            ("railmux ssh", "Drag inside one agent pane and release to copy locally."),
            ("Native Windows", "Same drag gesture in Windows Terminal."),
            ("Direct / WSL", "Drag-to-copy depends on terminal clipboard support (OSC 52)."),
            ("Plain ssh", "Running railmux after ssh follows the remote host's direct mode."),
            ("Fallback", "Use terminal selection and Copy. Ctrl-C may interrupt an agent."),
        ]),
        ("Navigation", [
            ("↑↓", "Move within the focused pane"),
            ("Tab / Shift-Tab", "Switch between expanded Projects, Sessions, Running panes"),
            ("Esc", "Leave filter, close popup, or move up one expanded pane"),
            ("z", "Zoom focused sidebar pane (toggle other panes collapsed)"),
            ("+ / -", "Expand or collapse the second button row"),
        ]),
        ("Actions", [
            ("↵", "Open or resume the selected session"),
            ("n", "Start a new agent session in the current project"),
            ("/", "Filter the focused pane. Ctrl-U clears the filter."),
            ("i", "Details of the focused project / session"),
            ("[ / ]", "Resize divider: shrink / expand railmux sidebar"),
            ("r", "Rename the focused session"),
            ("s", "Toggle star (pin to top of session list)"),
            ("k", "Kill the running agent process (keeps session file)"),
            ("d", "Delete the focused session after confirmation"),
            ("m / More → Mode", "Open the agent Mode picker"),
            ("o", "Open persistent Railmux options"),
            ("t", "Open a terminal in the active project"),
            ("v", "Return to the agent's managed Vim viewer, when open"),
            ("␣", "Preview saved session history"),
            ("F8", "Cycle layout: single / side-by-side / stacked"),
            ("F9", "Toggle left sidebar (hide/show; keeps splits intact)"),
            ("q or Ctrl-C", "Quit railmux (prompts for confirmation)"),
        ]),
        ("Across agents", [
            ("g / More → Search", "Find running, recent, and starred sessions across agents"),
            ("a", "Toggle [All] scope in Sessions or Running, or click its scope button"),
        ]),
        ("Workspace indicator (bottom-left)", [
            ("▣", "Single agent pane"),
            ("◧ / ◨", "Side-by-side. The filled half shows where sidebar actions open."),
            ("⬒ / ⬓", "Stacked. The filled half shows where sidebar actions open."),
            ("Green border", "Pane receiving keyboard input"),
        ]),
        ("Task overview", [
            ("f", "Filter Running by status. Needs you: blocked or failed. Unread: new results."),
            ("g then F2", "Review live tasks across agents. F2 cycles status, F3 peeks at inputs."),
        ]),
        ("Mouse", [
            ("Left click", "Preview a stopped session, or attach a running session"),
            ("Click ▾ / ▸", "Collapse or expand a sidebar section"),
            ("Double-click", "Open session and move focus to it"),
            ("Right-click", "Context menu for the session"),
        ]),
        ("tmux", [
            ("Ctrl-B Tab", "Toggle between sidebar and the Target pane"),
            ("Ctrl-B arrows", "Move spatially between sidebar / agent panes"),
            ("F8", "Cycle layout even while an agent pane has focus"),
            ("Ctrl-B d", "Detach from railmux (keep sessions alive)"),
            ("Ctrl-B :detach-client -a",
             "Keep this terminal and detach every other attached client"),
            ("q then s",
             "Soft quit closes the shared UI in every attached view; agents survive"),
        ]),
        ("", [
            ("Each session runs in its own detached tmux session.",
             "Switching keeps every agent alive — no responses"),
            ("or tool calls are interrupted.",
             "Ctrl-B d detaches from railmux, everything keeps running."),
        ]),
    ]

    @staticmethod
    def _legend_rows() -> list:
        """Use the same shapes and colours as both sidebar lists."""
        return [
            urwid.Text([
                STATUS_GLYPHS["idle"], " idle · ",
                STATUS_GLYPHS["busy"], " busy · ",
                STATUS_GLYPHS["done"], " done (unread) · ",
                STATUS_GLYPHS["blocked"], " blocked",
            ]),
            urwid.Text("★ = starred (pinned to top of session list)"),
        ]

    def __init__(
        self,
        on_close: Callable[[], None],
        *,
        provider_label: str,
        on_ask: Callable[[], None] | None,
    ) -> None:
        self._on_close = on_close
        self._on_ask = on_ask
        rows: list = [
            urwid.Text(("title", "Terminal setup and demos")),
            urwid.Text("https://rightglow.github.io/Railmux/#terminal-setup", wrap="any"),
            urwid.Divider(),
        ]
        for section_title, bindings in self.SECTIONS:
            rows.append(urwid.Text(("title", section_title)))
            for key, desc in bindings:
                key_widget = (
                    urwid.Text(("modal_key", key), align="left")
                    if section_title else urwid.Text(key, align="left")
                )
                rows.append(urwid.Columns([
                    ("weight", 1, key_widget),
                    ("weight", 2, urwid.Text(desc, align="left")),
                ], dividechars=1))
            rows.append(urwid.Divider())
        for legend_row in self._legend_rows():
            rows.append(legend_row)
        # Deliberately no _Selectable wrappers: when every row is selectable,
        # ListBox._keypress_down moves focus row-by-row through them all before
        # ever scrolling the viewport.  With bare widgets (none selectable)
        # the ListBox enters the "must scroll" branch immediately — one
        # keypress / wheel tick scrolls one line.
        self._listbox = urwid.ListBox(urwid.SimpleFocusListWalker(rows))
        actions = [("Esc / Enter", "close")]
        if on_ask is None:
            self._header = urwid.Text(
                ("dim", "Ask Railmux is unavailable in this mode."), align="center"
            )
        else:
            self._ask_row = ClickableRow(
                urwid.AttrMap(
                    urwid.Text([
                        ("modal_key", "A"),
                        f"  Ask Railmux with {provider_label}",
                    ], align="center"),
                    "body",
                    "focus",
                ),
                on_click=on_ask,
            )
            self._header = urwid.Pile([
                self._ask_row,
                urwid.Text(
                    ("dim", "Separate safe help session; uses provider tokens."),
                    align="center",
                ),
                urwid.Divider(),
            ])
            actions.append(("A / click", "ask"))
        self._footer = urwid.Pile([
            urwid.Divider(),
            _action_legend(actions, align="center", separator=" · ", wrap="space"),
        ])
        self._frame = urwid.Frame(
            body=self._listbox,
            header=self._header,
            footer=self._footer,
            focus_part="body",
        )
        super().__init__(_reading_modal_box(self._frame, title="Help"))

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("a", "A") and self._on_ask is not None:
            self._on_ask()
            return None
        if key in ("enter", "esc"):
            self._on_close()
            return None
        if key in ("up", "down", "page up", "page down", "home", "end"):
            # Keyboard nav goes directly to the ListBox.  We must bypass the
            # LineBox → WidgetDecoration chain because WidgetDecoration.keypress
            # returns the key unconditionally and never delegates to the inner
            # widget.  Swallow the return so boundary-overflow never leaks to
            # the frame below.
            #
            # Adjust size for the LineBox border (1 char each side) so the
            # ListBox's visibility calculations match what's actually on screen.
            inner_cols = _reading_modal_inner_cols(size[0])
            chrome_rows = (
                self._header.rows((inner_cols,))
                + self._footer.rows((inner_cols,))
            )
            inner = (inner_cols, max(1, size[1] - 2 - chrome_rows))
            self._listbox.keypress(inner, key)
            return None
        return key

    # No mouse_event override — the standard delegation chain (WidgetWrap →
    # DelegateToWidgetMixin → LineBox → ListBox) correctly adjusts coordinates
    # for the LineBox border before forwarding to the ListBox.  Bypassing it
    # would pass wrong coordinates and break hit-testing / scroll handling.
    # _CloseOnClickOverlay independently handles the "click inside must not
    # dismiss" contract by checking the overlay's screen-space rectangle.


class SessionInfoModal(_ReadOnlyInfoModal):
    """Read-only popup showing details of the currently-focused session.

    Dismissed with Esc or Enter.
    """

    def __init__(self, session: SessionMeta | None, running_label: str | None, on_close: Callable[[], None]) -> None:
        if session is None:
            body_lines = [urwid.Text("No session selected.")]
        else:
            body_lines = [
                urwid.Text(("title", session.display_title), wrap="clip"),
                urwid.Divider(),
                urwid.Text(f"project:   {session.project.real_path}"),
                urwid.Text(f"session id: {session.session_id}"),
                urwid.Text(f"messages:  {session.message_count}"),
                urwid.Text(f"tokens:    {session.token_total}"),
            ]
            if session.model:
                body_lines.append(urwid.Text(f"model:     {session.model}"))
            if session.acu_cost is not None:
                body_lines.append(urwid.Text(f"ACU cost:  {session.acu_cost:.2f}"))
            body_lines.extend(_attention_lines(session.attention))
            if session.last_user_message:
                body_lines.append(urwid.Divider())
                body_lines.append(urwid.Text("last user input:"))
                body_lines.append(urwid.Text(("dim", f"  {session.last_user_message}"), wrap="clip"))
            if running_label:
                body_lines.append(urwid.Divider())
                body_lines.append(urwid.Text(("live", f"▶ running in tmux: {running_label}")))
        super().__init__(body_lines, title="Session info", on_close=on_close)



class RunningInfoModal(_ReadOnlyInfoModal):
    """Read-only popup with details of a running session entry."""

    def __init__(self, label: str, tmux_name: str, project: "Project | None",
                 session: "SessionMeta | None", is_placeholder: bool,
                 on_close: Callable[[], None]) -> None:
        body_lines: list = [
            urwid.Text(("title", label), wrap="clip"),
            urwid.Divider(),
            urwid.Text(f"tmux session:  {tmux_name}"),
        ]
        if project is not None:
            body_lines.append(urwid.Text(f"project:       {project.real_path}"))
        else:
            body_lines.append(urwid.Text("project:       (unknown)"))

        if is_placeholder:
            body_lines.append(urwid.Divider())
            body_lines.append(urwid.Text(("live", "(initializing — waiting for the agent to start)")))
        elif session is not None:
            body_lines.append(urwid.Divider())
            body_lines.append(urwid.Text(f"session id:    {session.session_id}"))
            body_lines.append(urwid.Text(f"messages:      {session.message_count}"))
            body_lines.append(urwid.Text(f"tokens:        {session.token_total}"))
            if session.model:
                body_lines.append(urwid.Text(f"model:         {session.model}"))
            if session.acu_cost is not None:
                body_lines.append(urwid.Text(f"ACU cost:      {session.acu_cost:.2f}"))
            body_lines.extend(_attention_lines(session.attention))
            if session.last_user_message:
                body_lines.append(urwid.Text("Last user input"))
                body_lines.append(urwid.Text(("dim", session.last_user_message), wrap="clip"))
        else:
            body_lines.append(urwid.Divider())
            body_lines.append(urwid.Text(("dim", "(session metadata not available)")))

        super().__init__(
            body_lines, title="Running session", on_close=on_close)


class DeleteConfirmModal(urwid.WidgetWrap):
    """Confirm-delete popup for a session. y/Y/Enter confirms; n/N/Esc cancels.

    The potentially long session name and consequences live in a scrollable
    body. The destructive-action keys stay in a fixed footer so a narrow
    sidebar can never hide how to confirm or cancel.
    """

    _NAV_KEYS = {"up", "down", "page up", "page down", "home", "end"}

    def __init__(self, action: str, session_name: str, detail: str,
                 on_confirm: Callable[[], None], on_cancel: Callable[[], None]) -> None:
        self._on_confirm = on_confirm
        self._on_cancel = on_cancel
        self._action = action
        self._session_name = session_name
        self._detail = detail
        rows = [
            _Selectable(urwid.Text(("status_blocked", f"{action}?"), align="center")),
            _Selectable(urwid.Divider()),
            _Selectable(urwid.Text(("title", session_name), align="center")),
            _Selectable(urwid.Divider()),
            _Selectable(urwid.Text(("dim", detail), align="center")),
        ]
        self._listbox = urwid.ListBox(urwid.SimpleFocusListWalker(rows))
        footer = urwid.Pile([
            urwid.AttrMap(urwid.Divider("─"), "pane"),
            _action_legend([
                ("y / ↵", "confirm"),
                ("n / Esc", "cancel"),
            ], align="center", separator="   ", wrap="space"),
        ])
        self._frame = urwid.AttrMap(urwid.Frame(
            body=self._listbox,
            footer=footer,
            focus_part="body",
        ), "body")
        super().__init__(_modal_box(
            self._frame,
            title="Confirm delete",
            border_attr="status_blocked",
        ))

    def preferred_height(self, maxcol: int) -> int:
        """Return a compact height while leaving long content scrollable."""
        inner = _reading_modal_inner_cols(maxcol)
        body_rows = (
            urwid.Text(f"{self._action}?").rows((inner,))
            + 1
            + urwid.Text(self._session_name).rows((inner,))
            + 1
            + urwid.Text(self._detail).rows((inner,))
        )
        return min(16, max(8, body_rows + 4))

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("y", "Y", "enter"):
            self._on_confirm()
            return None
        if key in ("n", "N", "esc"):
            self._on_cancel()
            return None
        if key in self._NAV_KEYS:
            # Delegate through LineBox -> Frame so each decoration adjusts the
            # inner ListBox geometry correctly before navigation.
            super().keypress(size, key)
            return None
        return key


class LayoutSaveModal(urwid.WidgetWrap):
    """Choose how long the current outer-workspace geometry is remembered."""

    _NAV_KEYS = {"up", "down", "page up", "page down", "home", "end"}

    def __init__(
        self,
        on_always: Callable[[], None],
        on_this_time: Callable[[], None],
        on_no: Callable[[], None],
        on_never: Callable[[], None],
        on_back: Callable[[], None],
    ) -> None:
        self._on_always = on_always
        self._on_this_time = on_this_time
        self._on_no = on_no
        self._on_never = on_never
        self._on_back = on_back
        self._title = urwid.Text("Keep this layout?", align="center")
        self._description = urwid.Text(
            "Railmux stores pane proportions, so the layout can be "
            "restored on a differently sized terminal.",
            align="center",
        )
        self._actions = _action_legend([
            ("a", "always"),
            ("t", "this time · next launch once"),
            ("n / ↵", "no · skip this exit"),
            ("v", "never"),
            ("Esc", "back"),
        ], align="center", wrap="space")
        body_rows = [
            _Selectable(self._title),
            _Selectable(urwid.Divider()),
            _Selectable(self._description),
        ]
        self._listbox = urwid.ListBox(urwid.SimpleFocusListWalker(body_rows))
        self._footer = urwid.Pile([urwid.Divider(), self._actions])
        self._frame = urwid.Frame(
            body=self._listbox,
            footer=self._footer,
            focus_part="body",
        )
        super().__init__(urwid.LineBox(self._frame, title="Save layout"))

    def selectable(self) -> bool:
        return True

    def preferred_height(self, maxcol: int) -> int:
        """Fit wrapped explanations and every action at the actual width."""
        inner = max(1, maxcol - 2)
        content_rows = (
            self._title.rows((inner,))
            + 1
            + self._description.rows((inner,))
        )
        footer_rows = self._footer.rows((inner,))
        return max(10, content_rows + footer_rows + 2)

    def keypress(self, size, key):
        if key in ("a", "A"):
            self._on_always()
            return None
        if key in ("t", "T"):
            self._on_this_time()
            return None
        if key in ("n", "N", "enter"):
            self._on_no()
            return None
        if key in ("v", "V"):
            self._on_never()
            return None
        if key == "esc":
            self._on_back()
            return None
        if key in self._NAV_KEYS:
            super().keypress(size, key)
            return None
        return key


class _OptionRow(urwid.WidgetWrap):
    """One keyboard- and mouse-selectable policy value."""

    def __init__(
        self,
        value: str,
        label: str,
        detail: str,
        on_select: Callable[[str], None],
    ) -> None:
        self.value = value
        self._label = label
        self._detail = detail
        self._on_select = on_select
        self._selected = False
        self._text = urwid.Text("")
        super().__init__(urwid.AttrMap(self._text, "body", "focus"))
        self.set_selected(False)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        marker = "[x]" if selected else "[ ]"
        self._text.set_text([
            ("modal_key" if selected else "body", marker),
            f" {self._label} — {self._detail}",
        ])

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("enter", " "):
            self._on_select(self.value)
            return None
        return key

    def mouse_event(self, size, event, button, col, row, focus):
        if event == "mouse press" and button == 1:
            self._on_select(self.value)
            return True
        return super().mouse_event(size, event, button, col, row, focus)


class _SubmenuButton(urwid.Button):
    button_left = urwid.Text("")
    button_right = urwid.Text("›")

    def __init__(self, label: str, on_open: Callable[[], None]) -> None:
        super().__init__(label, on_press=lambda _button: on_open())


class OptionsModal(urwid.WidgetWrap):
    """Full-sidebar product settings with explicit application timing."""

    _NAV_KEYS = {"up", "down", "page up", "page down", "home", "end"}
    _POLICY_LABELS = (
        ("always", "Always"),
        ("ask", "Ask every time"),
        ("never", "Never"),
    )
    _HISTORY_TITLES = {
        "claude_history": "Claude history",
        "codex_history": "Codex history",
        "devin_history": "Devin history",
        "cursor_history": "Cursor history",
    }
    _MODEL_TITLES = {
        "codex_model": "Codex default model",
        "devin_model": "Devin default model",
    }
    _MODEL_FLAG_HINTS = {
        "codex_model": "pass -m <model> on new Codex chats",
        "devin_model": "pass --model <model> on new Devin chats",
    }
    _HISTORY_LABELS = {
        "local": "Local",
        "native": "Native",
        "ask": "Ask on scroll",
    }
    _HISTORY_DETAILS = {
        "claude_history": {
            "local": "use Railmux scrollback",
            "ask": "choose on first upward scroll",
            "native": "use Claude's clickable history",
        },
        "codex_history": {
            "local": "styled scrollback with transcript fallback",
            "native": "use Codex scrolling on its alternate screen",
        },
        "devin_history": {
            "local": "styled tmux scrollback",
            "native": "use native terminal scrolling",
        },
        "cursor_history": {
            "local": "use Railmux scrollback over SSH",
            "native": "use native terminal scrolling",
        },
    }
    _PATH_OPEN_LABELS = (
        ("internal", "Inside · managed Vim"),
        ("ask", "Ask every time"),
        ("external", "Outside Railmux"),
    )
    _SOUND_LABELS = (
        ("off", "Off"),
        ("on", "On"),
    )
    _PANE_HEADER_LABELS = (
        ("auto", "Auto (when sidebar hidden)"),
        ("always", "Always"),
        ("off", "Off"),
    )

    @classmethod
    def path_open_label(cls, policy: str) -> str:
        """Return the exact user-facing label shown for a path policy."""
        return dict(cls._PATH_OPEN_LABELS)[policy]

    def __init__(
        self,
        *,
        agent_label: str,
        connections: Sequence[Connection] = (),
        mode_choices: Callable[[], list[tuple[str, Callable[[], None] | None]]],
        layout_policy: str,
        yolo_policy: str,
        update_policy: str,
        claude_history_policy: str,
        path_open_policy: str,
        codex_history_policy: str = "native",
        devin_history_policy: str = "local",
        cursor_history_policy: str = "local",
        devin_bypass_policy: str = "never",
        notification_sound_policy: str = "off",
        pane_headers_policy: str = "auto",
        codex_default_model: str = "",
        devin_default_model: str = "",
        codex_model_suggestions: Sequence[str] = (),
        devin_model_suggestions: Sequence[str] = (),
        on_layout_policy: Callable[[str], bool],
        on_yolo_policy: Callable[[str], bool],
        on_update_policy: Callable[[str], bool],
        on_claude_history_policy: Callable[[str], bool],
        on_path_open_policy: Callable[[str], bool],
        on_close: Callable[[], None],
        on_codex_history_policy: Callable[[str], bool] | None = None,
        on_devin_history_policy: Callable[[str], bool] | None = None,
        on_cursor_history_policy: Callable[[str], bool] | None = None,
        on_devin_bypass_policy: Callable[[str], bool] | None = None,
        on_notification_sound_policy: Callable[[str], bool] | None = None,
        on_pane_headers_policy: Callable[[str], bool] | None = None,
        on_codex_default_model: Callable[[str], bool] | None = None,
        on_devin_default_model: Callable[[str], bool] | None = None,
    ) -> None:
        self._on_close = on_close
        self._mode_choices = mode_choices
        self._policies = {
            "layout": layout_policy,
            "yolo": yolo_policy,
            "devin_bypass": devin_bypass_policy,
            "update": update_policy,
            "claude_history": claude_history_policy,
            "codex_history": codex_history_policy,
            "devin_history": devin_history_policy,
            "cursor_history": cursor_history_policy,
            "path_open": path_open_policy,
            "notification_sound": notification_sound_policy,
            "pane_headers": pane_headers_policy,
        }
        self._callbacks = {
            "layout": on_layout_policy,
            "yolo": on_yolo_policy,
            "devin_bypass": on_devin_bypass_policy or (lambda _policy: False),
            "update": on_update_policy,
            "claude_history": on_claude_history_policy,
            "codex_history": on_codex_history_policy or (lambda _policy: False),
            "devin_history": on_devin_history_policy or (lambda _policy: False),
            "cursor_history": on_cursor_history_policy or (lambda _policy: False),
            "path_open": on_path_open_policy,
            "notification_sound": on_notification_sound_policy or (lambda _policy: False),
            "pane_headers": on_pane_headers_policy or (lambda _policy: False),
        }
        self._models = {
            "codex_model": codex_default_model,
            "devin_model": devin_default_model,
        }
        self._model_suggestions = {
            "codex_model": tuple(codex_model_suggestions),
            "devin_model": tuple(devin_model_suggestions),
        }
        self._model_callbacks = {
            "codex_model": on_codex_default_model or (lambda _model: False),
            "devin_model": on_devin_default_model or (lambda _model: False),
        }
        self._active_model_edit: tuple[str, urwid.Edit, urwid.Text] | None = None
        self._option_rows: dict[str, list[_OptionRow]] = {}
        self._history_links: dict[str, urwid.Button] = {}
        self._model_links: dict[str, urwid.Button] = {}
        label = f"SSH · {len(connections)} connected" if connections else "SSH & versions"
        hint = self._version_summary(connections)
        ssh_link = _SubmenuButton(f"{label} · {hint or __version__}", partial(self._open_connections, connections))
        mode_link = _SubmenuButton(f"Agent mode · {agent_label}", self._open_mode_page)
        rows: list[urwid.Widget] = [
            urwid.AttrMap(ssh_link, "body", "focus"),
            urwid.AttrMap(mode_link, "body", "focus"),
        ]
        for group, details in self._HISTORY_DETAILS.items():
            labels = tuple((value, self._HISTORY_LABELS[value]) for value in details)
            self._build_group(group, details, labels=labels)
            link = _SubmenuButton(
                self._history_link_label(group),
                partial(self._open_history_page, group),
            )
            self._history_links[group] = link
            rows.append(urwid.AttrMap(link, "body", "focus"))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Layout retention")),
            urwid.Text(
                "Saved when Railmux exits; the current workspace is not "
                "resized. No restart needed."
            ),
        ])
        rows.extend(self._build_group(
            "layout",
            {
                "always": "keep the latest custom layout automatically",
                "ask": "show the layout choice when a custom layout exits",
                "never": "do not save custom pane proportions",
            },
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Codex auto-run (YOLO)")),
            urwid.Text(
                "Applies to future Codex launches; running agents are "
                "unchanged. Always bypasses approvals and sandboxing."
            ),
        ])
        rows.extend(self._build_group(
            "yolo",
            {
                "always": "enable for every new Codex launch",
                "ask": "ask once in each Railmux run before first use",
                "never": "keep approval prompts and sandboxing enabled",
            },
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Devin bypass mode (new chats)")),
            urwid.Text(
                "Applies to newly created Devin chats; resumed chats keep "
                "their saved mode. Always auto-approves all tools without prompts."
            ),
        ])
        rows.extend(self._build_group(
            "devin_bypass",
            {
                "always": "start every new Devin conversation in bypass mode",
                "ask": "ask once in each Railmux run before first use",
                "never": "use Devin's configured default permission mode",
            },
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Default models (new chats)")),
            urwid.Text(
                "Override the default model for new Codex or Devin launches; "
                "resumed sessions keep their own model."
            ),
        ])
        for group in self._MODEL_TITLES:
            link = _SubmenuButton(
                self._model_link_label(group),
                partial(self._open_model_page, group),
            )
            self._model_links[group] = link
            rows.append(urwid.AttrMap(link, "body", "focus"))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Railmux updates")),
            urwid.Text(
                "Applies on the next outer Railmux launch. Offline or failed "
                "checks never block startup; no restart is needed now."
            ),
        ])
        rows.extend(self._build_group(
            "update",
            {
                "always": "install newer stable Railmux releases automatically",
                "ask": "ask before installing each stable update",
                "never": "do not check PyPI for Railmux updates",
            },
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Clicked paths")),
            urwid.Text(
                "Choose whether recognized paths open inside Railmux or on "
                "the client outside Railmux."
            ),
        ])
        rows.extend(self._build_group(
            "path_open",
            {
                "internal": "managed Vim; t selects shell and T returns to Vim",
                "ask": "ask before choosing an opening surface",
                "external": "the client operating system opens the path",
            },
            labels=self._PATH_OPEN_LABELS,
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Notification sound")),
            urwid.Text(
                "Applies immediately in Railmux and railmux ssh. Rings the "
                "terminal bell when a background agent finishes or blocks."
            ),
        ])
        rows.extend(self._build_group(
            "notification_sound",
            {
                "off": "silent (no terminal bell)",
                "on": "ring terminal bell on background finish or approval prompt",
            },
            labels=self._SOUND_LABELS,
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(("title", "Agent pane headers")),
            urwid.Text(
                "Show a compact title strip above each visible agent pane."
            ),
        ])
        rows.extend(self._build_group(
            "pane_headers",
            {
                "auto": "show automatically while the left sidebar is hidden",
                "always": "always show above agent panes",
                "off": "never show agent pane headers",
            },
            labels=self._PANE_HEADER_LABELS,
        ))
        rows.extend([
            urwid.Divider(),
            urwid.Text(
                ("dim", "Settings are saved in "
                 "~/.config/railmux/config.toml")
            ),
            urwid.Text(
                ("dim", "For program paths, managed history capacity, locale, "
                 "or resets, run railmux config outside the workspace.")
            ),
        ])
        self._main_list = urwid.ListBox(urwid.SimpleFocusListWalker(rows))
        self._main_list.focus_position = 1  # Keep Agent mode and downstream navigation unchanged.
        footer = urwid.Text([
            ("modal_key", "↑↓"), " Move  ",
            ("modal_key", "↵"), " Select  ",
            ("modal_key", "Esc"), " Close",
        ], align="center")
        self._frame = urwid.Frame(
            body=self._main_list, footer=footer, focus_part="body")
        super().__init__(_reading_modal_box(self._frame, title="Options"))
        self._sync_rows()

    @staticmethod
    def _link(label: str, callback: Callable[[], None]) -> urwid.AttrMap:
        return urwid.AttrMap(
            urwid.Button(label, on_press=lambda _button: callback()),
            "body", "focus",
        )

    def _history_link_label(self, group: str) -> str:
        policy = self._HISTORY_LABELS[self._policies[group]]
        return f"{self._HISTORY_TITLES[group]} · {policy}"

    @staticmethod
    def _version_summary(connections: Sequence[Connection]) -> str:
        helpers = {c.helper for c in connections}
        if helpers and helpers != {__version__}:
            try:
                if len(helpers) == 1 and Version(next(iter(helpers))) > Version(__version__):
                    return "Reload available"
            except InvalidVersion:
                pass
            return "Mixed versions"
        if any(c.client not in ("unknown", c.helper) for c in connections):
            return "Check versions"
        return ""

    @staticmethod
    def _connection_hint(connection: Connection) -> str:
        if connection.client == "unknown":
            return "Connected · Local version not reported."
        try:
            local, remote = Version(connection.client), Version(connection.helper)
        except InvalidVersion:
            return "Connected · Cannot compare versions."
        if local < remote:
            return "Optional: update Railmux on the connecting computer."
        if remote < local:
            return "Optional: update Railmux on the remote host."
        return "Connected · Versions match." if connection.helper == __version__ else "Connected"

    def _open_connections(self, connections: Sequence[Connection]) -> None:
        rows: list[urwid.Widget] = []
        summary = self._version_summary(connections)
        if not connections:
            rows.append(urwid.Text(("dim", "No SSH display reported. Older helpers may not report.")))
        elif summary == "Reload available":
            rows.append(urwid.Text(("status_warn",
                "Newer version available here.\nSoft quit (q then s), then reconnect.\n"
                "All views close; agents keep running.")))
        elif summary == "Mixed versions":
            rows.append(urwid.Text(("status_warn",
                "Mixed versions. Reconnect older displays first. Features may differ.")))
        rows.append(urwid.Text(f"Workspace     {__version__}"))
        for index, connection in enumerate(connections, 1):
            rows.extend([
                urwid.Divider(),
                urwid.Text(("title", f"SSH {index} · {self._connection_hint(connection)}")),
                urwid.Text(("dim", f"SSH protocol {connection.protocol}")),
                urwid.Text(f"Client        {connection.client}"),
                urwid.Text(f"Remote helper {connection.helper}"),
            ])
        self._open_page("SSH & versions", rows)

    def _open_page(self, title: str, rows: list[urwid.Widget]) -> None:
        self._frame.body = urwid.ListBox(urwid.SimpleFocusListWalker([
            self._link("Back to Options", self._show_main),
            urwid.Text(("title", title)),
            *rows,
        ]))

    def _model_link_label(self, group: str) -> str:
        value = self._models[group] or "Provider default"
        return f"{self._MODEL_TITLES[group]} · {value}"

    def _show_main(self) -> None:
        self._active_model_edit = None
        self._frame.body = self._main_list

    def _open_model_page(self, group: str) -> None:
        current = self._models[group]
        seen: list[str] = []
        for candidate in (*self._model_suggestions[group], current):
            if candidate and candidate not in seen:
                seen.append(candidate)
        hint = self._MODEL_FLAG_HINTS[group]
        option_rows: list[_OptionRow] = [
            _OptionRow(
                "",
                "Provider default",
                "let the provider choose its default model",
                lambda selected, group=group: self._select_model(group, selected),
            )
        ]
        for slug in seen:
            option_rows.append(
                _OptionRow(
                    slug,
                    slug,
                    hint,
                    lambda selected, group=group: self._select_model(group, selected),
                )
            )
        for row in option_rows:
            row.set_selected(row.value == current)
        edit = urwid.Edit("Model: ", edit_text=current)
        status = urwid.Text("")
        self._active_model_edit = (group, edit, status)
        save_btn = self._link(
            "Save custom model",
            partial(self._submit_custom_model, group, edit, status),
        )
        self._open_page(
            self._MODEL_TITLES[group],
            [
                urwid.Text((
                    "dim",
                    "Applies to new conversations only; resumed sessions keep "
                    "their own model.",
                )),
                *option_rows,
                urwid.Divider(),
                urwid.Text(("title", "Custom model")),
                urwid.AttrMap(edit, "body", "focus"),
                save_btn,
                status,
            ],
        )

    def _select_model(self, group: str, model: str) -> None:
        if not self._model_callbacks[group](model):
            return
        self._models[group] = model
        self._model_links[group].set_label(self._model_link_label(group))
        self._show_main()

    def _submit_custom_model(
        self, group: str, edit: urwid.Edit, status: urwid.Text,
    ) -> None:
        candidate = edit.get_edit_text().strip()
        if not self._model_callbacks[group](candidate):
            status.set_text((
                "error",
                "Invalid model name (use letters/digits/._:/@+- or leave empty).",
            ))
            return
        self._models[group] = candidate
        self._model_links[group].set_label(self._model_link_label(group))
        self._show_main()

    def _open_mode_page(self) -> None:
        rows: list[urwid.Widget] = []
        for label, switch in self._mode_choices():
            rows.append(
                urwid.Text(("dim", label)) if switch is None
                else self._link(label, partial(self._activate_mode, switch))
            )
        self._open_page("Agent mode", rows)

    def _activate_mode(self, switch: Callable[[], None]) -> None:
        self._on_close()
        switch()

    def _open_history_page(self, group: str) -> None:
        scope = (
            "Applies in railmux ssh."
            if group in ("devin_history", "cursor_history")
            else "Applies in railmux ssh and managed Windows displays."
        )
        self._open_page(
            self._HISTORY_TITLES[group],
            [
                urwid.Text(("dim", f"{scope} Saved on the agent host and "
                            "used on the next managed history refresh.")),
                *self._option_rows[group],
                urwid.Text(("dim", "The display client's cache capacity is set "
                            "with railmux config on the client.")),
            ],
        )

    def _build_group(
        self,
        group: str,
        details: dict[str, str],
        *,
        labels: tuple[tuple[str, str], ...] | None = None,
    ) -> list[_OptionRow]:
        option_rows = [
            _OptionRow(
                value,
                label,
                details[value],
                lambda selected, group=group: self._select(group, selected),
            )
            for value, label in (labels or self._POLICY_LABELS)
        ]
        self._option_rows[group] = option_rows
        return option_rows

    def _select(self, group: str, policy: str) -> None:
        if policy == self._policies[group]:
            self._on_close()
            return
        if not self._callbacks[group](policy):
            return
        self._policies[group] = policy
        self._sync_rows()
        if group in self._history_links:
            self._history_links[group].set_label(self._history_link_label(group))

    def _sync_rows(self) -> None:
        for group, rows in self._option_rows.items():
            selected = self._policies[group]
            for row in rows:
                row.set_selected(row.value == selected)

    def selectable(self) -> bool:
        return True

    def _editing_custom_model(self) -> bool:
        if self._active_model_edit is None:
            return False
        body = self._frame.body
        if not isinstance(body, urwid.ListBox):
            return False
        focused = body.focus
        if isinstance(focused, urwid.AttrMap):
            focused = focused.original_widget
        return focused is self._active_model_edit[1]

    def keypress(self, size, key):
        if self._editing_custom_model():
            assert self._active_model_edit is not None
            group, edit, status = self._active_model_edit
            if key == "esc":
                self._show_main()
                return None
            if key == "enter":
                self._submit_custom_model(group, edit, status)
                return None
            super().keypress(size, key)
            return None
        if key in ("esc", "o", "O"):
            self._on_close()
            return None
        if key in self._NAV_KEYS or key in ("enter", " "):
            super().keypress(size, key)
            return None
        return key


class YoloConfirmModal(urwid.WidgetWrap):
    """Provider auto-run / bypass prompt with persistent and current-run choices."""

    def __init__(
        self,
        on_always: Callable[[], None],
        on_this_time: Callable[[], None],
        on_no: Callable[[], None],
        on_never: Callable[[], None],
        *,
        title: str = "Codex auto-run",
        heading: str = "Enable Codex auto-run (YOLO)?",
        warning: str = (
            "Codex will run shell commands WITHOUT approval prompts and "
            "WITHOUT sandboxing — full access to your files. Only enable "
            "this if you trust what you run here."
        ),
    ) -> None:
        self._on_always = on_always
        self._on_this_time = on_this_time
        self._on_no = on_no
        self._on_never = on_never
        rows = [
            urwid.Text(heading, align="center"),
            urwid.Divider(),
            urwid.Text(warning, align="center"),
            urwid.Divider(),
            urwid.Text(
                ("dim", "Change later with o Options"),
                align="center"),
        ]
        footer = urwid.Pile([
            urwid.Divider(),
            _action_legend([
                ("a", "always enable"),
                ("t", "this Railmux run only"),
                ("n / ↵ / Esc", "keep off for this Railmux run"),
                ("v", "never ask; keep off"),
            ], align="center", wrap="space"),
        ])
        self._listbox = urwid.ListBox(urwid.SimpleFocusListWalker(rows))
        self._footer = footer
        frame = urwid.AttrMap(
            urwid.Frame(body=self._listbox, footer=footer, focus_part="body"),
            "body",
        )
        super().__init__(_modal_box(frame, title=title, border_attr="modal_key"))

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key in ("a", "A"):
            self._on_always()
            return None
        if key in ("t", "T"):
            self._on_this_time()
            return None
        if key in ("n", "N", "esc", "enter"):
            self._on_no()
            return None
        if key in ("v", "V"):
            self._on_never()
            return None
        if key in ("up", "down", "page up", "page down", "home", "end"):
            inner_cols = max(1, size[0] - 2)
            footer_rows = self._footer.rows((inner_cols,))
            inner_rows = max(1, size[1] - 2 - footer_rows)
            self._listbox.keypress((inner_cols, inner_rows), key)
            return None
        return key


class RenameModal(urwid.WidgetWrap):
    """Scrollable rename field with an always-visible action legend."""

    def __init__(self, current_title: str,
                 on_submit: Callable[[str], None],
                 on_cancel: Callable[[], None]) -> None:
        self._on_submit = on_submit
        self._on_cancel = on_cancel
        self._edit = urwid.Edit(
            caption="title: ", edit_text=current_title, wrap="any")
        self._intro = urwid.Text("Rename session:")
        self._walker = urwid.SimpleFocusListWalker([
            self._intro,
            urwid.Divider(),
            self._edit,
        ])
        self._walker.set_focus(2)
        self._listbox = urwid.ListBox(self._walker)
        self._actions = _action_legend([
            ("↵", "save"),
            ("Ctrl+U", "clear"),
            ("Esc", "cancel"),
        ])
        footer = urwid.Pile([
            urwid.Divider(),
            self._actions,
        ])
        body = urwid.Frame(
            body=self._listbox,
            footer=footer,
            focus_part="body",
        )
        super().__init__(_modal_box(body, title="Rename"))

    def preferred_height(self, maxcol: int) -> int:
        """Grow for wrapped titles, then scroll while keeping actions visible."""
        inner = max(1, maxcol - 2)
        body_rows = self._intro.rows((inner,)) + 1 + self._edit.rows((inner,))
        footer_rows = 1 + self._actions.rows((inner,))
        return min(18, max(10, body_rows + footer_rows + 2))

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key == "enter":
            raw = self._edit.edit_text.strip()
            if raw:
                self._on_submit(raw)
            else:
                self._on_cancel()
            return None
        if key == "esc":
            self._on_cancel()
            return None
        if key == "ctrl u":
            if self._edit.edit_text:
                self._edit.set_edit_text("")
                self._edit.set_edit_pos(0)
            return None
        return super().keypress(size, key)


class _BrowserRow(ClickableRow):
    """A selectable row for the directory browser.  Stores its ``path`` so
    that lookup works correctly even when the list is filtered."""

    def __init__(self, markup, attr, path: Path | None = None,
                 on_click=None):
        self.path = path
        super().__init__(
            urwid.AttrMap(urwid.Text(markup, wrap="clip"),
                          attr, focus_map="focus"),
            on_click=on_click,
            click_key=str(path) if path is not None else None,
        )


class PathBrowser(urwid.WidgetWrap):
    """Directory browser: navigate with arrows, Enter to descend/confirm,
    type to filter entries in real time.

    First row is always ``. (use this path)`` — selecting it confirms
    the current directory.  Subdirectories are listed below with a
    ``/`` suffix.
    """

    def __init__(self, start_path: Path,
                 on_select: Callable[[Path], None],
                 allow_create: bool = False) -> None:
        self._path = start_path.expanduser().resolve()
        self._on_select = on_select
        self._allow_create = allow_create
        self._items: list[Path] = []            # item 0 = current dir
        self._walker = urwid.SimpleFocusListWalker([])
        self._listbox = urwid.ListBox(self._walker)
        self._path_text = urwid.Text("", wrap="clip")
        self._filter_edit = urwid.Edit("filter: ")
        self._filter = ""

        urwid.connect_signal(self._filter_edit, "change", self._on_filter_change)

        self._header_pile = urwid.Pile([
            ("pack", self._path_text),
            ("pack", self._filter_edit),
            ("pack", urwid.Divider("─")),
            ("weight", 1, self._listbox),
            ("pack", urwid.Divider("─")),
            ("pack", urwid.Text([
                "type to filter/create  " if allow_create else "type to filter  ",
                ("modal_key", "↑↓"), " move  ",
                ("modal_key", "↵"), " open  ",
                ("modal_key", "Esc"), " cancel",
            ], align="left")),
        ])
        self._header_pile.focus_position = 3  # the ListBox
        super().__init__(urwid.LineBox(self._header_pile, title="Choose directory"))
        self._refresh()

    # ── filter ────────────────────────────────────────────────────────

    def _on_filter_change(self, _widget, new_text: str) -> None:
        self._filter = new_text
        self._render_list()

    def _visible_entries(self) -> list[Path]:
        """Subset of scanned entries (children) matching the current filter."""
        needle = self._filter.lower()
        children = self._items[2:]  # skip . and ..
        if not needle:
            return children
        return [p for p in children if needle in p.name.lower()]

    def _create_candidate(self) -> Path | None:
        """Return the non-existent path represented by the filter, if any.

        Relative text creates below the directory currently being browsed;
        absolute paths and ``~`` are accepted so New Project can target a path
        that does not have any existing parent visible in the browser.
        """
        raw = self._filter.strip()
        if not self._allow_create or not raw:
            return None
        try:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = self._path / candidate
            candidate = candidate.resolve(strict=False)
            if candidate.exists():
                return None
        except (OSError, RuntimeError):
            return None
        return candidate

    # ── refresh / render ──────────────────────────────────────────────

    def _refresh(self) -> None:
        self._path_text.set_text(str(self._path))
        self._filter_edit.set_edit_text("")
        self._filter = ""
        self._header_pile.focus_position = 3  # back to ListBox
        self._items = [self._path, self._path.parent]
        try:
            entries = sorted(self._path.iterdir(),
                             key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            entries = []
        self._items.extend(entries)
        self._render_list()

    def _render_list(self) -> None:
        rows: list = [
            _BrowserRow(".  (use this path)", "current_path",
                        path=self._path,
                        on_click=lambda: self._enter_path(self._path)),
            _BrowserRow("..  (parent directory)", "live",
                        path=self._path.parent,
                        on_click=lambda: self._enter_path(self._path.parent)),
        ]
        visible = self._visible_entries()
        for p in visible:
            label = p.name + ("/" if p.is_dir() else "")
            rows.append(_BrowserRow(
                "  " + label,
                "live" if p.is_dir() else "dim",
                path=p,
                on_click=lambda p=p: self._enter_path(p),
            ))
        candidate = self._create_candidate()
        create_index: int | None = None
        if candidate is not None:
            create_index = len(rows)
            rows.append(_BrowserRow(
                f"+  create {candidate}/", "current_path", path=candidate,
                on_click=lambda p=candidate: self._on_select(p),
            ))
        if len(rows) == 2 and self._filter:
            rows.append(urwid.Text(("dim", "  (no matches)")))
        self._walker[:] = rows
        # When nothing existing matches, make the explicit create row the
        # Enter target. With matches present, retain the conservative current-
        # directory focus and require the user to select the create row.
        if create_index is not None and not visible:
            self._walker.set_focus(create_index)
        elif self._filter and len(visible) == 1:
            # A unique existing match (including a file) is safer than leaving
            # Enter on `. (use this path)`, which would silently submit the
            # parent directory when the typed target cannot be created.
            self._walker.set_focus(2)
        else:
            self._walker.set_focus(0)

    def _cur_path(self) -> Path | None:
        """Return the path of the focused row (works correctly when filtered)."""
        if not self._walker:
            return None
        w, _ = self._walker.get_focus()
        if isinstance(w, _BrowserRow):
            return w.path
        return None

    def _enter_path(self, p: Path) -> None:
        """Handle selection of a path: confirm current dir, or descend into subdir."""
        if p == self._path:
            self._on_select(self._path)
        elif p.is_dir():
            self._path = p
            self._refresh()
        elif p == self._create_candidate():
            self._on_select(p)

    def selectable(self) -> bool:
        return True

    # ── keyboard ──────────────────────────────────────────────────────

    def keypress(self, size, key):
        # Printable characters go to the filter.
        if len(key) == 1 and key.isprintable():
            self._header_pile.focus_position = 1  # focus the filter Edit
            return self._filter_edit.keypress(size, key)

        if key in ("up", "down", "page up", "page down", "home", "end"):
            self._header_pile.focus_position = 3
            self._listbox.keypress(size, key)
            return None
        if key == "enter":
            self._header_pile.focus_position = 3
            p = self._cur_path()
            if p is not None:
                self._enter_path(p)
            return None
        if key == "backspace":
            self._header_pile.focus_position = 1
            return self._filter_edit.keypress(size, key)
        if key == "esc":
            if self._filter:
                self._filter_edit.set_edit_text("")
                self._filter = ""
                self._header_pile.focus_position = 3
                self._render_list()
                return None
            # No filter — let PathBrowserModal cancel.
            return super().keypress(size, key)
        return super().keypress(size, key)


class PathBrowserModal(urwid.WidgetWrap):
    """Overlay wrapper: Esc calls PathBrowser to go up one level, or
    cancels if already at the root."""

    def __init__(self, start_path: Path,
                 on_submit: Callable[[Path], None],
                 on_cancel: Callable[[], None],
                 allow_create: bool = False) -> None:
        self._on_cancel = on_cancel
        self._browser = PathBrowser(
            start_path, on_submit, allow_create=allow_create)
        super().__init__(self._browser)

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key == "esc":
            # Let the browser try first (e.g. to clear an active filter).
            if self._browser.keypress(size, key) is None:
                return None
            # Browser didn't consume it — cancel the modal.
            self._on_cancel()
            return None
        return super().keypress(size, key)


# ── context menu ───────────────────────────────────────────────────────

class ContextMenu(urwid.WidgetWrap):
    """A compact popup action list for right-click context menus.

    Each item is a ``(label, callback)`` pair.  Selecting an item fires
    its callback and then closes the menu.  Esc closes without acting.
    """

    def __init__(self, items: list[tuple[str, Callable[[], None] | None]],
                 on_close: Callable[[], None], *, title: str = "",
                 focused: int = 0) -> None:
        self._on_close = on_close
        rows: list = []
        for label, cb in items:
            if cb is None:
                rows.append(urwid.Text(("dim", label)))
                continue
            row = ClickableRow(
                urwid.AttrMap(urwid.Text(label), None, focus_map="focus"),
                on_click=lambda cb=cb: self._select(cb),
            )
            rows.append(row)
        self._walker = urwid.SimpleFocusListWalker(rows)
        if items and items[focused][1] is None:
            focused = next((i for i, (_, action) in enumerate(items) if action), focused)
        if items:
            self._walker.set_focus(focused)
        super().__init__(urwid.LineBox(
            urwid.ListBox(self._walker), title=title))

    def _select(self, callback: Callable[[], None]) -> None:
        self._on_close()  # close menu first so the callback can show a new modal
        callback()

    def selectable(self) -> bool:
        return True

    def keypress(self, size, key):
        if key == "esc":
            self._on_close()
            return None
        if key == "enter":
            focus_w, _ = self._walker.get_focus()
            if isinstance(focus_w, ClickableRow) and focus_w._on_click is not None:
                focus_w._on_click()
            return None
        return super().keypress(size, key)
