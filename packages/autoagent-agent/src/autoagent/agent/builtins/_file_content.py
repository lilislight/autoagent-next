"""Text and image handling, exact edits, atomic replacement and optional diffs."""

import base64
import difflib
import heapq
import io
import logging
import mimetypes
import os
import re
import stat
from array import array
from bisect import bisect_left
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import Annotated, Literal

from pydantic import Field

from autoagent.agent.models import ImageContent, TextContent
from autoagent.agent.models._base import Model

from ._file_io import (
    DISPLAY,
    MAX_FILE,
    Scan,
    ScanLimit,
    bounded_text,
    check,
    clip,
    decode,
    read_bytes,
    read_limited,
    read_line,
    scan_file,
    show_path,
    text_stream,
)

UI_DIFF = 50 * 1024
_LOG = logging.getLogger(__name__)
_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_NEWLINE = re.compile(r"\r\n?|\n")
_CRLF = re.compile(r"\r\n")
_LF = re.compile("\n")


class FileEdit(Model):
    """An exact replacement against the original file."""

    old_text: Annotated[
        str,
        Field(
            min_length=1,
            description="Exact original text including whitespace, without read_file line labels. Add context if ambiguous.",
        ),
    ]
    new_text: str = Field(
        description="Replacement text, or an empty string to remove the match."
    )
    replace_all: bool = Field(
        default=False,
        description="Replace every left-to-right non-overlapping occurrence.",
    )


class FileChange(Model):
    """A filesystem operation that actually took effect."""

    operation: Literal["create", "modify", "delete", "move", "copy"]
    path: str
    destination: str | None = None
    is_directory: bool = False
    diff: str | None = None
    diff_truncated: bool = False
    additions: int | None = None
    deletions: int | None = None


FileChangeHandler = Callable[[FileChange], None]


def _image_type(prefix: bytes) -> str | None:
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return "image/webp"
    return None


def read_content(
    path: Path, offset: int, limit: int, output_bytes: int, cancel: Event
) -> str | list[TextContent | ImageContent]:
    header = bounded_text(f"{show_path(path)}\n", output_bytes)
    scan = Scan(cancel)
    with scan_file(path, scan) as buffered:
        prefix = buffered.peek(12)
        if mime := _image_type(prefix):
            data = read_limited(buffered, path, MAX_FILE)
            return [
                TextContent(
                    text=bounded_text(
                        f"{header}{mime}, {len(data)} bytes", output_bytes
                    )
                ),
                ImageContent(
                    data=base64.b64encode(data).decode("ascii"), mime_type=mime
                ),
            ]
        mime = mimetypes.guess_type(path.name)[0] or ""
        if mime in _IMAGE_TYPES:
            raise ValueError("File does not have a supported image signature.")
        if mime.startswith(("audio/", "video/", "image/")) or prefix.startswith(
            (b"%PDF-", b"PK\x03\x04")
        ):
            raise ValueError(
                "Unsupported media or document; use manage_files stat for metadata."
            )

        rows: list[str] = []
        used = len(header.encode())
        note = "EOF"
        try:
            with text_stream(buffered) as stream:
                for _ in range(offset - 1):
                    if read_line(stream, DISPLAY) is None:
                        return bounded_text(
                            f"{header}EOF before line {offset}.", output_bytes
                        )
                for number in range(offset, offset + limit):
                    line = read_line(stream, DISPLAY)
                    if line is None:
                        break
                    text, clipped = line
                    row = f"{number}: {text}{' [line truncated]' if clipped else ''}\n"
                    size = len(row.encode())
                    if used + size > output_bytes:
                        note = "Output byte limit"
                        if not rows:
                            label, marker = f"{number}: ", " [line truncated]\n"
                            footer = f"{note}. Next offset: {number + 1}."
                            room = (
                                output_bytes
                                - used
                                - len((label + marker + footer).encode())
                            )
                            if room > 0 and (fragment := clip(text, room)):
                                row = label + fragment + marker
                                rows.append(row)
                                used += len(row.encode())
                        break
                    rows.append(row)
                    used += size
                else:
                    if stream.read(1):
                        note = "Line limit"
        except UnicodeDecodeError as exc:
            raise ValueError("File is not UTF-8 or BOM-marked UTF-16 text.") from exc
        except ScanLimit as exc:
            note = f"Incomplete: {exc}"
            if not rows:
                return bounded_text(
                    f"{header}{note}; could not finish reading from line {offset}.",
                    output_bytes,
                )

    while True:
        footer = (
            "EOF" if note == "EOF" else f"{note}. Next offset: {offset + len(rows)}."
        )
        if used + len(footer.encode()) <= output_bytes and (rows or note == "EOF"):
            return header + "".join(rows) + footer
        if not rows:
            raise ValueError(
                "Output byte budget cannot fit a numbered line and status; increase max_output_bytes."
            )
        used -= len(rows.pop().encode())
        note = "Output byte limit" if note == "EOF" else note


def atomic_write(
    path: Path,
    data: bytes,
    info: os.stat_result | None,
    cancel: Event,
    *,
    original: bytes | None = None,
) -> None:
    # V2 writes and syncs a same-directory temporary, then replaces the target.
    check(cancel)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=".autoagent-", delete=False
        ) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if info is not None:
            temp.chmod(stat.S_IMODE(info.st_mode))
        check(cancel)
        if original is not None and read_bytes(path) != original:
            raise ValueError(
                "File changed before commit; reread it and retry the edit."
            )
        check(cancel)
        os.replace(temp, path)
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except PermissionError:
                if os.name != "nt":
                    raise
                # Windows can refuse deletion of a temp marked read-only by chmod.
                temp.chmod(stat.S_IWRITE)
                temp.unlink(missing_ok=True)


def _matches(
    text: str, needle: str, index: int, replace_all: bool
) -> Iterator[tuple[int, int, int]]:
    start = text.find(needle)
    while start >= 0:
        end = start + len(needle)
        yield start, end, index
        if not replace_all:
            return
        start = text.find(needle, end)


def _lf_only(value: str) -> bool:
    return "\n" in value and "\r" not in value


def _write_edit(output: io.BytesIO, part: bytes) -> None:
    if output.tell() + len(part) > MAX_FILE:
        raise ValueError("Edit result exceeds the 8 MiB byte limit.")
    output.write(part)


def _write_mixed_replacement(
    output: io.BytesIO,
    replacement: str,
    endings: Iterator[re.Match[str]],
    style: str,
    codec: str,
    cancel: Event,
) -> None:
    # Preserve each matched ending in order, repeating the last for inserted lines.
    start = 0
    for index, line in enumerate(_LF.finditer(replacement)):
        if index % 4096 == 0:
            check(cancel)
        ending = next(endings, None)
        if ending is not None:
            style = ending[0]
        _write_edit(output, (replacement[start : line.start()] + style).encode(codec))
        start = line.end()
    _write_edit(output, replacement[start:].encode(codec))


def edit_bytes(original: bytes, edits: Sequence[FileEdit], cancel: Event) -> bytes:
    text, codec, bom = decode(original)
    style = "\n"
    mixed = False
    logical = text
    offsets: Sequence[int] = ()
    if "\r" in text and any(
        _lf_only(edit.old_text) or _lf_only(edit.new_text) for edit in edits
    ):
        first_ending = _NEWLINE.search(text)
        assert first_ending is not None
        style = first_ending[0]
        crlf_count = text.count("\r\n")
        mixed = style == "\n" or (
            "\n" in text
            and (text.count("\n") != crlf_count or text.count("\r") != crlf_count)
        )
        if mixed and any(_lf_only(edit.old_text) for edit in edits):
            logical = text.replace("\r\n", "\n").replace("\r", "\n")
            crlf_offsets = array("I")
            for index, newline in enumerate(_CRLF.finditer(text)):
                if index % 4096 == 0:
                    check(cancel)
                # A logical boundary skips the CRs whose LF precedes it.
                crlf_offsets.append(newline.start() - index)
            offsets = crlf_offsets

    size = len(original)
    argument_size = 0
    replacements: list[bytes | str] = []
    intervals: list[Iterator[tuple[int, int, int]]] = []
    # V2's original-text find/overlap semantics, with a native count before allocation.
    for index, edit in enumerate(edits, 1):
        check(cancel)
        needle, replacement = edit.old_text, edit.new_text
        if argument_size + len(needle) + len(replacement) > MAX_FILE:
            raise ValueError("Edit input exceeds the 8 MiB byte limit.")
        argument_size += len(needle.encode()) + len(replacement.encode())
        if argument_size > MAX_FILE:
            raise ValueError("Edit input exceeds the 8 MiB byte limit.")
        normalized = mixed and _lf_only(needle)
        source = logical if normalized else text
        if not mixed and style != "\n":
            if _lf_only(needle):
                needle = needle.replace("\n", style)
            if _lf_only(replacement):
                if style == "\r\n" and (
                    len(replacement.encode(codec))
                    + replacement.count("\n") * len("\r".encode(codec))
                    > MAX_FILE
                ):
                    raise ValueError("Edit result exceeds the 8 MiB byte limit.")
                replacement = replacement.replace("\n", style)
        start = source.find(needle)
        if start < 0:
            raise ValueError(
                f"Edit {index}: old_text was not found; reread and use exact text."
            )
        if not edit.replace_all and source.find(needle, start + 1) >= 0:
            raise ValueError(
                f"Edit {index}: old_text is ambiguous; include context or use replace_all."
            )
        count = source.count(needle) if edit.replace_all else 1
        encoded = replacement.encode(codec)
        variable_endings = mixed and _lf_only(replacement)
        replacements.append(replacement if variable_endings else encoded)
        removed_size = len(needle.encode(codec))
        if normalized and offsets:
            # Bound the original bytes removed before checking the exact output below.
            removed_size += needle.count("\n") * len("\r".encode(codec))
        size += count * (len(encoded) - removed_size)
        spans = _matches(source, needle, index - 1, edit.replace_all)
        if normalized and offsets:
            spans = (
                (
                    start + bisect_left(offsets, start),
                    end + bisect_left(offsets, end),
                    i,
                )
                for start, end, i in spans
            )
        intervals.append(spans)

    if size > MAX_FILE:
        raise ValueError("Edit result exceeds the 8 MiB byte limit.")
    check(cancel)
    if len(edits) == 1 and not (normalized or variable_endings):
        return bom + text.replace(
            needle, replacement, -1 if edits[0].replace_all else 1
        ).encode(codec)

    # Merge the V2 match intervals lazily. BytesIO avoids retaining a piece
    # object for every occurrence in dense edits.
    output = io.BytesIO(bom)
    output.seek(len(bom))
    end = 0
    for count, (start, stop, index) in enumerate(heapq.merge(*intervals)):
        if count % 1024 == 0:
            check(cancel)
        if start < end:
            raise ValueError(
                "Edits overlap in the original file; use disjoint replacements."
            )
        prefix = text[end:start].encode(codec)
        part = replacements[index]
        if isinstance(part, str):
            _write_edit(output, prefix)
            _write_mixed_replacement(
                output, part, _NEWLINE.finditer(text, start, stop), style, codec, cancel
            )
        else:
            if output.tell() + len(prefix) + len(part) > MAX_FILE:
                raise ValueError("Edit result exceeds the 8 MiB byte limit.")
            output.write(prefix)
            output.write(part)
        end = stop
    _write_edit(output, text[end:].encode(codec))
    return output.getvalue()


def add_diff(
    change: FileChange, before: bytes | None, after: bytes, budget: int
) -> None:
    """Fill optional display data using V2's unified_diff, with bounded work."""
    if before is None or max(len(before), len(after)) > 128 * 1024:
        change.diff_truncated = True
        return
    try:
        old, new = decode(before)[0], decode(after)[0]
    except ValueError:
        return
    try:
        left = io.StringIO(old, newline="").readlines()
        right = io.StringIO(new, newline="").readlines()
        if max(len(left), len(right)) > 1000 or any(
            line.endswith("\r") for line in (*left, *right)
        ):
            change.diff_truncated = True
            return
        rows: list[str] = []
        remaining = budget
        additions = deletions = 0
        for index, line in enumerate(
            difflib.unified_diff(
                left,
                right,
                fromfile="/dev/null" if change.operation == "create" else change.path,
                tofile=change.path if change.operation != "delete" else "/dev/null",
            )
        ):
            if index >= 2:
                additions += line.startswith("+")
                deletions += line.startswith("-")
                if not line.endswith("\n"):
                    line += "\n\\ No newline at end of file\n"
            size = len(line.encode())
            if size > remaining:
                change.diff_truncated = True
                return
            rows.append(line)
            remaining -= size
        if rows:
            change.diff = "".join(rows)
            change.additions, change.deletions = additions, deletions
    except Exception:  # noqa: BLE001 - optional diff cannot affect a committed change.
        change.diff_truncated = True
        _LOG.exception("Could not render diff for %s", change.path)
