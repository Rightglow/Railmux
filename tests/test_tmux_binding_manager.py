"""Crash/concurrency safety for shared Railmux tmux bindings."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from railmux import tmux_ctl
from railmux.tmux_binding_manager import SharedTmuxBindingManager


def _snapshot(*panes: str) -> tmux_ctl.ServerSnapshot:
    return tmux_ctl.ServerSnapshot(
        sessions=frozenset({"railmux"}), panes=frozenset(panes))


def _install_mocks(monkeypatch, tmp_path):
    backup = {"F8": "original-f8", "F9": None}
    prefix_backup = {"Tab": None}
    right_click_backup = {
        "MouseDown3Pane": "bind-key -T root MouseDown3Pane display-menu",
    }
    status_click_backup = {
        "MouseDown1Status":
        "bind-key -T root MouseDown1Status select-window -t =",
        "MouseDown1Control0": None,
        "MouseDown1Control1": None,
        "MouseDown1Control2": None,
        "MouseDown1Control3": None,
        "MouseDown1Control4": None,
    }
    termux_tap_backup = {
        "MouseDown1Pane": (
            "bind-key -T root MouseDown1Pane "
            "select-pane -t = ; send-keys -M"
        ),
    }
    monkeypatch.setattr(
        "railmux.tmux_binding_manager.restart_state.runtime_state_dir",
        lambda: tmp_path,
    )
    monkeypatch.setattr(
        tmux_ctl, "server_snapshot", lambda: _snapshot("%1", "%2"))
    monkeypatch.setattr(
        tmux_ctl, "cleanup_stale_selection_markers", lambda _live: None)
    monkeypatch.setattr(
        tmux_ctl,
        "pane_identity",
        lambda pane: SimpleNamespace(window_id=f"@{pane.removeprefix('%')}")
        if pane in {"%1", "%2"} else None,
    )
    monkeypatch.setattr(
        tmux_ctl, "prepare_root_function_bindings", lambda: backup)
    monkeypatch.setattr(
        tmux_ctl, "prepare_prefix_target_binding", lambda: prefix_backup)
    monkeypatch.setattr(
        tmux_ctl, "prepare_root_right_click_binding",
        lambda: right_click_backup,
    )
    monkeypatch.setattr(
        tmux_ctl, "prepare_selection_mode_hook", lambda: 9000)
    monkeypatch.setattr(
        tmux_ctl, "prepare_root_status_click_binding",
        lambda: status_click_backup,
    )
    monkeypatch.setattr(
        tmux_ctl, "prepare_root_termux_tap_binding",
        lambda: termux_tap_backup,
    )
    monkeypatch.setattr(
        tmux_ctl, "read_root_function_bindings", lambda: backup)
    monkeypatch.setattr(
        tmux_ctl, "read_prefix_target_binding", lambda: prefix_backup)
    monkeypatch.setattr(
        tmux_ctl, "read_root_right_click_binding",
        lambda: right_click_backup,
    )
    monkeypatch.setattr(
        tmux_ctl, "read_root_status_click_binding",
        lambda: status_click_backup,
    )
    monkeypatch.setattr(
        tmux_ctl, "read_root_termux_tap_binding",
        lambda: termux_tap_backup,
    )
    install = MagicMock(return_value=True)
    restore = MagicMock()
    install.prefix = MagicMock(return_value=True)
    install.right_click = MagicMock(return_value=True)
    install.selection_hook = MagicMock(return_value=True)
    install.status_click = MagicMock(return_value=True)
    install.termux_tap = MagicMock(return_value=True)
    restore.prefix = MagicMock()
    restore.right_click = MagicMock()
    restore.selection_hook = MagicMock()
    restore.status_click = MagicMock()
    restore.termux_tap = MagicMock()
    set_controller = MagicMock(return_value=True)
    unset_controller = MagicMock(return_value=True)
    monkeypatch.setattr(tmux_ctl, "set_root_function_forwarding", install)
    monkeypatch.setattr(tmux_ctl, "restore_root_function_bindings", restore)
    monkeypatch.setattr(
        tmux_ctl, "set_prefix_target_binding", install.prefix)
    monkeypatch.setattr(
        tmux_ctl, "restore_prefix_target_binding", restore.prefix)
    monkeypatch.setattr(
        tmux_ctl, "set_root_right_click_forwarding", install.right_click)
    monkeypatch.setattr(
        tmux_ctl, "restore_root_right_click_binding", restore.right_click)
    monkeypatch.setattr(
        tmux_ctl, "set_selection_mode_hook", install.selection_hook)
    monkeypatch.setattr(
        tmux_ctl, "restore_selection_mode_hook", restore.selection_hook)
    monkeypatch.setattr(
        tmux_ctl, "set_root_status_click_forwarding", install.status_click)
    monkeypatch.setattr(
        tmux_ctl, "restore_root_status_click_binding", restore.status_click)
    monkeypatch.setattr(
        tmux_ctl, "set_root_termux_tap_forwarding", install.termux_tap)
    monkeypatch.setattr(
        tmux_ctl, "restore_root_termux_tap_binding", restore.termux_tap)
    monkeypatch.setattr(
        tmux_ctl, "root_function_bindings_owned_by", lambda _token: True)
    monkeypatch.setattr(
        tmux_ctl, "prefix_target_binding_owned_by", lambda _token: True)
    monkeypatch.setattr(
        tmux_ctl, "root_right_click_binding_owned_by", lambda _token: True)
    monkeypatch.setattr(
        tmux_ctl, "selection_mode_hook_is_absent_or_owned",
        lambda _index, _token: True,
    )
    monkeypatch.setattr(
        tmux_ctl, "selection_mode_hook_owned_by",
        lambda _index, _token: True,
    )
    monkeypatch.setattr(
        tmux_ctl, "root_status_click_binding_is_original_or_owned",
        lambda _binding, _original, _token: True,
    )
    monkeypatch.setattr(
        tmux_ctl, "root_status_click_binding_owned_by", lambda _token: True)
    monkeypatch.setattr(
        tmux_ctl, "root_termux_tap_binding_is_original_or_owned",
        lambda _binding, _original, _token: True,
    )
    monkeypatch.setattr(
        tmux_ctl, "root_termux_tap_binding_owned_by", lambda _token: True)
    monkeypatch.setattr(tmux_ctl, "set_window_user_option", set_controller)
    monkeypatch.setattr(
        tmux_ctl, "unset_window_user_option_if_value", unset_controller)
    return backup, install, restore, set_controller, unset_controller


def test_multiple_owners_share_install_and_last_owner_restores(
        monkeypatch, tmp_path):
    backup, install, restore, set_controller, unset_controller = (
        _install_mocks(monkeypatch, tmp_path))
    first = SharedTmuxBindingManager("server", "%1")
    second = SharedTmuxBindingManager("server", "%2")

    assert first.open()
    assert second.open()
    assert install.call_count == 1
    assert install.prefix.call_count == 1
    assert install.right_click.call_count == 1
    assert install.selection_hook.call_count == 1
    assert install.status_click.call_count == 1
    assert install.termux_tap.call_count == 1
    assert set_controller.call_count == 2
    first.close()
    restore.assert_not_called()
    second.close()

    assert unset_controller.call_count == 2
    restore.assert_called_once()
    restore.prefix.assert_called_once()
    restore.right_click.assert_called_once()
    restore.selection_hook.assert_called_once()
    restore.status_click.assert_called_once()
    restore.termux_tap.assert_called_once()
    assert restore.call_args.args[0] == backup


def test_registration_publishes_all_capabilities_atomically(
        monkeypatch, tmp_path):
    _install_mocks(monkeypatch, tmp_path)

    class ObservedManager(SharedTmuxBindingManager):
        def __setattr__(self, name, value):
            if name == "_registered" and value:
                assert self._prefix_tab_managed
                assert self._right_click_managed
                assert self._selection_hook_managed
                assert self._selection_hook_index == 9000
                assert self._status_click_managed
                assert self._termux_tap_managed
            super().__setattr__(name, value)

    first = ObservedManager("server", "%1")
    second = ObservedManager("server", "%2")

    # Cover both a fresh transaction and publication from an existing shared
    # transaction. Before publication every public capability stays false.
    assert not first.status_navigation_available
    assert first.open()
    assert second.open()


def test_dead_owner_is_pruned_by_successor(monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    crashed = SharedTmuxBindingManager("server", "%1")
    assert crashed.open()
    monkeypatch.setattr(
        tmux_ctl, "server_snapshot", lambda: _snapshot("%2"))
    successor = SharedTmuxBindingManager("server", "%2")

    assert successor.open()
    assert install.call_count == 1
    successor.close()

    restore.assert_called_once()


def test_v1_function_lease_upgrades_in_place_with_new_bindings(
        monkeypatch, tmp_path):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    state["version"] = 1
    del state["prefix_tab_backup"]
    del state["prefix_tab_managed"]
    del state["right_click_backup"]
    del state["right_click_managed"]
    state_path.write_text(json.dumps(state))
    prefix_calls = install.prefix.call_count

    def install_after_backup_is_durable(_backup, _token):
        persisted = json.loads(state_path.read_text())
        assert persisted["version"] == 13
        assert persisted["phase"] == "installing"
        assert persisted["prefix_tab_backup"] == {"Tab": None}
        assert persisted["right_click_backup"]["MouseDown3Pane"]
        assert persisted["selection_hook_index"] == 9000
        return True

    install.prefix.side_effect = install_after_backup_is_durable

    second = SharedTmuxBindingManager("server", "%2")

    assert second.open()
    upgraded = json.loads(state_path.read_text())
    assert upgraded["version"] == 13
    assert upgraded["prefix_tab_backup"] == {"Tab": None}
    assert upgraded["prefix_tab_managed"] is True
    assert upgraded["selection_hook_managed"] is True
    assert install.prefix.call_count == prefix_calls + 1


def test_prefix_failure_keeps_function_keys_active(monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    install.prefix.return_value = False
    manager = SharedTmuxBindingManager("server", "%1")

    assert manager.open()
    assert manager.target_toggle_available is False
    assert install.call_count == 1
    restore.assert_not_called()
    state = json.loads(manager._state_path.read_text())
    assert state["prefix_tab_managed"] is False

    manager.close()
    restore.assert_called_once()


def test_v4_lease_upgrades_status_click_after_durable_backup(
        monkeypatch, tmp_path):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    state["version"] = 4
    del state["status_click_backup"]
    del state["status_click_managed"]
    state_path.write_text(json.dumps(state))
    prior_calls = install.status_click.call_count

    def installed_after_backup(_backup, _token):
        persisted = json.loads(state_path.read_text())
        assert persisted["version"] == 13
        assert persisted["phase"] == "installing"
        assert persisted["status_click_backup"]["MouseDown1Status"]
        return True

    install.status_click.side_effect = installed_after_backup
    second = SharedTmuxBindingManager("server", "%2")

    assert second.open()
    assert second.status_navigation_available is True
    assert install.status_click.call_count == prior_calls + 1


@pytest.mark.parametrize("old_version", [5, 6])
def test_old_status_lease_reinstalls_internal_status_actions(
        monkeypatch, tmp_path, old_version):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    state["version"] = old_version
    state_path.write_text(json.dumps(state))
    prior_calls = install.status_click.call_count

    second = SharedTmuxBindingManager("server", "%2")

    assert second.open()
    assert json.loads(state_path.read_text())["version"] == 13
    assert install.status_click.call_count == prior_calls + 1


def test_v8_status_lease_captures_control_bindings_before_reinstall(
        monkeypatch, tmp_path):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    state["version"] = 8
    state["status_click_backup"] = {
        "MouseDown1Status":
        state["status_click_backup"]["MouseDown1Status"],
    }
    state_path.write_text(json.dumps(state))
    prior_calls = install.status_click.call_count

    second = SharedTmuxBindingManager("server", "%2")

    assert second.open()
    persisted = json.loads(state_path.read_text())
    assert persisted["version"] == 13
    assert set(persisted["status_click_backup"]) == {
        "MouseDown1Status",
        "MouseDown1Control0",
        "MouseDown1Control1",
        "MouseDown1Control2",
        "MouseDown1Control3",
        "MouseDown1Control4",
    }
    assert install.status_click.call_count == prior_calls + 1


def test_v9_status_lease_migrates_four_key_backup_to_v13(
        monkeypatch, tmp_path):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    original_token = state["token"]
    state["version"] = 9
    state["status_click_backup"] = {
        "MouseDown1Status": state["status_click_backup"]["MouseDown1Status"],
        "MouseDown1Control0": None,
        "MouseDown1Control1": None,
        "MouseDown1Control2": None,
    }
    state_path.write_text(json.dumps(state))
    prior_calls = install.status_click.call_count

    # Must load the v9 lease (never fall through to fresh prepare) and expand
    # the 4-key backup to all 6 keys via upgrade_root_status_click_binding.
    from railmux import tmux_ctl
    monkeypatch.setattr(
        tmux_ctl, "prepare_root_status_click_binding",
        lambda: (_ for _ in ()).throw(AssertionError("should not fresh-prepare")),
    )
    second = SharedTmuxBindingManager("server", "%2")
    assert second.open()
    assert second.status_navigation_available
    persisted = json.loads(state_path.read_text())
    assert persisted["version"] == 13
    assert persisted["token"] == original_token
    assert set(persisted["status_click_backup"]) == {
        "MouseDown1Status",
        "MouseDown1Control0",
        "MouseDown1Control1",
        "MouseDown1Control2",
        "MouseDown1Control3",
        "MouseDown1Control4",
    }
    assert install.status_click.call_count == prior_calls + 1


def test_v12_degraded_status_lease_recovers_on_v13_upgrade(
        monkeypatch, tmp_path):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    state["version"] = 12
    state["status_click_managed"] = False
    state["status_click_backup"] = {
        k: None for k in state["status_click_backup"]
    }
    state_path.write_text(json.dumps(state))
    prior_calls = install.status_click.call_count

    second = SharedTmuxBindingManager("server", "%2")
    assert second.open()
    assert second.status_navigation_available
    persisted = json.loads(state_path.read_text())
    assert persisted["version"] == 13
    assert persisted["status_click_managed"] is True
    assert install.status_click.call_count == prior_calls + 1


def test_v7_lease_upgrades_termux_tap_after_durable_backup(
        monkeypatch, tmp_path):
    _backup, install, _restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    state_path = first._state_path
    assert state_path is not None
    state = json.loads(state_path.read_text())
    state["version"] = 7
    del state["termux_tap_backup"]
    del state["termux_tap_managed"]
    state_path.write_text(json.dumps(state))
    prior_calls = install.termux_tap.call_count

    def installed_after_backup(_backup, _token):
        persisted = json.loads(state_path.read_text())
        assert persisted["version"] == 13
        assert persisted["phase"] == "installing"
        assert persisted["termux_tap_backup"]["MouseDown1Pane"]
        return True

    install.termux_tap.side_effect = installed_after_backup
    second = SharedTmuxBindingManager("server", "%2")

    assert second.open()
    assert second.termux_tap_available is True
    assert install.termux_tap.call_count == prior_calls + 1


def test_termux_tap_failure_disables_only_direct_prompt_touch(
        monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    install.termux_tap.return_value = False
    manager = SharedTmuxBindingManager("server", "%1")

    assert manager.open()
    assert manager.termux_tap_available is False
    assert manager.target_toggle_available is True
    assert manager.status_navigation_available is True
    state = json.loads(manager._state_path.read_text())
    assert state["termux_tap_managed"] is False

    manager.close()
    restore.assert_called_once()
    restore.termux_tap.assert_called_once()


def test_status_click_failure_disables_only_mouse_navigation(
        monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    install.status_click.return_value = False
    manager = SharedTmuxBindingManager("server", "%1")

    assert manager.open()
    assert manager.status_navigation_available is False
    assert manager.target_toggle_available is True
    state = json.loads(manager._state_path.read_text())
    assert state["status_click_managed"] is False

    manager.close()
    restore.assert_called_once()
    restore.status_click.assert_called_once()


def test_hook_failure_disables_only_selection_isolation(monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    install.selection_hook.return_value = False
    manager = SharedTmuxBindingManager("server", "%1")

    assert manager.open()
    assert manager.selection_isolation_available is False
    assert manager.target_toggle_available is True
    assert json.loads(manager._state_path.read_text())[
        "selection_hook_managed"] is False

    manager.close()
    restore.assert_called_once()
    restore.selection_hook.assert_called_once()


def test_stale_restored_transaction_reinstalls(monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    crashed = SharedTmuxBindingManager("server", "%1")
    assert crashed.open()
    monkeypatch.setattr(
        tmux_ctl, "server_snapshot", lambda: _snapshot("%2"))
    monkeypatch.setattr(
        tmux_ctl, "root_function_bindings_owned_by", lambda _token: False)
    successor = SharedTmuxBindingManager("server", "%2")

    assert successor.open()

    restore.assert_called_once()
    assert install.call_count == 2


def test_live_owner_and_user_reload_fails_closed(monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    monkeypatch.setattr(
        tmux_ctl, "root_function_bindings_owned_by", lambda _token: False)

    assert not SharedTmuxBindingManager("server", "%2").open()
    assert install.call_count == 1
    restore.assert_not_called()


def test_live_owner_and_status_binding_reload_fails_closed(
        monkeypatch, tmp_path):
    _backup, install, restore, _set, _unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    monkeypatch.setattr(
        tmux_ctl, "root_status_click_binding_owned_by",
        lambda _token: False,
    )

    assert not SharedTmuxBindingManager("server", "%2").open()
    assert install.status_click.call_count == 1
    restore.status_click.assert_not_called()


def test_busy_coordination_lock_never_blocks_startup(monkeypatch, tmp_path):
    _install_mocks(monkeypatch, tmp_path)
    holder = SharedTmuxBindingManager("server", "%1")
    contender = SharedTmuxBindingManager("server", "%2")

    with holder._locked():
        assert contender.open() is False


def test_join_save_failure_rolls_back_only_controller_option(
        monkeypatch, tmp_path):
    _backup, install, restore, _set, unset = _install_mocks(
        monkeypatch, tmp_path)
    first = SharedTmuxBindingManager("server", "%1")
    assert first.open()
    second = SharedTmuxBindingManager("server", "%2")
    monkeypatch.setattr(second, "_save", lambda _state: False)

    assert not second.open()

    assert install.call_count == 1
    restore.assert_not_called()
    unset.assert_called_once_with(
        "%2", tmux_ctl.RAILMUX_CONTROLLER_OPTION, "%2")


def test_same_window_owner_close_hands_controller_back(
        monkeypatch, tmp_path):
    _backup, _install, _restore, set_controller, _unset = _install_mocks(
        monkeypatch, tmp_path)
    monkeypatch.setattr(
        tmux_ctl,
        "pane_identity",
        lambda pane: SimpleNamespace(window_id="@shared"),
    )
    first = SharedTmuxBindingManager("server", "%1")
    second = SharedTmuxBindingManager("server", "%2")
    assert first.open()
    assert second.open()

    second.close()

    assert set_controller.call_args.args == (
        "@shared", tmux_ctl.RAILMUX_CONTROLLER_OPTION, "%1")
