# Copyright (c) 2026 jlee-ax
"""Validate management tool inputs before they reach process operations."""

from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field


class ToolInput(BaseModel):
    """Reject unknown input fields at the management boundary."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")


class EmptyInput(ToolInput):
    """No arguments are accepted for lifecycle queries."""


class ProjectInput(ToolInput):
    """Locate the project whose environments should be discovered."""

    project: str = str(Path.cwd())


class PythonInput(ToolInput):
    """Require an explicit interpreter invocation path."""

    python_path: str


class CreateInput(ToolInput):
    """Describe an explicitly requested new virtual environment."""

    base_python: str
    target_path: str


class StartInput(PythonInput):
    """Bind a user's interpreter choice to a project."""

    shared: bool = Field(
        default=False,
        strict=True,
        description=(
            "Opt in to one verified session shared by multiple persistent relays. "
            "Requires serve --persistent. Each attachment selects its own notebooks."
        ),
    )
    auto_reconnect: bool = Field(
        default=False,
        strict=True,
        description="Restore a lost notebook transport in this verified session. Never rerun code.",
    )

    project: str = str(Path.cwd())


class AttachInput(StartInput):
    """Attach only an explicitly selected saved state, project, and interpreter."""

    state_dir: str


class NotebookInput(ToolInput):
    """Bind notebook activation to the selected kernel, with empty creation by default."""

    notebook_name: str
    notebook_path: str
    mode: Literal["connect", "create"] = "connect"
    kernel_id: str | None = None


class TrackedOperationInput(ToolInput):
    """Select one stable caller-generated canonical execution identifier."""

    operation_id: str = Field(pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")


class TrackedSubmitInput(TrackedOperationInput):
    """Explicitly opt in to private bounded persistence of a code execution receipt."""

    code: str = Field(min_length=1, max_length=262144)


class TrackedReceiptInput(TrackedOperationInput):
    """Read a private saved receipt without a running controller or token."""

    state_dir: str


class TrackedSavedInput(TrackedReceiptInput):
    """Require explicit saved project and Python selection for transient receipt observation."""

    project: str
    python_path: str


class TrackedListInput(ToolInput):
    """List bounded execution receipt summaries in the exact selected state directory."""

    state_dir: str


class ReceiptLookup(TrackedReceiptInput):
    """Select a queue receipt or a notebook tool result."""

    kind: Literal["snippet", "notebook", "queued"] = "snippet"


class ReceiptListing(TrackedListInput):
    """Select the receipt collection without retrieving any outputs."""

    kind: Literal["snippet", "notebook", "queued"] = "snippet"
