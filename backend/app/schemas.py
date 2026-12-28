from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class LoginRequest(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    currentPassword: str = Field(min_length=1, max_length=256)
    newPassword: str = Field(min_length=12, max_length=256)


class ChecklistRequest(BaseModel):
    done: bool
    periodStart: date
    expectedRevision: int = Field(ge=0)


class StartRequest(BaseModel):
    taskId: str | None = None
    customTitle: str | None = Field(default=None, min_length=1, max_length=80)
    expectedRevision: int = Field(ge=0)

    @model_validator(mode="after")
    def exactly_one_target(self):
        if (self.taskId is None) == (self.customTitle is None):
            raise ValueError("Informe exatamente taskId ou customTitle")
        if self.customTitle is not None and self.customTitle != self.customTitle.strip():
            raise ValueError("O título deve estar sem espaços nas pontas")
        return self


class TimerRevisionRequest(BaseModel):
    expectedRevision: int = Field(ge=0)
    suspendForeground: bool = False
    reason: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def trim_reason(self):
        if self.reason is not None:
            self.reason = self.reason.strip() or None
        return self


class InterruptRequest(BaseModel):
    taskId: str | None = None
    customTitle: str | None = Field(default=None, min_length=1, max_length=80)
    reason: str | None = Field(default=None, max_length=80)
    expectedRevision: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_target_and_text(self):
        if (self.taskId is None) == (self.customTitle is None):
            raise ValueError("Informe exatamente taskId ou customTitle")
        if self.customTitle is not None:
            self.customTitle = self.customTitle.strip()
            if not self.customTitle:
                raise ValueError("O nome da atividade não pode ficar vazio")
        if self.reason is not None:
            self.reason = self.reason.strip() or None
        return self


class EffortRequest(BaseModel):
    stairs: int | None = Field(default=None, ge=0)
    effort: Literal[1, 2, 3] | None = None
    expectedRevision: int = Field(ge=0)
