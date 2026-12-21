"""Shared chrome for the three sidebar sections."""
from __future__ import annotations

from collections.abc import Callable, Sequence

import urwid

from railmux.ui._widgets import ScrollableSidebarPane
from railmux.ui.running_pane import RunningSessionsPane
from railmux.ui.sessions_pane import SessionsPane


DEFAULT_SIDEBAR_WEIGHTS = (2, 4, 2)


def _truncate_title(title: str, maxcol: int) -> str:
    """Keep the stable section name visible and trim only the trailing detail."""
    maxcol = max(1, maxcol)
    if urwid.str_util.calc_width(title, 0, len(title)) <= maxcol:
        return title
    if maxcol == 1:
        return title[:1]
    pos, _ = urwid.calc_text_pos(title, 0, len(title), maxcol - 1)
    return title[:pos].rstrip() + "…"


class SidebarSection(urwid.WidgetWrap):
    """An unboxed pane preceded by one focus-aware labelled divider."""

    def __init__(
        self,
        pane: ScrollableSidebarPane,
        title: Callable[[], str],
        count: Callable[[], str] | None = None,
        *,
        scope_toggle: tuple[Callable[[], str], Callable[[], None]] | None = None,
        status_menu: tuple[Callable[[], str], Callable[[], None]] | None = None,
        collapse_toggle: tuple[Callable[[], bool], Callable[[], None]] | None = None,
    ) -> None:
        self.pane = pane
        self._title = title
        self._count = count
        self._scope_toggle = scope_toggle
        self._status_menu = status_menu
        self._status_hit: tuple[int, int, int] | None = None
        self._collapse_toggle = collapse_toggle
        self._scope_hit: tuple[int, int, int] | None = None
        self._collapse_hit: tuple[int, int, int] | None = None
        self._collapsed = False
        self._previous_section_focused = False
        self._header = urwid.Text("")
        self._pile = urwid.Pile([
            ("pack", self._header),
            ("weight", 1, pane),
        ])
        self._pile.focus_position = 1
        super().__init__(self._pile)

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    def set_collapsed(self, collapsed: bool) -> None:
        collapsed = bool(collapsed)
        if self._collapsed == collapsed:
            return
        self._collapsed = collapsed
        if collapsed:
            self._pile.contents[:] = [
                (self._header, self._pile.options("pack")),
            ]
            self._pile.focus_position = 0
        else:
            self._pile.contents[:] = [
                (self._header, self._pile.options("pack")),
                (self.pane, self._pile.options("weight", 1)),
            ]
            self._pile.focus_position = 1
        self._invalidate()

    def set_previous_section_focused(self, focused: bool) -> None:
        """Treat this title rule as the previous section's lower boundary."""
        if self._previous_section_focused == focused:
            return
        self._previous_section_focused = focused
        self._invalidate()

    def render(self, size, focus: bool = False):
        maxcol = size[0]
        raw_title = self._title()
        stable, separator, detail = raw_title.partition(" ")
        stable = stable.upper()
        count = self._count() if self._count is not None else ""
        count = str(count).strip()

        is_collapsed = (
            self._collapse_toggle[0]()
            if self._collapse_toggle is not None else self._collapsed
        )
        collapse_button = (
            ("▸" if is_collapsed else "▾")
            if self._collapse_toggle is not None else ""
        )
        prefix = "─ "
        count_segment = f" {count} " if count else ""
        collapse_segment = (
            f"{collapse_button} " if count_segment else f" {collapse_button} "
        ) if collapse_button else ""
        end = "─"
        fixed = prefix + " " + count_segment + collapse_segment + end
        fixed_width = urwid.calc_width(fixed, 0, len(fixed))
        title_width = maxcol - fixed_width
        title_attr = "pane_focus" if focus else "pane"
        rule_attr = "pane_focus" if focus or self._previous_section_focused else "pane"
        title = [(title_attr, _truncate_title(stable + separator + detail, title_width))]

        self._scope_hit = None
        self._status_hit = None
        if self._scope_toggle is not None:
            raw_scope = self._scope_toggle[0]()
            short_scope = raw_scope.split()[0] if raw_scope else raw_scope
            scope_attr = "scope_chip_all" if raw_scope == "All" else "scope_chip"
            leading = stable + " "
            leading_width = urwid.calc_width(leading, 0, len(leading))
            # Prefer a symmetric padded pill (` All ` / ` Devin `); fall back to
            # a compact first-word pill (` Claude `) and drop the count before
            # hiding the button on narrow 23-column sidebars.
            chosen_label: str | None = None
            remaining = -1
            for candidate in (raw_scope, short_scope):
                cand_label = f" {candidate} "
                cand_w = urwid.calc_width(cand_label, 0, len(cand_label))
                if title_width - leading_width - cand_w >= 0:
                    chosen_label = cand_label
                    remaining = title_width - leading_width - cand_w
                    break
            if chosen_label is None:
                compact_collapse = f"{collapse_button} " if collapse_button else ""
                compact_fixed = prefix + " " + compact_collapse + end
                compact_fixed_width = urwid.calc_width(
                    compact_fixed, 0, len(compact_fixed))
                compact_title_width = maxcol - compact_fixed_width
                cand_label = f" {short_scope} "
                cand_w = urwid.calc_width(cand_label, 0, len(cand_label))
                if compact_title_width - leading_width - cand_w >= 0:
                    count_segment = ""
                    collapse_segment = compact_collapse
                    fixed = compact_fixed
                    fixed_width = compact_fixed_width
                    title_width = compact_title_width
                    chosen_label = cand_label
                    remaining = title_width - leading_width - cand_w
            if chosen_label is not None:
                label_width = urwid.calc_width(chosen_label, 0, len(chosen_label))
                title = [(title_attr, leading), (scope_attr, chosen_label)]
                start = urwid.calc_width(prefix, 0, len(prefix)) + leading_width
                self._scope_hit = (maxcol, start, start + label_width)
                status = ""
                if self._status_menu is not None:
                    label = self._status_menu[0]()
                    reserve = len(" [filtered]") if detail == "[filtered]" else 0
                    for text in (f" {label} ", f" {label.split()[0]} ", " f "):
                        if len(text) + 1 + reserve <= remaining:
                            status = text
                            remaining -= len(text) + 1
                            break
                if detail and remaining > 1:
                    title.append((title_attr, " " + _truncate_title(detail, remaining - 1)))
                if status:
                    begin = len(prefix) + 1 + sum(urwid.calc_width(s, 0, len(s)) for _, s in title)
                    self._status_hit = (maxcol, begin, begin + len(status))
                    title.extend([(title_attr, " "), ("scope_chip", status)])

        used = fixed_width + sum(urwid.calc_width(text, 0, len(text)) for _, text in title)
        middle = " " + "─" * max(0, maxcol - used)
        self._collapse_hit = None
        header_parts: list = [
            (rule_attr, prefix), *title, (rule_attr, middle),
            (title_attr, count_segment),
        ]
        if collapse_button:
            btn_start = (
                urwid.calc_width(prefix, 0, len(prefix))
                + sum(urwid.calc_width(text, 0, len(text)) for _, text in title)
                + urwid.calc_width(middle, 0, len(middle))
                + urwid.calc_width(count_segment, 0, len(count_segment))
            )
            btn_width = urwid.calc_width(collapse_segment, 0, len(collapse_segment))
            self._collapse_hit = (maxcol, max(0, btn_start - 1), btn_start + btn_width)
            header_parts.append((title_attr, collapse_segment))
        header_parts.append((rule_attr, end))
        self._header.set_text(header_parts)
        return super().render(size, focus)

    def mouse_event(self, size, event, button, col, row, focus):
        if row == 0 and event == "mouse press" and button == 1:
            if self._status_menu is not None and self._status_hit is not None:
                width, start, end = self._status_hit
                if size[0] == width and start <= col < end:
                    self._status_menu[1]()
                    return True
            if self._scope_toggle is not None and self._scope_hit is not None:
                width, start, end = self._scope_hit
                if size[0] == width and start <= col < end:
                    self._scope_toggle[1]()
                    self._invalidate()
                    return True
            if self._collapse_toggle is not None and self._collapse_hit is not None:
                width, start, end = self._collapse_hit
                if size[0] == width and start <= col < end:
                    self._collapse_toggle[1]()
                    self._invalidate()
                    return True
        if self._collapsed:
            return True
        return super().mouse_event(size, event, button, col, row, focus)


class StableWeightedPile(urwid.Pile):
    """Keep the same section boundaries for rendering, clicks and wheel events."""

    def __init__(self, widget_list, focus_item=None) -> None:
        super().__init__(widget_list, focus_item=focus_item)
        self._bottom_row_debt = 0
        self._fit_key: tuple | None = None
        self._fitted_heights: tuple[int, ...] = ()

    def _fit_sessions(self, width: int, heights: list[int]) -> None:
        """Lend only blank rows to overflowing Sessions at a layout boundary."""
        sections = [section for section, _ in self.contents]
        if not all(isinstance(section, SidebarSection) for section in sections):
            return
        projects, sessions, running = (section.pane for section in sections)
        if not isinstance(sessions, SessionsPane) or not isinstance(running, RunningSessionsPane):
            return
        context = sessions.layout_context
        if context is None:
            self._fit_key = None
            return
        # Do not key on row identities, counts, live status, focus or filter text.
        # These change during polling and navigation, sometimes between clicks.
        key = (width, tuple(heights), context, running.sidebar_scope)
        if key == self._fit_key:
            heights[:] = self._fitted_heights
            return

        # Each section pays for its own title. Leave at least four rows
        # including that title, and never take space occupied by controls.
        demand = 1 + sessions.content_rows(width, sum(heights) - 1)
        # Prefer Running so the top of Sessions stays put for small deficits.
        for index, donor in ((2, running), (0, projects)):
            needed = demand - heights[1]
            if needed <= 0:
                break
            available = heights[index]
            if available <= 4:
                continue
            occupied = 1 + donor.content_rows(width, available - 1)
            take = min(needed, available - max(4, occupied))
            heights[index] -= take
            heights[1] += take
        self._fit_key = key
        self._fitted_heights = tuple(heights)

    def set_bottom_row_debt(self, rows: int) -> None:
        """Charge temporary footer growth to the bottom section first."""
        rows = max(0, int(rows))
        if rows == self._bottom_row_debt:
            return
        self._bottom_row_debt = rows
        self._invalidate()

    def get_rows_sizes(self, size, focus: bool = False):
        if len(size) != 2 or any(
            option[0] not in (urwid.WHSettings.WEIGHT, urwid.WHSettings.PACK)
            for _widget, option in self.contents
        ):
            return super().get_rows_sizes(size, focus)

        maxcol, maxrow = size
        fixed_rows: dict[int, int] = {}
        weights: list[tuple[int, float]] = []
        for idx, (widget, option) in enumerate(self.contents):
            if option[0] == urwid.WHSettings.PACK:
                fixed_rows[idx] = max(1, widget.rows((maxcol,), focus=False))
            else:
                weights.append((idx, float(option[1])))
        if not weights:
            return super().get_rows_sizes(size, focus)

        fixed_total = sum(fixed_rows.values())
        allocation_rows = max(0, maxrow - fixed_total + self._bottom_row_debt)
        remaining = allocation_rows
        remaining_weight = sum(weight for _idx, weight in weights)
        heights = [0] * len(self.contents)
        for idx, rows in fixed_rows.items():
            heights[idx] = rows
        for idx, weight in weights:
            if remaining <= 0 or remaining_weight <= 0:
                rows = 0
            else:
                rows = int(remaining * weight / remaining_weight + 0.5)
            heights[idx] = rows
            remaining -= rows
            remaining_weight -= weight
        # A collapsed/zoomed section or custom weights always take precedence.
        # Fit before subtracting transient footer growth, never in response to it.
        if not fixed_rows and tuple(weight for _, weight in weights) == DEFAULT_SIDEBAR_WEIGHTS:
            self._fit_sessions(maxcol, heights)
        else:
            self._fit_key = None
        # Pay the footer's extra rows from the lowest expanded section first.
        debt = self._bottom_row_debt
        for idx, _weight in reversed(weights):
            take = min(debt, heights[idx])
            heights[idx] -= take
            debt -= take
            if debt == 0:
                break
        widths = (maxcol,) * len(heights)
        sizes = tuple((maxcol, rows) for rows in heights)
        return widths, tuple(heights), sizes


class UnifiedSidebarFrame(urwid.WidgetWrap):
    """Flat horizontal chrome with pointer-local wheel routing."""

    def __init__(
        self,
        sidebar: urwid.Pile,
        panes: Sequence[ScrollableSidebarPane],
    ) -> None:
        if len(panes) != 3:
            raise ValueError("the unified sidebar requires exactly three panes")
        self.sidebar = sidebar
        self.panes = tuple(panes)
        self._bottom = urwid.AttrMap(urwid.Divider("─"), "pane")
        self._layout = urwid.Pile([
            ("weight", 1, sidebar),
            ("pack", self._bottom),
        ])
        self._layout.focus_position = 0
        super().__init__(self._layout)

    def render(self, size, focus: bool = False):
        selected = self.sidebar.focus_position if focus else None
        sections = [widget for widget, _options in self.sidebar.contents]
        for index, section in enumerate(sections):
            if isinstance(section, SidebarSection):
                section.set_previous_section_focused(
                    selected is not None and selected == index - 1)
        bottom_attr = (
            "pane_focus"
            if selected is not None and selected == len(sections) - 1
            else "pane"
        )
        self._bottom.set_attr_map({None: bottom_attr})
        return super().render(size, focus)

    def mouse_event(self, size, event, button, col, row, focus):
        if event == "mouse press" and button in (4, 5) and len(size) >= 2:
            maxcol, maxrow = size[:2]
            inner_cols = maxcol
            inner_rows = maxrow - 1
            if inner_cols <= 0 or inner_rows <= 0:
                return True

            rows = self.sidebar.get_item_rows((inner_cols, inner_rows), focus)
            if not rows:
                return True
            if row >= maxrow - 1:
                section = 2
            else:
                boundary = 0
                section = len(rows) - 1
                for index, section_rows in enumerate(rows):
                    boundary += section_rows
                    if row < boundary:
                        section = index
                        break

            section_rows = rows[section]
            # Every section spends its first allocated row on its title rule.
            pane_rows = section_rows - 1
            if pane_rows <= 0:
                return True
            pane = self.panes[section]
            pane.mouse_event(
                (inner_cols, pane_rows), event, button,
                min(max(col, 0), inner_cols - 1), 0,
                focus and self.sidebar.focus_position == section,
            )
            return True
        return super().mouse_event(size, event, button, col, row, focus)
