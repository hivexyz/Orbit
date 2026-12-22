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


def test_service_command_routes_to_service_module(monkeypatch, capsys, tmp_path):
    import argparse
    import json

    from orbit.installation import cli as installation_cli

    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps({"installation_id": "install-cli", "state_dir": str(tmp_path / "state")}),
        encoding="utf-8",
    )
    called = {}

    def fake_install(path, state_dir, roles):
        called.update(profile=path, state_dir=state_dir, roles=tuple(roles))
        return {"system": "Linux", "services": [{"role": "worker", "installed": True}]}

    monkeypatch.setattr(installation_cli, "install_services", fake_install)
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    installation_cli.add_installation_commands(subparsers)
    args = parser.parse_args(
        [
            "service",
            "install",
            "--profile",
            str(profile),
            "--role",
            "worker",
        ]
    )
    assert installation_cli.run_installation_command(args, parser) == 0
    assert called == {
        "profile": profile.resolve(),
        "state_dir": tmp_path / "state",
        "roles": ("worker",),
    }
    output = json.loads(capsys.readouterr().out)
    assert output["services"][0]["installed"] is True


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
    assert first["supervised"] is True
    assert second["started"] is False and second["already_running"] is True
    assert len(spawned) == 1
    assert (tmp_path / "worker.pid").read_text(encoding="utf-8") == "4321"
    command = spawned[0][0]
    assert "supervise" in command
    assert command[command.index("--") + 1 :] == ["work"]
    assert "--profile" in command


def test_supervise_command_routes_to_supervisor(monkeypatch, tmp_path):
    import argparse

    from orbit.installation import cli as installation_cli

    called = {}

    def fake_run(profile, state_dir, name, child_args, *, restart_delay):
        called.update(
            profile=profile,
            state_dir=state_dir,
            name=name,
            child_args=list(child_args),
            restart_delay=restart_delay,
        )
        return 0

    monkeypatch.setattr(installation_cli, "run_supervisor", fake_run)
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    installation_cli.add_installation_commands(subparsers)
    args = parser.parse_args(
        [
            "supervise",
            "--profile",
            str(tmp_path / "profile.json"),
            "--name",
            "worker",
            "--state-dir",
            str(tmp_path),
            "--restart-delay",
            "0.5",
            "--",
            "work",
        ]
    )
    assert installation_cli.run_installation_command(args, parser) == 0
    assert called == {
        "profile": tmp_path / "profile.json",
        "state_dir": tmp_path,
        "name": "worker",
        "child_args": ["work"],
        "restart_delay": 0.5,
    }


def test_supervise_detach_starts_background(monkeypatch, capsys, tmp_path):
    import argparse
    import json

    from orbit.installation import cli as installation_cli

    called = {}

    def fake_start(profile, state_dir, name, child_args):
        called.update(
            profile=profile,
            state_dir=state_dir,
            name=name,
            child_args=list(child_args),
        )
        return {"started": True, "supervised": True, "pid": 123}

    monkeypatch.setattr(installation_cli, "start_background", fake_start)
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    installation_cli.add_installation_commands(subparsers)
    args = parser.parse_args(
        [
            "supervise",
            "--detach",
            "--profile",
            str(tmp_path / "profile.json"),
            "--name",
            "worker",
            "--state-dir",
            str(tmp_path),
            "--",
            "work",
        ]
    )
    assert installation_cli.run_installation_command(args, parser) == 0
    assert called == {
        "profile": (tmp_path / "profile.json").resolve(),
        "state_dir": tmp_path,
        "name": "worker",
        "child_args": ["work"],
    }
    output = json.loads(capsys.readouterr().out)
    assert output["pid"] == 123 and output["supervised"] is True


def test_supervisor_restarts_child_with_backoff(monkeypatch, tmp_path):
    from orbit.installation import daemon

    spawned = []
    sleeps = []

    class FakeProcess:
        next_pid = 5000

        def __init__(self):
            type(self).next_pid += 1
            self.pid = type(self).next_pid
            self.returncode = 1

        def poll(self):
            return self.returncode

        def wait(self):
            return self.returncode

        def terminate(self):
            pass

        def kill(self):
            pass

    def fake_popen(command, **kwargs):
        spawned.append((command, kwargs))
        return FakeProcess()

    def fake_sleep(stop_event, delay):
        sleeps.append(delay)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt()

    monkeypatch.setattr(daemon.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(daemon, "_sleep_or_stop", fake_sleep)
    profile = tmp_path / "profile.json"
    result = daemon.run_supervisor(
        profile,
        tmp_path,
        "worker",
        ["work"],
        restart_delay=0.01,
        max_delay=0.04,
    )
    assert result == 0
    assert len(spawned) == 2
    assert spawned[0][0][-3:] == ["work", "--profile", str(profile)]
    assert sleeps == [0.01, 0.02]
    assert not (tmp_path / "worker.pid").exists()
    assert not (tmp_path / "worker.child.pid").exists()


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
