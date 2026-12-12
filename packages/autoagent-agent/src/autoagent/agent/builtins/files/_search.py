"""Discovery and search operations: list_directory, glob, and grep."""

import os
import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import regex as regex_lib
from pathspec import GitIgnoreSpec

from autoagent.agent.builtins.files._common import (
    abbreviate_preview,
    check_cancelled,
    decode_strict_text,
    enforce_output_budget,
    format_display_path,
    is_link_entry,
    is_link_path,
    iter_stream_text_lines,
    open_regular_file_read,
    read_bounded_bytes,
    resolve_entry_path,
    truncate_utf8_chars,
)
from autoagent.agent.builtins.files.models import (
    DEFAULT_MAX_GREP_LINE_CHARS,
    DEFAULT_MAX_LINE_CHARS,
)

_MAX_DIAGNOSTIC_SAMPLES = 10
_MAX_GITIGNORE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class _CharClass:
    """Single-character POSIX glob bracket expression (case-sensitive)."""

    negated: bool
    chars: frozenset[str]
    ranges: tuple[tuple[str, str], ...]

    def matches(self, ch: str) -> bool:
        if ch == "/":
            return False
        hit = ch in self.chars or any(lo <= ch <= hi for lo, hi in self.ranges)
        return not hit if self.negated else hit


@dataclass(frozen=True)
class _SegmentMatcher:
    """Non-backtracking O(P*S) case-sensitive POSIX glob matcher for one path segment."""

    tokens: tuple[tuple[str, Any], ...]

    @classmethod
    def compile(cls, segment: str) -> "_SegmentMatcher":
        tokens: list[tuple[str, Any]] = []
        i = 0
        n = len(segment)
        while i < n:
            ch = segment[i]
            if ch == "*":
                if not tokens or tokens[-1][0] != "*":
                    tokens.append(("*", None))
                i += 1
            elif ch == "?":
                tokens.append(("?", None))
                i += 1
            elif ch == "[":
                j = i + 1
                negated = False
                if j < n and segment[j] in ("!", "^"):
                    negated = True
                    j += 1
                start_body = j
                if j < n and segment[j] == "]":
                    j += 1
                while j < n and segment[j] != "]":
                    j += 1
                if j >= n:
                    tokens.append(("lit", ch))
                    i += 1
                else:
                    body = segment[start_body:j]
                    chars: set[str] = set()
                    ranges: list[tuple[str, str]] = []
                    k = 0
                    m = len(body)
                    while k < m:
                        if k + 2 < m and body[k + 1] == "-":
                            lo, hi = body[k], body[k + 2]
                            if lo <= hi:
                                ranges.append((lo, hi))
                            k += 3
                        else:
                            chars.add(body[k])
                            k += 1
                    tokens.append(
                        ("cls", _CharClass(negated, frozenset(chars), tuple(ranges)))
                    )
                    i = j + 1
            else:
                tokens.append(("lit", ch))
                i += 1
        return cls(tokens=tuple(tokens))

    def matches(self, name: str) -> bool:
        """Exact full-segment match using iterative two-pointer scan (no regex backtracking)."""
        tokens = self.tokens
        t_len = len(tokens)
        n_len = len(name)
        ti = 0
        ni = 0
        star_ti = -1
        star_ni = 0
        while ni < n_len:
            if ti < t_len and tokens[ti][0] == "*":
                star_ti = ti
                star_ni = ni
                ti += 1
            elif ti < t_len and _segment_token_matches(tokens[ti], name[ni]):
                ti += 1
                ni += 1
            elif star_ti != -1:
                star_ni += 1
                ni = star_ni
                ti = star_ti + 1
            else:
                return False
        while ti < t_len and tokens[ti][0] == "*":
            ti += 1
        return ti == t_len


def _segment_token_matches(token: tuple[str, Any], ch: str) -> bool:
    kind, payload = token
    if kind == "?":
        return ch != "/"
    if kind == "lit":
        return ch == payload
    return bool(payload.matches(ch))


@dataclass(frozen=True)
class _GlobMatcher:
    """Case-sensitive POSIX path glob matcher with ``**`` support and prefix pruning."""

    segments: tuple[str, ...]
    matchers: tuple[_SegmentMatcher | None, ...]

    @classmethod
    def compile(cls, pattern: str) -> "_GlobMatcher":
        if not isinstance(pattern, str) or not pattern or "\x00" in pattern:
            raise ValueError(
                "Glob pattern must be a non-empty string without NUL bytes."
            )
        if "\\" in pattern:
            raise ValueError(
                "Glob pattern must use POSIX '/' separators, not backslashes."
            )
        if pattern.startswith("/") or (
            len(pattern) >= 2 and pattern[1] == ":" and pattern[0].isalpha()
        ):
            raise ValueError(
                "Glob pattern must be relative to path; pass external roots via the path parameter."
            )
        raw_parts = [p for p in pattern.split("/") if p not in ("", ".")]
        if not raw_parts:
            raise ValueError(f"Invalid glob pattern: {pattern!r}")
        if any(part == ".." for part in raw_parts):
            raise ValueError(
                "Glob pattern cannot contain '..' segments; pass parent directories via path."
            )
        # Collapse consecutive '**' segments.
        collapsed: list[str] = []
        for part in raw_parts:
            if part == "**" and collapsed and collapsed[-1] == "**":
                continue
            collapsed.append(part)
        matchers = tuple(
            None if part == "**" else _SegmentMatcher.compile(part)
            for part in collapsed
        )
        return cls(segments=tuple(collapsed), matchers=matchers)

    def matches(self, parts: tuple[str, ...]) -> bool:
        """Return True if relative path segments ``parts`` match the glob pattern."""
        p_len = len(self.segments)
        s_len = len(parts)
        dp = [False] * (s_len + 1)
        dp[0] = True
        for pi in range(p_len):
            seg = self.segments[pi]
            seg_matcher = self.matchers[pi]
            new_dp = [False] * (s_len + 1)
            if seg == "**":
                seen = False
                for si in range(s_len + 1):
                    if dp[si]:
                        seen = True
                    new_dp[si] = seen
            else:
                assert seg_matcher is not None
                for si in range(s_len):
                    if dp[si] and seg_matcher.matches(parts[si]):
                        new_dp[si + 1] = True
            dp = new_dp
        return dp[s_len]

    def can_match_descendant(self, dir_parts: tuple[str, ...]) -> bool:
        """Return True if any path strictly below ``dir_parts`` could match this pattern."""
        p_len = len(self.segments)
        dp = [False] * (p_len + 1)
        dp[0] = True
        for pi in range(p_len):
            if dp[pi] and self.segments[pi] == "**":
                dp[pi + 1] = True

        for seg_name in dir_parts:
            next_dp = [False] * (p_len + 1)
            for pi in range(p_len):
                if not dp[pi]:
                    continue
                if self.segments[pi] == "**":
                    next_dp[pi] = True
                    next_dp[pi + 1] = True
                else:
                    seg_matcher = self.matchers[pi]
                    assert seg_matcher is not None
                    if seg_matcher.matches(seg_name):
                        next_dp[pi + 1] = True
            for pi in range(p_len):
                if next_dp[pi] and self.segments[pi] == "**":
                    next_dp[pi + 1] = True
            dp = next_dp

        return any(dp[pi] for pi in range(p_len))


@dataclass
class _TraversalState:
    entries_checked: int = 0
    stop_reason: str | None = None
    diagnostics: list[str] = field(default_factory=list)
    skipped_count: int = 0

    def note_diagnostic(self, message: str) -> None:
        self.skipped_count += 1
        if len(self.diagnostics) < _MAX_DIAGNOSTIC_SAMPLES:
            self.diagnostics.append(message)


def _resolve_directory_root(workspace: Path, raw_path: str) -> tuple[Path, str]:
    entry = resolve_entry_path(workspace, raw_path)
    try:
        target = entry.resolve(strict=True)
    except FileNotFoundError:
        if is_link_path(entry):
            raise FileNotFoundError(
                f"Dangling symlink: {format_display_path(workspace, entry)}"
            ) from None
        raise FileNotFoundError(
            f"Directory not found: {format_display_path(workspace, entry)}"
        ) from None
    if not target.is_dir():
        raise NotADirectoryError(
            f"Path is not a directory: {format_display_path(workspace, entry)}"
        )
    return target, format_display_path(workspace, entry)


def _load_gitignore(
    directory: Path,
    workspace: Path,
    state: _TraversalState,
    bytes_counter: list[int],
    max_scan_bytes: int,
    cancel_event: threading.Event | None,
) -> GitIgnoreSpec | None:
    ignore_path = directory / ".gitignore"
    try:
        st = os.lstat(ignore_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        state.note_diagnostic(
            f"{format_display_path(workspace, ignore_path)}: unreadable ({exc.strerror or exc})"
        )
        return None

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None

    remaining = max_scan_bytes - bytes_counter[0]
    if remaining <= 0:
        state.stop_reason = "scan_bytes"
        return None
    cap = min(_MAX_GITIGNORE_BYTES, remaining)
    display = format_display_path(workspace, ignore_path)
    try:
        raw, _ = read_bounded_bytes(
            ignore_path, display, cap, cancel_event=cancel_event
        )
        bytes_counter[0] += len(raw)
        text, _, _ = decode_strict_text(raw, display)
        return GitIgnoreSpec.from_lines(text.splitlines())
    except (OSError, ValueError) as exc:
        state.note_diagnostic(f"{display}: failed to read/parse .gitignore ({exc})")
        return None


def _strip_explicit_root_blocks(
    base: Path, spec: GitIgnoreSpec, search_root: Path
) -> GitIgnoreSpec:
    """Remove only ancestor patterns that directly ignore ``search_root`` or an ancestor."""
    rel_parts = search_root.relative_to(base).parts
    if not rel_parts:
        return spec
    current_spec = spec
    prefix_parts: list[str] = []
    for part in rel_parts:
        prefix_parts.append(part)
        candidate = "/".join(prefix_parts) + "/"
        while True:
            res = current_spec.check_file(candidate)
            if res.include is True and res.index is not None:
                patterns = [
                    pat
                    for idx, pat in enumerate(current_spec.patterns)
                    if idx != res.index
                ]
                current_spec = GitIgnoreSpec(patterns)
            else:
                break
    return current_spec


def _collect_inherited_gitignores(
    workspace: Path,
    search_root: Path,
    state: _TraversalState,
    bytes_counter: list[int],
    max_scan_bytes: int,
    cancel_event: threading.Event | None,
) -> list[tuple[Path, GitIgnoreSpec]]:
    if not search_root.is_relative_to(workspace) or search_root == workspace:
        return []
    ancestors: list[Path] = []
    cur = search_root.parent
    while True:
        ancestors.append(cur)
        if cur == workspace or cur == cur.parent:
            break
        cur = cur.parent
    ancestors.reverse()

    inherited: list[tuple[Path, GitIgnoreSpec]] = []
    for ancestor in ancestors:
        spec = _load_gitignore(
            ancestor, workspace, state, bytes_counter, max_scan_bytes, cancel_event
        )
        if state.stop_reason is not None:
            break
        if spec is not None:
            adjusted = _strip_explicit_root_blocks(ancestor, spec, search_root)
            if adjusted.patterns:
                inherited.append((ancestor, adjusted))
    return inherited


def _is_gitignored(
    item: Path, is_dir: bool, rules: list[tuple[Path, GitIgnoreSpec]]
) -> bool:
    ignored = False
    for base, spec in rules:
        rel = item.relative_to(base).as_posix()
        check_target = f"{rel}/" if is_dir else rel
        res = spec.check_file(check_target)
        if res.include is not None:
            ignored = res.include
    return ignored


@dataclass(frozen=True)
class _WalkItem:
    path: Path
    rel_parts: tuple[str, ...]
    kind: str  # "file" | "directory" | "symlink" | "other"


def _iter_tree(
    workspace: Path,
    search_root: Path,
    *,
    ignore_directories: frozenset[str],
    max_entries: int,
    max_scan_bytes: int,
    deadline: float,
    state: _TraversalState,
    bytes_counter: list[int],
    can_descend: Callable[[tuple[str, ...]], bool] | None = None,
    cancel_event: threading.Event | None = None,
) -> Iterator[_WalkItem]:
    """Lazily traverse ``search_root`` honoring .gitignore, ignore_directories, and budgets."""
    inherited = _collect_inherited_gitignores(
        workspace, search_root, state, bytes_counter, max_scan_bytes, cancel_event
    )
    if state.stop_reason is not None:
        return

    def visit(
        directory: Path,
        rel_parts: tuple[str, ...],
        parent_rules: list[tuple[Path, GitIgnoreSpec]],
    ) -> Iterator[_WalkItem]:
        check_cancelled(cancel_event)
        if state.stop_reason is not None:
            return
        if time.monotonic() >= deadline:
            state.stop_reason = "timeout"
            return

        rules = list(parent_rules)
        local_spec = _load_gitignore(
            directory, workspace, state, bytes_counter, max_scan_bytes, cancel_event
        )
        if state.stop_reason is not None:
            return
        if local_spec is not None:
            rules.append((directory, local_spec))

        try:
            with os.scandir(directory) as scan:
                # Read directory entries lazily in small sorted-ish batches? Actually reading
                # entries directly per directory with budget checks keeps memory bounded per dir.
                subdirs: list[tuple[Path, tuple[str, ...]]] = []
                for entry in scan:
                    check_cancelled(cancel_event)
                    if time.monotonic() >= deadline:
                        state.stop_reason = "timeout"
                        return
                    if state.entries_checked >= max_entries:
                        state.stop_reason = "max_entries"
                        return
                    state.entries_checked += 1

                    name = entry.name
                    item_path = directory / name
                    item_parts = (*rel_parts, name)

                    is_link = is_link_entry(entry)
                    is_dir = False if is_link else entry.is_dir(follow_symlinks=False)

                    if is_dir and name in ignore_directories:
                        continue
                    if _is_gitignored(item_path, is_dir, rules):
                        continue

                    if is_link:
                        kind = "symlink"
                    elif is_dir:
                        kind = "directory"
                    elif entry.is_file(follow_symlinks=False):
                        kind = "file"
                    else:
                        kind = "other"

                    yield _WalkItem(path=item_path, rel_parts=item_parts, kind=kind)

                    if state.stop_reason is not None:
                        return

                    if is_dir and (can_descend is None or can_descend(item_parts)):
                        subdirs.append((item_path, item_parts))

                for sub_path, sub_parts in subdirs:
                    yield from visit(sub_path, sub_parts, rules)
                    if state.stop_reason is not None:
                        return
        except OSError as exc:
            state.note_diagnostic(
                f"{format_display_path(workspace, directory)}: unreadable directory ({exc.strerror or exc})"
            )

    yield from visit(search_root, (), inherited)


def _fit_diagnostics(
    build_text: Callable[[list[str]], str],
    diagnostics: list[str],
    max_output_bytes: int,
    *,
    tool_name: str,
) -> str:
    """Fit text with as many diagnostic samples as budget allows, never dropping the notice."""
    for keep in range(len(diagnostics), -1, -1):
        candidate = build_text(diagnostics[:keep])
        if len(candidate.encode("utf-8")) <= max_output_bytes:
            return candidate
    raise ValueError(
        f"max_output_bytes={max_output_bytes} is too small to format a valid {tool_name} response."
    )


def list_directory_sync(
    workspace: Path,
    path: str = ".",
    *,
    limit: int = 200,
    max_output_bytes: int,
    max_entries: int,
    timeout_seconds: float,
    cancel_event: threading.Event | None = None,
) -> str:
    """List direct children of a directory lazily within entry, byte, and time budgets."""
    check_cancelled(cancel_event)
    target, display_root = _resolve_directory_root(workspace, path)
    deadline = time.monotonic() + timeout_seconds

    header = f"Directory: {display_root}\n"
    footer_reserve = 96
    body_budget = max_output_bytes - len(header.encode("utf-8")) - footer_reserve
    if body_budget <= 0:
        # Allow empty directory or small header+footer only if it truly fits later.
        body_budget = max(0, max_output_bytes - len(header.encode("utf-8")))

    lines: list[str] = []
    used_bytes = 0
    checked = 0
    stop_reason: str | None = None
    diagnostics = 0
    saw_unfitted_entry = False

    with os.scandir(target) as scan:
        for entry in scan:
            check_cancelled(cancel_event)
            if time.monotonic() >= deadline:
                stop_reason = "timeout"
                break
            if checked >= max_entries:
                stop_reason = "max_entries"
                break
            if len(lines) >= limit:
                stop_reason = "limit"
                break
            checked += 1

            is_link = is_link_entry(entry)
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                diagnostics += 1
                continue

            if is_link:
                try:
                    link_target = os.readlink(entry.path)
                    row = f"link {entry.name} -> {link_target}\n"
                except OSError:
                    row = f"link {entry.name}\n"
            elif stat.S_ISDIR(st.st_mode):
                row = f"dir  {entry.name}/\n"
            elif stat.S_ISREG(st.st_mode):
                row = f"file {entry.name} ({st.st_size} bytes)\n"
            else:
                row = f"other {entry.name}\n"

            row_bytes = len(row.encode("utf-8"))
            if used_bytes + row_bytes > body_budget:
                # Never emit a half-truncated entry path.
                saw_unfitted_entry = True
                stop_reason = "output_bytes"
                break
            lines.append(row)
            used_bytes += row_bytes

    if not lines and stop_reason is None and diagnostics == 0:
        return enforce_output_budget(
            f"Directory: {display_root} (empty)",
            max_output_bytes,
            tool_name="list_directory",
        )

    def _build_list_footer(shown: int, reason: str | None) -> str:
        if reason is not None or diagnostics > 0:
            parts = [f"Listed {shown} entry(ies) (checked {checked})"]
            if reason is not None:
                parts.append(f"truncated: {reason}")
            if diagnostics > 0:
                parts.append(f"{diagnostics} entry(ies) could not be stated")
            return "[" + "; ".join(parts) + ".]"
        return f"[Listed {shown} entry(ies).]"

    while True:
        footer = _build_list_footer(len(lines), stop_reason)
        result = header + "".join(lines) + footer
        if len(result.encode("utf-8")) <= max_output_bytes:
            if not lines and saw_unfitted_entry:
                raise ValueError(
                    f"max_output_bytes={max_output_bytes} is too small to list any entry in {display_root}."
                )
            return result
        if lines:
            lines.pop()
            saw_unfitted_entry = True
            stop_reason = "output_bytes"
            continue
        raise ValueError(
            f"max_output_bytes={max_output_bytes} is too small to format list_directory output for {display_root}."
        )


def glob_sync(
    workspace: Path,
    pattern: str,
    path: str = ".",
    *,
    limit: int = 200,
    ignore_directories: frozenset[str],
    max_output_bytes: int,
    max_entries: int,
    max_scan_bytes: int,
    timeout_seconds: float,
    cancel_event: threading.Event | None = None,
) -> str:
    """Find files, directories, and symlinks matching a POSIX glob pattern."""
    check_cancelled(cancel_event)
    matcher = _GlobMatcher.compile(pattern)
    search_root, display_root = _resolve_directory_root(workspace, path)
    deadline = time.monotonic() + timeout_seconds

    state = _TraversalState()
    bytes_counter = [0]
    pat_preview = abbreviate_preview(pattern, min(48, max(8, max_output_bytes // 4)))
    header = f"Glob {pat_preview!r} in {display_root}\n"
    footer_reserve = 140
    body_budget = max(
        0, max_output_bytes - len(header.encode("utf-8")) - footer_reserve
    )

    matched_lines: list[str] = []
    used_bytes = 0
    local_stop: str | None = None
    saw_unfitted_match = False

    walk_iter = _iter_tree(
        workspace,
        search_root,
        ignore_directories=ignore_directories,
        max_entries=max_entries,
        max_scan_bytes=max_scan_bytes,
        deadline=deadline,
        state=state,
        bytes_counter=bytes_counter,
        can_descend=matcher.can_match_descendant,
        cancel_event=cancel_event,
    )
    for item in walk_iter:
        if not matcher.matches(item.rel_parts):
            continue
        if len(matched_lines) >= limit:
            local_stop = "limit"
            break
        display = format_display_path(workspace, item.path)
        suffix = "/" if item.kind == "directory" else ""
        line = f"{display}{suffix}\n"
        line_bytes = len(line.encode("utf-8"))
        if used_bytes + line_bytes > body_budget:
            # Never emit a half-truncated path pretending to be usable.
            saw_unfitted_match = True
            local_stop = "output_bytes"
            break
        matched_lines.append(line)
        used_bytes += line_bytes

    stop_reason = local_stop or state.stop_reason
    incomplete = stop_reason is not None or state.skipped_count > 0

    if not matched_lines:
        if saw_unfitted_match:
            raise ValueError(
                f"max_output_bytes={max_output_bytes} is too small to return a matching path for glob."
            )
        if incomplete:
            notes = [f"checked {state.entries_checked} entry(ies)"]
            if stop_reason is not None:
                notes.append(f"stopped due to {stop_reason}")
            if state.skipped_count > 0:
                notes.append(f"{state.skipped_count} diagnostic warning(s)")

            def _build_zero_incomplete(diags: list[str]) -> str:
                diag_text = "\nDiagnostics: " + "; ".join(diags) if diags else ""
                return (
                    f"Glob {pat_preview!r} in {display_root}: no matches found before scan stopped "
                    f"(incomplete scan: {', '.join(notes)}).{diag_text}"
                )

            return _fit_diagnostics(
                _build_zero_incomplete,
                state.diagnostics,
                max_output_bytes,
                tool_name="glob",
            )
        return enforce_output_budget(
            f"Glob {pat_preview!r} in {display_root}: 0 matches (checked {state.entries_checked} entry(ies)).",
            max_output_bytes,
            tool_name="glob",
        )

    def _build_glob_result(
        lines_slice: list[str], reason: str | None, diags: list[str]
    ) -> str:
        summary_parts = [
            f"Returned {len(lines_slice)} match(es)",
            f"checked {state.entries_checked} entry(ies)",
        ]
        if reason is not None:
            summary_parts.append(
                f"truncated ({reason}; narrow path/pattern or adjust limit)"
            )
        if state.skipped_count > 0:
            diag_tail = f": {'; '.join(diags)}" if diags else ""
            summary_parts.append(
                f"incomplete ({state.skipped_count} skipped/unreadable{diag_tail})"
            )
        footer = "[" + "; ".join(summary_parts) + ".]"
        return header + "".join(lines_slice) + footer

    while True:
        for keep in range(len(state.diagnostics), -1, -1):
            candidate = _build_glob_result(
                matched_lines, stop_reason, state.diagnostics[:keep]
            )
            if len(candidate.encode("utf-8")) <= max_output_bytes:
                return candidate
        if len(matched_lines) > 1:
            matched_lines.pop()
            stop_reason = "output_bytes"
            continue
        raise ValueError(
            f"max_output_bytes={max_output_bytes} is too small to format glob output with full paths and summary."
        )


def _compile_include_filter(
    include: str | None,
) -> tuple[_SegmentMatcher | None, _GlobMatcher | None]:
    if include is None:
        return None, None
    if not isinstance(include, str) or not include or "\x00" in include:
        raise ValueError(
            "include pattern must be a non-empty string without NUL bytes."
        )
    if "\\" in include:
        raise ValueError("include pattern must use POSIX '/' separators.")
    if "/" not in include:
        if include == "..":
            raise ValueError("include pattern cannot be '..'.")
        return _SegmentMatcher.compile(include), None
    return None, _GlobMatcher.compile(include)


def grep_sync(
    workspace: Path,
    pattern: str,
    path: str = ".",
    *,
    include: str | None = None,
    use_regex: bool = True,
    ignore_case: bool = False,
    context: int = 0,
    limit: int = 100,
    ignore_directories: frozenset[str],
    max_output_bytes: int,
    max_entries: int,
    max_scan_bytes: int,
    timeout_seconds: float,
    regex_timeout_seconds: float,
    max_line_chars: int = DEFAULT_MAX_LINE_CHARS,
    max_grep_line_chars: int = DEFAULT_MAX_GREP_LINE_CHARS,
    cancel_event: threading.Event | None = None,
) -> str:
    """Search file contents by regex (with timeout) or literal text with optional context."""
    check_cancelled(cancel_event)
    if not pattern:
        raise ValueError("Search pattern must be non-empty.")

    compiled_regex = None
    literal_folded = ""
    if use_regex:
        flags = regex_lib.IGNORECASE | regex_lib.FULLCASE if ignore_case else 0
        try:
            compiled_regex = regex_lib.compile(pattern, flags)
        except regex_lib.error as exc:
            raise ValueError(f"Invalid regular expression {pattern!r}: {exc}") from None
    elif ignore_case:
        literal_folded = pattern.casefold()

    include_name_matcher, include_path_matcher = _compile_include_filter(include)

    entry = resolve_entry_path(workspace, path)
    try:
        resolved_root = entry.resolve(strict=True)
    except FileNotFoundError:
        if is_link_path(entry):
            raise FileNotFoundError(
                f"Dangling symlink: {format_display_path(workspace, entry)}"
            ) from None
        raise FileNotFoundError(
            f"Path not found: {format_display_path(workspace, entry)}"
        ) from None

    display_root = format_display_path(workspace, entry)
    explicit_file = not resolved_root.is_dir()

    deadline = time.monotonic() + timeout_seconds
    state = _TraversalState()
    bytes_counter = [0]
    files_scanned = 0
    overlong_lines_skipped = 0

    pat_preview = abbreviate_preview(pattern, min(48, max(8, max_output_bytes // 4)))
    header = f"Grep {pat_preview!r} in {display_root}\n"
    footer_reserve = 180
    body_budget = max(
        0, max_output_bytes - len(header.encode("utf-8")) - footer_reserve
    )

    output_lines: list[tuple[bool, str]] = []  # (is_match_line, formatted_text)
    used_bytes = 0
    match_count = 0
    local_stop: str | None = None
    regex_timeout_detail: str | None = None
    saw_unfitted_output = False

    def _append_output(text: str, *, is_match: bool) -> bool:
        nonlocal used_bytes, local_stop, saw_unfitted_output
        size = len(text.encode("utf-8"))
        if used_bytes + size > body_budget:
            if not output_lines and body_budget > 0:
                # Truncate only the matched text portion after ': ' / '- ', never the file:line prefix.
                sep_idx = text.find(": ") if is_match else text.find("- ")
                if sep_idx > 0:
                    prefix = text[: sep_idx + 2]
                    suffix = " [line truncated]\n"
                    avail = body_budget - len((prefix + suffix).encode("utf-8"))
                    if avail > 0:
                        piece, _ = truncate_utf8_chars(
                            text[sep_idx + 2 :].rstrip("\n"), avail
                        )
                        if piece:
                            row = f"{prefix}{piece}{suffix}"
                            output_lines.append((is_match, row))
                            used_bytes += len(row.encode("utf-8"))
                            local_stop = "output_bytes"
                            return False
            saw_unfitted_output = True
            local_stop = "output_bytes"
            return False
        output_lines.append((is_match, text))
        used_bytes += size
        return True

    def _format_grep_line(
        file_label: str, line_no: int, sep: str, text: str, line_truncated: bool
    ) -> str:
        if len(text) > max_line_chars:
            shown = text[:max_line_chars] + " [line truncated]"
        elif line_truncated:
            shown = text + " [line truncated]"
        else:
            shown = text
        return f"{file_label}:{line_no}{sep} {shown}\n"

    def _line_matches(line_text: str) -> bool:
        nonlocal local_stop, regex_timeout_detail
        if compiled_regex is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                local_stop = "timeout"
                return False
            per_match_timeout = min(regex_timeout_seconds, max(0.001, remaining))
            try:
                return (
                    compiled_regex.search(line_text, timeout=per_match_timeout)
                    is not None
                )
            except TimeoutError:
                local_stop = "regex_timeout"
                regex_timeout_detail = (
                    "Regex match timed out; simplify the pattern or use regex=False."
                )
                return False
        if ignore_case:
            return literal_folded in line_text.casefold()
        return pattern in line_text

    def _scan_one_file(file_path: Path, is_explicit: bool) -> None:
        nonlocal files_scanned, match_count, local_stop, overlong_lines_skipped
        file_label = format_display_path(workspace, file_path)
        try:
            stream, _ = open_regular_file_read(file_path, file_label)
        except (OSError, ValueError) as exc:
            if is_explicit:
                raise
            state.note_diagnostic(f"{file_label}: {exc}")
            return

        files_scanned += 1
        before_buf: deque[tuple[int, str, bool]] = deque(maxlen=context)
        last_emitted_line = 0
        after_remaining = 0

        try:
            with stream:
                for item in iter_stream_text_lines(
                    stream,
                    file_label,
                    max_line_chars=max_grep_line_chars,
                    max_scan_bytes=max_scan_bytes,
                    deadline=deadline,
                    cancel_event=cancel_event,
                    skip_before_line=1,
                    bytes_counter=bytes_counter,
                ):
                    if item.budget_hit is not None:
                        local_stop = item.budget_hit
                        return

                    if item.truncated:
                        overlong_lines_skipped += 1
                        state.note_diagnostic(
                            f"{file_label}:{item.number}: line exceeded {max_grep_line_chars} chars (search incomplete)"
                        )
                        if after_remaining > 0:
                            after_remaining -= 1
                        before_buf.clear()
                        continue

                    matched = _line_matches(item.text)
                    if local_stop is not None:
                        return

                    if matched:
                        if match_count >= limit:
                            local_stop = "limit"
                            return
                        # Flush non-overlapping before-context lines.
                        for ctx_no, ctx_text, ctx_trunc in before_buf:
                            if ctx_no > last_emitted_line:
                                formatted = _format_grep_line(
                                    file_label, ctx_no, "-", ctx_text, ctx_trunc
                                )
                                if not _append_output(formatted, is_match=False):
                                    return
                                last_emitted_line = ctx_no
                        before_buf.clear()

                        formatted = _format_grep_line(
                            file_label, item.number, ":", item.text, item.truncated
                        )
                        if not _append_output(formatted, is_match=True):
                            if output_lines and output_lines[-1][0]:
                                match_count += 1
                            return
                        last_emitted_line = item.number
                        match_count += 1
                        after_remaining = context
                    else:
                        if after_remaining > 0:
                            formatted = _format_grep_line(
                                file_label, item.number, "-", item.text, item.truncated
                            )
                            if not _append_output(formatted, is_match=False):
                                return
                            last_emitted_line = item.number
                            after_remaining -= 1
                        elif context > 0:
                            before_buf.append((item.number, item.text, item.truncated))
        except (OSError, ValueError) as exc:
            if is_explicit:
                raise
            state.note_diagnostic(f"{file_label}: {exc}")

    if explicit_file:
        _scan_one_file(resolved_root, is_explicit=True)
    else:
        can_descend = (
            include_path_matcher.can_match_descendant
            if include_path_matcher is not None
            else None
        )
        for item in _iter_tree(
            workspace,
            resolved_root,
            ignore_directories=ignore_directories,
            max_entries=max_entries,
            max_scan_bytes=max_scan_bytes,
            deadline=deadline,
            state=state,
            bytes_counter=bytes_counter,
            can_descend=can_descend,
            cancel_event=cancel_event,
        ):
            if item.kind != "file":
                continue
            if include_name_matcher is not None:
                if not include_name_matcher.matches(item.rel_parts[-1]):
                    continue
            elif include_path_matcher is not None and not include_path_matcher.matches(
                item.rel_parts
            ):
                continue
            _scan_one_file(item.path, is_explicit=False)
            if local_stop is not None or state.stop_reason is not None:
                break

    stop_reason = local_stop or state.stop_reason
    if stop_reason == "regex_timeout" and match_count == 0:
        raise TimeoutError(
            regex_timeout_detail
            or "Regex search timed out; simplify the pattern or use regex=False."
        )

    incomplete = (
        stop_reason is not None or state.skipped_count > 0 or overlong_lines_skipped > 0
    )

    if match_count == 0:
        if saw_unfitted_output:
            raise ValueError(
                f"max_output_bytes={max_output_bytes} is too small to return a grep match."
            )
        if incomplete:
            reasons: list[str] = []
            if stop_reason is not None:
                reasons.append(f"stopped due to {stop_reason}")
            if state.skipped_count > 0:
                reasons.append(f"{state.skipped_count} skipped/unreadable item(s)")

            def _build_grep_zero_incomplete(diags: list[str]) -> str:
                diag_text = "\nDiagnostics: " + "; ".join(diags) if diags else ""
                return (
                    f"Grep {pat_preview!r} in {display_root}: 0 matches found in scanned portion "
                    f"(incomplete scan: {', '.join(reasons)}; scanned {files_scanned} file(s), "
                    f"{bytes_counter[0]} bytes).{diag_text}"
                )

            return _fit_diagnostics(
                _build_grep_zero_incomplete,
                state.diagnostics,
                max_output_bytes,
                tool_name="grep",
            )
        return enforce_output_budget(
            (
                f"Grep {pat_preview!r} in {display_root}: 0 matches "
                f"(scanned {files_scanned} file(s), {bytes_counter[0]} bytes)."
            ),
            max_output_bytes,
            tool_name="grep",
        )

    def _build_grep_result(
        rows: list[tuple[bool, str]], reason: str | None, diags: list[str]
    ) -> str:
        shown_matches = sum(1 for is_m, _ in rows if is_m)
        summary_parts = [
            f"Matched {shown_matches} line(s)",
            f"scanned {files_scanned} file(s), {bytes_counter[0]} bytes",
        ]
        if reason is not None:
            extra = f": {regex_timeout_detail}" if regex_timeout_detail else ""
            summary_parts.append(
                f"truncated ({reason}{extra}; narrow path/include or adjust limit)"
            )
        if state.skipped_count > 0:
            diag_tail = f": {'; '.join(diags)}" if diags else ""
            summary_parts.append(
                f"incomplete ({state.skipped_count} skipped{diag_tail})"
            )
        footer = "[" + "; ".join(summary_parts) + ".]"
        return header + "".join(txt for _, txt in rows) + footer

    while True:
        for keep in range(len(state.diagnostics), -1, -1):
            candidate = _build_grep_result(
                output_lines, stop_reason, state.diagnostics[:keep]
            )
            if len(candidate.encode("utf-8")) <= max_output_bytes:
                return candidate
        if len(output_lines) > 1:
            output_lines.pop()
            stop_reason = "output_bytes"
            continue
        raise ValueError(
            f"max_output_bytes={max_output_bytes} is too small to format grep output with summary."
        )
