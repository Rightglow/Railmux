"""Preview sidebar contrast and space allocation with synthetic data only.

Run with python3 railmux/tools/preview_readability.py from the workspace.
No Railmux import, settings, host files or live panes are needed.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import unicodedata


SCHEMES = {
    # metadata, focused metadata, selected metadata, border
    "A · Subtle": ("808080", "b8b8b8", "b0b0b0", "808080"),
    "B · Current": ("999999", "d0d0d0", "c4c4c4", "808080"),
    "C · High contrast": ("b0b0b0", "e0e0e0", "d8d8d8", "999999"),
}
GREEN = "5faf00"
FOCUS = "005200"
SELECTED = "3a3a3a"
BODY = "d0d0d0"


def fit(text: str, width: int) -> str:
    used = 0
    for index, ch in enumerate(text):
        cells = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + cells > width:
            return fit(text[:index], width - 1) + "…"
        used += cells
    return text + " " * (width - used)


def color(text: str, fg: str, bg: str = "", *, bold: bool = False) -> str:
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return text

    def rgb(hex_value: str) -> str:
        return ";".join(str(c) for c in bytes.fromhex(hex_value))

    style = ("1;" if bold else "") + "38;2;" + rgb(fg)
    if bg:
        style += ";48;2;" + rgb(bg)
    return f"\033[{style}m{text}\033[0m"


def compare(columns: int) -> None:
    """Compare adjacent swatches and the same small text without moving the eye."""
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        print("Colors disabled. Run directly in a terminal without NO_COLOR.")
    samples = (("Dim", ""), ("Focus", FOCUS), ("Sel", SELECTED), ("Rule", ""))
    width = max(1, min((columns - 7) // 3, 14))
    for index, (name, bg) in enumerate(samples):
        print(f"{name:<7}" + "".join(color(key[0].center(width), "000000", s[index])
                                    for key, s in SCHEMES.items()))
        for scheme, colors in SCHEMES.items():
            fg = colors[index]
            text = "─ RUNNING ──────────────" if index == 3 else "Cursor · 4m ago · 2.1k tok"
            print(f"{scheme[0]} #{fg}  " + color(fit(" " + text + " ", max(1, min(columns - 11, 31))), fg, bg))
        print()


def sidebar(width: int, scheme: tuple[str, ...], *, layout: bool = False, lend: bool = False) -> list[str]:
    dim, focused, selected, border = scheme
    rows = []

    def section(title: str, active: bool = False) -> None:
        rows.append(color("─ " + title + " " + "─" * (width - len(title) - 3),
                          GREEN if active else border, bold=active))

    def row(title: str, detail: str, bg: str = "") -> None:
        rows.append(color(fit(" " + title, width), "ffffff" if bg else BODY, bg, bold=bool(bg)))
        meta = focused if bg == FOCUS else selected if bg == SELECTED else dim
        rows.append(color(fit("   " + detail, width), meta, bg))

    section("Projects")
    rows.append(color(fit("+ New project", width), dim))
    rows.append(color("─" * width, dim))
    rows.append(color(fit(" › sample-app", width), BODY))
    if layout and not lend:
        rows.extend([" " * width] * 4)
    section("Sessions", True)
    rows.append(color(fit("+ New session", width), dim))
    rows.append(color("─" * width, dim))
    row("SSH picker · 主机别名", "Cursor · 4m ago · 2.1k tok", FOCUS)
    row("Review keyboard navigation", "Codex · 23m ago · 8.4k tok", SELECTED)
    row("修复窗口缩放后的光标位置", "Devin · 2h ago · 1.2k tok")
    row("Update onboarding notes", "Claude · Yesterday")
    if layout:
        row("Check search ordering", "Cursor · 2d ago")
        row("补充终端回归用例", "Codex · 3d ago")
        row("Inspect log output", "Devin · 3d ago")
        row("Improve startup", "Claude · 4d ago")
        row("Demo cold start", "Cursor · 5d ago")
        row("切换项目时保留位置", "Codex · 6d ago")
        row("Test Unicode input", "Claude · 7d ago")
        # As in Urwid, an odd number of body rows can show a final title alone.
        del rows[28 if lend else 24:]
    section("Running · All")
    for dot, title in (("ffd700", "[Codex] Review keyboard navigation"),
                       (GREEN, "[Cursor] SSH picker · 主机别名"),
                       ("00e5ff", "[Devin] 修复窗口缩放后的光标位置")):
        rows.append(color(" ● ", dot) + color(fit(title, width - 3), BODY))
    if layout and not lend:
        rows.extend([" " * width] * 4)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--layout", action="store_true", help="compare fixed and borrowed space")
    mode.add_argument("--compare", action="store_true", help="isolate the four color differences")
    args = parser.parse_args()
    columns = shutil.get_terminal_size().columns
    if args.compare:
        compare(columns)
        return
    names = list(SCHEMES)
    if args.layout:
        names = ["Fixed · 8 / 16 / 8", "Adaptive · 4 / 24 / 4"]
    count = min(len(names), max(1, (columns + 2) // 34))
    width = max(22, min(46, (columns + 2) // count - 2))
    panels = []
    for index, name in enumerate(names):
        scheme = SCHEMES["B · Current"] if args.layout else SCHEMES[name]
        panels.append([color(fit(name, width), "ffffff", bold=True),
                       *sidebar(width, scheme, layout=args.layout, lend=args.layout and index == 1)])
    for start in range(0, len(panels), count):
        for line in zip(*panels[start:start + count]):
            print("  ".join(line))
        print()


if __name__ == "__main__":
    main()
