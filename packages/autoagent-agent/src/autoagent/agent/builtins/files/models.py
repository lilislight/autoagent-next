"""Public models, constants, and callback types for built-in FileTools."""

from collections.abc import Callable
from typing import Literal

from pydantic import Field

from autoagent.agent.models import Model

DEFAULT_MAX_OUTPUT_BYTES = 50 * 1024
DEFAULT_MAX_FILE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_IMAGE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_SCAN_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 10_000
DEFAULT_SEARCH_TIMEOUT_SECONDS = 10.0
DEFAULT_REGEX_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_DIFF_BYTES = 50 * 1024
DEFAULT_READ_LIMIT = 2000
DEFAULT_MAX_LINE_CHARS = 2000
DEFAULT_MAX_GREP_LINE_CHARS = 65_536

DEFAULT_IGNORE_DIRECTORIES: tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
)


class FileEdit(Model):
    """Single exact-text replacement applied to an original file snapshot."""

    old_text: str = Field(
        min_length=1,
        description=(
            "Exact original text to match, including whitespace, without read_file "
            "line number labels."
        ),
    )
    new_text: str = Field(
        description="Replacement text; pass an empty string to delete the matched text."
    )
    replace_all: bool = Field(
        default=False,
        description=(
            "Replace every non-overlapping occurrence of old_text; otherwise old_text "
            "must occur uniquely."
        ),
    )


class FileChange(Model):
    """Notification payload describing a committed filesystem mutation."""

    operation: Literal["create", "modify", "delete", "move", "copy"]
    path: str
    destination: str | None = None
    is_directory: bool = False
    diff: str | None = None
    diff_truncated: bool = False
    additions: int | None = None
    deletions: int | None = None


FileChangeHandler = Callable[[FileChange], None]

__all__ = [
    "DEFAULT_IGNORE_DIRECTORIES",
    "DEFAULT_MAX_DIFF_BYTES",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_GREP_LINE_CHARS",
    "DEFAULT_MAX_IMAGE_BYTES",
    "DEFAULT_MAX_LINE_CHARS",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_MAX_SCAN_BYTES",
    "DEFAULT_READ_LIMIT",
    "DEFAULT_REGEX_TIMEOUT_SECONDS",
    "DEFAULT_SEARCH_TIMEOUT_SECONDS",
    "FileChange",
    "FileChangeHandler",
    "FileEdit",
]
