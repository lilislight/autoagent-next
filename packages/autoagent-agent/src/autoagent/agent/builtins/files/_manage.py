"""File management operations merged into a single manage_files tool."""

import errno
import os
import shutil
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from autoagent.agent.builtins.files._common import (
    acquire_path_locks,
    build_text_diff,
    check_cancelled,
    decode_strict_text,
    format_display_path,
    is_link_path,
    read_bounded_bytes,
    resolve_entry_path,
)
from autoagent.agent.builtins.files.models import FileChange

_COPY_CHUNK_BYTES = 64 * 1024


def _protect_workspace_target(workspace: Path, entry: Path, operation: str) -> None:
    """Reject moving or deleting the workspace directory itself or any of its ancestors."""
    if is_link_path(entry):
        return
    if entry == workspace or workspace.is_relative_to(entry):
        raise ValueError(
            f"Cannot {operation} the workspace root or its ancestor directory: {entry}"
        )


def _describe_mode(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISBLK(mode) or stat.S_ISCHR(mode):
        return "device"
    return "other"


def _stream_copy_regular_file(
    src: Path,
    dst: Path,
    *,
    cancel_event: threading.Event | None,
) -> None:
    """Copy a regular file in bounded chunks via a sibling temp file and atomic replace."""
    src_st = os.lstat(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dst.parent / f".autoagent-copy-{uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as out_stream:
            if hasattr(os, "fchmod"):
                os.fchmod(out_stream.fileno(), stat.S_IMODE(src_st.st_mode))
            with open(src, "rb") as in_stream:
                while True:
                    check_cancelled(cancel_event)
                    chunk = in_stream.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    out_stream.write(chunk)
            out_stream.flush()
            os.fsync(out_stream.fileno())
        check_cancelled(cancel_event)
        os.replace(temp_path, dst)
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def _copy_symlink_entry(
    src: Path, dst: Path, *, overwrite: bool, cancel_event: threading.Event | None
) -> None:
    link_target = os.readlink(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    check_cancelled(cancel_event)
    if overwrite and (dst.exists() or is_link_path(dst)):
        temp_link = dst.parent / f".autoagent-link-{uuid4().hex}"
        try:
            os.symlink(link_target, temp_link)
            check_cancelled(cancel_event)
            os.replace(temp_link, dst)
        except BaseException:
            try:
                os.unlink(temp_link)
            except FileNotFoundError:
                pass
            raise
    else:
        os.symlink(link_target, dst)


def _copy_directory_tree(
    src_root: Path,
    dst_root: Path,
    *,
    cancel_event: threading.Event | None,
) -> int:
    """Copy a directory tree lazily, preserving symlinks and rejecting special files."""
    copied_entries = 0
    created_root = False
    try:
        src_st = os.lstat(src_root)
        dst_root.parent.mkdir(parents=True, exist_ok=True)
        os.mkdir(dst_root, stat.S_IMODE(src_st.st_mode))
        created_root = True

        stack: list[tuple[Path, Path]] = [(src_root, dst_root)]
        while stack:
            cur_src, cur_dst = stack.pop()
            with os.scandir(cur_src) as scan:
                for entry in scan:
                    check_cancelled(cancel_event)
                    child_src = Path(entry.path)
                    child_dst = cur_dst / entry.name
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        os.symlink(os.readlink(child_src), child_dst)
                        copied_entries += 1
                    elif stat.S_ISDIR(st.st_mode):
                        os.mkdir(child_dst, stat.S_IMODE(st.st_mode))
                        stack.append((child_src, child_dst))
                        copied_entries += 1
                    elif stat.S_ISREG(st.st_mode):
                        _stream_copy_regular_file(
                            child_src, child_dst, cancel_event=cancel_event
                        )
                        copied_entries += 1
                    else:
                        kind = _describe_mode(st.st_mode)
                        raise ValueError(
                            f"Cannot copy unsupported {kind} entry {child_src}"
                        )
        return copied_entries
    except BaseException as exc:
        if created_root and copied_entries > 0 and isinstance(exc, Exception):
            raise RuntimeError(
                f"Directory copy failed after copying {copied_entries} entry(ies) into {dst_root}; "
                f"partial destination files may remain ({exc})."
            ) from exc
        raise


def _delete_directory_tree(root: Path, *, cancel_event: threading.Event | None) -> int:
    """Recursively delete a directory without following symlinks, reporting partial failures."""
    removed = 0
    try:
        # Post-order traversal without following symlinks.
        stack: list[tuple[Path, bool]] = [(root, False)]
        while stack:
            check_cancelled(cancel_event)
            current, visited = stack.pop()
            if visited:
                os.rmdir(current)
                removed += 1
                continue
            stack.append((current, True))
            with os.scandir(current) as scan:
                for entry in scan:
                    check_cancelled(cancel_event)
                    child = Path(entry.path)
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        os.unlink(child)
                        removed += 1
                    else:
                        stack.append((child, False))
        return removed
    except BaseException as exc:
        if removed > 0 and isinstance(exc, Exception):
            raise RuntimeError(
                f"Recursive delete failed after removing {removed} entry(ies) under {root}; "
                f"partial deletion occurred ({exc})."
            ) from exc
        raise


def manage_files_sync(
    workspace: Path,
    operation: Literal["stat", "mkdir", "copy", "move", "delete"],
    path: str,
    *,
    destination: str | None = None,
    overwrite: bool = False,
    recursive: bool = False,
    max_file_bytes: int,
    max_diff_bytes: int,
    need_change: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[str, FileChange | None]:
    """Execute one file management operation (stat/mkdir/copy/move/delete)."""
    check_cancelled(cancel_event)

    # Reject meaningless non-default parameter combinations explicitly.
    if operation in {"stat", "mkdir"}:
        if destination is not None or overwrite or recursive:
            raise ValueError(
                f"Operation {operation!r} only accepts 'path'; do not pass destination, overwrite, or recursive."
            )
    elif operation in {"copy", "move"}:
        if not destination:
            raise ValueError(
                f"Operation {operation!r} requires a non-empty 'destination'."
            )
        if recursive:
            raise ValueError(
                f"Operation {operation!r} does not accept recursive=True; directories are handled automatically."
            )
    elif operation == "delete" and (destination is not None or overwrite):
        raise ValueError(
            "Operation 'delete' only accepts 'path' and optional 'recursive'."
        )

    src_entry = resolve_entry_path(workspace, path)
    src_display = format_display_path(workspace, src_entry)

    if operation == "stat":
        try:
            st = os.lstat(src_entry)
        except FileNotFoundError:
            raise FileNotFoundError(f"Path not found: {src_display}") from None
        kind = _describe_mode(st.st_mode)
        mtime = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat()
        mode_str = oct(stat.S_IMODE(st.st_mode))
        lines = [
            f"Path: {src_display}",
            f"Type: {kind}",
            f"Size: {st.st_size} bytes",
            f"Modified: {mtime}",
            f"Mode: {mode_str}",
        ]
        if kind == "symlink":
            try:
                raw_target = os.readlink(src_entry)
                lines.append(f"Link target: {raw_target}")
            except OSError:
                pass
            try:
                resolved = src_entry.resolve(strict=True)
                target_st = os.stat(resolved)
                lines.append(
                    f"Resolved target: {format_display_path(workspace, resolved)} ({_describe_mode(target_st.st_mode)})"
                )
            except OSError:
                lines.append("Resolved target: dangling")
        return "\n".join(lines), None

    if operation == "mkdir":
        with acquire_path_locks([src_entry], cancel_event=cancel_event):
            check_cancelled(cancel_event)
            if src_entry.exists() or is_link_path(src_entry):
                if not is_link_path(src_entry) and src_entry.is_dir():
                    return (
                        f"Directory already exists: {src_display} (no changes).",
                        None,
                    )
                raise FileExistsError(
                    f"Path already exists and is not a directory: {src_display}"
                )
            src_entry.mkdir(parents=True, exist_ok=True)
        return (
            f"Created directory: {src_display}",
            FileChange(operation="create", path=str(src_entry), is_directory=True)
            if need_change
            else None,
        )

    if operation in {"copy", "move"}:
        assert destination is not None
        dst_entry = resolve_entry_path(workspace, destination)
        dst_display = format_display_path(workspace, dst_entry)

        if operation == "move":
            _protect_workspace_target(workspace, src_entry, "move")

        with acquire_path_locks([src_entry, dst_entry], cancel_event=cancel_event):
            check_cancelled(cancel_event)
            try:
                src_st = os.lstat(src_entry)
            except FileNotFoundError:
                raise FileNotFoundError(
                    f"Source path not found: {src_display}"
                ) from None

            if src_entry == dst_entry:
                raise ValueError(
                    f"Source and destination refer to the same path: {src_display}"
                )
            if (
                not is_link_path(src_entry)
                and not is_link_path(dst_entry)
                and dst_entry.exists()
                and os.path.samefile(src_entry, dst_entry)
            ):
                raise ValueError(
                    f"Source and destination refer to the same file: {src_display}"
                )

            src_is_dir = stat.S_ISDIR(src_st.st_mode)
            src_is_link = stat.S_ISLNK(src_st.st_mode)
            src_is_reg = stat.S_ISREG(src_st.st_mode)

            if src_is_dir and dst_entry.is_relative_to(src_entry):
                raise ValueError(
                    f"Cannot {operation} directory {src_display} into itself ({dst_display})."
                )

            dst_exists = dst_entry.exists() or is_link_path(dst_entry)
            if dst_exists:
                dst_st = os.lstat(dst_entry)
                if stat.S_ISDIR(dst_st.st_mode):
                    raise FileExistsError(
                        f"Destination {dst_display} is an existing directory; "
                        f"provide the full target path (directory merge/overwrite is not supported)."
                    )
                if src_is_dir:
                    raise FileExistsError(
                        f"Destination {dst_display} already exists; cannot replace it with directory {src_display}."
                    )
                if not overwrite:
                    raise FileExistsError(
                        f"Destination already exists: {dst_display}. Pass overwrite=True to replace a file."
                    )

            if operation == "copy":
                if src_is_dir:
                    _copy_directory_tree(
                        src_entry, dst_entry, cancel_event=cancel_event
                    )
                    summary = f"Copied directory {src_display} -> {dst_display}"
                elif src_is_link:
                    _copy_symlink_entry(
                        src_entry,
                        dst_entry,
                        overwrite=overwrite,
                        cancel_event=cancel_event,
                    )
                    summary = f"Copied symlink {src_display} -> {dst_display}"
                elif src_is_reg:
                    _stream_copy_regular_file(
                        src_entry, dst_entry, cancel_event=cancel_event
                    )
                    summary = f"Copied {src_display} -> {dst_display}"
                else:
                    raise ValueError(
                        f"Cannot copy unsupported {_describe_mode(src_st.st_mode)}: {src_display}"
                    )
            else:
                dst_entry.parent.mkdir(parents=True, exist_ok=True)
                check_cancelled(cancel_event)
                try:
                    os.replace(src_entry, dst_entry)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    # Cross-filesystem fallback.
                    if src_is_dir:
                        _copy_directory_tree(
                            src_entry, dst_entry, cancel_event=cancel_event
                        )
                        shutil.rmtree(src_entry)
                    elif src_is_link:
                        _copy_symlink_entry(
                            src_entry,
                            dst_entry,
                            overwrite=overwrite,
                            cancel_event=cancel_event,
                        )
                        os.unlink(src_entry)
                    elif src_is_reg:
                        _stream_copy_regular_file(
                            src_entry, dst_entry, cancel_event=cancel_event
                        )
                        os.unlink(src_entry)
                    else:
                        raise ValueError(
                            f"Cannot move unsupported {_describe_mode(src_st.st_mode)} across filesystems: {src_display}"
                        ) from None
                kind_label = (
                    "directory " if src_is_dir else "symlink " if src_is_link else ""
                )
                summary = f"Moved {kind_label}{src_display} -> {dst_display}"

        change = (
            FileChange(
                operation=operation,
                path=str(src_entry),
                destination=str(dst_entry),
                is_directory=src_is_dir,
            )
            if need_change
            else None
        )
        return summary, change

    # operation == "delete"
    _protect_workspace_target(workspace, src_entry, "delete")
    with acquire_path_locks([src_entry], cancel_event=cancel_event):
        check_cancelled(cancel_event)
        try:
            src_st = os.lstat(src_entry)
        except FileNotFoundError:
            raise FileNotFoundError(f"Path not found: {src_display}") from None

        if stat.S_ISDIR(src_st.st_mode):
            with os.scandir(src_entry) as scan:
                is_non_empty = next(scan, None) is not None
            if is_non_empty and not recursive:
                raise OSError(
                    errno.ENOTEMPTY,
                    f"Directory {src_display} is not empty. Set recursive=True to delete it and its contents.",
                )
            check_cancelled(cancel_event)
            if is_non_empty:
                _delete_directory_tree(src_entry, cancel_event=cancel_event)
            else:
                os.rmdir(src_entry)
            change = (
                FileChange(operation="delete", path=str(src_entry), is_directory=True)
                if need_change
                else None
            )
            return f"Deleted directory: {src_display}", change

        # Regular file, symlink, or other non-directory entry (never follows final symlink).
        diff_res = None
        if (
            need_change
            and stat.S_ISREG(src_st.st_mode)
            and src_st.st_size <= max_file_bytes
        ):
            try:
                old_bytes, _ = read_bounded_bytes(
                    src_entry, src_display, max_file_bytes, cancel_event=cancel_event
                )
                old_text, _, _ = decode_strict_text(old_bytes, src_display)
                diff_res = build_text_diff(
                    old_text, "", str(src_entry), max_bytes=max_diff_bytes
                )
            except (OSError, ValueError):
                diff_res = None

        check_cancelled(cancel_event)
        os.unlink(src_entry)
        change = (
            FileChange(
                operation="delete",
                path=str(src_entry),
                is_directory=False,
                diff=diff_res.diff if diff_res is not None else None,
                diff_truncated=diff_res.truncated if diff_res is not None else False,
                additions=diff_res.additions if diff_res is not None else None,
                deletions=diff_res.deletions if diff_res is not None else None,
            )
            if need_change
            else None
        )
        label = "symlink" if stat.S_ISLNK(src_st.st_mode) else "file"
        return f"Deleted {label}: {src_display}", change
