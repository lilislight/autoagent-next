"""FileTools facade exposing seven production local file FunctionTools."""

import asyncio
import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from autoagent.agent.builtins.files._content import (
    edit_file_sync,
    read_file_sync,
    write_file_sync,
)
from autoagent.agent.builtins.files._manage import manage_files_sync
from autoagent.agent.builtins.files._search import (
    glob_sync,
    grep_sync,
    list_directory_sync,
)
from autoagent.agent.builtins.files.models import (
    DEFAULT_IGNORE_DIRECTORIES,
    DEFAULT_MAX_DIFF_BYTES,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_IMAGE_BYTES,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_SCAN_BYTES,
    DEFAULT_READ_LIMIT,
    DEFAULT_REGEX_TIMEOUT_SECONDS,
    DEFAULT_SEARCH_TIMEOUT_SECONDS,
    FileChange,
    FileChangeHandler,
    FileEdit,
)
from autoagent.agent.models import LLMContent
from autoagent.agent.tools import FunctionTool

logger = logging.getLogger(__name__)


class FileTools:
    """Workspace-bound collection of seven local file FunctionTools."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        ignore_directories: Iterable[str] = DEFAULT_IGNORE_DIRECTORIES,
        on_change: FileChangeHandler | None = None,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        max_scan_bytes: int = DEFAULT_MAX_SCAN_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        search_timeout_seconds: float = DEFAULT_SEARCH_TIMEOUT_SECONDS,
        regex_timeout_seconds: float = DEFAULT_REGEX_TIMEOUT_SECONDS,
        max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
    ) -> None:
        if isinstance(workspace, str) and (not workspace or "\x00" in workspace):
            raise ValueError("workspace must be a non-empty directory path.")
        try:
            resolved = Path(workspace).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(
                f"Invalid workspace directory {workspace!r}: {exc}"
            ) from exc
        if not resolved.is_dir():
            raise NotADirectoryError(f"workspace is not a directory: {resolved}")

        for label, val in (
            ("max_output_bytes", max_output_bytes),
            ("max_file_bytes", max_file_bytes),
            ("max_image_bytes", max_image_bytes),
            ("max_scan_bytes", max_scan_bytes),
            ("max_entries", max_entries),
            ("search_timeout_seconds", search_timeout_seconds),
            ("regex_timeout_seconds", regex_timeout_seconds),
            ("max_diff_bytes", max_diff_bytes),
        ):
            if val <= 0:
                raise ValueError(f"{label} must be positive, got {val!r}")

        self._workspace = resolved
        self._max_output_bytes = max_output_bytes
        self._ignore_directories = frozenset(ignore_directories)
        self._on_change = on_change
        self._max_file_bytes = max_file_bytes
        self._max_image_bytes = max_image_bytes
        self._max_scan_bytes = max_scan_bytes
        self._max_entries = max_entries
        self._search_timeout_seconds = search_timeout_seconds
        self._regex_timeout_seconds = regex_timeout_seconds
        self._max_diff_bytes = max_diff_bytes

        self.read_file = FunctionTool(self._make_read_file(), name="read_file")
        self.write_file = FunctionTool(self._make_write_file(), name="write_file")
        self.edit_file = FunctionTool(self._make_edit_file(), name="edit_file")
        self.list_directory = FunctionTool(
            self._make_list_directory(), name="list_directory"
        )
        self.glob = FunctionTool(self._make_glob(), name="glob")
        self.grep = FunctionTool(self._make_grep(), name="grep")
        self.manage_files = FunctionTool(self._make_manage_files(), name="manage_files")
        self._tools: tuple[FunctionTool, ...] = (
            self.read_file,
            self.write_file,
            self.edit_file,
            self.list_directory,
            self.glob,
            self.grep,
            self.manage_files,
        )

    @property
    def workspace(self) -> Path:
        """Resolved canonical workspace directory path."""
        return self._workspace

    def __iter__(self) -> Iterator[FunctionTool]:
        return iter(self._tools)

    def _notify_change(self, change: FileChange) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(change)
        except Exception:
            logger.exception("File change callback failed")

    async def _run_io[T](self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        cancel_event = threading.Event()
        try:
            return await asyncio.to_thread(
                fn, *args, cancel_event=cancel_event, **kwargs
            )
        finally:
            cancel_event.set()

    def _make_read_file(self) -> Callable[..., Any]:
        async def read_file(
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description=(
                        "Path to a regular file (relative to workspace or absolute). "
                        "Supports UTF-8, BOM UTF-16 text, and PNG/JPEG/GIF/WebP images."
                    ),
                ),
            ],
            offset: Annotated[
                int,
                Field(
                    ge=1,
                    description=(
                        "1-based starting line number for text files (ignored for images)."
                    ),
                ),
            ] = 1,
            limit: Annotated[
                int,
                Field(
                    ge=1,
                    description=(
                        "Maximum number of lines to return (default 2000; ignored for images)."
                    ),
                ),
            ] = DEFAULT_READ_LIMIT,
        ) -> str | list[LLMContent]:
            """Read a text file with 1-based line numbers or load a supported image file.

            Paths may be relative to the workspace or absolute. Long lines over 2000
            characters are truncated with an explicit marker, and output is bounded by
            the configured byte budget; follow the reported next offset to continue
            reading subsequent lines. Binary files other than PNG/JPEG/GIF/WebP are
            rejected—use manage_files(operation='stat') for metadata instead.
            """
            return await self._run_io(
                read_file_sync,
                self._workspace,
                path,
                offset=offset,
                limit=limit,
                max_output_bytes=self._max_output_bytes,
                max_image_bytes=self._max_image_bytes,
                max_scan_bytes=self._max_scan_bytes,
                timeout_seconds=self._search_timeout_seconds,
            )

        return read_file

    def _make_write_file(self) -> Callable[..., Any]:
        async def write_file(
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description=(
                        "Target file path (relative to workspace or absolute). "
                        "Parent directories are created automatically."
                    ),
                ),
            ],
            content: Annotated[
                str,
                Field(
                    description="Complete UTF-8 text content to write (replaces existing content)."
                ),
            ],
        ) -> str:
            """Create a new UTF-8 file or atomically overwrite an existing file.

            Automatically creates missing parent directories. No prior read is required;
            prefer edit_file for surgical edits to existing text files. Fails before
            writing if content exceeds the configured file size limit or targets a
            directory or dangling symlink.
            """

            def _op(*, cancel_event: threading.Event) -> str:
                msg, change = write_file_sync(
                    self._workspace,
                    path,
                    content,
                    max_file_bytes=self._max_file_bytes,
                    max_output_bytes=self._max_output_bytes,
                    max_diff_bytes=self._max_diff_bytes,
                    need_change=self._on_change is not None,
                    cancel_event=cancel_event,
                )
                if change is not None:
                    self._notify_change(change)
                return msg

            return await self._run_io(_op)

        return write_file

    def _make_edit_file(self) -> Callable[..., Any]:
        async def edit_file(
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description="Path to an existing text file (relative to workspace or absolute).",
                ),
            ],
            edits: Annotated[
                list[FileEdit],
                Field(
                    min_length=1,
                    description=(
                        "Ordered batch of exact replacements matched against the same "
                        "original file snapshot. Matches must be unique unless "
                        "replace_all=True and must not overlap."
                    ),
                ),
            ],
        ) -> str:
            """Apply one or more exact non-overlapping text replacements atomically.

            All edits match against the original file text without read_file line
            labels; if any edit fails to match uniquely or overlaps another edit, no
            changes are written. Preserves existing BOM, UTF-8/UTF-16 encoding, and
            line-ending styles in untouched regions. Returns a summary and bounded
            unified diff.
            """

            def _op(*, cancel_event: threading.Event) -> str:
                msg, change = edit_file_sync(
                    self._workspace,
                    path,
                    edits,
                    max_file_bytes=self._max_file_bytes,
                    max_output_bytes=self._max_output_bytes,
                    max_diff_bytes=self._max_diff_bytes,
                    need_change=self._on_change is not None,
                    cancel_event=cancel_event,
                )
                if change is not None:
                    self._notify_change(change)
                return msg

            return await self._run_io(_op)

        return edit_file

    def _make_list_directory(self) -> Callable[..., Any]:
        async def list_directory(
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description="Directory path to inspect (default '.', relative to workspace or absolute).",
                ),
            ] = ".",
            limit: Annotated[
                int,
                Field(
                    ge=1,
                    description="Maximum number of direct child entries to return (default 200).",
                ),
            ] = 200,
        ) -> str:
            """List direct child entries of a directory with types, file sizes, and symlink targets.

            Includes hidden entries and ignored directory names at the requested level
            without recursing. Results are bounded by limit, scan budget, and output
            byte budget; partial outputs state the truncation reason.
            """
            return await self._run_io(
                list_directory_sync,
                self._workspace,
                path,
                limit=limit,
                max_output_bytes=self._max_output_bytes,
                max_entries=self._max_entries,
                timeout_seconds=self._search_timeout_seconds,
            )

        return list_directory

    def _make_glob(self) -> Callable[..., Any]:
        async def glob(
            pattern: Annotated[
                str,
                Field(
                    min_length=1,
                    description=(
                        "Case-sensitive POSIX glob relative to path (supports *, ?, [...], "
                        "and ** path segments; e.g. '*.py' or '**/*.py')."
                    ),
                ),
            ],
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description="Root directory to search (default '.', relative to workspace or absolute).",
                ),
            ] = ".",
            limit: Annotated[
                int,
                Field(
                    ge=1,
                    description="Maximum number of matching paths to return (default 200).",
                ),
            ] = 200,
        ) -> str:
            """Find files, directories, and symlinks matching a POSIX glob pattern.

            '*' does not cross directory separators; use '**' to match zero or more
            directory levels. Respects .gitignore rules and configured ignored
            directories, and never recurses into discovered symlinks. Returned paths
            can be passed directly back to other file tools.
            """
            return await self._run_io(
                glob_sync,
                self._workspace,
                pattern,
                path,
                limit=limit,
                ignore_directories=self._ignore_directories,
                max_output_bytes=self._max_output_bytes,
                max_entries=self._max_entries,
                max_scan_bytes=self._max_scan_bytes,
                timeout_seconds=self._search_timeout_seconds,
            )

        return glob

    def _make_grep(self) -> Callable[..., Any]:
        async def grep(
            pattern: Annotated[
                str,
                Field(
                    min_length=1,
                    description=(
                        "Search pattern (regular expression by default; set regex=False "
                        "for literal substring search)."
                    ),
                ),
            ],
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description="File or directory path to search (default '.', relative to workspace or absolute).",
                ),
            ] = ".",
            include: Annotated[
                str | None,
                Field(
                    description=(
                        "Optional POSIX glob filter for files in directory search: "
                        "without '/' matches filenames at any depth (e.g. '*.py'); "
                        "with '/' matches relative paths (e.g. 'src/**/*.py')."
                    ),
                ),
            ] = None,
            regex: Annotated[
                bool,
                Field(
                    description="True (default) interprets pattern as a regular expression; False searches literally."
                ),
            ] = True,
            ignore_case: Annotated[
                bool,
                Field(
                    description="Set True for case-insensitive matching (default False)."
                ),
            ] = False,
            context: Annotated[
                int,
                Field(
                    ge=0,
                    le=20,
                    description="Number of surrounding context lines before and after each match (0-20).",
                ),
            ] = 0,
            limit: Annotated[
                int,
                Field(
                    ge=1,
                    description="Maximum number of matching lines to return (default 100).",
                ),
            ] = 100,
        ) -> str:
            """Search file contents line-by-line using regular expressions or literal text.

            Returns matching lines with paths and 1-based line numbers (plus merged
            context lines when context > 0). Respects .gitignore and ignored
            directories, skips binary/unreadable files with diagnostics, and enforces
            scan, output, and regex timeout budgets. Narrow path or include if output
            is truncated.
            """
            return await self._run_io(
                grep_sync,
                self._workspace,
                pattern,
                path,
                include=include,
                use_regex=regex,
                ignore_case=ignore_case,
                context=context,
                limit=limit,
                ignore_directories=self._ignore_directories,
                max_output_bytes=self._max_output_bytes,
                max_entries=self._max_entries,
                max_scan_bytes=self._max_scan_bytes,
                timeout_seconds=self._search_timeout_seconds,
                regex_timeout_seconds=self._regex_timeout_seconds,
            )

        return grep

    def _make_manage_files(self) -> Callable[..., Any]:
        async def manage_files(
            operation: Annotated[
                Literal["stat", "mkdir", "copy", "move", "delete"],
                Field(
                    description=(
                        "Management operation: 'stat', 'mkdir', 'copy', 'move', or 'delete'."
                    )
                ),
            ],
            path: Annotated[
                str,
                Field(
                    min_length=1,
                    description="Target or source path (relative to workspace or absolute).",
                ),
            ],
            destination: Annotated[
                str | None,
                Field(
                    description=(
                        "Full destination path (required for 'copy' and 'move'; "
                        "must be omitted for other operations)."
                    )
                ),
            ] = None,
            overwrite: Annotated[
                bool,
                Field(
                    description=(
                        "For 'copy'/'move': allow replacing an existing file at destination "
                        "(default False; existing destination directories are never overwritten)."
                    )
                ),
            ] = False,
            recursive: Annotated[
                bool,
                Field(
                    description=(
                        "For 'delete': must be True to delete a non-empty directory "
                        "(default False)."
                    )
                ),
            ] = False,
        ) -> str:
            """Inspect metadata or create, copy, move, and delete files or directories.

            Operates on the final symlink entry itself rather than deleting or moving
            its target. Protects the workspace root and its ancestors from move/delete.
            Provide the full destination path for copy/move; set recursive=True only
            when deleting non-empty directories.
            """

            def _op(*, cancel_event: threading.Event) -> str:
                msg, change = manage_files_sync(
                    self._workspace,
                    operation,
                    path,
                    destination=destination,
                    overwrite=overwrite,
                    recursive=recursive,
                    max_file_bytes=self._max_file_bytes,
                    max_output_bytes=self._max_output_bytes,
                    max_diff_bytes=self._max_diff_bytes,
                    need_change=self._on_change is not None,
                    cancel_event=cancel_event,
                )
                if change is not None:
                    self._notify_change(change)
                return msg

            return await self._run_io(_op)

        return manage_files


__all__ = [
    "DEFAULT_IGNORE_DIRECTORIES",
    "FileChange",
    "FileChangeHandler",
    "FileEdit",
    "FileTools",
]
