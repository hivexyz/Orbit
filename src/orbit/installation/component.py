"""接入组件：配置 Hook、本地队列、连通性检查、同步与受管 Skill 安装。"""

import base64
import hashlib
import json
import os
import shlex
import shutil
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orbit.installation.adapters import (
    EngineAdapter,
    adapter_for,
    parse_skill_manifest,
)
from orbit.installation.client import ClientError, OrbitClient
from orbit.installation.hooks import HookMergeResult, merge_managed_hooks, remove_managed_hooks
from orbit.installation.queue import LocalQueue
from orbit.security.redaction import Redactor
from orbit.skills.models import SkillError
from orbit.skills.package import (
    decode_package_files,
    manifest_from_files,
    package_hash_from_manifest,
    read_package_files,
    validate_relative_path,
    write_package_files,
)
from orbit.skills.parser import parse_metadata, read_frontmatter


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _save_profile(path: Path, profile: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(profile, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def _load_profile(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("接入配置格式无效")
    return data


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class InstallationComponent:
    def __init__(
        self,
        profile_path: Path,
        profile: dict[str, Any],
        adapter: EngineAdapter,
        *,
        client: OrbitClient | None = None,
    ) -> None:
        self.profile_path = profile_path
        self.profile = profile
        self.adapter = adapter
        self.server_url = str(profile["server_url"])
        self.installation_id = str(profile["installation_id"])
        self.token = str(profile["token"])
        self.engine = adapter.engine
        self.config_dir = Path(str(profile["config_dir"])).expanduser()
        self.skill_dir = Path(str(profile["skill_dir"])).expanduser()
        self.state_dir = Path(str(profile["state_dir"])).expanduser()
        self.backup_dir = self.state_dir / "backups"
        self.versions_dir = self.state_dir / "versions"
        self.marker = f"--orbit-managed {self.installation_id}"
        self.queue = LocalQueue(
            self.state_dir,
            max_events=int(profile.get("queue_max_events", 5000)),
            max_bytes=int(profile.get("queue_max_bytes", 8 * 1024 * 1024)),
        )
        self.queue.open()
        self.redactor = Redactor([self.token])
        self.client = client or OrbitClient(
            self.server_url,
            self.token,
            self.installation_id,
            timeout=float(profile.get("http_timeout_seconds", 3)),
        )
        self._owns_client = client is None

    @classmethod
    def install(
        cls,
        profile_path: Path,
        *,
        server_url: str,
        installation_id: str,
        token: str,
        engine: str = "claude-code",
        config_dir: Path,
        skill_dir: Path | None = None,
        state_dir: Path,
        engine_version: str | None = None,
    ) -> tuple["InstallationComponent", dict[str, Any]]:
        adapter = adapter_for(engine)
        resolved_skill_dir = adapter.skill_dir(config_dir, str(skill_dir) if skill_dir else None)
        profile = {
            "server_url": server_url,
            "installation_id": installation_id,
            "token": token,
            "engine": adapter.engine,
            "engine_version": engine_version,
            "config_dir": str(config_dir),
            "skill_dir": str(resolved_skill_dir),
            "state_dir": str(state_dir),
        }
        _save_profile(profile_path, profile)
        component = cls(profile_path, profile, adapter)
        hooks = component.install_hooks()
        local_skills = component.discover_local_skills()
        probe = component.probe()
        return component, {
            "profile_path": str(profile_path),
            "hooks": hooks,
            "local_skills": local_skills,
            "probe": probe,
        }

    @classmethod
    def from_profile(cls, profile_path: Path) -> "InstallationComponent":
        profile = _load_profile(profile_path)
        engine = str(profile.get("engine") or "claude-code")
        return cls(profile_path, profile, adapter_for(engine))

    def close(self) -> None:
        if self._owns_client:
            self.client.close()
        self.queue.close()

    def _hook_command(self, event_name: str) -> str:
        python = shlex.quote(sys.executable)
        profile = shlex.quote(str(self.profile_path))
        return (
            f"{python} -m orbit.installation hook --profile {profile} "
            f"--event {event_name} --orbit-managed {self.installation_id}"
        )

    def install_hooks(self) -> dict[str, Any]:
        result: HookMergeResult = merge_managed_hooks(
            self.adapter.settings_path(self.config_dir),
            events=list(self.adapter.hook_events),
            command_builder=self._hook_command,
            marker=self.marker,
            backup_dir=self.backup_dir,
        )
        if result.backup_path:
            self.queue.set_state("last_hook_backup", result.backup_path)
        return {
            "changed": result.changed,
            "settings_path": result.settings_path,
            "backup_path": result.backup_path,
            "installed_events": result.installed_events,
        }

    def remove_hooks(self) -> dict[str, Any]:
        result = remove_managed_hooks(
            self.adapter.settings_path(self.config_dir),
            marker=self.marker,
            backup_dir=self.backup_dir,
        )
        return {
            "changed": result.changed,
            "settings_path": result.settings_path,
            "backup_path": result.backup_path,
            "removed_entries": result.removed_entries,
        }

    def discover_local_skills(self) -> list[dict[str, Any]]:
        if not self.skill_dir.is_dir():
            return []
        skills: list[dict[str, Any]] = []
        for child in sorted(self.skill_dir.iterdir(), key=lambda item: item.name):
            if not child.is_dir() or child.is_symlink():
                continue
            skill_file = child / "SKILL.md"
            if not skill_file.is_file():
                continue
            try:
                header = read_frontmatter(skill_file, 32768)
                metadata = parse_metadata(header, child.name, strict_names=False)
            except (OSError, SkillError):
                continue
            marker = parse_skill_manifest(child)
            skills.append(
                {
                    "name": metadata.name,
                    "description": metadata.description,
                    "path": str(child),
                    "managed": marker is not None,
                    "managed_info": marker,
                }
            )
        return skills

    def capabilities(self) -> dict[str, Any]:
        return self.adapter.capabilities(self.profile.get("engine_version"))

    def _config_state(self) -> dict[str, Any]:
        return {
            "config_dir": str(self.config_dir),
            "skill_dir": str(self.skill_dir),
            "profile_path": str(self.profile_path),
            "settings_path": str(self.adapter.settings_path(self.config_dir)),
            "state_dir": str(self.state_dir),
            "managed_hook_events": list(self.adapter.hook_events),
            "last_hook_backup": self.queue.get_state("last_hook_backup"),
            "local_skills": self.discover_local_skills(),
            "queue": self.queue.status(),
        }

    def probe(self) -> dict[str, Any]:
        try:
            nonce_response = self.client.probe_nonce()
            nonce = str(nonce_response.get("nonce") or "")
            report = {
                "nonce": nonce,
                "engine_version": self.profile.get("engine_version"),
                "capabilities": self.capabilities(),
                "config_state": self._config_state(),
                "active_run_ids": self.queue.active_run_ids(),
            }
            response = self.client.probe(report)
            self.queue.set_state(
                "connectivity_verified",
                {"verified": True, "checked_at": _utc_now(), "nonce": nonce},
            )
            return {"verified": True, "response": response}
        except Exception as exc:
            self.queue.set_state(
                "connectivity_verified",
                {"verified": False, "error": str(exc), "checked_at": _utc_now()},
            )
            return {"verified": False, "error": str(exc)}

    def _sanitize(self, value: Any, depth: int = 0) -> Any:
        redacted = self.redactor.redact(value)
        if depth > 5:
            return "<truncated>"
        if isinstance(redacted, dict):
            result: dict[str, Any] = {}
            for index, (key, item) in enumerate(redacted.items()):
                if index >= 50:
                    result["_truncated"] = True
                    break
                result[str(key)] = self._sanitize(item, depth + 1)
            return result
        if isinstance(redacted, list):
            return [self._sanitize(item, depth + 1) for item in redacted[:50]]
        if isinstance(redacted, str):
            return redacted[:4000]
        return redacted

    def _managed_manifest_snapshot(self) -> list[dict[str, Any]]:
        if not self.skill_dir.is_dir():
            return []
        snapshot: list[dict[str, Any]] = []
        for child in sorted(self.skill_dir.iterdir(), key=lambda item: item.name):
            if not child.is_dir() or child.is_symlink():
                continue
            marker = parse_skill_manifest(child)
            if not marker or marker.get("installation_id") != self.installation_id:
                continue
            snapshot.append(
                {
                    "skill_id": marker.get("skill_id"),
                    "name": marker.get("skill_name"),
                    "release_id": marker.get("release_id"),
                    "version": marker.get("version"),
                    "package_hash": marker.get("package_hash"),
                    "path": str(child),
                }
            )
        return snapshot

    def _managed_skill_entry(self, name: str) -> dict[str, Any]:
        for item in self._managed_manifest_snapshot():
            if item.get("name") == name:
                return {
                    **item,
                    "loaded": True,
                    "evidence": "hook_tool_call",
                    "observed_at": _utc_now(),
                }
        return {
            "name": name,
            "loaded": "unknown",
            "evidence": "hook_tool_call",
            "observed_at": _utc_now(),
        }

    def _ensure_run(
        self,
        engine_session_id: str,
        goal: str = "",
        *,
        resume_requested: bool = False,
        engine_turn_id: str | None = None,
    ) -> dict[str, Any]:
        active = self.queue.active_run_for_session(engine_session_id)
        latest = self.queue.latest_run_for_session(engine_session_id)
        if active is not None and not resume_requested:
            if engine_turn_id:
                self.queue.update_run(active["run_id"], engine_turn_id=engine_turn_id)
            return active
        resumed_from = active["run_id"] if active is not None else None
        if resumed_from is None and latest is not None:
            resumed_from = latest["run_id"]
        run = self.queue.create_run(
            engine_session_id,
            goal,
            resumed_from_run_id=resumed_from,
            local_manifest=self._managed_manifest_snapshot(),
        )
        if engine_turn_id:
            run = self.queue.update_run(run["run_id"], engine_turn_id=engine_turn_id)
        return run

    def _observed_used_skills(self, run_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for event in self.queue.events_for_run(run_id):
            if event["kind"] != "skill_loaded":
                continue
            payload = event["payload"]
            if not isinstance(payload, dict):
                continue
            key = (
                str(payload.get("skill_id") or payload.get("name")),
                str(payload.get("release_id")),
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(payload)
        return result

    def handle_hook(self, event_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            payload = {}
        session_id = str(
            payload.get("session_id") or payload.get("engine_session_id") or "unknown-session"
        )
        engine_turn_id = payload.get("turn_id") or payload.get("engine_turn_id")
        engine_turn_id = str(engine_turn_id) if engine_turn_id else None
        if event_name == "SessionStart":
            resume_requested = str(payload.get("source") or "").lower() in {"resume", "compact"}
            goal = str(payload.get("goal") or payload.get("prompt") or "")
            run = self._ensure_run(
                session_id,
                goal,
                resume_requested=resume_requested,
                engine_turn_id=engine_turn_id,
            )
            kind = "run_resumed" if run.get("resumed_from_run_id") else "run_started"
            event = self.queue.append_event(
                run["run_id"],
                kind,
                self._sanitize(
                    {
                        "source": payload.get("source"),
                        "cwd": payload.get("cwd"),
                    }
                ),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                critical=False,
            )
            return {"run_id": run["run_id"], "event_id": event["event_id"], "critical": False}
        run = self._ensure_run(
            session_id, "", resume_requested=False, engine_turn_id=engine_turn_id
        )
        run_id = run["run_id"]
        if event_name == "UserPromptSubmit":
            prompt = str(payload.get("prompt") or payload.get("text") or "")
            if prompt and not run.get("goal"):
                self.queue.update_run(run_id, goal=prompt[:16000])
            event = self.queue.append_event(
                run_id,
                "turn_started",
                self._sanitize({"prompt": prompt, "cwd": payload.get("cwd")}),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                critical=False,
            )
            return {"run_id": run_id, "event_id": event["event_id"], "critical": False}
        if event_name == "Interrupt":
            event = self.queue.append_event(
                run_id,
                "turn_interrupted",
                self._sanitize({"reason": payload.get("reason")}),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                critical=True,
            )
            return {"run_id": run_id, "event_id": event["event_id"], "critical": True}
        if event_name == "PreToolUse":
            tool_name = str(payload.get("tool_name") or payload.get("name") or "unknown")
            call_id = self.adapter.call_id(payload)
            if not call_id:
                call_id = "call_" + uuid.uuid4().hex
            self.queue.record_pending_call(run_id, tool_name, call_id)
            skill_name = self.adapter.skill_name_from_tool(payload)
            if skill_name:
                entry = self._managed_skill_entry(skill_name)
                self.queue.append_event(
                    run_id,
                    "skill_loaded",
                    self._sanitize(entry),
                    engine_session_id=session_id,
                    engine_turn_id=engine_turn_id,
                    call_id=call_id,
                    critical=False,
                )
            tool_input = payload.get("tool_input") or payload.get("input") or {}
            event = self.queue.append_event(
                run_id,
                "tool_started",
                self._sanitize(
                    {
                        "tool_name": tool_name,
                        "tool_input": tool_input,
                        "permission": self.adapter.permission_hint(tool_name),
                        "source": "hook",
                    }
                ),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                call_id=call_id,
                critical=True,
            )
            return {"run_id": run_id, "event_id": event["event_id"], "critical": True}
        if event_name in {"PostToolUse", "PostToolUseFailure"}:
            tool_name = str(payload.get("tool_name") or payload.get("name") or "unknown")
            call_id = self.adapter.call_id(payload)
            if not call_id:
                call_id = self.queue.pop_pending_call(run_id, tool_name) or (
                    "call_" + uuid.uuid4().hex
                )
            else:
                self.queue.pop_pending_call(run_id, tool_name)
            if event_name == "PostToolUse":
                response = payload.get("tool_response")
                if response is None:
                    response = payload.get("response")
                serialized = json.dumps(
                    self._sanitize(response), ensure_ascii=False, sort_keys=True
                )
                event = self.queue.append_event(
                    run_id,
                    "tool_finished",
                    self._sanitize(
                        {
                            "tool_name": tool_name,
                            "ok": True,
                            "output_preview": serialized[:4000],
                            "output_hash": hashlib.sha256(serialized.encode()).hexdigest(),
                        }
                    ),
                    engine_session_id=session_id,
                    engine_turn_id=engine_turn_id,
                    call_id=call_id,
                    critical=True,
                )
            else:
                error = (
                    payload.get("error") or payload.get("tool_response") or payload.get("message")
                )
                event = self.queue.append_event(
                    run_id,
                    "tool_failed",
                    self._sanitize(
                        {
                            "tool_name": tool_name,
                            "code": payload.get("error_code") or "TOOL_FAILED",
                            "error": error,
                        }
                    ),
                    engine_session_id=session_id,
                    engine_turn_id=engine_turn_id,
                    call_id=call_id,
                    critical=True,
                )
            return {"run_id": run_id, "event_id": event["event_id"], "critical": True}
        if event_name == "Notification":
            waiting = self.adapter.waiting_for("Notification", payload)
            message = str(payload.get("message") or payload.get("notification_type") or "")
            if waiting:
                event = self.queue.append_event(
                    run_id,
                    "waiting",
                    self._sanitize({"waiting_for": waiting, "message": message}),
                    engine_session_id=session_id,
                    engine_turn_id=engine_turn_id,
                    critical=True,
                )
                self.queue.update_run(run_id, status="waiting", waiting_for=waiting)
                return {"run_id": run_id, "event_id": event["event_id"], "critical": True}
            event = self.queue.append_event(
                run_id,
                "notification",
                self._sanitize({"message": message}),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                critical=False,
            )
            return {"run_id": run_id, "event_id": event["event_id"], "critical": False}
        if event_name == "Stop":
            waiting = self.adapter.waiting_for("Stop", payload) or run.get("waiting_for")
            event = self.queue.append_event(
                run_id,
                "turn_stopped",
                self._sanitize(
                    {
                        "stop_hook_active": bool(payload.get("stop_hook_active")),
                        "waiting_for": waiting,
                        "last_assistant_message": payload.get("last_assistant_message"),
                    }
                ),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                critical=True,
            )
            if waiting:
                self.queue.update_run(run_id, status="waiting", waiting_for=waiting)
            else:
                self.queue.update_run(run_id, status="active", waiting_for=None)
            return {"run_id": run_id, "event_id": event["event_id"], "critical": True}
        if event_name == "SessionEnd":
            reason = str(payload.get("reason") or payload.get("exit_reason") or "") or None
            exit_code = payload.get("exit_code")
            try:
                exit_code = int(exit_code) if exit_code is not None else 0
            except (TypeError, ValueError):
                exit_code = 0
            waiting = self.adapter.waiting_for("SessionEnd", payload) or run.get("waiting_for")
            # 非交互 exec 正常退出时，之前的 idle 通知会残留 waiting_for=input；
            # prompt_input_exit + exit 0 且无错误时属于正常完成，不能判为等待用户输入。
            if (
                waiting == "input"
                and reason == "prompt_input_exit"
                and exit_code == 0
                and not payload.get("error")
                and not payload.get("failed")
                and not payload.get("cancelled")
            ):
                waiting = None
            event = self.queue.append_event(
                run_id,
                "session_ended",
                self._sanitize({"reason": reason, "waiting_for": waiting}),
                engine_session_id=session_id,
                engine_turn_id=engine_turn_id,
                critical=True,
            )
            event_kinds = {str(item.get("kind")) for item in self.queue.events_for_run(run_id)}
            anomaly = self.adapter.session_end_anomaly(event_kinds)
            status: str
            final_reason: str | None
            summary: str
            if waiting:
                status, final_reason, summary = (
                    "failed",
                    "session_ended_while_waiting",
                    "会话在等待授权、输入或员工结果时结束，未作为业务完成",
                )
            elif payload.get("cancelled") or (reason and "cancel" in reason.lower()):
                status, final_reason, summary = "cancelled", reason, "会话已取消"
            elif (
                payload.get("error")
                or payload.get("failed")
                or (reason and "error" in reason.lower())
                or exit_code != 0
            ):
                status, final_reason, summary = "failed", reason, "会话执行失败"
            elif anomaly:
                status, final_reason, summary = (
                    "failed",
                    "session_ended_without_turn_stop",
                    anomaly,
                )
            else:
                status, final_reason, summary = "completed", reason, "会话正常结束"
            used = self._observed_used_skills(run_id)
            self.queue.set_receipt(
                run_id,
                status=status,
                reason=final_reason,
                summary=summary,
                used_skills=used,
                verification={"hook_event": "SessionEnd"},
            )
            return {"run_id": run_id, "event_id": event["event_id"], "critical": True}
        event = self.queue.append_event(
            run_id,
            "hook_event",
            self._sanitize({"event": event_name, "payload": payload}),
            engine_session_id=session_id,
            engine_turn_id=engine_turn_id,
            critical=False,
        )
        return {"run_id": run_id, "event_id": event["event_id"], "critical": False}

    def flush(self, *, timeout: float | None = None) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "runs_registered": 0,
            "events_uploaded": 0,
            "receipts_uploaded": 0,
            "errors": [],
        }
        client = self.client
        temporary_client: OrbitClient | None = None
        if timeout is not None:
            temporary_client = OrbitClient(
                self.server_url, self.token, self.installation_id, timeout=timeout
            )
            client = temporary_client
        try:
            for run in self.queue.unregistered_runs():
                payload = {
                    "run_id": run["run_id"],
                    "goal": run["goal"],
                    "engine_session_id": run["engine_session_id"],
                    "engine_turn_id": run.get("engine_turn_id"),
                    "resumed_from_run_id": run.get("resumed_from_run_id"),
                    "local_manifest": run.get("local_manifest", []),
                }
                try:
                    client.create_run(payload)
                    self.queue.mark_run_registered(run["run_id"])
                    summary["runs_registered"] += 1
                except ClientError as exc:
                    summary["errors"].append(f"register {run['run_id']}: {exc}")
                except Exception as exc:
                    summary["errors"].append(f"register {run['run_id']}: {type(exc).__name__}")
                    return summary
            pending = self.queue.pending_events(limit=200)
            grouped: dict[str, list[dict[str, Any]]] = {}
            for event in pending:
                grouped.setdefault(event["run_id"], []).append(event)
            for run_id, events in grouped.items():
                batch: list[dict[str, Any]] = []
                batch_bytes = 0
                for event in events:
                    payload = {
                        "schema_version": "1",
                        "event_id": event["event_id"],
                        "run_id": event["run_id"],
                        "sequence": event["sequence"],
                        "kind": event["kind"],
                        "occurred_at": event["occurred_at"],
                        "engine_session_id": event.get("engine_session_id"),
                        "engine_turn_id": event.get("engine_turn_id"),
                        "call_id": event.get("call_id"),
                        "payload": event["payload"],
                        "artifact_refs": event["artifact_refs"],
                    }
                    encoded = json.dumps(payload, ensure_ascii=False)
                    if batch and (len(batch) >= 50 or batch_bytes + len(encoded.encode()) > 45000):
                        try:
                            response = client.upload_events(run_id, batch)
                        except ClientError as exc:
                            summary["errors"].append(f"events {run_id}: {exc}")
                            batch, batch_bytes = [], 0
                            continue
                        except Exception as exc:
                            summary["errors"].append(f"events {run_id}: {type(exc).__name__}")
                            return summary
                        accepted = [
                            *response.get("accepted_event_ids", []),
                            *response.get("duplicate_event_ids", []),
                            *[item.get("event_id") for item in response.get("rejected", [])],
                        ]
                        self.queue.mark_events_uploaded([str(item) for item in accepted if item])
                        summary["events_uploaded"] += len(response.get("accepted_event_ids", []))
                        if response.get("rejected"):
                            self.queue.set_state("last_rejected", response.get("rejected"))
                        batch, batch_bytes = [], 0
                    batch.append(payload)
                    batch_bytes += len(encoded.encode())
                if batch:
                    try:
                        response = client.upload_events(run_id, batch)
                        accepted = [
                            *response.get("accepted_event_ids", []),
                            *response.get("duplicate_event_ids", []),
                            *[item.get("event_id") for item in response.get("rejected", [])],
                        ]
                        self.queue.mark_events_uploaded([str(item) for item in accepted if item])
                        summary["events_uploaded"] += len(response.get("accepted_event_ids", []))
                        if response.get("rejected"):
                            self.queue.set_state("last_rejected", response.get("rejected"))
                    except ClientError as exc:
                        summary["errors"].append(f"events {run_id}: {exc}")
                    except Exception as exc:
                        summary["errors"].append(f"events {run_id}: {type(exc).__name__}")
                        return summary
            for receipt in self.queue.pending_receipts():
                run_id = receipt["run_id"]
                if self.queue.has_pending_events(run_id):
                    continue
                try:
                    client.upload_receipt(run_id, receipt["payload"])
                    self.queue.mark_receipt_uploaded(run_id)
                    summary["receipts_uploaded"] += 1
                except ClientError as exc:
                    summary["errors"].append(f"receipt {run_id}: {exc}")
                except Exception as exc:
                    summary["errors"].append(f"receipt {run_id}: {type(exc).__name__}")
                    return summary
        finally:
            if temporary_client is not None:
                temporary_client.close()
        return summary

    def _remove_managed_skill(self, skill_id: str) -> int:
        removed = 0
        if not self.skill_dir.is_dir():
            return 0
        for child in list(self.skill_dir.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            marker = parse_skill_manifest(child)
            if not marker:
                continue
            if marker.get("installation_id") != self.installation_id:
                continue
            if marker.get("skill_id") != skill_id:
                continue
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
        return removed

    def _verify_discovery_dir(self, discovery: Path, marker: dict[str, Any]) -> bool:
        try:
            files = [
                (path, data)
                for path, data in read_package_files(discovery)
                if path != ".orbit-managed.json"
            ]
        except (OSError, SkillError):
            return False
        manifest = manifest_from_files(files)
        return package_hash_from_manifest(manifest) == marker.get("package_hash")

    def _activate_package(
        self,
        job: dict[str, Any],
        files: list[tuple[str, bytes]],
        manifest: list[dict[str, Any]],
    ) -> None:
        skill_name = str(job["skill_name"])
        validate_relative_path(skill_name)
        discovery = self.skill_dir / skill_name
        self.skill_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = {
            "managed_by": "orbit",
            "installation_id": self.installation_id,
            "skill_id": job["skill_id"],
            "skill_name": skill_name,
            "release_id": job["release_id"],
            "version": job["version"],
            "package_hash": job["package_hash"],
            "files": manifest,
            "installed_at": _utc_now(),
        }
        temporary = self.skill_dir / f".orbit-tmp-{uuid.uuid4().hex}"
        try:
            write_package_files(temporary, files)
            (temporary / ".orbit-managed.json").write_text(
                json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            if discovery.exists():
                backup = self.skill_dir / f".orbit-old-{uuid.uuid4().hex}"
                discovery.rename(backup)
                try:
                    temporary.rename(discovery)
                except BaseException:
                    backup.rename(discovery)
                    raise
                shutil.rmtree(backup, ignore_errors=True)
            else:
                temporary.rename(discovery)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

    def _process_delivery(self, job: dict[str, Any]) -> dict[str, Any]:
        job_id = str(job["job_id"])
        skill_id = str(job["skill_id"])
        skill_name = str(job["skill_name"])
        release_id = str(job["release_id"])
        package_hash = str(job["package_hash"])
        discovery = self.skill_dir / skill_name
        marker = parse_skill_manifest(discovery) if discovery.exists() else None
        if discovery.exists() and marker is None:
            response = self.client.ack_delivery(
                job_id,
                {
                    "stage": "conflict",
                    "release_id": release_id,
                    "error": "本地已有未纳管同名 Skill 目录，未覆盖",
                },
            )
            return {"status": "conflict", "response": response}
        if marker is not None:
            if marker.get("installation_id") != self.installation_id:
                response = self.client.ack_delivery(
                    job_id,
                    {
                        "stage": "conflict",
                        "release_id": release_id,
                        "error": "同名 Skill 目录由其他接入实例管理",
                    },
                )
                return {"status": "conflict", "response": response}
            if not self._verify_discovery_dir(discovery, marker):
                response = self.client.ack_delivery(
                    job_id,
                    {
                        "stage": "conflict",
                        "release_id": release_id,
                        "error": "本地受管 Skill 文件已被修改，需人工处理",
                    },
                )
                return {"status": "conflict", "response": response}
            if (
                marker.get("release_id") == release_id
                and marker.get("package_hash") == package_hash
            ):
                response = self.client.ack_delivery(
                    job_id,
                    {"stage": "installed", "release_id": release_id, "package_hash": package_hash},
                )
                return {"status": "installed", "response": response}
        version_dir = self.versions_dir / skill_id / release_id
        files: list[tuple[str, bytes]]
        manifest: list[dict[str, Any]]
        if version_dir.is_dir():
            try:
                files = read_package_files(version_dir)
                manifest = manifest_from_files(files)
                if package_hash_from_manifest(manifest) != package_hash:
                    shutil.rmtree(version_dir, ignore_errors=True)
                    raise ValueError("本地版本目录哈希不匹配")
            except (OSError, SkillError, ValueError) as exc:
                response = self.client.ack_delivery(
                    job_id,
                    {"stage": "failed", "release_id": release_id, "error": str(exc)},
                )
                return {"status": "failed", "response": response}
        else:
            try:
                package = self.client.download_package(job_id)
                if package.get("package_hash") != package_hash:
                    raise SkillError("SKILL_PACKAGE_HASH_MISMATCH", "下载包整包哈希与目标不一致")
                files = decode_package_files(
                    package.get("files", []),
                    max_file_bytes=262144,
                    max_total_bytes=4 * 1024 * 1024,
                    max_files=128,
                    expected_hash=package_hash,
                )
                manifest = manifest_from_files(files)
                temporary = version_dir.parent / f".tmp-{uuid.uuid4().hex}"
                try:
                    write_package_files(temporary, files)
                    temporary.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    temporary.rename(version_dir)
                except BaseException:
                    shutil.rmtree(temporary, ignore_errors=True)
                    raise
                self.client.ack_delivery(
                    job_id,
                    {
                        "stage": "downloaded",
                        "release_id": release_id,
                        "package_hash": package_hash,
                    },
                )
            except (SkillError, ClientError, OSError, ValueError) as exc:
                try:
                    response = self.client.ack_delivery(
                        job_id,
                        {"stage": "failed", "release_id": release_id, "error": str(exc)},
                    )
                    return {"status": "failed", "response": response}
                except Exception:
                    return {"status": "failed", "error": str(exc)}
        active_runs = len(self.queue.active_runs())
        capabilities = self.capabilities()
        parallel_isolated = bool(
            capabilities.get("features", {}).get("parallel_session_skill_isolation", False)
        )
        if active_runs > 0 and not parallel_isolated:
            return {
                "status": "deferred",
                "reason": "存在在途运行且引擎不支持并行会话 Skill 目录隔离，等待空闲后切换",
            }
        try:
            self._activate_package(job, files, manifest)
            response = self.client.ack_delivery(
                job_id,
                {
                    "stage": "installed",
                    "release_id": release_id,
                    "package_hash": package_hash,
                },
            )
            return {"status": "installed", "response": response}
        except (OSError, SkillError, ValueError, ClientError) as exc:
            try:
                response = self.client.ack_delivery(
                    job_id,
                    {"stage": "failed", "release_id": release_id, "error": str(exc)},
                )
                return {"status": "failed", "response": response}
            except Exception:
                return {"status": "failed", "error": str(exc)}

    def sync(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"flush": self.flush(), "errors": []}
        verified = self.queue.get_state("connectivity_verified", {})
        if not verified.get("verified"):
            probe_result = self.probe()
            summary["probe"] = probe_result
            if not probe_result.get("verified"):
                summary["errors"].append(f"probe: {probe_result.get('error')}")
                return summary
        try:
            response = self.client.sync(self.queue.active_run_ids())
        except Exception as exc:
            summary["errors"].append(f"sync: {exc}")
            return summary
        summary["notifications"] = response.get("notifications", [])
        self.queue.record_notifications(summary["notifications"])
        summary["revocations"] = []
        for item in response.get("revocations", []):
            binding_id = str(item.get("binding_id") or "")
            skill_id = str(item.get("skill_id") or "")
            removed = self._remove_managed_skill(skill_id)
            try:
                if binding_id:
                    self.client.ack_revocation(binding_id)
                summary["revocations"].append(
                    {"binding_id": binding_id, "skill_id": skill_id, "removed": removed}
                )
            except Exception as exc:
                summary["errors"].append(f"revocation {binding_id}: {exc}")
        summary["deliveries"] = []
        for job in response.get("deliveries", []):
            try:
                result = self._process_delivery(job)
                summary["deliveries"].append(
                    {
                        "job_id": job.get("job_id"),
                        "skill_id": job.get("skill_id"),
                        "release_id": job.get("release_id"),
                        "version": job.get("version"),
                        **result,
                    }
                )
            except Exception as exc:
                summary["errors"].append(f"delivery {job.get('job_id')}: {exc}")
        return summary

    def import_skill(self, path: Path) -> dict[str, Any]:
        files = read_package_files(path)
        payload = []
        for relative, data in files:
            payload.append(
                {
                    "path": relative,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size": len(data),
                    "encoding": "base64",
                    "content": base64.b64encode(data).decode("ascii"),
                }
            )
        return self.client.import_skill(payload, str(path))

    def status(self) -> dict[str, Any]:
        return {
            "installation_id": self.installation_id,
            "engine": self.engine,
            "server_url": self.server_url,
            "config_dir": str(self.config_dir),
            "skill_dir": str(self.skill_dir),
            "state_dir": str(self.state_dir),
            "connectivity": self.queue.get_state("connectivity_verified", {"verified": False}),
            "capabilities": self.capabilities(),
            "managed_skills": self._managed_manifest_snapshot(),
            "local_skills": self.discover_local_skills(),
            "notifications": self.queue.list_notifications(),
            "queue": self.queue.status(),
        }
