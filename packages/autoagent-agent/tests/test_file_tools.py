"""Public built-in tool calls and observable filesystem changes."""

import asyncio
import base64
import codecs
import errno
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from queue import SimpleQueue
from threading import Event, get_ident
from typing import Any

import pytest

from autoagent.agent.builtins import (
    FileChange,
    FileEdit,
    FileTools,
    _file_content,
    _file_io,
    _file_manage,
    _file_search,
    files,
)
from autoagent.agent.models import (
    ImageContent,
    LLMRequest,
    LLMToolCall,
    LLMToolResult,
    TextContent,
)
from autoagent.agent.providers.adapters import ChatCompletionsAdapter, ResponsesAdapter
from autoagent.agent.tools import FunctionTool, ToolSet

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jX1sAAAAASUVORK5CYII="
)


async def invoke(tool: FunctionTool, **args: Any) -> LLMToolResult:
    return await tool.ainvoke(
        LLMToolCall(
            call_id="call-1", name=tool.definition.name, arguments=json.dumps(args)
        )
    )


def message(result: LLMToolResult) -> str:
    assert isinstance(result.content[0], TextContent)
    return result.content[0].text


def link(path: Path, target: Path, *, directory: bool = False) -> None:
    try:
        path.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symbolic links unavailable: {exc}")


def test_file_tools_are_stable_individual_tool_definitions(tmp_path: Path) -> None:
    api = FileTools(tmp_path)
    expected = {
        "read_file": "path offset limit",
        "write_file": "path content",
        "edit_file": "path edits",
        "list_directory": "path limit",
        "glob": "pattern path limit",
        "grep": "pattern path include regex ignore_case context limit",
        "manage_files": "operation path destination overwrite recursive",
    }
    assert api.workspace == tmp_path.resolve()
    assert [definition.name for definition in ToolSet(api).definitions] == list(
        expected
    )
    for tool in api:
        assert tool is getattr(api, tool.definition.name)
        assert set(tool.definition.parameters["properties"]) == set(
            expected[tool.definition.name].split()
        )
        assert tool.definition.parameters["additionalProperties"] is False
    assert [
        definition.name for definition in ToolSet([api.read_file, api.grep]).definitions
    ] == ["read_file", "grep"]
    assert FileEdit.model_json_schema()["additionalProperties"] is False


async def test_reads_numbered_utf8_and_utf16_and_enforces_scan_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, bom, encoding in (
        ("utf8", codecs.BOM_UTF8, "utf-8"),
        ("utf16le", codecs.BOM_UTF16_LE, "utf-16-le"),
        ("utf16be", codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        (tmp_path / name).write_bytes(bom + "α\r\nβ\rγ\n".encode(encoding))
    api = FileTools(tmp_path)
    for name in ("utf8", "utf16le", "utf16be"):
        result = await invoke(api.read_file, path=name, offset=2, limit=1)
        assert not result.is_error and "2: β\n" in message(result)
        assert "Next offset: 3" in message(result)
        last = await invoke(api.read_file, path=name, offset=3)
        assert not last.is_error and "3: γ\nEOF" in message(last)

    (tmp_path / "long").write_bytes(b"x" * (9 * 1024 * 1024) + b"\nlast")
    head = await invoke(api.read_file, path="long", limit=1)
    assert not head.is_error and "line truncated" in message(head)
    assert "Next offset: 2" in message(head)
    compact = await invoke(
        FileTools(tmp_path, max_output_bytes=240).read_file, path="long"
    )
    assert not compact.is_error and "line truncated" in message(compact)
    assert len(message(compact).encode()) <= 240 and "Next offset: 2" in message(
        compact
    )
    assert "2: last\nEOF" in message(await invoke(api.read_file, path="long", offset=2))
    monkeypatch.setattr(_file_io, "MAX_SCAN", 8192)
    capped = await invoke(api.read_file, path="long", offset=2)
    assert "Incomplete" in message(capped) and "scan byte budget" in message(capped)
    (tmp_path / "binary").write_bytes(b"visible\x00text")
    assert (await invoke(api.read_file, path="binary")).is_error
    assert (
        await invoke(FileTools(tmp_path, max_output_bytes=2).read_file, path="utf8")
    ).is_error


async def test_png_result_is_encoded_by_both_providers(tmp_path: Path) -> None:
    (tmp_path / "pixel.png").write_bytes(_PNG)
    api = FileTools(tmp_path)
    outcome = await invoke(api.read_file, path="pixel.png")
    metadata, png = outcome.content
    assert isinstance(metadata, TextContent) and "image/png" in metadata.text
    assert isinstance(png, ImageContent) and base64.b64decode(png.data) == _PNG
    text_only = LLMToolResult(
        call_id="plain", content=[TextContent(text="plain response")]
    )
    image_only = LLMToolResult(call_id="just-image", content=[png])
    request = LLMRequest(model="example", input=[outcome, text_only, image_only])
    cc = ChatCompletionsAdapter().build_request(request, stream=False).body["messages"]
    assert [item["tool_call_id"] for item in cc] == ["call-1", "plain", "just-image"]
    assert all(item["role"] == "tool" for item in cc)
    assert cc[0]["content"].startswith(metadata.text)
    assert "cannot transmit" in cc[2]["content"] and "image" in cc[2]["content"]
    assert png.data not in cc[0]["content"] and not outcome.is_error
    response = ResponsesAdapter().build_request(request, stream=False).body["input"]
    assert response[0]["output"] == [
        {"type": "input_text", "text": metadata.text},
        {
            "type": "input_image",
            "image_url": f"data:image/png;base64,{png.data}",
            "detail": "auto",
        },
    ]
    assert response[1]["output"] == "plain response"
    (tmp_path / "bad.png").write_text("not a png", encoding="utf-8")
    assert (await invoke(api.read_file, path="bad.png")).is_error


async def test_edit_is_atomic_uses_original_text_and_preserves_bom(
    tmp_path: Path,
) -> None:
    changes: list[FileChange] = []
    api = FileTools(tmp_path, on_change=changes.append)
    target = tmp_path / "data"
    before = codecs.BOM_UTF16_BE + "aaaa\r\nα\rβ".encode("utf-16-be")
    target.write_bytes(before)
    ambiguous = await invoke(
        api.edit_file, path="data", edits=[{"old_text": "aaa", "new_text": "x"}]
    )
    assert ambiguous.is_error and "ambiguous" in message(ambiguous)
    overlap = await invoke(
        api.edit_file,
        path="data",
        edits=[
            {"old_text": "aa", "new_text": "x", "replace_all": True},
            {"old_text": "a\r\n", "new_text": "y"},
        ],
    )
    assert overlap.is_error and "overlap" in message(overlap)
    assert target.read_bytes() == before and changes == []
    edited = await invoke(
        api.edit_file,
        path="data",
        edits=[
            {"old_text": "α", "new_text": "β"},
            {"old_text": "β", "new_text": "last"},
        ],
    )
    assert not edited.is_error
    assert target.read_bytes() == codecs.BOM_UTF16_BE + "aaaa\r\nβ\rlast".encode(
        "utf-16-be"
    )
    [change] = changes
    assert change.operation == "modify" and change.path == str(target)
    assert change.diff is None and change.diff_truncated
    noop = await invoke(
        api.edit_file, path="data", edits=[{"old_text": "last", "new_text": "last"}]
    )
    assert not noop.is_error and len(changes) == 1
    unknown = await invoke(
        api.edit_file,
        path="data",
        edits=[{"old_text": "last", "new_text": "x", "extra": 1}],
    )
    assert unknown.is_error and "extra" in message(unknown)


async def test_edit_large_expansion_and_dense_replacement(tmp_path: Path) -> None:
    path = tmp_path / "dense"
    before = b"ab" * 150_000
    path.write_bytes(before)
    output = SimpleQueue()
    api = FileTools(tmp_path, on_change=output.put)
    fail = await invoke(
        api.edit_file,
        path="dense",
        edits=[
            {"old_text": "a", "new_text": "c" * 60, "replace_all": True},
        ],
    )
    assert fail.is_error and "8 MiB" in message(fail)
    assert path.read_bytes() == before and output.empty()
    success = await invoke(
        api.edit_file,
        path="dense",
        edits=[
            {"old_text": "a", "new_text": "c", "replace_all": True},
            {"old_text": "b", "new_text": "", "replace_all": True},
        ],
    )
    assert not success.is_error and "Diff omitted" in message(success)
    assert path.read_bytes() == b"c" * 150_000
    assert output.get_nowait().diff_truncated


@pytest.mark.parametrize(
    ("separators", "codec", "bom"),
    [
        (("\r\n", "\r\n", "\r\n"), "utf-8", codecs.BOM_UTF8),
        (("\r", "\r", "\r"), "utf-16-le", codecs.BOM_UTF16_LE),
        (("\r\n", "\r", "\n"), "utf-16-be", codecs.BOM_UTF16_BE),
    ],
)
async def test_edit_accepts_multiline_text_from_read(
    tmp_path: Path, separators: tuple[str, str, str], codec: str, bom: bytes
) -> None:
    first, second, third = separators
    target = tmp_path / "lines"
    original = bom + f"one{first}two{second}three{third}rest".encode(codec)
    target.write_bytes(original)
    changes: list[FileChange] = []
    api = FileTools(tmp_path, on_change=changes.append)
    read = await invoke(api.read_file, path="lines", limit=3)
    assert not read.is_error
    old = "\n".join(row.split(": ", 1)[1] for row in message(read).splitlines()[1:4])
    assert old == "one\ntwo\nthree"
    same = await invoke(
        api.edit_file, path="lines", edits=[{"old_text": old, "new_text": old}]
    )
    assert not same.is_error and target.read_bytes() == original and changes == []
    result = await invoke(
        api.edit_file,
        path="lines",
        edits=[{"old_text": old, "new_text": "one\nsecond\nthree"}],
    )
    assert not result.is_error, message(result)
    assert (
        target.read_bytes()
        == bom + f"one{first}second{second}three{third}rest".encode(codec)
    )


async def test_mixed_newline_edit_validates_original_spans(tmp_path: Path) -> None:
    target = tmp_path / "lines"
    original = b"left\r\nright\rleft\nright\nend"
    target.write_bytes(original)
    api = FileTools(tmp_path)
    logical = {"old_text": "left\nright", "new_text": "changed\nright"}
    ambiguous = await invoke(api.edit_file, path="lines", edits=[logical])
    assert ambiguous.is_error and "ambiguous" in message(ambiguous)
    logical["replace_all"] = True
    overlap = await invoke(
        api.edit_file,
        path="lines",
        edits=[logical, {"old_text": "right\rleft", "new_text": "x"}],
    )
    assert overlap.is_error and "overlap" in message(overlap)
    assert target.read_bytes() == original
    edited = await invoke(
        api.edit_file,
        path="lines",
        edits=[logical, {"old_text": "\nend", "new_text": "\r\nend"}],
    )
    assert not edited.is_error, message(edited)
    assert target.read_bytes() == b"changed\r\nright\rchanged\nright\r\nend"


@pytest.mark.parametrize(
    ("separator", "omit"), [("\n", False), ("\r\n", False), ("\r", True)]
)
async def test_edit_diff_has_patch_line_boundaries_or_is_omitted(
    tmp_path: Path, separator: str, omit: bool
) -> None:
    target = tmp_path / "lines"
    target.write_bytes(f"first{separator}old".encode())
    changes: list[FileChange] = []
    api = FileTools(tmp_path, on_change=changes.append)
    result = await invoke(
        api.edit_file, path="lines", edits=[{"old_text": "old", "new_text": "new"}]
    )
    assert (
        not result.is_error and target.read_bytes() == f"first{separator}new".encode()
    )
    [change] = changes
    if omit:
        assert change.diff is None and change.diff_truncated
        assert "Diff omitted" in message(result)
    else:
        assert change.diff is not None and not change.diff_truncated
        assert (
            f" first{separator}-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n"
            in change.diff
        )


async def test_write_follows_target_and_ignores_optional_probe_or_diff_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result: list[tuple[int, FileChange]] = []
    target = tmp_path / "target"
    target.write_bytes(b"old")
    alias = tmp_path / "alias"
    link(alias, target)

    def callback(change: FileChange) -> None:
        result.append((get_ident(), change))
        raise RuntimeError("consumer failed")

    def unreadable(path: Path, limit: int = _file_io.MAX_FILE) -> bytes:
        raise PermissionError("simulated unreadable input")

    api = FileTools(tmp_path, on_change=callback)
    monkeypatch.setattr(files, "read_bytes", unreadable)
    loop_thread = get_ident()
    wrote = await invoke(api.write_file, path="alias", content="new")
    assert not wrote.is_error and alias.is_symlink() and target.read_bytes() == b"new"
    [(worker, change)] = result
    assert (
        worker != loop_thread and change.path == str(target) and change.diff_truncated
    )
    assert not (await invoke(api.write_file, path="new/empty", content="")).is_error
    assert (tmp_path / "new/empty").read_bytes() == b""
    dangling = tmp_path / "dangling"
    link(dangling, tmp_path / "missing")
    assert (await invoke(api.write_file, path="dangling", content="no")).is_error
    assert dangling.is_symlink() and not (tmp_path / "missing").exists()


async def test_edit_rechecks_original_and_optional_diff_cannot_change_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "target"
    source.write_bytes(b"before")
    events: list[FileChange] = []
    api = FileTools(tmp_path, on_change=events.append)
    original_read = _file_content.read_bytes

    def external_write(path: Path) -> bytes:
        path.write_bytes(b"outside")
        return original_read(path)

    monkeypatch.setattr(_file_content, "read_bytes", external_write)
    failed = await invoke(
        api.edit_file, path="target", edits=[{"old_text": "before", "new_text": "next"}]
    )
    assert failed.is_error and "changed before commit" in message(failed)
    assert source.read_bytes() == b"outside" and events == []
    assert not list(tmp_path.glob(".autoagent-*"))
    monkeypatch.setattr(_file_content, "read_bytes", original_read)

    def failed_diff(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("diff unavailable")

    monkeypatch.setattr(_file_content.difflib, "unified_diff", failed_diff)
    done = await invoke(
        api.edit_file,
        path="target",
        edits=[{"old_text": "outside", "new_text": "next"}],
    )
    assert not done.is_error and "Diff omitted" in message(done)
    assert source.read_bytes() == b"next" and events[0].diff_truncated


async def test_discovery_respects_gitignore_segments_and_does_not_walk_links(
    tmp_path: Path,
) -> None:
    for name in ("src", "src/nested", "hidden-tree", "node_modules"):
        (tmp_path / name).mkdir()
    for name in (
        "src/a.py",
        "src/nested/b.py",
        "src/nested/blocked.py",
        ".hidden.py",
        "node_modules/generated.py",
        "hidden-tree/keep.py",
    ):
        (tmp_path / name).write_text("data", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "*.py\n!src/a.py\nhidden-tree/\n!.hidden.py\n", encoding="utf-8"
    )
    (tmp_path / "src/.gitignore").write_text("!nested/b.py\n", encoding="utf-8")
    link(tmp_path / "linked", tmp_path / "src", directory=True)
    api = FileTools(tmp_path)
    direct = message(await invoke(api.list_directory))
    assert ".hidden.py" in direct and "linked" in direct and "node_modules" in direct
    match = message(await invoke(api.glob, pattern="**/*.py"))
    assert all(name in match for name in (".hidden.py", "a.py", "b.py"))
    assert all(name not in match for name in ("blocked.py", "generated.py", "keep.py"))
    assert "b.py" not in message(await invoke(api.glob, pattern="src/*.py"))
    assert "linked" in message(await invoke(api.glob, pattern="linked"))
    explicit = await invoke(api.read_file, path="hidden-tree/keep.py")
    assert not explicit.is_error
    assert "a.py" in message(await invoke(api.glob, path="linked", pattern="*.py"))
    assert "Incomplete" in message(await invoke(api.glob, pattern="**", limit=1))


async def test_glob_and_grep_enter_explicit_gitignored_roots(tmp_path: Path) -> None:
    for name in (
        "build/root.py",
        "build/nested/kept.py",
        "build/nested/inherited.py",
        "build/nested/local.py",
        "build/nested/restored.py",
        "build/nested/drop.log",
        "build/nested/saved.log",
        "build/nested/build/deeper.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("match", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "**/build/\n/build/nested/\n/build/nested/inherited.py\n*.log\n!/build/nested/saved.log\n",
        encoding="utf-8",
    )
    (tmp_path / "build/.gitignore").write_text(
        "nested/local.py\nnested/restored.py\n", encoding="utf-8"
    )
    (tmp_path / "build/nested/.gitignore").write_text(
        "!restored.py\n", encoding="utf-8"
    )
    api = FileTools(tmp_path, ignore_directories=())
    for tool, pattern in ((api.glob, "**/*"), (api.grep, "match")):
        broad = await invoke(tool, pattern=pattern)
        assert "root.py" not in message(broad)
        explicit = await invoke(tool, path="build", pattern=pattern)
        assert not explicit.is_error and "root.py" in message(explicit)
        deep = await invoke(tool, path="build/nested", pattern=pattern)
        assert not deep.is_error
        assert all(
            name in message(deep) for name in ("kept.py", "saved.log", "restored.py")
        )
        assert all(
            name not in message(deep)
            for name in ("local.py", "inherited.py", "drop.log", "deeper.py")
        )


async def test_glob_and_grep_enter_explicit_subtree_gitignored_roots(
    tmp_path: Path,
) -> None:
    for name in (
        "build/root.py",
        "build/nested/kept.py",
        "build/nested/inherited.py",
        "build/nested/drop.log",
        "build/nested/saved.log",
        "build/nested/build/deeper.py",
        "wild/sub/drop.py",
        "wild/sub/kept.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("match", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        "build/**\n"
        "**/build/**\n"
        "build/nested/**\n"
        "/build/nested/inherited.py\n"
        "*.log\n"
        "!/build/nested/saved.log\n",
        encoding="utf-8",
    )
    (tmp_path / "wild/.gitignore").write_text("*\n!kept.py\n", encoding="utf-8")
    api = FileTools(tmp_path, ignore_directories=())
    for tool, pattern in ((api.glob, "**/*"), (api.grep, "match")):
        broad = await invoke(tool, pattern=pattern)
        assert "root.py" not in message(broad)
        explicit = await invoke(tool, path="build", pattern=pattern)
        assert not explicit.is_error
        assert "root.py" in message(explicit)
        assert all(
            name not in message(explicit)
            for name in ("kept.py", "inherited.py", "drop.log", "deeper.py")
        )
        deep = await invoke(tool, path="build/nested", pattern=pattern)
        assert not deep.is_error
        assert all(name in message(deep) for name in ("kept.py", "saved.log"))
        assert all(
            name not in message(deep)
            for name in ("inherited.py", "drop.log", "deeper.py")
        )
        # Global '*' in an ancestor .gitignore still applies to non-negated files.
        wild_explicit = await invoke(tool, path="wild/sub", pattern=pattern)
        assert not wild_explicit.is_error
        assert "kept.py" in message(wild_explicit)
        assert "drop.py" not in message(wild_explicit)


async def test_grep_preserves_match_context_diagnostics_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "text.py").write_text(
        "before\nneedle\nmiddle\nNeedle\nafter\n" + "x" * 5000 + "needle\n",
        encoding="utf-8",
    )
    (tmp_path / "skip.txt").write_bytes(b"needle\x00")
    api = FileTools(tmp_path)
    found = message(
        await invoke(
            api.grep,
            pattern="needle",
            include="*.py",
            ignore_case=True,
            regex=False,
            context=1,
        )
    )
    assert found.count("middle") == 1 and "3 matching lines" in found
    assert (
        ":6: " in found
        and "[line truncated]" in found
        and "needle" in found.split(":6: ")[1]
    )
    assert "binary" in message(
        await invoke(api.grep, pattern="needle", path="skip.txt")
    )
    (tmp_path / "huge-line").write_text(
        "needle" + "x" * (1024 * 1024), encoding="utf-8"
    )
    skipped = message(await invoke(api.grep, pattern="needle", path="huge-line"))
    assert (
        "Incomplete" in skipped
        and "line too long" in skipped
        and ":1: needle" not in skipped
    )
    (tmp_path / "timeout").write_text("a" * 50_000 + "x", encoding="utf-8")
    monkeypatch.setattr(_file_search.Scan, "time_left", lambda self: 0.001)
    timeout = message(await invoke(api.grep, pattern="(a|aa)+$", path="timeout"))
    assert "Incomplete" in timeout and "regex timed out" in timeout


async def test_manage_has_full_targets_recursive_delete_and_workspace_protection(
    tmp_path: Path,
) -> None:
    changes: list[FileChange] = []
    api = FileTools(tmp_path, on_change=changes.append)
    for _ in range(2):
        assert not (
            await invoke(api.manage_files, operation="mkdir", path="a/b")
        ).is_error
    assert len(changes) == 1 and changes[0].is_directory
    (tmp_path / "a/b/data").write_bytes(b"original")
    alias = tmp_path / "a/b/link"
    link(alias, Path("data"))
    assert not (
        await invoke(api.manage_files, operation="copy", path="a", destination="copy")
    ).is_error
    assert (tmp_path / "copy/b/link").is_symlink()
    assert "Link target: data" in message(
        await invoke(api.manage_files, operation="stat", path="copy/b/link")
    )
    assert (
        await invoke(
            api.manage_files, operation="copy", path="a", destination="a/inside"
        )
    ).is_error
    assert (
        await invoke(
            api.manage_files,
            operation="copy",
            path="a",
            destination="copy",
            overwrite=True,
        )
    ).is_error
    assert (
        await invoke(api.manage_files, operation="delete", path=".", recursive=True)
    ).is_error
    assert (
        await invoke(api.manage_files, operation="delete", path="..", recursive=True)
    ).is_error
    assert (await invoke(api.manage_files, operation="delete", path="copy")).is_error
    assert not (
        await invoke(api.manage_files, operation="delete", path="copy", recursive=True)
    ).is_error
    assert (tmp_path / "a/b/data").exists()
    assert not (
        await invoke(
            api.manage_files,
            operation="move",
            path="a/b/link",
            destination="moved-link",
        )
    ).is_error
    assert not (
        await invoke(api.manage_files, operation="delete", path="moved-link")
    ).is_error
    assert (tmp_path / "a/b/data").exists()


async def test_waiting_and_precommit_cancellation_leave_original_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"original")
    entered, release, finished = Event(), Event(), Event()
    original = files.atomic_write
    original_lock = files.resource_lock
    waiting, stopped_waiting = Event(), Event()

    @contextmanager
    def observe_lock(path: Path, cancel: Event) -> Iterator[None]:
        second = entered.is_set()
        if second:
            waiting.set()
        try:
            with original_lock(path, cancel):
                yield
        finally:
            if second:
                stopped_waiting.set()

    def block_first(
        path: Path, data: bytes, info: os.stat_result, cancel: Event, **kwargs: Any
    ) -> None:
        if data != b"first":
            pytest.fail("A cancelled lock waiter reached the commit boundary.")
        entered.set()
        try:
            assert release.wait(3)
            original(path, data, info, cancel, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(files, "atomic_write", block_first)
    monkeypatch.setattr(files, "resource_lock", observe_lock)
    first = asyncio.create_task(
        invoke(FileTools(tmp_path).write_file, path="target", content="first")
    )
    second: asyncio.Task[LLMToolResult] | None = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(
            invoke(FileTools(tmp_path).write_file, path="target", content="second")
        )
        assert await asyncio.to_thread(waiting.wait, 2)
        for task in (second, first):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await asyncio.to_thread(stopped_waiting.wait, 2)
    finally:
        release.set()
        if second is not None:
            await asyncio.gather(second, return_exceptions=True)
        await asyncio.gather(first, return_exceptions=True)
    assert await asyncio.to_thread(finished.wait, 2)
    assert target.read_bytes() == b"original"


async def test_callback_does_not_hold_target_lock(tmp_path: Path) -> None:
    received, release = Event(), Event()

    def blocked_callback(change: FileChange) -> None:
        received.set()
        assert release.wait(3)

    first = asyncio.create_task(
        invoke(
            FileTools(tmp_path, on_change=blocked_callback).write_file,
            path="target",
            content="first",
        )
    )
    try:
        assert await asyncio.to_thread(received.wait, 2)
        async with asyncio.timeout(2):
            second = await invoke(
                FileTools(tmp_path).write_file, path="target", content="second"
            )
        assert not second.is_error and not first.done()
    finally:
        release.set()
        await first
    assert (tmp_path / "target").read_bytes() == b"second"


async def test_started_batch_copy_can_complete_after_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"content")
    entered, release, published = Event(), Event(), Event()
    changes: list[FileChange] = []
    original = _file_manage.shutil.copytree

    def hold_copy(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    def notify(change: FileChange) -> None:
        changes.append(change)
        published.set()

    monkeypatch.setattr(_file_manage.shutil, "copytree", hold_copy)
    api = FileTools(tmp_path, on_change=notify)
    task = asyncio.create_task(
        invoke(api.manage_files, operation="copy", path="source", destination="copied")
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert await asyncio.to_thread(published.wait, 2)
    assert (tmp_path / "copied/file").read_bytes() == b"content"
    [change] = changes
    assert change.operation == "copy" and change.is_directory


async def test_manage_large_overwrite_and_partial_copy_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"x" * (9 * 1024 * 1024))
    target.write_bytes(b"old")
    api = FileTools(tmp_path)
    assert (
        await invoke(
            api.manage_files, operation="copy", path="source", destination="target"
        )
    ).is_error
    copied = await invoke(
        api.manage_files,
        operation="copy",
        path="source",
        destination="target",
        overwrite=True,
    )
    assert not copied.is_error and source.read_bytes() == target.read_bytes()

    def fail_after_destination(source: Path, destination: Path, **kwargs: Any) -> None:
        destination.write_bytes(b"partial")
        raise OSError("copy interrupted")

    monkeypatch.setattr(_file_manage.shutil, "copy2", fail_after_destination)
    result = await invoke(
        api.manage_files, operation="copy", path="source", destination="partial"
    )
    assert result.is_error and "may be incomplete" in message(result)
    assert (tmp_path / "partial").read_bytes() == b"partial"


async def test_move_across_filesystems_uses_copy_then_removes_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"committed")
    changes: list[FileChange] = []
    original = Path.rename

    def across_devices(path: Path, target: Path) -> Path:
        if path == source:
            raise OSError(errno.EXDEV, "cross-device link")
        return original(path, target)

    monkeypatch.setattr(Path, "rename", across_devices)
    api = FileTools(tmp_path, on_change=changes.append)
    result = await invoke(
        api.manage_files, operation="move", path="source", destination="destination"
    )
    assert not result.is_error and not source.exists()
    assert (tmp_path / "destination/file").read_bytes() == b"committed"
    [change] = changes
    assert change.operation == "move" and change.is_directory
