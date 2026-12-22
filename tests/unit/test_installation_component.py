"""接入组件单元测试：Hook 合并、本地队列、能力报告与离线 Hook 行为。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from orbit.installation.adapters import ClaudeCodeAdapter, adapter_for
from orbit.installation.component import InstallationComponent
from orbit.installation.hooks import merge_managed_hooks, remove_managed_hooks
from orbit.installation.queue import LocalQueue


def test_hook_merge_preserves_user_config_and_is_idempotent(tmp_path: Path):
    settings_path = tmp_path / "settings.json"
    original = {
        "theme": "dark",
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-pre"}]}
            ],
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user-stop"}]}],
        },
    }
    settings_path.write_text(json.dumps(original, indent=2), encoding="utf-8")
    backup_dir = tmp_path / "backups"
    marker_a = "--orbit-managed install-a"

    def command(event: str) -> str:
        return f"python -m orbit.installation hook --event {event} {marker_a}"

    first = merge_managed_hooks(
        settings_path,
        events=["SessionStart", "PreToolUse", "Stop"],
        command_builder=command,
        marker=marker_a,
        backup_dir=backup_dir,
    )
    assert first.changed and first.backup_path
    assert json.loads(Path(first.backup_path).read_text(encoding="utf-8")) == original
    config = json.loads(settings_path.read_text(encoding="utf-8"))
    assert config["theme"] == "dark"
    assert len(config["hooks"]["PreToolUse"]) == 2
    assert len(config["hooks"]["Stop"]) == 2
    assert len(config["hooks"]["SessionStart"]) == 1
    assert any("echo user-pre" in json.dumps(item) for item in config["hooks"]["PreToolUse"])
    second = merge_managed_hooks(
        settings_path,
        events=["SessionStart", "PreToolUse", "Stop"],
        command_builder=command,
        marker=marker_a,
        backup_dir=backup_dir,
    )
    assert second.changed is False
    after_repeat = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after_repeat == config

    marker_b = "--orbit-managed install-b"

    def command_b(event: str) -> str:
        return f"python -m orbit.installation hook --event {event} {marker_b}"

    merge_managed_hooks(
        settings_path,
        events=["SessionStart", "PreToolUse"],
        command_builder=command_b,
        marker=marker_b,
        backup_dir=backup_dir,
    )
    both = settings_path.read_text(encoding="utf-8")
    assert marker_a in both and marker_b in both
    removed_a = remove_managed_hooks(settings_path, marker=marker_a, backup_dir=backup_dir)
    assert removed_a.changed and removed_a.removed_entries == 3
    remaining = json.loads(settings_path.read_text(encoding="utf-8"))
    assert marker_a not in json.dumps(remaining)
    assert marker_b in json.dumps(remaining)
    assert "echo user-pre" in json.dumps(remaining)
    remove_managed_hooks(settings_path, marker=marker_b, backup_dir=backup_dir)
    assert json.loads(settings_path.read_text(encoding="utf-8")) == original
    assert (
        remove_managed_hooks(settings_path, marker=marker_a, backup_dir=backup_dir).changed is False
    )


def test_hook_merge_rejects_invalid_json_without_modifying(tmp_path: Path):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{invalid json", encoding="utf-8")
    with pytest.raises(ValueError):
        merge_managed_hooks(
            settings_path,
            events=["SessionStart"],
            command_builder=lambda event: f"echo {event} --orbit-managed x",
            marker="--orbit-managed x",
            backup_dir=tmp_path / "backups",
        )
    assert settings_path.read_text(encoding="utf-8") == "{invalid json"
    assert not (tmp_path / "backups").exists()


def test_local_queue_sequence_offline_restart_and_receipt(tmp_path: Path):
    state_dir = tmp_path / "state"
    queue = LocalQueue(state_dir)
    queue.open()
    run = queue.create_run("sess-1", "完成任务", local_manifest=[{"name": "x"}])
    assert run["last_sequence"] == 0
    first = queue.append_event(run["run_id"], "run_started", {"a": 1}, critical=False)
    second = queue.append_event(
        run["run_id"], "tool_started", {"tool_name": "Read"}, call_id="c1", critical=True
    )
    assert [first["sequence"], second["sequence"]] == [1, 2]
    queue.close()

    reopened = LocalQueue(state_dir)
    reopened.open()
    restored = reopened.run(run["run_id"])
    assert restored is not None and restored["last_sequence"] == 2
    assert restored["local_manifest"] == [{"name": "x"}]
    third = reopened.append_event(run["run_id"], "tool_finished", {"ok": True}, call_id="c1")
    assert third["sequence"] == 3
    assert len({first["event_id"], second["event_id"], third["event_id"]}) == 3
    pending = reopened.pending_events()
    assert [item["sequence"] for item in pending] == [1, 2, 3]
    reopened.mark_events_uploaded([first["event_id"], second["event_id"]])
    assert [item["sequence"] for item in reopened.pending_events()] == [3]
    receipt = reopened.set_receipt(
        run["run_id"],
        status="completed",
        summary="done",
        used_skills=[{"skill_id": "s1", "loaded": True}],
    )
    assert receipt["last_sequence"] == 3
    assert reopened.active_run_for_session("sess-1") is None
    with pytest.raises(ValueError):
        reopened.append_event(run["run_id"], "late", {})
    pending_receipts = reopened.pending_receipts()
    assert len(pending_receipts) == 1 and pending_receipts[0]["run_id"] == run["run_id"]
    reopened.mark_receipt_uploaded(run["run_id"])
    assert reopened.pending_receipts() == []
    reopened.close()


def test_local_queue_buffer_limit_degrades_but_keeps_critical(tmp_path: Path):
    queue = LocalQueue(tmp_path / "state", max_events=2, max_bytes=1024 * 1024)
    queue.open()
    run = queue.create_run("sess-2", "限制测试")
    critical_start = queue.append_event(
        run["run_id"], "tool_started", {"tool_name": "Write"}, call_id="c1", critical=True
    )
    ordinary = queue.append_event(run["run_id"], "turn_started", {"text": "x"}, critical=False)
    critical_end = queue.append_event(
        run["run_id"], "tool_finished", {"ok": True}, call_id="c1", critical=True
    )
    events = queue.events_for_run(run["run_id"])
    dropped = [item for item in events if item["dropped"]]
    assert [item["sequence"] for item in dropped] == [ordinary["sequence"]]
    pending = queue.pending_events()
    pending_kinds = [item["kind"] for item in pending]
    assert "tool_started" in pending_kinds and "tool_finished" in pending_kinds
    assert "turn_started" not in pending_kinds
    assert "collection_degraded" in pending_kinds
    assert critical_start["sequence"] == 1 and critical_end["sequence"] == 3
    status = queue.status()
    assert status["degraded"] is True
    assert status["dropped_events"] == 1
    queue.close()


def test_adapter_capabilities_and_unsupported_engine():
    adapter = ClaudeCodeAdapter()
    capabilities = adapter.capabilities("1.0.0")
    assert capabilities["engine"] == "claude-code"
    assert capabilities["compatibility"] == "supported"
    assert "SessionStart" in capabilities["events"]
    assert "PreToolUse" in capabilities["events"]
    assert capabilities["isolation"] == {
        "files": False,
        "tools": False,
        "credentials": False,
        "skill_version": False,
    }
    assert capabilities["features"]["parallel_session_skill_isolation"] is False
    assert capabilities["observable"]["tool_calls"] is True
    assert adapter_for("claude-code").engine == "claude-code"
    with pytest.raises(ValueError):
        adapter_for("unknown-engine")


def test_component_install_and_remove_preserve_user_hooks(tmp_path: Path):
    config_dir = tmp_path / ".claude"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    original = {
        "theme": "light",
        "hooks": {
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user"}]}]
        },
    }
    settings_path.write_text(json.dumps(original), encoding="utf-8")
    profile_path = tmp_path / "state" / "profile.json"
    component, result = InstallationComponent.install(
        profile_path,
        server_url="http://127.0.0.1:1",
        installation_id="install-x",
        token="t" * 40,
        engine="claude-code",
        config_dir=config_dir,
        skill_dir=config_dir / "skills",
        state_dir=tmp_path / "state",
        engine_version="1.0.0",
    )
    try:
        assert result["hooks"]["changed"] is True
        assert result["probe"]["verified"] is False
        merged = json.loads(settings_path.read_text(encoding="utf-8"))
        assert merged["theme"] == "light"
        assert len(merged["hooks"]["Stop"]) == 2
        assert any("echo user" in json.dumps(item) for item in merged["hooks"]["Stop"])
        repeated, repeat_result = InstallationComponent.install(
            profile_path,
            server_url="http://127.0.0.1:1",
            installation_id="install-x",
            token="t" * 40,
            engine="claude-code",
            config_dir=config_dir,
            skill_dir=config_dir / "skills",
            state_dir=tmp_path / "state",
            engine_version="1.0.0",
        )
        try:
            assert repeat_result["hooks"]["changed"] is False
        finally:
            repeated.close()
        removed = component.remove_hooks()
        assert removed["changed"] is True
        restored = json.loads(settings_path.read_text(encoding="utf-8"))
        assert restored == original
    finally:
        component.close()


def test_component_hook_cli_buffers_offline_and_exits_zero(tmp_path: Path):
    state_dir = tmp_path / "state"
    config_dir = tmp_path / ".claude"
    profile_path = state_dir / "profile.json"
    state_dir.mkdir(parents=True)
    profile = {
        "server_url": "http://127.0.0.1:1",
        "installation_id": "install-offline",
        "token": "t" * 40,
        "engine": "claude-code",
        "engine_version": "1.0.0",
        "config_dir": str(config_dir),
        "skill_dir": str(config_dir / "skills"),
        "state_dir": str(state_dir),
        "http_timeout_seconds": 0.2,
    }
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    payload = {
        "session_id": "sess-offline",
        "tool_name": "Bash",
        "tool_use_id": "call-offline",
        "tool_input": {"command": "echo hi"},
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "orbit.installation",
            "hook",
            "--profile",
            str(profile_path),
            "--event",
            "PreToolUse",
            "--orbit-managed",
            "install-offline",
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0
    queue = LocalQueue(state_dir)
    queue.open()
    try:
        run = queue.latest_run_for_session("sess-offline")
        assert run is not None
        events = queue.events_for_run(run["run_id"])
        assert any(item["kind"] == "tool_started" for item in events)
        assert queue.status()["pending_events"] >= 1
    finally:
        queue.close()


def test_trae_cli_adapter_paths_capabilities_and_aliases(tmp_path: Path):
    from orbit.installation.adapters import TraeCliAdapter

    for alias in ("traex", "traecli", "trae-cli", "TRAEX"):
        adapter = adapter_for(alias)
        assert isinstance(adapter, TraeCliAdapter)
        assert adapter.engine == "trae-cli"
    adapter = adapter_for("traex")
    capabilities = adapter.capabilities("0.223.0")
    assert capabilities["engine"] == "trae-cli"
    assert capabilities["compatibility"] == "supported"
    assert capabilities["events"] == [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Notification",
        "Stop",
        "Interrupt",
        "SessionEnd",
    ]
    assert capabilities["config_layout"] == {
        "hooks": "cli/hooks.json",
        "skills": "skills",
    }
    assert capabilities["isolation"]["files"] is False
    assert capabilities["features"]["parallel_session_skill_isolation"] is False
    shared = tmp_path / ".trae"
    assert adapter.settings_path(shared) == shared / "cli" / "hooks.json"
    assert adapter.skill_dir(shared) == shared / "skills"
    cli_dir = shared / "cli"
    assert adapter.settings_path(cli_dir) == cli_dir / "hooks.json"
    assert adapter.skill_dir(cli_dir) == shared / "skills"
    assert (
        adapter.waiting_for(
            "Notification",
            {
                "notification_type": "idle",
                "message": "Agent is idle and waiting for user input",
            },
        )
        is None
    )
    assert (
        adapter.waiting_for(
            "Notification", {"notification_type": "permission", "message": "需要授权"}
        )
        == "permission"
    )
    assert adapter.waiting_for("Notification", {"waiting_for": "input"}) == "input"


def test_trae_cli_component_install_preserves_user_hooks(tmp_path: Path):
    shared = tmp_path / ".trae"
    hooks_path = shared / "cli" / "hooks.json"
    hooks_path.parent.mkdir(parents=True)
    original = {
        "description": "用户 Hook",
        "hooks": {
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user"}]}]
        },
    }
    hooks_path.write_text(json.dumps(original), encoding="utf-8")
    profile_path = tmp_path / "state-trae" / "profile.json"
    component, result = InstallationComponent.install(
        profile_path,
        server_url="http://127.0.0.1:1",
        installation_id="install-trae",
        token="t" * 40,
        engine="traex",
        config_dir=shared,
        state_dir=tmp_path / "state-trae",
        engine_version="0.223.0",
    )
    try:
        assert component.engine == "trae-cli"
        assert result["hooks"]["settings_path"] == str(hooks_path)
        assert result["hooks"]["changed"] is True
        assert result["probe"]["verified"] is False
        merged = json.loads(hooks_path.read_text(encoding="utf-8"))
        assert merged["description"] == "用户 Hook"
        assert len(merged["hooks"]["Stop"]) == 2
        assert any("echo user" in json.dumps(item) for item in merged["hooks"]["Stop"])
        assert "PreToolUse" in merged["hooks"]
        assert "Interrupt" in merged["hooks"]
        repeated, repeat_result = InstallationComponent.install(
            profile_path,
            server_url="http://127.0.0.1:1",
            installation_id="install-trae",
            token="t" * 40,
            engine="traex",
            config_dir=shared,
            state_dir=tmp_path / "state-trae",
            engine_version="0.223.0",
        )
        try:
            assert repeat_result["hooks"]["changed"] is False
        finally:
            repeated.close()
        assert component.capabilities()["engine"] == "trae-cli"
        assert component.remove_hooks()["changed"] is True
        assert json.loads(hooks_path.read_text(encoding="utf-8")) == original
    finally:
        component.close()


def test_codex_cli_adapter_paths_capabilities_and_aliases(tmp_path: Path):
    from orbit.installation.adapters import CodexAdapter

    for alias in ("codex", "codex-cli", "CODEX"):
        adapter = adapter_for(alias)
        assert isinstance(adapter, CodexAdapter)
        assert adapter.engine == "codex-cli"
    adapter = adapter_for("codex")
    capabilities = adapter.capabilities("0.172.0")
    assert capabilities["engine"] == "codex-cli"
    assert capabilities["compatibility"] == "supported"
    assert capabilities["events"] == [
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
        "Interrupt",
        "SessionEnd",
    ]
    assert capabilities["config_layout"] == {
        "hooks": "hooks.json",
        "skills": "~/.agents/skills",
    }
    assert capabilities["isolation"]["files"] is False
    assert capabilities["features"]["parallel_session_skill_isolation"] is False
    assert capabilities["observable"]["skill_load"] == "unknown"
    shared = tmp_path / ".codex"
    assert adapter.settings_path(shared) == shared / "hooks.json"
    assert adapter.skill_dir(shared) == tmp_path / ".agents" / "skills"
    override = tmp_path / "custom-skills"
    assert adapter.skill_dir(shared, str(override)) == override
    assert adapter.permission_hint("apply_patch") == "writable"
    assert adapter.call_id({"tool_use_id": "codex-call-1"}) == "codex-call-1"
    assert adapter.session_end_anomaly({"turn_started"}) is not None
    assert adapter.session_end_anomaly({"turn_started", "turn_stopped"}) is None
    assert adapter.session_end_anomaly(set()) is None


def test_codex_cli_component_install_preserves_user_hooks(tmp_path: Path):
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    hooks_path = codex_home / "hooks.json"
    original = {
        "description": "用户 Hook",
        "hooks": {
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user"}]}]
        },
    }
    hooks_path.write_text(json.dumps(original), encoding="utf-8")
    profile_path = tmp_path / "state-codex" / "profile.json"
    component, result = InstallationComponent.install(
        profile_path,
        server_url="http://127.0.0.1:1",
        installation_id="install-codex",
        token="t" * 40,
        engine="codex",
        config_dir=codex_home,
        state_dir=tmp_path / "state-codex",
        engine_version="0.172.0",
    )
    try:
        assert component.engine == "codex-cli"
        assert component.skill_dir == tmp_path / ".agents" / "skills"
        assert result["hooks"]["settings_path"] == str(hooks_path)
        assert result["hooks"]["changed"] is True
        assert result["probe"]["verified"] is False
        merged = json.loads(hooks_path.read_text(encoding="utf-8"))
        assert merged["description"] == "用户 Hook"
        assert len(merged["hooks"]["Stop"]) == 2
        assert any("echo user" in json.dumps(item) for item in merged["hooks"]["Stop"])
        assert "UserPromptSubmit" in merged["hooks"]
        assert "SessionEnd" in merged["hooks"]
        repeated, repeat_result = InstallationComponent.install(
            profile_path,
            server_url="http://127.0.0.1:1",
            installation_id="install-codex",
            token="t" * 40,
            engine="codex",
            config_dir=codex_home,
            state_dir=tmp_path / "state-codex",
            engine_version="0.172.0",
        )
        try:
            assert repeat_result["hooks"]["changed"] is False
        finally:
            repeated.close()
        assert component.capabilities()["engine"] == "codex-cli"
        assert component.remove_hooks()["changed"] is True
        assert json.loads(hooks_path.read_text(encoding="utf-8")) == original
    finally:
        component.close()


def test_trae_idle_notification_and_prompt_input_exit_complete_trace(tmp_path: Path):
    shared = tmp_path / ".trae"
    state_dir = tmp_path / "state-trae-idle"
    component, _ = InstallationComponent.install(
        state_dir / "profile.json",
        server_url="http://127.0.0.1:1",
        installation_id="install-trae-idle",
        token="t" * 40,
        engine="trae-cli",
        config_dir=shared,
        state_dir=state_dir,
        engine_version="0.225.0",
    )
    try:
        component.handle_hook("SessionStart", {"session_id": "sess-idle", "source": "startup"})
        component.handle_hook("UserPromptSubmit", {"session_id": "sess-idle", "prompt": "调研"})
        component.handle_hook(
            "Notification",
            {
                "session_id": "sess-idle",
                "notification_type": "idle",
                "message": "Agent is idle and waiting for user input",
            },
        )
        run = component.queue.latest_run_for_session("sess-idle")
        assert run is not None and run["status"] == "active" and run["waiting_for"] is None
        component.handle_hook(
            "Stop", {"session_id": "sess-idle", "last_assistant_message": "最终结果"}
        )
        component.handle_hook(
            "SessionEnd",
            {"session_id": "sess-idle", "reason": "prompt_input_exit", "exit_code": 0},
        )
        finished = component.queue.latest_run_for_session("sess-idle")
        assert finished is not None and finished["status"] == "completed"
        receipts = component.queue.pending_receipts()
        assert receipts and receipts[0]["payload"]["status"] == "completed"
    finally:
        component.close()


def test_codex_session_end_without_stop_marks_failed(tmp_path: Path):
    codex_home = tmp_path / ".codex"
    state_dir = tmp_path / "state-codex-no-stop"
    component, _ = InstallationComponent.install(
        state_dir / "profile.json",
        server_url="http://127.0.0.1:1",
        installation_id="install-codex-no-stop",
        token="t" * 40,
        engine="codex-cli",
        config_dir=codex_home,
        state_dir=state_dir,
        engine_version="0.172.0",
    )
    try:
        component.handle_hook(
            "SessionStart",
            {"session_id": "codex-failed", "source": "startup", "cwd": str(tmp_path)},
        )
        component.handle_hook(
            "UserPromptSubmit",
            {"session_id": "codex-failed", "prompt": "执行任务"},
        )
        # 实测 Codex 在 turn.failed 时只发 SessionEnd，不触发 Stop。
        component.handle_hook(
            "SessionEnd",
            {"session_id": "codex-failed", "reason": "other"},
        )
        finished = component.queue.latest_run_for_session("codex-failed")
        assert finished is not None and finished["status"] == "failed"
        receipts = component.queue.pending_receipts()
        assert receipts
        assert receipts[0]["payload"]["status"] == "failed"
        assert receipts[0]["payload"]["reason"] == "session_ended_without_turn_stop"
    finally:
        component.close()
