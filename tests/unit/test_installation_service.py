"""跨平台自启动服务注册：命令生成、配置内容与安装/卸载流程。"""

import json
import plistlib
import subprocess
from pathlib import Path

import pytest

from orbit.installation import service


def _profile(tmp_path: Path) -> Path:
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "installation_id": "install_abc",
                "state_dir": str(tmp_path / "state"),
            }
        ),
        encoding="utf-8",
    )
    return profile


def test_service_definitions_for_all_platforms(tmp_path: Path):
    profile = _profile(tmp_path)
    state_dir = tmp_path / "state"
    expected = {
        "Windows": ("Orbit-install_abc-worker", "Orbit-install_abc-sync"),
        "Darwin": (
            "com.orbit.agent.install_abc.worker",
            "com.orbit.agent.install_abc.sync",
        ),
        "Linux": ("orbit-agent-install_abc-worker", "orbit-agent-install_abc-sync"),
    }
    for system, labels in expected.items():
        definitions = service.service_definitions(
            profile,
            state_dir,
            ("worker", "sync"),
            system=system,
            working_dir=tmp_path,
        )
        assert [item.label for item in definitions] == list(labels)
        worker, sync = definitions
        assert worker.command[-2:] == ("--", "work")
        assert sync.command[-3:] == ("--", "sync", "--watch")
        assert worker.log_path == state_dir / "worker.log"
        assert sync.log_path == state_dir / "sync.log"
        assert worker.working_dir == tmp_path.resolve()


def test_launchd_install_writes_plist_and_loads(tmp_path: Path, monkeypatch):
    profile = _profile(tmp_path)
    state_dir = tmp_path / "state"
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    monkeypatch.setattr(service.subprocess, "run", fake_run)
    result = service.install_services(
        profile,
        state_dir,
        ("worker",),
        system="Darwin",
        working_dir=tmp_path,
    )
    plist_path = tmp_path / "Library" / "LaunchAgents" / "com.orbit.agent.install_abc.worker.plist"
    assert plist_path.is_file()
    payload = plistlib.loads(plist_path.read_bytes())
    assert payload["Label"] == "com.orbit.agent.install_abc.worker"
    assert payload["KeepAlive"] is True and payload["RunAtLoad"] is True
    assert payload["ProgramArguments"][-2:] == ["--", "work"]
    assert payload["StandardOutPath"] == str(state_dir / "worker.log")
    assert result["services"][0]["installed"] is True
    assert any("bootstrap" in command for command in calls)


def test_systemd_install_writes_unit_and_enables(tmp_path: Path, monkeypatch):
    profile = _profile(tmp_path)
    state_dir = tmp_path / "state"
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(service.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(service.getpass, "getuser", lambda: "tester")
    monkeypatch.setattr(service.subprocess, "run", fake_run)
    result = service.install_services(
        profile,
        state_dir,
        ("worker",),
        system="Linux",
        working_dir=tmp_path,
    )
    unit_path = tmp_path / ".config" / "systemd" / "user" / "orbit-agent-install_abc-worker.service"
    assert unit_path.is_file()
    content = unit_path.read_text(encoding="utf-8")
    assert "ExecStart=" in content
    assert "-m orbit supervise" in content
    assert "--name worker" in content
    assert "-- work" in content
    assert "Restart=always" in content
    assert "WantedBy=default.target" in content
    assert ["systemctl", "--user", "daemon-reload"] in calls
    assert [
        "systemctl",
        "--user",
        "enable",
        "--now",
        "orbit-agent-install_abc-worker.service",
    ] in calls
    assert ["loginctl", "enable-linger", "tester"] in calls
    assert result["services"][0]["linger"]["enabled"] is True


def test_windows_install_writes_script_and_schedules(tmp_path: Path, monkeypatch):
    profile = _profile(tmp_path)
    state_dir = tmp_path / "state"
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(service.subprocess, "run", fake_run)
    result = service.install_services(
        profile,
        state_dir,
        ("worker",),
        system="Windows",
        working_dir=tmp_path,
    )
    script = state_dir / "worker.service.cmd"
    assert script.is_file()
    content = script.read_text(encoding="utf-8")
    assert "@echo off" in content
    assert "-m orbit supervise" in content
    assert "-- work" in content
    assert str(state_dir / "worker.log") in content
    create = calls[0]
    assert create[:4] == ["schtasks", "/Create", "/TN", "Orbit-install_abc-worker"]
    assert "/SC" in create and create[create.index("/SC") + 1] == "ONLOGON"
    assert "/F" in create
    assert result["services"][0]["installed"] is True


def test_systemd_status_and_uninstall(tmp_path: Path, monkeypatch):
    profile = _profile(tmp_path)
    state_dir = tmp_path / "state"
    unit_dir = tmp_path / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    unit_path = unit_dir / "orbit-agent-install_abc-worker.service"
    unit_path.write_text("[Unit]\n", encoding="utf-8")

    def fake_run(command, **kwargs):
        if "is-enabled" in command:
            return subprocess.CompletedProcess(command, 0, "enabled\n", "")
        if "is-active" in command:
            return subprocess.CompletedProcess(command, 0, "active\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(service.subprocess, "run", fake_run)
    status = service.service_status(profile, state_dir, ("worker",), system="Linux")
    assert status["services"][0]["installed"] is True
    assert status["services"][0]["enabled"] is True
    assert status["services"][0]["active"] is True
    removed = service.uninstall_services(profile, state_dir, ("worker",), system="Linux")
    assert removed["services"][0]["removed"] is True
    assert not unit_path.exists()


def test_resolve_roles_rejects_unknown():
    assert service.resolve_roles("all") == ("worker", "sync")
    assert service.resolve_roles("worker") == ("worker",)
    with pytest.raises(ValueError):
        service.resolve_roles("unknown")
