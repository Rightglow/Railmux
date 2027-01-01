# Railmux architecture invariants

This document records constraints that should survive implementation changes.
It is intentionally separate from the user-facing README. Start with the
symptom map in [`CODE_MAP.md`](CODE_MAP.md), then read only the sections whose
authority the change affects.

## Contents

- [Dedicated tmux server and platform runtime](#railmux-owns-a-dedicated-tmux-server)
- [Provider modes](#modes-are-registered-providers-not-a-boolean)
- [Sidebar and configuration projections](#sidebar-rows-are-disposable-views)
- [Restart and recovery state](#restart-state-has-two-authorities)
- [Provider session indexes](#session-indexes-publish-immutable-generations)
- [Agent workspace](#the-agent-workspace-is-independent-of-the-sidebar-mode)
- [Display transports](#agent-display-transports-preserve-one-ownership-model)
- [Focus and Target interaction](#dual-agent-interaction-target)
- [Global tmux bindings](#global-bindings-preserve-user-tmux-configuration)
- [Size and attach](#size-and-attach-invariants)
- [Focus colours](#focus-colour-semantics)
- [Liveness and attention](#liveness-activity-and-attention-are-separate-axes)

## Railmux owns a dedicated tmux server

### Dedicated socket and internal command scope

Every production launcher and remote display helper addresses the non-default
`railmux` tmux socket explicitly. Starting Railmux from a foreign tmux client
nests into that dedicated server after removing the inherited `TMUX` and
`TMUX_PANE` values only from the replacement process. The internal
`--inside-tmux` entry point fails closed unless its current Unix socket is the
same socket resolved through the dedicated `-L` label; a matching basename is
not proof of identity.

Once that boundary is validated, internal bare `tmux` commands deliberately
inherit `TMUX` and therefore remain scoped to the dedicated server. Commands
that run outside tmux, including every `railmux remote-server` query and its PTY
attach, must use the explicit socket argv helper. Startup swap recovery is
temporarily scoped to the already-proven dedicated socket before
`new-session -A`; it must never inspect or mutate the caller's/default server.
Tests use a randomized non-default socket and may kill only that exact private
server. Socket migration never edits provider rollouts or session files.

### Legacy default-server compatibility

Upgrade compatibility is deliberately asymmetric. New sessions are created
only on the dedicated server, while pre-isolation sessions on tmux's `default`
server are inventoried read-only and rendered in the same Running sidebar.
Their internal identity includes the legacy server socket/PID and immutable
tmux session ID, so equal provider IDs and equal human-readable tmux names can
coexist without routing actions to each other. Cross-server display always uses
a nested `attach-session -f ignore-size`; it must first return any swap-owned
dedicated pane home. Automatic teardown never kills a legacy session. An
explicit user Kill may do so only after revalidating both pinned identities.
The nested wrapper carries a bounded source marker containing no socket path.
SSH history capture re-resolves its declared server scope, PID, immutable
session ID, and sole live pane before reading scrollback from the real source;
the wrapper's geometry remains the only pointer authority. This read-only path
must never resize, swap, send keys to, or otherwise mutate the legacy session.
This is a deprecated upgrade bridge, not a second supported storage model.
Remove `legacy_sessions.py`, the `_Running` legacy fields, and their routing
branches together after a documented compatibility window and after supported
installations no longer report default-server candidates through `doctor`.

### Health supervision and lifecycle classification

The ordinary launcher retains a thin parent outside the attached tmux client,
and the SSH display server is already outside its private attach client. Each
performs one low-frequency, identity-pinned health probe and requires three
consecutive failures before declaring the dedicated server unresponsive. A
terminal failure stops only the owned client, restores saved terminal modes,
and records a bounded incident in the private runtime directory. It must never
kill/restart tmux, apport, or provider processes automatically. `railmux doctor`
reports current dedicated-server reachability and the privacy-safe last incident
without exposing socket paths or tmux/session identities. Intentional hard quit
is distinguished from an abrupt server disappearance by a private, exact
server-PID/session-ID sentinel that is consumed once and expires after 30
seconds. A committed soft quit publishes a separate exact 30-second intent
before pane teardown. It is non-consuming because every helper attached to the
same managed session must independently return the soft-quit result. Helpers
consult it before any post-exit tmux query, so destroying the managed session
cannot be misreported or queried concurrently by its closing SSH views. These
sentinels classify lifecycle only; they never authorize session mutation or
recovery.

### Managed Windows direct attach and relay

On the managed Windows runtime, an OpenSSH login and an interactive desktop
terminal can belong to different Windows Terminal Services sessions. The
MSYS2 AF_UNIX control socket may remain queryable across that boundary even
when tmux cannot transfer the later client's terminal handle. The launcher
therefore tries the ordinary label-selected tmux client first. Soft Quit can
leave detached provider sessions on that server after the outer `railmux`
session exits. When managed Windows proves an existing server but no outer UI,
the launcher creates only that missing session detached through the
revalidated server. When stdin and stdout are real TTYs, the launcher reads
their exact bounded dimensions and supplies them to that one `new-session`
operation, before the child can paint its first frame. It never manufactures a
fallback dimension or pre-resizes an existing session, which might belong to
another attached view. It passes only the bounded managed-runtime kind,
runtime ID, and app-layer ID into that pane with tmux `-e`; no provider
credential or general caller environment is persisted, and the child still
has to verify the matching same-owner on-disk markers. It then retains the
ordinary direct-first order. It may make
one transparent bridge attempt only when that client rejects the attach within
five seconds, stdin/stdout are real terminals, and a new identity-pinned query
proves that the same server PID and immutable Railmux session still exist.
While the managed-Windows direct client is alive, the existing outer watchdog
also compares the exact entry TTY dimensions. A changed width or height sends
`SIGWINCH` only to that launcher-owned tmux client so MSYS2 re-reads native
console geometry; it never resizes a tmux window directly or overrides the
shared-window `smallest` policy. POSIX clients do not enter this path.

The bridge creates a random, same-owner endpoint in Railmux's private runtime
directory, then asks the pinned tmux server through `run-shell -b` to start an
absolute, versioned helper in the server's Windows session. The helper
revalidates the managed base/application markers, exact socket path, absolute
tmux executable, server PID, socket label, and immutable session ID before
attaching. It owns a new PTY and one additional tmux client; the entry process
forwards only opaque terminal bytes, resize dimensions, heartbeats, and an exit
status. The server-side helper does not render through pyte,
persist an origin choice, create a parallel workspace, detach another client,
or mutate provider/session files. The endpoint name is independent from the
random secret; a nonce challenge proves possession without sending that secret
over the relay. The token remains visible only to processes running as the same
Windows account through the fixed helper command, so that account is the trust
boundary even where MSYS2 cannot provide peer credentials. Either side may
stop only the bridge-owned attach client, and the endpoint creator removes
only the unchanged endpoint it created. A later launcher may also sweep a
bounded set of old, same-owner relay endpoints only after they fail a connect
probe and their age and inode identity remain unchanged. A bridge failure
leaves the existing tmux workspace running and records only a bounded
diagnostic category. POSIX launches never enter this fallback.

### Windows terminal capabilities and stale-socket recovery

The initial managed Windows launch and SSH startup on a Windows host use a
five-second allowance for tmux to recognize a stale socket. Only an ordinary
default launch may apply the existing empty-server exit proof. SSH preflight,
replacement and existing-only requests never clean up sockets. Doctor skips
the UI lookup when its dedicated server probe failed.

When the Windows Terminal proxy starts before the workspace exists, its
background probe matches the server PID, direct PTY client PID and exact
session name in one client listing. The event loop binds the resulting
immutable session ID once and starts the same history worker used on reattach.
No pane-aware action is routed before that binding.

Supported Windows Terminal 1.24.10621+ builds expose an opaque `WT_SESSION`
marker but keep the generic `xterm-256color` terminal name, so tmux cannot
infer synchronized-output support from `TERM`. Managed clients add tmux's
per-client `sync` feature when that marker is present. The ordinary same-session
client runs behind a private PTY and still addresses the selected tmux server
directly. The entry process consumes that PTY stream into the same extended
pyte terminal model and SGR-preserving row serializer used by `railmux ssh`.
It publishes an initial keyframe and then only rows whose final rendered cells
changed, followed by one authoritative cursor and terminal-mode state inside a
DEC synchronized-output transaction. A provider Working tick can therefore
keep its animation and elapsed timer live without repeatedly clearing an
unchanged input row underneath Windows Terminal's inline IME pre-edit.
The local PTY reader drains each available output burst into that model before
painting. A large attach/restore replay therefore replaces unsent intermediate
states with the latest available screen instead of serializing every 64 KiB
chunk onto the physical terminal. Each drain has independent time and byte
bounds so terminal input is considered first on the next pump. Default trailing
blank cells are omitted from a row that the physical painter has already
cleared; styled blanks remain visible and authoritative.
The Windows and SSH live screen models retain one serialized sample per row.
Reuse requires equality of both the sparse immutable cells and the default
cell, including style and hyperlink state. Resize or reset discards the old
geometry. Delivery still compares against the last committed frame.

Initial attach and resize begin a bounded catch-up transaction. A later
screen-sized output burst enters the same state, so the short empty reads
between complete provider frames do not turn a resume replay into visible
viewport-by-viewport progress. The newest semantic state publishes after a
short quiet interval; a separate, longer staleness ceiling still publishes
periodic latest-state frames when a producer never settles. Any terminal input
leaves catch-up immediately and a later large burst must earn it again, so
ordinary Working ticks and interactive feedback retain their normal cadence.
After a held switch confirms the destination, a drained PTY with an idle
writer and no open synchronized frame can publish without another quiet wait.
Clipboard ownership follows the same latest-state rule while physical output
is busy.
Physical Windows Terminal writes run through one ordered, single-flight worker.
While it owns a complete synchronized frame, the main loop continues input,
resize, PTY consumption, and tmux health work but does not advance the semantic
diff base or enqueue another physical frame. Once the write completes, the next
patch is computed from that guaranteed frame directly to the newest modeled
screen. Terminal backpressure therefore cannot create a stale-frame queue or a
false local-client watchdog timeout.
Shutdown uses the same writer order. After one bounded wait it discards stale
unsent frames but retains the authoritative terminal-mode reset behind the
single in-flight write; the launcher does not race a direct reset ahead of it.

Backpressure verification is part of this renderer contract. PTY,
display-transport, and terminal-renderer changes must cover a producer burst
larger than one production read, a slow or blocked downstream writer, and input
arriving while output remains busy; tiny finite in-memory frames are not
sufficient evidence. Tests must assert bounded queue or state growth,
latest-screen rather than intermediate-frame replay, continued input and
health-loop progress, and the ordinary low-volume path. A Windows or SSH
renderer change must also demonstrate that native POSIX local attach remains
outside the changed path unless the product contract explicitly expands that
boundary.

The producer defers sampling while an application DEC synchronized-output
frame is open. A transient `EL 2` observed before the provider restores its
prompt is therefore not physical output. An unclosed frame has a bounded 250 ms hold;
after that ceiling the client continues publishing semantic latest-state
updates rather than freezing interactive input, and it never falls back to raw
VT passthrough. This is terminal-state normalization, not a
provider-specific prompt heuristic: it has no knowledge of Codex, Claude,
panes, transcripts, or IME bytes. Input remains byte-exact and immediate in the
opposite direction, including bracketed paste, focus, SGR mouse events, and
ordinary tmux copy mode. Resize still changes only the launcher-owned tmux PTY,
and bounded OSC 52 requests retain the existing native-clipboard/OSC fallback.
Native Windows may deliver Ctrl-C as `SIGINT` instead of a TTY byte; while
either private-PTY client is active, the entry process converts that signal
into byte `0x03` for the focused tmux pane and restores the prior handler on
exit. The controller pane retains its ordinary Ctrl-C quit action when it owns
focus.

Because this semantic client, rather than raw tmux output, owns the physical
terminal, it keeps bracketed paste plus SGR mouse motion enabled for the whole
interactive lifetime and restores both on exit. tmux remains the input router:
it filters/re-encodes those reports for the focused pane, while continuous
motion is required for Railmux's established hover targets and context menus.

The Windows Terminal route deliberately has no raw-output fallback: silently
switching presentation models would restore the same IME corruption after a
setup or transport fault. Such a fault stops only the attach client, restores
the outer terminal, reports an actionable error, and leaves the workspace and
providers running. The cross-Terminal-Services bridge continues to carry only
opaque PTY bytes between its two trusted endpoints, but its Windows Terminal
entry applies the same semantic producer and renderer before painting.

The managed Windows Urwid screen also brackets each changed sidebar paint in
application-side DEC synchronized output. tmux can therefore collect the many
cursor-addressed row writes into one inactive-pane redraw before the client
capability commits that completed frame to Windows Terminal. Provider output,
session/lease polling, and the POSIX screen remain unchanged. No server-global
terminal option is changed; conhost and unvalidated third-party Windows hosts
remain best effort, while POSIX and terminals without the marker retain their
existing client behavior.

Codex independently brackets its own TUI paints in application-side
synchronized output, but tmux learned to consume application frames only in
3.7. The Railmux-owned Windows runtime generation therefore installs tmux
noninteractively from an exact hash-pinned MSYS2 package and detached signature,
then rejects its staged package inventory unless tmux parses as 3.7 or newer.
Rolling mirrors supply dependencies but cannot select an older tmux. Users
never maintain that private tmux manually. This managed
Windows floor does not change Railmux's shared macOS/Linux/WSL tmux 2.7 core
floor. The recorded package and effective tmux classification remain exposed
by `railmux runtime status` and `railmux doctor`.

The semantic producer does not change Codex argv or config; new, resumed, and
private Help processes retain normal provider animation and timer behavior on
every platform. The producer and `railmux ssh` share VT compatibility fixes,
CJK cell-width handling, indexed-colour preservation, and final-row diff
semantics so the two display paths cannot drift into separate renderers.

The verified base is immutable after publication. Railmux never runs an
in-place `pacman -Syu`, replaces a live tmux binary, or kills a server to meet
a changed base contract. Such a contract uses a new side-by-side runtime
generation and publishes only after complete staging validation.

Native `runtime uninstall` is the only authority that removes the managed base.
It refuses user-owned overrides, proves the private generation idle, repeats
that proof under the install lock, then atomically isolates the whole base and
private package cache before recursive cleanup. An open executable/DLL handle,
an ambiguous process inventory, or changed marker fails closed. Provider data
and ordinary Railmux workspace state are outside its candidates.

The managed launcher suppresses tmux's raw direct-attach error only on this
Windows path. A completed fallback emits one terminal-capability-aware Railmux
info line; a bridge that cannot start or later fails emits an actionable
Railmux error and leaves the existing workspace running. POSIX stderr remains
unchanged.

MSYS2 tmux may leave its AF_UNIX pathname after the last session exits, causing
the next client to wait on an endpoint without a listener. The Windows wrapper
may arm one separate cleanup proof only after a server-wide snapshot shows the
managed `railmux` session and its exact outer pane are the server's sole session
and pane. Recovery requires the same safe label, same-user socket directory,
exact socket and parent inode/time identity, a short exit-settle interval, and
two failed connection probes; a live or replaced endpoint, malformed proof,
extra pane/session, or incomplete enumeration fails closed. Cleanup removes
only that abandoned socket pathname and its private proof. It never kills a
process, opens provider history, or authorizes provider/session mutation.
Routine proof-authorized cleanup after a normal last-session exit is silent;
only a pre-launch recovery that affects the next startup is reported to the
user.
If an abrupt exit or older build left no such proof, the managed-Windows
startup discovery alone allows a five-second bound for tmux to classify the
endpoint as having no live server; the normal `new-session -A` path can then
replace it. This fallback neither unlinks the socket itself nor changes the
shorter explicit bounds used to monitor a server already believed to be live.

### Managed Windows app identity and UI transition

Managed Windows app layers have a second identity boundary above the tmux
server. A separate immutable content marker hashes the complete sorted pacman
package inventory and records the required tmux/Python package versions. Every
app marker binds to that exact content identity. Startup trusts an
app only when the runtime ID, versioned directory, app marker, executable, and
base content identity all agree; `runtime status --verify` may compare the live
package database read-only and report drift without rewriting the marker.
An ordinary managed-Windows version upgrade may seed its unpublished venv from
the newest marked app that still probes as its exact version, then copy the
currently executing native Railmux package into that new layer. The copy is
limited to the known pure-Python dependency roots, rejects links and reparse
points, and has file-count and byte bounds. The new environment must pass
`pip check`, import every runtime dependency, report the requested Railmux
version, and later pass the ordinary app probe before its marker is published.
Any absence, mismatch, or copy/validation failure removes that unpublished
venv and recreates it through the existing private pip-cache path; it never
changes the prior layer or grants authority to reinstall the shared base.

A base-generation change is not an app transition. Each MSYS2 tree owns a
different physical `/tmp`, so an identical tmux label does not make an older
server visible to the current generation. Native startup therefore fences on
processes whose executable belongs to a marker-proven older generation and on
descendants whose parent chain is still linkable in the same native snapshot.
An unqueryable process already linked beneath such a seed remains attributed;
a failed complete inventory is ambiguous and fails closed. An unrelated
system-wide tmux whose executable path is unavailable is not enough to accuse
one Railmux generation.
This blocks the observed split-generation writer path before even probing the
current MSYS runtime. A fully orphaned native provider whose old parent already
exited cannot be attributed to a generation from process paths alone; provider
writer locking and the ordinary post-launch pane/lease validation remain the
final safety authorities in that case. Busy or ambiguous state rejects startup
with an exit-or-restart migration instruction; it does not delete a
writer/lease lock or attempt cross-generation tmux adoption.
Read-only status and doctor remain available; config repair remains available
when the current managed runtime is installed. Old-server
reachability uses an exact native tmux client with a Windows-enforced timeout,
not an MSYS timeout wrapper that can leave a blocked client tree.

An existing outer UI is never assumed to have changed merely because native
pip installed a newer app layer. Controllers publish their exact app
identity only after reaching the usable MainLoop boundary. A detached older
controller receives a pane-local nonce request and private F19 wakeup, saves
portable state, returns displayed provider panes to their owning sessions,
releases UI-only tmux state, then `exec`s the validated absolute new app.
An unidentified controller is never respawned or killed for migration and
requires an explicit Soft Quit. Attached clients, ambiguous identity, races,
or failed validation likewise leave the old UI running. No transition kills the
tmux server, a provider session, or a provider process, and the transition lock
is scoped to the exact server label and immutable outer-session ID.

### Tmux mutation and Preview performance boundaries

Independent tmux mutations that form one startup or status-bar transaction are
sent through one tmux client, and an identical complete bar frame is not
rewritten. This is a performance invariant on runtimes where spawning each tmux
client is expensive, but it does not weaken option restoration or the
crash-safe binding leases. A compact terminal with only Railmux's sidebar has
no agent page to select or zoom, so its logical compact presentation must not
perform agent-page geometry probes.
After a verified stable pane switch, the read-only transcript locator and the
already-owned prefix-Tab Target projection may likewise share one tmux command
queue. A failure retries their independent released helpers and never changes
the successful display transaction into authority over provider history. The
border-style cache is keyed by logical Target slot rather than the physical
pane swapped through that slot, because an unchanged focus/layout has identical
styles and must not spawn a redundant client.

Explicit transcript Preview has one similarly bounded hot path. Once a slot is
already in history mode with no displayed provider or pending swap identity, a
new stopped-session Preview may respawn that same Railmux-owned pane directly.
It does not repeat the return-home transaction, already-cleared transcript
marker, unchanged border projection, or shared binding projection. The first
transition from any live provider retains every identity-pinned return-home
check, and a failed replacement never creates another pane or commits a new
active target. The transcript renderer itself reads the final 2,000 UTF-8 JSONL
records backwards; an external `tail` process is not part of the click path.

### Diagnostics privacy authority

Doctor collection has one versioned structured snapshot authority. Human text
and `doctor --json` are renderers of that same snapshot, not independent probe
paths. Stable JSON fields contain only bounded status/category values, numeric
versions and counts, booleans, coarse incident age, home-relative paths, or the
literal `<custom>`. Neither renderer may expose hostnames, usernames, session
or pane IDs, transcripts, environment values, configured commands, socket
paths, credentials, or raw custom paths.
On the managed Windows wrapper the same snapshot adds only bounded runtime ID,
installed/running app versions, content-identity digest, and transition status.
It still omits the runtime path, server/socket identity, process IDs, session
IDs, provider data, and environment values.
The same snapshot includes one optional, local `railmux ssh` record from the
private runtime directory. A stable lock file protects atomic replacement;
the newest attach owns an opaque internal token, so an older client's final
write cannot overwrite it. Doctor exposes only package/protocol versions,
coarse age, bounded counters, and a fixed outcome. It never records the SSH
destination, arguments, session/pane identity, content, paths, or raw errors.
Timing values include attach-to-first-paint, first handled local-history
gesture to overlay write, and reconnect initiation to the first new frame
written to the terminal. They are display-client observations.
An `in_progress` record is not treated as a lifecycle authority: it may denote
a live connection or one that ended before recording its outcome.

### SSH terminal model

The SSH display's headless terminal must implement every screen-content
operation that its private tmux client advertises through `TERM`; sending a
new keyframe cannot repair divergence already present in that server-side
model. The current `xterm-256color` compatibility layer extends pyte 0.8.2 with
parameterized scroll-up, scroll-down, and repeat-character (`CSI S/T/b`) and
uses the same model for live frames and styled history. Tests against a real
isolated tmux PTY must compare the reconstructed pane with tmux's own captured
state whenever that advertised capability boundary changes.
Wide glyphs consume their declared terminal width exactly once. The renderer
skips a physical continuation cell only when it is empty or repeats the wide
glyph's data. During a partial repaint the pyte model can retain only half
of a wide glyph. Serialize the orphan as a space to preserve the new cell
and all subsequent columns. Nonspacing presentation selectors must not
terminate the draw run. The tmux grid supplies its own padding, while
transcript wrapping and selection measure emoji presentation as a unit.
Faint intensity (`SGR 2`) survives parsing, styled-history capture, and row
serialization independently of bold. `SGR 22` clears both intensities, and
`SGR 0` restores the default style; palette and RGB operands do not change
intensity. This keeps provider line numbers and queued messages dim without
substituting a fixed grey for the user's terminal foreground.
On the managed-Windows client, a validated Windows Terminal marker enables one
local synchronized-output boundary around every complete SSH repaint. Row
cleanup, replacement content, overlays, status, and the final authoritative
cursor are committed as one terminal frame so an IME pre-edit surface cannot
observe the renderer's intermediate clear state. The marker is a local
capability bit only: its opaque value is never persisted or sent remotely, and
POSIX, WSL, Termux, and unvalidated Windows terminal hosts keep the ordinary
byte-exact repaint path.
The SSH transport enables local bracketed-paste mode for its complete raw
interactive lifetime rather than waiting for the sampled remote screen to
project that mode. Railmux owns local emergency/Page/pointer interception and
must therefore know paste boundaries even before the next 20 fps remote frame.
Begin/end boundaries are retained across arbitrary local and wire read splits;
a partial owned control receives a bounded 250 ms completion grace without
delaying ordinary Escape input indefinitely. Enclosed bytes remain opaque
provider input, including an embedded emergency escape, Page key, focus
sequence, or SGR mouse-shaped payload. The remote tmux client consumes the
envelope for panes that did not request bracketed paste and forwards it for
panes that did. The transport restores the local mode on every cooked prompt
and exit path. Outside that exact boundary, the ordinary local escape, history,
pointer, and focus routes remain authoritative.

Clipboard-image paste is a separate explicit input transaction shared by the
SSH client and native-Windows semantic proxy. Ctrl+V and Alt+V remain ordinary
provider bytes unless the initiating machine can read a PNG image and the
visible cursor resolves to a current non-controller agent route. A successful
read freezes that pane ID plus its opaque tmux server/pane generation; a route change,
pane reuse, malformed image, missing image reader, or unsupported clipboard
fails closed without guessing another target. Text and bracketed-text paste
remain on their established byte-exact paths.

Protocol v17 transfers at most one 16 MiB PNG per helper in bounded 48 KiB
chunks. The local writer is nonblocking and keeps display, heartbeat, history,
and terminal input progress independent from SSH upload backpressure. Provider
input typed while the upload is active is bounded and released only after the
server reports the paste result, preserving input order. The server validates
declared size, contiguous offsets, SHA-256, PNG chunks/CRC/dimensions, and the
exact pane generation both before and after storage. It writes only generated
0600 files below a private 0700 Railmux image directory, prunes only names it
owns, and never accepts a client-supplied path. Finally it uses a named tmux
buffer with bracketed paste and no Enter. Codex therefore applies its native
pasted-image-path attachment behavior, while Claude Code receives its
documented image-path input. Reconnect abandons an incomplete transfer without
touching provider session data.

Native Windows runs clipboard capture and the same validated server-side paste
operation on its existing serialized semantic-action worker, never on the PTY
read/paint loop. A bounded input queue preserves provider ordering until that
explicit action finishes. No-image and clipboard-reader failures replay the
original shortcut before the queued bytes; a recognized image consumes the
shortcut even when later route validation refuses it.

### Transport-managed local history and rewind generations

`LocalHistoryView` is a transport-neutral history controller. The SSH client
feeds it snapshots returned by the remote protocol; the supported native
Windows semantic proxy feeds it the same snapshot objects from a local,
bounded asynchronous tmux capture worker. Both adapters deliver the
controller's actions and render its overlays instead of implementing their own
wheel, Page, cache, or viewport rules. This boundary is intentionally reusable
by a future semantic POSIX client, but POSIX/WSL direct Railmux continues to
use tmux/provider-native scrolling in this release.

The SSH client hides the hardware cursor while the local width differs from
the painted remote frame. Height-only keyboard projections retain the visible
cursor at its translated row. A local message masks the cursor across the
entire cleared status-right region until the live row is restored.

Managed history is an overlay, not a pause in the live screen model. Each
visible agent pane may own one immutable snapshot and offset; incoming live
rows are consumed and painted first and every intersecting frozen rectangle
is repainted in the same terminal write. Periodic prefetch may refresh routing but must not
move an existing viewport or replace a deeper cached timeline with its
300-line hot suffix. After a periodic snapshot is accepted, further periodic
captures are suppressed until a newer screen update can have made that cache
stale; route changes, reconnect, and bounded policy-recovery refreshes remain
immediate. For a stable pane, geometry, and history source, uniquely
aligned snapshots are merged into one newest-bounded timeline. Unaligned hot
captures are never spliced: the cache switches to the newest internally
contiguous suffix, then recovers older rows from a cumulative deep page.
Matching live prompt/status rows are not timeline anchors while they remain
inside both live viewports, even if an expanding input moves them; a
previous live row that later entered scrollback may still establish real
overlap. This prevents a long paste or output burst from manufacturing a seam
after replacing the complete hot suffix. The periodic routing capture retains
300 rows, enough to
enter history immediately and defer the 2,000-row cumulative request until the
viewport approaches the top of that coherent suffix. If byte budgeting or an
older peer supplies fewer than 300 rows while reporting older content, the
first wheel-up keeps the live pane visible until one cumulative response
arrives, then enters history atomically at the requested offset. A validated
deep response replaces its pane cache as one capture rather than merging two
style generations. Additional wheel-up ticks received during an initial
bounded request accumulate into its eventual offset. An existing frozen
viewport retains its immutable snapshot while that mutable cache changes.
Local Codex also takes the cumulative entry path when a fresh main-column
body on screen contains text missing from the cached live tail. Compare
only on the first upward gesture. Ignore sidebar, right-panel, composer and
footer updates, pinned prompts and wrapping at the transcript seam. The live
screen is only a freshness check. It never supplies rows to splice into the
transcript.
Once routing identifies an agent-history gesture, every wheel tick contributes
to the viewport distance. POSIX/macOS clients use one row per tick; the managed
Windows client uses the common native three-row wheel step. The client paints
only the final viewport on a
non-sliding 60 Hz deadline shared by adjacent local stdin reads, so a terminal
that delivers one SGR packet per read cannot build a synchronous repaint
backlog. The first tick fixes the deadline: continuing input cannot postpone
paint indefinitely. Reaching the live bottom restores the complete live pane
immediately. On an already painted SSH frame, erase only the removed history
rectangles, restore their intersecting live rows and reapply the remaining
overlays. A route refresh, held update or different frame requires a complete
repaint. Input, resize, and reconnect retain their existing fail-closed
cancellation paths. The per-read one-direction bound applies only
to wheel input still forwarded to sidebar/modal or another remote owner; it
must never discard locally owned agent-history distance.

A sidebar or status-line click with a saved history viewport forwards input
immediately and holds the last completed screen paint. A screen update
triggers a fresh route capture. Once the capture identifies the destination,
the client paints its latest screen with the restored viewport in the same
repaint. Captures without a new route keep the hold until a later update or
the 400 ms deadline. If the destination cannot be confirmed in time, the
client paints live and refreshes the routes. Incoming output continues to
advance the screen model throughout the wait.

Keyboard route changes use the same bounded paint hold when a history
viewport is active or a modal hides a saved viewport. Request a fresh
capture even if a key produces no redraw. The same pane or a modal with
no agent panes can complete this refresh. Pointer switches still require
a changed destination.

On native Windows, a content-only frame still being committed to the physical
terminal does not invalidate the geometry of the last frame already visible to
the user, so wheel routing may continue against that exact presented screen.
An explicit resize, split, tool action, or other topology transition raises a
new presentation requirement and keeps pointer routing fail-closed until the
matching newer frame is physically visible.
Native Claude, local transcript, and
undecided history are separate sources and are never merged. Protocol v17
carries both the opaque pane-local Codex history generation and, whenever the
complete source extent is known, an absolute half-open row range. A changed non-content
generation replaces that pane's cached timeline instead of merging across a
confirmed rewind; same-generation hot and deep pages merge only when those
server-owned ranges overlap or touch. Repeated headings and prompt/status rows
are therefore never timeline authority. The generation includes the owning
tmux server identity, so a restarted server cannot reuse an old in-memory
scrollback coordinate space merely because the provider session UUID stayed
the same. A rejected deep
response does not mutate the reusable cache. Deep
history begins with 2000 physical lines and requests cumulative 2000-line
expansions only as the viewport approaches the oldest loaded content.
Expansion stops at the local
`[interaction].history_lines` cap (default 10000, bounded to 2000-20000) or,
for `railmux ssh`, its one-invocation CLI override. The released
`[ssh].history_lines` spelling remains a read alias. The setting belongs to the
display client: the native Windows machine for local Railmux, or the initiating
machine for `railmux ssh`. It is not an in-TUI Options authority. A deep response may replace its previous
snapshot only when the visible multi-line anchor has one exact match, so both
live output and newly prepended history leave the viewport stationary. The
unmodified terminal Page Up/Down sequences move one visible page only when the
keyboard cursor resolves to a verified agent route; sidebar and modal
navigation remains remote. The server retains the newest suffix if styled
history reaches the protocol byte
budget; a byte-bound truncation is an effective end, never a helper failure.
An attached display loop never performs a history capture itself. The shared
`HistoryCaptureWorker` owns tmux capture, transcript formatting, and
history-row rendering, then wakes either display loop through a self-pipe.
Pending routing
prefetches coalesce to the newest request; deep requests remain individually
identified, and stale results are rejected by the client's request/route
epoch. The pane snapshot describes and validates the controller identity with
the geometry in one tmux result; a nested history marker resolves its sole live
pane with one exact session probe. A short per-policy pane-topology cache avoids
repeating that discovery within one gesture, while a config file identity check
reloads TOML only after an actual change. The worker never writes provider
transcripts or session metadata. One bounded provider-formatted transcript
projection may be reused across widths only for the same provider plus exact
device, inode, mtime, and size identity; each width is still wrapped
independently. Append, replacement, truncation, provider change, or an
oversized projection forces the normal read-only format path.
Styled raw capture is decoded as one chronological terminal stream because
tmux may carry SGR foreground, background, and text attributes across physical
row boundaries. Each decoded row is then reset and re-encoded as an
independently paintable overlay row; parsing rows from a default style must not
drop inherited diff gutters or let a prior style leak past an explicit reset.
Input or bottom restores only the routed pane; layout uncertainty, resize,
sidebar input, and `Esc` fail closed by removing every incompatible overlay.
When the display helper creates the default Railmux session, it explicitly
disables the older remote tmux copy-mode coalescer because this local history
layer owns agent wheel input. Ordinary `ssh` followed by `railmux` retains the
copy-mode coalescer, and attaching to an existing Railmux session never changes
that session's setting.

### SSH on Termux

The local SSH client recognizes Termux only from its local environment, never
from terminal dimensions or the remote host. Termux uses DECSET 1002 button
tracking plus SGR coordinates because its emulator does not implement DECSET
1003 any-event tracking; desktop clients retain 1003 for pointer hover. An
unmodified left press within one row of the provider's input coordinates,
inside the same verified live agent route, temporarily disables local mouse reporting so
Termux can open its soft keyboard on the next tap. Compact status navigation is
classified before this prompt gesture, so stale agent geometry can never turn
an `R`/`A1`/`A2` tap into a keyboard handoff. History overlays, sidebars,
modals, previews, and other panes fail closed. DEC cursor visibility
is presentation-only: Codex or Claude may hide its hardware cursor while
retaining exact input coordinates, so matching click and cursor routes plus
the bounded row distance remain authoritative. Mouse reporting resumes
as soon as a projected
soft keyboard is observed—the keyboard is already open and no longer needs
pointer ownership—or after the first keyboard input when no resize is
observable. When the projected viewport closes, the client toggles and
reasserts its DEC mouse modes rather than trusting Termux's retained logical
mode bit; a second bounded reassertion shortly after the close resize covers
Termux completing its native touch handoff after SIGWINCH. This returns drag
and click ownership to Railmux even when Termux keeps native touch handling
after the resize. A rapid keyboard reopen cancels that delayed reassertion.
The projection state remains
bounded so a missing or inexact keyboard-close resize cannot leave touch input
permanently owned by Termux. If that bounded timer expires while the keyboard
is still open, only a passive close-reassert marker remains; it captures no
input and is consumed by the later usable resize.
While this confirmed keyboard handoff owns the local transition, an exact
Termux focus-out is consumed instead of being forwarded as a real application
blur. The client reasserts focus-in at the keyboard projection, input, close,
or bounded recovery boundary only when the current remote application requested
terminal focus events. This keeps its prompt cursor visible without changing
desktop focus semantics or exposing a focus sequence to applications that did
not request one.
Desktop terminals never enter this path.

### Direct local Railmux on Termux

A native/local Railmux process on Termux has a different boundary: input over
an agent pane reaches tmux's root mouse table and never passes through the
sidebar's Python/Urwid input loop. On tmux 3.0+, the shared crash-safe binding
lease therefore wraps only tmux's exact stock `MouseDown1Pane` binding. The App
publishes one fail-closed window route consisting of the live Target agent pane
and three accepted pane-relative rows around its current application cursor.
Copy mode, a frozen selection peer, preview/help/tool content, a dead pane,
unknown geometry, a non-agent Target, or a custom user left-click binding leaves
the stock click path unchanged. Cursor visibility remains presentation-only.
tmux 2.7-2.9 lacks the `mouse_pane` and `mouse_y` format authority required by
the wrapper, so those supported servers retain byte-equivalent stock behavior
without local tap assistance.

An authoritative first press selects its explicit pane but is not forwarded to
the provider: disabling mouse after forwarding only the press can strand the
provider in a drag when Android owns its release. A background shell writes a
unique window nonce before turning the exact owning session's `mouse` option
off, shows the same “Tap the prompt again” hint, and restores `mouse on` after
eight seconds only if its nonce still owns the handoff. This watchdog survives
a killed App. The periodic geometry path restores early on the first same-width
keyboard-height contraction, normal/soft teardown restores any matching nonce,
and the later close projection toggles `mouse off; mouse on` so Termux observes
fresh DEC ownership. Route options are window-scoped; the tmux `mouse` option
is session-scoped, so the handoff is deliberately short and always restores to
the `on` state Railmux requires for the rest of that session.

### Claude history policy on managed displays

Managed Claude Code panes may advertise a verified transcript source without
using it. The workspace `[interaction].claude_history` policy is `ask`,
`local`, or `native`; the released `[ssh].claude_history` spelling remains a
read alias. For SSH the workspace authority is remote; for native Windows it is
the local managed workspace. `ask` makes the first upward wheel gesture open a
display-local keyboard/mouse dialog, `local` renders the bounded read-only
transcript into the ordinary history overlay, and `native` forwards wheel
input to Claude Code.
The dialog offers persistent and current-invocation variants for both routes.
The client waits for the helper's applied-success response before changing
wheel ownership; a current-invocation choice is replayed after automatic
reconnect without changing the settings file. A later persistent Options
change supersedes that connection override and becomes authoritative on the
next history capture; it does not require a Railmux restart. The wait is
bounded; on timeout the client refreshes the authoritative remote policy
without clearing another pane's frozen viewport. The dialog, paired
mouse press/release suppression, and status never enter tmux or alter another
attached client.

### Codex history policy on managed displays

`[interaction].codex_history` is `native` (default) or `local`, owned by the
workspace like the Claude policy and read by the helper with a settings-file
signature, so an Options change applies on the next history capture. `native`
keeps the established contract: an unrewound live Codex pane uses styled raw
pane capture, which for Codex's alternate screen means forwarding the wheel to
Codex. `local` is the explicit user authority to replace only that
alternate-screen, zero-scrollback view with a transcript projection; a pane
with real tmux scrollback (for example `--no-alt-screen`) still uses raw
capture.

Codex marks an attached `/btw` rollout with `thread_source=tui_side_chat`.
Retain its activity as hidden status. Its fork reference does not make it
a continuation of the main conversation. Rebuild older cached indexes and
recheck restored hidden history bindings against the active main thread.

For a Codex right panel in Local mode the helper verifies the tab strip and
anchors the divider at the header and footer. Intermediate rows may drift
one cell during repaint. At the right edge of the terminal, use the verified
split to align live text and selection while keeping the raw patch base intact.
If a main-column write erases a displaced divider, restore it in a blank cell
or before a displaced side prompt with room to spare. Reject ambiguous
dividers and corrections that would trim main content. Only the main column
is spliced with transcript history at its own width. Full-width readers,
draft confirmations, ambiguous splits, blank alternate screens during resize
and any visible Codex Command Center keep native scrolling. Command Center
can select another thread independently of the pane’s transcript marker.
A changed sidebar arrow invalidates even a routing batch captured between
the toggle input and the controller redraw. A new routing capture retires
cached gesture geometry before a deep history read. Clients drop stale
overlays on a changed split or Command Center header before painting.
A missing transcript
also leaves the capture intact. A collapsed panel can leave a right-aligned
reopen control above the pinned prompt. Local history omits both rows only
when the prompt and the conversation body pass the usual overlap checks.
During streaming, a complete one-line latest prompt immediately followed
by indented continuation text can be the only matching anchor. Preserve
the recorded reply if the body has no alignment within that turn.

The live Codex pane can itself be scrolled above the latest output.
Returning from a Local overlay consumes the final Local scroll event.
On subsequent downward input, check the live main-column rows of the
current Local Codex route for the centered `↓ Back to bottom · esc`
control directly above the full composer rule. While it is present,
forward Page Down and mouse-enabled downward wheel events unchanged.
Never synthesize Escape, forward an upward gesture on this evidence, or
search older transcript rows or the native right column for the control.

Protocol v20 adds the native right width (including the divider) to both
history messages. The original pane ID and input generation still identify
one physical pane. The overlay and pinned prompt cover only the main column.
The controller routes wheel and Page events by column, clips selection on
each side of the divider and reads right-side text from the live screen.
A change of either width invalidates frozen rows and late deep snapshots.
The SSH client and helper must agree on the new protocol before attaching.

The capture obtains the history depth and alternate-screen flag in the
same tmux command queue as the styled rows, from the exact inner pane for
nested transports. This prevents old outer-pane flags from changing the
source while a provider starts up or switches screens.

The projection (`codex_transcript.render_codex_native`) draws Codex 0.16x
`event_msg`/`item_completed` records with Codex's markers, honours
`thread_rolled_back`, and falls back to `response_item` messages for rollouts
without those records. Valid desktop async-question replies render as the
quoted questions and corresponding answers that Codex uses in its prompt
header. Indented blank lines belong to the prompt, so the header can
summarize the reply across paragraph breaks. Codex continues a long thread
in `rollout-<time>-<thread>_<segment>.jsonl` files that each hold only their
own turns; transcript locators accept those names, and the helper prepends the
same thread's earlier segments under the same sessions root, opened with the
same owned-regular-file rule, within the shared transcript byte budget.
When a previous file exceeds the remaining allowance, keep its newest
complete records. Cache finished segments by file identity and byte allowance.

For a segmented Codex resume with `history_base`, follow the named parent
segment (or the initial thread ID) recursively. Apply the exclusive byte
offset before budgeting or rendering, including the raw rollback path.
Validate the record boundary and ordinal, and include the effective endpoint
in the cache signature. An invalid or ambiguous link ends the readable
suffix. Only older records without explicit ancestry use chronological order.
Before the first message makes a segment indexable, Linux history capture
can use a unique writable file on the captured pane PID with matching
thread, sessions root and metadata. This does not rebind the agent, change
the session index or grant authority to resume or delete a session.

The thread UUID precedes the optional segment UUID. A newer segment of the
same thread refreshes the live locator after the pane's process tree opens
that file on procfs systems. This changes the projected history cache epoch
without changing input routing or establishing a rewind. Native scrolling
keeps its existing epoch. Web destinations are kept on wrapped links in prose, tables, and
literal code rows. OSC 8 carries the full URL on each rendered fragment.
For Codex 0.167 and later, a cramped table projects as key/value records
when the grid would fragment too many cells. Matching the live layout lets
the history splice align when the visible screen begins inside a record.

Before appending Codex's alternate-screen body to the transcript, capture
checks whether the first row repeats the prompt preceding the matched seam.
It omits that row when the body aligns without it. If live tool output
prevents a shared seam, it can omit a clipped copy of the latest prompt
when two unique body anchors still match that turn in order. In that case
the unmatched body remains in the timeline. A real user turn at the seam
participates in the alignment.
When the first two visible body rows uniquely identify a continuation in
the middle of a projected row, capture keeps the matching text in its styled
transcript rows. It switches to the native rows at a shared wrap boundary or
just before the first unmatched native row. This preserves the hyperlink
targets and avoids showing part of the same table entry twice.

Protocol v18 lets a Codex local-history snapshot carry the preceding prompt
when its bounded suffix starts in an answer. The shared history controller
prefers the prompt preceding its top visible turn and reserves a row for an
abbreviated label. Prompt text already at the top suppresses the label.
Viewport alignment and history coordinates still use the original rows.
Selection maps through the same visible geometry and skips the repeated
prompt label.

### SSH compatibility and installation handshake

The SSH compatibility handshake precedes every tmux lookup, session creation,
lock, PTY allocation, or attach. The remote reports a bounded package version,
private protocol version, SSH-extra readiness, and tmux availability, then
waits for an exact client acknowledgement. Equal protocol versions are the
compatibility authority; package versions need not be equal. A higher remote
package version is offered to the user as an explicit local upgrade before any
other version remedy. For a ready, compatible older POSIX host the optional
update defaults to connecting as-is. Reuse the managed SSH venv when present,
otherwise try user-site. A missing, older-protocol, or dependency-incomplete
remote may be installed only after explicit consent and only in the remote user
environment. Installation normally selects the exact local version; repairing
the SSH dependency after a declined local upgrade preserves an already newer
remote version instead of downgrading it. Automatic setup may probe Python/pip
commands but must never run `sudo`, edit shell startup files, or install tmux.
When a remote Python rejects user-site installation, a second explicit consent
may create the fixed `~/.local/share/railmux/ssh-venv` and install there. The
bootstrap probes that path without PATH changes; failed setup never deletes or
replaces an existing environment. An ordinary compatibility hello is bounded
at 60 seconds. Once the user explicitly approves a package installation, pip
download plus the resulting hello receive one 300-second bound and a visible
stage message; timeout, nonzero exit, and a missing post-install command remain
separate recovery reasons.
The local upgrade uses its current Python environment and re-execs the original
`railmux ssh` invocation only after pip succeeds and a fresh process using that
same interpreter imports the requested exact version. Failure or an import
mismatch leaves tmux untouched and prints a reproducible manual command.
The managed Windows app venv is immutable application state owned by the native
bootstrap, so this local-pip upgrade path is forbidden there. A newer remote
instead produces native PowerShell pip plus `runtime install` instructions;
the running versioned app never upgrades itself in place.

### Remote platform discovery

Remote command discovery is shell-family aware without executing a local
shell. The default path keeps the POSIX executable/private-venv/Python ladder;
if that bounded handshake fails before attach, `auto` may retry the same argv
as a shell-neutral direct `railmux remote-server` command accepted by Windows
OpenSSH's PowerShell default shell. `--remote-platform windows` selects that
direct form immediately, which also avoids a second authentication prompt on
password-only hosts. Once either path returns a valid hello, its launch family
is pinned for attach contention retries and automatic reconnect. A managed
Windows server names `windows-msys2` in that hello. Railmux never sends the
POSIX pip/private-venv installer to a direct or identified Windows server;
an older but compatible, ready host attaches without an installer. Required
version or runtime repair fails closed with native user-level pip plus managed
runtime instructions, and provider session files remain outside that repair.

### SSH startup presentation

With no destination, an interactive client selects one locally before remote
setup. No terminal means a usage error, never an implicit connection. An
explicit destination bypasses selection. The picker can retry failed startup
with fresh per-attempt discovery state; upgrade re-exec includes the selected
destination. After the first valid screen, reconnect and lifecycle exit rules
own the connection and cannot reopen the picker.

The first painted frame of either launch path triggers one best-effort
background update of the client's private `ssh-hosts.json`. A file lock and
atomic replacement serialize up to 20 distinct destinations and explicit
removals. F2 edits a local name and F3 toggles a favorite under the same
lock; neither can reinsert a destination forgotten by another picker. Keep
recency order independent from pin order, evict only the oldest unpinned
address and reserve one slot for a new destination. The array of addresses
can end with an object containing a `names` mapping and ordered `favorites`
subset of those addresses. The metadata object is ignored by older readers and
dropped by older writers. Bound names to 48 printable characters and remove
them with their addresses. Only picker-compatible addresses are eligible;
never persist SSH arguments or use display names for addressing or diagnostics.

The local client paints a four-step SSH surface for the initial connection,
environment check, workspace attach and first frame. Use only a validated
destination (never SSH options) and actual handshake transitions, with no
additional probe, animation or delay. The direct launch keeps its own
restoration text. The SSH surface grants no protocol authority and is replaced by the first
validated display keyframe. Authentication, compatibility, installation, and
attach prompts remain cooked-mode interactions.

### SSH version visibility

The optional `versioned_start` hello flag accepts `RAILMUX-START/2 <version>`
as a single newline-terminated acknowledgement. Clients use the exact `/1`
token without this opt-in. Helpers accept both forms under one deadline,
with at most 64 ASCII version characters and no binary read-ahead. The
version is informational; neither binary framing nor upgrade consent changes.

The client displays its own negotiated versions at startup. Options belongs
to the shared controller and cannot identify which viewer pressed `o`.
Each helper advertises only client version (unknown for `/1`), helper version
and protocol in a session option keyed by the exact tmux client PID and
creation time. A normal exit unsets it. On opening Options, intersect those
records with live clients of the same immutable session, ignoring stale or
malformed entries. A missing creation time, older helper or failed lookup
means no report, not proof of a local connection. The running controller's
own version may differ from a newly installed helper. Suggest shared soft quit
only when all reporting helpers agree on a newer version. Never initiate a
restart from this display.

### SSH attach contention and helper leases

The helper reports a second bounded status after the attach boundary and
before the first binary display frame. Current helpers may coexist: a flock
serializes only immutable-session validation plus exact child-PID attach, and
is released before display service begins. Every helper sends heartbeats; 45
seconds without a complete input frame expires only that helper's lease and
stops only its exact private tmux child. A live protocol-v6 helper may still
hold the old flock for its lifetime. Replacement therefore requires local user
consent, validates the existing managed session before mutation, detaches only
clients re-enumerated under that immutable session ID, acquires the bounded
lock, repeats enumeration to close the attach race, and never kills a session,
pane, or provider process.
One BUSY status is treated as ordinary v8 attach contention: the local client
starts one fresh non-replacement helper before offering takeover. Only a second
BUSY is persistent enough to justify the destructive-sounding consent prompt.

### SSH automatic reconnect

Default-on automatic reconnect is a narrower post-attach path. It becomes eligible
only after at least one valid screen frame and only for an unexpected reaped
process status; local EOF/escape, native detach, soft quit, and hard quit are
terminal outcomes. A retry uses a fresh compatibility hello and ordinary
`replace_existing_client=false`, `existing_session_only=true` attach with
non-interactive SSH authentication. The internal existing-session boundary
validates rather than creates the managed outer session, so a network failure
racing with Soft Quit cannot resurrect the UI. It never enters install,
upgrade, confirmation, or takeover paths and never detaches or kills a tmux
client, session, pane, or provider. The bounded retry window exceeds the remote
helper's 45-second half-open lease, while each hello, attach wait, and backoff
also watches local stdin so `Ctrl-]`, `Ctrl-C`, or EOF restores the terminal
immediately. The full-window SSH argv appends a five-second OpenSSH server-alive
interval and three-miss limit after user arguments; OpenSSH's first-value
authority therefore bounds a default network black hole while preserving an
explicit user override. Railmux's protocol-critical `-T` (or remote config's
`-tt`) follows user SSH arguments so a copied tty flag cannot invert binary or
cooked transport. Reconnect similarly keeps its safety-critical `BatchMode=yes`
before user options while placing its bounded `ConnectTimeout` afterward, which
prevents prompting in raw mode without overriding an explicit user timeout.
While a display is established, Windows may deliver a console `Ctrl-C` signal
despite the MSYS raw terminal. The local client captures it only inside that
active-display boundary and forwards byte `0x03` through the ordinary input
protocol. Setup and reconnect continue to treat `Ctrl-C` as a local cancel,
and `Ctrl-]` remains the explicit emergency disconnect.
Only frames painted by the current helper qualify another automatic retry. The
last valid frame and bounded history cache may remain
painted with a local reconnect status, but their cursor and pointer geometry
cease to be input authority immediately. A new decoder/model accepts only a
fresh keyframe; that keyframe removes the reconnect status and refreshes pane
routes, while cached pane content is reusable only after a fresh multi-line
timeline anchor. Before replacement, the local surface disables the old
helper's bracketed-paste and focus-event modes so the fresh keyframe must re-arm
them and can deliver focus-in to the new tmux client. A presentation-only
reference to the stale status row may survive until that keyframe solely to
place and colour local reconnect progress in status-right; it never restores
stale cursor, pointer, or routing authority. Reconnect status rendering must not
leave terminal autowrap pending or override the keyframe's final cursor state.
Non-interactive retry SSH diagnostics never write directly into the retained
alternate-screen surface; bounded Railmux status remains its only reconnect
feedback.

## Agent mode selection

`railmux.modes.ModeRegistry` is the ordered source of shared mode metadata.
The application stores a stable `_active_mode_key`. Keyboard cycling filters
registry order by whether each configured executable is available on the
execution host and by `[providers].hidden`. Availability uses executable
resolution and platform support. It is independent of credentials and
provider health. Startup restores the previous usable mode or selects the
first usable mode. **More → Mode** can also browse a hidden or unavailable
mode with an existing Running entry. The unfiltered registry still governs
recovery and pane ownership.

Each mode owns its sidebar view state through `_ModeViewState`, keyed by its
stable registry key. Cached rows let switching paint before the periodic
refresh, with a stable focus key and a per-list viewport offset. Codex derives
project and lineage lookups from the generation published by its index worker.
Shared lock probes for row display run off the UI thread, with current
ownership validated at resume or delete. Project selection resolves only
against that mode's visible objects. A mode with no projects clears its
action target.

Provider-specific backends remain responsible for discovery/indexing, launch,
resume/delete, transcript parsing, and status inference. Shared UI code should
branch on declared capabilities (`project_source`, `login_shell`, etc.), not on
the assumption that exactly Claude and Codex exist. Adding a truly new backend
will require a backend adapter, but must not require redesigning mode cycling or
per-mode state.

### Devin managed history

On `railmux ssh`, `[interaction].devin_history` defaults to `local`. Railmux
stamps the provider on the exact live display pane after attachment and
captures its styled tmux rows through the shared per-pane history viewport.
Devin does not advertise a saved transcript locator. The `native` setting
forwards wheel and paging input even when the provider has no mouse reporting,
so tmux can apply its usual binding. A policy change invalidates that pane's
previous viewport on the next managed capture.

### Devin session authority

The Devin adapter requests paginated metadata over its local ACP interface on
a bounded worker. It serves the last complete result when a scan fails and
never opens Devin's session database or loads a conversation to list it.
Railmux launches interactive sessions with Devin's in-process backend. Tmux
owns the live process, so closing a Railmux client leaves the pane running and
Kill can stop that pane without stopping a shared Devin daemon.

For a new pane, a matching ACP lock PID in its exact tmux process tree is
required to associate the persisted conversation. Directory and timestamp
matches alone confer no authority. For a resumed session, launch already knows
the exact provider ID and stamps it on the exact tmux marker. Both paths use
the provider session lease once the conversation ID is known. A matching
marker restores live ownership even while the inventory is cold. Devin saved
history supports read-only Railmux Preview (from local transcript JSON or
read-only `sessions.db`) and confirmed Delete via `devin rm`; new Devin
conversations optionally support bypass mode via `[devin] auto_run`. Managed
transports use styled tmux capture with leaked prompt-box cleanup for Devin
live history.

### Cursor Agent session authority and history

The Linux Cursor adapter inventories CLI stores at
`~/.cursor/chats/<workspace key>/<chat UUID>/store.db` on a bounded background
worker. It accepts a workspace only when the provider's workspace metadata
matches the directory key. Reuse that match only while the main database and
write-ahead log signatures remain unchanged. Standalone timestamp and system
notifications do not count as prompts or restart activity. The adapter matches
top-level JSONL transcripts by a unique CLI chat UUID. Editor-only and
subagent transcripts confer no resume authority. Discovery and Preview are read-only.

A new pane requests an ID with Cursor's `create-chat` command and launches
with that ID. The placeholder key persists the allocation in its exact tmux
launch marker. Once the indexed conversation matches that ID and workspace,
the pane can resolve even when Linux denies access to its descriptors. An
observable different database writer in the pane process tree vetoes that match.
Older placeholders require a writable main database on the pane process
itself. Tool subprocesses and writable SQLite sidecars from read-only queries
cannot establish chat identity. Until then
an exact recovered pane's printable title may label it with `?`, but grants
no chat identity, live Sessions highlight, lease or deletion authority.
An explicit `--resume <chat UUID>` uses the provider lease and an
exact tmux marker. A resolved marker can restore a live pane before the index
publishes. Ask Railmux is unavailable in this mode.

Sessions and Running share a one-second probe of the original Cursor pane,
including after a display swap. A Working spinner adjacent to the current
prompt and footer takes precedence over an intermediate saved reply. Ignore
older output and fall back to indexed activity when the live state is unclear.
An unindexed pane can display activity but never gain a chat identity from it.

Delete in Sessions or Running must distinguish a stopped chat from a resolved
live chat before confirmation. A stopped confirmation cannot authorize a
later launch. A live confirmation binds the resolved marker, workspace,
chat ID and indexed store. Revalidate after returning the displayed pane
home and before stopping the single marked pane. Require a matching live
lease owner or a verified writer under a newly acquired reservation; a
conflicting writer always vetoes the stop. Wait for all captured processes
to exit and acquire the lease normally if the pane previously held it.
Never delete on timeout, changed ownership or changed store signatures.
Kill and unresolved stop-only confirmations do not delete history.

Only a stopped store can be removed. The background transaction holds the
shared chat lease, checks the indexed store identity and workspace again,
and requires exclusive file locks before removal.
The Cursor home itself can be redirected, but its resolved location must
remain stable. Observable open descriptors veto deletion. Restricted access
to other processes' descriptors does not substitute for or waive the lease
and database locks. The manifest covers the database, its SQLite sidecars
and optional chat-local `prompt_history.json`. Unknown files, linked store entries, ambiguous IDs and
changed identities prevent deletion. Neither a transcript path nor a live pane is
deletion authority. Transcripts, IDE and cloud data are never deleted.
Invalidate the removed row and reject stale in-flight index publications.

Cursor Preview formats user and assistant text from the provider's saved
transcript. In SSH Local mode, managed scrolling retains styled raw tmux
history. A matching live Cursor pane with zero tmux scrollback and an active
alternate screen can fall back to the validated transcript and merge the live
rows using the shared history seam. A different current database writer
disables that fallback. Cursor Native mode forwards scroll input. Direct live
scrolling stays native.

For an unmodified click on a focused live SSH prompt, the client recognizes
Cursor's inverse software caret on the clicked row, inside the padded editor
above its model and directory lines. Ask and Plan can display mode and model
on one line or two, while Agent can show just the model with its context size.
A caret past the trimmed text proves trailing input spaces. Links and frozen
views in other panes do not veto the click. Each step rechecks pane identity
and focus; only an unchanged immutable screen can reuse the decoded caret.
It counts wide cells once and sends
individual paced arrows because the CLI can merge a batch into a single key.
Bound in-flight movement and cancel on new input, route or content changes,
resize, backpressure or disconnect. Native mouse, links and selection win.

## Sidebar rows are disposable views

The periodic refresh publishes value snapshots to Projects, Sessions, and
Running panes. Each pane skips an unchanged snapshot but may discard and rebuild
all row widgets as soon as any rendered value changes. A row therefore has no
stable lifetime: never store timers, click tracking, drag state, or other
interaction authority on a row instance.

State that must survive refresh belongs on the pane/application or in a shared
controller keyed by stable identity (`encoded_name`, `session_id`, or exact
tmux name). `ClickableRow`'s class-level double-click state and `click_key` are
the reference pattern. Rendering caches are an optimization only and must not
become a second state authority.

Running All factors a common visible project into its header only when
paths and labels agree. Filtering and actions retain the original entries,
including their order. Sessions and Running share the Help legend's coloured
dots. Long titles stay ellipsized. The two-line footer rotates shortcuts
in context order based on focus and live status. The timer belongs to the
footer, not the row.

Click intent must also survive controller redirects. In particular, opening a
Sessions row may discover that its provider is already live and redirect
through the Running action. Carry the explicit double-click intent through that
chain; `steal_focus=False` is not a substitute because ordinary single-click
selection uses the same value.

Portable soft-restart state writes the stable active `mode` key inside a
per-mode view map. The ownerless `codex_mode` boolean remains a read-only
migration fallback for Railmux 0.1.x files; it is never copied into new state.

User edits and app-mutable choices share the single atomic `config.toml`
authority. TOMLKit updates preserve comments, ordering, formatting, and unknown
keys; a parse or write failure leaves both disk and in-memory authority
unchanged. Layout retention and Codex auto-run expose `always`, `ask`, and
`never`; invalid values fail closed. Policy and profile updates are one write,
so UI state cannot disagree with launch or exit behavior. `ask` means once per
Railmux run for Codex auto-run and once per exit after an explicit layout
change for layout retention. Changing either policy never mutates a running
agent or the current pane geometry. A current-run YOLO choice remains in memory;
a next-launch-only layout profile is removed from the same TOML file only after
successful application.
Legal policy sets and activation boundaries are declared once in
`setting_contracts.py`: managed history capacity applies to the next native
Windows or SSH display client, persistent Claude history applies to the next
managed history refresh (and subsequent connections), and the remaining saved
policies apply only at their documented launch/exit boundary.

The standalone cooked-mode `railmux config` editor is another view of this same
TOML authority and dispatches before the tmux dependency check, so a broken or
missing tmux path cannot prevent its own repair. Category and setting resets
remove only declared Railmux keys and preserve unknown tables; malformed TOML
is replaced only after explicit consent and a sibling backup. Persistent menus
never store action-local `This time` choices. Program values remain argv-only:
the editor checks executability with a bounded version probe and never accepts
shell fragments. It never discovers or queries a tmux server while editing;
server/client compatibility is enforced at the next ordinary launch. Claude
and Codex use their configured executable directly. When both streams are
TTYs, the editor owns one alternate-screen lifetime and restores it in a
`finally` boundary. Navigation is state-driven: category pages redraw a compact
root navigator above their contents, setting pages use a breadcrumb, and one
action result survives in the footer until the next input. Back redraws only
the parent state, so neither stale child content nor menu history can enter the
caller's primary scrollback. Help and redirected streams never enter terminal
presentation mode.

`railmux config --remote HOST` uses a versioned remote-config capability that
is independent of the binary display protocol. Phase one reuses the bounded
remote executable/bootstrap ladder over `ssh -T`, reads one compatibility
hello, and terminates without sending the display start token. It may run only
bounded executable/version checks; it never discovers, creates, attaches,
resizes, detaches, or kills tmux. A missing/older remote package can be
installed only with the same user/private-venv consent boundaries as
`railmux ssh`. Phase two is a fresh `ssh -tt` process invoking the discovered
entry point's cooked `config --remote-context` command. The remote context
hides and preserves `interaction.history_lines` (and its released SSH alias),
which belongs to the initiating display client, while retaining
remote-workspace Claude history and clicked path policies. Public SSH-facing commands use grouped `--ssh-args` values with
one ordered argv authority across both phases. Group parsing uses bounded
POSIX quoting locally and never invokes a shell. The released singular
`--ssh-arg` remains a hidden exact-argv compatibility input.
Both config phases pin the same shell family returned by the common pre-attach
probe. Explicit Windows mode requires a `windows-msys2` direct hello; automatic
mode may also accept an authoritative POSIX hello reached through the
shell-neutral fallback. Managed Windows remotes use that command in both
phases and never receive POSIX installer commands. `doctor --remote` uses that same probe with
`--existing-session-only`, stops before the attach token, and reports the
bounded remote runtime plus selected launch family. `--remote-platform` is
shared by config and doctor so explicit Windows mode avoids the incompatible
POSIX probe. A missing or incompatible Windows runtime remains a native,
user-level repair; remote automatic Windows installation is out of scope.

The tmux executable is a process-wide authority. An absolute override must keep
the conventional `tmux` basename; Railmux prepends only its directory for
Python calls and embeds that argv-only executable into generated tmux
run-shell helpers, so the two paths cannot select different clients. After an
existing dedicated server is identity-validated, Railmux synchronizes only the
standard locale variables for future server children through the exact socket.
Existing panes and providers are never restarted. A
client/server protocol mismatch fails closed, preserves every session, and
directs the user to `railmux config`; stderr is classified into bounded error
categories rather than exposed raw.
Feature gates inside tmux query the proven server's `#{version}` rather than
the selected client's `tmux -V`. The bounded cache key includes the inherited
tmux socket/PID authority and configured client, so changing either cannot
reuse capabilities from another server lifecycle. Outside tmux, where there is
no proven server, the selected client's version remains the only available
preflight authority.
Identity-critical formats use printable, positionally parsed separators for
the tmux 2.7 floor: tmux 2.7 under `LC_ALL=C` rewrites literal tab delimiters
to underscores. Fixed identifiers are placed before any final free-form field,
and every parser fails closed on count, type, or identity mismatch.

Railmux does not expose arbitrary environment dictionaries. The optional
locale setting is `inherit` or one validated installed UTF-8 locale and applies
only to Railmux-owned future processes. Direct launch and the SSH remote helper
validate it before touching tmux. The SSH hello carries only bounded config
validity and configured-tmux booleans, allowing the local client and
`doctor --remote` to distinguish remote configuration repair from package or
system-tmux installation without disclosing paths or environment values.
Every environment variable owned by Railmux uses the `RAILMUX_` prefix. Names
defined by an external contract retain that contract's spelling: examples
include POSIX/XDG locale and path variables, tmux's `TMUX`/`TMUX_PANE`, Windows
Terminal's `WT_SESSION`, and provider-owned `CODEX_HOME` or
`CLAUDE_CONFIG_DIR`. Reading one of those names is capability discovery or
provider integration, not a Railmux environment-variable API.

Remote subcommands use `--remote HOST` as their public destination spelling.
The released `doctor --ssh HOST` spelling remains a hidden compatibility alias
only. It must not appear in help or new documentation, and may be retired only
as a separately versioned compatibility change.

The three lists use horizontal labelled rules instead of independent boxes, so
adjacent section borders do not consume duplicate terminal rows. The sidebar is
deliberately flat: it has no decorative outer vertical rails, leaving the outer
tmux divider as the one structural vertical boundary. Stable section names are
uppercase; live item counts occupy a fixed right-hand slot, using
`visible/total` while filtered. Project-session counts likewise occupy a fixed
right-hand column so changing counts do not shift or truncate the project name.
Transient growth of the bottom Button Bar is charged to the Running section
rather than recomputing every weighted section, so More/​Less cannot move
Projects or Sessions. The Button Bar renders full actions as neutral filled
shortcut controls plus labels, then drops the shortcuts before abbreviating
action names as it narrows. Mouse hit regions use the display width of each
visible label. `+` and `-` expand and collapse the second row without
requiring a pointer. A one-line filter temporarily removes that charge.

The focused section owns green upper and lower horizontal rules. When the next
section's title row doubles as that lower boundary, only the rule turns green
and the next title remains neutral. All other title rows and the final bottom
rule use the same subdued inactive gray.

`StableWeightedPile` first rounds the default Projects/Sessions/Running
weights (2:4:2) independently of focus. With all three sections open and
real session data available, it measures at most one screen of unfocused
rows including the title rules and pinned actions. Overflowing Sessions
may borrow spare rows from Running, then Projects, leaving each donor at
least four rows before transient footer debt. Never borrow from occupied
rows or alter a collapsed, zoomed or custom-weight layout. Cache the fit by
width, baseline heights, provider, project and scopes. Polls, filters,
selection and focus changes do not move the dividers. Both rendering and
pointer routing use this allocation; no fit is persisted to restart state.
The stable section name remains visible when dynamic title detail is truncated.
Wheel input over any title rule or the bottom rule is routed by pointer position
to that section's own `ListBox`.

Project favorites are keyed by the discovered absolute project path and live
in a separate atomic metadata file from UUID-keyed session favorites. They
stably pin matching Projects rows ahead of the provider's existing recency
order, without starring any session or changing provider history. A Projects
row context menu acts on the exact disposable row identity and offers only
copy-absolute-path, project star/unstar, project Info, and managed Term; closing
it restores the independently selected project highlight.

## Restart state has two authorities

Instance-local recovery state lives under `XDG_RUNTIME_DIR` (or the existing
macOS-compatible `/tmp/railmux-UID` fallback). Its filename is derived from a
privacy-safe tmux server-lifetime digest plus the immutable outer pane ID. The
payload repeats that owner identity and is rejected unless it matches the live
instance. Session/window IDs are recorded as context but a move of the same
pane does not change ownership. Different panes, windows, sessions, and private
tmux servers therefore cannot overwrite or restore one another's local state.
The managed CLI session is the deliberate graceful-restart exception: its
controller pane exits with the session, so a private server-scoped handoff
points the replacement `railmux` session at that exact former owner. The
pointer is published only after the pane-owned snapshot validates, is accepted
only on the same tmux server after the former pane is dead, and is removed only
after restoration succeeds. Direct in-tmux instances retain strict
immutable-pane ownership and cannot consume this handoff.

The local schema may contain the right-pane target and validated running
bindings. It duplicates the current sidebar view so a shared portable
last-writer never changes an exact instance restart. Files are atomically
replaced as 0600 inside a verified user-owned 0700 runtime directory. Cleanup
is bounded and removes only recognized owners proven dead; unknown/newer state
and old but possibly-live private servers are retained. MSYS2's `noacl`
projection cannot represent those POSIX modes and reports the corresponding
NTFS objects as 0644/0755. Only the real Cygwin/MSYS Python platform inside the
managed Windows wrapper may accept this projection, after matching the
same-owner on-disk runtime marker against its exact runtime and Railmux
versions, and only for same-UID, non-symlink state with no group/world write
bits. The user-owned managed runtime's Windows ACL remains the privacy
boundary. This predicate is shared by restart coordination, startup caches,
and tmux binding/lock state; ordinary POSIX permission checks are never
relaxed.

Portable state lives beside `config.toml` and contains an active mode,
per-mode project/session selections and filters, plus an optional right-display
wish expressed only as provider mode, stable session ID, and project key. It
contains no tmux names, pane/process IDs, commands, environment values,
transcripts, or recovery authority. On restart Railmux may attach only after
the current tmux server independently rediscovers and validates that session as
live. If it is not live locally, the stable ID may select an existing transcript
for read-only preview but must never authorize resume, launch, kill, or process
adoption. A second node may therefore use it as a view default while ignoring
every node-local pane identity. The old fixed `railmux-state.json` has no owner
proof, so migration may extract only validated portable view fields;
right-pane and running-binding fields remain ignored and the legacy file is
left for manual cleanup.

Detached-session tmux stamps and swap-transport markers retain their own exact
lifetimes and validation. Runtime JSON is a cache and must not become a
competing authority for adopting, killing, or replacing an agent pane.

Legacy detached-session discovery still derives truncated tmux names with
`App._safe_name` and resolves them with `_resolve_truncated_id`. Their character
normalization and width must remain in lockstep; changing either side requires
updating the other and its recovery tests. Exact orphan and swap markers remain
the stronger authority and must never fall back to name resemblance.

New-session recovery uses `@railmux_orphan_v2`, a bounded session option written
onto an inert, finite-lifetime holder before the provider command is respawned
into its exact pane. Its schema contains only mode, placeholder key, immutable
tmux session/pane IDs, exact outer owner, normalized cwd, timestamp/random
token, resolution phase, and (after proof) provider UUID. Commands,
environment, prompts, transcripts, and credentials are forbidden.

The lifecycle is `launching -> unresolved -> resolved`. Startup may adopt only
a marker whose live immutable tmux objects and supported mode validate. The
exact marker supplies the working directory even when tmux cannot read the
live pane's current path. Legacy discovery requires that live path. A live
different outer owner fences concurrent Railmux windows; if that exact owner
pane is absent from a successful full-server snapshot, a new instance may take
over only after a crash-safe compare/write/readback owner claim. Snapshot or
claim failure stays unresolved, and concurrent claimants cannot both adopt.
Actual Linux procfs requires descendant/open-rollout correlation where
available; a procfs error is ambiguity, not permission to guess. MSYS2's
projected `/proc` cannot enumerate descriptors opened by native Windows Codex
and is therefore not correlation authority. Like macOS, managed Windows may
resolve without exact correlation only when a complete pre-launch exclusion
leaves exactly one new candidate; zero or multiple candidates stay unresolved.

Resolution commits the marker's UUID before changing the in-memory registry,
so interruption is idempotent. Until that commit, attach and stop callbacks
carry the marker token and recheck live session/pane identity. Stopping an
unresolved entry may kill only that exact tmux identity and cannot delete a
provider file because no provider UUID is authorized.

A resumed Codex parent may close its rollout descriptor after `task_complete`
while background rollouts remain open in the same process. Recovery must not
interpret those sibling descriptors alone as a different writer: an exact
NUL-delimited process argv element equal to the stamped resume UUID preserves
the binding. A substring, rendered shell command, cwd match, or sibling rollout
without that exact argv evidence must retain the stale-writer veto.

Provider history roots are also the cross-host single-writer authority. When
`CODEX_HOME` or the Claude Code configuration/history root is shared, Railmux
stores rendezvous files under that same root and takes non-blocking advisory
locks before resume. They request private POSIX modes where the filesystem
supports them; type, ownership, and no-symlink checks remain authoritative on
mode-masking DrvFs/CIFS-style mounts. A Claude lease names its session UUID; a
Codex resume atomically covers every alias known at launch, while later rewinds
that the index can link retain that stable lineage anchor instead of
accumulating holder processes. That complete repair intent is frozen before an
asynchronous holder starts and persisted in the Running binding. A partial set
of aliases whose locks were already verified is descriptive state only and
cannot shrink the pending intent on a later UI tick. The lock is authority and
its bounded JSON owner record is diagnostic only. It is flushed before the
claim becomes usable so a second NFS client that observes the lock can name its
owner without waiting for
the provider-lifetime descriptor to close. An unlocked stale file is inactive,
while an unavailable lock service fails resume closed.

The acquired descriptors transfer to a small independent holder tied to the
exact provider pane PID and process-birth token. They therefore survive UI
Soft Quit, but are released by the operating system when that pane exits or the
holder dies. Holder `ready` is not authority by itself: the parent first closes
its descriptor copies, then a fresh advisory-lock probe must observe the exact
holder owner before aliases are recorded as protected. An asynchronous repair
remains explicitly pending until that proof, reports a bounded stuck/failure
category without provider output, and never turns a `reserving` owner record
into authority. A newly respawned MSYS2 pane may publish before its native
process birth token becomes queryable, so transfer may retry for one bounded
interval only while pane ID, PID, session ID/name, and window ID remain
unchanged and non-dead. On managed Windows, the token must additionally remain
unchanged for a short settle interval before handoff, covering the native
login-shell-to-provider transition, and the isolated holder gets a bounded
ten-second readiness window. POSIX retains the shorter path. Replacement,
disappearance, timeout, child exit, or a changed birth token closes the claim
rather than weakening identity. New sessions
acquire their UUID immediately when placeholder resolution proves it. A live
UI periodically revalidates the advisory locks
rather than trusting its in-memory lease list, so it can replace an
unexpectedly dead holder while the exact provider pane remains alive; a sticky
Running-row warning remains visible between attempts, while a new bounded
handoff is silent unless it becomes stuck or fails again. Confirmed
deletion also takes a fresh lease (or verifies the exact locally owned provider
pane) and refuses to touch history owned on another host. A remote owner may
annotate a Sessions row as `running on HOST`, but cannot enter the node-local
Running registry or authorize attach, kill, delete, or process adoption.
Node-local immutable tmux identity remains the authority for all of those
actions.

Lease files are deliberately persistent rendezvous points. An unlocked stale
record is inactive and consumes only one small file per provider UUID; unlinking
a locked pathname would permit two hosts to lock different inodes. The shared
provider root must therefore provide real cross-host POSIX `flock` semantics.
Mount options or filesystems that silently make locks node-local cannot be
detected reliably by Railmux and are outside this guarantee; an explicit lock
error always fails resume and delete closed.

## Session indexes publish immutable generations

The Codex history tree is owned by one `BackgroundCodexIndex` worker. Urwid
ticks only query its latest immutable `IndexSnapshot`; they must never call the
underlying `CodexIndex` tree walk or rollout parser. Repeated requests coalesce,
ordinary scans are rate-limited, and placeholder discovery may request a
shorter bounded interval without creating another worker or an unbounded scan
loop.

During a first scan, the worker reports only a scalar file count for
progress. It counts paths encountered, including cached or excluded files.
No partial metadata is published. A provisional live entry displays Checking
and stays outside the four activity counts until its metadata is verified.

Each successful publication increments a generation and carries complete
frozen `SessionMeta` values. Do not reconstruct a selected subset of their
fields at this boundary: provider-specific fields such as attention state must
survive unchanged. Renames are a read-time overlay; delete uses a temporary ID
tombstone until a later generation confirms removal. Neither mutates a
published snapshot.

Compound operations pin one generation, including both query methods and
`current_snapshot()`. Startup requests the first scan before recovery, but an
exact live tmux marker/stamp must remain visible in Running even while the
index is still at generation zero. In particular, a resolved marker whose
immutable tmux session/pane identity validates stays resolved: live-writer UUID
and rewind-lineage checks require the first coherent index generation and may
not temporarily demote it to an unresolved placeholder. Such an entry is
provisional: the first coherent generation removes and strictly re-adopts it so
metadata can refine its label or reject a wrong cwd or writer.

History is a provider projection, not a dump of append-only terminal bytes.
For Codex, every preview resolves any lineage alias to the newest indexed
rewind rollout and renders that file alone: the rollout already contains the
retained prefix plus its active replacement suffix. For Claude Code, semantic
JSONL records are buffered within the bounded preview input, the newest
non-sidechain UUID is the active tip, and only its `parentUuid` ancestry is
rendered. Missing parents at a tail boundary stop traversal safely. Neither
projection rewrites provider data, and abandoned suffixes are not part of the
default history view.

Claude's hidden prompts, compaction summaries and transcript-only records
retain branch links but do not supply user text to Preview, search or the
session index. A rename reminder cannot start a turn. Tool results still
resume processing. An explicit Railmux rename takes precedence over Claude's
latest nonempty `custom-title`, then `ai-title`, then the first prompt.
An empty custom title clears Claude's override.

A live Codex rewind or running-turn steering also advances the canonical
rollout while retaining the same provider pane. Railmux baselines the first
indexed rollout and its provider-emitted `thread_rolled_back` count for each
live entry. A direct canonical child, an open rollout file, or additional real
messages alone are never branch evidence: Codex creates the same parent/child
shape for ordinary resume, continuation, and context compaction. Only an exact
open child whose parent/current rollback count advanced after that baseline may
select canonical transcript history. Missing or ambiguous lifecycle evidence
fails back to raw pane history. Where procfs is available, every candidate
child must additionally be open in the exact pane process tree; a negative
probe waits, while platforms without procfs retain the same provider-link plus
explicit lifecycle-evidence rule.
After revalidating the real pane identity across either its detached home or
swap display location, Railmux leaves the live terminal and retained tmux
scrollback untouched. A pane-local generation marker is normally a plain
rollout UUID, meaning the full-window SSH history manager must use styled raw
pane capture. Only this provider-confirmed branch transition may write the
evidence-gated `canonical-v3:` prefix and permit a transcript projection that
excludes the abandoned suffix; the prefix and transcript locator must name the
same rollout. Released `canonical:` and `canonical-v2:` markers fail back to
plain raw history on upgrade because rollout-shape heuristics could misclassify
ordinary Codex continuation or compaction.
The transcript locator alone is never authority to change scrolling format.
Direct local wheel input remains native tmux/provider scrolling, while Space or
context Preview remains the explicit formatted provider projection. This sends
no provider input, never resets or resizes the pane, never deletes tmux history,
never touches provider history, and never mutates a legacy-server session.

While that first generation is pending, Codex Projects and Sessions display an
explicit `Indexing…` state with indeterminate section counts. Generation zero
must never be rendered as an authoritative empty list, filtered no-match, or
temporary empty Running view. A failed tmux probe, a generation with transient
errors, an unavailable initial source, or clean metadata that has not exposed
the actively-written rollout yet retains the provisional entry and instance
recovery file for a later generation.

Cold parsing is accelerated by a versioned, private, atomic metadata cache
under the user cache directory. It is an optimization, never a published
generation or recovery authority: a new process still walks the complete tree,
stats every rollout, and accepts a cached visible, hidden, or filtered result
only when its relative path and nanosecond-mtime/size signature match. The
cache is scoped to a hash of the resolved Codex sessions root; malformed,
oversized, wrong-root, unsafe-permission, or unknown-schema data is ignored.
Only a complete traversal may replace it, and changed/transient files retain
the existing retry rules. Parser semantic changes must bump the cache schema.

A failed or incomplete tree walk retains the last known-good generation. A
transient per-file error retains that file's cached metadata, publishes the
otherwise coherent generation with a bounded warning, and retries later. A
partial failure with no usable snapshot is not published as successful empty
state. Shutdown signals the daemon and waits only for a bounded interval, since
filesystem IO cannot be cancelled portably; a late worker may not publish
after close.

Claude's `SessionCache` remains a separate source. Its UI path scans only the
selected project directory, caps cold parsing to the newest entries, and parses
only changed files. Claude's append-only JSONL path retains an accumulated
record-boundary state and reads only a newly appended complete suffix. Device,
inode, size, mtime, and a bounded hash checkpoint immediately before the
committed offset must all agree; replacement, truncation, same-size mutation,
or checkpoint drift discards the incremental state and performs a clean
read-only scan. A syntactically complete final record without a newline may be
shown but is not committed until its boundary arrives, preventing double
counting. Moving that bounded per-project source to another worker is not
required by the Codex whole-tree invariant, but any future worker must use the
same last-known-good generation rules.

`SessionMeta.message_count` is a provider-normalized logical conversation
count, not a raw JSONL-record count: exclude tool results and harness-injected
user context, and deduplicate provider records that share one assistant message
identity. `token_total` follows provider-reported usage. Codex token events are
cumulative, so the last valid total wins; Claude usage is summed once per
unique assistant message and includes reported input, output, cache-creation,
and cache-read tokens. The sidebar may compact these integers for display but
must retain the exact values in the immutable metadata snapshot.

## The agent workspace is independent of the sidebar mode

`AgentWorkspace` owns at most two `AgentSlot` objects: `primary` and
`secondary`. An agent slot owns every mutable fact about its outer display
pane: pane ID, attached background session, provider key, active session ID,
active project key, preview state, and preview restore target. Portable restart
state serializes only the stable provider/session/project subset of the active
slot; exact tmux display ownership remains instance-local.

The currently browsed sidebar mode and the providers displayed in agent slots
are independent. Switching the sidebar from Claude to Codex must not replace,
close, or reinterpret an already displayed Claude agent. Do not put display
pane fields back onto `App` as parallel scalars; the old `_right_pane_*`
properties exist only as compatibility shims backed by the primary slot.
An empty Projects or Sessions view must name the currently browsed provider and
offer its relevant new-project/session action; it must never retain content from
the previously browsed provider.

`m` and the Mode button open the same registry-backed picker. It selects a
provider explicitly and starts with the current mode selected when available.

`g` and the Search button open the same cross-agent session picker. Running
choices carry the exact in-memory binding from the registry. Saved choices
use the normal provider-specific resume path and its session lease checks.
Codex and Devin use their published index snapshots. Claude reads its recent
projects and starred sessions in a worker with a private cache. The picker
filters those results in memory. Exact titles precede phrase prefixes, word
starts, substrings, literal cross-field matches and fuzzy matches. Live,
starred and recent ordering breaks ties. Editing the query selects the top
match; asynchronous refresh retains the selected identity.

For a nonempty session query, `PromptScan` supplements this metadata with
user turns from all eligible rows in the current view, in picker order.
Skip rows already matched by metadata. After 120 ms of quiet, publish
progress and hits every 64 rows or about 80 ms, through an eight-batch
queue. Only the first 512 eligible sources can retain projections; the
remainder use identical matching without displacing hot entries. Keep up to
80 ranked rows and the full hit count, reserving the last slot if a late batch
would otherwise displace the selection. Cancel superseded queries, views and
snapshots; never apply results from a dismissed picker. Only a unique match on
provider ID and indexed session ID (including known Codex aliases) connects
history to a live choice. Text is neither identity nor launch authority.
The worker reads the listed transcript or Devin's local Preview source,
projects user messages only, and caches by source and file signature in
memory. JSONL reads keep head and tail within 8 MiB; Devin JSON must fit the
same limit and SQLite reads at most 400 messages for the selected ID.
Each projection keeps the opening and newest turns within 128 prompts and
16,384 characters, up to 4,096 per input. This is not an archival index.
Unavailable history leaves metadata searchable. Only the current modal and
scan can apply results, against the current query and view. Terms not covered
by literal metadata must occur literally in one input. Opening, latest and
older input matches rank after metadata. Pane filters and commands do not
search prompts.

F3 in Search shows a three-row peek into the same user-input projection.
Start at the matching turn, or the newest input if only metadata matched.
Reuse retained projections or perform one explicit background read without
evicting hot entries. Serialize reads per picker and discard superseded
requests. Navigation dismisses the peek and never starts a new peek read.
It does not sample live panes, open a workspace slot or change Space Preview.

The Running title shows the current CLI or
All as a scope button. Clicking it or pressing `a` while Running has focus
toggles the same invocation-local projection. Wheel input over the button
still scrolls Running. Opening a foreign Running entry leaves the browsing
mode intact, and running actions resolve provider information from the
selected entry.

Exact-owner local restart state serializes the layout, both slot contents,
Target pane, keyboard focus, preview rollback target, and any live collapsed
secondary agent. Restoration validates every agent against current discovery,
then rebuilds primary, layout, secondary, Target, and focus in that order. A
content failure degrades to the branded empty surface without falsely claiming
the old agent; an unusable split degrades to single while retaining a validated
secondary agent in Running. Portable restoration deliberately remains a single
stable Target display wish and never carries tmux identity or process authority.

For a wide exact-owner restart with saved visible content, Railmux may create
only its inert display panes at the final saved boundaries before Urwid paints
the first frame. Provider validation, swap/attach, and focus restoration remain
in the ordinary deferred recovery path. A failed prelayout is a no-op fallback;
if deferred recovery produces no content, it removes only those owned empty
panes and returns to the full-width sidebar. With no saved visible agent—or in
compact presentation—the initial surface remains the sidebar. The first
deferred restore reuses a successfully created skeleton and is queued without
an artificial settle delay; it must not repeat topology creation or skip any
provider, tmux-identity, swap, or index-generation validation.

Ask Railmux is an explicit auxiliary display, not a provider-session recovery
authority. Opening static Help performs no provider work. The Ask action
materializes installed user documentation under the per-user XDG data tree and
opens a stable, Railmux-namespaced tmux help session for the current provider.
That session is excluded from `_running`, provider Projects views, launch
correlation, and persisted workspace content; a soft restart therefore leaves
the Target empty until the user explicitly reconnects from Help. Replacing the
Target display must not stop or reinterpret its prior agent. Codex help must
disable YOLO, use a read-only sandbox, and disable transcript persistence;
Claude help must use its safe customization boundary and non-editing plan
permissions. Hard quit may kill only help-session names actually used by that
App instance.

Read-only support must also be interruption-free. Codex combines its OS-level
`read-only` sandbox with `approval=never`: reads auto-run, while attempted
writes or network actions fail instead of escalating. Claude exposes only the
built-in `Read`, `Glob`, and `Grep` tools and bypasses prompts inside that closed
tool set; it receives neither Bash nor mutation tools. The versioned helper
identity safely replaces an older live helper when this policy changes.

User layout preference is a separate versioned settings profile containing
only layout name and sidebar/primary proportions in thousandths. It never
stores pane, process, socket, session, or window identity. `Always` retains the
latest successful explicit geometry; `This time` is consumed only after one
successful application. A terminal that cannot satisfy the saved split uses
responsive defaults for that run and must not overwrite the good profile
unless the user subsequently establishes new geometry. Failed F8 transitions
similarly restore the prior active ratios and acquire no persistence authority.

## Agent display transports preserve one ownership model

The default `swap` transport moves the real agent pane into the display window.
The `nested` transport runs a tmux client in the outer display pane and remains
both an explicit compatibility choice and the automatic fallback whenever swap
cannot be proven safe. Both are provider-neutral and are selected behind
`AgentDisplayTransport`; attach, preview, close, delete, liveness, and teardown
must not bypass that boundary with a destructive `respawn-pane`, `kill-pane`,
or `kill-session`.

In swap mode `AgentSlot.pane_id` is the pane physically visible in that slot.
It is the placeholder while idle/previewing and the real provider pane while
displayed. `SwapState` owns the immutable real-pane/PID, home window,
placeholder, display window, outer session, keeper, slot, and transaction phase.
The same real pane may be owned by only one slot.

An intentional session kill is a display transaction, not a raw
`kill-session`: the transport first returns a swap-owned real pane home or
replaces a nested attach client, then respawns the retained outer pane with the
idle surface and clears only that slot's content state. The caller may remove
the Running entry only after the exact tmux identity is confirmed dead. A
failed kill therefore leaves a truthful empty display slot and a still-live
Running entry that can be reopened; it must not collapse an explicitly chosen
dual layout. Natural provider exit follows the same visible-layout invariant:
single layout returns to the full-width sidebar, while a dual layout rebuilds
the exited slot as the branded empty surface and keeps the other slot in place.
Tmux
`remain-on-exit` is diagnostic retention, not liveness: a server snapshot
excludes dead panes and dead-only sessions, and swap recovery kills a dead pane
only after its full immutable identity still matches. A failed targeted lookup
requires a separate server-wide snapshot proving absence before swap cleanup.
An abnormal exit can publish a numeric tmux status or signal without reading
the pane contents. A missing identity during lease revalidation remains
unprotected while the next refresh checks for exit. After one second of
uncertainty, report the local verification failure separately from a confirmed
lease conflict. Running and its lease
warning disappear before the subsequent status pass; provider histories are
not changed. This path is provider-neutral and covers normal Codex, Claude Code,
and shell-level exits on POSIX and managed Windows.

Confirmed deletion is split at that same ownership boundary. The Urwid thread
closes the confirmation, paints a durable bounded
`Deleting “session name”…` status-right message,
returns any displayed pane, and freezes the revalidated tmux identity plus the
provider-history targets into one immutable task. One worker performs the
blocking exact kill, up to ten seconds of writer-exit polling under the
deletion lease, and provider/filesystem cleanup. If all captured processes
exit within that window, the original confirmation covers cleanup. If the wait
expires, the worker keeps the history. The UI thread owns widgets, Running
state, and mutable indexes. A later Urwid refresh atomically consumes the
result, invalidates the appropriate provider
views, and replaces progress with the final success, partial-failure, or error
message. A second delete cannot start while that task or its unpublished result
exists. Routine status TTL expiry must not replace that deleting message before
result publication, though a fresh warning or error retains its short severity
hold.

A real swap-owned pane may temporarily outlive an in-memory `_running` entry.
Refresh may re-adopt it only when the displayed pane id, pane PID, display
window, swap owner, provider session name, and persisted binding all agree.
This recovery never infers ownership from a session name and never launches,
resumes, moves, or kills a process.

Before a real pane moves, a detached tmux session group shares the outer window.
This keeper adds no pane or PTY and prevents a direct kill of the original outer
session from destroying a displayed agent. Versioned, slot-specific tmux window
user options record every transaction. Startup recovery may move only exact
marked identities; it must never infer ownership from a `cc-*`, `cx-*`, pane
title, or session-name resemblance.
Remote-display controller validation is scoped through the immutable outer
session and its pane list. A shared pane formatted directly may legitimately
name the keeper session, so pane-targeted `#{session_id}` is not an ownership
authority. The outer snapshot must still contain exactly one live controller
and one consistent controller marker; ambiguity or foreign membership fails
closed without deleting the keeper or provider pane.

Every swap is validate -> mark prepared -> move -> verify -> mark displayed.
Return is mark returning -> move home -> verify -> clear. A failed post-move
rollback retains its marker and keeper and forbids destructive fallback. An
external attached client, unsupported topology, incomplete identity, old tmux,
or unowned outer session uses nested display. Controlled preview, close, soft
quit, hard quit, and delete return the real pane before replacing a display
placeholder or killing its home session.

Switching one already displayed exact swap target to another may batch those
same phases on tmux 3.1 or newer. One server-wide snapshot must contain the
session, pane, window, client-count, keeper, and marker identities used by the
decision; the old pane is journaled and verified at home before a guarded
marker handoff can move the new pane, and the new pane is verified before its
marker becomes `displayed`. Each move queues its readback in the same tmux
client. If the result is lost or malformed, only the read is retried.
Guarded mutation compares the still-current
transaction IDs and never clears a concurrently replaced marker. A changed
target topology falls back only after the old provider is proven safe at home;
an ambiguous post-move state retains recovery metadata and fails closed. Older
tmux retains the established stepwise transaction. This batching changes
client-process count, not ownership or recovery authority.

Before a controlled return or compact parking swap, Railmux best-effort sizes
the detached home window from the visible real pane. The home currently owns
only an inert placeholder, so this preserves the provider's last visible PTY
geometry while it continues in the background and prevents a narrow block of
background output from appearing when the pane is displayed again. Sizing
failure is presentation-only and cannot weaken or abort the identity-pinned
return transaction; an independently attached session is never resized.

Nested display clears `TMUX` to avoid tmux's nested-client guard, so its attach
argv must retain the exact inherited server as `tmux -S <socket>`; a plain
`tmux attach-session` would silently fall through to the user's default server.
The inherited socket/PID is revalidated before the display pane is created.
After `respawn-pane` reports success, the child must also remain alive through
a short startup settle before the slot model commits focus or agent ownership.

Pane movement preserves each window's active pane (`swap-pane -d`). Only an
explicit user-intent path may select the agent display, so a single-click
preview or attach cannot undo the mouse-selected sidebar focus as a side effect
of returning or displaying a real pane.

Soft quit may release UI-only resources and return displayed panes home, but it
must branch before the detached-session kill loop. Hard-quit destruction must
remain below that explicit decision and behind two confirmation boundaries, so
one accidental Enter cannot kill live agents and adding teardown work cannot
silently turn a soft restart into loss of live agents. The second boundary
retains `y`/Enter as confirmation and returns `n`/`Esc` to the first choice.

User-requested exit paints a non-interactive progress surface before any
synchronous pane/session cleanup. Core cleanup runs while Urwid still owns the
sidebar, so the sidebar cannot disappear while the agent pane remains alive.
Core and outer-session phases are separately idempotent: the visible path may
complete core cleanup, while `run()`'s `finally` retries an interrupted phase
and performs only the remaining outer-session cleanup.

The swap floor is tmux 2.7. tmux 2.7 and 2.8 lack `resize-window`, so
their native swap geometry may reflow a long inline transcript. This is a
performance/visual limitation, not permission to alter provider history or
alternate-screen behavior. Full evidence and remaining gates are in
`docs/DENESTED_AGENT_PANE.md`.

## Dual-agent interaction target

The first version should remain bounded to two slots and preserve all existing
single-pane behavior:

### Focus and target terminology

These are separate state axes and their names are a durable product contract:

- **Focused pane / 焦点窗格** is the pane currently receiving keyboard input.
  When the sidebar is focused, neither agent pane is the Focused pane.
- **Target pane / 目标窗格** is the remembered agent pane where actions started
  from the sidebar take effect. Preview, open, running-session switching, F9,
  terminal placement, status, and attention routing all use it.
- While an agent pane is focused it is also the Target pane. Moving focus back
  to the sidebar clears agent focus but does not change the Target pane.
- `AgentWorkspace.target_slot_key`, `AgentWorkspace.target`, and `set_target()`
  are the model names; code and documentation must not use “active” to mean the
  remembered sidebar action target. The previously released `active_slot_key`,
  `active`, and `activate()` names remain thin compatibility views only.
- `AgentWorkspace` remains the Target authority. App-level Target transitions
  project its current outer pane ID into `@railmux_target_pane` solely for the
  managed `Ctrl-B Tab` binding; tmux pane history and the projection never
  become independent sources of Target state.

User-facing English should say **Target pane** and Chinese documentation should
say **目标窗格**. The compact status UI uses a workspace map rather than text:
`▣` means single; `◧`/`◨` mean side-by-side with P1/P2 targeted; `⬒`/`⬓` mean
stacked with P1/P2 targeted. Do not substitute “active pane / 活动窗格”,
“selected pane / 选中窗格”, or “last pane / 上一个窗格”: each conflates target
routing with focus, selection, or history.

- F8 creates an inert secondary slot before any session is chosen and advances
  through the layout cycle by selecting the next orientation that meets the
  minimum size. An unavailable side-by-side or stacked layout is skipped. If
  neither split fits when starting from single, F8 keeps single-pane layout and
  reports the size limit.
- Single-click and Enter on a running row attach its real provider pane;
  stopped-row click still opens history. `␣` and context Preview always open
  read-only canonical history, including for a running row. Wheel input over a
  displayed live agent never enters that viewer: POSIX/WSL direct Railmux
  preserves tmux/provider-native scrolling, while native Windows and
  `railmux ssh` keep exclusive ownership through the shared bounded per-pane
  history layer. Explicit Preview returns the real
  pane home first and normal viewer exit signals the controller to restore that
  exact live agent. The bounded formatter completes into an anonymous,
  seekable temporary file before `less +G` starts, so Preview paints one final
  bottom page instead of exposing incremental pipe output; the derivative is
  never a reusable cache and closes with the pager. Every action path uses the
  Target pane remembered from tmux focus. A confirmed live Codex rewind
  invalidates the same pane's SSH cache generation before its child rollout
  continues drawing.
- Cycling back to single removes only the outer secondary pane, remembers its
  exact instance-local tmux target, and never kills the detached agent session.
- The same background tmux session should not be attached in both slots.
- Layout names are `stacked` and `side-by-side`, avoiding ambiguous
  horizontal/vertical terminology.
- F8 is the only operation that changes the user's logical layout preference.
  A resize may temporarily project an undersized dual layout as Sidebar plus
  its current Target agent; the other agent returns home without being killed.
  The exact slot identities, focus, orientation, and proportions must return
  when both panes fit again. Entering compact presentation retains both outer
  page positions, but only the visible A1/A2 page contains its real swap-owned
  provider pane. Hidden providers are transactionally parked in their detached
  home windows while inert placeholders retain stable tmux targets for `R`,
  `A1`, and `A2`; switching pages zooms the target placeholder before swapping
  its provider back. This prevents tmux from narrowing a hidden provider PTY
  and permanently recording half-width cursor-addressed output. A bounded
  `railmux ssh` controller handshake performs that parking before the helper's
  compact `TIOCSWINSZ`; missing, nested, busy, or older controllers fail open
  to the established resize path and never stop or restart an agent. Compact
  size validation uses the outer zoomed viewport rather than a placeholder's
  hidden split rectangle; valid 40x12-or-larger compact geometry is not judged
  against the desktop pane recommendation. Compact changes presentation,
  never the logical layout. Compact status-page clicks signal the controller
  without first selecting a hidden placeholder; the controller parks the old
  provider, establishes the target page, resumes its provider, and verifies
  the final full-window zoom before committing the new page. Returning wide
  reapplies the pre-compact proportions (or safe 20% sidebar and 50/50 agent
  defaults) rather than retaining the zoomed page's tmux reflow. Single-agent layout assigns
  about 30% of the outer width to the sidebar; either dual layout assigns about
  20%, clamped to at least 30 columns. Ratio changes are best-effort and must
  not make layout creation or recovery fail. Subsequent wide-window resizes
  must reapply both affected proportional dividers: the sidebar on width
  changes and the two-agent divider on its layout axis. Tmux's retained
  absolute cell width or height is never new ratio authority.
- A saved proportional profile may override those responsive ratios after pane
  topology exists. It is applied after exact workspace restoration, and only a
  successful explicit F8/divider operation may become newer preference
  authority. `[` and `]` resize the sidebar pane directly and never address an
  agent pane directionally; after either key, a dual layout assigns each agent
  half of the remaining region.
- A fresh wide restart with a restorable dual workspace creates both inert
  display slots, the final sidebar width, and the saved/default inner ratio in
  one tmux command queue before attaching either agent. This is a repaint
  optimization only: validation, swap ownership, fallback, and agent-session
  lifecycle remain unchanged. If exact geometry cannot be established, restore
  falls back to the ordinary incremental path.
- Narrow screens should prefer stacked panes because three side-by-side columns
  make agent TUIs unusably narrow.
- Railmux globally routes `F8` to the sidebar controller and cycles
  single → side-by-side → stacked even while an agent owns keyboard focus.
  `F9` similarly reaches the controller and uses the Target pane resolved
  from real tmux focus.
- A crash-safe managed prefix-table `Ctrl-B Tab` binding toggles directly
  between the sidebar controller and the projected Target pane. It must gate
  on the Railmux window before inspecting pane IDs, preserve any prior prefix
  Tab behavior elsewhere, no-op when no Target pane exists, and restore only
  bindings/options still owned by its transaction. Arrow navigation remains
  spatial and is never reinterpreted as a Target-preserving shortcut. An
  existing repeatable or annotated prefix-Tab binding cannot be wrapped
  faithfully by one server-global conditional binding, so Railmux leaves it
  untouched, reports the unavailable toggle, and keeps F8/F9 forwarding active.
- Each projected agent pane must be at least 50x12. Side-by-side is preferred
  only when both projected panes reach 80x20; otherwise the best valid layout
  wins, with stacked breaking a tie.
- While an agent owns keyboard focus, native tmux borders show it in bright
  green. A side-by-side agent focus also enables inward border arrows so the
  shared Pane 1 / Pane 2 edge identifies its owner; arrows are omitted on tmux
  versions before 3.3. When Railmux regains focus, arrows are removed and all
  agent borders become gray. The status brand's one-cell workspace map remains
  visible across focus changes. Its filled half shows where sidebar actions open.
  A single layout uses `▣` because P1 is the only possible target. While
  side-by-side Pane 1 has keyboard focus, the
  hint bar includes `C-b → Pane 2`; Pane 2 shows `C-b ← Pane 1`. Direct P1/P2
  focus changes refresh that hint with the workspace map and briefly confirm
  `Agent Pane 1 focused` or `Agent Pane 2 focused`. Teardown restores the exact
  inherited or explicit `pane-border-indicators` window option. Border
  colours and indicators form one applied state: if either tmux update fails,
  the periodic refresh retries both until the visible focus state converges.
  Hint-bar directions follow geometry: left/right names side-by-side neighbors,
  up/down names stacked neighbors, and `Ctrl-B Tab` always names the direct
  Sidebar/Target route.

Attach/resume, replacement, display-transport ownership, duplicate prevention,
close/rotate, per-pane size checks, preview/restore, terminal placement,
liveness, status/attention targeting, scrolling, F9, persistence selection, and
teardown operate on explicit slots. Direct agent focus is resolved from tmux's
active pane while the sidebar is unfocused and from `pane_last` when focus
returns. A direct P1/P2 focus change must repaint the workspace map when that
resolution changes the Target pane; it must not wait for sidebar focus to
return. Terminal `focus in`/`focus out` reports are advisory because hosts may
deliver them after a programmatic pane transition; both event handling and the
normal refresh converge on tmux's actual active pane. Preview/open actions use
that Target pane; the primary compatibility entry points remain only for
established single-pane integrations.

If secondary disappears, restore its live target into the same orientation or
collapse truthfully to single. If primary disappears while secondary survives,
return secondary home before rebuilding primary or promoting the survivor; do
not relabel slot-specific swap ownership in memory. A recovery ambiguity must
leave the agent in Running rather than destroy a pane. Soft restart persists the
full exact-owner workspace after bounded field validation; shared portable state
continues to restore only one stable display wish into primary. When exact
restart state says an agent owned keyboard focus, the first sidebar frame
suppresses its temporary focused-row decoration until the target pane restore
settles; a failed restore reveals the real sidebar focus instead of retaining a
false inactive state.

## Global bindings preserve user tmux configuration

F8/F9 are root-table bindings, so Railmux manages them as a server-wide,
crash-safe transaction rather than unconditionally overwriting and unbinding
them. The wrapper is shared by every Railmux instance on the server and reads a
window-local `@railmux_controller_pane` option at keypress time. It forwards
only inside a Railmux window; elsewhere it replays the exact captured command,
or sends the function key through when it was originally unbound. Each owner
sets and conditionally clears only its own controller option. The final live
owner restores each original binding only while that key still carries the
transaction marker, so a user tmux configuration reload takes precedence.
Dead owners and interrupted installs are repaired by the next instance under a
non-blocking, server-keyed runtime lock.

`MouseDown3Pane` shares that controller-scoped transaction. Inside a Railmux
window, the mouse-aware controller pane is selected by pointer location before
the event is forwarded, matching tmux's stock left-click routing and allowing
an unfocused sidebar to receive its context-menu click. The same wrapper
consumes right-click over sibling agent panes instead of flashing tmux's
unrelated stock pane menu. Other windows replay the exact prior right-click
command. Teardown restores it only while Railmux's marker still owns the
binding, so a user configuration reload remains newer authority.

On tmux 3.4+, `MouseDown1Status` is part of the same lease. Closed user ranges
route compact `R`/`1`/`2` controls to exact pane IDs and route Mode, Layout,
and status-copy actions to private F5/F7/F6 inputs on the controller. The
private keys are handled before modal dispatch, so a click cannot type `m` into
an active editor or mutate layout behind a dialog. Mode opens the same
picker as the button bar. When the status click comes from an agent pane,
Railmux first focuses the sidebar through its compact-page or wide-pane
focus route. The `m` shortcut still cycles the available modes. Status-copy
acknowledgement temporarily replaces only status-right with its own success
colour, then restores the exact copied tip/info/warning/error; it does not
mutate the copied source. Older tmux keeps
the same display and keyboard shortcuts without installing mouse ranges.

On tmux 3.0+, the lease may also own the stock-only `MouseDown1Pane` Termux
wrapper described above. Its backup is made durable before installation, a
v7 lease upgrades in place to v8, multiple Railmux owners share one wrapper,
and final teardown restores the original only while the exact marker remains.
A user configuration reload or any pre-existing custom left-click binding wins.

The same shared lease owns one indexed `pane-mode-changed` hook on tmux 3.0+.
In a dual-agent layout, entering copy-mode through ordinary mouse selection or
`Ctrl-B [` freezes only the sibling agent pane's display by putting it in
copy-mode; the provider process and PTY continue and buffered output appears
when selection ends. The sidebar is never a freeze target. Pane-local markers
carry an exact controller-and-slot selection key, the sibling pane ID, and the
key that owns an automatic freeze. Hook recursion is ignored, a pane already in
user-controlled copy-mode is never claimed, and cleanup cancels only a freeze
whose exact marker is still owned. Nested transport projects the same key onto
both its visible outer attach pane and inner provider pane; swap transport
projects only the physically visible real pane. Layout changes and teardown
release markers before moving panes, while periodic reconciliation heals a
missed hook after interruption. tmux 2.7-2.9 keeps its existing selection
behavior because configurable hooks and pane-local options are unavailable.

The `railmux ssh` client and the supported native-Windows semantic PTY client
own the same mouse boundary before input reaches tmux. A plain left press over
a known agent route begins a
local click candidate. If it is released without motion, the original
press/release pair is replayed in order so pane focus, preview, and double-click
semantics remain authoritative remotely. Once motion is reported, the local
client pins the gesture to that one pane and immutable visible-row snapshot,
clamps it at the pane border, paints a reverse-video selection, and copies the
selected UTF-8 text to the initiating machine on release. The highlight clears
after a short acknowledgement interval so immutable captured text cannot cover
subsequent live output indefinitely. Its local copy acknowledgement temporarily
replaces only status-right, retains the captured status background, and never
erases the Railmux/mode/layout controls in status-left. Native clipboard writers
are preferred, with bounded OSC 52 as fallback. The first version is
deliberately physical-line and visible-viewport only: it does not autoscroll,
join application soft wraps, or cross pane borders. Keyboard input, resize,
reconnect, and changed route geometry invalidate the local selection.

Native Windows additionally pins every observed left-button gesture from press
through release to one owner: local selection, explicit tmux passthrough, or a
fail-closed suppression during an unstable physical presentation. A dropped
press or invalidated route can therefore never leak a later orphan drag into
tmux copy-mode. An already captured selection retains its immutable visible
snapshot while a newer frame is queued.

This client-owned drag never reaches tmux, so stock `MouseDrag1Pane` cannot
enter copy-mode accidentally. Non-left sidebar and status gestures are still
forwarded, terminal-native selection overrides never enter the client, and the
opaque keyboard sequence `Ctrl-B [` remains the explicit copy-mode path.

A semantic hover candidate may be highlighted in either visible agent route,
but only a clean click in the already-focused agent route may become a
client-owned semantic open. Bounded visible `http://` and `https://` tokens
are opened locally and never sent to a shell. Native Windows delegates these
tokens to the registered HTTP(S) protocol handler; Explorer is reserved for
validated filesystem paths because its command-line parser can misclassify a
valid URL query as a path. A bounded POSIX or Windows path
is resolved against the exact visible pane. Over `railmux ssh`, it sends a typed
protocol request containing only the visible pane ID and raw token; native
Windows uses the same server-side pane/path authority locally. Besides terminal
soft wraps, the recognizer can join a bounded path-only continuation that Codex
or Claude rendered as a real indented newline, plus a URL or path split across
Codex's explicit `Ran` / `│` command decoration; every physical fragment
remains a separate highlight segment. This prevents an existing directory at
the end of the first row from winning over the intended file on the next row.
It does not join adjacent list items, indented prose, or undecorated command
output.
Provider-declared OSC 8 HTTP(S) links take precedence over those visible-text
heuristics. The shared terminal model validates and stores the bounded target
on its screen cells, and independently paintable rows reopen and close the
link around each visible fragment. Native Windows, SSH live frames, and SSH
history therefore keep an exact destination even when a narrow table wraps
the label into fragments which are not URLs by themselves. Unsupported
schemes, malformed targets, control bytes, and overlong targets are discarded;
ordinary visible-text recognition remains the compatibility fallback.
The server accepts only a currently visible, non-controller agent pane, resolves
the correct provider pane's current working directory (including
identity-validated nested transport), and returns only a readable absolute
path plus file/directory/other classification. It never opens or mutates the
path.
The local launcher constructs an argv-only SSH invocation without `shell=True`;
supported text files, including HTML, use remote Vim, and all other cases enter
the containing directory. Unsupported local terminal launchers copy the
shell-quoted command instead. Clean clicks in an unfocused agent continue to
mean focus, and drags continue to mean selection, so semantic recognition
cannot replace either established gesture.

Protocol v17 separates remote path validation from the requested destination.
Native Windows follows the same two-phase validation locally. The
first response includes the remote workspace's Ask/Inside/Separate policy; an
Inside or Separate choice is returned in a bounded typed request and the
server revalidates pane identity, current working directory, path type, and
access before taking action. A persistent choice updates only the shared
`config.toml`. The canonical preference is `interaction.path_open`; the
released `ssh.path_open` key is accepted as an upgrade alias but is not written.
The action itself runs through one serialized worker rather than the attached
PTY/display loop. Local Windows therefore continues draining its tmux PTY, and
the SSH helper continues framing provider output and input, while split/swap,
shell readiness, or configuration I/O is pending. A second action fails busy;
it is never queued behind stale pane/path identity. Completion is correlated
to the exact request before any local external opener runs.

Inside-Railmux tools are session-scoped tmux processes, with at most one shell
and one Vim viewer for each agent slot. Pane ID, pane PID, session ID, and
window ID are recorded together. The inactive process is kept in a
Railmux-marked private parking session and swapped into the outer layout only
after those identities revalidate. Layout rebuilds park visible tools first;
failed identity or swap checks stop the transition rather than killing or
guessing at a pane. A viewer opened before any explicit terminal does not
manufacture a hidden shell: quitting that Vim returns to the owning agent,
whereas quitting a viewer after a shell exists restores that shell. Tool
splits remain orthogonal to the outer dual-agent layout: side-by-side agent
columns place tools below, while stacked agent rows place tools on the right.
F9 zooms the focused tool when one owns focus, otherwise it retains the Target
agent behavior. Tool panes carry a pane-local marker so the SSH history and
semantic-click router can exclude them without extra polling subprocesses.
That marker also lets the outer UI reconcile tmux's actual active pane: a tool
is a distinct focus target, so inactive borders are gray and only the active
tool/agent side uses the green active-border style. Reconciliation reports the
visibility it already proved while repairing the tool layout; border state
does not add a second tmux polling path.
An MSYS2 managed shell exports the standard `CHERE_INVOKING=1` contract before
entering its login shell so `/etc/profile` cannot reset a validated drive or
POSIX path to home. Railmux then requires two stable observations of the
requested `pane_current_path` before publishing a fresh shell. A pre-existing
shell is reused only when it is already in that directory; Railmux never sends
an implicit `cd` into a terminal that may contain unsubmitted input or a live
command.
Pane-local user options require tmux 3.0, so tmux 2.7/2.8 retain the core
workspace but fail closed with an explicit warning instead of creating an
unidentifiable managed terminal or Vim pane. For the same reason, nested
transport cannot publish its per-pane SSH history source on those versions;
swap-backed agent history remains available.

Vertical wheel input also fails closed while agent geometry is unknown
and on the one-cell tmux border around a known agent; losing one transitional
wheel tick is preferable to leaking stock `WheelUpPane`, entering copy-mode,
and activating sibling selection isolation. An authoritative empty route set
still forwards Help/modal and sidebar scrolling. This is client-side input
policy and does not mutate shared remote tmux bindings used by ordinary
attached terminals.

tmux routes wheel events by pointer location rather than keyboard focus. Each
sidebar pane therefore consumes buttons 4/5 at its outer widget boundary and
routes them to its own `ListBox`, including events over titles, borders,
dividers, and pinned action rows.

For tmux to deliver both directions to Urwid, Railmux temporarily wraps the
server-global root `WheelUpPane` and `WheelDownPane` bindings. This is allowed
only on tmux 2.7+ when the root bindings match stock behavior; a custom binding
disables forwarding without mutation. Stock-command recognition accepts both
the `send -M` spelling emitted by tmux 3.2 and the canonical `send-keys -M`
spelling emitted by newer releases. All Railmux panes on one tmux server
share a versioned transaction in the private runtime directory, keyed by the
server lifetime and owned by immutable pane IDs. The final live owner restores
only per-key wrappers still carrying its random marker, so a user configuration
reload always wins. A later instance may prune dead owners and repair or remove
an interrupted transaction, but must never infer ownership from command shape
alone.

Copy-mode coalescing follows the same user-configuration rule. Its helper keeps
the exact currently displayed pane target, including a real pane moved by the
swap transport, and must reuse that target if the helper is recreated. On
teardown, restore each copy-mode wheel binding independently only while it
still targets that exact helper pane; a binding changed by the user is newer
authority and must remain untouched.

## Size and attach invariants

The current single-pane layout recommends at least 120x30 cells and treats
anything below 80x20 as critically cramped. Size warnings must never trap a
remote user or disable resize/quit controls. "Outer size" means the containing
tmux window, not Urwid's TTY size: after a split the latter is only the narrow
sidebar. Read the window size at startup and on terminal resize events rather
than polling tmux every second.

A managed window shared by multiple attached terminals uses tmux
`window-size=smallest` (tmux before 2.9 already has equivalent behavior). This
prevents activity-driven geometry jumps and clipped small clients, but it does
not provide per-client focus, layout, proportions, or dimensions: one tmux
window has one compositor geometry. Sidebar-originated Detach must refuse an
ambiguous multi-client target and direct the user to native `Ctrl-B d`.
Every attached terminal views the same Railmux UI process, so Soft Quit ends
that UI for all views while preserving detached agent sessions. Native
`detach-client -a`, issued by the client to retain, is the non-destructive
exclusive-view operation; it is not part of Soft Quit teardown.
The first quit chooser exposes filled mouse targets for hard quit, Soft Quit,
and cancel on both direct and SSH displays. Its hard-quit target only opens the
second warning; the final destructive action remains keyboard-only and still
requires `y` or Enter.
Modern tmux receives a small bounded retry budget before failure to set this
policy aborts the new attach; an unverified shared-size policy must not silently
degrade to activity-sensitive geometry.

Each agent display pane independently recommends 80x20 and treats anything
below 50x12 as critically cramped. Check it after attach, explicit divider
movement, and terminal-size transitions; do not poll tmux for dimensions every
second when the outer size is unchanged.

Modal overlays must remain inside the current sidebar pane after responsive
scaling. Long editable or read-only content scrolls within the modal while its
action legend remains visible; confirmation heights continue to derive from
wrapped content and clamp to the available terminal rows.

Idle tips are reserved for valuable behavior that is not already obvious from
the visible Hint Bar, Button Bar, or current screen. Every tip must be concise,
actionable, and true in every context where it can appear. Redundant shortcut
reminders, marketing copy, and facts already exposed by the UI do not belong in
the rotating pool. Persistent but otherwise hidden state, recovery paths, and
cross-pane consequences are appropriate tip material.

### Upgrade highlights

The interactive launcher shows bundled English highlights for the latest two
product versions before attaching to the workspace. POSIX and managed Windows
use the same launcher. The SSH client shows the same local summary before
connecting, outside the display and reconnect timers. Headless helpers, Help,
and version commands never consume this acknowledgement.

The local `launch-version` file stores the highest version reached or
acknowledged. A new installation records its version and opens directly.
Older installations without a version marker can be recognized through an
existing workspace, persisted sidebar state, or an older SSH client diagnostic.
An upgrade records its version on Enter or Esc. A non-blocking lock prevents
two simultaneous launchers from presenting the same update. Failed state or
terminal access leaves the workspace available.

Detached agent sessions commonly begin at 80x24. Before attaching a nested
tmux client, create/identify the outer display pane, read its exact dimensions,
and best-effort resize the inner session window to match. This ordering avoids
an attach-time resize that can make Codex visibly replay or reflow long history.
Failure to pre-size is non-fatal: attach must retain its previous fallback.
Never pre-size a session that already has another attached client, because that
would resize an independently viewed workspace.

## Focus colour semantics

Grass green (`#5FAF00`, with an automatically downsampled terminal fallback)
means keyboard/pane focus: bright on pane chrome and deep behind the current
cursor row. Give pane bodies an explicit neutral attribute so the outer focus
map cannot colour ordinary text. A persistent right-pane target uses slate,
live tmux rows use grass-green bold titles, and green/yellow/red agent status
dots retain their colours on normal, cursor, and target backgrounds. Stopped
sessions use a neutral hollow marker instead of a stale lifecycle colour.

With exactly two outer tmux panes, tmux intentionally assigns the active-border
colour to only half of their shared divider. The single-agent layout therefore
sets active and inactive border styles to the same green while the agent is
focused, producing one continuous line, and sets both gray for the sidebar.
In a dual-agent layout, inactive borders stay gray and the active border turns
green. Stacked panes use the resulting horizontal divider and matching left
segment directly. Side-by-side Pane 1 necessarily colours both adjacent shared
borders, so tmux 3.3+ adds arrows pointing inward at the exact active pane.
When the sidebar owns focus, arrows are removed, every dual-agent border is
gray, and the status brand's filled layout glyph names the remembered target.
Glyph and colour changes must preserve that distinction between keyboard focus
and the remembered Target pane across supported tmux/terminal combinations.

## Liveness, activity, and attention are separate axes

Running and the cross-agent search snapshot share a derived task view.
Checking takes precedence during recovery. Active work (including a retry)
remains Working. Blocked tasks and terminal attention outcomes go to Needs
you. Only a normal unseen completion is Unread. The remainder is Idle.
These views partition the live entries. They do not confer process authority.
The Running status menu counts after provider scope and text filtering.
It applies the status filter last and keeps the existing row callbacks.
Status refreshes continue while Running has focus, but the periodic recency
sort waits until focus leaves. A failed display transaction never marks its
intended destination read.

Detached tmux/process ownership determines whether a session is running.
Provider lifecycle records determine conversational activity (`idle`, `busy`,
or `blocked`). An optional attention value records the last actionable terminal
outcome without changing either of those facts. Provider errors and aborts must
never prune a live registry entry or reuse the red blocked dot.

For Codex rollouts with lifecycle events, only `task_complete`, `turn_aborted`,
or `thread_rolled_back` ends an active turn; intermediate assistant messages and
tool results remain busy. Older rollouts without lifecycle records fall back to
the last user/assistant message. Codex does not persist a reliable approval-wait
signal, so an unclassified pending tool becomes blocked after two minutes
without a rollout update. An empty-input `write_stdin` poll for a terminal
confirmed running by a matching tool response stays busy for its requested
wait, up to five minutes. A finished or unconfirmed terminal, a write that
sends input, or a concurrent unclassified tool uses the ordinary threshold.
The index remembers the wait in its cache so age changes need no rollout read.
For a locally running Codex session whose own pending tool has aged to blocked,
the UI also checks the live pane for a timed, interruptible background-terminal
wait above the composer. This covers code-mode calls that wrap terminal polls.
The result follows display swaps and expires after two seconds. Missing or
ambiguous frames preserve the rollout status.

On procfs systems, a live Codex process may keep working in background threads
after its parent rollout emits `task_complete`. Exact rollout-file descriptors
held by the real pane process tree associate those threads with the parent
Running entry; any busy associated rollout keeps the aggregate session busy,
and an associated blocked rollout applies only when no sibling is busy. This
correlation must follow a pane moved by the swap transport and must never infer
ownership from cwd, title, or rollout recency. Where procfs is unavailable or
the probe fails, the parent rollout remains the status authority.

New-session placeholder resolution follows that same swap-aware real-pane
identity. On actual Linux, rollout-FD correlation is authoritative when
available; MSYS2's projected procfs is deliberately non-authoritative for a
native Windows provider and uses the fenced single-new-candidate fallback.
Codex app-server releases that do not retain a rollout file descriptor may
leave that identity deliberately unresolved.  Running may still replace the
stale ``(new)`` *display label* from the exact owned pane's bounded,
workspace-qualified terminal title.  That hint never promotes a UUID, changes
running-session membership, or grants Resume/Delete authority.
Once the exact rollout becomes visible in the pinned index
generation, its title, provider status, attention, and activity timestamp are
promoted to Running together and that one-time identity transition may bypass
the ordinary reorder throttle. Promotion retains the current Projects-pane
object by normalized cwd rather than importing a provider metadata key, so the
selected project and its Sessions snapshot cannot disappear for one refresh.
A Sessions row must not appear stopped merely because the named home session
currently contains the swap placeholder.

Subagent rollouts remain filtered from visible session lists, but the Codex
index worker publishes their UUID-to-status values in the same immutable
generation as visible metadata. The UI therefore performs only snapshot
lookups after process correlation; it never parses rollout JSONL on the Urwid
thread. Process-tree/fd correlation is cached briefly by tmux name and real
pane identity so normal status refreshes do not repeatedly walk procfs.

Attention summaries come only from dedicated provider error/lifecycle fields and
must be short and sanitized. Never classify an error from user prompts,
assistant messages, tool output, or titles. A newer turn start and a newer
successful turn clear stale attention. User interrupts and explicit rollbacks
are not provider failures.

Current observed Codex rollouts do not persist a reliable capacity or rate-limit
reason. Such lifecycle errors remain generic unless a dedicated provider field
supplies a safe category; message text must never be used to guess one.

Running-pane filtering is a view over the live registry, never a mutation of
that registry. The pane retains the complete provider-scoped entry snapshot,
keys focus and callbacks by exact tmux session name, and performs fuzzy/project
matching only against indexed display metadata. Filter edits therefore cannot
hide a session from liveness management or trigger transcript I/O.
