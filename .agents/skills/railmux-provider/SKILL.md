---
name: railmux-provider
description: Guides Railmux CLI provider integration. Use when adding or enabling a new coding agent, porting an adapter, or changing discovery, new/resume, live identity, deletion, history, or prompt mouse behavior for a provider.
---

# Integrate a Railmux CLI provider

Read `AGENTS.md`, then use `docs/CODE_MAP.md` and `docs/README.md` to locate
the relevant contracts. Start a coverage table from **Adding another provider**
in `docs/SUPPORT_MATRIX.md`. For each applicable P/W/S capability record the
direct and SSH behavior, evidence, and any unsupported or unverified case.
Do not infer feature parity from a working launch command.

## Establish the CLI contract

1. Record the tested CLI version and inspect its help. Verify executable
   discovery, overrides, authentication prerequisites, launch arguments,
   workspace selection and exact resume syntax. Avoid shell interpolation.
2. Use an isolated provider home, project and private tmux socket. Use only
   disposable conversations for mutation tests. Never reuse a user's live
   pane or credentials as a fixture. Sanitize recorded data before committing.
3. Compare a fresh chat, an answered chat, a resumed chat, and a **normally
   exited** chat. Inventory metadata, database sidecars, prompt history,
   transcripts, children, provider-generated IDs, and which data is authoritative
   for resume. Identify any distinction between local CLI, editor and cloud.
4. Keep launch and action capabilities in `modes.py` and `provider_adapter.py`.
   Use the common lifecycle, display and lease paths. Mark unsupported actions
   explicitly in the UI, including keyboard shortcuts and context menus.

## Prove the lifecycle

- **New:** launch two conversations in one directory, send their first turns
  in reverse order, and refresh the index asynchronously. Verify `(new)` turns
  into the right title, the right Sessions row turns live, and Running retains
  the binding across renames. Prefer a provider-allocated ID before launch.
  Test missing cwd, redirected homes, restricted procfs, and a child tool
  reading another chat. Titles, timestamps and SQLite sidecars are not proof.
- **Resume:** save a distinct marker in each disposable chat. Stop one, resume
  it by exact ID, confirm the previous turn, send another, and verify the same
  store advances. Repeat for externally created chats. Opening a live row must
  focus its pane without creating another writer. Test lease conflicts.
- **Recovery:** test detach/reattach, soft quit before and after the first
  answer, an interrupted launch, swapped panes, mixed providers and two slots.
  Ambiguous ownership must remain unresolved. Validate live colour, activity,
  blocked and unread transitions independently from attention and selection.
- **Stop vs delete:** exercise normal exit, `k`, Running `d`, Sessions `d`,
  right-click and cancellation. Confirm the exact data removed and retained.
  Recheck immutable identity and lease after confirmation; reject a changed
  store, unknown files, links, duplicate IDs, open writers, and a chat reopened
  during confirmation. A stale scan must not resurrect a deleted row.
- **History and editor:** distinguish Preview from live wheel/Page scrolling
  and Local/Native policies. Test actual terminal frames for native mouse
  reporting, hidden hardware cursor vs software caret, prompt clicks in both
  directions, wide text, wraps, empty prompts, pasted chips and selection.
  Verify edits land where clicked, not just that arrows were generated.
  Check unfocused panes, links, drag-copy, frozen history, resize, reconnect
  and input during output backpressure. Never synthesize input on ambiguity.

## Close the loop

Add a positive and preservation case for each fix. Run focused tests, then
`RAILMUX_RUN_TMUX_INTEGRATION=1 python -m pytest -q` and the checks in
`CONTRIBUTING.md`. Update the support matrix, architecture, user controls,
changelog and relevant demo material. Report the exact tested CLI/platform,
which end-to-end checks ran and which remain manual. If real CLI validation
is unavailable, label it unverified rather than claiming full support.
