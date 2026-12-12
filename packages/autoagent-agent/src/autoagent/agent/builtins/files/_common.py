"""Shared path resolution, locking, cancellation, encoding, and bounded diff utilities."""

import bisect
import codecs
import difflib
import os
import re
import stat
import threading
import time
import zlib
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

_LOCK_STRIPE_COUNT = 64
_LOCK_STRIPES: tuple[threading.Lock, ...] = tuple(
    threading.Lock() for _ in range(_LOCK_STRIPE_COUNT)
)
_LOCK_POLL_SECONDS = 0.02
_IO_CHUNK_BYTES = 64 * 1024


class OperationCancelledError(Exception):
    """Raised internally in worker threads when cooperative cancellation triggers."""


def check_cancelled(cancel_event: threading.Event | None) -> None:
    """Abort worker execution promptly once the caller cancels."""
    if cancel_event is not None and cancel_event.is_set():
        raise OperationCancelledError("File operation cancelled.")


def _stripe_index(path: Path) -> int:
    norm = os.path.normcase(str(path))
    return zlib.crc32(norm.encode("utf-8")) % _LOCK_STRIPE_COUNT


@contextmanager
def acquire_path_locks(
    paths: Iterable[Path], cancel_event: threading.Event | None = None
) -> Iterator[None]:
    """Acquire deduplicated process-wide striped locks in canonical order with cancel polling."""
    indices = sorted({_stripe_index(p) for p in paths})
    acquired: list[threading.Lock] = []
    try:
        for idx in indices:
            lock = _LOCK_STRIPES[idx]
            while True:
                check_cancelled(cancel_event)
                if lock.acquire(timeout=_LOCK_POLL_SECONDS):
                    acquired.append(lock)
                    break
        check_cancelled(cancel_event)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()


def is_junction_path(path: Path) -> bool:
    """Return True if ``path`` itself is a Windows directory junction."""
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction is not None and is_junction())


def is_junction_entry(entry: os.DirEntry[str]) -> bool:
    """Return True if ``entry`` itself is a Windows directory junction."""
    is_junction = getattr(entry, "is_junction", None)
    return bool(is_junction is not None and is_junction())


def is_link_path(path: Path) -> bool:
    """Return True if ``path`` itself is a symlink or Windows junction."""
    return path.is_symlink() or is_junction_path(path)


def is_link_entry(entry: os.DirEntry[str]) -> bool:
    """Return True if ``entry`` itself is a symlink or Windows junction."""
    return entry.is_symlink() or is_junction_entry(entry)


def resolve_entry_path(workspace: Path, raw_path: str) -> Path:
    """Resolve parent directories relative to ``workspace`` while keeping a final symlink intact."""
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        raise ValueError("Path must be a non-empty string without NUL bytes.")
    try:
        expanded = Path(raw_path).expanduser()
        combined = expanded if expanded.is_absolute() else workspace / expanded
        if combined == combined.parent or combined.name in ("", ".", ".."):
            return combined.resolve(strict=False)
        parent = combined.parent.resolve(strict=False)
        return parent / combined.name
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Cannot resolve path {raw_path!r}: {exc}") from exc


def format_display_path(workspace: Path, path: Path) -> str:
    """Return workspace-relative POSIX path when inside ``workspace``, else absolute path."""
    if path.is_relative_to(workspace):
        rel = path.relative_to(workspace)
        return "." if rel == Path(".") else rel.as_posix()
    return str(path)


def resolve_content_target(
    workspace: Path, raw_path: str, *, must_exist: bool
) -> tuple[Path, Path]:
    """Resolve ``raw_path`` to ``(entry_path, real_target_path)`` for content operations.

    Valid symlinks follow to their real target; dangling symlinks always fail.
    """
    entry = resolve_entry_path(workspace, raw_path)
    if is_link_path(entry):
        try:
            target = entry.resolve(strict=True)
        except FileNotFoundError:
            raise FileNotFoundError(
                f"Dangling symlink: {format_display_path(workspace, entry)}"
            ) from None
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"Cannot resolve symlink {format_display_path(workspace, entry)}: {exc}"
            ) from exc
        return entry, target

    if must_exist:
        try:
            target = entry.resolve(strict=True)
        except FileNotFoundError:
            raise FileNotFoundError(
                f"Path does not exist: {format_display_path(workspace, entry)}"
            ) from None
        return entry, target

    return entry, entry


def open_regular_file_read(
    target: Path, display_path: str
) -> tuple[BinaryIO, os.stat_result]:
    """Open ``target`` read-only without blocking on special files and verify it is regular."""
    try:
        pre_st = os.stat(target)
    except FileNotFoundError:
        raise FileNotFoundError(f"File not found: {display_path}") from None
    if stat.S_ISDIR(pre_st.st_mode):
        raise IsADirectoryError(
            f"Path is a directory, not a regular file: {display_path}"
        )
    if not stat.S_ISREG(pre_st.st_mode):
        raise ValueError(
            f"Unsupported special file (only regular files are supported): {display_path}"
        )

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(target, flags)
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(
                f"Path is a directory, not a regular file: {display_path}"
            )
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(
                f"Unsupported special file (only regular files are supported): {display_path}"
            )
        return os.fdopen(fd, "rb"), st
    except BaseException:
        os.close(fd)
        raise


def read_bounded_bytes(
    target: Path,
    display_path: str,
    max_bytes: int,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[bytes, os.stat_result]:
    """Read a regular file up to ``max_bytes`` with growing-file protection."""
    stream, st = open_regular_file_read(target, display_path)
    with stream:
        if st.st_size > max_bytes:
            raise ValueError(
                f"File {display_path} is {st.st_size} bytes, exceeding limit of {max_bytes} bytes."
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            check_cancelled(cancel_event)
            to_read = min(_IO_CHUNK_BYTES, max_bytes - total + 1)
            chunk = stream.read(to_read)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"File {display_path} grew beyond limit of {max_bytes} bytes while reading."
                )
            chunks.append(chunk)
        return b"".join(chunks), st


def decode_strict_text(data: bytes, display_path: str) -> tuple[str, str, bytes]:
    """Decode strict UTF-8 (with optional BOM) or BOM-marked UTF-16 LE/BE, rejecting NUL bytes.

    Returns ``(text, encoding_name, bom_bytes)``.
    """
    if data.startswith(codecs.BOM_UTF8):
        encoding, bom, body = "utf-8", codecs.BOM_UTF8, data[3:]
    elif data.startswith(codecs.BOM_UTF16_LE):
        encoding, bom, body = "utf-16-le", codecs.BOM_UTF16_LE, data[2:]
    elif data.startswith(codecs.BOM_UTF16_BE):
        encoding, bom, body = "utf-16-be", codecs.BOM_UTF16_BE, data[2:]
    else:
        encoding, bom, body = "utf-8", b"", data

    try:
        text = body.decode(encoding)
    except UnicodeError as exc:
        raise ValueError(
            f"Unsupported text encoding in {display_path}: only UTF-8 and BOM-marked UTF-16 are supported ({exc})."
        ) from None
    if "\x00" in text:
        raise ValueError(f"Binary file cannot be processed as text: {display_path}.")
    return text, encoding, bom


def encode_with_bom(text: str, encoding: str, bom: bytes) -> bytes:
    """Re-encode ``text`` preserving the original encoding and BOM."""
    return bom + text.encode(encoding)


@dataclass
class StreamLine:
    """One logical line produced by bounded streaming text decoding."""

    number: int
    text: str
    truncated: bool
    total_chars: int | None
    budget_hit: str | None = None


def iter_stream_text_lines(
    stream: BinaryIO,
    display_path: str,
    *,
    max_line_chars: int,
    max_scan_bytes: int,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    skip_before_line: int = 1,
    bytes_counter: list[int] | None = None,
    lines_counter: list[int] | None = None,
) -> Iterator[StreamLine]:
    """Stream logical lines with incremental UTF-8/UTF-16 decoding and bounded per-line memory.

    Lines strictly before ``skip_before_line`` are scanned without accumulating text.
    ``bytes_counter`` (if provided as ``[count]``) is updated in-place with raw bytes read.
    ``lines_counter`` (if provided as ``[count]``) tracks total lines completed so far.
    """
    counter = bytes_counter if bytes_counter is not None else [0]
    line_count = lines_counter if lines_counter is not None else [0]

    def _read_next_chunk() -> tuple[bytes, str | None]:
        check_cancelled(cancel_event)
        if deadline is not None and time.monotonic() >= deadline:
            return b"", "timeout"
        remaining = max_scan_bytes - counter[0]
        if remaining <= 0:
            return b"", "scan_bytes"
        chunk = stream.read(min(_IO_CHUNK_BYTES, remaining))
        counter[0] += len(chunk)
        return chunk, None

    first_chunk, stop_reason = _read_next_chunk()
    if stop_reason is not None:
        yield StreamLine(0, "", False, None, budget_hit=stop_reason)
        return
    if not first_chunk:
        return

    if first_chunk.startswith(codecs.BOM_UTF8):
        encoding, payload = "utf-8", first_chunk[3:]
    elif first_chunk.startswith(codecs.BOM_UTF16_LE):
        encoding, payload = "utf-16-le", first_chunk[2:]
    elif first_chunk.startswith(codecs.BOM_UTF16_BE):
        encoding, payload = "utf-16-be", first_chunk[2:]
    else:
        encoding, payload = "utf-8", first_chunk

    decoder = codecs.getincrementaldecoder(encoding)(errors="strict")

    line_no = 1
    buf_parts: list[str] = []
    buf_len = 0
    total_chars = 0
    line_truncated = False
    has_line_content = False
    pending_cr = False

    def _consume_segment(seg: str, keep: bool) -> None:
        nonlocal buf_len, total_chars, line_truncated, has_line_content
        if not seg:
            return
        has_line_content = True
        total_chars += len(seg)
        if not keep:
            return
        if buf_len < max_line_chars:
            take = max_line_chars - buf_len
            if len(seg) <= take:
                buf_parts.append(seg)
                buf_len += len(seg)
            else:
                buf_parts.append(seg[:take])
                buf_len = max_line_chars
                line_truncated = True
        else:
            line_truncated = True

    def _finish_line(known_length: bool) -> StreamLine | None:
        nonlocal \
            line_no, \
            buf_parts, \
            buf_len, \
            total_chars, \
            line_truncated, \
            has_line_content
        current_no = line_no
        line_count[0] = current_no
        line_no += 1
        out: StreamLine | None = None
        if current_no >= skip_before_line:
            out = StreamLine(
                number=current_no,
                text="".join(buf_parts),
                truncated=line_truncated,
                total_chars=total_chars if known_length else None,
            )
        buf_parts = []
        buf_len = 0
        total_chars = 0
        line_truncated = False
        has_line_content = False
        return out

    raw = payload
    eof = False
    while True:
        try:
            decoded = decoder.decode(raw, final=eof)
        except UnicodeError as exc:
            raise ValueError(
                f"Unsupported text encoding in {display_path}: only UTF-8 and BOM-marked UTF-16 are supported ({exc})."
            ) from None
        if "\x00" in decoded:
            raise ValueError(
                f"Binary file cannot be processed as text: {display_path}."
            )

        pos = 0
        n = len(decoded)
        if pending_cr:
            pending_cr = False
            if n > 0 and decoded[0] == "\n":
                pos = 1
            emitted = _finish_line(known_length=True)
            if emitted is not None:
                yield emitted

        while pos < n:
            idx_n = decoded.find("\n", pos)
            idx_r = decoded.find("\r", pos)
            if idx_n == -1 and idx_r == -1:
                _consume_segment(decoded[pos:], keep=line_no >= skip_before_line)
                pos = n
                break
            if idx_r != -1 and (idx_n == -1 or idx_r < idx_n):
                _consume_segment(decoded[pos:idx_r], keep=line_no >= skip_before_line)
                if idx_r + 1 < n:
                    pos = idx_r + 2 if decoded[idx_r + 1] == "\n" else idx_r + 1
                    emitted = _finish_line(known_length=True)
                    if emitted is not None:
                        yield emitted
                else:
                    pending_cr = True
                    pos = n
            else:
                _consume_segment(decoded[pos:idx_n], keep=line_no >= skip_before_line)
                pos = idx_n + 1
                emitted = _finish_line(known_length=True)
                if emitted is not None:
                    yield emitted

        if eof:
            if pending_cr or has_line_content:
                emitted = _finish_line(known_length=True)
                if emitted is not None:
                    yield emitted
            return

        next_chunk, stop_reason = _read_next_chunk()
        if stop_reason is not None:
            if pending_cr:
                emitted = _finish_line(known_length=True)
                if emitted is not None:
                    yield emitted
            elif has_line_content and line_no >= skip_before_line:
                yield StreamLine(
                    number=line_no,
                    text="".join(buf_parts),
                    truncated=True,
                    total_chars=None,
                    budget_hit=stop_reason,
                )
                return
            yield StreamLine(line_no, "", False, None, budget_hit=stop_reason)
            return
        if not next_chunk:
            raw = b""
            eof = True
        else:
            raw = next_chunk


def truncate_utf8_chars(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate ``text`` cleanly on a UTF-8 character boundary to at most ``max_bytes``."""
    if max_bytes <= 0:
        return "", bool(text)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    cut = encoded[:max_bytes]
    # Walk back at most 3 bytes if we split a multi-byte UTF-8 sequence.
    while cut:
        try:
            return cut.decode("utf-8"), True
        except UnicodeDecodeError:
            cut = cut[:-1]
    return "", True


def abbreviate_preview(text: str, max_bytes: int) -> str:
    """Shorten an echoed pattern or label safely to at most ``max_bytes`` UTF-8 bytes."""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    if max_bytes <= 3:
        piece, _ = truncate_utf8_chars(text, max_bytes)
        return piece
    piece, _ = truncate_utf8_chars(text, max_bytes - 3)
    return f"{piece}..."


def enforce_output_budget(
    text: str,
    max_output_bytes: int,
    *,
    tool_name: str,
    fallback: str | None = None,
) -> str:
    """Ensure ``text`` fits within ``max_output_bytes`` without silently corrupting output."""
    if len(text.encode("utf-8")) <= max_output_bytes:
        return text
    if fallback is not None and len(fallback.encode("utf-8")) <= max_output_bytes:
        return fallback
    raise ValueError(
        f"max_output_bytes={max_output_bytes} is too small to format a valid {tool_name} response."
    )


def atomic_write_bytes(
    target: Path,
    data: bytes,
    *,
    existing_mode: int | None = None,
    expected_before: bytes | None = None,
    display_path: str,
    max_recheck_bytes: int | None = None,
    cancel_event: threading.Event | None = None,
) -> None:
    """Atomically write ``data`` to ``target`` via a sibling temp file and ``os.replace``."""
    check_cancelled(cancel_event)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.parent / f".autoagent-tmp-{uuid4().hex}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(temp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            if existing_mode is not None and hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), existing_mode)
            offset = 0
            total = len(data)
            while offset < total:
                check_cancelled(cancel_event)
                end = min(offset + _IO_CHUNK_BYTES, total)
                stream.write(data[offset:end])
                offset = end
            stream.flush()
            os.fsync(stream.fileno())

        check_cancelled(cancel_event)
        if expected_before is not None:
            cap = (
                max_recheck_bytes
                if max_recheck_bytes is not None
                else max(len(expected_before), 1)
            )
            latest, _ = read_bounded_bytes(
                target, display_path, cap, cancel_event=cancel_event
            )
            if latest != expected_before:
                raise RuntimeError(
                    f"File {display_path} was modified externally during edit; no replacement was committed."
                )

        check_cancelled(cancel_event)
        os.replace(temp_path, target)
    except BaseException:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


_EOL_RE = re.compile(r"\r\n|\r|\n")
_NO_NEWLINE_MARKER = "\\ No newline at end of file\n"


def split_eol_lines(text: str) -> list[str]:
    """Split ``text`` into logical lines on CRLF, CR, or LF only, preserving endings."""
    if not text:
        return []
    lines: list[str] = []
    pos = 0
    for match in _EOL_RE.finditer(text):
        end = match.end()
        lines.append(text[pos:end])
        pos = end
    if pos < len(text):
        lines.append(text[pos:])
    return lines


def _format_diff_line(prefix: str, line: str) -> Iterator[str]:
    """Emit standard unified diff text line(s), including no-trailing-newline marker."""
    if line.endswith("\n"):
        yield f"{prefix}{line}"
    elif line.endswith("\r"):
        yield f"{prefix}{line[:-1]}\n"
    else:
        yield f"{prefix}{line}\n"
        yield _NO_NEWLINE_MARKER


def _has_bare_cr(lines: Sequence[str]) -> bool:
    return any(line.endswith("\r") for line in lines)


@dataclass
class DiffResult:
    """Bounded unified diff output with line counts."""

    diff: str | None
    truncated: bool
    additions: int | None
    deletions: int | None


def _emit_bounded_lines(
    lines: Iterable[str],
    max_bytes: int,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[str, bool]:
    """Collect diff lines lazily up to ``max_bytes`` UTF-8 bytes without full pre-materialization."""
    if max_bytes <= 0:
        return "", True
    out: list[str] = []
    used = 0
    truncated = False
    for idx, line in enumerate(lines):
        if idx & 511 == 0:
            check_cancelled(cancel_event)
        encoded_len = len(line.encode("utf-8"))
        if used + encoded_len > max_bytes:
            truncated = True
            break
        out.append(line)
        used += encoded_len
    return "".join(out), truncated


def build_text_diff(
    old_text: str,
    new_text: str,
    path_label: str,
    *,
    max_bytes: int,
    context_lines: int = 3,
    cancel_event: threading.Event | None = None,
) -> DiffResult:
    """Build a bounded standard unified diff between ``old_text`` and ``new_text``."""
    check_cancelled(cancel_event)
    if old_text == new_text:
        return DiffResult(diff=None, truncated=False, additions=0, deletions=0)
    if max_bytes <= 0:
        return DiffResult(diff=None, truncated=True, additions=None, deletions=None)

    old_lines = split_eol_lines(old_text)
    new_lines = split_eol_lines(new_text)
    bare_cr = _has_bare_cr(old_lines) or _has_bare_cr(new_lines)

    header = (f"--- {path_label}\n", f"+++ {path_label}\n")
    header_bytes = sum(len(h.encode("utf-8")) for h in header)
    if header_bytes >= max_bytes:
        return DiffResult(
            diff=None,
            truncated=True,
            additions=len(new_lines) if not old_lines else None,
            deletions=len(old_lines) if not new_lines else None,
        )

    # Fast O(N) streaming path for pure create or pure delete (never materializes full list).
    if not old_lines:
        additions = len(new_lines)

        def _create_gen() -> Iterator[str]:
            yield from header
            yield f"@@ -0,0 +1,{additions} @@\n"
            for line in new_lines:
                yield from _format_diff_line("+", line)

        rendered, truncated = _emit_bounded_lines(
            _create_gen(), max_bytes, cancel_event=cancel_event
        )
        return DiffResult(
            diff=rendered if len(rendered.encode("utf-8")) > header_bytes else None,
            truncated=truncated or bare_cr,
            additions=additions,
            deletions=0,
        )

    if not new_lines:
        deletions = len(old_lines)

        def _delete_gen() -> Iterator[str]:
            yield from header
            yield f"@@ -1,{deletions} +0,0 @@\n"
            for line in old_lines:
                yield from _format_diff_line("-", line)

        rendered, truncated = _emit_bounded_lines(
            _delete_gen(), max_bytes, cancel_event=cancel_event
        )
        return DiffResult(
            diff=rendered if len(rendered.encode("utf-8")) > header_bytes else None,
            truncated=truncated or bare_cr,
            additions=0,
            deletions=deletions,
        )

    # Trim identical prefix/suffix lines in O(N) to avoid quadratic diff on large files.
    prefix = 0
    min_len = min(len(old_lines), len(new_lines))
    while prefix < min_len and old_lines[prefix] == new_lines[prefix]:
        if prefix & 4095 == 0:
            check_cancelled(cancel_event)
        prefix += 1

    suffix = 0
    while (
        suffix < min_len - prefix
        and old_lines[len(old_lines) - 1 - suffix]
        == new_lines[len(new_lines) - 1 - suffix]
    ):
        if suffix & 4095 == 0:
            check_cancelled(cancel_event)
        suffix += 1

    old_mid_end = len(old_lines) - suffix
    new_mid_end = len(new_lines) - suffix
    old_mid_count = old_mid_end - prefix
    new_mid_count = new_mid_end - prefix

    ctx_start = max(0, prefix - context_lines)
    old_ctx_end = min(len(old_lines), old_mid_end + context_lines)
    new_ctx_end = min(len(new_lines), new_mid_end + context_lines)

    # Use difflib on moderate change windows; fall back to direct O(N) hunk for huge rewrites.
    if old_mid_count + new_mid_count <= 2000:
        old_slice = old_lines[ctx_start:old_ctx_end]
        new_slice = new_lines[ctx_start:new_ctx_end]
        matcher = difflib.SequenceMatcher(None, old_slice, new_slice, autojunk=False)
        op_groups = list(matcher.get_grouped_opcodes(context_lines))
        additions = 0
        deletions = 0
        for group in op_groups:
            for tag, i1, i2, j1, j2 in group:
                if tag in ("replace", "delete"):
                    deletions += i2 - i1
                if tag in ("replace", "insert"):
                    additions += j2 - j1

        def _mod_gen() -> Iterator[str]:
            yield from header
            for group in op_groups:
                first, last = group[0], group[-1]
                a_start = ctx_start + first[1] + 1
                a_len = last[2] - first[1]
                b_start = ctx_start + first[3] + 1
                b_len = last[4] - first[3]
                if a_len == 0:
                    a_start -= 1
                if b_len == 0:
                    b_start -= 1
                yield f"@@ -{a_start},{a_len} +{b_start},{b_len} @@\n"
                for tag, i1, i2, j1, j2 in group:
                    if tag == "equal":
                        for line in old_slice[i1:i2]:
                            yield from _format_diff_line(" ", line)
                    if tag in ("replace", "delete"):
                        for line in old_slice[i1:i2]:
                            yield from _format_diff_line("-", line)
                    if tag in ("replace", "insert"):
                        for line in new_slice[j1:j2]:
                            yield from _format_diff_line("+", line)

        rendered, truncated = _emit_bounded_lines(
            _mod_gen(), max_bytes, cancel_event=cancel_event
        )
        return DiffResult(
            diff=rendered if len(rendered.encode("utf-8")) > header_bytes else None,
            truncated=truncated or bare_cr,
            additions=additions,
            deletions=deletions,
        )

    a_len = old_ctx_end - ctx_start
    b_len = new_ctx_end - ctx_start

    def _large_gen() -> Iterator[str]:
        yield from header
        yield f"@@ -{ctx_start + 1},{a_len} +{ctx_start + 1},{b_len} @@\n"
        for line in old_lines[ctx_start:prefix]:
            yield from _format_diff_line(" ", line)
        for line in old_lines[prefix:old_mid_end]:
            yield from _format_diff_line("-", line)
        for line in new_lines[prefix:new_mid_end]:
            yield from _format_diff_line("+", line)
        for line in old_lines[old_mid_end:old_ctx_end]:
            yield from _format_diff_line(" ", line)

    rendered, truncated = _emit_bounded_lines(
        _large_gen(), max_bytes, cancel_event=cancel_event
    )
    return DiffResult(
        diff=rendered if len(rendered.encode("utf-8")) > header_bytes else None,
        truncated=truncated or bare_cr,
        additions=new_mid_count,
        deletions=old_mid_count,
    )


@dataclass(frozen=True)
class AppliedSpan:
    """Single sorted non-overlapping character span replaced in original text."""

    start: int
    end: int
    replacement: str


def build_edit_diff(
    orig_text: str,
    spans: Sequence[AppliedSpan],
    path_label: str,
    *,
    max_bytes: int,
    context_lines: int = 3,
    cancel_event: threading.Event | None = None,
) -> DiffResult:
    """Build a bounded standard unified diff directly from sorted edit spans in O(N)."""
    check_cancelled(cancel_event)
    if not spans:
        return DiffResult(diff=None, truncated=False, additions=0, deletions=0)
    if max_bytes <= 0:
        return DiffResult(diff=None, truncated=True, additions=None, deletions=None)

    header = [f"--- {path_label}\n", f"+++ {path_label}\n"]
    header_bytes = sum(len(h.encode("utf-8")) for h in header)
    if header_bytes >= max_bytes:
        return DiffResult(diff=None, truncated=True, additions=None, deletions=None)

    # Compute 0-based line start offsets using strict EOL splitting (CRLF/CR/LF only).
    orig_lines = split_eol_lines(orig_text)
    if not orig_lines:
        orig_lines = [""]
    bare_cr = _has_bare_cr(orig_lines)
    line_starts: list[int] = []
    pos = 0
    for idx, line in enumerate(orig_lines):
        if idx & 4095 == 0:
            check_cancelled(cancel_event)
        line_starts.append(pos)
        pos += len(line)
    total_orig_lines = len(orig_lines)

    def _char_to_line(char_idx: int) -> int:
        idx = bisect.bisect_right(line_starts, char_idx) - 1
        return max(0, min(idx, total_orig_lines - 1))

    # Group spans whose context windows overlap in O(K) with in-place list append (no copying!).
    groups: list[
        list[object]
    ] = []  # [win_start: int, win_end: int, spans: list[AppliedSpan]]
    for idx, sp in enumerate(spans):
        if idx & 1023 == 0:
            check_cancelled(cancel_event)
        s_line = _char_to_line(sp.start)
        e_char = sp.end - 1 if sp.end > sp.start else sp.start
        e_line = _char_to_line(e_char) + 1
        win_start = max(0, s_line - context_lines)
        win_end = min(total_orig_lines, e_line + context_lines)
        if groups and win_start <= int(groups[-1][1]):  # type: ignore[arg-type]
            if win_end > int(groups[-1][1]):  # type: ignore[arg-type]
                groups[-1][1] = win_end
            grp_list = groups[-1][2]
            assert isinstance(grp_list, list)
            grp_list.append(sp)
        else:
            groups.append([win_start, win_end, [sp]])

    additions = 0
    deletions = 0
    out_parts: list[str] = list(header)
    used_bytes = header_bytes
    truncated = False
    stopped_early = False
    line_delta = 0

    def _emit_str(text_line: str) -> bool:
        nonlocal used_bytes, truncated
        if truncated:
            return False
        size = len(text_line.encode("utf-8"))
        if used_bytes + size > max_bytes:
            truncated = True
            return False
        out_parts.append(text_line)
        used_bytes += size
        return True

    def _emit_diff_line(prefix: str, line: str) -> bool:
        for formatted in _format_diff_line(prefix, line):
            if not _emit_str(formatted):
                return False
        return True

    for grp in groups:
        check_cancelled(cancel_event)
        if truncated:
            stopped_early = True
            break

        win_start = grp[0]
        win_end = grp[1]
        grp_spans = grp[2]
        assert isinstance(win_start, int) and isinstance(win_end, int)
        assert isinstance(grp_spans, list)

        chunk_char_start = line_starts[win_start]
        chunk_char_end = (
            line_starts[win_end] if win_end < total_orig_lines else len(orig_text)
        )
        old_chunk = orig_text[chunk_char_start:chunk_char_end]
        pieces: list[str] = []
        cursor = chunk_char_start
        for sp_idx, sp in enumerate(grp_spans):
            if sp_idx & 1023 == 0:
                check_cancelled(cancel_event)
            pieces.append(orig_text[cursor : sp.start])
            pieces.append(sp.replacement)
            cursor = sp.end
        pieces.append(orig_text[cursor:chunk_char_end])
        new_chunk = "".join(pieces)

        old_slice = split_eol_lines(old_chunk)
        new_slice = split_eol_lines(new_chunk)
        if not bare_cr and _has_bare_cr(new_slice):
            bare_cr = True

        if len(old_slice) + len(new_slice) <= 400:
            matcher = difflib.SequenceMatcher(
                None, old_slice, new_slice, autojunk=False
            )
            for op_group in matcher.get_grouped_opcodes(context_lines):
                first, last = op_group[0], op_group[-1]
                a_start = win_start + first[1] + 1
                a_len = last[2] - first[1]
                b_start = win_start + line_delta + first[3] + 1
                b_len = last[4] - first[3]
                if a_len == 0:
                    a_start -= 1
                if b_len == 0:
                    b_start -= 1
                if not _emit_str(f"@@ -{a_start},{a_len} +{b_start},{b_len} @@\n"):
                    stopped_early = True
                    break
                for tag, i1, i2, j1, j2 in op_group:
                    if tag == "equal":
                        for line in old_slice[i1:i2]:
                            if not _emit_diff_line(" ", line):
                                stopped_early = True
                                break
                    if stopped_early:
                        break
                    if tag in ("replace", "delete"):
                        deletions += i2 - i1
                        for line in old_slice[i1:i2]:
                            if not _emit_diff_line("-", line):
                                stopped_early = True
                                break
                    if stopped_early:
                        break
                    if tag in ("replace", "insert"):
                        additions += j2 - j1
                        for line in new_slice[j1:j2]:
                            if not _emit_diff_line("+", line):
                                stopped_early = True
                                break
                    if stopped_early:
                        break
                if stopped_early:
                    break
        else:
            # Trim shared prefix/suffix in O(N) for dense/huge hunks; stop emitting at budget.
            pref = 0
            mlen = min(len(old_slice), len(new_slice))
            while pref < mlen and old_slice[pref] == new_slice[pref]:
                if pref & 4095 == 0:
                    check_cancelled(cancel_event)
                pref += 1
            suff = 0
            while (
                suff < mlen - pref
                and old_slice[len(old_slice) - 1 - suff]
                == new_slice[len(new_slice) - 1 - suff]
            ):
                if suff & 4095 == 0:
                    check_cancelled(cancel_event)
                suff += 1
            o_end = len(old_slice) - suff
            n_end = len(new_slice) - suff
            deletions += o_end - pref
            additions += n_end - pref
            a_start = win_start + 1
            b_start = win_start + line_delta + 1
            if _emit_str(
                f"@@ -{a_start},{len(old_slice)} +{b_start},{len(new_slice)} @@\n"
            ):
                for idx, line in enumerate(old_slice[:pref]):
                    if idx & 511 == 0:
                        check_cancelled(cancel_event)
                    if not _emit_diff_line(" ", line):
                        break
                if not truncated:
                    for idx, line in enumerate(old_slice[pref:o_end]):
                        if idx & 511 == 0:
                            check_cancelled(cancel_event)
                        if not _emit_diff_line("-", line):
                            break
                if not truncated:
                    for idx, line in enumerate(new_slice[pref:n_end]):
                        if idx & 511 == 0:
                            check_cancelled(cancel_event)
                        if not _emit_diff_line("+", line):
                            break
                if not truncated:
                    for idx, line in enumerate(old_slice[o_end:]):
                        if idx & 511 == 0:
                            check_cancelled(cancel_event)
                        if not _emit_diff_line(" ", line):
                            break
            else:
                stopped_early = True

        line_delta += len(new_slice) - len(old_slice)

    rendered = "".join(out_parts) if len(out_parts) > 2 else None
    return DiffResult(
        diff=rendered,
        truncated=truncated or bare_cr,
        additions=None if stopped_early else additions,
        deletions=None if stopped_early else deletions,
    )
