"""Content file operations: read_file, write_file, and edit_file."""

import base64
import itertools
import mimetypes
import os
import stat
import threading
import time
from pathlib import Path

from autoagent.agent.builtins.files._common import (
    AppliedSpan,
    acquire_path_locks,
    atomic_write_bytes,
    build_edit_diff,
    build_text_diff,
    check_cancelled,
    decode_strict_text,
    encode_with_bom,
    format_display_path,
    is_link_path,
    iter_stream_text_lines,
    open_regular_file_read,
    read_bounded_bytes,
    resolve_content_target,
    truncate_utf8_chars,
)
from autoagent.agent.builtins.files.models import (
    DEFAULT_MAX_LINE_CHARS,
    DEFAULT_READ_LIMIT,
    FileChange,
    FileEdit,
)
from autoagent.agent.models import ImageContent, LLMContent, TextContent

_SUPPORTED_IMAGE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)
_EXTRA_IMAGE_EXTS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _detect_image_signature(header: bytes) -> str | None:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def _guess_image_mime(target: Path) -> str | None:
    suffix = target.suffix.lower()
    if suffix in _EXTRA_IMAGE_EXTS:
        return _EXTRA_IMAGE_EXTS[suffix]
    guessed = mimetypes.guess_type(target.name)[0]
    if guessed in _SUPPORTED_IMAGE_MIMES:
        return guessed
    return None


def _read_image(
    target: Path,
    display_path: str,
    mime_type: str,
    *,
    offset: int,
    limit: int,
    max_image_bytes: int,
    cancel_event: threading.Event | None,
) -> list[LLMContent]:
    data, _ = read_bounded_bytes(
        target, display_path, max_image_bytes, cancel_event=cancel_event
    )
    actual_mime = _detect_image_signature(data[:16])
    if actual_mime is None or actual_mime != mime_type:
        raise ValueError(
            f"File {display_path} does not match expected {mime_type} image signature."
        )
    header = f"File: {display_path} ({actual_mime}, {len(data)} bytes)"
    if offset != 1 or limit != DEFAULT_READ_LIMIT:
        header += "\nNote: offset and limit do not apply to image files; returning the full image."
    encoded = base64.b64encode(data).decode("ascii")
    return [
        TextContent(text=header),
        ImageContent(data=encoded, mime_type=actual_mime),
    ]


def read_file_sync(
    workspace: Path,
    path: str,
    *,
    offset: int = 1,
    limit: int = DEFAULT_READ_LIMIT,
    max_output_bytes: int,
    max_image_bytes: int,
    max_scan_bytes: int,
    timeout_seconds: float,
    max_line_chars: int = DEFAULT_MAX_LINE_CHARS,
    cancel_event: threading.Event | None = None,
) -> str | list[LLMContent]:
    """Read numbered text lines via bounded streaming or return an ImageContent pair."""
    check_cancelled(cancel_event)
    _, target = resolve_content_target(workspace, path, must_exist=True)
    display_path = format_display_path(workspace, target)

    # Peek magic bytes without loading the whole file to classify supported images.
    stream, st = open_regular_file_read(target, display_path)
    try:
        header_bytes = stream.read(16)
    finally:
        stream.close()

    guessed_mime = _guess_image_mime(target)
    sig_mime = _detect_image_signature(header_bytes)
    if guessed_mime is not None or sig_mime is not None:
        expected_mime = guessed_mime or sig_mime
        assert expected_mime is not None
        if sig_mime is None or (guessed_mime is not None and sig_mime != guessed_mime):
            raise ValueError(
                f"File {display_path} has extension/MIME {expected_mime}, "
                "but its binary header does not match a valid image signature."
            )
        return _read_image(
            target,
            display_path,
            expected_mime,
            offset=offset,
            limit=limit,
            max_image_bytes=max_image_bytes,
            cancel_event=cancel_event,
        )

    if st.st_size == 0:
        return f"File: {display_path} (empty file, 0 lines)"

    deadline = time.monotonic() + timeout_seconds
    bytes_counter = [0]
    lines_counter = [0]
    header_line = f"File: {display_path}\n"
    footer_reserve = 220
    header_bytes_len = len(header_line.encode("utf-8"))
    if header_bytes_len + 16 > max_output_bytes:
        raise ValueError(
            f"max_output_bytes={max_output_bytes} is too small to format read_file output for {display_path}."
        )
    body_budget = max(16, max_output_bytes - header_bytes_len - footer_reserve)

    rendered_lines: list[str] = []
    used_body_bytes = 0
    first_shown: int | None = None
    last_shown: int | None = None
    last_seen_line = 0
    any_line_truncated = False
    stop_reason: str | None = None
    next_offset: int | None = None

    stream, _ = open_regular_file_read(target, display_path)
    with stream:
        line_iter = iter_stream_text_lines(
            stream,
            display_path,
            max_line_chars=max_line_chars,
            max_scan_bytes=max_scan_bytes,
            deadline=deadline,
            cancel_event=cancel_event,
            skip_before_line=offset,
            bytes_counter=bytes_counter,
            lines_counter=lines_counter,
        )
        for item in line_iter:
            if item.budget_hit is not None:
                if item.text:
                    label = f"{item.number}: "
                    suffix = f" [line truncated, total length unknown ({item.budget_hit} budget reached)]\n"
                    candidate = label + item.text + suffix
                    cand_bytes = len(candidate.encode("utf-8"))
                    if used_body_bytes + cand_bytes <= body_budget:
                        rendered_lines.append(candidate)
                        used_body_bytes += cand_bytes
                        if first_shown is None:
                            first_shown = item.number
                        last_shown = item.number
                        any_line_truncated = True
                    elif not rendered_lines:
                        avail = body_budget - len((label + suffix).encode("utf-8"))
                        if avail <= 0:
                            raise ValueError(
                                f"max_output_bytes={max_output_bytes} is too small to display line {item.number}."
                            )
                        piece, _ = truncate_utf8_chars(item.text, avail)
                        rendered_lines.append(label + piece + suffix)
                        first_shown = item.number
                        last_shown = item.number
                        any_line_truncated = True
                last_seen_line = max(last_seen_line, item.number)
                stop_reason = item.budget_hit
                break

            last_seen_line = item.number

            if len(rendered_lines) >= limit:
                stop_reason = "line_limit"
                next_offset = item.number
                break

            label = f"{item.number}: "
            if item.truncated:
                any_line_truncated = True
                if item.total_chars is not None:
                    text_part = (
                        f"{item.text} [line truncated, {item.total_chars} chars total]"
                    )
                else:
                    text_part = f"{item.text} [line truncated, total length unknown]"
            else:
                text_part = item.text

            formatted = f"{label}{text_part}\n"
            formatted_bytes = len(formatted.encode("utf-8"))

            if used_body_bytes + formatted_bytes > body_budget:
                if not rendered_lines:
                    # First line alone exceeds output budget: truncate cleanly on char boundary.
                    trunc_note = " [line truncated due to output byte budget]\n"
                    avail = body_budget - len((label + trunc_note).encode("utf-8"))
                    if avail <= 0:
                        raise ValueError(
                            f"max_output_bytes={max_output_bytes} is too small to display line {item.number}."
                        )
                    piece, _ = truncate_utf8_chars(item.text, avail)
                    if not piece:
                        raise ValueError(
                            f"max_output_bytes={max_output_bytes} is too small to display line {item.number}."
                        )
                    rendered_lines.append(f"{label}{piece}{trunc_note}")
                    first_shown = item.number
                    last_shown = item.number
                    any_line_truncated = True
                    stop_reason = "output_bytes"
                    next_offset = item.number + 1
                    break
                # Preserve this line for the next call instead of silently skipping it.
                stop_reason = "output_bytes"
                next_offset = item.number
                break

            rendered_lines.append(formatted)
            used_body_bytes += formatted_bytes
            if first_shown is None:
                first_shown = item.number
            last_shown = item.number

    if not rendered_lines:
        total_seen = max(last_seen_line, lines_counter[0])
        if stop_reason in {"scan_bytes", "timeout"}:
            return (
                f"File: {display_path}\n"
                f"[Scan stopped before reaching offset {offset}: {stop_reason} budget reached "
                f"after scanning {bytes_counter[0]} bytes (stopped around line {total_seen}).]"
            )
        if total_seen == 0:
            return f"File: {display_path} (empty file, 0 lines)"
        return (
            f"File: {display_path}\n"
            f"[Offset {offset} is past end of file ({total_seen} lines total).]"
        )

    assert first_shown is not None and last_shown is not None
    if stop_reason == "line_limit":
        footer = (
            f"[Showing lines {first_shown}-{last_shown}; truncated at limit={limit}. "
            f"Use offset={next_offset} to continue.]"
        )
    elif stop_reason == "output_bytes":
        footer = (
            f"[Showing lines {first_shown}-{last_shown}; truncated at output byte budget "
            f"({max_output_bytes} bytes). Use offset={next_offset} to continue.]"
        )
    elif stop_reason in {"scan_bytes", "timeout"}:
        footer = (
            f"[Showing lines {first_shown}-{last_shown}; scan incomplete ({stop_reason} "
            f"budget reached after {bytes_counter[0]} bytes).]"
        )
    elif any_line_truncated:
        footer = (
            f"[Showing lines {first_shown}-{last_shown} (end of file; one or more long "
            "lines were truncated).]"
        )
    else:
        footer = f"[Showing lines {first_shown}-{last_shown} (end of file).]"

    result = header_line + "".join(rendered_lines) + footer
    if len(result.encode("utf-8")) > max_output_bytes:
        result, _ = truncate_utf8_chars(result, max_output_bytes)
    return result


def write_file_sync(
    workspace: Path,
    path: str,
    content: str,
    *,
    max_file_bytes: int,
    max_diff_bytes: int,
    need_change: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[str, FileChange | None]:
    """Create or atomically overwrite a UTF-8 file; returns ``(llm_message, optional_change)``."""
    check_cancelled(cancel_event)
    new_bytes = content.encode("utf-8")
    if len(new_bytes) > max_file_bytes:
        raise ValueError(
            f"Content size ({len(new_bytes)} bytes) exceeds max_file_bytes ({max_file_bytes} bytes)."
        )

    _, target = resolve_content_target(workspace, path, must_exist=False)
    display_path = format_display_path(workspace, target)

    with acquire_path_locks([target], cancel_event=cancel_event):
        check_cancelled(cancel_event)
        existed = False
        existing_mode: int | None = None
        old_bytes: bytes | None = None

        if target.exists() or is_link_path(target):
            st = os.lstat(target)
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(f"Cannot write to directory: {display_path}")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Cannot overwrite special file: {display_path}")
            existed = True
            existing_mode = stat.S_IMODE(st.st_mode)
            if st.st_size <= max_file_bytes and (
                need_change or st.st_size == len(new_bytes)
            ):
                old_bytes, _ = read_bounded_bytes(
                    target, display_path, max_file_bytes, cancel_event=cancel_event
                )
                if old_bytes == new_bytes:
                    return (
                        f"No changes: {display_path} already has identical content ({len(new_bytes)} bytes).",
                        None,
                    )

        change: FileChange | None = None
        if need_change:
            if not existed:
                diff_res = build_text_diff(
                    "", content, str(target), max_bytes=max_diff_bytes
                )
                change = FileChange(
                    operation="create",
                    path=str(target),
                    is_directory=False,
                    diff=diff_res.diff,
                    diff_truncated=diff_res.truncated,
                    additions=diff_res.additions,
                    deletions=diff_res.deletions,
                )
            else:
                diff_res = None
                if old_bytes is not None:
                    try:
                        old_text, _, _ = decode_strict_text(old_bytes, display_path)
                    except ValueError:
                        old_text = None
                    if old_text is not None:
                        diff_res = build_text_diff(
                            old_text, content, str(target), max_bytes=max_diff_bytes
                        )
                change = FileChange(
                    operation="modify",
                    path=str(target),
                    is_directory=False,
                    diff=diff_res.diff if diff_res is not None else None,
                    diff_truncated=(
                        diff_res.truncated if diff_res is not None else False
                    ),
                    additions=diff_res.additions if diff_res is not None else None,
                    deletions=diff_res.deletions if diff_res is not None else None,
                )

        atomic_write_bytes(
            target,
            new_bytes,
            existing_mode=existing_mode,
            display_path=display_path,
            cancel_event=cancel_event,
        )

    verb = "Updated" if existed else "Created"
    return f"{verb} {display_path} ({len(new_bytes)} bytes).", change


def _normalize_lf_with_map(text: str) -> tuple[str, list[int] | None, str]:
    """Normalize CRLF/CR to LF and return ``(norm_text, norm_to_orig_offsets, first_eol)``.

    When ``text`` contains no ``\\r``, returns ``(text, None, "\\n")`` to avoid per-char allocation.
    """
    if "\r" not in text:
        return text, None, "\n"
    chars: list[str] = []
    mapping: list[int] = []
    first_eol: str | None = None
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch == "\r":
            mapping.append(i)
            chars.append("\n")
            if i + 1 < length and text[i + 1] == "\n":
                if first_eol is None:
                    first_eol = "\r\n"
                i += 2
            else:
                if first_eol is None:
                    first_eol = "\r"
                i += 1
        else:
            if ch == "\n" and first_eol is None:
                first_eol = "\n"
            mapping.append(i)
            chars.append(ch)
            i += 1
    mapping.append(length)
    return "".join(chars), mapping, first_eol or "\n"


def _normalize_lf_plain(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _first_eol_in(segment: str, fallback: str) -> str:
    i = 0
    length = len(segment)
    while i < length:
        ch = segment[i]
        if ch == "\r":
            return "\r\n" if i + 1 < length and segment[i + 1] == "\n" else "\r"
        if ch == "\n":
            return "\n"
        i += 1
    return fallback


def edit_file_sync(
    workspace: Path,
    path: str,
    edits: list[FileEdit],
    *,
    max_file_bytes: int,
    max_output_bytes: int,
    max_diff_bytes: int,
    need_change: bool,
    cancel_event: threading.Event | None = None,
) -> tuple[str, FileChange | None]:
    """Apply exact non-overlapping edits atomically to the real target file."""
    check_cancelled(cancel_event)
    _, target = resolve_content_target(workspace, path, must_exist=True)
    display_path = format_display_path(workspace, target)

    with acquire_path_locks([target], cancel_event=cancel_event):
        check_cancelled(cancel_event)
        before_bytes, st = read_bounded_bytes(
            target, display_path, max_file_bytes, cancel_event=cancel_event
        )
        existing_mode = stat.S_IMODE(st.st_mode)
        orig_text, encoding, bom = decode_strict_text(before_bytes, display_path)
        norm_text, norm_to_orig, file_eol = _normalize_lf_with_map(orig_text)

        planned: list[tuple[int, int, str, int]] = []
        total_replacements = 0
        for edit_idx, edit in enumerate(edits, start=1):
            check_cancelled(cancel_event)
            needle = _normalize_lf_plain(edit.old_text)
            if not edit.replace_all:
                first = norm_text.find(needle)
                if first < 0:
                    raise ValueError(
                        f"Edit #{edit_idx} failed: old_text was not found in {display_path}. "
                        "Read the file and pass exact text without line number labels. No edits were applied."
                    )
                second = norm_text.find(needle, first + 1)
                if second >= 0:
                    raise ValueError(
                        f"Edit #{edit_idx} failed: old_text matches multiple times (including possible overlaps) "
                        f"in {display_path}. Include more surrounding context or set replace_all=True. No edits were applied."
                    )
                norm_matches = [(first, first + len(needle))]
            else:
                norm_matches = []
                cursor = 0
                while (found := norm_text.find(needle, cursor)) >= 0:
                    norm_matches.append((found, found + len(needle)))
                    cursor = found + len(needle)
                if not norm_matches:
                    raise ValueError(
                        f"Edit #{edit_idx} failed: old_text was not found in {display_path}. "
                        "Read the file and pass exact text without line number labels. No edits were applied."
                    )

            is_exact_noop = edit.old_text == edit.new_text
            norm_new = _normalize_lf_plain(edit.new_text)
            for ns, ne in norm_matches:
                os_idx = ns if norm_to_orig is None else norm_to_orig[ns]
                oe_idx = ne if norm_to_orig is None else norm_to_orig[ne]
                if is_exact_noop:
                    replacement = orig_text[os_idx:oe_idx]
                else:
                    span_eol = _first_eol_in(orig_text[os_idx:oe_idx], file_eol)
                    replacement = (
                        norm_new
                        if span_eol == "\n"
                        else norm_new.replace("\n", span_eol)
                    )
                planned.append((os_idx, oe_idx, replacement, edit_idx))
                total_replacements += 1

        planned.sort(key=lambda item: (item[0], item[1]))
        for left, right in itertools.pairwise(planned):
            if left[1] > right[0]:
                raise ValueError(
                    f"Edit #{left[3]} and Edit #{right[3]} overlap in {display_path}. "
                    "Combine overlapping edits into a single replacement. No edits were applied."
                )

        effective_spans: list[AppliedSpan] = []
        pieces: list[str] = []
        cursor = 0
        for start, end, replacement, _ in planned:
            pieces.append(orig_text[cursor:start])
            pieces.append(replacement)
            if orig_text[start:end] != replacement:
                effective_spans.append(AppliedSpan(start, end, replacement))
            cursor = end
        pieces.append(orig_text[cursor:])
        after_text = "".join(pieces)

        if not effective_spans or after_text == orig_text:
            return (
                (
                    f"No changes applied to {display_path} ({len(edits)} edit(s), "
                    f"{total_replacements} match(es), resulting content unchanged)."
                ),
                None,
            )

        after_bytes = encode_with_bom(after_text, encoding, bom)
        if len(after_bytes) > max_file_bytes:
            raise ValueError(
                f"Edited file size ({len(after_bytes)} bytes) exceeds max_file_bytes ({max_file_bytes} bytes). "
                "No edits were applied."
            )

        # Prepare bounded LLM diff and optional independent UI diff before committing.
        summary = (
            f"Edited {display_path}: applied {len(edits)} edit(s) "
            f"({len(effective_spans)} effective replacement(s), {len(after_bytes)} bytes)."
        )
        llm_diff_budget = max(0, max_output_bytes - len(summary.encode("utf-8")) - 96)
        llm_diff = build_edit_diff(
            orig_text,
            effective_spans,
            display_path,
            max_bytes=llm_diff_budget,
        )

        change: FileChange | None = None
        if need_change:
            ui_diff = build_edit_diff(
                orig_text,
                effective_spans,
                str(target),
                max_bytes=max_diff_bytes,
            )
            change = FileChange(
                operation="modify",
                path=str(target),
                is_directory=False,
                diff=ui_diff.diff,
                diff_truncated=ui_diff.truncated,
                additions=ui_diff.additions,
                deletions=ui_diff.deletions,
            )

        atomic_write_bytes(
            target,
            after_bytes,
            existing_mode=existing_mode,
            expected_before=before_bytes,
            display_path=display_path,
            max_recheck_bytes=max_file_bytes,
            cancel_event=cancel_event,
        )

    lines = [summary]
    if llm_diff.diff:
        lines.append(llm_diff.diff.rstrip("\n"))
    if llm_diff.truncated:
        lines.append("[Diff truncated to output byte budget.]")
    result = "\n".join(lines)
    if len(result.encode("utf-8")) > max_output_bytes:
        result, _ = truncate_utf8_chars(result, max_output_bytes)
    return result, change
