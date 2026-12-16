"""Tests for F8/F9 dispatch and managed binding lifecycle."""
import threading
from unittest.mock import MagicMock, call

import urwid

from railmux import tmux_server
from railmux.config import Config
from railmux.ui.app import App
from railmux.ui.modals import HelpModal
from railmux.ui.workspace import (
    AgentWorkspace,
    WorkspaceLayout,
    WorkspacePage,
    WorkspacePresentation,
)


def _patch_nested_target(monkeypatch):
    """Give transport-focused tests an exact server without ambient TMUX."""
    target = tmux_server.TmuxServerTarget("/tmp/test-railmux", 4242)
    monkeypatch.setattr(
        "railmux.display_transport.tmux_server.current_target",
        lambda: target,
    )
    monkeypatch.setattr(
        "railmux.display_transport.tmux_server.target_is_live",
        lambda candidate, **_kwargs: candidate == target,
    )


def _bare_app(**attrs):
    """Create a minimal App skeleton with just the attributes needed."""
    app = App.__new__(App)
    app._right_pane_id = None
    app._right_pane_claude = None
    # These focused pane-binding tests model the compatibility transport; the
    # product default is asserted independently in test_config.py.
    app._config = Config(agent_transport="nested")
    app._loop = None
    app._running = {}
    app._scroll_manager = MagicMock()
    app._session_cache = MagicMock()
    app._favorites = MagicMock()
    app._sessions_pane = MagicMock()
    app._running_pane = MagicMock()
    app._railmux_has_focus = True
    app._divider_active = None
    app._frame = MagicMock()
    app._accel_alarm = None
    app._auto_launched = False
    app._soft_quit_flag = False
    app._in_history_mode = False
    app._restore_state = None
    app._active_session_id = None
    app._double_focus_visual_pending = False
    app._tmux_binding_manager = MagicMock()
    for k, v in attrs.items():
        setattr(app, k, v)
    return app


def test_install_uses_shared_tmux_binding_manager():
    manager = MagicMock()
    app = _bare_app(_tmux_binding_manager=manager)

    app._install_tmux_bindings()

    manager.open.assert_called_once_with()


def test_install_skips_without_tmux_binding_manager():
    app = _bare_app(_tmux_binding_manager=None)

    app._install_tmux_bindings()  # must not raise


def test_registered_binding_manager_does_not_force_unchanged_target_projection():
    manager = MagicMock()
    manager.target_toggle_available = True
    manager.status_navigation_available = False
    manager.selection_isolation_available = False
    manager.termux_tap_available = False
    manager.open.return_value = True
    app = _bare_app(
        _tmux_binding_manager=manager,
        _selection_isolation_manager=None,
    )
    app._sync_target_pane_option = MagicMock(return_value=True)
    app._sync_termux_tap_route = MagicMock()

    app._install_tmux_bindings()

    app._sync_target_pane_option.assert_called_once_with(force=False)


def test_unavailable_target_toggle_warns_once_without_projection():
    manager = MagicMock()
    manager.target_toggle_available = False
    app = _bare_app(_tmux_binding_manager=manager)
    app._set_status = MagicMock()
    app._sync_target_pane_option = MagicMock()

    app._install_tmux_bindings()
    app._install_tmux_bindings()

    app._sync_target_pane_option.assert_not_called()
    app._set_status.assert_called_once_with(
        "Ctrl-B Tab unavailable; existing tmux binding preserved.", "warn")


def test_windows_unavailable_status_clicks_warn_with_keyboard_fallback(
        monkeypatch):
    manager = MagicMock()
    manager.target_toggle_available = True
    manager.status_navigation_available = False
    app = _bare_app(_tmux_binding_manager=manager)
    app._status_navigation_warning_shown = False
    app._set_status = MagicMock()
    app._sync_target_pane_option = MagicMock()
    monkeypatch.setattr(
        "railmux.ui.app.running_in_windows_wrapper", lambda: True)

    app._install_tmux_bindings()
    app._install_tmux_bindings()

    app._set_status.assert_called_once_with(
        "Status clicks unavailable; use m for Mode, F8 for Layout, and F9 for Sidebar.",
        "warn",
    )


def test_finished_status_lease_repaints_left_and_current_copy_range():
    manager = MagicMock()
    manager.target_toggle_available = True
    manager.status_navigation_available = True
    manager.selection_isolation_available = False
    app = _bare_app(
        _tmux_binding_manager=manager,
        _selection_isolation_manager=None,
        _tmux_status_enabled=False,
        _tmux_error_bar=False,
        _applied_tmux_bar_state=("stale",),
        _rendered_status_text="Restored session safely",
        _rendered_status_level="success",
    )
    app._apply_tmux_bar = MagicMock()
    app._render_status_to_tmux = MagicMock()
    app._sync_target_pane_option = MagicMock()
    app._sync_termux_tap_route = MagicMock()

    app._finish_tmux_bindings(True)

    app._apply_tmux_bar.assert_not_called()
    app._render_status_to_tmux.assert_not_called()
    assert getattr(app, "_status_navigation_projected", False) is False

    # The worker may finish before run() enables its session-local status bar.
    # The first periodic reconciliation must project the same remembered text.
    app._tmux_status_enabled = True
    app._project_status_navigation()

    assert app._applied_tmux_bar_state is None
    assert app._status_navigation_projected is True
    app._apply_tmux_bar.assert_called_once_with(False)
    app._render_status_to_tmux.assert_called_once_with(
        "Restored session safely", "success", remember=False,
    )


def test_finished_status_lease_does_not_invent_empty_copy_source():
    manager = MagicMock()
    manager.target_toggle_available = True
    manager.status_navigation_available = True
    manager.selection_isolation_available = False
    app = _bare_app(
        _tmux_binding_manager=manager,
        _selection_isolation_manager=None,
        _tmux_status_enabled=True,
        _tmux_error_bar=False,
        _rendered_status_text="",
    )
    app._apply_tmux_bar = MagicMock()
    app._render_status_to_tmux = MagicMock()
    app._sync_target_pane_option = MagicMock()
    app._sync_termux_tap_route = MagicMock()

    app._finish_tmux_bindings(True)

    app._apply_tmux_bar.assert_called_once_with(False)
    app._render_status_to_tmux.assert_not_called()


def test_slow_windows_startup_summary_mentions_read_only_cache():
    import time

    app = _bare_app(
        _startup_started_at=time.monotonic() - 3.25,
        _startup_project_scan_seconds=1.5,
        _startup_recovery_seconds=0.75,
    )
    app._set_status = MagicMock()

    app._report_windows_startup_summary(None, None)

    message, level = app._set_status.call_args.args
    assert "Restored in 3." in message
    assert "index 1.5s, panes 0.8s" in message
    assert "read-only" in message
    assert "private cache" in message
    assert level == "info"


def test_windows_tmux_setup_defers_projection_until_worker_finishes(
        monkeypatch):
    wheel_started = threading.Event()
    release_wheel = threading.Event()
    wheel = MagicMock()
    wheel.open.side_effect = (
        lambda: wheel_started.set() or release_wheel.wait(2.0))
    manager = MagicMock()
    manager.open.return_value = True
    app = _bare_app(
        _root_wheel_manager=wheel,
        _tmux_binding_manager=manager,
        _windows_tmux_setup_lock=threading.Lock(),
        _windows_tmux_setup_thread=None,
        _windows_tmux_setup_result=None,
        _windows_tmux_setup_done=False,
        _windows_tmux_setup_cancelled=False,
    )
    app._finish_tmux_bindings = MagicMock()
    monkeypatch.setattr(
        "railmux.ui.app.running_in_windows_wrapper", lambda: True)

    app._start_windows_tmux_setup()
    assert app._windows_tmux_setup_thread.daemon is False
    assert wheel_started.wait(1.0)

    # A layout/target action during setup must not start a second lease
    # transaction. The completed worker projects the latest state once.
    app._install_tmux_bindings()
    manager.open.assert_not_called()
    app._finish_tmux_bindings.assert_not_called()

    release_wheel.set()
    app._windows_tmux_setup_thread.join(timeout=2.0)
    assert not app._windows_tmux_setup_thread.is_alive()
    loop = MagicMock()
    app._finish_windows_tmux_setup(loop, None)

    wheel.open.assert_called_once_with()
    manager.open.assert_called_once_with()
    app._finish_tmux_bindings.assert_called_once_with(True)
    loop.set_alarm_in.assert_not_called()


def test_cancelled_windows_tmux_setup_stops_next_lease_before_cleanup(
        monkeypatch):
    wheel_started = threading.Event()
    release_wheel = threading.Event()
    wheel = MagicMock()
    wheel.open.side_effect = (
        lambda: wheel_started.set() or release_wheel.wait(2.0))
    manager = MagicMock()
    manager.open.return_value = True
    app = _bare_app(
        _root_wheel_manager=wheel,
        _tmux_binding_manager=manager,
        _windows_tmux_setup_lock=threading.Lock(),
        _windows_tmux_setup_thread=None,
        _windows_tmux_setup_result=None,
        _windows_tmux_setup_done=False,
        _windows_tmux_setup_cancelled=False,
    )
    monkeypatch.setattr(
        "railmux.ui.app.running_in_windows_wrapper", lambda: True)

    app._start_windows_tmux_setup()
    assert wheel_started.wait(1.0)

    cancel_done = threading.Event()

    def cancel_and_close() -> None:
        app._cancel_windows_tmux_setup()
        manager.close()
        wheel.close()
        cancel_done.set()

    cleanup = threading.Thread(target=cancel_and_close)
    cleanup.start()
    assert not cancel_done.wait(0.1)

    release_wheel.set()
    cleanup.join(timeout=2.0)
    assert cancel_done.is_set()
    assert not app._windows_tmux_setup_thread.is_alive()
    manager.open.assert_not_called()
    manager.close.assert_called_once_with()
    wheel.close.assert_called_once_with()
    assert app._windows_tmux_setup_result is None
    assert app._windows_tmux_setup_done


def test_windows_tmux_setup_cancelled_before_worker_does_not_install(
        monkeypatch):
    wheel = MagicMock()
    manager = MagicMock()
    app = _bare_app(
        _root_wheel_manager=wheel,
        _tmux_binding_manager=manager,
        _windows_tmux_setup_lock=threading.Lock(),
        _windows_tmux_setup_thread=None,
        _windows_tmux_setup_result=None,
        _windows_tmux_setup_done=False,
        _windows_tmux_setup_cancelled=True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.running_in_windows_wrapper", lambda: True)

    app._start_windows_tmux_setup()
    app._windows_tmux_setup_thread.join(timeout=1.0)

    assert app._windows_tmux_setup_done
    assert app._windows_tmux_setup_result is None
    wheel.open.assert_not_called()
    manager.open.assert_not_called()


def test_windows_tmux_setup_without_worker_falls_back_once():
    app = _bare_app(
        _windows_tmux_setup_lock=threading.Lock(),
        _windows_tmux_setup_thread=None,
        _windows_tmux_setup_result=None,
        _windows_tmux_setup_done=False,
    )
    app._install_tmux_bindings = MagicMock()
    loop = MagicMock()

    app._finish_windows_tmux_setup(loop, None)

    app._install_tmux_bindings.assert_called_once_with()
    loop.set_alarm_in.assert_not_called()


def test_windows_tmux_setup_publishes_done_after_base_exception(
        monkeypatch):
    class SynchronousThread:
        def __init__(self, *, target, name, daemon):
            self._target = target
            self.name = name
            self.daemon = daemon
            self._alive = False
            self.error = None

        def start(self):
            self._alive = True
            try:
                self._target()
            except BaseException as exc:
                self.error = exc
            finally:
                self._alive = False

        def is_alive(self):
            return self._alive

        def join(self, timeout=None):
            return None

    wheel = MagicMock()
    wheel.open.return_value = True
    manager = MagicMock()
    manager.open.side_effect = KeyboardInterrupt
    app = _bare_app(
        _root_wheel_manager=wheel,
        _tmux_binding_manager=manager,
        _windows_tmux_setup_lock=threading.Lock(),
        _windows_tmux_setup_thread=None,
        _windows_tmux_setup_result=None,
        _windows_tmux_setup_done=False,
        _windows_tmux_setup_cancelled=False,
    )
    monkeypatch.setattr(
        "railmux.ui.app.running_in_windows_wrapper", lambda: True)
    monkeypatch.setattr("railmux.ui.app.threading.Thread", SynchronousThread)

    app._start_windows_tmux_setup()

    assert isinstance(app._windows_tmux_setup_thread.error, KeyboardInterrupt)
    assert app._windows_tmux_setup_done
    assert app._windows_tmux_setup_result is None


def test_f8_dispatches_rotate_without_sidebar_action_lookup():
    app = _bare_app()
    app._rotate_split = MagicMock()

    app._on_input("f8")

    app._rotate_split.assert_called_once_with()


def test_sidebar_width_is_30_percent_single_and_20_percent_dual_with_floor():
    assert App._sidebar_width_for_layout(WorkspaceLayout.SINGLE, 160) == 48
    assert App._sidebar_width_for_layout(
        WorkspaceLayout.SIDE_BY_SIDE, 160) == 32
    assert App._sidebar_width_for_layout(WorkspaceLayout.STACKED, 120) == 30


def test_sidebar_resize_uses_exact_width_and_skips_noop(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    resized = []
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.window_size", lambda _pane: (160, 40))
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_size", lambda _pane: (48, 40))
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.resize_pane_width",
        lambda pane, width: resized.append((pane, width)) or True,
    )

    assert app._resize_sidebar_for_layout(WorkspaceLayout.SIDE_BY_SIDE)
    assert resized == [("%1", 32)]

    resized.clear()
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_size", lambda _pane: (48, 40))
    assert app._resize_sidebar_for_layout(WorkspaceLayout.SINGLE)
    assert resized == []


def test_f8_restores_remembered_secondary_as_side_by_side(monkeypatch):
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.primary.pane_id = "%1"
    workspace.primary.agent_tmux_name = "cc-primary"
    workspace.collapsed_secondary_agent = "cx-secondary"
    app._agent_session_alive = MagicMock(return_value=True)
    app._agent_region_size = MagicMock(return_value=(160, 40))
    app._layout_fits = MagicMock(return_value=True)
    app._install_tmux_bindings = MagicMock()
    app._set_railmux_focus = MagicMock()
    app._set_status = MagicMock()

    def rebuild(layout, agent_tmux_name):
        workspace.layout = layout
        workspace.secondary.pane_id = "%2"
        workspace.secondary.agent_tmux_name = agent_tmux_name
        return True

    app._rebuild_secondary = MagicMock(side_effect=rebuild)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane", lambda _pane: True)

    app._rotate_split()

    assert workspace.layout is WorkspaceLayout.SIDE_BY_SIDE
    assert workspace.target_slot_key == AgentWorkspace.PRIMARY
    assert workspace.secondary.agent_tmux_name == "cx-secondary"
    app._rebuild_secondary.assert_called_once_with(
        WorkspaceLayout.SIDE_BY_SIDE, "cx-secondary")


def test_f8_creates_empty_secondary_without_preselected_session(monkeypatch):
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.primary.pane_id = "%1"
    workspace.primary.agent_tmux_name = "cc-primary"
    app._agent_session_alive = MagicMock(return_value=False)
    app._agent_region_size = MagicMock(return_value=(160, 40))
    app._layout_fits = MagicMock(return_value=True)
    app._install_tmux_bindings = MagicMock()
    app._set_railmux_focus = MagicMock()
    app._set_status = MagicMock()

    def rebuild(layout, agent_tmux_name):
        workspace.layout = layout
        workspace.secondary.pane_id = "%2"
        workspace.secondary.agent_tmux_name = agent_tmux_name
        return True

    app._rebuild_secondary = MagicMock(side_effect=rebuild)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane", lambda _pane: True)

    app._rotate_split()

    assert workspace.layout is WorkspaceLayout.SIDE_BY_SIDE
    assert workspace.secondary.agent_tmux_name is None
    app._rebuild_secondary.assert_called_once_with(
        WorkspaceLayout.SIDE_BY_SIDE, None)


def test_f8_skips_unusable_columns_and_opens_stacked(monkeypatch):
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.primary.pane_id = "%1"
    workspace.primary.agent_tmux_name = "cc-primary"
    app._agent_session_alive = MagicMock(return_value=False)
    app._agent_region_size = MagicMock(return_value=(84, 29))
    app._layout_fits = MagicMock(
        side_effect=lambda _region, layout:
        layout is WorkspaceLayout.STACKED)
    app._install_tmux_bindings = MagicMock()
    app._set_railmux_focus = MagicMock()
    app._set_status = MagicMock()

    def rebuild(layout, agent_tmux_name):
        workspace.layout = layout
        workspace.secondary.pane_id = "%2"
        return True

    app._rebuild_secondary = MagicMock(side_effect=rebuild)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane", lambda _pane: True)

    app._rotate_split()

    app._rebuild_secondary.assert_called_once_with(
        WorkspaceLayout.STACKED, None)


def test_f8_skips_unusable_stacked_and_returns_to_single():
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.layout = WorkspaceLayout.SIDE_BY_SIDE
    workspace.primary.pane_id = "%1"
    workspace.secondary.pane_id = "%2"
    app._agent_region_size = MagicMock(return_value=(160, 20))
    app._layout_fits = MagicMock(return_value=False)

    def close_secondary():
        workspace.layout = WorkspaceLayout.SINGLE
        return True

    app._close_secondary_split = MagicMock(side_effect=close_secondary)

    app._rotate_split()

    assert workspace.layout is WorkspaceLayout.SINGLE
    app._layout_fits.assert_called_once_with(
        (160, 20), WorkspaceLayout.STACKED)
    app._close_secondary_split.assert_called_once_with()


def test_f8_keeps_dual_layout_when_pane_size_is_temporarily_unknown():
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.layout = WorkspaceLayout.SIDE_BY_SIDE
    workspace.primary.pane_id = "%1"
    workspace.secondary.pane_id = "%2"
    app._agent_region_size = MagicMock(return_value=None)
    app._close_secondary_split = MagicMock()
    app._set_status = MagicMock()

    app._rotate_split()

    assert workspace.layout is WorkspaceLayout.SIDE_BY_SIDE
    app._close_secondary_split.assert_not_called()
    app._set_status.assert_called_once_with(
        "Cannot rotate: available pane size is unknown.", "warn")


def test_f8_keeps_single_when_no_split_layout_fits():
    app = _bare_app(
        _active_sidebar_permille=275,
        _active_primary_permille=None,
        _layout_geometry_user_owned=False,
        _layout_profile_fallback=False,
    )
    workspace = app._agent_workspace()
    workspace.primary.pane_id = "%1"
    app._agent_session_alive = MagicMock(return_value=False)
    app._resize_sidebar_for_layout = MagicMock(return_value=True)
    app._agent_region_size = MagicMock(return_value=(80, 20))
    app._layout_fits = MagicMock(return_value=False)
    app._rebuild_secondary = MagicMock()
    app._set_status = MagicMock()

    app._rotate_split()

    assert workspace.layout is WorkspaceLayout.SINGLE
    assert [item.args[1] for item in app._layout_fits.call_args_list] == [
        WorkspaceLayout.SIDE_BY_SIDE,
        WorkspaceLayout.STACKED,
    ]
    app._rebuild_secondary.assert_not_called()
    app._set_status.assert_called_once()
    assert app._set_status.call_args.args[1] == "warn"
    assert "neither split layout" in app._set_status.call_args.args[0]
    assert app._active_sidebar_permille == 275
    assert app._layout_geometry_user_owned is False


def test_f8_keeps_dual_layout_when_secondary_cannot_close():
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.layout = WorkspaceLayout.STACKED
    workspace.primary.pane_id = "%1"
    workspace.secondary.pane_id = "%2"
    workspace.secondary.agent_tmux_name = "cx-secondary"
    app._set_status = MagicMock()
    transport = MagicMock()
    transport.close_slot.return_value = False
    app._display_transport_manager = transport

    app._rotate_split()

    assert workspace.layout is WorkspaceLayout.STACKED
    assert workspace.secondary.pane_id == "%2"
    assert workspace.secondary.agent_tmux_name == "cx-secondary"


def test_teardown_releases_managed_function_bindings(monkeypatch):
    manager = MagicMock()
    app = _bare_app(_tmux_binding_manager=manager)
    monkeypatch.setattr(
        "railmux.ui.app.atomic_write_text", lambda *args, **kwargs: None)

    app._teardown_tmux()

    manager.close.assert_called_once_with()


def test_teardown_cancels_worker_before_releasing_windows_leases(monkeypatch):
    manager = MagicMock()
    wheel = MagicMock()
    app = _bare_app(
        _tmux_binding_manager=manager,
        _root_wheel_manager=wheel,
    )
    events = []
    app._cancel_windows_tmux_setup = MagicMock(
        side_effect=lambda: events.append("cancel"))
    manager.close.side_effect = lambda: events.append("bindings")
    wheel.close.side_effect = lambda: events.append("wheel")
    monkeypatch.setattr(
        "railmux.ui.app.atomic_write_text", lambda *args, **kwargs: None)

    app._teardown_tmux()

    app._cancel_windows_tmux_setup.assert_called_once_with()
    manager.close.assert_called_once_with()
    wheel.close.assert_called_once_with()
    assert events.index("cancel") < events.index("wheel")
    assert events.index("cancel") < events.index("bindings")


def test_reinstall_is_delegated_idempotently_to_manager():
    manager = MagicMock()
    app = _bare_app(_tmux_binding_manager=manager)

    app._install_tmux_bindings()
    app._right_pane_id = "%17"
    app._install_tmux_bindings()

    assert manager.open.call_count == 2


def test_fullscreen_uses_actual_focused_secondary(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    workspace = app._agent_workspace()
    workspace.primary.pane_id = "%2"
    workspace.secondary.pane_id = "%3"
    workspace.layout = WorkspaceLayout.SIDE_BY_SIDE
    app._window_is_zoomed = MagicMock(return_value=False)
    # Exercise the zoom fallback without detaching a real tmux pane.
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.pane_identity", lambda _: None)
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.pane_size", lambda _: None)
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.select_pane", lambda _: False)
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.break_pane_detached", lambda _: None)
    toggled = []
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id", lambda _target: "%3")
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_alive", lambda _pane: True)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.toggle_pane_zoom",
        lambda pane: toggled.append(pane) or True,
    )

    app._toggle_agent_fullscreen()

    assert workspace.target_slot_key == AgentWorkspace.SECONDARY
    assert toggled == ["%3"]


def test_fullscreen_uses_focused_managed_tool(monkeypatch):
    manager = MagicMock()
    manager.visible_tool_panes.return_value = frozenset({"%9"})
    app = _bare_app(
        _railmux_pane_id="%1",
        _managed_tool_panes=manager,
    )
    app._get_tool_pane_manager = MagicMock(return_value=manager)
    app._window_is_zoomed = MagicMock(return_value=False)
    app._sync_target_slot_from_tmux = MagicMock()
    toggled = []
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id", lambda _target: "%9")
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.toggle_pane_zoom",
        lambda pane: toggled.append(pane) or True,
    )

    app._toggle_agent_fullscreen()

    assert toggled == ["%9"]
    app._sync_target_slot_from_tmux.assert_not_called()


def test_zoom_failure_restores_preexisting_focus_and_zoom(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    app._window_is_zoomed = MagicMock(return_value=True)
    active = {"pane": "%2"}
    selections = []
    toggles = []

    def select(pane):
        selections.append(pane)
        active["pane"] = pane
        return True

    def toggle(pane):
        toggles.append(pane)
        return pane != "%3"

    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id",
        lambda _target: active["pane"],
    )
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.select_pane", select)
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.toggle_pane_zoom", toggle)

    assert app._zoom_pane("%3") is False
    assert selections == ["%3", "%2"]
    assert toggles == ["%2", "%3", "%2"]
    assert active["pane"] == "%2"


def test_select_failure_reapplies_preexisting_zoom(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    app._window_is_zoomed = MagicMock(return_value=True)
    selections = []
    toggles = []

    def select(pane):
        selections.append(pane)
        return pane == "%2"

    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id", lambda _target: "%2",
    )
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.select_pane", select)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.toggle_pane_zoom",
        lambda pane: toggles.append(pane) or True,
    )

    assert app._zoom_pane("%3") is False
    assert selections == ["%3", "%2"]
    assert toggles == ["%2", "%2"]


def test_f9_is_noop_in_compact_presentation(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    workspace = app._agent_workspace()
    workspace.presentation = WorkspacePresentation.COMPACT
    workspace.primary.pane_id = "%2"
    app._set_status = MagicMock()
    toggle = MagicMock(return_value=True)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.toggle_pane_zoom", toggle)

    app._toggle_agent_fullscreen()

    toggle.assert_not_called()
    app._set_status.assert_called_once()


def test_compact_layout_cycle_bypasses_only_pane_fit_gate():
    app = _bare_app()
    workspace = app._agent_workspace()
    workspace.presentation = WorkspacePresentation.COMPACT
    app._layout_fits = MagicMock(return_value=False)

    assert app._next_available_layout(
        WorkspaceLayout.SINGLE, (40, 12),
    ) is WorkspaceLayout.SIDE_BY_SIDE
    app._layout_fits.assert_not_called()


def test_compact_layout_cycle_discards_hidden_wide_ratio_snapshot():
    app = _bare_app(
        _pre_compact_layout_profile=object(),
        _active_sidebar_permille=200,
        _active_primary_permille=500,
        _layout_geometry_user_owned=False,
        _layout_profile_fallback=False,
    )
    app._agent_workspace().presentation = WorkspacePresentation.COMPACT
    app._rotate_split_attempt = MagicMock(return_value=True)
    app._restore_compact_page = MagicMock(return_value=True)

    app._rotate_split()

    assert app._pre_compact_layout_profile is None
    assert app._layout_geometry_user_owned is True


def test_compact_page_switch_retargets_and_rezooms_without_losing_layout(
    monkeypatch,
):
    app = _bare_app(_railmux_pane_id="%1", _tmux_error_bar=False)
    workspace = app._agent_workspace()
    workspace.presentation = WorkspacePresentation.COMPACT
    workspace.primary.pane_id = "%2"
    workspace.secondary.pane_id = "%3"
    workspace.layout = WorkspaceLayout.SIDE_BY_SIDE
    app._sync_target_pane_option = MagicMock(return_value=True)
    app._set_railmux_focus = MagicMock()
    app._apply_tmux_bar = MagicMock()
    state = {"active": "%1", "zoomed": True}
    toggles = []

    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id",
        lambda _pane: state["active"],
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane",
        lambda pane: state.update(active=pane) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.toggle_pane_zoom",
        lambda pane: (
            toggles.append(pane)
            or state.update(zoomed=not state["zoomed"])
            or True
        ),
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_alive", lambda _pane: True)
    app._window_is_zoomed = lambda: state["zoomed"]

    assert app._select_workspace_page(WorkspacePage.PRIMARY)

    assert state == {"active": "%2", "zoomed": True}
    assert toggles == ["%1", "%2"]
    assert workspace.compact_page is WorkspacePage.PRIMARY
    assert workspace.target is workspace.primary
    assert workspace.layout is WorkspaceLayout.SIDE_BY_SIDE
    app._set_railmux_focus.assert_called_once_with(
        False, force_border=True)


def test_private_compact_page_keys_delegate_only_in_compact_presentation():
    app = _bare_app()
    app._select_workspace_page = MagicMock(return_value=True)

    app._agent_workspace().presentation = WorkspacePresentation.COMPACT
    app._on_input("f14")
    app._on_input("f15")
    app._on_input("f13")

    assert app._select_workspace_page.call_args_list == [
        call(WorkspacePage.PRIMARY, announce=True),
        call(WorkspacePage.SECONDARY, announce=True),
        call(WorkspacePage.SIDEBAR, announce=True),
    ]

    app._select_workspace_page.reset_mock()
    app._agent_workspace().presentation = WorkspacePresentation.WIDE
    app._on_input("f14")
    app._select_workspace_page.assert_not_called()


def test_full_sidebar_modal_restores_preexisting_agent_zoom(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    app._show_overlay = MagicMock()
    app._close_modal = MagicMock()
    app._window_is_zoomed = MagicMock(return_value=True)
    active = {"pane": "%2"}
    toggles = []

    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id",
        lambda _pane: active["pane"],
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane",
        lambda pane: active.update(pane=pane) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.toggle_pane_zoom",
        lambda pane: toggles.append(pane) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_alive", lambda _pane: True)

    app._open_full_sidebar_modal(MagicMock(), MagicMock())
    assert toggles == ["%2", "%1"]
    assert app._full_sidebar_return_zoom_pane == "%2"

    app._close_full_sidebar_modal()
    assert toggles == ["%2", "%1", "%1", "%2"]


def test_full_sidebar_modal_does_not_claim_unknown_zoom_state(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    app._show_overlay = MagicMock()
    app._window_is_zoomed = MagicMock(return_value=None)
    app._zoom_pane = MagicMock()
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.active_pane_id", lambda _pane: "%2",
    )

    app._open_full_sidebar_modal(MagicMock(), MagicMock())

    assert app._full_sidebar_owned_zoom is False
    assert app._full_sidebar_return_zoom_pane is None
    app._zoom_pane.assert_not_called()


def test_full_sidebar_modal_uses_zoomed_size_before_urwid_receives_resize(monkeypatch):
    app = _bare_app(_railmux_pane_id="%1")
    app._frame = urwid.SolidFill()
    app._loop = MagicMock()
    app._loop.screen.get_cols_rows.return_value = (30, 32)
    app._window_is_zoomed = lambda: False
    app._zoom_pane = MagicMock(return_value=True)
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.active_pane_id", lambda _pane: "%1")
    monkeypatch.setattr("railmux.ui.app.tmux_ctl.pane_size", lambda _pane: (120, 32))

    close = MagicMock()
    help_dialog = HelpModal(on_close=close, provider_label="Codex", on_ask=None)
    app._open_full_sidebar_modal(help_dialog, close)

    app._zoom_pane.assert_called_once_with("%1")
    canvas = app._loop.widget.render((120, 32), focus=True)
    assert b"https://rightglow.github.io/Railmux/" in b"\n".join(canvas.text)


def test_f9_remains_global_while_modal_is_open():
    app = _bare_app()
    app._loop = MagicMock()
    app._loop.widget = object()
    app._frame = object()
    app._toggle_agent_fullscreen = MagicMock()

    app._on_input("f9")

    app._toggle_agent_fullscreen.assert_called_once_with()


def test_fast_path_still_rebinds(monkeypatch):
    """Fast path in _attach_in_right_pane also re-installs the binding."""
    _patch_nested_target(monkeypatch)
    app = _bare_app(
        _railmux_pane_id="%1",
        _right_pane_id="%5",
        _right_pane_claude="cc-test",
    )
    app._check_agent_slot_size = MagicMock()
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_alive", lambda _pid: True)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane", lambda _pid: True)

    result = app._attach_in_right_pane("cc-test", steal_focus=False)
    assert result is True
    app._tmux_binding_manager.open.assert_called_once_with()


def test_attach_presizes_existing_outer_pane_before_respawn(monkeypatch):
    _patch_nested_target(monkeypatch)
    app = _bare_app(_right_pane_id="%5", _right_pane_claude="cc-old")
    app._set_active_tmux_target = MagicMock()
    app._set_railmux_focus = MagicMock()
    app._schedule_scroll_acceleration = MagicMock()
    app._install_tmux_bindings = MagicMock()
    app._check_agent_slot_size = MagicMock()
    events = []

    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_alive", lambda _pane: True)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_process_alive", lambda _pane: True)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.fit_session_to_pane",
        lambda session, pane: events.append(("fit", session, pane)) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.respawn_pane",
        lambda pane, _cmd: events.append(("respawn", pane)) or True,
    )
    assert app._attach_in_right_pane("cx-new", steal_focus=False) is True
    assert events == [
        ("fit", "cx-new", "%5"),
        ("respawn", "%5"),
    ]
    assert app._primary_slot.agent_tmux_name == "cx-new"
    assert app._primary_slot.mode_key == "codex"


def test_first_attach_creates_detached_pane_then_fits_and_respawns(monkeypatch):
    _patch_nested_target(monkeypatch)
    app = _bare_app()
    app._set_active_tmux_target = MagicMock()
    app._set_railmux_focus = MagicMock()
    app._schedule_scroll_acceleration = MagicMock()
    app._install_tmux_bindings = MagicMock()
    app._check_agent_slot_size = MagicMock()
    events = []

    def split(cmd, **kwargs):
        events.append(("split", cmd, kwargs))
        return "%8"

    monkeypatch.setattr("railmux.ui.app.tmux_ctl.split_window_h", split)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.fit_session_to_pane",
        lambda session, pane: events.append(("fit", session, pane)) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.respawn_pane",
        lambda pane, _cmd: events.append(("respawn", pane)) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.select_pane",
        lambda pane: events.append(("select", pane)) or True,
    )
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_alive", lambda pane: pane == "%8")
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.pane_process_alive",
        lambda pane: pane == "%8")

    assert app._attach_in_right_pane("cc-new") is True
    assert events == [
        ("split", "while :; do sleep 3600; done",
         {"size_percent": 70, "detached": True}),
        ("fit", "cc-new", "%8"),
        ("respawn", "%8"),
        ("select", "%8"),
    ]


def test_failed_first_respawn_removes_new_outer_pane(monkeypatch):
    _patch_nested_target(monkeypatch)
    app = _bare_app()
    app._check_agent_slot_size = MagicMock()
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.split_window_h",
        lambda _cmd, **_kwargs: "%8")
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.fit_session_to_pane", lambda *_args: True)
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.respawn_pane", lambda *_args: False)
    killed = []
    monkeypatch.setattr(
        "railmux.ui.app.tmux_ctl.kill_pane",
        lambda pane: killed.append(pane) or True,
    )

    assert app._attach_in_right_pane("cc-new") is False
    assert killed == ["%8"]
    assert app._primary_slot.pane_id is None


def test_keymap_references_f9():
    """Verify the keymap entry was updated from F3 to F9."""
    from railmux.ui.keymap import BINDINGS
    fullscreen = next(b for b in BINDINGS if b.desc == "sidebar")
    assert fullscreen.hint == "F9"
