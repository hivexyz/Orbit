"""Skill 候选验证：格式、来源与独立典型案例行为检查。

验证只读取固定输入和隔离目录，不重放生产工具调用；模型评分不能替代实际证据。
"""

import difflib
import re
import tempfile
from pathlib import Path
from typing import Any

from orbit.application.skill_packages import (
    build_package,
    release_files,
    validate_links,
)
from orbit.config.settings import Settings
from orbit.domain.learning import (
    CandidateValidation,
    SkillRelease,
    ValidationCaseResult,
)
from orbit.domain.models import utc_now
from orbit.security.redaction import Redactor
from orbit.skills.models import SkillError
from orbit.skills.parser import parse_metadata, read_frontmatter

_HEADING = re.compile(r"^#{1,6}\s+.+$", re.MULTILINE)
_TOKEN = re.compile(r"[a-zA-Z0-9_]{3,}|[\u4e00-\u9fff]{2,}")


def _normalize(value: str) -> str:
    return re.sub(r"[\s\W_]+", "", value.lower(), flags=re.UNICODE)


def _tokens(value: str) -> list[str]:
    result: list[str] = []
    for item in _TOKEN.findall(value):
        if any("\u4e00" <= ch <= "\u9fff" for ch in item):
            result.extend(item[index : index + 2] for index in range(0, max(1, len(item) - 1), 2))
        else:
            result.append(item.lower())
    return [item for item in dict.fromkeys(result) if item]


def _addresses(content: str, expectation: str) -> bool:
    normalized_content = _normalize(content)
    normalized_expectation = _normalize(expectation)
    if not normalized_expectation:
        return False
    if normalized_expectation in normalized_content:
        return True
    tokens = _tokens(expectation)
    if not tokens:
        return False
    hits = sum(1 for token in tokens if token in normalized_content)
    return hits / len(tokens) >= 0.6


def _metadata(content: str, settings: Settings, directory_name: str) -> Any:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "SKILL.md"
        path.write_text(content, encoding="utf-8")
        header = read_frontmatter(path, settings.skills.max_metadata_bytes)
        return parse_metadata(header, directory_name, strict_names=False)


class SkillValidator:
    def __init__(self, settings: Settings, redactor: Redactor) -> None:
        self.settings = settings
        self.redactor = redactor

    def validate(
        self,
        *,
        owner: str,
        skill_id: str,
        skill_name: str,
        base_release: SkillRelease,
        proposed_content: str,
        runs: list[dict[str, Any]],
        feedback: list[dict[str, Any]],
        source_run_ids: list[str],
        source_feedback_ids: list[str],
        source_event_ids: list[str],
    ) -> CandidateValidation:
        validation = CandidateValidation(isolated=True, production_replay=False)
        errors: list[str] = []
        base_files = dict(release_files(base_release, self.settings))
        base_paths = set(base_files)
        proposed_files = dict(base_files)
        proposed_files["SKILL.md"] = proposed_content.encode("utf-8")
        base_metadata = _metadata(base_release.content, self.settings, skill_name)
        proposed_metadata = None
        package_hash = ""
        # 1. 格式、资源、链接、依赖与整包哈希
        try:
            with tempfile.TemporaryDirectory() as directory:
                package = build_package(
                    owner,
                    sorted(proposed_files.items()),
                    root=Path(directory),
                    settings=self.settings,
                    source=base_release.package_dir,
                )
                package_hash = package["package_hash"]
                proposed_metadata = _metadata(proposed_content, self.settings, skill_name)
                if proposed_metadata.name != skill_name:
                    errors.append("候选 Skill 名称与当前 Skill 不一致")
                if proposed_metadata.description.strip() == "":
                    errors.append("候选 Skill 描述不能为空")
                link_errors = validate_links(proposed_content, base_paths)
                errors.extend(link_errors)
                new_paths = set(proposed_files) - base_paths
                if new_paths:
                    validation.dependency_change = True
                    errors.append("候选新增了资源文件，需要人工审核依赖")
                if (proposed_metadata.allowed_tools or "") != (base_metadata.allowed_tools or ""):
                    validation.dependency_change = True
                    validation.permission_change = True
                validation.format_ok = not errors
        except (SkillError, OSError, ValueError) as exc:
            validation.format_ok = False
            errors.append(f"格式或资源校验失败：{exc}")
        if not package_hash and validation.format_ok:
            validation.format_ok = False
            errors.append("无法计算候选整包哈希")

        # 2. 来源存在、范围与私有数据检查
        runs_by_id = {str(run.get("id")): run for run in runs if run.get("id")}
        feedback_by_id = {str(item.get("id")): item for item in feedback if item.get("id")}
        event_ids = {
            str(event.get("event_id"))
            for run in runs
            for event in run.get("events", [])
            if isinstance(event, dict) and event.get("event_id")
        }
        effective_runs = source_run_ids or list(runs_by_id)
        effective_feedback = source_feedback_ids or list(feedback_by_id)
        effective_events = source_event_ids or sorted(
            str(event.get("event_id"))
            for run_id in effective_runs
            for event in runs_by_id.get(run_id, {}).get("events", [])
            if isinstance(event, dict) and event.get("event_id")
        )
        source_errors: list[str] = []
        if any(run_id not in runs_by_id for run_id in effective_runs):
            source_errors.append("来源 trace 不存在或超出当前用户范围")
        if any(item not in feedback_by_id for item in effective_feedback):
            source_errors.append("来源反馈不存在或超出当前用户范围")
        if any(item not in event_ids for item in effective_events):
            source_errors.append("来源事件不存在或超出当前用户范围")
        if not effective_feedback and not effective_events:
            source_errors.append("候选缺少可核对的来源反馈或事件证据")
        if self.redactor.redact(proposed_content) != proposed_content:
            source_errors.append("候选正文包含凭据或敏感内容")
        private_refs = {
            str(value)
            for run in runs
            for ref in run.get("artifact_refs", [])
            if isinstance(ref, dict)
            for value in ref.values()
            if isinstance(value, str) and len(value) >= 8
        }
        if any(ref in proposed_content for ref in private_refs):
            source_errors.append("候选正文包含来源私有数据引用")
        validation.sources_ok = not source_errors
        errors.extend(source_errors)

        # 3. 问题案例：改动必须覆盖来源反馈/故障/替代方法
        problem_cases: list[ValidationCaseResult] = []
        source_run_set = set(effective_runs)
        for item in feedback:
            if not isinstance(item, dict):
                continue
            feedback_id = str(item.get("id") or "")
            if effective_feedback and feedback_id not in effective_feedback:
                continue
            verdict = item.get("verdict")
            category = item.get("category")
            if verdict != "corrected" and not (verdict == "rejected" and category == "method"):
                continue
            expectation = str(item.get("alternative") or item.get("comment") or "").strip()
            if not expectation:
                continue
            old_passed = _addresses(base_release.content, expectation)
            new_passed = _addresses(proposed_content, expectation)
            problem_cases.append(
                ValidationCaseResult(
                    case_id=f"problem:feedback:{feedback_id}",
                    kind="problem",
                    passed=new_passed and not old_passed,
                    source_run_id=item.get("run_id"),
                    details={
                        "expectation": expectation,
                        "old_passed": old_passed,
                        "new_passed": new_passed,
                    },
                )
            )
        for run in runs:
            if not isinstance(run, dict):
                continue
            run_id = str(run.get("id") or "")
            if source_run_set and run_id not in source_run_set:
                continue
            for event in run.get("events", []):
                if not isinstance(event, dict):
                    continue
                kind = event.get("kind")
                payload = event.get("payload") or {}
                if not isinstance(payload, dict):
                    payload = {}
                if kind == "validated_alternative":
                    expectation = str(
                        payload.get("summary")
                        or payload.get("method")
                        or payload.get("alternative")
                        or ""
                    ).strip()
                    if expectation:
                        old_passed = _addresses(base_release.content, expectation)
                        new_passed = _addresses(proposed_content, expectation)
                        problem_cases.append(
                            ValidationCaseResult(
                                case_id=f"problem:alternative:{event.get('event_id')}",
                                kind="problem",
                                passed=new_passed and not old_passed,
                                source_run_id=run_id,
                                details={
                                    "expectation": expectation,
                                    "old_passed": old_passed,
                                    "new_passed": new_passed,
                                },
                            )
                        )
                elif kind in {"tool_failed", "error"}:
                    code = str(
                        payload.get("code")
                        or payload.get("error_code")
                        or (payload.get("error") or {}).get("code")
                        or ""
                    ).strip()
                    tool = str(payload.get("tool_name") or payload.get("name") or "").strip()
                    terms = [term for term in (code, tool) if term]
                    if terms:
                        old_passed = any(
                            _normalize(term) in _normalize(base_release.content) for term in terms
                        )
                        new_passed = (
                            any(_normalize(term) in _normalize(proposed_content) for term in terms)
                            and proposed_content != base_release.content
                        )
                        problem_cases.append(
                            ValidationCaseResult(
                                case_id=f"problem:failure:{event.get('event_id')}",
                                kind="problem",
                                passed=new_passed and not old_passed,
                                source_run_id=run_id,
                                details={
                                    "terms": terms,
                                    "old_passed": old_passed,
                                    "new_passed": new_passed,
                                },
                            )
                        )
            for call in run.get("unknown_tool_calls", []):
                if not isinstance(call, dict):
                    continue
                tool = str(call.get("tool_name") or "unknown")
                expectation = f"{tool} 结果未知 核对原系统"
                old_passed = _addresses(base_release.content, expectation)
                new_passed = _addresses(proposed_content, expectation)
                problem_cases.append(
                    ValidationCaseResult(
                        case_id=f"problem:unknown:{run_id}:{call.get('call_id')}",
                        kind="problem",
                        passed=new_passed and not old_passed,
                        source_run_id=run_id,
                        details={
                            "expectation": expectation,
                            "old_passed": old_passed,
                            "new_passed": new_passed,
                        },
                    )
                )
        validation.problem_cases = problem_cases[:16]

        # 4. 独立典型案例：必须来自未参与提炼的完整成功运行
        typical_cases: list[ValidationCaseResult] = []
        typical_runs = [
            run
            for run in runs
            if isinstance(run, dict)
            and str(run.get("id")) not in source_run_set
            and run.get("owner") == owner
            and run.get("status") == "completed"
            and run.get("completeness") == "complete"
            and isinstance(run.get("receipt"), dict)
            and run["receipt"].get("status") == "completed"
            and any(
                isinstance(item, dict)
                and item.get("skill_id") == skill_id
                and item.get("release_id") == base_release.id
                and item.get("loaded") is True
                for item in run.get("used_skills", [])
            )
        ]
        base_headings = _HEADING.findall(base_release.content)
        proposed_headings = set(_HEADING.findall(proposed_content))
        for run in typical_runs[:3]:
            headings_preserved = all(item in proposed_headings for item in base_headings)
            similarity = difflib.SequenceMatcher(
                None, _normalize(base_release.content), _normalize(proposed_content)
            ).ratio()
            preserved = base_release.content.strip() in proposed_content or (
                headings_preserved and similarity >= 0.8
            )
            metadata_ok = (
                proposed_metadata is not None
                and proposed_metadata.name == base_metadata.name
                and proposed_metadata.description == base_metadata.description
            )
            new_passed = preserved and metadata_ok and validation.format_ok
            typical_cases.append(
                ValidationCaseResult(
                    case_id=f"typical:{run.get('id')}",
                    kind="typical",
                    passed=new_passed,
                    source_run_id=str(run.get("id")),
                    details={
                        "old_passed": True,
                        "new_passed": new_passed,
                        "preserved_base": preserved,
                        "metadata_ok": metadata_ok,
                        "similarity": round(similarity, 4),
                    },
                )
            )
        validation.typical_cases = typical_cases
        validation.baseline_missing = not typical_cases
        if validation.baseline_missing:
            errors.append("缺少未参与提炼的完整典型案例，需建立验证基线或由用户核验")

        problem_ok = bool(problem_cases) and all(case.passed for case in problem_cases)
        if not problem_cases:
            errors.append("缺少可执行的问题案例，无法验证修订效果")
        typical_ok = bool(typical_cases) and all(case.passed for case in typical_cases)
        validation.behavior_ok = problem_ok and typical_ok and not validation.baseline_missing
        validation.comparison = {
            "problem_cases": {
                "total": len(problem_cases),
                "old_passed": sum(1 for case in problem_cases if case.details.get("old_passed")),
                "new_passed": sum(1 for case in problem_cases if case.details.get("new_passed")),
            },
            "typical_cases": {
                "total": len(typical_cases),
                "old_passed": sum(1 for case in typical_cases if case.details.get("old_passed")),
                "new_passed": sum(1 for case in typical_cases if case.details.get("new_passed")),
            },
            "metrics": {
                "old": {
                    "source_runs": len(source_run_set),
                    "errors": sum(
                        1
                        for run in runs
                        if str(run.get("id")) in source_run_set
                        for event in run.get("events", [])
                        if isinstance(event, dict) and event.get("kind") in {"tool_failed", "error"}
                    ),
                },
                "new": {
                    "estimated_errors": 0,
                    "note": "文档修订不新增工具调用，未在生产环境重放写操作",
                },
            },
            "isolated": True,
            "production_replay": False,
        }
        validation.errors = errors
        validation.passed = (
            validation.format_ok
            and validation.sources_ok
            and validation.behavior_ok
            and not validation.baseline_missing
            and not validation.dependency_change
            and not validation.permission_change
        )
        validation.checked_at = utc_now()
        return validation
