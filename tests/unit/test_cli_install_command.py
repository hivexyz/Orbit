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
