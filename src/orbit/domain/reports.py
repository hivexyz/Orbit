"""报告展示限制是纯数据规则，执行器与存储层共同复用。"""

from orbit.domain.models import TaskReport


def bound_report(report: TaskReport, max_bytes: int) -> TaskReport:
    """裁剪展示字段，保留完成状态、总步骤数和用量；全文仍在归档中。"""
    while len(report.model_dump_json().encode()) > max_bytes:
        if report.evidence:
            report.evidence.pop(0)
        elif report.completed_steps:
            report.completed_steps.pop(0)
        elif len(report.unfinished) > 1:
            report.unfinished.pop(0)
        else:
            report.answer = report.answer[:128]
            report.unfinished = [item[:128] for item in report.unfinished]
            break
    return report
