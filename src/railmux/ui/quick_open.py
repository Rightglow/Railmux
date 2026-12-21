"""Search a bounded snapshot of running, starred, and recent sessions."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from queue import Empty
from threading import Thread

import urwid

from railmux.fuzzy import fuzzy_match, fuzzy_match_positions
from railmux.models import Project, SessionMeta
from railmux.prompt_search import HOT_SOURCES, PromptScan, PromptSource, Prompts, load_prompts
from railmux.session_cache import SessionCache
from railmux.ui._widgets import ClickableRow
from railmux.ui.modals import _action_legend, _modal_box
from railmux.ui.running_pane import TASK_VIEWS, RunningEntry


def _provider_attr(provider: str) -> str:
    lower = provider.lower()
    if "cursor" in lower:
        return "search_provider_cursor"
    if "devin" in lower:
        return "search_provider_devin"
    if "codex" in lower:
        return "search_provider_codex"
    if "claude" in lower:
        return "search_provider_claude"
    return "search_provider_other"


def _highlight_runs(
    text: str,
    terms: tuple[str, ...],
    base_attr: str,
    match_attr: str,
) -> list[tuple[str, str]]:
    if not text:
        return []
    hits = fuzzy_match_positions(terms, text)
    if not hits:
        return [(base_attr, text)]
    runs: list[tuple[str, str]] = []
    start = 0
    in_hit = 0 in hits
    for index in range(1, len(text)):
        cur = index in hits
        if cur != in_hit:
            runs.append((match_attr if in_hit else base_attr, text[start:index]))
            start = index
            in_hit = cur
    runs.append((match_attr if in_hit else base_attr, text[start:]))
    return runs


def _choice_markup(
    choice: SessionChoice,
    terms: tuple[str, ...],
    *,
    active: bool,
    input_hit: bool = False,
) -> list[tuple[str, str]]:
    marker = "›" if active else " "
    title = " ".join(choice.title.split())
    project = " ".join(choice.project.split())
    base = "focus" if active else "body"
    dim = "focus" if active else "dim"
    star_attr = "focus" if active else "star"
    provider_attr = "focus" if active else _provider_attr(choice.provider)
    state_attr = (
        "focus" if active
        else ("live" if choice.state.lower().startswith("running") else "dim")
    )
    workspace_attr = "focus" if active else "search_workspace"
    match_attr = "search_match_focus" if active else "search_match"

    parts: list[tuple[str, str]] = [(base, f"{marker} ")]
    if choice.starred:
        parts.append((star_attr, "★ "))
    if choice.running is not None:
        parts.append((base, choice.running.activity + " "))
    parts.append((dim, "["))
    parts.extend(_highlight_runs(choice.provider, terms, provider_attr, match_attr))
    if input_hit:
        # Keep the title ahead of potentially long state and project labels
        # when the second line is reserved for the matching user input.
        parts.append((dim, "] "))
        parts.extend(_highlight_runs(title, terms, base, match_attr))
        if project:
            parts.append((dim, " · "))
            parts.extend(_highlight_runs(project, terms, workspace_attr, match_attr))
        parts.append((dim, " · "))
        parts.extend(_highlight_runs(choice.state, terms, state_attr, match_attr))
        return parts
    parts.append((dim, " · "))
    parts.extend(_highlight_runs(choice.state, terms, state_attr, match_attr))
    parts.append((dim, "] "))
    if project:
        parts.extend(_highlight_runs(project, terms, workspace_attr, match_attr))
        parts.append((dim, " / "))
    parts.extend(_highlight_runs(title, terms, base, match_attr))
    return parts


@dataclass(frozen=True)
class CommandChoice:
    """One executable Railmux action surfaced via ``>`` in QuickOpen."""

    name: str
    shortcut: str
    description: str
    on_run: Callable[[], None]


@dataclass(frozen=True)
class SessionChoice:
    identity: tuple[str, str, str]
    title: str
    provider: str
    project: str
    state: str
    on_open: Callable[[], None]
    starred: bool = False
    source: PromptSource | None = None
    running: RunningEntry | None = None
    model: str | None = None

    def input_terms(self, terms: tuple[str, ...]) -> tuple[str, ...]:
        fields = (self.provider, self.state, self.project, self.title)
        return tuple(t for t in terms if not any(t in f.lower() for f in fields))

    @property
    def label(self) -> str:
        title = " ".join(self.title.split())
        project = " ".join(self.project.split())
        star = "★ " if self.starred else ""
        location = f"{project} / " if project else ""
        return f"{star}[{self.provider} · {self.state}] {location}{title}"


_RESULT_LIMIT = 80
_Match = tuple[tuple[int, int, int, int], SessionChoice, str]


def _rank(choice: SessionChoice, index: int, priority: int, snippet: str = "") -> _Match:
    return ((priority, int(choice.identity[0] != "running"), int(not choice.starred), index),
            choice, snippet)


def recent_claude_sessions(
    projects: Iterable[Project], favorites: set[str],
) -> tuple[SessionMeta, ...]:
    """Read in a worker with an independent cache and no rename writes."""
    cache = SessionCache()
    rows: dict[str, SessionMeta] = {}
    for position, project in enumerate(projects):
        if project.claude_dir == Path():
            continue
        if position < 16:
            for meta in cache.list_sessions(project, top_n=10):
                rows[meta.session_id] = meta
        if not favorites or favorites.issubset(rows):
            continue
        try:
            for path in project.claude_dir.iterdir():
                key = path.stem
                if path.suffix != ".jsonl" or key not in favorites or key in rows:
                    continue
                meta = cache.get(project, key)
                if meta is not None and not meta.background and not meta.continued_in_id:
                    rows[key] = meta
        except OSError:
            continue
    return tuple(rows.values())


def _command_markup(
    command: CommandChoice,
    terms: tuple[str, ...],
    *,
    active: bool,
) -> list[tuple[str, str]]:
    marker = "›" if active else " "
    base = "focus" if active else "body"
    dim = "focus" if active else "dim"
    key_attr = "focus" if active else "btn_key"
    match_attr = "search_match_focus" if active else "search_match"
    parts: list[tuple[str, str]] = [(base, f"{marker} ")]
    parts.extend(_highlight_runs(command.name, terms, base, match_attr))
    if command.shortcut:
        parts.append((dim, "  "))
        parts.append((key_attr, f" {command.shortcut} "))
    if command.description:
        parts.append((dim, "  "))
        parts.extend(_highlight_runs(command.description, terms, dim, match_attr))
    return parts


class _CommandRow(ClickableRow):
    def __init__(
        self,
        command: CommandChoice,
        terms: tuple[str, ...],
        on_click: Callable[[], None],
    ) -> None:
        self._command = command
        self._terms = terms
        self._text = urwid.Text(_command_markup(command, terms, active=False))
        self._style = urwid.AttrMap(self._text, "body")
        super().__init__(self._style, on_click=on_click)

    def set_active(self, active: bool) -> None:
        self._text.set_text(_command_markup(self._command, self._terms, active=active))
        self._style.set_attr_map({None: "focus" if active else "body"})


class _ResultRow(ClickableRow):
    def __init__(
        self,
        choice: SessionChoice,
        terms: tuple[str, ...],
        on_click: Callable[[], None],
        snippet: str = "",
        *,
        compact: bool = False,
    ) -> None:
        self._choice = choice
        self._terms = terms
        self._snippet = snippet
        self._compact = compact
        self._text = urwid.Text("", wrap="ellipsis" if snippet or compact else "space")
        self._detail = urwid.Text("", wrap="ellipsis") if snippet else None
        body = urwid.Pile([self._text, self._detail]) if self._detail is not None else self._text
        self._style = urwid.AttrMap(body, "body")
        self.set_active(False)
        super().__init__(self._style, on_click=on_click)

    def set_active(self, active: bool) -> None:
        self._text.set_text(_choice_markup(
            self._choice, self._terms, active=active, input_hit=self._compact or self._detail is not None,
        ))
        if self._detail is not None:
            dim = "focus" if active else "dim"
            match = "search_match_focus" if active else "search_match"
            terms = tuple(t for t in self._terms if t.lower() in self._snippet.lower())
            self._detail.set_text([(dim, "  You: "), *_highlight_runs(self._snippet, terms, dim, match)])
        self._style.set_attr_map({None: "focus" if active else "body"})


class QuickOpen(urwid.WidgetWrap):
    """Keep filtering in memory and activate only the chosen snapshot entry."""

    _VIEWS = ("All", "Running", "Starred")
    _MOVEMENT = {"up", "down", "page up", "page down", "home", "end"}

    def __init__(
        self,
        choices: Iterable[SessionChoice],
        on_close: Callable[[], None],
        target_label: str,
        *,
        loading: bool = False,
        commands: Iterable[CommandChoice] = (),
        loop: urwid.MainLoop | None = None,
    ) -> None:
        self._on_close = on_close
        self._view = 0
        self._task_view = 0
        self._activity = urwid.Text("", wrap="ellipsis")
        self._detail_visible = False
        self._status_button = urwid.Button("", on_press=lambda _button: self._cycle_status())
        self._status_row = urwid.AttrMap(self._status_button, "scope_chip")
        self._choices = tuple(choices)
        self._commands = tuple(commands)
        self._loading = loading
        self._loop = loop
        self._scan: PromptScan | None = None
        self._prompts: dict[PromptSource, Prompts | None] = {}
        self._matches: list[_Match] = []
        self._total = 0
        self._searching = False
        self._preview_choice: SessionChoice | None = None
        self._preview_text = urwid.Text("", wrap="any")
        self._preview = urwid.BoxAdapter(urwid.Filler(self._preview_text, valign="top"), 3)
        self._preview_reader: Thread | None = None
        self._preview_pending: Thread | None = None
        self._edit = urwid.Edit(("title", "Search: "), wrap="clip")
        self._target = target_label
        self._caption = urwid.Text("", wrap="ellipsis")
        self._compact = False
        self._scope = urwid.Button("", on_press=lambda _button: self._advance())
        self._scope_chip = urwid.AttrMap(self._scope, "scope_chip_all", "focus")
        self._query_row = urwid.Columns([
            self._edit,
            (12, self._scope_chip),
        ])
        self._rows = urwid.SimpleFocusListWalker([])
        self._list = urwid.ListBox(self._rows)
        self._shown: list[SessionChoice] = []
        self._shown_commands: list[CommandChoice] = []
        self._command_mode = False
        self._hint_offset = 0
        self._active_row: _ResultRow | _CommandRow | None = None
        self._header = urwid.Pile([
            self._caption,
            self._query_row,
            urwid.AttrMap(urwid.Divider("─"), "pane"),
        ])
        self._header.focus_position = 1
        footer = urwid.Pile([
            urwid.AttrMap(urwid.Divider("─"), "pane"),
            _action_legend(
                [("↑↓", "Move"), ("↵", "Open"), ("Tab", "View"), ("F3", "Peek"),
                 (">", "Commands"), ("Esc", "Close")],
                align="center",
                separator="  ",
                wrap="space",
            ),
        ])
        self._wide_footer = footer
        self._overview_footer = urwid.Pile([self._activity, footer])
        self._short_footer = urwid.Text(("dim", "↵ Open  Tab  F3 Peek  Esc"), align="center", wrap="clip")
        self._command_footer = urwid.Text(("dim", "↑↓ Move  ↵ Run  Esc Close"), align="center", wrap="clip")
        self._layout = urwid.Frame(self._list, header=self._header, footer=footer, focus_part="header")
        self._frame = urwid.AttrMap(self._layout, "body")
        super().__init__(_modal_box(self._frame, title="Search sessions", pad_x=0))
        urwid.connect_signal(self._edit, "change", lambda _edit, text: self._rebuild(text, new_query=True))
        urwid.connect_signal(self._rows, "modified", self._sync_selection)
        self._rebuild("")

    def render(self, size, focus=False):
        # On a narrow modal the fixed chip can leave just one or two columns
        # for Edit. Urwid can raise when clipping a double-width glyph in that
        # space. Tab still changes scope when there is no room for the button.
        chip_visible = size[0] >= 22
        if chip_visible != (len(self._query_row.contents) == 2):
            if chip_visible:
                self._query_row.contents.append((self._scope_chip, self._query_row.options("given", 12)))
            else:
                self._query_row.focus_position = 0
                del self._query_row.contents[1]
        details = size[1] >= 14 and size[0] >= 52
        if details != self._detail_visible:
            self._detail_visible = details
            self._set_footer()
        compact = size[0] < 52
        if compact != self._compact:
            self._compact = compact
            self._set_footer()
            self._edit.set_caption(("title", "› " if compact else "Search: "))
            self._set_caption()
            if not self._command_mode:
                self._show_matches(self._edit.get_edit_text(), self._selected())
        return super().render(size, focus)

    def _set_footer(self) -> None:
        if self._command_mode:
            self._layout.footer = self._command_footer
        elif self._preview_choice is None:
            if self._detail_visible and self._view == 1:
                self._layout.footer = self._overview_footer
            else:
                self._layout.footer = self._short_footer if self._compact else self._wide_footer
        else:
            self._layout.footer = urwid.Pile([
                urwid.Text(("title", "─ Your inputs · F3 Hide"), wrap="clip"),
                self._preview,
            ])

    def _hide_preview(self) -> None:
        if self._preview_choice is not None:
            self._preview_choice = None
            self._preview_pending = None
            self._set_footer()

    def _display_preview(self, prompts: Prompts | None) -> None:
        choice = self._preview_choice
        if choice is None:
            return
        terms = choice.input_terms(tuple(self._edit.get_edit_text().lower().split()))
        parts = []
        rows = prompts.preview(terms) if prompts else ()
        for label, text in rows:
            parts.append(("dim", ("\n" if parts else "") + label + ": "))
            parts.extend(_highlight_runs(text, terms, "body", "search_match"))
        self._preview_text.set_text(parts or [("dim", "No saved inputs available.")])

    def _toggle_preview(self) -> None:
        if self._preview_choice is not None:
            self._hide_preview()
            return
        choice = self._selected()
        if choice is None:
            return
        self._preview_choice = choice
        self._set_footer()
        source = choice.source
        if source is None or self._loop is None or source in self._prompts:
            self._display_preview(self._prompts.get(source) if source else None)
            return
        self._preview_text.set_text(("dim", "Reading saved inputs…"))
        # A title-only hit or a cold result need not have a retained projection.
        # Serialize explicit reads and never trigger another one on navigation.
        result: list[Prompts | None] = []
        reader = Thread(target=lambda: result.append(load_prompts(source, cache=False)),
                        name="railmux-peek", daemon=True)
        self._preview_pending = reader

        def poll(loop, _data):
            if self._preview_pending is not reader or getattr(loop.widget, "top_w", None) is not self:
                return
            if self._preview_reader is not None and self._preview_reader.is_alive():
                loop.set_alarm_in(0.05, poll)
            elif self._preview_reader is not reader:
                self._preview_reader = reader
                reader.start()
                loop.set_alarm_in(0.05, poll)
            else:
                self._preview_pending = self._preview_reader = None
                self._display_preview(result[0] if result else None)

        self._loop.set_alarm_in(0.05, poll)

    def _set_caption(self, scanned: int = 0) -> None:
        if self._searching and self._scan:
            label = f"{self._target} · Inputs {scanned}/{self._scan.total}"
        else:
            label = f"Open in {self._target}" if self._compact else f"Saved sessions open in {self._target}"
        if self._view == 1 and not self._searching and not self._command_mode:
            label = (f"Live · {self._target}" if self._compact
                     else f"Across agents · Target {self._target} · F3 inputs")
        self._caption.set_text(("dim", label))

    def _cancel_scan(self) -> None:
        self._hide_preview()
        if self._scan is not None:
            self._scan.cancelled.set()
            self._scan = None
            self._searching = False
        self._set_caption()

    def set_choices(self, choices: Iterable[SessionChoice], *, loading: bool) -> None:
        self._cancel_scan()
        self._prompts.clear()
        self._choices = tuple(choices)
        self._loading = loading
        self._rebuild(self._edit.get_edit_text())

    def _poll_prompts(self, loop: urwid.MainLoop, scan: PromptScan) -> None:
        if self._scan is not scan or getattr(loop.widget, "top_w", None) is not self:
            scan.cancelled.set()
            return
        changed = False
        previous = self._selected()
        for _ in range(8):
            try:
                result = scan.results.get_nowait()
            except Empty:
                break
            if result is None:
                self._searching = False
                self._scan = None
                self._set_caption()
                changed = True
                break
            self._set_caption(result.scanned)
            self._prompts.update(result.warm)
            for index, priority, snippet in result.hits:
                self._matches.append(_rank(self._choices[index], index, 6 + priority, snippet))
                self._total += 1
                changed = True
        if self._searching:
            loop.set_alarm_in(0.1, self._poll_prompts, scan)
        if changed:
            self._matches.sort(key=lambda item: item[0])
            # Never silently redirect Enter when a later batch displaces
            # the selected result beyond the visible limit.
            if previous is not None:
                for match in self._matches[_RESULT_LIMIT:]:
                    if match[1] is previous:
                        self._matches[_RESULT_LIMIT - 1] = match
                        break
            del self._matches[_RESULT_LIMIT:]
            self._show_matches(self._edit.get_edit_text(), previous)

    def _cycle_status(self) -> None:
        if self._command_mode:
            return
        # Keep Tab's existing All / Running / Starred sequence intact.
        self._task_view = (self._task_view + 1) % len(TASK_VIEWS) if self._view == 1 else 1
        self._view = 1
        self._rebuild(self._edit.get_edit_text())

    def _advance(self) -> None:
        if self._command_mode:
            return
        self._task_view = 0
        self._view = (self._view + 1) % len(self._VIEWS)
        self._rebuild(self._edit.get_edit_text())

    def _rebuild(self, query: str, *, new_query: bool = False) -> None:
        self._cancel_scan()
        command_mode = bool(query.startswith(">") and self._commands)
        self._command_mode = command_mode
        self._set_caption()
        overview = self._view == 1 and not command_mode
        if overview != (len(self._header.contents) == 4):
            if overview:
                self._header.contents.insert(2, (self._status_row, self._header.options("pack")))
            else:
                del self._header.contents[2]
            self._header.focus_position = 1
        self._set_footer()
        if not query.strip() or self._command_mode:
            self._prompts.clear()
        if self._command_mode:
            self._hint_offset = 0
            self._scope.set_label("Commands")
            cmd_terms = tuple(query[1:].strip().split())
            matched: list[CommandChoice] = []
            for command in self._commands:
                fields = (command.name, command.shortcut, command.description)
                if all(any(fuzzy_match(term, field) for field in fields) for term in cmd_terms):
                    matched.append(command)
            self._shown = []
            self._shown_commands = matched
            self._active_row = None
            self._rows[:] = [
                _CommandRow(command, cmd_terms, partial(self._run_command, command))
                for command in matched
            ] or [urwid.Text(("dim", "No matching commands."))]
            self._rows.set_focus(0)
            self._list.set_focus_valign("top")
            self._sync_selection()
            return

        self._shown_commands = []
        # Keep manual navigation across async refreshes, but let Enter follow
        # the best match when the user changes the query.
        previous = None if new_query else self._selected()
        self._scope.set_label(self._VIEWS[self._view])
        matched_pairs: list[_Match] = []
        terms = tuple(query.split())
        lower_terms = tuple(t.lower() for t in terms)
        phrase = " ".join(lower_terms)
        requests = []
        eligible = 0
        for recency_idx, choice in enumerate(self._choices):
            if choice.source is not None:
                eligible += 1
            if self._view == 1 and choice.identity[0] != "running":
                continue
            if self._task_view and (choice.running is None
                                    or choice.running.task_view != TASK_VIEWS[self._task_view]):
                continue
            if self._view == 2 and not choice.starred:
                continue
            fields = (choice.provider, choice.state, choice.project, choice.title)
            snippet = ""
            if not all(any(fuzzy_match(term, field) for field in fields) for term in terms):
                if choice.source is None:
                    continue
                # A provider/project qualifier may narrow a prompt query. Require
                # literal words in one turn, never fuzzy hits across a long log.
                required = choice.input_terms(lower_terms)
                if choice.source not in self._prompts:
                    requests.append((recency_idx, choice.source, required, eligible <= HOT_SOURCES))
                    continue
                prompts = self._prompts[choice.source]
                hit = prompts.match(required) if prompts else None
                if hit is None:
                    continue
                priority, snippet = hit
                match_rank = 6 + priority
            elif lower_terms:
                title_l = " ".join(choice.title.lower().split())
                if title_l == phrase:
                    match_rank = 0
                elif title_l.startswith(phrase):
                    match_rank = 1
                elif all(f" {t}" in f" {title_l}" for t in lower_terms):
                    match_rank = 2
                elif all(t in title_l for t in lower_terms):
                    match_rank = 3
                elif all(any(t in field.lower() for field in fields) for t in lower_terms):
                    match_rank = 4
                else:
                    match_rank = 5
            else:
                match_rank = 0
            matched_pairs.append(_rank(choice, recency_idx, match_rank, snippet))
        if lower_terms:
            matched_pairs.sort(key=lambda item: item[0])
        self._total = len(matched_pairs)
        self._matches = matched_pairs[:_RESULT_LIMIT]
        if requests and self._loop is not None:
            self._scan = PromptScan(requests)
            self._searching = True
            self._set_caption()
            self._loop.set_alarm_in(0.1, self._poll_prompts, self._scan)
        self._show_matches(query, previous)

    def _show_matches(self, query: str, previous: SessionChoice | None) -> None:
        terms = tuple(query.split())
        if self._view == 1:
            self._status_button.set_label(f"F2 {TASK_VIEWS[self._task_view]} ({self._total})")
        choices = [choice for _rank, choice, _snippet in self._matches]
        self._shown = choices
        self._active_row = None
        hint_rows: list[urwid.Widget] = []
        if not query and self._commands and self._view != 1:
            hint_rows.append(
                urwid.Text(("dim", "  > Commands · F2 Needs you" if self._compact else
                            "  Tip: type > for commands · F2 Needs you · Search titles and user inputs"))
            )
        self._hint_offset = len(hint_rows)
        result_rows: list[urwid.Widget] = [
            _ResultRow(choice, terms, partial(self._open, choice), snippet, compact=self._compact)
            for _, choice, snippet in self._matches
        ]
        if self._searching:
            result_rows.append(urwid.Text(("dim", "  Searching user inputs…")))
        elif not result_rows:
            result_rows.append(urwid.Text(("dim", "Loading recent sessions…" if self._loading else
                                            "No matching sessions.")))
        if self._total > len(choices):
            result_rows.append(
                urwid.Text(("dim", f"  Showing {len(choices)} of {self._total} — refine query to narrow results"))
            )
        self._rows[:] = hint_rows + result_rows
        if previous is not None:
            for index, choice in enumerate(choices):
                if previous.identity == choice.identity:
                    self._rows.set_focus(self._hint_offset + index)
                    self._sync_selection()
                    return
        self._rows.set_focus(self._hint_offset)
        self._list.set_focus_valign("top")
        self._sync_selection()

    def _sync_selection(self) -> None:
        # The search field keeps keyboard focus while the walker selects results.
        row, _ = self._rows.get_focus()
        active_row = row if isinstance(row, (_ResultRow, _CommandRow)) else None
        if active_row is not None and active_row is self._active_row:
            return
        if self._active_row is not None:
            self._active_row.set_active(False)
        if active_row is not None:
            active_row.set_active(True)
        self._active_row = active_row
        choice = active_row._choice if isinstance(active_row, _ResultRow) else None
        if choice is None or choice.running is None or self._view != 1:
            self._activity.set_text("")
        else:
            entry = choice.running
            details = [entry.activity, entry.updated, entry.detail(), choice.model]
            self._activity.set_text(("title", " · ".join(d for d in details if d)))

    def _selected(self) -> SessionChoice | None:
        if self._command_mode or not self._shown:
            return None
        index = self._rows.focus - self._hint_offset
        return self._shown[index] if 0 <= index < len(self._shown) else None

    def _selected_command(self) -> CommandChoice | None:
        if not self._command_mode or not self._shown_commands:
            return None
        index = self._rows.focus
        return self._shown_commands[index] if 0 <= index < len(self._shown_commands) else None

    def _open(self, choice: SessionChoice) -> None:
        self._cancel_scan()
        self._on_close()
        choice.on_open()

    def _run_command(self, command: CommandChoice) -> None:
        self._on_close()
        command.on_run()

    def keypress(self, size, key):
        if key == "esc":
            self._cancel_scan()
            self._on_close()
        elif key == "enter":
            if self._command_mode:
                command = self._selected_command()
                if command is not None:
                    self._run_command(command)
            else:
                choice = self._selected()
                if choice is not None:
                    self._open(choice)
        elif key == "tab":
            self._advance()
        elif key == "f2":
            self._cycle_status()
        elif key == "f3":
            self._toggle_preview()
        elif key in self._MOVEMENT:
            self._hide_preview()
            width, height = size
            self._list.keypress((max(1, width - 2), max(1, height - 7)), key)
        elif key == "ctrl u":
            self._edit.set_edit_text("")
        else:
            return super().keypress(size, key)
        return None

    def mouse_event(self, size, event, button, col, row, focus):
        handled = super().mouse_event(size, event, button, col, row, focus)
        # A pointer may select a button in the header. Keep typing directed
        # to the search field after activating either filter.
        if event == "mouse press" and button == 1:
            self._header.focus_position = 1
            self._query_row.focus_position = 0
        if self._preview_choice is not self._selected():
            self._hide_preview()
        return handled
