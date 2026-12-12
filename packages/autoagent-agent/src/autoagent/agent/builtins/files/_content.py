"""Content file operations: read_file, write_file, and edit_file."""

import base64
import itertools
import logging
import mimetypes
import os
import stat
import threading
import time
from array import array
from pathlib import Path

from autoagent.agent.builtins.files._common import (
    AppliedSpan,
    OperationCancelledError,
    acquire_path_locks,
    atomic_write_bytes,
    build_edit_diff,
    build_text_diff,
    check_cancelled,
    decode_strict_text,
    encode_with_bom,
    enforce_output_budget,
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

logger = logging.getLogger(__name__)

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
    max_output_bytes: int,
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
    header = enforce_output_budget(header, max_output_bytes, tool_name="read_file")
    encoded = base64.b64encode(data).decode("ascii")
    return [
        TextContent(text=header),
        ImageContent(data=encoded, mime_type=actual_mime),
    ]


def _format_read_footer(
    *,
    first_shown: int,
    last_shown: int,
    stop_reason: str | None,
    limit: int,
    next_offset: int | None,
    max_output_bytes: int,
    bytes_scanned: int,
    any_line_truncated: bool,
) -> str:
    if stop_reason == "line_limit":
        return (
            f"[Showing lines {first_shown}-{last_shown}; truncated at limit={limit}. "
            f"Use offset={next_offset} to continue.]"
        )
    if stop_reason == "output_bytes":
        return (
            f"[Showing lines {first_shown}-{last_shown}; truncated at output byte budget "
            f"({max_output_bytes} bytes). Use offset={next_offset} to continue.]"
        )
    if stop_reason in {"scan_bytes", "timeout"}:
        return (
            f"[Showing lines {first_shown}-{last_shown}; scan incomplete ({stop_reason} "
            f"budget reached after {bytes_scanned} bytes).]"
        )
    if any_line_truncated:
        return (
            f"[Showing lines {first_shown}-{last_shown} (end of file; one or more long "
            "lines were truncated).]"
        )
    return f"[Showing lines {first_shown}-{last_shown} (end of file).]"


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
            max_output_bytes=max_output_bytes,
            cancel_event=cancel_event,
        )

    if st.st_size == 0:
        return enforce_output_budget(
            f"File: {display_path} (empty file, 0 lines)",
            max_output_bytes,
            tool_name="read_file",
        )

    deadline = time.monotonic() + timeout_seconds
    bytes_counter = [0]
    lines_counter = [0]
    header_line = f"File: {display_path}\n"
    header_bytes_len = len(header_line.encode("utf-8"))
    # Reserve realistic space for the truncation footer so it is never chopped off.
    footer_reserve = 140
    if header_bytes_len + footer_reserve + 16 > max_output_bytes:
        # Try with tighter reserve only if we still have room for header + 1 line + footer.
        footer_reserve = min(
            footer_reserve, max(0, max_output_bytes - header_bytes_len - 16)
        )
    body_budget = max_output_bytes - header_bytes_len - footer_reserve
    if body_budget <= 0:
        raise ValueError(
            f"max_output_bytes={max_output_bytes} is too small to format read_file output for {display_path}."
        )

    rendered_lines: list[tuple[int, str]] = []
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
            # Always enforce `limit` BEFORE handling a budget_hit on the next line so
            # we never append an extra partial line beyond `limit`.
            if len(rendered_lines) >= limit:
                stop_reason = "line_limit"
                next_offset = item.number
                break

            if item.budget_hit is not None:
                if item.text:
                    label = f"{item.number}: "
                    suffix = f" [line truncated, total length unknown ({item.budget_hit} budget reached)]\n"
                    candidate = label + item.text + suffix
                    cand_bytes = len(candidate.encode("utf-8"))
                    if used_body_bytes + cand_bytes <= body_budget:
                        rendered_lines.append((item.number, candidate))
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
                        if not piece:
                            raise ValueError(
                                f"max_output_bytes={max_output_bytes} is too small to display line {item.number}."
                            )
                        rendered_lines.append((item.number, label + piece + suffix))
                        first_shown = item.number
                        last_shown = item.number
                        any_line_truncated = True
                last_seen_line = max(last_seen_line, item.number)
                stop_reason = item.budget_hit
                break

            last_seen_line = item.number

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
                    rendered_lines.append((item.number, f"{label}{piece}{trunc_note}"))
                    first_shown = item.number
                    last_shown = item.number
                    any_line_truncated = True
                    stop_reason = "output_bytes"
                    next_offset = item.number + 1
                    break
                stop_reason = "output_bytes"
                next_offset = item.number
                break

            rendered_lines.append((item.number, formatted))
            used_body_bytes += formatted_bytes
            if first_shown is None:
                first_shown = item.number
            last_shown = item.number

    if not rendered_lines:
        total_seen = max(last_seen_line, lines_counter[0])
        if stop_reason in {"scan_bytes", "timeout"}:
            return enforce_output_budget(
                (
                    f"File: {display_path}\n"
                    f"[Scan stopped before reaching offset {offset}: {stop_reason} budget reached "
                    f"after scanning {bytes_counter[0]} bytes (stopped around line {total_seen}).]"
                ),
                max_output_bytes,
                tool_name="read_file",
            )
        if total_seen == 0:
            return enforce_output_budget(
                f"File: {display_path} (empty file, 0 lines)",
                max_output_bytes,
                tool_name="read_file",
            )
        return enforce_output_budget(
            (
                f"File: {display_path}\n"
                f"[Offset {offset} is past end of file ({total_seen} lines total).]"
            ),
            max_output_bytes,
            tool_name="read_file",
        )

    assert first_shown is not None and last_shown is not None
    # Guarantee header + rendered lines + complete footer strictly fit within max_output_bytes.
    while True:
        footer = _format_read_footer(
            first_shown=first_shown,
            last_shown=last_shown,
            stop_reason=stop_reason,
            limit=limit,
            next_offset=next_offset,
            max_output_bytes=max_output_bytes,
            bytes_scanned=bytes_counter[0],
            any_line_truncated=any_line_truncated,
        )
        result = header_line + "".join(text for _, text in rendered_lines) + footer
        if len(result.encode("utf-8")) <= max_output_bytes:
            return result
        if len(rendered_lines) > 1:
            popped_no, _ = rendered_lines.pop()
            last_shown = rendered_lines[-1][0]
            stop_reason = "output_bytes"
            next_offset = popped_no
            continue
        # Only 1 rendered line left; shrink its content if possible while keeping full footer.
        only_no, only_text = rendered_lines[0]
        label = f"{only_no}: "
        trunc_note = " [line truncated due to output byte budget]\n"
        stop_reason = "output_bytes"
        next_offset = only_no + 1
        footer = _format_read_footer(
            first_shown=only_no,
            last_shown=only_no,
            stop_reason=stop_reason,
            limit=limit,
            next_offset=next_offset,
            max_output_bytes=max_output_bytes,
            bytes_scanned=bytes_counter[0],
            any_line_truncated=True,
        )
        overhead = len((header_line + label + trunc_note + footer).encode("utf-8"))
        avail = max_output_bytes - overhead
        if avail <= 0:
            raise ValueError(
                f"max_output_bytes={max_output_bytes} is too small to format read_file output for {display_path}."
            )
        body_str = only_text.removeprefix(label).rstrip("\n")
        piece, _ = truncate_utf8_chars(body_str, avail)
        if not piece:
            raise ValueError(
                f"max_output_bytes={max_output_bytes} is too small to format read_file output for {display_path}."
            )
        return header_line + label + piece + trunc_note + footer


def write_file_sync(
    workspace: Path,
    path: str,
    content: str,
    *,
    max_file_bytes: int,
    max_output_bytes: int,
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
            # Optional old-content probe for no-op detection and UI diff: never fail a legal
            # overwrite just because the old file is unreadable, binary, or oversized.
            if st.st_size <= max_file_bytes and (
                need_change or st.st_size == len(new_bytes)
            ):
                try:
                    old_bytes, _ = read_bounded_bytes(
                        target,
                        display_path,
                        max_file_bytes,
                        cancel_event=cancel_event,
                    )
                except (OSError, ValueError):
                    old_bytes = None
                if old_bytes is not None and old_bytes == new_bytes:
                    msg = enforce_output_budget(
                        f"No changes: {display_path} already has identical content ({len(new_bytes)} bytes).",
                        max_output_bytes,
                        tool_name="write_file",
                    )
                    return msg, None

        verb = "Updated" if existed else "Created"
        # Validate response fits max_output_bytes before committing filesystem side effects.
        msg = enforce_output_budget(
            f"{verb} {display_path} ({len(new_bytes)} bytes).",
            max_output_bytes,
            tool_name="write_file",
        )

        change: FileChange | None = None
        if need_change:
            diff_res = None
            try:
                if not existed:
                    diff_res = build_text_diff(
                        "",
                        content,
                        str(target),
                        max_bytes=max_diff_bytes,
                        cancel_event=cancel_event,
                    )
                elif old_bytes is not None:
                    try:
                        old_text, _, _ = decode_strict_text(old_bytes, display_path)
                    except ValueError:
                        old_text = None
                    if old_text is not None:
                        diff_res = build_text_diff(
                            old_text,
                            content,
                            str(target),
                            max_bytes=max_diff_bytes,
                            cancel_event=cancel_event,
                        )
            except OperationCancelledError:
                raise
            except Exception:
                logger.exception("Optional UI diff generation failed for write_file")
                diff_res = None

            change = FileChange(
                operation="modify" if existed else "create",
                path=str(target),
                is_directory=False,
                diff=diff_res.diff if diff_res is not None else None,
                diff_truncated=diff_res.truncated if diff_res is not None else False,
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

    return msg, change


def _normalize_lf_with_map(
    text: str, cancel_event: threading.Event | None = None
) -> tuple[str, array | None, str]:
    """Normalize CRLF/CR to LF and return ``(norm_text, norm_to_orig_offsets, first_eol)``.

    Returns ``(text, None, "\\n")`` when ``text`` contains no ``\\r``.
    Uses compact ``array('I')`` for CRLF/CR files to minimize memory overhead.
    """
    if "\r" not in text:
        return text, None, "\n"
    chars: list[str] = []
    mapping = array("I")
    first_eol: str | None = None
    i = 0
    length = len(text)
    while i < length:
        if i & 4095 == 0:
            check_cancelled(cancel_event)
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
    """Apply exact non-overlapping edits atomically with pre-allocation size budgeting."""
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
        norm_text, norm_to_orig, file_eol = _normalize_lf_with_map(
            orig_text, cancel_event=cancel_event
        )

        # Compact C arrays store match coordinates & shared replacement template IDs
        # instead of duplicating strings or Python tuples across thousands of matches.
        starts = array("I")
        ends = array("I")
        repl_ids = array("I")
        edit_ids = array("I")
        # Sentinel repl_id 0 means "keep original span verbatim (exact no-op)".
        repl_pool: list[str] = [""]
        repl_byte_lens: list[int] = [0]

        bom_len = len(bom)
        total_delta_bytes = 0
        total_replacements = 0
        has_effective_change = False

        for edit_idx, edit in enumerate(edits, start=1):
            check_cancelled(cancel_event)
            needle = _normalize_lf_plain(edit.old_text)
            is_exact_noop = edit.old_text == edit.new_text
            norm_new = _normalize_lf_plain(edit.new_text)

            # Pre-register replacement templates (at most 3 EOL variants per FileEdit).
            eol_repl_ids: dict[str, int] = {}

            def _get_repl_id(
                eol: str,
                *,
                _norm_new: str = norm_new,
                _cache: dict[str, int] = eol_repl_ids,
            ) -> int:
                rid = _cache.get(eol)
                if rid is None:
                    text_val = (
                        _norm_new if eol == "\n" else _norm_new.replace("\n", eol)
                    )
                    rid = len(repl_pool)
                    repl_pool.append(text_val)
                    repl_byte_lens.append(len(text_val.encode(encoding)))
                    _cache[eol] = rid
                return rid

            lf_only = norm_to_orig is None
            const_old_bytes = len(needle.encode(encoding)) if lf_only else -1
            const_repl_id = (
                0 if is_exact_noop else (_get_repl_id("\n") if lf_only else -1)
            )
            const_new_bytes = (
                const_old_bytes
                if is_exact_noop
                else (repl_byte_lens[const_repl_id] if lf_only else -1)
            )

            edit_new_bytes = 0
            edit_match_count = 0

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
                ns = first
                ne = first + len(needle)
                os_idx = ns if norm_to_orig is None else norm_to_orig[ns]
                oe_idx = ne if norm_to_orig is None else norm_to_orig[ne]
                if is_exact_noop:
                    rid = 0
                    old_b = (
                        const_old_bytes
                        if lf_only
                        else len(orig_text[os_idx:oe_idx].encode(encoding))
                    )
                    new_b = old_b
                elif lf_only:
                    rid = const_repl_id
                    old_b = const_old_bytes
                    new_b = const_new_bytes
                    if orig_text[os_idx:oe_idx] != repl_pool[rid]:
                        has_effective_change = True
                else:
                    orig_span = orig_text[os_idx:oe_idx]
                    rid = _get_repl_id(_first_eol_in(orig_span, file_eol))
                    old_b = len(orig_span.encode(encoding))
                    new_b = repl_byte_lens[rid]
                    if orig_span != repl_pool[rid]:
                        has_effective_change = True

                if bom_len + new_b > max_file_bytes:
                    raise ValueError(
                        f"Edit #{edit_idx} would produce a file exceeding max_file_bytes "
                        f"({max_file_bytes} bytes). No edits were applied."
                    )
                starts.append(os_idx)
                ends.append(oe_idx)
                repl_ids.append(rid)
                edit_ids.append(edit_idx)
                total_delta_bytes += new_b - old_b
                total_replacements += 1
            else:
                cursor = 0
                needle_len = len(needle)
                while (found := norm_text.find(needle, cursor)) >= 0:
                    if edit_match_count & 1023 == 0:
                        check_cancelled(cancel_event)
                    ns = found
                    ne = found + needle_len
                    cursor = ne

                    os_idx = ns if norm_to_orig is None else norm_to_orig[ns]
                    oe_idx = ne if norm_to_orig is None else norm_to_orig[ne]

                    if is_exact_noop:
                        rid = 0
                        old_b = (
                            const_old_bytes
                            if lf_only
                            else len(orig_text[os_idx:oe_idx].encode(encoding))
                        )
                        new_b = old_b
                    elif lf_only:
                        rid = const_repl_id
                        old_b = const_old_bytes
                        new_b = const_new_bytes
                        if (
                            not has_effective_change
                            and orig_text[os_idx:oe_idx] != repl_pool[rid]
                        ):
                            has_effective_change = True
                    else:
                        orig_span = orig_text[os_idx:oe_idx]
                        rid = _get_repl_id(_first_eol_in(orig_span, file_eol))
                        old_b = len(orig_span.encode(encoding))
                        new_b = repl_byte_lens[rid]
                        if not has_effective_change and orig_span != repl_pool[rid]:
                            has_effective_change = True

                    # Non-overlapping matches of a single edit guarantee final_bytes >= bom_len + edit_new_bytes.
                    edit_new_bytes += new_b
                    if bom_len + edit_new_bytes > max_file_bytes:
                        raise ValueError(
                            f"Edit #{edit_idx} would exceed max_file_bytes ({max_file_bytes} bytes) "
                            "during replace_all expansion. No edits were applied."
                        )

                    starts.append(os_idx)
                    ends.append(oe_idx)
                    repl_ids.append(rid)
                    edit_ids.append(edit_idx)
                    total_delta_bytes += new_b - old_b
                    edit_match_count += 1
                    total_replacements += 1

                if edit_match_count == 0:
                    raise ValueError(
                        f"Edit #{edit_idx} failed: old_text was not found in {display_path}. "
                        "Read the file and pass exact text without line number labels. No edits were applied."
                    )

        # Sort & verify cross-edit non-overlap when multiple edits were provided.
        match_total = len(starts)
        if len(edits) > 1:
            order = sorted(range(match_total), key=lambda i: (starts[i], ends[i]))
            for pair_idx, (li, ri) in enumerate(itertools.pairwise(order)):
                if pair_idx & 2047 == 0:
                    check_cancelled(cancel_event)
                if ends[li] > starts[ri]:
                    raise ValueError(
                        f"Edit #{edit_ids[li]} and Edit #{edit_ids[ri]} overlap in {display_path}. "
                        "Combine overlapping edits into a single replacement. No edits were applied."
                    )
        else:
            order = range(match_total)

        # Pure no-op returns immediately without allocating output buffers or touching disk.
        if not has_effective_change:
            noop_msg = enforce_output_budget(
                (
                    f"No changes applied to {display_path} ({len(edits)} edit(s), "
                    f"{total_replacements} match(es), resulting content unchanged)."
                ),
                max_output_bytes,
                tool_name="edit_file",
            )
            return noop_msg, None

        # Enforce exact final byte budget BEFORE allocating pieces/after_text/after_bytes.
        projected_bytes = len(before_bytes) + total_delta_bytes
        if projected_bytes > max_file_bytes:
            raise ValueError(
                f"Edited file size ({projected_bytes} bytes) exceeds max_file_bytes ({max_file_bytes} bytes). "
                "No edits were applied."
            )

        effective_spans: list[AppliedSpan] = []
        pieces: list[str] = []
        cursor = 0
        for step_idx, idx in enumerate(order):
            if step_idx & 1023 == 0:
                check_cancelled(cancel_event)
            start = starts[idx]
            end = ends[idx]
            rid = repl_ids[idx]
            replacement = orig_text[start:end] if rid == 0 else repl_pool[rid]
            pieces.append(orig_text[cursor:start])
            pieces.append(replacement)
            if rid != 0 and orig_text[start:end] != replacement:
                effective_spans.append(AppliedSpan(start, end, replacement))
            cursor = end
        pieces.append(orig_text[cursor:])
        after_text = "".join(pieces)

        if not effective_spans or after_text == orig_text:
            noop_msg = enforce_output_budget(
                (
                    f"No changes applied to {display_path} ({len(edits)} edit(s), "
                    f"{total_replacements} match(es), resulting content unchanged)."
                ),
                max_output_bytes,
                tool_name="edit_file",
            )
            return noop_msg, None

        after_bytes = encode_with_bom(after_text, encoding, bom)
        if len(after_bytes) > max_file_bytes:
            raise ValueError(
                f"Edited file size ({len(after_bytes)} bytes) exceeds max_file_bytes ({max_file_bytes} bytes). "
                "No edits were applied."
            )

        summary = (
            f"Edited {display_path}: applied {len(edits)} edit(s) "
            f"({len(effective_spans)} effective replacement(s), {len(after_bytes)} bytes)."
        )
        trunc_marker = "\n[Diff truncated to output byte budget.]"
        summary_bytes = len(summary.encode("utf-8"))
        if summary_bytes > max_output_bytes:
            raise ValueError(
                f"max_output_bytes={max_output_bytes} is too small to format edit_file summary for {display_path}."
            )
        llm_diff_budget = max(
            0, max_output_bytes - summary_bytes - len(trunc_marker.encode("utf-8")) - 2
        )
        llm_diff = build_edit_diff(
            orig_text,
            effective_spans,
            display_path,
            max_bytes=llm_diff_budget,
            cancel_event=cancel_event,
        )

        change: FileChange | None = None
        if need_change:
            ui_diff = None
            try:
                ui_diff = build_edit_diff(
                    orig_text,
                    effective_spans,
                    str(target),
                    max_bytes=max_diff_bytes,
                    cancel_event=cancel_event,
                )
            except OperationCancelledError:
                raise
            except Exception:
                logger.exception("Optional UI diff generation failed for edit_file")
                ui_diff = None
            change = FileChange(
                operation="modify",
                path=str(target),
                is_directory=False,
                diff=ui_diff.diff if ui_diff is not None else None,
                diff_truncated=ui_diff.truncated if ui_diff is not None else False,
                additions=ui_diff.additions if ui_diff is not None else None,
                deletions=ui_diff.deletions if ui_diff is not None else None,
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
        candidate = "\n".join(lines) + trunc_marker
        if len(candidate.encode("utf-8")) <= max_output_bytes:
            return candidate, change
        # Fall back to summary + marker if diff + marker wouldn't fit.
        return (
            enforce_output_budget(
                summary + trunc_marker,
                max_output_bytes,
                tool_name="edit_file",
                fallback=summary,
            ),
            change,
        )
    return (
        enforce_output_budget(
            "\n".join(lines), max_output_bytes, tool_name="edit_file", fallback=summary
        ),
        change,
    )
