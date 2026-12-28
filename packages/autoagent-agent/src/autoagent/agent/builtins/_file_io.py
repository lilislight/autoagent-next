"""Shared path and bounded file I/O primitives for the file tools."""

import asyncio
import codecs
import io
import json
import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock
from typing import BinaryIO

MAX_FILE = 8 * 1024 * 1024
MAX_SCAN = 64 * 1024 * 1024
DISPLAY = 2000
DEFAULT_IGNORE_DIRECTORIES = (
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
)
_LOCKS = tuple(Lock() for _ in range(64))


def check(cancel: Event) -> None:
    if cancel.is_set():
        raise asyncio.CancelledError


async def run_io[T](function: Callable[[Event], T]) -> T:
    cancel = Event()
    try:
        return await asyncio.to_thread(function, cancel)
    except asyncio.CancelledError:
        cancel.set()
        raise


@contextmanager
def resource_lock(path: Path, cancel: Event) -> Iterator[None]:
    # V2's canonical-target locking, with a fixed table and cancellable waits.
    lock = _LOCKS[hash(os.path.normcase(str(path))) % len(_LOCKS)]
    check(cancel)
    while not lock.acquire(timeout=0.05):
        check(cancel)
    try:
        check(cancel)
        yield
    finally:
        lock.release()


def kind(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    ):
        if getattr(info, "st_reparse_tag", 0) == getattr(
            stat, "IO_REPARSE_TAG_MOUNT_POINT", None
        ):
            return "junction"
        return "unsupported reparse point"
    if stat.S_ISDIR(info.st_mode):
        return "directory"
    if stat.S_ISREG(info.st_mode):
        return "file"
    return "special"


def resolve_path(path: Path, *, missing: bool = False) -> Path:
    """Resolve existing prefixes and distinguish dangling links from missing paths."""
    suffix: list[str] = []
    while True:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not missing or path.parent == path:
                raise
            suffix.append(path.name)
            path = path.parent
        else:
            if kind(info) == "unsupported reparse point":
                raise ValueError(f"Unsupported reparse point: {show_path(path)}")
            resolved = path.resolve(strict=True)
            return Path(os.path.normpath(resolved.joinpath(*reversed(suffix))))


def show_path(path: Path) -> str:
    value = str(path)
    return value if value.isprintable() else json.dumps(value)


@contextmanager
def regular_file(path: Path) -> Iterator[BinaryIO]:
    # V2 checks fstat after opening, with O_NONBLOCK where available.
    if kind(path.stat()) != "file":
        raise ValueError(f"Only regular files can be read: {show_path(path)}")
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(descriptor, "rb", buffering=0) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Only regular files can be read: {show_path(path)}")
        yield stream


def read_limited(stream: BinaryIO, path: Path, limit: int) -> bytes:
    size = os.fstat(stream.fileno()).st_size
    if size <= limit:
        data = stream.read(size + 1)
        if len(data) <= size:
            return data
        # Some files report no size, and a file can grow after fstat.
        grown = bytearray(data)
        while len(grown) <= limit:
            chunk = stream.read(min(64 * 1024, limit + 1 - len(grown)))
            if not chunk:
                return bytes(grown)
            grown.extend(chunk)
    raise ValueError(f"File exceeds the {limit}-byte limit: {show_path(path)}")


def read_bytes(path: Path, limit: int = MAX_FILE) -> bytes:
    with regular_file(path) as raw, io.BufferedReader(raw) as stream:
        return read_limited(stream, path, limit)


def encoding(data: bytes) -> tuple[str, bytes]:
    # V2 BOM detection. Keep the BOM separate for byte-exact edits.
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8", codecs.BOM_UTF8
    if data.startswith(codecs.BOM_UTF16_LE):
        return "utf-16-le", codecs.BOM_UTF16_LE
    if data.startswith(codecs.BOM_UTF16_BE):
        return "utf-16-be", codecs.BOM_UTF16_BE
    return "utf-8", b""


def decode(data: bytes) -> tuple[str, str, bytes]:
    codec, bom = encoding(data)
    try:
        result = data[len(bom) :].decode(codec)
    except UnicodeError as exc:
        raise ValueError("File is not UTF-8 or BOM-marked UTF-16 text.") from exc
    if "\x00" in result:
        raise ValueError(
            "Binary file contains NUL; use manage_files stat for metadata."
        )
    return result, codec, bom


class ScanLimit(Exception):
    """A scan reached its configured entry, byte or time budget."""


class Scan:
    def __init__(self, cancel: Event, *, timed: bool = False) -> None:
        self.cancel = cancel
        self.bytes_left = MAX_SCAN
        self.entries_left = 10_000
        self.deadline = time.monotonic() + 10 if timed else float("inf")

    def time_left(self) -> float:
        check(self.cancel)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ScanLimit("search time budget reached")
        return remaining

    def entry(self) -> None:
        self.time_left()
        if self.entries_left <= 0:
            raise ScanLimit("entry budget reached")
        self.entries_left -= 1


class _ScanIO(io.RawIOBase):
    """Limit bytes read by standard buffered text decoding."""

    def __init__(self, stream: BinaryIO, scan: Scan) -> None:
        super().__init__()
        self._stream = stream
        self._scan = scan

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._stream.fileno()

    def readinto(self, buffer: bytearray) -> int:
        self._scan.time_left()
        if self._scan.bytes_left == 0:
            if self._stream.tell() >= os.fstat(self._stream.fileno()).st_size:
                return 0
            raise ScanLimit("scan byte budget reached")
        count = self._stream.readinto(memoryview(buffer)[: self._scan.bytes_left])
        self._scan.bytes_left -= count
        return count


@contextmanager
def scan_file(path: Path, scan: Scan) -> Iterator[io.BufferedReader]:
    with (
        regular_file(path) as stream,
        io.BufferedReader(_ScanIO(stream, scan)) as buffered,
    ):
        yield buffered


def text_stream(buffered: io.BufferedReader) -> io.TextIOWrapper:
    codec, bom = encoding(buffered.peek(4))
    buffered.read(len(bom))
    return io.TextIOWrapper(buffered, encoding=codec, errors="strict", newline=None)


def read_line(stream: io.TextIOWrapper, cap: int) -> tuple[str, bool] | None:
    """Return a complete line or a prefix after draining its remaining characters."""
    piece = stream.readline(cap + 2)
    if not piece:
        return None
    line = piece.removesuffix("\n")
    if "\x00" in line:
        raise ValueError("Binary file contains NUL")
    if len(line) <= cap:
        return line, False
    prefix = line[:cap]
    while piece and not piece.endswith("\n"):
        piece = stream.readline(8192)
        if "\x00" in piece:
            raise ValueError("Binary file contains NUL")
    return prefix, True


def bounded_text(text: str, limit: int) -> str:
    if len(text.encode("utf-8")) > limit:
        raise ValueError(
            "Output byte budget is too small to show the result; increase max_output_bytes."
        )
    return text


def clip(text: str, limit: int) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
