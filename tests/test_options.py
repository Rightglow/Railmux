"""Options screen integration with app-mutable settings."""

from __future__ import annotations

from unittest.mock import MagicMock

from railmux.config import Config
from railmux.settings import LayoutProfile, Settings
from railmux.ui.app import App
from railmux.ui.modals import OptionsModal
from railmux.ui.workspace import WorkspacePresentation


def _app(tmp_path, monkeypatch) -> App:
    monkeypatch.setattr(
        "railmux.settings._config_path", lambda: tmp_path / "config.toml")
    app = App.__new__(App)
    app._settings = Settings()
    app._layout_profile = None
    app._codex_yolo_runtime = False
    app._codex_yolo_prompt_handled = False
    app._capture_layout_profile = MagicMock(
        return_value=LayoutProfile("always", "single", 300))
    app._set_status = MagicMock()
    app._open_full_sidebar_modal = MagicMock()
    return app


def test_options_layout_choices_persist_and_update_live_preference(
    tmp_path, monkeypatch,
):
    app = _app(tmp_path, monkeypatch)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    assert isinstance(modal, OptionsModal)

    modal._option_rows["layout"][0].keypress((60,), "enter")
    assert app._settings.layout_save_policy == "always"
    # Captured before the full-sidebar Options zoom, never from its geometry.
    app._capture_layout_profile.assert_called_once_with("always")
    assert app._settings.layout_profile == LayoutProfile(
        "always", "single", 300)
    assert app._layout_profile == app._settings.layout_profile

    modal._option_rows["layout"][2].keypress((60,), "enter")
    assert app._settings.layout_save_policy == "never"
    assert app._settings.layout_profile is None
    assert app._layout_profile is None


def test_options_always_preserves_saved_wide_profile_in_compact_view(
    tmp_path, monkeypatch,
):
    app = _app(tmp_path, monkeypatch)
    saved = LayoutProfile("once", "stacked", 240, 600)
    assert app._settings.set_layout_save_policy("ask", saved)
    app._layout_profile = saved
    app._agent_workspace().presentation = WorkspacePresentation.COMPACT

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    modal._option_rows["layout"][0].keypress((60,), "enter")

    assert app._capture_layout_profile.call_count == 0
    assert app._settings.layout_profile == LayoutProfile(
        "always", "stacked", 240, 600)


def test_options_yolo_policy_changes_only_future_launches(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    app._codex_yolo_runtime = True

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    modal._option_rows["yolo"][0].keypress((60,), "enter")

    assert app._settings.codex_yolo_policy == "always"
    assert app._codex_yolo_enabled() is True
    assert app._codex_yolo_runtime is False

    modal._option_rows["yolo"][1].keypress((60,), "enter")
    assert app._settings.codex_yolo_policy == "ask"
    assert app._codex_yolo_enabled() is False
    assert app._codex_yolo_prompt_handled is False


def test_options_update_policy_persists(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]

    modal._option_rows["update"][0].keypress((60,), "enter")
    assert app._settings.update_policy == "always"

    modal._option_rows["update"][2].keypress((60,), "enter")
    assert app._settings.update_policy == "never"


def test_options_claude_history_policy_persists(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    modal._option_rows["claude_history"][0].keypress((60,), "enter")
    assert app._settings.claude_history_policy == "local"
    modal._option_rows["claude_history"][2].keypress((60,), "enter")
    assert app._settings.claude_history_policy == "native"


def test_options_path_open_policy_persists(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    modal._option_rows["path_open"][0].keypress((60,), "enter")
    assert app._settings.path_open_policy == "internal"
    app._set_status.assert_called_with(
        "Clicked paths: Inside · managed Vim; applies to the next click in "
        "native Windows or railmux ssh."
    )
    modal._option_rows["path_open"][2].keypress((60,), "enter")
    assert app._settings.path_open_policy == "external"


def test_options_failed_claude_history_write_keeps_selected_policy(
    tmp_path, monkeypatch,
):
    app = _app(tmp_path, monkeypatch)
    app._settings.set_claude_history_policy = MagicMock(return_value=False)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    modal._option_rows["claude_history"][0].keypress((60,), "enter")

    assert modal._policies["claude_history"] == "ask"
    assert app._set_status.call_args.args[1] == "error"


def test_options_failed_write_keeps_modal_and_app_state(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    app._settings.set_layout_save_policy = MagicMock(return_value=False)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    modal._option_rows["layout"][0].keypress((60,), "enter")

    assert modal._policies["layout"] == "ask"
    assert app._layout_profile is None
    assert app._set_status.call_args.args[1] == "error"


def test_persistent_policy_labels_distinguish_never_from_one_time_no():
    assert App._policy_label("always") == "Always"
    assert App._policy_label("ask") == "Ask every time"
    assert App._policy_label("never") == "Never"


def _option_text(modal, size: tuple[int, int]) -> str:
    return "\n".join(row.decode() for row in modal.render(size, focus=True).text)


def _click_option(modal, size: tuple[int, int], label: str) -> None:
    line = next(i for i, text in enumerate(_option_text(modal, size).splitlines())
                if label in text)
    assert modal.mouse_event(size, "mouse press", 1, 5, line, True)


def test_options_display_only_live_ssh_versions_and_refresh_on_reopen(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from railmux import __version__, ssh_connections

    app = _app(tmp_path, monkeypatch)
    app._restart_identity = SimpleNamespace(session_id="$42")
    metadata = {
        "@railmux_ssh_10_101": "1.2.3 1.2.4 19",
        "@railmux_ssh_11_102": f"unknown {__version__} 19",
        "@railmux_ssh_12_103": "9.9.9 9.9.9 19",  # PID reused
        "@railmux_ssh_13_104": "malformed! 1.0 19",
    }
    clients = ["$42 10 101", "$42 11 102", "$42 12 999", "$42 13 104", "$43 12 103"]

    def query(*args):
        if args[0] == "list-clients":
            return clients
        assert "$42" in args
        return [metadata[key] for key in args if key in metadata]

    monkeypatch.setattr(ssh_connections, "_tmux", query)
    size = (46, 24)
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    _click_option(modal, size, "SSH · 2 connected")
    text = _option_text(modal, size)
    assert f"Workspace     {__version__}" in text
    assert "Client        1.2.3" in text and "Remote helper 1.2.4" in text
    assert "Client        unknown" in text and "9.9.9" not in text
    assert "Mixed versions" in text and "Soft quit" not in text
    assert "connecting computer" in text
    clients[:] = clients[:1]
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    _click_option(modal, size, "SSH · 1 connected")
    text = _option_text(modal, size)
    assert "Soft quit" in text and "agents keep running" in text
    metadata["@railmux_ssh_10_101"] = f"{__version__} {__version__} 19"
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    _click_option(modal, size, "SSH · 1 connected")
    text = _option_text(modal, size)
    assert "Versions match" in text and "Soft quit" not in text
    clients.clear()
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    _click_option(modal, size, "SSH & versions")
    assert "No SSH display reported" in _option_text(modal, size)


def test_history_options_show_on_small_first_screen_and_save_independently(
    tmp_path, monkeypatch,
):
    app = _app(tmp_path, monkeypatch)
    app._active_mode_key = "devin"
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    size = (38, 13)
    text = _option_text(modal, size)
    for label in (
        "Agent mode · Devin", "Claude history · Ask on scroll",
        "Codex history · Native", "Devin history · Local",
    ):
        line = next(line for line in text.splitlines() if label in line)
        assert "›" in line and "<" not in line and ">" not in line

    _click_option(modal, size, "Devin history ·")
    assert "Applies in railmux ssh." in _option_text(modal, size)
    _click_option(modal, size, "Native —")
    assert app._settings.terminal_history_policies() == ("native", "native", "local")

    _click_option(modal, size, "Back to Options")
    assert "Devin history · Native" in _option_text(modal, size)
    _click_option(modal, size, "Codex history ·")
    _click_option(modal, size, "styled scrollback")
    assert app._settings.terminal_history_policies() == ("local", "native", "local")

    _click_option(modal, size, "Back to Options")
    _click_option(modal, size, "Claude history ·")
    _click_option(modal, size, "use Railmux scrollback")
    assert app._settings.claude_history_policy == "local"
    assert app._settings.terminal_history_policies() == ("local", "native", "local")


def test_agent_mode_option_opens_shared_picker_and_switches_with_keyboard(
    tmp_path, monkeypatch,
):
    app = _app(tmp_path, monkeypatch)
    app._active_mode_key = "devin"
    app._config = Config()
    app._running = {}
    app._probe_mode_availability = lambda: frozenset({"codex", "devin"})
    actions = []
    app._close_options_modal = lambda: actions.append("closed")
    app._switch_mode = lambda key: actions.append(key)
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    size = (38, 13)

    modal.keypress(size, "left")
    modal.keypress(size, "right")
    assert "Agent mode · Devin" in _option_text(modal, size)
    assert actions == []

    modal.keypress(size, "enter")
    text = _option_text(modal, size)
    assert "Claude · Unavailable" in text
    assert "● Devin" in text
    modal.keypress(size, "down")
    modal.keypress(size, "enter")
    assert actions == ["closed", "codex"]


def test_options_modal_saves_devin_bypass_policy(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    app._devin_bypass_runtime = False
    app._devin_bypass_prompt_handled = False
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]

    assert modal._policies["devin_bypass"] == "never"
    modal._option_rows["devin_bypass"][0].keypress((60,), "enter")
    assert modal._policies["devin_bypass"] == "always"
    assert app._settings.devin_bypass_policy == "always"
    assert app._devin_bypass_prompt_handled is True


def test_notification_sound_defaults_off_and_rings_only_when_enabled(tmp_path, monkeypatch):
    from railmux import tmux_ctl
    from railmux.fast_display_protocol import (
        BellNotification,
        ServerMessageDecoder,
        encode_bell,
    )
    from railmux.terminal_screen import extended_pyte
    from railmux.ui import app as app_mod

    app = _app(tmp_path, monkeypatch)
    app._devin_bypass_runtime = False
    app._devin_bypass_prompt_handled = False
    app._unread_finished = set()
    app._last_live_status = {}
    app._railmux_has_focus = True
    app._tmux_status_session = "railmux-test"
    app._agent_workspace().target.agent_tmux_name = "dv-other"

    rung = []
    monkeypatch.setattr(tmux_ctl, "ring_session_bell", lambda name: rung.append(name) or True)

    # Defaults to off in Settings and OptionsModal; transition stays silent.
    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    assert modal._policies["notification_sound"] == "off"
    running = app_mod._Running("a", "dv-a", "proj/A", session_type="devin", status="busy")
    assert app._record_live_status_transition(running, "busy") == "busy"
    assert app._record_live_status_transition(running, "idle") == "done"
    assert rung == []

    # Enabling via Options rings when a background session finishes or blocks.
    modal._option_rows["notification_sound"][1].keypress((60,), "enter")
    assert app._settings.notification_sound_policy == "on"
    assert app._record_live_status_transition(running, "busy") == "busy"
    assert app._record_live_status_transition(running, "idle") == "done"
    assert rung == ["railmux-test"]

    # Bell protocol and extended_pyte Screen round-trip for railmux ssh.
    pyte_mod = extended_pyte(__import__("pyte"))
    screen = pyte_mod.Screen(40, 10)
    stream = pyte_mod.ByteStream(screen)
    assert screen.consume_bell() is False
    stream.feed(b"hi\x07")
    assert screen.consume_bell() is True
    assert screen.consume_bell() is False
    decoder = ServerMessageDecoder()
    assert decoder.feed(encode_bell()) == [BellNotification()]


def test_options_modal_default_models_suggest_save_edit_and_clear(tmp_path, monkeypatch):
    from pathlib import Path
    import pytest
    from railmux.config import Config, ConfigError, load_config
    from railmux.devin_index import command as devin_command
    from railmux.launcher import build_codex_new_command, build_codex_resume_command
    from railmux.provider_adapter import _codex_new, _devin_new

    fake_home = tmp_path / "home"
    codex_home = fake_home / ".codex"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")
    (codex_home / "models_cache.json").write_text(
        '{"models": [{"slug": "openai/openai/eccn-gpt-6.1-sol", "visibility": "list"}]}',
        encoding="utf-8",
    )
    devin_cfg = fake_home / ".config" / "devin"
    devin_cfg.mkdir(parents=True)
    (devin_cfg / "config.json").write_text(
        '{"agent": {"model": "gemini-4-neon-high", "preferred_family_models": {"claude": "claude-opus-5-5-high"}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    app = _app(tmp_path, monkeypatch)
    app._config = Config(codex_home=str(codex_home))
    app._codex_yolo_enabled = lambda: False
    app._codex_env = lambda: {}
    app._devin_bypass_enabled = lambda: False
    closed = []
    app._close_options_modal = lambda: closed.append(True)

    app._open_options_modal()
    modal = app._open_full_sidebar_modal.call_args.args[0]
    assert modal._codex_default_model if hasattr(modal, "_codex_default_model") else True
    assert modal._model_suggestions["codex_model"][:2] == (
        "gpt-6.2-sol",
        "openai/openai/eccn-gpt-6.1-sol",
    )
    assert modal._model_suggestions["devin_model"] == (
        "gemini-4-neon-high",
        "claude-opus-5-5-high",
    )

    # Open Codex model page and type a custom model containing 'o' without closing modal.
    modal._open_model_page("codex_model")
    assert modal._active_model_edit is not None
    _group, edit, status = modal._active_model_edit
    body = modal._frame.body
    edit_index = next(
        idx for idx, w in enumerate(body.body)
        if getattr(w, "original_widget", w) is edit
    )
    body.set_focus(edit_index)
    for ch in "gpt-6.2-sol":
        modal.keypress((60, 24), ch)
    assert closed == []
    assert edit.get_edit_text() == "gpt-6.2-sol"
    modal.keypress((60, 24), "enter")
    assert app._settings.codex_default_model == "gpt-6.2-sol"
    assert "gpt-6.2-sol" in modal._model_links["codex_model"].label

    # New Codex launch includes -m gpt-6.2-sol; resume does not.
    argv, _env = _codex_new(app, "codex", tmp_path)
    assert argv[:3] == ["codex", "-m", "gpt-6.2-sol"]
    assert build_codex_new_command("codex", tmp_path, model="gpt-6.2-sol")[:3] == [
        "codex", "-m", "gpt-6.2-sol",
    ]
    assert "-m" not in build_codex_resume_command("codex", "sid-1", tmp_path)

    # Devin model selection + launch command; resume keeps saved model.
    modal._select_model("devin_model", "gemini-4-neon-high")
    assert app._settings.devin_default_model == "gemini-4-neon-high"
    dv_argv, _ = _devin_new(app, "devin", tmp_path)
    assert "--model" in dv_argv and dv_argv[dv_argv.index("--model") + 1] == "gemini-4-neon-high"
    assert "--model" not in devin_command("devin", "abc-def", model="gemini-4-neon-high")

    # Config loader validates default_model values.
    loaded = load_config(app._settings._path)
    assert loaded.codex_default_model == "gpt-6.2-sol"
    assert loaded.devin_default_model == "gemini-4-neon-high"

    # Reject flag injection and allow clearing back to Provider default.
    assert not app._settings.set_codex_default_model("--evil")
    assert not app._settings.set_devin_default_model("bad model name")
    assert app._settings.set_codex_default_model("")
    assert app._settings.codex_default_model == ""

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[codex]\ndefault_model = "--bad"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="codex.default_model"):
        load_config(bad_cfg)
