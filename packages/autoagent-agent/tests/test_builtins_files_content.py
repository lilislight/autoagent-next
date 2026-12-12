"""Unit tests for FileTools public API, paths, read_file, write_file, and edit_file."""

import base64
import codecs
import json
import os
import stat
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from autoagent.agent.builtins import FileEdit, FileTools
from autoagent.agent.builtins.files import DEFAULT_IGNORE_DIRECTORIES
from autoagent.agent.models import ImageContent, LLMToolCall, LLMToolResult, TextContent
from autoagent.agent.tools import FunctionTool, ToolSet


async def _call(
    tool: FunctionTool, args: dict[str, Any], call_id: str = "c1"
) -> LLMToolResult:
    return await tool.ainvoke(
        LLMToolCall(
            call_id=call_id,
            name=tool.definition.name,
            arguments=json.dumps(args),
        )
    )


def _text(res: LLMToolResult) -> str:
    assert len(res.content) == 1 and isinstance(res.content[0], TextContent)
    return res.content[0].text


def _make_png_bytes() -> bytes:
    """Create a valid minimal 1x1 PNG image."""

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def test_public_api_toolset_schema_and_import_isolation(tmp_path: Path) -> None:
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    orig_cwd = Path.cwd()

    ft1 = FileTools(ws1)
    ft2 = FileTools(ws2, max_output_bytes=8192, ignore_directories=[".git"])
    assert Path.cwd() == orig_cwd
    assert ft1.workspace == ws1.resolve()
    assert ft2.workspace == ws2.resolve()

    expected_names = [
        "read_file",
        "write_file",
        "edit_file",
        "list_directory",
        "glob",
        "grep",
        "manage_files",
    ]
    tools_list = list(ft1)
    assert [t.definition.name for t in tools_list] == expected_names
    assert [t.definition.name for t in ToolSet(ft1)] == expected_names
    # Stable FunctionTool attributes and independence across instances.
    assert ft1.read_file is tools_list[0]
    assert ft1.read_file is not ft2.read_file
    assert ft1.read_file.policies == []
    assert ft1.read_file.operation_resolver is None

    # Selective ToolSet & duplicate name rejection.
    subset = ToolSet([ft1.read_file, ft1.edit_file, ft1.grep])
    assert [t.definition.name for t in subset] == ["read_file", "edit_file", "grep"]
    with pytest.raises(ValueError, match="read_file"):
        ToolSet([*ft1, ft2.read_file])

    # Internal resources must never leak into model-facing JSON schemas, and key params have descriptions.
    forbidden_props = {
        "self",
        "workspace",
        "max_output_bytes",
        "ignore_directories",
        "on_change",
        "cancel_event",
    }
    for t in tools_list:
        props = t.definition.parameters["properties"]
        assert isinstance(props, dict)
        assert forbidden_props.isdisjoint(props)
        assert t.definition.description
        for pname, pschema in props.items():
            assert isinstance(pschema, dict)
            assert pschema.get("description"), (
                f"{t.definition.name}.{pname} missing description"
            )

    # FileEdit forbids unknown fields and requires non-empty old_text.
    with pytest.raises(ValidationError):
        FileEdit.model_validate({"old_text": "a", "new_text": "b", "unexpected": 1})
    with pytest.raises(ValidationError):
        FileEdit(old_text="", new_text="b")

    # Invalid workspace initialization fails fast.
    with pytest.raises(ValueError):
        FileTools(tmp_path / "does-not-exist")
    file_not_dir = tmp_path / "plain.txt"
    file_not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        FileTools(file_not_dir)
    with pytest.raises(ValueError):
        FileTools("")
    with pytest.raises(ValueError):
        FileTools(ws1, max_output_bytes=0)

    # Importing top-level autoagent.agent stays lightweight and does not load builtins.
    script = """
import sys
import autoagent.agent as agent
assert "autoagent.agent.builtins" not in sys.modules
from autoagent.agent.builtins import FileChange, FileChangeHandler, FileEdit, FileTools
assert FileTools is not None and FileEdit is not None and FileChange is not None
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert ".git" in DEFAULT_IGNORE_DIRECTORIES


async def test_paths_workspaces_symlinks_and_special_files(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ext = tmp_path / "ext"
    ws.mkdir()
    ext.mkdir()
    (ws / "sub").mkdir()
    (ws / "sub" / "hello.txt").write_text("inside\n", encoding="utf-8")
    (ext / "outside.txt").write_text("outside\n", encoding="utf-8")
    ft = FileTools(ws)

    # Relative, .., and absolute external path.
    r_rel = await _call(ft.read_file, {"path": "sub/hello.txt"})
    assert not r_rel.is_error and "File: sub/hello.txt" in _text(r_rel)
    r_dotdot = await _call(ft.read_file, {"path": "sub/../sub/hello.txt"})
    assert not r_dotdot.is_error and "1: inside" in _text(r_dotdot)
    r_abs = await _call(ft.read_file, {"path": str(ext / "outside.txt")})
    assert not r_abs.is_error and str((ext / "outside.txt").resolve()) in _text(r_abs)

    # Empty / NUL paths rejected.
    assert (await _call(ft.read_file, {"path": ""})).is_error
    assert (await _call(ft.read_file, {"path": "a\x00b"})).is_error

    # Explicit valid symlink followed for content; dangling symlink rejected.
    link = ws / "alias.txt"
    link.symlink_to(ws / "sub" / "hello.txt")
    r_link = await _call(ft.read_file, {"path": "alias.txt"})
    assert not r_link.is_error and "1: inside" in _text(r_link)

    dangling = ws / "dangling.txt"
    dangling.symlink_to(ws / "missing.txt")
    r_dang_read = await _call(ft.read_file, {"path": "dangling.txt"})
    assert r_dang_read.is_error and "Dangling symlink" in _text(r_dang_read)
    r_dang_write = await _call(ft.write_file, {"path": "dangling.txt", "content": "x"})
    assert r_dang_write.is_error and "Dangling symlink" in _text(r_dang_write)

    # FIFO special file rejected without hanging.
    if hasattr(os, "mkfifo"):
        fifo = ws / "pipe.fifo"
        os.mkfifo(fifo)
        r_fifo = await _call(ft.read_file, {"path": "pipe.fifo"})
        assert r_fifo.is_error and "special file" in _text(r_fifo).lower()


async def test_read_file_text_encodings_streaming_truncation_and_images(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ft = FileTools(ws)

    # Empty file, blank lines, multibyte UTF-8, UTF-8 BOM, UTF-16 LE/BE BOM, CRLF/CR.
    (ws / "empty.txt").write_bytes(b"")
    assert "empty file" in _text(await _call(ft.read_file, {"path": "empty.txt"}))

    (ws / "utf8_bom.txt").write_bytes(
        codecs.BOM_UTF8 + "第一行\r\n\r\n第三行\r第四行".encode()
    )
    res_bom = await _call(ft.read_file, {"path": "utf8_bom.txt"})
    assert not res_bom.is_error
    txt = _text(res_bom)
    assert "1: 第一行\n2: \n3: 第三行\n4: 第四行\n" in txt
    assert "end of file" in txt

    (ws / "utf16le.txt").write_bytes(
        codecs.BOM_UTF16_LE + "alpha\nbeta".encode("utf-16-le")
    )
    assert "1: alpha\n2: beta" in _text(
        await _call(ft.read_file, {"path": "utf16le.txt"})
    )

    (ws / "utf16be.txt").write_bytes(
        codecs.BOM_UTF16_BE + "gamma\ndelta".encode("utf-16-be")
    )
    assert "1: gamma\n2: delta" in _text(
        await _call(ft.read_file, {"path": "utf16be.txt"})
    )

    # Offset/limit pagination & offset past EOF.
    (ws / "many.txt").write_text(
        "\n".join(f"line-{i}" for i in range(1, 11)) + "\n", encoding="utf-8"
    )
    page1 = _text(
        await _call(ft.read_file, {"path": "many.txt", "offset": 3, "limit": 3})
    )
    assert "3: line-3" in page1 and "5: line-5" in page1 and "6: line-6" not in page1
    assert "offset=6" in page1
    past = _text(await _call(ft.read_file, {"path": "many.txt", "offset": 50}))
    assert "past end of file" in past

    # Invalid encoding & NUL binary rejected.
    (ws / "bad_enc.bin").write_bytes(b"\x80\x81\x82\xff")
    assert (await _call(ft.read_file, {"path": "bad_enc.bin"})).is_error
    (ws / "nul.bin").write_bytes(b"abc\x00def")
    assert (await _call(ft.read_file, {"path": "nul.bin"})).is_error

    # Overlong single line (>2000 chars) truncated with exact count and never marked complete.
    long_line = "x" * 2500
    (ws / "long.txt").write_text(long_line + "\nsecond\n", encoding="utf-8")
    r_long = _text(await _call(ft.read_file, {"path": "long.txt"}))
    assert "[line truncated, 2500 chars total]" in r_long
    assert "one or more long lines were truncated" in r_long
    assert "2: second" in r_long

    # Output byte budget stops before dropping the next line and gives exact next offset.
    ft_small_out = FileTools(ws, max_output_bytes=200)
    r_small = _text(await _call(ft_small_out.read_file, {"path": "many.txt"}))
    assert len(r_small.encode("utf-8")) <= 200
    assert "output byte budget" in r_small and "offset=" in r_small

    # First line exceeding output byte budget truncates safely on UTF-8 boundary.
    ft_wide_out = FileTools(ws, max_output_bytes=320)
    (ws / "wide_utf8.txt").write_text("中" * 400 + "\nnext\n", encoding="utf-8")
    r_wide = _text(await _call(ft_wide_out.read_file, {"path": "wide_utf8.txt"}))
    assert len(r_wide.encode("utf-8")) <= 320
    assert "truncated due to output byte budget" in r_wide
    assert "offset=2" in r_wide

    # Scan budget too small to reach offset reports scan stopped without bogus continuation.
    ft_tiny_scan = FileTools(ws, max_scan_bytes=20)
    r_scan = _text(
        await _call(ft_tiny_scan.read_file, {"path": "many.txt", "offset": 8})
    )
    assert "Scan stopped before reaching offset 8" in r_scan

    # Streaming read of file > max_file_bytes (9 MiB > 8 MiB) succeeds cleanly!
    big_path = ws / "big.log"
    line_chunk = ("a" * 99 + "\n") * 1000  # 100 KB per block
    big_path.write_text(line_chunk * 95, encoding="utf-8")  # ~9.5 MiB
    r_big = await _call(ft.read_file, {"path": "big.log", "offset": 90001, "limit": 5})
    assert not r_big.is_error
    big_txt = _text(r_big)
    assert "90001: " in big_txt and "90005: " in big_txt

    # Supported images (PNG/JPEG/GIF/WebP) return exact [TextContent, ImageContent].
    png_bytes = _make_png_bytes()
    (ws / "pic.png").write_bytes(png_bytes)
    img_res = await _call(ft.read_file, {"path": "pic.png"})
    assert not img_res.is_error
    assert len(img_res.content) == 2
    assert img_res.content[0] == TextContent(
        text=f"File: pic.png (image/png, {len(png_bytes)} bytes)"
    )
    assert img_res.content[1] == ImageContent(
        data=base64.b64encode(png_bytes).decode("ascii"), mime_type="image/png"
    )

    # Passing non-default offset/limit for image notes they do not paginate images.
    img_res_off = await _call(ft.read_file, {"path": "pic.png", "offset": 10})
    assert not img_res_off.is_error and isinstance(img_res_off.content[0], TextContent)
    assert "offset and limit do not apply" in img_res_off.content[0].text

    # JPEG, GIF, WebP signatures accepted; corrupt PNG rejected; oversized image rejected.
    (ws / "a.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 12)
    (ws / "a.gif").write_bytes(b"GIF89a" + b"\x00" * 10)
    (ws / "a.webp").write_bytes(b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8)
    for fname, expected_mime in (
        ("a.jpg", "image/jpeg"),
        ("a.gif", "image/gif"),
        ("a.webp", "image/webp"),
    ):
        res_i = await _call(ft.read_file, {"path": fname})
        assert not res_i.is_error and isinstance(res_i.content[1], ImageContent)
        assert res_i.content[1].mime_type == expected_mime

    (ws / "fake.png").write_bytes(b"not a real png")
    assert (await _call(ft.read_file, {"path": "fake.png"})).is_error

    ft_small_img = FileTools(ws, max_image_bytes=10)
    assert (await _call(ft_small_img.read_file, {"path": "pic.png"})).is_error


async def test_write_file_atomic_symlink_permissions_and_limits(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ft = FileTools(ws, max_file_bytes=64)

    # Size limit fails BEFORE creating parent directories or files.
    res_big = await _call(
        ft.write_file, {"path": "never_created/too_big.txt", "content": "x" * 100}
    )
    assert res_big.is_error
    assert not (ws / "never_created").exists()

    # Auto-create parents, preserve exact line endings & empty file.
    r1 = await _call(ft.write_file, {"path": "nested/a.txt", "content": "hi\r\nthere"})
    assert not r1.is_error and "Created nested/a.txt" in _text(r1)
    assert (ws / "nested" / "a.txt").read_bytes() == b"hi\r\nthere"

    r_empty = await _call(ft.write_file, {"path": "nested/empty.txt", "content": ""})
    assert not r_empty.is_error and (ws / "nested" / "empty.txt").read_bytes() == b""

    # Identical content reports no changes.
    r_same = await _call(
        ft.write_file, {"path": "nested/a.txt", "content": "hi\r\nthere"}
    )
    assert not r_same.is_error and "No changes" in _text(r_same)

    # Overwriting via symlink preserves symlink and updates real target + mode bits.
    real_file = ws / "real.sh"
    real_file.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    os.chmod(real_file, 0o755)
    link_file = ws / "link.sh"
    link_file.symlink_to(real_file)

    r_sym = await _call(
        ft.write_file, {"path": "link.sh", "content": "#!/bin/sh\necho new\n"}
    )
    assert not r_sym.is_error and "Updated" in _text(r_sym)
    assert link_file.is_symlink()
    assert real_file.read_text(encoding="utf-8") == "#!/bin/sh\necho new\n"
    assert stat.S_IMODE(real_file.stat().st_mode) == 0o755

    # Overwriting an existing file larger than max_file_bytes succeeds without reading it.
    huge_old = ws / "huge_old.bin"
    huge_old.write_bytes(b"\x00\x01" * 100)  # 200 bytes > max_file_bytes=64
    r_over = await _call(ft.write_file, {"path": "huge_old.bin", "content": "small"})
    assert not r_over.is_error
    assert huge_old.read_text(encoding="utf-8") == "small"
    # No leftover temp files.
    assert not list(ws.glob(".autoagent-tmp-*"))


async def test_edit_file_batch_overlaps_line_endings_noop_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ft = FileTools(ws)

    # Overlapping occurrence ambiguity: "aa" occurs twice in "aaa" (offsets 0 and 1).
    (ws / "ambig.txt").write_text("aaa\n", encoding="utf-8")
    r_ambig = await _call(
        ft.edit_file,
        {"path": "ambig.txt", "edits": [{"old_text": "aa", "new_text": "bb"}]},
    )
    assert r_ambig.is_error and "multiple times" in _text(r_ambig)
    assert (ws / "ambig.txt").read_text(encoding="utf-8") == "aaa\n"

    # replace_all replaces left-to-right non-overlapping ("aaa" -> "bba").
    r_all = await _call(
        ft.edit_file,
        {
            "path": "ambig.txt",
            "edits": [{"old_text": "aa", "new_text": "bb", "replace_all": True}],
        },
    )
    assert not r_all.is_error
    assert (ws / "ambig.txt").read_text(encoding="utf-8") == "bba\n"

    # Cross-edit overlap fails atomically; adjacent edits succeed.
    (ws / "batch.txt").write_text("alpha beta gamma\n", encoding="utf-8")
    r_ov = await _call(
        ft.edit_file,
        {
            "path": "batch.txt",
            "edits": [
                {"old_text": "alpha beta", "new_text": "X"},
                {"old_text": "beta gamma", "new_text": "Y"},
            ],
        },
    )
    assert r_ov.is_error and "overlap" in _text(r_ov)
    assert (ws / "batch.txt").read_text(encoding="utf-8") == "alpha beta gamma\n"

    # Later edit missing fails entire batch without applying earlier edit.
    r_partial = await _call(
        ft.edit_file,
        {
            "path": "batch.txt",
            "edits": [
                {"old_text": "alpha", "new_text": "ALPHA"},
                {"old_text": "nonexistent", "new_text": "Z"},
            ],
        },
    )
    assert r_partial.is_error and "Edit #2" in _text(r_partial)
    assert (ws / "batch.txt").read_text(encoding="utf-8") == "alpha beta gamma\n"

    # Adjacent edits + deletion + compact diff output.
    r_adj = await _call(
        ft.edit_file,
        {
            "path": "batch.txt",
            "edits": [
                {"old_text": "alpha ", "new_text": "ONE "},
                {"old_text": "beta ", "new_text": ""},
            ],
        },
    )
    assert not r_adj.is_error
    assert (ws / "batch.txt").read_text(encoding="utf-8") == "ONE gamma\n"
    assert "-alpha beta gamma" in _text(r_adj) and "+ONE gamma" in _text(r_adj)

    # Pure no-op does not modify file; mixed no-op + real edit applies cleanly.
    mtime_before = (ws / "batch.txt").stat().st_mtime_ns
    r_noop = await _call(
        ft.edit_file,
        {"path": "batch.txt", "edits": [{"old_text": "ONE", "new_text": "ONE"}]},
    )
    assert not r_noop.is_error and "No changes" in _text(r_noop)
    assert (ws / "batch.txt").stat().st_mtime_ns == mtime_before

    r_mix = await _call(
        ft.edit_file,
        {
            "path": "batch.txt",
            "edits": [
                {"old_text": "ONE", "new_text": "ONE"},
                {"old_text": "gamma", "new_text": "GAMMA"},
            ],
        },
    )
    assert not r_mix.is_error
    assert (ws / "batch.txt").read_text(encoding="utf-8") == "ONE GAMMA\n"

    # Preserve BOM, UTF-16 LE, CRLF, mixed untouched regions, and trailing newline state.
    mixed_path = ws / "mixed.txt"
    mixed_path.write_bytes(codecs.BOM_UTF8 + b"top1\r\ntop2\r\nmid1\nmid2\r\nend")
    r_crlf = await _call(
        ft.edit_file,
        {
            "path": "mixed.txt",
            "edits": [{"old_text": "top1\ntop2", "new_text": "TOP1\nTOP2"}],
        },
    )
    assert not r_crlf.is_error
    # Untouched LF ("mid1\nmid2"), CRLF, BOM, and lack of trailing newline are all preserved!
    assert mixed_path.read_bytes() == (
        codecs.BOM_UTF8 + b"TOP1\r\nTOP2\r\nmid1\nmid2\r\nend"
    )

    u16_path = ws / "u16.txt"
    u16_path.write_bytes(codecs.BOM_UTF16_LE + "foo\r\nbar".encode("utf-16-le"))
    r_u16 = await _call(
        ft.edit_file,
        {
            "path": "u16.txt",
            "edits": [{"old_text": "foo\nbar", "new_text": "baz\nqux"}],
        },
    )
    assert not r_u16.is_error
    assert u16_path.read_bytes() == (
        codecs.BOM_UTF16_LE + "baz\r\nqux".encode("utf-16-le")
    )

    # External modification conflict detection before os.replace.
    import autoagent.agent.builtins.files._common as common_mod

    conflict_file = ws / "conflict.txt"
    conflict_file.write_text("original\n", encoding="utf-8")
    orig_read_bounded = common_mod.read_bounded_bytes
    calls = 0

    def _tamper_on_recheck(target: Path, display: str, cap: int, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1 and target == conflict_file.resolve():
            conflict_file.write_text("changed externally\n", encoding="utf-8")
        return orig_read_bounded(target, display, cap, **kw)

    monkeypatch.setattr(common_mod, "read_bounded_bytes", _tamper_on_recheck)
    r_conf = await _call(
        ft.edit_file,
        {
            "path": "conflict.txt",
            "edits": [{"old_text": "original", "new_text": "mine"}],
        },
    )
    assert r_conf.is_error and "modified externally" in _text(r_conf)
    assert conflict_file.read_text(encoding="utf-8") == "changed externally\n"
