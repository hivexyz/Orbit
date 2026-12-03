import pytest
from pydantic import ValidationError

from orbit.domain.models import Action, TaskRequest


@pytest.mark.parametrize(
    "payload",
    [{"task": " "}, {"task": "a", "tool": "x", "skill": "y"}, {"task": "a", "allow_writes": True}],
)
def test_task_request_rejects_invalid_contracts(payload):
    with pytest.raises(ValidationError):
        TaskRequest.model_validate(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "final"},
        {"kind": "final", "answer": " "},
        {"kind": "tool"},
        {"kind": "shell", "name": "cmd"},
    ],
)
def test_action_rejects_incomplete_or_unknown_operations(payload):
    with pytest.raises(ValidationError):
        Action.model_validate(payload)
