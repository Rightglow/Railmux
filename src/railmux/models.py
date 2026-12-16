"""Plain dataclasses passed between modules."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class AttentionCategory(str, Enum):
    """Stable, provider-derived outcomes that may need user attention."""

    ABORTED = "aborted"
    UNKNOWN_ERROR = "unknown_error"


@dataclass(frozen=True)
class AttentionState:
    """Last actionable conversational outcome, independent of liveness/status."""

    category: AttentionCategory
    summary: str
    retryable: bool | None = None
    timestamp: str | None = None
    event_order: int = 0


@dataclass(frozen=True)
class Project:
    real_path: Path
    encoded_name: str
    claude_dir: Path  # ~/.claude/projects/<encoded_name>
    session_count: int
    last_activity_ts: float  # epoch seconds; 0.0 if no sessions

    @property
    def display_name(self) -> str:
        return self.real_path.name or str(self.real_path)


@dataclass(frozen=True)
class SessionMeta:
    project: Project
    session_id: str  # UUID from filename
    jsonl_path: Path
    title: str | None  # provider title or prompt fallback, before Railmux renames
    message_count: int
    token_total: int
    last_mtime: float
    size_bytes: int = 0  # JSONL file size, captured at scan time (see session_index)
    # Git branch name recorded in the JSONL (claude writes `gitBranch` on each
    # record). None if the session has no git context. Mirrors the branch
    # column in `claude --resume`.
    git_branch: str | None = None
    # Last user message content, truncated.  None if the session has no user
    # messages yet (e.g. a freshly created session).
    last_user_message: str | None = None
    # Current state derived from the last JSONL record:
    #   "idle"    — last assistant turn ended normally (end_turn / stop_sequence)
    #   "busy"    — last record is a user message (assistant is processing)
    #   "blocked" — assistant is waiting for tool approval (stop_reason=tool_use)
    status: str = "idle"
    # True when the session's last meaningful record is an assistant tool_use
    # with no follow-up — i.e. Claude is either running a tool or waiting for
    # its approval.  `status` resolves that ambiguity with a time heuristic;
    # callers that can inspect the live process refine it further.
    pending_tool: bool = False
    # "claude" or "codex" — which CLI owns this session.
    session_type: str = "claude"
    # A terminal provider outcome that deserves a separate UI marker. This is
    # intentionally independent from ``status`` (conversation activity) and
    # from tmux/process liveness, which is owned by App's running registry.
    attention: AttentionState | None = None
    # Codex creates a new rollout UUID when a conversation is rewound/forked,
    # resumed, continued, or compacted. The parent link lets the Codex index
    # present that chain as one logical conversation without treating the link
    # itself as proof of why the provider created it.
    # Always None for Claude sessions and older Codex rollouts.
    forked_from_id: str | None = None
    # Number of provider-emitted ``thread_rolled_back`` lifecycle records in
    # this Codex rollout.  Child rollouts can be ordinary continuation or
    # compaction checkpoints, so the parent link alone is not rewind evidence.
    # Always zero for Claude sessions and Codex versions without this signal.
    codex_rollback_count: int = 0
    # A Railmux lease observed in the same shared provider history root. This
    # is a read-time UI overlay, never provider transcript metadata.
    remote_owner: str | None = None
    # Successor named by a final Claude ``continued-in`` record: the live
    # conversation moved to that session file. Always None for Codex.
    continued_in_id: str | None = None
    # Claude Code background-job (``sessionKind: bg``) session. Listings hide
    # these unless one is the ``continued-in`` successor of a visible session.
    background: bool = False
    # Optional provider metadata shown in the Session / Running Info modal (`i`).
    model: str | None = None
    acu_cost: float | None = None
    # Shortest outstanding confirmed Codex terminal poll. Zero retains the
    # ordinary threshold when any pending tool has no confirmed wait.
    codex_terminal_poll_seconds: int = 0

    @property
    def display_title(self) -> str:
        return self.title or f"session {self.session_id[:8]}"
