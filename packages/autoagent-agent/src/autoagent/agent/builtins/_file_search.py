"""One bounded directory walk and the V2-based content search."""

import os
import re
from collections import deque
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event

import regex as regex_lib
from pathspec import GitIgnoreSpec
from pathspec.pattern import RegexPattern

from ._file_content import _image_type
from ._file_io import (
    DISPLAY,
    Scan,
    ScanLimit,
    bounded_text,
    kind,
    read_line,
    scan_file,
    show_path,
    text_stream,
)


class _Results:
    """Keep rendered rows and a few representative diagnostics within the budget."""

    def __init__(self, budget: int) -> None:
        self.budget = budget
        self.rows: list[str] = []
        self.size = 0
        self.issues: dict[str, str] = {}

    def add(self, row: str) -> None:
        length = len(row.encode()) + 1
        if self.size + length > self.budget:
            raise ScanLimit("output byte budget reached")
        self.rows.append(row)
        self.size += length

    def warn(self, reason: str, path: Path | None = None) -> None:
        self.issues.setdefault(reason, "" if path is None else f" ({show_path(path)})")

    def finish(self, complete: str) -> str:
        while True:
            detail = "; ".join(reason + path for reason, path in self.issues.items())
            status = f"Incomplete: {detail}." if detail else complete
            if len(status.encode()) > self.budget:
                status = (
                    "Incomplete: " + "; ".join(self.issues) + "."
                    if self.issues
                    else complete
                )
                if self.issues and len(status.encode()) > self.budget:
                    status = "Incomplete scan."
            if self.size + len(status.encode()) <= self.budget:
                return "".join(row + "\n" for row in self.rows) + status
            if not self.rows:
                return bounded_text(status, self.budget)
            self.warn("output byte budget reached")
            self.size -= len(self.rows.pop().encode()) + 1


def _pattern(pattern: str) -> tuple[str, ...]:
    if not pattern or pattern.startswith("/") or "\x00" in pattern:
        raise ValueError("Give a nonempty POSIX glob relative to the search root.")
    parts: list[str] = []
    for part in pattern.split("/"):
        if part in {"", "."} or (part == "**" and parts and parts[-1] == "**"):
            continue
        parts.append(part)
    return tuple(parts)


def _glob_match(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    # V2 uses fnmatchcase; apply it to individual segments so '*' cannot cross '/'.
    if sum(segment != "**" for segment in pattern) > len(parts):
        return False
    positions = {0}
    for segment in pattern:
        if segment == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                index + 1
                for index in positions
                if index < len(parts) and fnmatchcase(parts[index], segment)
            }
            if not positions:
                return False
    return len(parts) in positions


def _ignore_spec(
    directory: Path, scan: Scan, results: _Results
) -> GitIgnoreSpec | None:
    ignore = directory / ".gitignore"
    try:
        if kind(ignore.lstat()) != "file":
            return None
        with scan_file(ignore, scan) as raw, text_stream(raw) as stream:

            def lines() -> Iterator[str]:
                for line in stream:
                    scan.time_left()
                    if "\x00" in line:
                        raise ValueError("Binary .gitignore")
                    yield line

            return GitIgnoreSpec.from_lines(lines())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        results.warn("could not read .gitignore", ignore)
        return None


def _explicit_root_spec(spec: GitIgnoreSpec, name: str) -> GitIgnoreSpec:
    """Let directory exclusions match again only below the explicit root."""
    patterns = list(spec.patterns)
    changed = False
    for index, pattern in enumerate(patterns):
        if pattern.include is not True or (match := pattern.match_file(name)) is None:
            continue
        regex = pattern.regex
        if regex is None or not (
            match.match.groupdict().get("ps_d") or regex.pattern.endswith("/")
        ):
            continue
        # pathspec ends directory and subtree matches at the matched slash, with
        # or without ps_d (for example build/ vs build/**). Keep rule precedence
        # and let this same rule match a deeper directory or file.
        beyond_root = rf"(?<=[\s\S]{{{len(name) + 1}}})"
        patterns[index] = RegexPattern(
            re.compile(f"(?:{regex.pattern}){beyond_root}", regex.flags), include=True
        )
        changed = True
    return GitIgnoreSpec(patterns) if changed else spec


def _entries(
    root: Path,
    workspace: Path,
    ignored_dirs: frozenset[str] | None,
    scan: Scan,
    results: _Results,
) -> Iterator[tuple[Path, tuple[str, ...], str, os.stat_result]]:
    # V2's inherited, base-relative pathspec rules and depth-first scandir.
    # Keep only one open iterator per depth and close them on an early stop.
    rules: list[tuple[Path, GitIgnoreSpec]] = []
    stack: list[tuple[os.ScandirIterator[str], Path, int]] = []

    def enter(directory: Path) -> None:
        scan.time_left()
        count = len(rules)
        if (
            ignored_dirs is not None
            and (spec := _ignore_spec(directory, scan, results)) is not None
        ):
            rules.append((directory, spec))
        try:
            stack.append((os.scandir(directory), directory, count))
        except OSError:
            del rules[count:]
            if directory == root:
                raise
            results.warn("could not read directory", directory)

    if ignored_dirs is not None:
        for parent in reversed(root.parents):
            if (
                parent.is_relative_to(workspace)
                and (spec := _ignore_spec(parent, scan, results)) is not None
            ):
                name = root.relative_to(parent).as_posix() + "/"
                rules.append((parent, _explicit_root_spec(spec, name)))
    enter(root)
    try:
        while stack:
            items, directory, count = stack[-1]
            try:
                item = next(items)
            except StopIteration:
                stack.pop()
                items.close()
                del rules[count:]
                continue
            except OSError:
                stack.pop()
                items.close()
                del rules[count:]
                results.warn("directory scan failed", directory)
                continue
            scan.entry()
            path = directory / item.name
            try:
                info = item.stat(follow_symlinks=False)
            except OSError:
                results.warn("could not inspect entry", path)
                continue
            entry_kind = kind(info)
            is_dir = entry_kind == "directory"
            if ignored_dirs is not None:
                if is_dir and item.name in ignored_dirs:
                    continue
                ignored = False
                for base, spec in rules:
                    name = path.relative_to(base).as_posix() + ("/" if is_dir else "")
                    matched = spec.check_file(name)
                    if matched.include is not None:
                        ignored = matched.include
                if ignored:
                    continue
            yield path, path.relative_to(root).parts, entry_kind, info
            if ignored_dirs is not None and is_dir:
                enter(path)
    finally:
        for items, _, _ in reversed(stack):
            items.close()


def discover(
    root: Path,
    workspace: Path,
    ignored_dirs: frozenset[str] | None,
    pattern: str | None,
    limit: int,
    budget: int,
    cancel: Event,
) -> str:
    parts = _pattern(pattern) if pattern is not None else None
    results = _Results(budget)
    scan = Scan(cancel, timed=True)
    entries = _entries(root, workspace, ignored_dirs, scan, results)
    try:
        for path, relative, entry_kind, info in entries:
            if parts is not None and (
                not _glob_match(relative, parts)
                or (pattern.endswith("/") and entry_kind != "directory")
            ):
                continue
            if len(results.rows) == limit:
                raise ScanLimit("result limit reached")
            size = f", {info.st_size} bytes" if entry_kind == "file" else ""
            results.add(f"{show_path(path)} [{entry_kind}{size}]")
    except ScanLimit as exc:
        results.warn(str(exc))
    finally:
        entries.close()
    return results.finish("End of listing." if results.rows else "No entries matched.")


def grep(
    root: Path,
    workspace: Path,
    ignored_dirs: frozenset[str],
    pattern: str,
    include: str | list[str] | None,
    use_regex: bool,
    ignore_case: bool,
    context: int,
    limit: int,
    budget: int,
    cancel: Event,
) -> str:
    search = None
    if use_regex or ignore_case:
        try:
            search = regex_lib.compile(
                pattern if use_regex else regex_lib.escape(pattern),
                regex_lib.IGNORECASE | regex_lib.FULLCASE if ignore_case else 0,
            )
        except regex_lib.error as exc:
            raise ValueError(
                f"Invalid regex; correct the pattern or use regex=false: {exc}"
            ) from exc
    includes = None
    if include is not None:
        includes = [
            (item, _pattern(item))
            for item in ([include] if isinstance(include, str) else include)
        ]
    results = _Results(budget)
    scan = Scan(cancel, timed=True)
    info = root.stat()
    single_file = kind(info) == "file"
    if not single_file and kind(info) != "directory":
        raise ValueError("Grep requires a regular file or a directory.")
    entries = (
        iter(((root, (root.name,), "file", info),))
        if single_file
        else _entries(root, workspace, ignored_dirs, scan, results)
    )
    matches = 0
    try:
        for path, relative, entry_kind, _ in entries:
            if entry_kind != "file":
                if entry_kind == "unsupported reparse point":
                    results.warn("unsupported reparse point", path)
                continue
            if includes is not None and not any(
                _glob_match(relative if "/" in raw else relative[-1:], compiled)
                for raw, compiled in includes
            ):
                continue
            before: deque[tuple[int, str]] = deque()
            buffered_size = 0
            dropped_through = 0
            show_after = 0
            try:
                with scan_file(path, scan) as raw, text_stream(raw) as stream:
                    prefix = raw.peek(12)
                    if _image_type(prefix) or prefix.startswith(
                        (b"%PDF-", b"PK\x03\x04")
                    ):
                        results.warn("binary or unsupported media", path)
                        continue
                    number = 0
                    label = show_path(path)
                    while (line := read_line(stream, 1024 * 1024)) is not None:
                        number += 1
                        text, oversized = line
                        remaining = scan.time_left()
                        match_start = -1
                        if oversized:
                            results.warn("line too long to match completely", path)
                        else:
                            try:
                                if search is None:
                                    match_start = text.find(pattern)
                                elif (
                                    match := search.search(
                                        text, timeout=min(5, remaining)
                                    )
                                ) is not None:
                                    match_start = match.start()
                            except TimeoutError:
                                results.warn(
                                    "regex timed out; simplify the pattern", path
                                )
                        if match_start < 0:
                            if not context:
                                continue
                            row = f"{label}-{number}- {text[:DISPLAY]}{' [line truncated]' if oversized or len(text) > DISPLAY else ''}"
                            if number <= show_after:
                                results.add(row)
                            else:
                                before.append((number, row))
                                buffered_size += len(row.encode()) + 1
                                while before and (
                                    len(before) > context or buffered_size > budget
                                ):
                                    old_number, old_row = before.popleft()
                                    buffered_size -= len(old_row.encode()) + 1
                                    if old_number > number - context:
                                        dropped_through = old_number
                            continue
                        if matches == limit:
                            raise ScanLimit("match limit reached")
                        start = (
                            match_start - DISPLAY // 2 if match_start >= DISPLAY else 0
                        )
                        end = start + DISPLAY
                        prefix = "[line truncated] " if start else ""
                        suffix = " [line truncated]" if end < len(text) else ""
                        row = f"{label}:{number}: {prefix}{text[start:end]}{suffix}"
                        if dropped_through >= max(1, number - context):
                            results.warn("preceding context exceeded output budget")
                        for previous, prior in before:
                            if previous >= number - context:
                                results.add(prior)
                        before.clear()
                        buffered_size = 0
                        results.add(row)
                        matches += 1
                        show_after = number + context
                        if matches == limit and not context:
                            raise ScanLimit("match limit reached")
                        if matches == limit and context:
                            # Keep context for the last match without admitting more matches.
                            for next_number in range(number + 1, show_after + 1):
                                tail = read_line(stream, DISPLAY)
                                if tail is None:
                                    break
                                tail_text, cut = tail
                                results.add(
                                    f"{label}-{next_number}- {tail_text}{' [line truncated]' if cut else ''}"
                                )
                            raise ScanLimit("match limit reached")
            except (OSError, ValueError):
                results.warn(
                    "could not read complete text (binary, encoding, or I/O)", path
                )
    except ScanLimit as exc:
        results.warn(str(exc))
    finally:
        if not single_file:
            entries.close()
    return results.finish(
        f"{matches} matching lines." if matches else "No matching lines."
    )
