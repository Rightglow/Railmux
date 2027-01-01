# Railmux — terminal workspace for coding agents

[![Tests](https://github.com/Rightglow/Railmux/actions/workflows/test.yml/badge.svg)](https://github.com/Rightglow/Railmux/actions/workflows/test.yml)
[![PyPI](https://img.shields.io/pypi/v/railmux.svg)](https://pypi.org/project/railmux/)
[![Python](https://img.shields.io/pypi/pyversions/railmux.svg)](https://pypi.org/project/railmux/)
[![License](https://img.shields.io/github/license/Rightglow/Railmux.svg)](https://github.com/Rightglow/Railmux/blob/main/LICENSE)

A persistent terminal workspace to navigate, resume, and run
[Claude Code](https://claude.com/claude-code) and
[Codex](https://github.com/openai/codex) sessions across all your projects.
Devin CLI and Cursor Agent are available as provider previews. See [Devin](#devin-preview) and [Cursor Agent](#cursor-agent-preview).
Railmux gives tmux a project-aware sidebar and one or two live agent panes.
Every agent runs independently, so browsing, switching, detaching, and
responsive layout changes do not interrupt in-progress work.

**[Website & live demo](https://rightglow.github.io/Railmux/)** ·
**[Releases](https://github.com/Rightglow/Railmux/releases)** ·
**[PyPI](https://pypi.org/project/railmux/)**

<p align="center">
  <a href="https://rightglow.github.io/Railmux/">
    <img
      src="https://raw.githubusercontent.com/Rightglow/Railmux/main/web/public/generated/dual-agent-workspace.png"
      alt="Railmux running Claude Code and Codex side by side with a project and session sidebar"
      width="1100"
    />
  </a>
</p>

- **Manage sessions from one sidebar** — start new work, preview or resume
  history, and switch among live Claude Code and Codex agents.
- **Find existing work automatically** — resumable conversations started
  outside Railmux appear in the same project-aware sidebar.
- **Run two agents together** — use single, side-by-side, or stacked layouts
  without stopping the agent hidden by a layout change.
- **Leave without losing momentum** — detach one terminal or soft-quit the
  shared UI while detached agent sessions keep running.
- **Use it comfortably over SSH** — `railmux ssh` coalesces superseded redraws
  and provides responsive, locally cached history scrolling plus local
  drag-to-copy inside either Claude Code or Codex panes.

One-off non-resumable invocations such as `codex exec` are intentionally
filtered from the sidebar.

**Quick answers:** [check clicks and copying](#check-clicks-and-copying) · [use the mouse](#mouse) ·
[switch agent modes](#switching-agent-modes) ·
[start or resume a session](#starting-and-resuming) ·
[copy text from an agent pane](#1-how-do-i-copy-text-from-the-agent-pane)

## Why Railmux?

Agent conversations tend to outlive the terminal tab where they began.
Railmux replaces tmux-window bookkeeping and copied session IDs with one
sidebar: select a project, preview or resume its history, and switch among live
agents without losing their context.

## Quick start

On macOS, Linux, and WSL, Railmux requires Python 3.9+, `tmux`, `less`, and
Claude Code or Codex on `PATH`. Native Windows requires Python 3.10+ and a
Windows-native Claude Code or Codex; Railmux manages its own private
MSYS2/tmux/Python runtime. One supported agent CLI is enough to start.

The supported native-Windows full-screen renderer is Windows Terminal
1.24.10621 or newer. It is a terminal-host requirement, not a package that
`pip` installs. Other ConPTY/xterm-compatible Windows terminals may work, but
their mouse, IME, clipboard, and synchronized-redraw behavior is best effort;
see the [support matrix](https://github.com/Rightglow/Railmux/blob/main/docs/SUPPORT_MATRIX.md).

```bash
pip install railmux
# or: pip3 install railmux
railmux
```

### Check clicks and copying

[Choose your terminal and launch method in the interactive guide](https://rightglow.github.io/Railmux/#terminal-setup).

1. Click **Help** in the sidebar and press `Esc` to close it. If clicking does
   nothing, enable mouse reporting in the terminal on your screen. Press `?`
   in the sidebar for help. Right-click forwarding has [separate settings](#3-mouse-buttons-or-f8f9-dont-work--whats-wrong).
2. Drag across a few visible words inside one agent pane. Paste into an empty
   text editor to check the clipboard.

| How you launched | How copying works |
|---|---|
| `railmux ssh HOST` from your computer | Drag without modifiers. Railmux copies locally on release. Use `railmux ssh HOST --no-mouse` for native selection if you can do without Railmux clicks. |
| Native Windows `railmux` | Drag without modifiers in Windows Terminal. WSL follows the Linux path below. |
| Direct macOS, Linux or WSL, including `ssh HOST` then `railmux` on Unix | Automatic copying depends on terminal support and permission for OSC 52. Try [native selection](#1-how-do-i-copy-text-from-the-agent-pane) if the clipboard stays empty. |

**Keyboard only** — use `Tab` and `↑↓` in the sidebar, `Space` to preview a
session, `Enter` to open it, and `Ctrl-B` then `Tab` to switch focus.

### Installation details

To try Devin, use Railmux 0.4.2 or newer on POSIX or WSL and follow the
[Devin setup](#devin-preview).

On native Windows, that same two-command flow is intentional. The first
`railmux` launch explains and asks once before installing the private runtime,
then opens the ordinary Railmux UI inside it. A fresh runtime uses roughly
700 MB because it contains a complete MSYS2 compatibility base, tmux, and
Python—not because the Railmux package itself is that large. Later versions
normally reuse the verified base automatically.

Railmux requires tmux 2.7+ on macOS, Linux, and WSL. Windows installs and
maintains the required private tmux automatically; it does not replace Git
Bash, adopt an existing MSYS2, edit the system `PATH`, or move provider data.
Codex and Claude Code remain native Windows programs and keep using the same
`%USERPROFILE%\.codex` and `%USERPROFILE%\.claude` directories as direct
PowerShell launches. Advanced inspection, repair, and removal procedures live
in the [Windows runtime guide](https://github.com/Rightglow/Railmux/blob/main/docs/WINDOWS_RUNTIME.md).

If PowerShell reports `Dedicated Railmux tmux: unresponsive` after a long
break, check `railmux --version` and update older Windows previews first.
Run `railmux runtime status --verify` and `railmux doctor`, then retry
`railmux`. A timeout alone cannot tell you whether a workspace is still
running. Leave sockets and provider lock files in place. If you see a
migration warning, exit the older workspace normally after saving your work.

If installation succeeds but your shell says `railmux: command not found`,
the Python user scripts directory is not on `PATH`—this is especially common
with user-level Python installs on macOS. Add it for the current shell, then
put the same line in `~/.zshrc` (macOS default) or `~/.bashrc`:

```bash
export PATH="$(python3 -m site --user-base)/bin:$PATH"
```

On POSIX/WSL, if `tmux` is missing, an interactive Railmux launch can offer to
install it with Homebrew on macOS or `apt-get` on Debian/Ubuntu/WSL, always
after showing the exact command and asking for confirmation. See
[FAQ 5](#5-pip-reports-externally-managed-environment) when system Python
requires a virtual environment.

Preference prompts appear only when relevant—for updates, Codex auto-run,
layout retention, or Claude history on a managed Windows/SSH display. Persistent choices are
not permanent traps: press `o`, or choose **More → Options**, to change them
later. One-time safety confirmations such as dependency installation and
session deletion are intentionally asked at the action itself.

For setup outside the full-screen UI, run `railmux config`; it edits the same
settings as Options and also covers executable paths, managed history capacity,
and the runtime locale. Use `railmux config --remote your-server` to configure
that host without opening or resizing its tmux workspace. See
[Configuration](#configuration) for the complete interface.

If ordinary SSH cannot keep up with full-screen redraws, install Railmux on
your local macOS, Linux, WSL, or native Windows environment and use its
responsive, locally cached SSH display:

```bash
railmux ssh
railmux ssh your-server
```

Run `railmux ssh` to choose a recent host or type an SSH alias, hostname, IP
address, or `user@host`. Press `Enter` to connect, `Tab` to edit the address,
`Del` to forget it, or `Esc` to cancel. Press `F2` to give a host a local
display name; save an empty name to clear it. Press `F3` to pin or unpin
a favorite. Starred hosts stay at the top in the order you pinned them.
The original SSH address stays visible and is always used to connect.
Supply `HOST` to skip the picker (required in scripts).

Startup shows the destination and four steps: connect, check the environment,
open the workspace, and show the first screen. In the picker, if setup fails,
edit the address or press `Enter` to retry.

Both forms remember up to 20 successful destinations, including up to 19
favorites. Only unstarred hosts age out. The client saves addresses, display
names and favorites in `~/.config/railmux/ssh-hosts.json`, not SSH options.
Use `~/.ssh/config` aliases for custom ports, keys, or jump hosts.

The local machine needs an OpenSSH-compatible `ssh` executable on `PATH`;
Railmux checks this before entering its full-screen display.

For several SSH options, use a single quoted group, for example
`railmux ssh your-server --ssh-args='-J jump-host -p 2222'`.

The remote needs Python 3.9+ and `tmux`. With permission, the local client can
install its matching helper into the remote user environment; it never uses
`sudo`. If you prefer to install it yourself, see
[the SSH FAQ](#3-using-railmux-over-ssh) for the `railmux[ssh]` command.
Railmux keeps its managed workspace separate from the remote account's default
tmux server and never rewrites `~/.codex` or `~/.claude` histories except for a
session you explicitly confirm deleting. Run `railmux doctor` for a
privacy-safe local setup report, or
`railmux doctor --remote your-server` for a read-only remote compatibility
preflight. Multiple terminals share one workspace; see
[FAQ 6](#6-can-i-open-railmux-in-multiple-terminal-windows) for focus and
layout limits.

A Linux or macOS client can also connect to a Windows account with
`railmux ssh --remote-platform windows USER@HOST` when its matching managed
runtime is already installed. Railmux does not install a Windows runtime over
SSH.

## Controls

### Mouse

| Action | Effect |
|--------|--------|
| Left-click (non-running) | Preview session history in the Target pane |
| Left-click (running) | Switch the Target pane to that session |
| Wheel over a live agent | Scroll its live terminal history (Railmux-managed on native Windows and over `railmux ssh`; tmux/provider-native on POSIX/WSL local) |
| Double-click | Open/attach in the Target pane and move focus there |
| Right-click session | Context menu (Open, Preview, Info, Rename, Star, Copy title, Term, Delete, plus Kill while running) |
| Right-click project | Copy absolute path, Star/Unstar, Info, or open managed Term |

Unavailable context-menu actions are hidden for the selected session state.
Single-click and `␣` act in the Target pane without moving keyboard focus, but
`␣` always means history while a click on a running row means live attach.
Double-click and `Enter` also move focus there. The terminal must report mouse
buttons to applications for these actions to reach Railmux. Right-click
reporting is sometimes a separate setting from ordinary mouse reporting; see
[FAQ 3](#3-mouse-buttons-or-f8f9-dont-work--whats-wrong).

Copying text out of an agent pane also depends on the connection and terminal;
see [FAQ 1](#1-how-do-i-copy-text-from-the-agent-pane).

### Navigation

| Key | Action |
|-----|--------|
| `↑` / `↓` | Move selection within the focused pane |
| `Tab` / `Shift-Tab` | Cycle focus through Projects, Sessions, Running panes |
| `Ctrl-B Tab` | Toggle directly between the sidebar and Target pane |
| `Esc` | Move focus up: Running → Sessions → Projects |
| `/` | Filter the focused Projects, Sessions, or Running pane by name |

### Session actions

| Key | Action |
|-----|--------|
| `Enter` | Resume or start the selected session |
| `n` | Start a fresh session in the current project |
| `g` | Search sessions across agents (type `>` for command palette) |
| `a` | Toggle `[All]` scope in Sessions or Running |
| `f` | Filter Running by task status |
| `z` | Zoom / restore the focused sidebar pane (or click `▾`/`▸` on a pane title) |
| `i` | Popup with session details |
| `r` | Rename the focused session |
| `s` | Toggle star — starred sessions pinned to top with ⭐ |
| `k` | Kill the running agent process (keeps session file) |
| `d` | Delete the focused session (confirms, then finishes in background) |
| `t` | Open or return to the managed terminal below the Target agent |
| `v` | Return to that agent's managed Vim viewer, when open (`T` alias preserved) |
| `m` | Open the agent Mode picker |
| `o` | Open persistent Railmux options |
| `␣` | Preview canonical history for the selected stopped or running session |
| `F8` | Cycle agent layout: single → side-by-side → stacked |
| `F9` | Toggle left sidebar (hide/show; keeps dual-pane splits intact) |
| `?` | Full help popup with all keybindings |
| `q` or `Ctrl-C` | Quit with confirmation |

Inside Help, press `A` or click **Ask Railmux with Claude Code/Codex** to open
a separate, safety-restricted support session for the current mode. Opening
Help itself never starts an agent or uses provider tokens. Ask Railmux replaces
only the Target pane's display; the agent that was there keeps running and can
be selected again from Running. Codex help is not saved to normal history;
Railmux hides the dedicated help workspace from both providers' Projects list.
Local documentation reads and searches run without approval prompts. Codex is
still enforced by its read-only, network-disabled sandbox; Claude is restricted
to its built-in `Read`, `Glob`, and `Grep` tools, with shell and mutation tools
not exposed. These restrictions depend on the installed provider CLI accepting
the documented safety flags; an incompatible CLI fails closed instead of
starting an unrestricted help agent.
If the help agent exits in a two-pane layout, that pane returns to Railmux's
empty launch surface without collapsing or reordering the other agent pane.
After a soft restart the help session is not restored automatically—open Help
and choose Ask again to reconnect to it.

`+ New project` works in each available agent mode. Browse to an
existing directory and choose `. (use this path)`, or type a new relative,
absolute, or `~`-based path. When no existing entry matches, select the
explicit `+ create …` row (it is focused automatically) and press `Enter`;
railmux creates the directory before starting the agent.

The rename popup starts with the current title pre-filled. Press
`Ctrl-U` to clear the entire input, `Enter` to save a non-empty title, or `Esc`
to cancel.

After a delete is confirmed, its popup closes immediately. The bottom-right
status shows **Deleting “session name”…** while Railmux stops the exact
provider session and removes its history in the background, then reports the
final result.

Press `/` in Projects, Sessions, or Running to filter that section. Active
filters are marked with `[filtered]` and survive a soft restart; reopening `/`
shows the current value. Press `Ctrl-U` in the filter editor to clear it, then
`Enter` to return to the sidebar.

Long titles end in `…`. The footer rotates shortcuts, starting with those
most relevant to the focused pane and whether the selected session is live.

With all three sections open, Projects, Sessions, and Running start at
25%, 50%, and 25% of the sidebar height. If Sessions needs more room,
it borrows blank rows from Running first, then Projects. Railmux checks
the fit when sessions load, when you resize, or when you change projects,
agents or scopes. Moving focus, typing a filter, and routine refreshes
keep the dividers still. Zoom and collapse take precedence.

The first Button Bar row keeps Help, Quit, and Detach visible. Select **More**
to reveal a second row with **Mode**, **Layout**, **Search**, and **Options**.
Select **Less** to collapse it. The `m`, `F8`, `g`, and `o` shortcuts work while
the row is hidden. Narrow sidebars show action names with fewer shortcut labels.
On tmux 3.4 or newer, click the bottom-left agent label
to open the Mode picker, or click the layout symbol to cycle layouts.
Clicking the message at bottom-right copies its complete text to the local
clipboard. Expanding the second Button Bar row takes
its one display line from the bottom Running section; Projects and Sessions
keep the same heights.

After an explicit layout change (`F8` or `[` / `]`), quitting offers to keep
the current pane proportions: **Always** keeps the latest custom layout,
**This time** restores it on the next launch only, and **No** leaves it
unsaved for this exit; **Never** also disables future layout prompts.
`[` and `]` move only the sidebar's right divider; dual-agent layouts split
the remaining area evenly again.
Proportions, rather than cell counts or tmux pane identities, are stored, so a
later terminal may have a different size. If a saved split cannot fit, Railmux
uses safe responsive defaults for that run without overwriting the saved
profile. The first Codex auto-run prompt uses the corresponding choices:
**Always**, **This Railmux run**, **No**, or **Never**.

Press `o`, or select **More → Options**. The first screen shows the **Agent
mode** picker and the current **Claude history**, **Codex history**,
**Devin history**, and **Cursor history** options. Open any history row and choose **Local** or
**Native**. Claude also offers **Ask on scroll**. Select **Back to Options**
to return to the first screen.

Use the arrow keys and `Enter`/`Space`, or click a row. Selecting the active
policy closes Options. `Esc` and `o` also close it. Below the agent settings,
**Layout retention**, **Codex auto-run**, and **Railmux updates** offer
**Always**, **Ask every time**, and **Never**. Layout retention applies on
exit. Codex auto-run applies to future launches.

### Switching agent modes

Press `m` or select **More → Mode** to open the same agent picker. Use the
arrow keys and Enter or click a provider to switch. The bottom-left agent
label and **Options → Agent mode** also offer direct selection. Railmux starts
in your last mode if it is still available.

Each mode remembers its project, filters, sidebar cursor, and scroll position
when you switch. Press `g` in the sidebar or select **More → Search** to find
running, recent, and starred sessions across agents. Exact titles rank above
partial and fuzzy matches, even when a weaker match is running. Use Tab or the view
button to select All, Running, or Starred.

Can't remember a title? Type words from one of your messages. **Search** looks
through available local user inputs in the background, not assistant replies or
tool output. For example, `cursor 光标` can find a Cursor chat with an English
title. Matches below the title and metadata results include a highlighted
`You:` excerpt. Within input matches, opening prompts come first, then the
latest prompt, then earlier turns. You can open a result while search continues
through the remaining sessions in the picker, even beyond 512. The counter
tracks inputs by session. Up to 80 results are shown; new batches keep your
selection. This isn't a full archive: Claude includes recent and starred sessions,
and older turns in long conversations may be omitted.

Press `F3` on a search result to peek at three lines of your saved inputs.
The matching message comes first, or the latest input for a title match.
Press `F3` again to hide it. Navigating away closes the peek without loading
the next conversation. This does not open or resume the session. For full
saved history, use `Space` in the sidebar.
Use `/` for the existing pane filter without searching messages.

Click the scope beside **Running**
or press `a` while Running has focus to toggle between the current CLI and
all running agents. When all visible rows in **Running → All** belong to
one project, its name appears once in the header. Set agent visibility in `railmux config` under
**Program paths → Agent visibility**. Open Mode with `m` to recheck the
executables on the host running your agents. Missing CLIs appear dimmed as
**Unavailable**. If a CLI still has a running session, you can switch to it
to access that session even when the CLI is hidden or unavailable. Install
the missing executable or configure its path before starting another session.

### Devin preview

Install Railmux 0.4.2 or newer, then install and sign in to Devin CLI on
the machine where the agent runs.
Use Devin CLI 3000.14.30821 or newer. In Railmux, choose **More → Mode → Devin**.
Use **+ New project** for a new directory, `n` for a
new conversation, or `Enter` on an existing session to reopen it. Use **Running**
to return to a live Devin pane, and keep your usual `/model` and permission
controls inside Devin.

Railmux owns the live pane through tmux, so ordinary detach and SSH reconnect
preserve it. Devin sessions appear in **Sessions** after the first prompt, with
live busy/blocked/done/idle status dots, `Space` saved-history Preview, optional
new-chat bypass mode (`[devin] auto_run`), and `d` / right-click **Delete**
support via `devin rm`. Ask Railmux is unavailable in this mode. The preview
runs on POSIX and WSL. Native Windows Devin is unavailable.

### Cursor Agent preview

Install and sign in to [Cursor Agent](https://cursor.com/docs/cli) on the Linux
machine running the agent, then select **More → Mode → Cursor**. Railmux detects
`cursor-agent` and the standard `agent` alias. Set `[cursor] binary` to an
explicit executable path for a custom installation.

Use `n` for a new chat, `Enter` to resume a saved CLI chat, and `Space` for
read-only Preview when that chat has a transcript. Running panes stay alive
across Railmux detach and reconnect. Use Cursor's CLI for model selection and
tool permissions. Use `k` to stop a live pane and retain its saved chat.

To delete a chat, select it in Sessions or Running, press `d` or right-click
**Delete**, and confirm. For a verified live chat, Railmux stops that pane
first and waits for its writer to exit. This permanently removes the local
CLI chat store and input history. Saved transcripts, IDE chats and cloud
data remain. If another process owns the chat, the store changes during
shutdown, or identity is uncertain, Railmux keeps the store.
Older panes marked `?` show a terminal title, not a verified chat binding.
They can block deletion even after a soft quit. Once their work is finished,
stop those panes and reopen the matching saved chats from Sessions.

In `railmux ssh`, **Options → Cursor history → Local** lets you scroll each
pane with the wheel or Page Up and Down. **Native** forwards scrolling to the
remote terminal. In a focused live pane, click within the current line of
a recognized Cursor prompt to move the caret, even if the other pane is
scrolled back. Dragging still selects text. Cross-line moves and direct
tmux connections are not covered by this shortcut.
The Linux preview does not support Cursor IDE chats, cloud chats, or Ask Railmux.

### Dual-agent layouts

Railmux distinguishes the **Focused pane** from the **Target pane**. The Focused
pane receives keyboard input; the Target pane is where actions started from the
sidebar take effect. They can differ while you browse the sidebar.

Open the first agent normally, then press `F8` to cycle through single,
side-by-side, and stacked layouts. Pane 2 can remain empty until you choose a
session for it, and layouts that do not fit the terminal are skipped. Returning
to single leaves Pane 2's agent running in the background.

In a split, focus an agent pane to make it the Target pane. After focus returns
to the sidebar, single-click or `␣` acts in that pane without moving keyboard
focus; a running-row click attaches live while `␣` previews history.
Double-click or `Enter` opens there and transfers focus. The status bar
at the bottom-left shows the current layout and Target pane:

| Symbol | Meaning |
|--------|---------|
| `▣` | Single pane |
| `◧` / `◨` | Side-by-side, targeting left / right |
| `⬒` / `⬓` | Stacked, targeting top / bottom |

Agent borders turn green around the Focused pane. When focus is in the sidebar,
the borders return to gray and the layout icon keeps showing the Target pane.
`Ctrl-B Tab` returns directly from either agent pane to the sidebar without
changing that Target, then toggles back to it. `Ctrl-B` plus an arrow remains
spatial: left/right moves across a side-by-side split, while up/down moves
between stacked agent panes.

### Phones and compact terminals

Before switching to full-page compact mode, a dual-agent workspace that can no
longer give both agents at least 50x12 temporarily shows the sidebar plus the
current Target agent. The other agent keeps running in its detached tmux
session. Widening the terminal restores both original slots, their saved
split/stacked proportions, and the attached Target; this responsive projection
does not change the user's saved F8 layout.

Railmux automatically switches to a one-page-at-a-time compact workspace when
either terminal dimension is cramped: fewer than 80 columns or fewer than 24
rows. The existing panes and layout remain alive; the bottom status bar exposes
`[R]` for the Railmux sidebar and `[1]`/`[2]` for the agent panes. The current
page is highlighted. Click a page label when mouse reporting is enabled and
the remote tmux is 3.4 or newer. `Ctrl-B Tab` remains the portable keyboard
toggle between `[R]` and the current Target agent.

When a phone joins an existing workspace, it can open on the sidebar.
Single-tap a Running row to select the target while keeping the list visible.
Double-tap the row or press Enter on it to show the conversation. If you see
an already-open warning, find the live conversation in Running. There is no
need to stop it to switch devices.

F8 still creates, removes, and remembers the second agent pane in compact mode,
although only one page is shown at a time. F9 and divider-resize controls are
unnecessary while a page already fills the screen, so they safely do nothing.
Help and Options temporarily use the sidebar page and return to the previous
page afterward.

Compact mode is selected from the available character-cell geometry, not the
device name or portrait orientation. A phone landscape reported as `20 105` by
`stty size` (20 rows by 105 columns) is compact because it is short; a portrait
desktop monitor such as 60 rows by 100 columns retains the normal wide,
multi-pane UI. Railmux waits until at least 84 columns and 26 rows are available
before returning to wide mode, avoiding repeated changes around the boundary.
The minimum usable workspace is 40 columns by 12 rows.

In Termux, `railmux ssh` keeps mouse support enabled while making the focused
Claude Code or Codex prompt keyboard-friendly. Tap the prompt once to hand
touch input back to Termux, then tap it again to open the soft keyboard.
Railmux restores mouse reporting after typing, when the keyboard closes, or
after a short timeout. This assistance is local to Termux and does not affect
desktop terminals.

### Finding running sessions

Click **Status** in the Running header or press `f` with Running focused.
The menu counts only sessions in the current agent scope and text filter.
Choose **Any status** to clear just the status filter. Use `a` to include
all agents, or `/` to narrow the results further.

- **Needs you** shows blocked sessions and reported errors or aborts.
  Open the session to check for an approval or a question. An error can
  remain visible after you read it.
- **Unread** shows normal background completions you haven't opened.
  Opening the live pane marks the result read. Browsing, searching and
  peeking at saved inputs don't. A failed switch leaves it unread.
- **Working** includes confirmed background waits. **Idle** shows other
  available sessions. **Checking** means Railmux is still verifying a
  recovered Codex session during indexing.

Press `g` then `F2` to review **Needs you** across all agents. Press `F2`
again for **Unread**, or click the status row to cycle through the views.
This overview is a snapshot. Reopen it for the latest changes. On wider
screens the selected row shows status details and the last update when
available. Use `F3` for saved inputs or Enter to open. Tab still switches
between All, Running and Starred and resets the status filter.

Plain text matches the visible session label, project, and provider without
searching message content. Add `project:<name>` to restrict the list to one
project. Claude Code and Codex keep independent Running filters, and blocked
sessions move ahead of the other results.

## History preview

For a stopped session, left-click or press `␣` to view conversation history in
the Target pane without starting or resuming the agent. For a running session,
press `␣` or choose **Preview**. Preview is read-only: it cannot send a message
or change the session. User and assistant messages, tool calls, and abbreviated
tool output are colour-coded, while internal context and encrypted reasoning
are hidden. Codex rewind lineages and Claude Code `parentUuid` branches are
projected onto the provider's current conversation: the retained prefix and
replacement suffix remain visible, while the abandoned suffix is hidden.

Scrolling a live agent does not enter Preview. POSIX/WSL direct `railmux` uses
terminal/tmux scrolling; native Windows and `railmux ssh` use the shared
bounded per-pane history controller and normally preserve the live terminal's
captured styling.
When Railmux confirms that a running Codex session advanced after rewind or
steering, it leaves the live terminal untouched and advances only that pane's
managed history generation. The history for that branched generation uses the
canonical rollout so its abandoned suffix stays hidden.

Preview opens at the latest activity in `less`; large sessions are limited to
their latest 2,000 saved records. Press `/` to search, `n`/`N` to move between
matches, and `q` to exit. If preview began from a live pane, `q` restores that
exact session; otherwise it restores the prior Target pane. Double-click to
skip preview and open the session directly.

## Status indicators

Each running session shows a coloured • reflecting its current state:

- **Green** — idle (assistant last responded normally)
- **Yellow** — busy (assistant is processing)
- **Red** — blocked (waiting for tool approval)
- **Cyan** — finished in the background, unread

An independent magenta **!** marks an outcome that still needs attention, such
as an abort or provider error. It does not replace the activity dot: a live
session can be idle and still show `!`, while a stopped historical session keeps
its neutral `◦` marker alongside the badge. Session Info and Running Info show
the available details.

A grass-green title identifies a live tmux session independently of its status;
stopped sessions use a neutral hollow ◦. The same grass green is used for the
focused pane chrome and tmux status bar. The current cursor uses a deeper green
background, while the session displayed in the agent pane remains marked in
neutral slate after keyboard focus moves away.

## Managing sessions

### Starting and resuming

Start and resume from the Railmux sidebar: select a project, press `n` for a
new session, or press `Enter` to resume the selected one. **+ New project**
picks or creates its directory first. This is the recommended path because the
new agent immediately belongs to Railmux's running workspace and Target pane.

Railmux also indexes resumable Claude Code and Codex sessions started outside
Railmux, so existing conversations appear in the sidebar and resume the same
way. Non-resumable one-off runs such as `codex exec` are filtered out.

If the same Claude Code or Codex history root is shared across hosts, Railmux
uses a provider-session lease to prevent two machines from resuming the same
conversation concurrently. A remotely owned conversation remains in Sessions
as **running on HOST**, but is not presented as a locally attachable Running
entry. To continue the live conversation from another device, run
`railmux ssh HOST` using the original machine's SSH alias or full hostname,
then select the session in **Running**. To resume on a different host, first
exit that agent on the original machine. Detaching leaves the agent running.
The lease follows detached agents across Soft Quit and covers every known Codex
rewind-lineage ID at resume; later rewinds retain a stable locked lineage
anchor. Delete also checks the shared lease immediately before
starting and refuses remotely owned history. The shared filesystem must provide
cross-host POSIX advisory-lock semantics; mounts configured with local-only or
disabled locking cannot provide this guarantee.

### Restarts and quitting

Each opened agent runs in a detached tmux session, so switching sessions does
not interrupt it. To leave agents running when you quit Railmux, press `s` for
soft quit in the confirmation popup; restarting the same Railmux instance then
restores the usable workspace when those sessions are still available. A normal
quit ends all running sessions instead and therefore requires a second
confirmation. The first chooser has visible mouse buttons, but the final
destructive confirmation remains keyboard-only; `y` and Enter keep their
existing confirm meaning in both steps.

All terminals attached to one managed Railmux window view the same UI process.
Soft Quit therefore closes that shared UI for every attached view, although it
does not stop the detached agent sessions. It is not an exclusive-client
command; the quit prompt calls this out when multiple terminals are attached.
To keep the current terminal and detach every other attached client, run
`Ctrl-B :detach-client -a Enter` from the terminal you want to retain.

If Railmux stops while a provider is still creating a new session, the Running
pane may show it as unresolved. You can reopen or stop that agent, but Railmux
will not offer to delete provider history until it can identify the session
safely.

## Configuration

Use the standalone editor for normal changes; it does not require tmux to be
installed or working:

```bash
railmux config
# Or edit the configuration owned by an SSH destination:
railmux config --remote your-server
```

Use `--ssh-args='-J jump-host -p 2222'` for SSH options. Remote configuration
does not open or resize the destination's tmux workspace. If Railmux is absent
or too old remotely, any user-level installation still requires explicit
consent and never uses `sudo`.

In an interactive terminal the editor uses a temporary full-screen surface.
Category pages keep a compact parent navigator above their settings; setting
pages use a breadcrumb, and Back redraws a clean parent page instead of leaving
menu history behind. Save and validation results remain visible until the next
input.
Exiting, cancelling, or encountering an error restores the original shell
screen and leaves its scrollback unchanged. Redirected input/output and
`--help` remain plain text without terminal control sequences.

Choose **Behavior / Options**, **Program paths**, or **Environment**, then the
specific setting. Every category supports Back, Exit, and a confirmed category
reset; individual settings can also be reset to their default. The editor
validates executable paths and UTF-8 locales before saving. It updates the same
optional `~/.config/railmux/config.toml` used by in-app Options:

```toml
[tmux]
# Command name, or an executable path ending in /tmux (default: "tmux")
binary = "tmux"

[claude]
# Path to the claude binary (default: "claude")
binary = "claude"

[codex]
# Path to the codex binary (default: "codex")
binary = "codex"
home = "~/.codex"
# New Codex launches: "always", "ask", or "never" (default: "ask")
auto_run = "ask"

[devin]
# Command name or path to the Devin CLI (default: "devin")
binary = "devin"
# Start newly created Devin chats in bypass mode: "never" (default), "ask", or "always"
auto_run = "never"

[cursor]
# Cursor Agent CLI executable (default: auto-detect the standard installation)
binary = "agent"

[environment]
# "inherit", or an installed UTF-8 locale such as C.UTF-8 / en_US.UTF-8
locale = "inherit"

[ui]
# Save custom pane proportions: "always", "ask", or "never"
layout_retention = "ask"

[updates]
# PyPI update checks at normal Railmux startup: "always", "ask", or "never"
auto_update = "ask"

[projects]
# Show projects with no resumable sessions (default: false)
show_empty_projects = false

[live]
# How often to refresh the session list (ms)
poll_interval_ms = 1000

# Agent display mode (default: "swap").
# Set "nested" only when troubleshooting an unusual tmux environment.
agent_transport = "swap" # or "nested"

[providers]
# Optional providers to skip in the mode cycle
hidden = []

[interaction]
# Clicked paths in native Windows and railmux ssh: "ask", "internal", or "external"
path_open = "ask"
# Terminal bell when a background session finishes or blocks: "off" (default) or "on"
notification_sound = "off"
# Railmux-managed history cap (default: 10000; range: 2000-20000)
history_lines = 10000
# Claude Code history on managed displays: "ask", "local", or "native"
claude_history = "ask"
# Codex history on managed displays: "native" (default) or "local"
codex_history = "native"
# Devin history in railmux ssh: "local" (default) or "native"
devin_history = "local"
# Cursor history in railmux ssh: "local" (default) or "native"
cursor_history = "local"
```

Most users should leave `agent_transport` unchanged. Railmux automatically
uses the compatible fallback when the default mode is not safe for the current
tmux environment.

This is Railmux's only user settings file. Manual edits, `railmux config`, and
the in-app Options screen share the same authority and preserve comments,
formatting, order, and unknown keys. `interaction.history_lines` belongs to
the display client: the native Windows machine for local Railmux, or the
machine that starts `railmux ssh`. The per-agent history settings belong to
the machine running the agent. Change them in **Options** (`o`) or
`railmux config` → **Behavior / Options**. Managed displays adopt the changes
on their next history refresh.

- **Codex** defaults to `native`. Choose `local` for Railmux-managed scrolling.
  When tmux has scrollback, Railmux keeps the original terminal styling. When
  Codex uses the alternate screen without tmux scrollback, Railmux renders
  earlier turns from Codex session files and keeps live viewport colors.
  Long conversations can span several files. Local history follows new files
  and includes recent turns from earlier files within its read limit.
  If you return to the live pane and Codex still shows `↓ Back to bottom`,
  keep scrolling down or use Page Down to reach the newest output.
  While reading an answer in local history, the top row can show its prompt.
  Wrapped web links retain their full destination in the scrollback.
  When Codex opens a file, diff, or `/btw` chat on the right, scroll over the
  main conversation to read local history. Codex scrolls the right panel.
  The main history still includes turns from before you opened `/btw`.
  Drag inside either column to copy. A full-width side panel or an uncertain
  split stays native. Resizing or closing a split returns the pane to live
  output as the history layout refreshes. The same applies when you toggle
  the Railmux sidebar with F9 or «/». Scroll again after the panes redraw.
  While Codex’s own Command Center is open, Codex handles all columns.
- **Devin** defaults to `local` in `railmux ssh`, using Devin's styled tmux
  scrollback. Select `native` to send scroll input through tmux to Devin's
  terminal. Direct POSIX and WSL attaches use tmux and provider scrolling.

The released `ssh.history_lines`, `ssh.claude_history`, and `ssh.path_open`
spellings are still read during upgrade, while new writes use `[interaction]`.
The shared `interaction.path_open` preference controls recognized paths in
native Windows and `railmux ssh`. Current interactive preferences are also
exposed in Options.

Program and locale changes affect new Railmux-managed processes. They never
restart, replace, or kill an existing tmux server or running agent. If a newly
selected tmux client cannot communicate with an existing Railmux server, the
next launch stops with a bounded compatibility message; run `railmux config`
to select the matching executable. `railmux doctor` reports configured command
status and whether the effective locale is UTF-8 without printing custom paths.

For `railmux ssh`, display settings come from the local config, while tmux,
provider paths, locale, and in-workspace policies come from the remote host.
Run `railmux config --remote HOST`, or log in and run `railmux config`, to
change the remote settings.

When the default `auto_update = "ask"` finds a newer stable PyPI release,
Railmux offers **Always**, **This time**, **No**, or **Never** before opening
the TUI.
**Always** installs this and future releases automatically, **This time**
updates only now, **No** skips only this launch, and **Never** disables future
checks. Update checks time out quickly and never prevent offline startup;
failed installs continue with the installed version and print a manual
command. Editable source installations are reported but never overwritten.

The first interactive launch after an upgrade shows a short **What’s new**
summary for the two latest product versions. Press **Enter** or **Esc** to
continue. For `railmux ssh`, the local launcher shows the summary before
connecting.

On Windows, upgrade the package from PowerShell with
`py -m pip install --upgrade railmux` (or the Python executable used for the
original installation). The next `railmux` launch prepares the matching app
layer automatically.

## Diagnostics

```bash
railmux doctor
```

Use `railmux doctor --json` for the same privacy-safe snapshot in a versioned,
machine-readable form suitable for issue tooling.

Before connecting, `railmux doctor --remote your-server` checks SSH
reachability, package compatibility, configuration, and remote `tmux` without
attaching to or changing the workspace. Repeat
`--ssh-args='-J jump-host -p 2222'` when the connection needs SSH options. The
hostname is omitted from both text and JSON output.

The doctor command works even when `tmux` is missing. Its output is designed
for issue reports and omits hostnames, usernames, session IDs, transcripts,
credentials, environment values, socket paths, and raw custom paths.

## FAQ

### 1. How do I copy text from the agent pane?

Under tmux the sidebar and agent share the screen, and over SSH your clipboard
lives on the *local* machine. Ordinary Railmux copying depends on terminal
clipboard support; native Windows and `railmux ssh` additionally provide
direct, pane-bounded drag-to-local-copy.

**With native Windows or `railmux ssh`**: drag directly inside one agent pane. Railmux briefly
highlights the visible selection and copies it to the local clipboard on
release, using a native clipboard command where available and bounded OSC 52
as fallback. The
initial implementation intentionally stops at the pane border and current
visible viewport; it does not autoscroll or merge application soft-wrapped
physical lines. A click without drag is replayed normally, including pane focus
and double-click actions.

**Direct macOS, Linux or WSL** — drag-to-copy can work over ordinary SSH
when the local terminal permits OSC 52 clipboard writes. In iTerm2, check
*Settings → General → Selection → Applications in terminal may access clipboard*.

**Native selection fallback** — use your local terminal's selection override
and its **Copy** command. Press `F9` to hide the sidebar if it gets in the way.
Bare `Ctrl+C` can interrupt the running agent.

| Terminal on your screen | Try this |
|---|---|
| [Terminal.app](https://support.apple.com/guide/terminal/turn-on-mouse-reporting-trmlc69728a5/mac) | Turn off **View → Allow Mouse Reporting**, select text and use `Cmd+C`. Turn it back on for clicks. |
| [iTerm2](https://iterm2.com/3.0/documentation-general-usage.html) | Hold Option while dragging, then use `Cmd+C`. |
| Linux desktop terminal | Many use Shift-drag, then `Ctrl+Shift+C`. Check your terminal's bindings. |
| [Windows Terminal](https://learn.microsoft.com/windows/terminal/customize-settings/interaction) including WSL | Try Shift-drag, then the terminal's Copy action. |
| [VS Code](https://code.visualstudio.com/docs/terminal/basics) or Cursor integrated terminal | VS Code uses Alt-drag on Windows and Linux. On macOS, enable `terminal.integrated.macOptionClickForcesSelection` and Option-drag. Check editor-specific settings in Cursor. |

> `Ctrl-B z` also toggles fullscreen (built into tmux) but zooms whichever
> pane has focus — it may fullscreen the sidebar instead of the agent.

### 2. How do I paste an image into Codex or Claude Code?

With native Windows or `railmux ssh`, copy an image, focus the agent input,
then press **Ctrl+V**. If the terminal reserves Ctrl+V for text paste, use
**Alt+V**. Railmux transfers a bounded PNG to private storage visible to that
agent and pastes it into the current input without pressing Enter. Codex shows
its normal image attachment; Claude Code receives the image path it supports.

The shortcut is intercepted only when the local clipboard actually contains
an image and the current agent pane is still verified. Otherwise the original
key reaches Codex or Claude unchanged. macOS/Linux clipboard capture uses the
available native image reader (`osascript`/`pngpaste`, `wl-paste`, or `xclip`);
ordinary local macOS/Linux Railmux keeps the provider's native paste behavior.

### 3. Mouse buttons or F8/F9 don't work — what's wrong?

These are usually terminal‑side settings, not tmux or railmux.

**Mouse**: enable your terminal's “Report mouse events” or “Mouse reporting”
setting. Railmux already enables tmux mouse support for its own sessions, but it
cannot receive an event that the terminal keeps for its own UI.

Right-click may have a separate forwarding switch. In iTerm2, open *Settings →
Pointer → General*, then enable **“Right click reported to apps, does not open
menu.”** Without it, iTerm2 opens its own menu instead of sending the click to
Railmux.

![iTerm2 Pointer settings with “Right click reported to apps, does not open menu” enabled](https://raw.githubusercontent.com/Rightglow/Railmux/main/docs/assets/iterm2-right-click.png)

VS Code and Cursor users can change **Terminal › Integrated: Right Click
Behavior** when the editor's own menu prevents right-click from reaching
Railmux. **copyPaste** is the recommended starting point: Railmux handles
right-click while its mouse-aware sidebar is active, and the editor retains its
convenient copy/paste behavior elsewhere in the terminal. Cursor exposes the
same VS Code setting. Configure it in User Settings JSON:

```json
{
  "terminal.integrated.rightClickBehavior": "copyPaste"
}
```

Use `nothing` instead if your editor version still intercepts right-click or you
prefer all right-click events to pass directly to terminal applications.

**CJK input methods in VS Code/Cursor**: if Chinese, Japanese, or Korean input
occasionally stops while ASCII still works, click outside the integrated
terminal and then back into the agent pane. This resets a stuck xterm.js
composition focus without reconnecting Railmux. If `Ctrl-Space` switches input
sources, it can conflict with terminal suggestions; use the OS input-source
menu/Globe key to confirm, rebind the terminal suggestion action, or disable it
with `"terminal.integrated.suggest.enabled": false`.

**F8 (layout) and F9 (toggle sidebar)**: the operating system or terminal may
consume function keys before tmux sees them. On macOS, either hold `Fn` when
pressing the key or enable *System Settings → Keyboard → “Use F1, F2, etc. keys
as standard function keys”*; also remove any Mission Control shortcut using the
same key. On Windows laptops, `Fn+Esc` commonly toggles Fn Lock. If the terminal
has its own shortcut or key-mapping editor, remove the conflicting mapping or
configure it to send the corresponding F8/F9 function-key sequence to the
terminal session.

### 4. Using railmux over SSH

#### Choose a connection mode

Railmux supports two SSH workflows:

- Run ordinary `ssh your-server`, then `railmux`. This uses the terminal's
  normal tmux rendering path and works without a local Railmux installation.
- Install Railmux locally and run `railmux ssh your-server`. Its latest-state
  display coalesces superseded redraws and keeps bounded history locally. This
  is usually smoother for Codex rewinds, Claude redraws, and slower links.

The local SSH client supports macOS, Linux, WSL, and native Windows and requires
an OpenSSH-compatible `ssh` executable on `PATH`. Railmux checks for it before
entering the full-screen display. A POSIX remote needs Python 3.9+, tmux, and
the `pyte` display dependency. Automatic POSIX setup installs the matching
`railmux[ssh]` extra, or you can install that extra manually. A Windows remote
uses the preinstalled managed runtime described above and is never provisioned
through SSH.

#### Quick start with `railmux ssh`

```bash
railmux ssh your-server
# Multiple OpenSSH arguments belong in one quoted group:
railmux ssh your-server --ssh-args='-J jump-host -p 2222'
```

If Railmux is missing remotely, the client can install the matching version
into the remote user environment. It never uses `sudo`; when user-site installs
are blocked, it can offer an isolated private environment. Compatible package
versions can connect without an update: press `Enter` when the prompt offers
that choice. Required setup is always separate. The normal compatibility check waits at most
60 seconds; after explicit install consent, package download plus handshake may
use up to 300 seconds and reports timeout separately from an installer exit.

To compare versions after connecting, press `o` in the sidebar, then `↑` and
`Enter` on the SSH row. Options suggests where to update or when to reload
the interface, then shows the running workspace version and each
reporting connection's client, remote helper and protocol. Older clients may
show `unknown`; older helpers may not appear at all. If the helper was updated
but the workspace is still running an older version, soft quit (`q`, then `s`)
and reconnect. This closes all shared views but keeps the agents running.

The default remote workspace starts automatically when absent. During an
established display, `Ctrl-C` is input for the remote agent. Use `Ctrl-B d` to
detach normally or `Ctrl-]` for an emergency local disconnect.

#### Reconnect and startup

Automatic reconnect is on by default for an established display. For up to 60
seconds Railmux leaves the last frame visible and reports each attempt in the
bottom-right status area. `Ctrl-]` or `Ctrl-C` cancels locally; `--no-reconnect`
disables retries for one invocation. Explicit detach, quit, soft quit, or local
disconnect is never retried, and reconnect never recreates or kills the remote
workspace.

Startup shows **Restoring your workspace** plus the current connection stage.
The first validated frame replaces it; a 30-second first-frame timeout exits
only the local display and leaves remote agents running. Password or MFA input
is supported during the initial connection, but automatic reconnect is
non-interactive and asks you to rerun the command when authentication changes.

#### Managed history, Claude behavior, and copying

Native Windows and `railmux ssh` use the same responsive local history cache
inside agent panes. Each pane keeps its own position; live provider output
continues to drain behind a frozen viewport, and scrolling to the bottom,
pressing `Esc`, or typing returns that pane to current output. The default cap
is 10000 lines and the supported range is 2000-20000. POSIX/macOS SSH clients
move one row per decoded terminal wheel event; managed Windows clients use a
three-row step. Precision touchpads retain every event while adjacent paints
are coalesced. POSIX/WSL local Railmux keeps its existing tmux/provider-native
wheel behavior.

For a one-connection SSH override:

```bash
railmux ssh --history-lines 10000 your-server
```

Set `interaction.history_lines` persistently with `railmux config`. Reaching the
available top shows a one-time `History top` message. Higher caps use more local
memory and do not change remote tmux's own history limit.

Claude Code can use either Railmux's smooth read-only transcript or Claude's
native clickable history. The first upward scroll asks which behavior to use,
with **Always** and **this time** choices; change it later under **More →
Options → Claude history**.

Dragging inside a visible agent pane selects and copies locally without tmux
copy-mode. Selection stays within that pane and viewport. `Ctrl-B [` remains
available for explicit tmux copy-mode; `--no-mouse` gives terminal-native
selection priority instead.

#### Click URLs and paths

Native Windows and `railmux ssh` recognize hoverable URLs and paths in either
agent pane. A clean click on a URL opens the client browser through the local
HTTP(S) protocol association; it is never passed to a shell or filesystem
opener. Paths are checked
read-only and can open in a managed Vim pane inside Railmux or outside Railmux,
with **Always** and **this time** choices. On native Windows, outside opening
uses Windows Explorer; with `railmux ssh`, it uses a separate local terminal.
The first click in an unfocused agent pane only focuses it.

Each agent slot has at most one reusable managed shell and one Vim viewer. Use
`t` for the shell, `T` for Vim, and Vim's `gt` / `gT` for multiple file tabs.
Clicking another directory never changes a live managed shell: return to it
with `t` and exit it, or choose outside opening, before opening that directory
inside Railmux. A newly created shell is shown only after Railmux verifies its
actual working directory.
Managed tool panes require tmux 3.0+; core Railmux remains compatible with tmux
2.7. Paths with spaces must be quoted. Relative paths from old output resolve
against the pane's current directory, and remote localhost URLs still require
your own SSH port forwarding.

#### Mobile and small terminals

On mobile terminals such as Termux, opening the soft keyboard may temporarily
report fewer than 12 rows. At startup, `railmux ssh` waits for the keyboard to
close. While attached, a bottom-anchored local projection keeps the status bar,
prompt cursor, and nearby input visible without shrinking the remote layout.
Close the keyboard before rotating the device. Terminals narrower than 40
columns are rejected; hide the keyboard or reduce the font size.

#### Ordinary SSH tuning and diagnostics

For ordinary SSH, these optional settings reduce Escape latency and increase
remote tmux scrollback:

```tmux
# ~/.tmux.conf on the server
set -sg escape-time 0
set -g history-limit 10000
```

OpenSSH compression can help some links:

```sshconfig
# ~/.ssh/config on the client
Host your-server
    Compression yes
```

If mouse redraws remain slow, `↑↓`, `Tab`, and `Enter` cover the full UI without
mouse traffic. Cursor's integrated terminal is also worth trying for ordinary
SSH because it handles queued full-screen redraws well. Run `railmux doctor
--remote your-server` for a read-only compatibility check. Railmux's display
watchdog and remote heartbeat detach only the exact failed display client; they
do not kill tmux, the shared workspace, or its agents. See
[the architecture document](https://github.com/Rightglow/Railmux/blob/main/docs/ARCHITECTURE.md) for protocol, lease,
history-cache, and failure-containment details.

### 5. Will automated review sessions pollute my session list?

**Codex**: sessions created by `codex exec` (headless automation, pre‑commit
hooks, CI) are filtered automatically — railmux only shows interactive
sessions (`codex-tui`, `codex_cli_rs`).

**Claude Code**: for one-shot automated reviews, disable session persistence so
the consultation never appears in `/resume`:

```bash
# Print mode only; the review is not saved as a resumable session
claude -p --no-session-persistence "review this diff"
```

(`--no-session-persistence` is a Claude Code print-mode option.)

### 6. pip reports "externally-managed-environment"

Create a virtual environment, then install Railmux with that environment's
`pip`. This works on macOS, Linux, and WSL without modifying the system Python:

```bash
python3 -m venv ~/.venvs/railmux
source ~/.venvs/railmux/bin/activate
pip install railmux
```

`pipx install railmux` is an optional convenience for a globally available CLI;
it is not required on macOS or any other platform.

### 7. Can I open Railmux in multiple terminal windows?

Yes, as multiple views of one shared workspace. Normal launches and current
`railmux ssh` helpers may attach to the same managed `railmux` tmux session.
Railmux pins that shared window to tmux's `smallest` sizing policy, so a smaller
terminal does not see clipped content and focus changes no longer make geometry
jump between client sizes.

These are not independent workspaces: every client still shares focus, Target
pane, layout, pane proportions, and the one tmux window geometry chosen for the
smallest attached viewport. A new client may therefore open with its cursor in
the sidebar or a preview selected by another client; use `Ctrl-B` plus an arrow,
`Ctrl-B Tab`, or a mouse click to focus the intended agent pane. Simultaneous
input can interfere. Use `Ctrl-B d`
to detach exactly the terminal issuing the key; the clickable Detach action
asks for that shortcut when several clients are attached because a sidebar
process cannot identify which tmux client clicked it.

To make the current terminal the only attached view, use
`Ctrl-B :detach-client -a Enter`. This detaches the other clients without
stopping Railmux or its agents. Soft Quit is different: it closes the one shared
Railmux UI, so every attached view loses that UI while the detached agents stay
alive for the next launch.

For independent full-screen geometry and pane proportions, use one interactive
Railmux window at a time for now. That behavior requires separate display
workspaces rather than another option on one tmux window.
Detached agent sessions keep running in the background, so closing or detaching
the visible client does not stop them. Advanced users can launch separate
instances inside separate tmux sessions or servers, but that is not yet a
polished multi-window workflow and the instances still share provider history
and Railmux configuration on disk.

## Acknowledgements

The tmux sidebar idea and initial architecture came from [regmi-saugat/ccmgr](https://github.com/regmi-saugat/ccmgr). railmux extends it with Codex support, session history preview, starring, in-app renaming, mouse interaction, and a status bar integrated into the tmux status line.

## Contributing

Contributions are welcome; see [CONTRIBUTING.md](https://github.com/Rightglow/Railmux/blob/main/CONTRIBUTING.md).
Security issues should follow the private-reporting guidance in
[SECURITY.md](https://github.com/Rightglow/Railmux/blob/main/SECURITY.md).
