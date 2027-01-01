from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

from railmux import __version__
from railmux import windows_bootstrap
from railmux.entrypoint import main as entrypoint_main
from railmux.windows_bootstrap import main
from railmux.windows_msys2 import MSYS2_RUNTIME_ID, Msys2Runtime


def test_msys_version_probe_skips_interactive_cli_import(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "railmux.cli", None)
    monkeypatch.setattr(sys, "argv", ["railmux", "--version"])
    assert entrypoint_main(platform_name="posix") == 0
    assert capsys.readouterr().out == f"railmux {__version__}\n"


def test_windows_version_does_not_probe_or_install(capsys):
    finder = MagicMock(side_effect=AssertionError("runtime probe was unexpected"))

    assert main(["--version"], runtime_finder=finder, version_info=(3, 10)) == 0

    assert capsys.readouterr().out == (
        f"railmux {__version__} (Windows MSYS2 bootstrap)\n"
    )
    finder.assert_not_called()


def test_windows_help_describes_shared_native_provider_data(capsys):
    finder = MagicMock(side_effect=AssertionError("runtime probe was unexpected"))

    assert main(["--help"], runtime_finder=finder, version_info=(3, 10)) == 0

    output = capsys.readouterr().out
    assert "managed MSYS2/tmux" in output
    assert "Windows-native" in output
    assert "runtime status" in output
    assert "runtime uninstall" in output
    assert "runtime prune" in output
    assert "--verbose" in output
    finder.assert_not_called()


def test_public_entrypoint_selects_windows_before_posix_import(capsys):
    result = entrypoint_main(["--version"], platform_name="nt")

    if sys.version_info < (3, 10):
        assert result == 2
        assert "Railmux for Windows requires Python 3.10" in capsys.readouterr().err
        return
    assert result == 0
    assert capsys.readouterr().out.endswith("(Windows MSYS2 bootstrap)\n")


def test_windows_requires_python_310_before_runtime_probe(capsys):
    finder = MagicMock(side_effect=AssertionError("runtime probe was unexpected"))

    assert main([], runtime_finder=finder, version_info=(3, 9, 19)) == 2

    assert "Python 3.10 or newer" in capsys.readouterr().err
    finder.assert_not_called()


def test_noninteractive_missing_runtime_is_actionable_and_never_installs(capsys):
    assert main(
        ["doctor"],
        environ={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
        runtime_finder=lambda **_kwargs: None,
        stdin_isatty=lambda: False,
        version_info=(3, 10),
    ) == 2

    output = capsys.readouterr().out
    assert "managed runtime was not entered" in output
    assert "Managed Windows runtime: not ready" in output
    assert "railmux runtime install" in output


def test_runtime_status_reports_missing_without_installing(capsys):
    environ = {"LOCALAPPDATA": r"C:\Users\u\AppData\Local"}
    result = main(
        ["runtime", "status"],
        environ=environ,
        runtime_finder=lambda **_kwargs: None,
        version_info=(3, 10),
    )

    assert result == 1
    output = capsys.readouterr().out
    assert "Status: not installed" in output
    assert "Provider data: shared" in output
    data_root = windows_bootstrap.managed_windows_data_root(environ)
    assert f"Data root: {data_root}" in output
    assert f"Install logs: {data_root / 'logs'}" in output


def test_runtime_status_json_exposes_the_actual_packaged_python_log_root(
    capsys, tmp_path, monkeypatch
):
    data_root = tmp_path / ".railmux" / "windows"
    monkeypatch.setattr(
        windows_bootstrap,
        "managed_windows_data_root",
        lambda _environ: data_root,
    )

    assert main(
        ["runtime", "status", "--json"],
        environ={
            "LOCALAPPDATA": str(tmp_path / "AppData" / "Local"),
            "USERPROFILE": str(tmp_path),
        },
        runtime_finder=lambda **_kwargs: None,
        version_info=(3, 10),
    ) == 1

    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["data_root"] == str(data_root)
    assert snapshot["log_directory"] == str(data_root / "logs")


def test_runtime_status_labels_user_owned_override(capsys, tmp_path):
    runtime = Msys2Runtime(tmp_path / "user-msys", managed=False)

    result = main(
        ["runtime", "status"],
        environ={"RAILMUX_MSYS2_ROOT": str(runtime.root)},
        runtime_finder=lambda **_kwargs: runtime,
        version_info=(3, 10),
    )

    assert result == 0
    output = capsys.readouterr().out
    assert f"Runtime: user-owned override at {runtime.root}" in output
    assert "Managed location:" not in output


def test_runtime_install_accepts_verbose_and_yes_in_either_order(
    tmp_path, monkeypatch
):
    runtime = Msys2Runtime(tmp_path / "managed", managed=True)
    calls = []

    def install(**kwargs):
        calls.append(kwargs)
        return runtime

    monkeypatch.setattr(windows_bootstrap, "install_managed_runtime", install)

    assert main(
        ["runtime", "install", "--verbose", "--yes"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: None,
        version_info=(3, 10),
    ) == 0

    assert calls[0]["verbose"] is True


def test_runtime_install_rejects_duplicate_or_unknown_logging_flags(capsys):
    for arguments in (
        ["runtime", "install", "--verbose", "--verbose"],
        ["runtime", "install", "--debug"],
    ):
        assert main(
            arguments,
            runtime_finder=lambda **_kwargs: None,
            version_info=(3, 10),
        ) == 2

    assert capsys.readouterr().err.count("[--yes] [--verbose]") == 2


def test_runtime_uninstall_dry_run_never_applies(tmp_path, monkeypatch, capsys):
    root = tmp_path / "runtime"
    cache = tmp_path / "cache"
    runtime = Msys2Runtime(root, managed=True)
    monkeypatch.setattr(
        windows_bootstrap,
        "plan_managed_runtime_uninstall",
        lambda **_kwargs: SimpleNamespace(root=root, cache=cache),
    )
    apply = MagicMock(side_effect=AssertionError("dry run must not remove"))
    monkeypatch.setattr(
        windows_bootstrap, "apply_managed_runtime_uninstall", apply)

    assert main(
        ["runtime", "uninstall", "--dry-run"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: runtime,
        version_info=(3, 10),
    ) == 0

    assert "Dry run only" in capsys.readouterr().out
    apply.assert_not_called()


def test_runtime_uninstall_yes_removes_without_second_prompt(
    tmp_path, monkeypatch, capsys,
):
    root = tmp_path / "runtime"
    plan = SimpleNamespace(root=root, cache=None)
    runtime = Msys2Runtime(root, managed=True)
    monkeypatch.setattr(
        windows_bootstrap,
        "plan_managed_runtime_uninstall",
        lambda **_kwargs: plan,
    )
    apply = MagicMock(return_value=plan)
    monkeypatch.setattr(
        windows_bootstrap, "apply_managed_runtime_uninstall", apply)

    assert main(
        ["runtime", "uninstall", "--yes"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: runtime,
        input_fn=lambda _prompt: (_ for _ in ()).throw(
            AssertionError("--yes must not prompt")
        ),
        version_info=(3, 10),
    ) == 0

    apply.assert_called_once_with(plan, environ={"LOCALAPPDATA": str(tmp_path)})
    assert "pip uninstall railmux" in capsys.readouterr().out


def test_runtime_install_consent_describes_updates_and_private_disk(capsys):
    assert main(
        ["runtime", "install"],
        environ={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
        runtime_finder=lambda **_kwargs: None,
        input_fn=lambda prompt: (print(prompt), "n")[1],
        version_info=(3, 10),
    ) == 2

    output = capsys.readouterr().out
    assert "required updates and packages" in output
    assert "complete private MSYS2 compatibility wrapper" in output
    assert "including tmux and Python" in output
    assert "700 MB or more" in output
    assert "private disk space" in output


def test_matching_current_private_base_installs_app_layer_without_prompt(
    tmp_path, monkeypatch, capsys
):
    root = tmp_path / "Railmux" / "runtimes" / "shared" / MSYS2_RUNTIME_ID
    installed = Msys2Runtime(root, managed=True, app_name=f"railmux-{__version__}")
    install = MagicMock(return_value=installed)
    monkeypatch.setattr(windows_bootstrap, "install_managed_runtime", install)
    monkeypatch.setattr(
        windows_bootstrap,
        "reusable_managed_base_candidate",
        lambda _environ: root,
    )

    assert main(
        ["runtime", "install"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: None,
        input_fn=lambda _prompt: (_ for _ in ()).throw(
            AssertionError("reuse must not prompt")
        ),
        version_info=(3, 10),
    ) == 0

    assert install.call_args.kwargs["reuse_only"] is True
    assert "only the Railmux" in capsys.readouterr().out


def test_noninteractive_doctor_never_installs_from_reusable_base(
    tmp_path, monkeypatch
):
    runtime = Msys2Runtime(
        tmp_path / "managed",
        managed=True,
        app_name=f"railmux-{__version__}",
    )
    install = MagicMock(return_value=runtime)
    monkeypatch.setattr(windows_bootstrap, "install_managed_runtime", install)
    monkeypatch.setattr(
        windows_bootstrap,
        "reusable_managed_base_candidate",
        lambda _environ: runtime.root,
    )
    process = MagicMock()
    process.wait.return_value = 0

    assert main(
        ["doctor"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: None,
        popen=MagicMock(return_value=process),
        input_fn=lambda _prompt: (_ for _ in ()).throw(
            AssertionError("reuse must not prompt")
        ),
        stdin_isatty=lambda: False,
        version_info=(3, 10),
    ) == 2

    install.assert_not_called()


def test_missing_runtime_remote_doctor_reports_that_probe_was_not_run(capsys):
    assert main(
        ["doctor", "--remote", "private-host"],
        environ={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
        runtime_finder=lambda **_kwargs: None,
        version_info=(3, 10),
    ) == 2

    output = capsys.readouterr().out
    assert "Remote preflight: not run" in output
    assert "private-host" not in output


def test_missing_runtime_doctor_json_keeps_doctor_schema(capsys):
    assert main(
        ["doctor", "--json"],
        environ={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
        runtime_finder=lambda **_kwargs: None,
        version_info=(3, 10),
    ) == 2

    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["schema_version"] == 6
    assert snapshot["status"] == "runtime_not_installed"
    assert snapshot["managed_windows"]["schema"] == 3
    assert "schema" not in snapshot


def test_ready_runtime_receives_exact_argv_and_child_environment(tmp_path):
    root = tmp_path / "msys"
    bash = root / "usr" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_bytes(b"fixture")
    runtime = Msys2Runtime(root, managed=False)
    process = MagicMock()
    process.wait.return_value = 17
    popen = MagicMock(return_value=process)
    arguments = ["ssh", "user@example", "--ssh-args=-J jump host", "开发"]

    result = main(
        arguments,
        environ={"PATH": r"C:\Windows", "USERPROFILE": r"C:\Users\用户"},
        runtime_finder=lambda **_kwargs: runtime,
        popen=popen,
        version_info=(3, 10),
    )

    assert result == 17
    assert popen.call_args.args[0][-len(arguments) :] == arguments
    assert popen.call_args.kwargs["env"]["HOME"] == r"C:\Users\用户"


def test_ready_runtime_forwards_local_and_remote_config_doctor_exactly(tmp_path):
    root = tmp_path / "msys"
    bash = root / "usr" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_bytes(b"fixture")
    runtime = Msys2Runtime(root, managed=True, app_name=f"railmux-{__version__}")
    commands = (
        ["config"],
        ["config", "--remote", "user@host", "--remote-platform", "windows"],
        ["doctor", "--json"],
        ["doctor", "--remote", "user@host", "--remote-platform", "windows"],
    )

    for arguments in commands:
        process = MagicMock()
        process.wait.return_value = 0
        popen = MagicMock(return_value=process)

        assert main(
            arguments,
            environ={"USERPROFILE": r"C:\Users\用户"},
            runtime_finder=lambda **_kwargs: runtime,
            popen=popen,
            version_info=(3, 10),
        ) == 0
        assert popen.call_args.args[0][-len(arguments):] == arguments
        child = popen.call_args.kwargs["env"]
        assert child["RAILMUX_WINDOWS_RUNTIME"] == "msys2"
        assert child["RAILMUX_MSYS2_APP_ID"] == f"railmux-{__version__}"


def test_ctrl_c_does_not_kill_the_msys_handoff(tmp_path):
    root = tmp_path / "msys"
    bash = root / "usr" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_bytes(b"fixture")
    runtime = Msys2Runtime(root, managed=False)
    process = MagicMock()
    process.wait.side_effect = [KeyboardInterrupt, 23]
    popen = MagicMock(return_value=process)

    assert main(
        [],
        environ={},
        runtime_finder=lambda **_kwargs: runtime,
        popen=popen,
        version_info=(3, 10),
    ) == 23

    process.kill.assert_not_called()
    process.terminate.assert_not_called()


def _busy_legacy_activity(*, providers=2):
    return {
        "schema": 1,
        "status": "blocked",
        "migration": "restart_required",
        "legacy_generation_count": 1,
        "busy_generation_count": 1,
        "process_count": 4,
        "tmux_process_count": 1,
        "provider_process_count": providers,
        "unreachable_generation_count": 1,
        "generations": [],
    }


def test_ready_runtime_refuses_busy_previous_generation(tmp_path, capsys):
    runtime = Msys2Runtime(tmp_path / "current", managed=True)
    popen = MagicMock(side_effect=AssertionError("runtime must not start"))
    runtime_finder = MagicMock(return_value=runtime)

    assert main(
        [],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=runtime_finder,
        legacy_activity_finder=lambda **_kwargs: _busy_legacy_activity(),
        popen=popen,
        version_info=(3, 10),
    ) == 2

    output = capsys.readouterr().err
    assert "previous Railmux Windows runtime generation is still active" in output
    assert "restart Windows" in output
    assert "do not delete provider or lease locks" in output
    runtime_finder.assert_not_called()
    popen.assert_not_called()


def test_ready_runtime_inventory_is_reused_for_one_launch(tmp_path):
    runtime = Msys2Runtime(tmp_path / "current", managed=True)
    clear = {
        "schema": 1,
        "status": "clear",
        "migration": "ready",
        "legacy_generation_count": 1,
        "busy_generation_count": 0,
        "process_count": 0,
        "tmux_process_count": 0,
        "provider_process_count": 0,
        "unreachable_generation_count": 0,
        "generations": [],
    }
    activity = MagicMock(return_value=clear)
    process = MagicMock()
    process.wait.return_value = 0

    assert main(
        [],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: runtime,
        legacy_activity_finder=activity,
        popen=MagicMock(return_value=process),
        version_info=(3, 10),
    ) == 0

    activity.assert_called_once_with(environ={"LOCALAPPDATA": str(tmp_path)})


def test_doctor_reports_busy_previous_generation_without_starting_ui(tmp_path):
    runtime = Msys2Runtime(tmp_path / "current", managed=True)
    process = MagicMock()
    process.wait.return_value = 0
    popen = MagicMock(return_value=process)

    assert main(
        ["doctor", "--json"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: runtime,
        legacy_activity_finder=lambda **_kwargs: _busy_legacy_activity(),
        popen=popen,
        version_info=(3, 10),
    ) == 0

    child_env = popen.call_args.kwargs["env"]
    payload = json.loads(child_env["RAILMUX_WINDOWS_LEGACY_RUNTIME_STATUS"])
    assert payload["status"] == "blocked"
    assert payload["provider_process_count"] == 2


def test_config_remains_available_when_previous_generation_is_busy(tmp_path):
    runtime = Msys2Runtime(tmp_path / "current", managed=True)
    process = MagicMock()
    process.wait.return_value = 0
    popen = MagicMock(return_value=process)

    assert main(
        ["config"],
        environ={"LOCALAPPDATA": str(tmp_path)},
        runtime_finder=lambda **_kwargs: runtime,
        legacy_activity_finder=lambda **_kwargs: _busy_legacy_activity(providers=0),
        popen=popen,
        version_info=(3, 10),
    ) == 0
    popen.assert_called_once()
