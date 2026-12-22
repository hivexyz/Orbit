"""统一 CLI：接入组件通过 orbit 子命令调用，并保留旧入口。"""

import subprocess
import sys

import pytest


def test_orbit_install_help_works_outside_project(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-m", "orbit", "install", "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--installation-id" in completed.stdout
    assert "--engine-version" in completed.stdout


def test_orbit_installation_help_lists_all_commands(tmp_path):
    completed = subprocess.run(
        [sys.executable, "-m", "orbit", "--help"],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    for command in ("install", "sync", "status", "import-skill", "remove"):
        assert command in completed.stdout


def test_orbit_cli_dispatches_installation_without_loading_settings(monkeypatch):
    from orbit.entrypoints import cli as orbit_cli

    called = {}

    def fake_run(args, parser):
        called["command"] = args.command
        called["profile"] = args.profile
        return 0

    monkeypatch.setattr(orbit_cli, "run_installation_command", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orbit",
            "install",
            "--profile",
            "profile.json",
            "--server",
            "http://127.0.0.1:8000",
            "--token",
            "test-token",
            "--installation-id",
            "install-test",
            "--config-dir",
            "config",
            "--state-dir",
            "state",
        ],
    )
    with pytest.raises(SystemExit) as raised:
        orbit_cli.main()
    assert raised.value.code == 0
    assert called == {"command": "install", "profile": "profile.json"}


def test_stale_orbit_hook_marker_is_ignored(monkeypatch):
    import argparse
    import io

    from orbit.installation import cli as installation_cli

    calls = []

    class FakeComponent:
        installation_id = "install-new"

        def handle_hook(self, event, payload):
            calls.append(event)
            return {"critical": False}

        def close(self):
            pass

    monkeypatch.setattr(
        installation_cli.InstallationComponent,
        "from_profile",
        classmethod(lambda cls, path: FakeComponent()),
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    installation_cli.add_installation_commands(subparsers)
    args = parser.parse_args(
        [
            "hook",
            "--profile",
            "/tmp/profile.json",
            "--event",
            "Stop",
            "--orbit-managed",
            "install-old",
        ]
    )
    assert installation_cli.run_installation_command(args, parser) == 0
    assert calls == []


def test_install_starts_background_worker_and_sync(monkeypatch, capsys, tmp_path):
    import argparse
    import json

    from orbit.installation import cli as installation_cli

    calls = []

    class FakeComponent:
        def close(self):
            calls.append("closed")

    def fake_install(cls, *args, **kwargs):
        return FakeComponent(), {"probe": {"verified": True}, "hooks": {}}

    def fake_start(profile, state_dir, name, command_args):
        calls.append((name, list(command_args)))
        return {"started": True, "pid": 123, "log": str(state_dir / f"{name}.log")}

    monkeypatch.setattr(
        installation_cli.InstallationComponent, "install", classmethod(fake_install)
    )
    monkeypatch.setattr(installation_cli, "start_background", fake_start)
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    installation_cli.add_installation_commands(subparsers)
    args = parser.parse_args(
        [
            "install",
            "--profile",
            str(tmp_path / "profile.json"),
            "--server",
            "http://127.0.0.1:8010",
            "--token",
            "t" * 32,
            "--installation-id",
            "install-test",
            "--config-dir",
            str(tmp_path / "config"),
            "--state-dir",
            str(tmp_path / "state"),
            "--start-worker",
            "--start-sync",
        ]
    )
    assert installation_cli.run_installation_command(args, parser) == 0
    assert "closed" in calls
    assert ("worker", ["work"]) in calls
    assert ("sync", ["sync", "--watch"]) in calls
    output = json.loads(capsys.readouterr().out)
    assert output["worker"]["pid"] == 123
    assert output["sync"]["pid"] == 123


def test_start_background_reuses_live_pid(monkeypatch, tmp_path):
    from orbit.installation import daemon

    spawned = []

    class FakeProcess:
        pid = 4321

    def fake_popen(command, **kwargs):
        spawned.append((command, kwargs))
        return FakeProcess()

    monkeypatch.setattr(daemon.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(daemon, "_pid_alive", lambda pid: pid == 4321)
    profile = tmp_path / "profile.json"
    profile.write_text("{}", encoding="utf-8")
    first = daemon.start_background(profile, tmp_path, "worker", ["work"])
    second = daemon.start_background(profile, tmp_path, "worker", ["work"])
    assert first["started"] is True and first["pid"] == 4321
    assert second["started"] is False and second["already_running"] is True
    assert len(spawned) == 1
    assert (tmp_path / "worker.pid").read_text(encoding="utf-8") == "4321"
    assert "--profile" in spawned[0][0]


def test_legacy_orbit_install_module_remains_available():
    completed = subprocess.run(
        [sys.executable, "-m", "orbit.installation", "--help"],
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    for command in ("install", "sync", "status", "import-skill", "remove"):
        assert command in completed.stdout
