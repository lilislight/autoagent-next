"""Local management operations using pathlib and shutil."""

import errno
import os
import shutil
import stat
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Literal

from ._file_content import UI_DIFF, FileChange, add_diff
from ._file_io import bounded_text, check, kind, read_bytes, show_path

Operation = Literal["stat", "mkdir", "copy", "move", "delete"]


def _entry(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _directory_link(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0)
    )


def _check_tree(path: Path, cancel: Event, *, copying: bool) -> None:
    """Reject entries that shutil cannot safely preserve or remove on this OS."""

    def raise_walk_error(error: OSError) -> None:
        raise error

    for directory, dirs, files in os.walk(
        path, onerror=raise_walk_error, followlinks=False
    ):
        for name in (*dirs, *files):
            check(cancel)
            child = Path(directory) / name
            info = child.lstat()
            entry_kind = kind(info)
            if entry_kind == "junction" and not copying:
                if name in dirs:
                    dirs.remove(name)
                continue
            if entry_kind == "unsupported reparse point" or (
                copying
                and (
                    entry_kind in {"junction", "special"}
                    or (entry_kind == "symlink" and _directory_link(info))
                )
            ):
                raise ValueError(
                    f"Cannot safely transfer or delete {entry_kind}: {show_path(child)}"
                )


def _copy(
    source: Path,
    destination: Path,
    info: os.stat_result,
    entry_kind: str,
    cancel: Event,
) -> None:
    if entry_kind == "directory":
        _check_tree(source, cancel, copying=True)
    check(cancel)
    if entry_kind == "directory":
        shutil.copytree(source, destination, symlinks=True)
    elif entry_kind == "file":
        shutil.copy2(source, destination, follow_symlinks=False)
    else:
        destination.symlink_to(
            source.readlink(), target_is_directory=_directory_link(info)
        )


def _transfer(
    source: Path,
    target: Path,
    info: os.stat_result,
    entry_kind: str,
    *,
    move: bool,
    replacing: bool,
    cancel: Event,
) -> None:
    check(cancel)
    if move:
        try:
            if replacing:
                source.replace(target)
            else:
                source.rename(target)
        except OSError as exc:
            if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                raise
        else:
            return
    try:
        if replacing:
            # Stage the replacement so a failed copy leaves the existing file intact.
            with TemporaryDirectory(dir=target.parent) as staging:
                temp = Path(staging) / target.name
                _copy(source, temp, info, entry_kind, cancel)
                check(cancel)
                temp.replace(target)
        else:
            _copy(source, target, info, entry_kind, cancel)
    except OSError as exc:
        if not replacing and _entry(target) is not None:
            raise OSError(
                f"Transfer failed; destination exists and may be incomplete: {show_path(target)}. {exc}"
            ) from exc
        raise
    if move:
        try:
            check(cancel)
            if entry_kind == "directory":
                # The tree was checked before copying; rmtree does not traverse links.
                shutil.rmtree(source)
            else:
                source.unlink()
        except OSError as exc:
            raise OSError(
                f"Destination was copied to {show_path(target)}; removing the source failed and may be partial. {exc}"
            ) from exc


def manage(
    operation: Operation,
    path: Path,
    destination: Path | None,
    overwrite: bool,
    recursive: bool,
    workspace: Path,
    budget: int,
    notify: bool,
    cancel: Event,
) -> tuple[str, FileChange | None]:
    check(cancel)
    label = show_path(path)
    if operation == "mkdir":
        existing = _entry(path)
        if existing is not None:
            if kind(existing) == "directory":
                return bounded_text(f"Directory already exists: {label}", budget), None
            raise FileExistsError(f"A non-directory entry already exists: {label}")
        status = bounded_text(f"Created directory: {label}", budget)
        check(cancel)
        path.mkdir(parents=True)
        return status, FileChange(operation="create", path=str(path), is_directory=True)

    info = path.lstat()
    entry_kind = kind(info)
    is_dir = entry_kind == "directory"
    if operation == "stat":
        modified = datetime.fromtimestamp(info.st_mtime, UTC).isoformat()
        status = f"{label}\nType: {entry_kind}\nSize: {info.st_size} bytes\nModified: {modified}"
        if entry_kind in {"symlink", "junction"}:
            status += f"\nLink target: {show_path(path.readlink())}"
        return bounded_text(status, budget), None

    if operation in {"move", "delete"} and workspace.is_relative_to(path):
        raise ValueError("Cannot move or delete the workspace or any of its ancestors.")
    if entry_kind == "unsupported reparse point":
        raise ValueError(f"Unsupported reparse point: {label}")
    if operation in {"move", "copy"}:
        if destination is None:
            raise ValueError(f"{operation} requires a complete destination path.")
        if entry_kind in {"junction", "special"}:
            raise ValueError(f"Cannot safely transfer {entry_kind}: {label}")
        target = _entry(destination)
        if path == destination or (
            target is not None and os.path.samestat(info, target)
        ):
            raise ValueError("Source and destination refer to the same entry.")
        if is_dir and destination.is_relative_to(path):
            raise ValueError("Cannot transfer a directory into itself.")
        if target is not None and (not overwrite or kind(target) != "file" or is_dir):
            raise FileExistsError(
                "Destination exists; overwrite=true may only replace an ordinary file."
            )
        status = bounded_text(
            f"{'Moved' if operation == 'move' else 'Copied'} {label} -> {show_path(destination)}",
            budget,
        )
        _transfer(
            path,
            destination,
            info,
            entry_kind,
            move=operation == "move",
            replacing=target is not None,
            cancel=cancel,
        )
        return status, FileChange(
            operation=operation,
            path=str(path),
            destination=str(destination),
            is_directory=is_dir,
        )

    status = bounded_text(f"Deleted {label}", budget)
    before = None
    if notify and entry_kind == "file" and info.st_size <= 128 * 1024:
        try:
            before = read_bytes(path, 128 * 1024)
        except (OSError, ValueError):
            pass
    check(cancel)
    if is_dir and recursive:
        _check_tree(path, cancel, copying=False)
        check(cancel)
        try:
            shutil.rmtree(path)
        except OSError as exc:
            raise OSError(
                f"Recursive delete failed and may have partially removed {label}. {exc}"
            ) from exc
    elif is_dir or entry_kind == "junction":
        try:
            path.rmdir()
        except OSError as exc:
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                raise ValueError(
                    "Directory is not empty; inspect it and set recursive=true to remove its contents."
                ) from exc
            raise
    else:
        path.unlink()
    change = FileChange(operation="delete", path=str(path), is_directory=is_dir)
    if notify and entry_kind == "file":
        add_diff(change, before, b"", UI_DIFF)
    return status, change
