import pytest
from pydantic import ValidationError

from backend.app.schemas import InterruptRequest, TimerRevisionRequest


def test_interrupt_requires_one_valid_target_and_trims_text():
    request = InterruptRequest(
        customTitle="  Preparar jantar  ", expectedRevision=12, reason="  Jantar  "
    )
    assert request.customTitle == "Preparar jantar"
    assert request.reason == "Jantar"


@pytest.mark.parametrize(
    "payload",
    [
        {"expectedRevision": 3},
        {"taskId": "task-a", "customTitle": "Atividade", "expectedRevision": 3},
        {"customTitle": "   ", "expectedRevision": 3},
        {"customTitle": "x" * 81, "expectedRevision": 3},
    ],
)
def test_interrupt_rejects_ambiguous_or_invalid_targets(payload):
    with pytest.raises(ValidationError):
        InterruptRequest(**payload)


def test_suspended_resume_requires_explicit_foreground_choice_field():
    request = TimerRevisionRequest(expectedRevision=5, suspendForeground=True, reason="Troca")
    assert request.suspendForeground is True
    assert request.reason == "Troca"
