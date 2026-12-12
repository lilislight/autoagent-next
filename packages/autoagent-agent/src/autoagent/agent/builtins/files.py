"""Seven local file tools bound to an explicit workspace directory."""

import logging
from collections.abc import Iterable, Iterator
from pathlib import Path
from threading import Event
from typing import Annotated

from pydantic import Field

from autoagent.agent.models import ImageContent, TextContent
from autoagent.agent.tools import FunctionTool

from ._file_content import (
    UI_DIFF,
    FileChange,
    FileChangeHandler,
    FileEdit,
    add_diff,
    atomic_write,
    edit_bytes,
    read_content,
)
from ._file_io import (
    DEFAULT_IGNORE_DIRECTORIES,
    MAX_FILE,
    bounded_text,
    check,
    kind,
    read_bytes,
    resolve_path,
    resource_lock,
    run_io,
    show_path,
)
from ._file_manage import Operation, manage
from ._file_search import discover, grep

__all__ = [
    "DEFAULT_IGNORE_DIRECTORIES",
    "FileChange",
    "FileChangeHandler",
    "FileEdit",
    "FileTools",
]

_LOG = logging.getLogger(__name__)
_Path = Annotated[
    str,
    Field(
        min_length=1,
        description="Native absolute path or a path relative to the workspace. Paths returned by tools can be reused.",
    ),
]
_Limit = Annotated[
    int,
    Field(
        gt=0,
        description="Maximum number of returned lines or entries. Narrow the request if the output is incomplete.",
    ),
]
_Offset = Annotated[
    int,
    Field(
        gt=0,
        description="1-based starting line. Use the next offset from a partial read.",
    ),
]
_Glob = Annotated[
    str,
    Field(
        min_length=1,
        description="Case-sensitive POSIX glob relative to the search root. Use ** for zero or more path segments.",
    ),
]


class FileTools:
    """Bind local filesystem capabilities to a directory as the path base."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        max_output_bytes: int = 50 * 1024,
        ignore_directories: Iterable[str] = DEFAULT_IGNORE_DIRECTORIES,
        on_change: FileChangeHandler | None = None,
    ) -> None:
        if not str(workspace) or "\x00" in str(workspace):
            raise ValueError("Give an existing workspace directory.")
        base = Path(workspace).expanduser()
        if base.anchor and not base.is_absolute():
            raise ValueError("Give a complete workspace directory path.")
        self._workspace = base.resolve(strict=True)
        if not self._workspace.is_dir():
            raise NotADirectoryError(f"Workspace is not a directory: {self._workspace}")
        if max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive.")
        self._output_bytes = max_output_bytes
        self._ignored = frozenset(ignore_directories)
        self._on_change = on_change
        self.read_file = FunctionTool(self._read, name="read_file")
        self.write_file = FunctionTool(self._write, name="write_file")
        self.edit_file = FunctionTool(self._edit, name="edit_file")
        self.list_directory = FunctionTool(self._list, name="list_directory")
        self.glob = FunctionTool(self._glob, name="glob")
        self.grep = FunctionTool(self._grep, name="grep")
        self.manage_files = FunctionTool(self._manage, name="manage_files")

    @property
    def workspace(self) -> Path:
        """The canonical directory used to resolve relative paths."""
        return self._workspace

    def __iter__(self) -> Iterator[FunctionTool]:
        return iter(
            (
                self.read_file,
                self.write_file,
                self.edit_file,
                self.list_directory,
                self.glob,
                self.grep,
                self.manage_files,
            )
        )

    def _path(
        self, requested: str, *, follow: bool = True, missing: bool = False
    ) -> Path:
        # V2's explicit workspace-relative resolution, with final-link identity for manage.
        if not requested or "\x00" in requested:
            raise ValueError("Give a nonempty file path without NUL characters.")
        raw = Path(requested).expanduser()
        if raw.anchor and not raw.is_absolute():
            raise ValueError(
                "Ambiguous drive-relative or rooted path; provide a complete absolute path."
            )
        path = raw if raw.is_absolute() else self.workspace / raw
        if follow or path == path.parent or path.name == "..":
            return resolve_path(path, missing=missing)
        return resolve_path(path.parent, missing=missing) / path.name

    def _notify(self, change: FileChange) -> None:
        if self._on_change is not None:
            try:
                self._on_change(change)
            except Exception:  # noqa: BLE001 - the operation has already committed.
                _LOG.exception("File change handler failed for %s", change.path)

    async def _read(
        self, path: _Path, offset: _Offset = 1, limit: _Limit = 2000
    ) -> str | list[TextContent | ImageContent]:
        """Read numbered lines or an image. Continue partial text at the indicated offset."""
        return await run_io(
            lambda cancel: read_content(
                self._path(path), offset, limit, self._output_bytes, cancel
            )
        )

    async def _write(
        self,
        path: _Path,
        content: Annotated[
            str,
            Field(
                description="Complete UTF-8 file contents, including any desired trailing newline."
            ),
        ],
    ) -> str:
        """Create or completely overwrite a file. Missing parent directories are created."""
        return await run_io(lambda cancel: self._write_sync(path, content, cancel))

    def _write_sync(self, path: str, content: str, cancel: Event) -> str:
        if len(content) > MAX_FILE:
            raise ValueError("Write content exceeds the 8 MiB byte limit.")
        after = content.encode("utf-8")
        if len(after) > MAX_FILE:
            raise ValueError("Write content exceeds the 8 MiB byte limit.")
        target = self._path(path, missing=True)
        with resource_lock(target, cancel):
            try:
                info = target.lstat()
            except FileNotFoundError:
                info = None
            if info is not None and kind(info) != "file":
                raise ValueError("Only ordinary files can be overwritten.")
            before = b"" if info is None else None
            if info is not None and (
                info.st_size == len(after)
                or (self._on_change is not None and info.st_size <= 128 * 1024)
            ):
                try:
                    before = read_bytes(target)
                except (OSError, ValueError):
                    # OS permission to replace a file need not include permission to read it.
                    pass
                if before == after:
                    return bounded_text(
                        f"Unchanged: {show_path(target)}", self._output_bytes
                    )
            status = bounded_text(
                f"{'Created' if info is None else 'Overwrote'} {show_path(target)} ({len(after)} bytes).",
                self._output_bytes,
            )
            atomic_write(target, after, info, cancel)
        if self._on_change is not None:
            change = FileChange(
                operation="create" if info is None else "modify", path=str(target)
            )
            add_diff(change, before, after, UI_DIFF)
            self._notify(change)
        return status

    async def _edit(
        self,
        path: _Path,
        edits: Annotated[
            list[FileEdit],
            Field(
                min_length=1,
                description="Disjoint exact replacements against the same original text. An ambiguous match or invalid edit leaves the file unchanged.",
            ),
        ],
    ) -> str:
        """Apply exact replacements together. Reread the file if it changed externally."""
        return await run_io(lambda cancel: self._edit_sync(path, edits, cancel))

    def _edit_sync(self, path: str, edits: list[FileEdit], cancel: Event) -> str:
        target = self._path(path)
        with resource_lock(target, cancel):
            info = target.stat()
            before = read_bytes(target)
            after = edit_bytes(before, edits, cancel)
            if before == after:
                return bounded_text(
                    f"Unchanged: {show_path(target)}", self._output_bytes
                )
            status = bounded_text(
                f"Edited {show_path(target)} ({len(edits)} edits).", self._output_bytes
            )
            atomic_write(target, after, info, cancel, original=before)
        change = FileChange(operation="modify", path=str(target))
        available = self._output_bytes - len(status.encode()) - 1
        add_diff(
            change,
            before,
            after,
            max(available, UI_DIFF if self._on_change is not None else 0),
        )
        diff = change.diff
        if diff and len(diff.encode()) <= available:
            status += "\n" + diff
        elif diff is not None or change.diff_truncated:
            if len(b"\nDiff omitted.") <= available:
                status += "\nDiff omitted."
            else:
                status = "Edited; no diff."
        if self._on_change is not None:
            if diff and len(diff.encode()) > UI_DIFF:
                change.diff = None
                change.diff_truncated = True
            self._notify(change)
        return status

    async def _list(self, path: _Path = ".", limit: _Limit = 200) -> str:
        """List direct entries, including hidden items, and identify files and links."""
        return await run_io(
            lambda cancel: discover(
                self._path(path),
                self.workspace,
                None,
                None,
                limit,
                self._output_bytes,
                cancel,
            )
        )

    async def _glob(
        self, pattern: _Glob, path: _Path = ".", limit: _Limit = 200
    ) -> str:
        """Find paths recursively without descending through discovered directory links."""
        return await run_io(
            lambda cancel: discover(
                self._path(path),
                self.workspace,
                self._ignored,
                pattern,
                limit,
                self._output_bytes,
                cancel,
            )
        )

    async def _grep(
        self,
        pattern: Annotated[
            str,
            Field(
                description="Regex by default. Set regex=false for a literal search."
            ),
        ],
        path: _Path = ".",
        include: Annotated[
            str | list[str] | None,
            Field(
                description="Optional POSIX globs. A pattern without / matches the filename; other patterns match paths relative to the search root."
            ),
        ] = None,
        regex: bool = True,
        ignore_case: bool = False,
        context: Annotated[
            int,
            Field(
                ge=0,
                description="Lines of context before and after each match. Overlapping context is shown once.",
            ),
        ] = 0,
        limit: _Limit = 100,
    ) -> str:
        """Search complete text lines. Narrow the path or simplify the pattern if the scan is incomplete."""
        return await run_io(
            lambda cancel: grep(
                self._path(path),
                self.workspace,
                self._ignored,
                pattern,
                include,
                regex,
                ignore_case,
                context,
                limit,
                self._output_bytes,
                cancel,
            )
        )

    async def _manage(
        self,
        operation: Operation,
        path: _Path,
        destination: Annotated[
            str | None,
            Field(
                description="Complete destination path for copy or move. A directory destination is never merged."
            ),
        ] = None,
        overwrite: Annotated[
            bool,
            Field(
                description="Allow copy or move to replace an existing ordinary file."
            ),
        ] = False,
        recursive: Annotated[
            bool, Field(description="Allow delete of a nonempty directory.")
        ] = False,
    ) -> str:
        """Stat, mkdir, copy, move or delete. A final symbolic link is managed as a link."""

        def execute(cancel: Event) -> str:
            check(cancel)
            target = self._path(path, follow=False, missing=operation == "mkdir")
            dest = (
                self._path(destination, follow=False)
                if destination is not None and operation in {"copy", "move"}
                else None
            )
            result, change = manage(
                operation,
                target,
                dest,
                overwrite,
                recursive,
                self.workspace,
                self._output_bytes,
                self._on_change is not None,
                cancel,
            )
            if change is not None:
                self._notify(change)
            return result

        return await run_io(execute)
