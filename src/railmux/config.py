"""Load railmux configuration from TOML with sensible defaults."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.9-3.10
    import tomli as tomllib

from railmux.setting_contracts import (
    HISTORY_DEFAULT_LINES,
    HISTORY_MAX_LINES,
    HISTORY_MIN_LINES,
    bounds_for,
    choices_for,
    validate_default_model,
)
from railmux.modes import DEFAULT_MODE_REGISTRY
from railmux.provider_paths import provider_path


class ConfigError(ValueError):
    """A safe, user-facing configuration error without file contents."""


@dataclass(frozen=True)
class Config:
    tmux_binary: str = "tmux"
    claude_binary: str = "claude"
    codex_binary: str = "codex"
    devin_binary: str = "devin"
    cursor_binary: str = "agent"
    locale: str = "inherit"
    codex_home: str = "~/.codex"
    poll_interval_ms: int = 1000
    agent_transport: str = "swap"
    show_empty_projects: bool = False
    history_lines: int = HISTORY_DEFAULT_LINES
    claude_history: str = "ask"
    codex_history: str = "native"
    interaction_path_open: str = "ask"
    devin_history: str = "local"
    cursor_history: str = "local"
    notification_sound: str = "off"
    pane_headers: str = "auto"
    codex_default_model: str = ""
    devin_default_model: str = ""
    hidden_modes: tuple[str, ...] = ()

    @property
    def ssh_history_lines(self) -> int:
        """Compatibility alias for the released SSH-only setting name."""
        return self.history_lines

    @property
    def ssh_claude_history(self) -> str:
        """Compatibility alias for the released SSH-only setting name."""
        return self.claude_history

    @property
    def ssh_path_open(self) -> str:
        """Compatibility alias for clients released before 0.4.0."""
        return self.interaction_path_open

    def resolved_codex_home(self) -> Path:
        """The one resolved ``CODEX_HOME`` directory.

        Single source of truth so listing (CodexIndex), launching (new/resume),
        deleting (``codex delete``) and config/env-key reading all hit the same
        directory even when ``[codex] home`` is non-default. ``~`` is expanded
        and relative paths are made absolute before a launched Codex changes to
        its project cwd. The directory is not required to exist.
        """
        path = provider_path(self.codex_home).expanduser()
        try:
            return path.resolve()
        except OSError:
            return path.absolute()


def default_config_path() -> Path:
    return Path.home() / ".config" / "railmux" / "config.toml"


def _table(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a TOML table")
    return value


def _string(table: dict[str, Any], key: str, default: str, label: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty string")
    return value


def _optional_model(table: dict[str, Any], label: str) -> str:
    if "default_model" not in table:
        return ""
    value = table["default_model"]
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a valid model name or empty string")
    validated = validate_default_model(value)
    if validated is None:
        raise ConfigError(f"{label} must be a valid model name or empty string")
    return validated


def _command(table: dict[str, Any], key: str, default: str, label: str) -> str:
    value = _string(table, key, default, label)
    if any(character in value for character in ("\0", "\r", "\n")):
        raise ConfigError(f"{label} must be one executable name or path")
    return value


_LOCALE_RE = re.compile(r"[A-Za-z0-9_.@-]{1,128}\Z")


def _locale(table: dict[str, Any]) -> str:
    value = table.get("locale", "inherit")
    if (
        not isinstance(value, str)
        or not _LOCALE_RE.fullmatch(value)
    ):
        raise ConfigError(
            "environment.locale must be 'inherit' or a locale name"
        )
    return value


def _tmux_binary(table: dict[str, Any]) -> str:
    value = _command(table, "binary", "tmux", "tmux.binary")
    if value != "tmux" and ("/" not in value or Path(value).name != "tmux"):
        raise ConfigError(
            "tmux.binary must be 'tmux' or an executable path ending in /tmux"
        )
    return value


def load_config(config_path: Path | None = None) -> Config:
    if config_path is None:
        config_path = default_config_path()
    if not config_path.is_file():
        return Config()

    try:
        with config_path.open("rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError("invalid TOML") from exc
    except OSError as exc:
        raise ConfigError("configuration file could not be read") from exc

    tmux = _table(data, "tmux")
    claude = _table(data, "claude")
    codex = _table(data, "codex")
    devin = _table(data, "devin")
    cursor = _table(data, "cursor")
    environment = _table(data, "environment")
    live = _table(data, "live")
    projects = _table(data, "projects")
    ssh = _table(data, "ssh")
    interaction = _table(data, "interaction")
    providers = _table(data, "providers")
    hidden_modes = providers.get("hidden", [])
    mode_keys = tuple(mode.key for mode in DEFAULT_MODE_REGISTRY.modes)
    if not isinstance(hidden_modes, list) or any(
        key not in mode_keys for key in hidden_modes
    ):
        raise ConfigError("providers.hidden must be a list of registered provider keys")

    poll_value = live.get("poll_interval_ms", 1000)
    if isinstance(poll_value, bool):
        raise ConfigError("live.poll_interval_ms must be a positive integer")
    try:
        poll_interval_ms = int(poll_value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            "live.poll_interval_ms must be a positive integer") from exc
    if poll_interval_ms <= 0:
        raise ConfigError("live.poll_interval_ms must be a positive integer")

    agent_transport = live.get("agent_transport", "swap")
    if agent_transport not in ("nested", "swap"):
        raise ConfigError(
            'live.agent_transport must be either "nested" or "swap"')

    canonical_history_lines = "history_lines" in interaction
    history_lines = interaction.get(
        "history_lines",
        ssh.get("history_lines", HISTORY_DEFAULT_LINES),
    )
    history_min, history_max = bounds_for("interaction.history_lines")
    if (
        not isinstance(history_lines, int)
        or isinstance(history_lines, bool)
        or not history_min <= history_lines <= history_max
    ):
        raise ConfigError(
            (
                "interaction.history_lines"
                if canonical_history_lines
                else "ssh.history_lines"
            )
            + " must be an integer between "
            f"{HISTORY_MIN_LINES} and {HISTORY_MAX_LINES}"
        )
    def _enum_choice(
        key: str,
        contract_key: str,
        default: str,
        choices_desc: str,
        *,
        fallback_table: dict | None = None,
        fallback_label: str | None = None,
    ) -> str:
        in_primary = key in interaction
        value = (
            interaction[key]
            if in_primary
            else (fallback_table.get(key, default) if fallback_table is not None else default)
        )
        if not isinstance(value, str) or value not in choices_for(contract_key):
            label = contract_key if (in_primary or fallback_label is None) else fallback_label
            raise ConfigError(f"{label} must be {choices_desc}")
        return value

    claude_history = _enum_choice(
        "claude_history", "interaction.claude_history", "ask",
        '"ask", "local", or "native"',
        fallback_table=ssh, fallback_label="ssh.claude_history",
    )
    codex_history = _enum_choice(
        "codex_history", "interaction.codex_history", "native", '"local" or "native"',
    )
    devin_history = _enum_choice(
        "devin_history", "interaction.devin_history", "local", '"local" or "native"',
    )
    cursor_history = _enum_choice(
        "cursor_history", "interaction.cursor_history", "local", '"local" or "native"',
    )
    # The transport-neutral key wins. The released SSH-only spelling remains
    # a read alias so an upgrade never silently forgets the user's choice.
    path_open = _enum_choice(
        "path_open", "interaction.path_open", "ask",
        '"ask", "internal", or "external"',
        fallback_table=ssh, fallback_label="ssh.path_open",
    )
    notification_sound = _enum_choice(
        "notification_sound", "interaction.notification_sound", "off",
        '"off" or "on"',
    )
    pane_headers = _enum_choice(
        "pane_headers", "interaction.pane_headers", "auto",
        '"auto", "always", or "off"',
    )

    return Config(
        tmux_binary=_tmux_binary(tmux),
        claude_binary=_command(
            claude, "binary", "claude", "claude.binary"),
        codex_binary=_command(codex, "binary", "codex", "codex.binary"),
        devin_binary=_command(devin, "binary", "devin", "devin.binary"),
        cursor_binary=_command(cursor, "binary", "agent", "cursor.binary"),
        locale=_locale(environment),
        codex_home=_string(codex, "home", "~/.codex", "codex.home"),
        poll_interval_ms=poll_interval_ms,
        agent_transport=agent_transport,
        show_empty_projects=projects.get("show_empty_projects") is True,
        history_lines=history_lines,
        claude_history=claude_history,
        codex_history=codex_history,
        interaction_path_open=path_open,
        devin_history=devin_history,
        cursor_history=cursor_history,
        notification_sound=notification_sound,
        pane_headers=pane_headers,
        codex_default_model=_optional_model(codex, "codex.default_model"),
        devin_default_model=_optional_model(devin, "devin.default_model"),
        hidden_modes=tuple(key for key in mode_keys if key in hidden_modes),
    )
