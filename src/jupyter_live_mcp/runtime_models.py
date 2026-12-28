# Copyright (c) 2026 jlee-ax
"""Typed Jupyter session metadata; authentication secrets are never serialized."""

from typing import ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

REGISTRY_VERSION: Final = 2


class BackendTarget(BaseModel):
    """Non-secret launch data for an isolated, still inactive transport."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    project: str
    python: str
    state_dir: str
    url: str


class SessionInfo(BaseModel):
    """Public identity of a selected-environment Jupyter session."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    project: str
    python: str
    prefix: str
    url: str
    token_file: str
    kernel_id: str
    kernel_name: str
    state_dir: str
    registry_version: Literal[1, 2] = 1
    kernel_generation: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    environment_fingerprint: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    receipt_control_profile: Literal["local-pinned-v1"] | None = None
    document_profile: Literal["local-document-v1"] | None = None


class KernelInfo(BaseModel):
    """Parse the relevant fields of Jupyter's kernel REST response."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)
    id: str
    name: str
    execution_state: str | None = None


class SessionRuntimeError(RuntimeError):
    """An actionable runtime failure without subprocess secrets."""

    def __init__(self, reason: str) -> None:
        """Carry only a safe, caller-facing failure reason."""
        self.reason: str = reason
        super().__init__(reason)
