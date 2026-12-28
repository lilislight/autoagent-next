"""Contract tests for AutoAgent Agent Skills (metadata, DirectorySkill, discovery, catalog)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from autoagent.agent.skills import (
    DirectorySkill,
    Skill,
    SkillMetadata,
    discover_skills,
    render_skill_catalog,
)

_HAS_YAML = importlib.util.find_spec("yaml") is not None
_REQUIRES_YAML = pytest.mark.skipif(
    not _HAS_YAML, reason="optional 'skills' extra is not installed"
)
_IS_WINDOWS = sys.platform == "win32"


def _write_skill(
    directory: Path,
    *,
    name: str,
    description: str = "Demo skill.",
    body: str = "# Instructions\n\nDo the thing.\n",
    extra: str = "",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}",
        encoding="utf-8",
        newline="\n",
    )
    return directory


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symbolic links are not available on this platform: {exc}")


def test_base_import_without_extra_and_missing_dependency_hint(tmp_path: Path) -> None:
    _write_skill(tmp_path / "demo", name="demo")
    code = (
        "import builtins, sys\n"
        "real_import = builtins.__import__\n"
        "def blocked(name, *args, **kwargs):\n"
        "    if name == 'yaml' or name.startswith('yaml.'):\n"
        "        raise ImportError('blocked yaml')\n"
        "    return real_import(name, *args, **kwargs)\n"
        "builtins.__import__ = blocked\n"
        "import autoagent.agent\n"
        "import autoagent.agent.skills as skills\n"
        "assert 'yaml' not in sys.modules\n"
        "print(skills.render_skill_catalog([]) == '')\n"
        "try:\n"
        f"    skills.DirectorySkill({str(tmp_path / 'demo')!r})\n"
        "except ImportError as exc:\n"
        "    print('HINT', 'autoagent-agent[skills]' in str(exc))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        encoding="utf-8",
    )
    assert result.stdout.split() == ["True", "HINT", "True"]


def test_skill_metadata_model_contract() -> None:
    meta = SkillMetadata(
        name="Demo Skill",
        description="Any text",
        extensions={"x": [1, {"y": None}]},
    )
    assert meta.model_dump()["allowed_tools"] is None
    assert SkillMetadata.model_validate_json(meta.model_dump_json()) == meta
    for bad in (
        {"name": " ", "description": "d"},
        {"name": "n", "description": ""},
        {"name": "n", "description": "d", "extensions": {"x": float("inf")}},
        {"name": "n", "description": "d", "metadata": {"k": 1}},
        {"name": "n", "description": "d", "unknown": 1},
    ):
        with pytest.raises(ValueError):
            SkillMetadata.model_validate(bad)


@_REQUIRES_YAML
def test_directory_skill_metadata_parsing_and_body(tmp_path: Path) -> None:
    root = tmp_path / "some-dir"
    root.mkdir()
    body = "\n# Title\r\n\r\nKeep  every --- byte\r\n---\r\ntrailing\r\n"
    (root / "SKILL.md").write_bytes(
        (
            "\ufeff---\r\n"
            "name: Different_Name With Spaces\r\n"
            "description: >\r\n  Folded description.\r\n"
            "license: MIT\r\n"
            "compatibility: Python 3.12+\r\n"
            "allowed-tools: Bash(git:*) Read\r\n"
            "metadata:\r\n  author: team\r\n  version: '1.0'\r\n"
            "disable-model-invocation: true\r\n"
            "custom:\r\n  nested: [1, 2.5, null, {k: v}]\r\n"
            "---  \r\n" + body
        ).encode("utf-8")
    )
    skill = DirectorySkill(root)

    # Loose loading: name format and directory mismatch are accepted as-is.
    assert skill.name == "Different_Name With Spaces"
    assert skill.description == "Folded description.\n"
    assert skill.metadata == SkillMetadata(
        name="Different_Name With Spaces",
        description="Folded description.\n",
        license="MIT",
        compatibility="Python 3.12+",
        allowed_tools="Bash(git:*) Read",
        metadata={"author": "team", "version": "1.0"},
        extensions={
            "disable-model-invocation": True,
            "custom": {"nested": [1, 2.5, None, {"k": "v"}]},
        },
    )
    assert skill.directory == root.resolve()
    assert skill.path == root.resolve() / "SKILL.md"
    assert skill.location == str(skill.path)
    assert skill.read() == body

    # Returned metadata is detached from internal state.
    copy = skill.metadata
    copy.extensions["custom"] = "changed"
    assert skill.metadata.extensions["custom"] == {"nested": [1, 2.5, None, {"k": "v"}]}

    # YAML merge keys may legally override merged values.
    merged = _write_skill(
        tmp_path / "merged",
        name="merged",
        extra=(
            "base: &b {a: 1, b: 2}\n"
            "derived: &d {<<: *b, a: 3}\n"
            "nested: {<<: *d, b: 4}\n"
        ),
    )
    extensions = DirectorySkill(merged).metadata.extensions
    assert extensions["derived"] == {"a": 3, "b": 2}
    assert isinstance(nested := extensions["nested"], dict)
    assert nested["b"] == 4


@_REQUIRES_YAML
@pytest.mark.parametrize(
    ("content", "match"),
    [
        (b"no frontmatter\n", "must start with YAML frontmatter"),
        (b"---\nname: a\ndescription: b\n", "missing its closing"),
        (b"---\n---\nbody", "must be a mapping"),
        (b"---\n- a\n- b\n---\n", "must be a mapping"),
        (b"---\nname: [unclosed\n---\n", r"Invalid Skill YAML \(line"),
        (b"---\nname: a\nname: b\ndescription: c\n---\n", "Duplicate Skill YAML key"),
        (b"---\nname: a\ndescription: b\nx: {k: 1, k: 2}\n---\n", "Duplicate"),
        (b"---\nname: a\ndescription: b\nx: {<<: {k: 1, k: 2}}\n---\n", "Duplicate"),
        (b"---\nname: a\ndescription: b\nx: {<<: {}, <<: {}}\n---\n", "Duplicate"),
        (b"---\ndescription: only\n---\n", "name"),
        (b"---\nname: a\ndescription: '   '\n---\n", "description"),
        (b"---\nname: 1\ndescription: b\n---\n", "name"),
        (b"---\nname: a\ndescription: b\nmetadata: {v: 1}\n---\n", "metadata"),
        (b"---\nname: a\ndescription: b\nwhen: 2024-01-01\n---\n", "extensions"),
        (
            b"---\nname: a\ndescription: b\nx: !!timestamp invalid\n---\n",
            "Invalid YAML timestamp",
        ),
        (b'---\nname: a\ndescription: b\nx: "\\uD800"\n---\n', "extensions"),
        (b"---\nname: a\ndescription: b\nx: .inf\n---\n", "extensions"),
        (b"---\nname: a\ndescription: b\nx: !!binary aGk=\n---\n", "extensions"),
        (b"---\nname: a\ndescription: b\n1: x\n---\n", "mapping keys must be strings"),
        (
            b"---\nname: a\ndescription: b\nx: {!!binary aGk=: 1}\n---\n",
            "mapping keys must be strings",
        ),
        (b"---\nname: !!binary aGk=\ndescription: b\n---\n", "Invalid Skill metadata"),
        (
            b"---\nname: a\ndescription: b\nx: !!python/object/apply:os.system [echo]\n---\n",
            "Invalid Skill YAML",
        ),
        ("---\nname: \xe9\n---\n".encode("latin-1"), "valid UTF-8"),
    ],
)
def test_invalid_skill_documents_report_location(
    tmp_path: Path, content: bytes, match: str
) -> None:
    root = tmp_path / "bad"
    root.mkdir()
    (root / "SKILL.md").write_bytes(content)
    with pytest.raises(ValueError, match=match) as exc_info:
        DirectorySkill(root)
    assert str(root.resolve() / "SKILL.md") in str(exc_info.value)


@_REQUIRES_YAML
def test_directory_skill_missing_and_non_directory(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        DirectorySkill(tmp_path / "missing")
    plain = tmp_path / "file.txt"
    plain.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        DirectorySkill(plain)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        DirectorySkill(empty)


@_REQUIRES_YAML
def test_resources_listing_reading_and_live_updates(tmp_path: Path) -> None:
    root = _write_skill(tmp_path / "res", name="res", body="v1\n")
    (root / "references").mkdir()
    (root / "references" / "api.md").write_text("api", encoding="utf-8")
    (root / "custom" / "deep" / "deeper").mkdir(parents=True)
    (root / "custom" / "deep" / "deeper" / "x.json").write_text("{}", encoding="utf-8")
    (root / ".hidden").write_text("h", encoding="utf-8")
    (root / "custom" / "SKILL.md").write_text("nested doc", encoding="utf-8")
    (root / "empty-dir").mkdir()
    binary = bytes(range(256)) + b"\r\n\x00"
    (root / "assets").mkdir()
    (root / "assets" / "blob.bin").write_bytes(binary)
    (root / "bom.txt").write_bytes("\ufeffbom text".encode())

    skill = DirectorySkill(root)
    assert skill.list_resources() == [
        ".hidden",
        "assets/blob.bin",
        "bom.txt",
        "custom/SKILL.md",
        "custom/deep/deeper/x.json",
        "references/api.md",
    ]
    assert skill.read_text("references/api.md") == "api"
    assert skill.read_text("bom.txt") == "bom text"
    assert skill.read_bytes("assets/blob.bin") == binary
    assert skill.read_bytes("SKILL.md") == (root / "SKILL.md").read_bytes()
    assert skill.read_text("SKILL.md").startswith("---\nname: res")
    assert skill.read_text("./references/../references/api.md") == "api"
    assert skill.read_text("custom/deep/../SKILL.md") == "nested doc"

    with pytest.raises(FileNotFoundError):
        skill.read_text("references/missing.md")
    with pytest.raises(IsADirectoryError):
        skill.read_bytes("references")
    with pytest.raises(IsADirectoryError):
        skill.read_bytes(".")
    with pytest.raises(UnicodeDecodeError):
        skill.read_text("assets/blob.bin")

    # Body and resources are read live; metadata stays as parsed at construction.
    (root / "SKILL.md").write_text(
        "---\nname: renamed\ndescription: changed\n---\nv2\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "references" / "api.md").write_text("api v2", encoding="utf-8")
    (root / "new.txt").write_text("n", encoding="utf-8")
    (root / ".hidden").unlink()
    assert skill.read() == "v2\n"
    assert skill.name == "res"
    assert skill.read_text("references/api.md") == "api v2"
    assert "new.txt" in skill.list_resources()
    assert ".hidden" not in skill.list_resources()
    assert DirectorySkill(root).name == "renamed"

    root.rename(tmp_path / "previous")
    _write_skill(root, name="replacement", body="v3\n")
    (root / "replacement.txt").write_text("replacement", encoding="utf-8")
    assert skill.list_resources() == ["replacement.txt"]
    assert skill.read_text("replacement.txt") == "replacement"
    assert skill.read() == "v3\n"
    assert skill.name == "res"


@_REQUIRES_YAML
def test_resource_path_ownership_and_platform_forms(tmp_path: Path) -> None:
    root = _write_skill(tmp_path / "own", name="own")
    (root / "references").mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    skill = DirectorySkill(root)

    for escaping in ("../outside.txt", "references/../../outside.txt"):
        with pytest.raises(ValueError, match="outside the Skill"):
            skill.read_text(escaping)

    absolute_forms = [
        str(tmp_path / "outside.txt"),
        str(root / "SKILL.md"),
        "/outside.txt",
        "C:outside.txt",
        "C:\\outside.txt",
        "\\\\server\\share\\outside.txt",
        "//server/share/outside.txt",
    ]
    if _IS_WINDOWS:
        absolute_forms.append("\\outside.txt")
    for form in absolute_forms:
        with pytest.raises(ValueError, match="must be relative"):
            skill.read_bytes(form)

    if not _IS_WINDOWS:
        # A leading ./ disambiguates an actual POSIX file named like a Windows path.
        (root / "C:odd.txt").write_text("posix name", encoding="utf-8")
        (root / "back\\slash.txt").write_text("legal", encoding="utf-8")
        assert skill.read_text("./C:odd.txt") == "posix name"
        assert skill.read_text("back\\slash.txt") == "legal"
        assert {"./C:odd.txt", "back\\slash.txt"} <= set(skill.list_resources())

        os.mkfifo(root / "pipe")
        assert "pipe" not in skill.list_resources()
        with pytest.raises(ValueError, match="not a regular file"):
            skill.read_bytes("pipe")


@_REQUIRES_YAML
def test_internal_and_external_links(tmp_path: Path) -> None:
    root = _write_skill(tmp_path / "links", name="links")
    (root / "real").mkdir()
    (root / "real" / "data.txt").write_text("internal", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "x.txt").write_text("external", encoding="utf-8")

    _symlink(root / "alias.txt", root / "real" / "data.txt")
    _symlink(root / "dir-alias", root / "real", directory=True)
    _symlink(root / "loop", root, directory=True)
    _symlink(root / "external.txt", outside_dir / "x.txt")
    _symlink(root / "external-dir", outside_dir, directory=True)
    _symlink(root / "dangling.txt", root / "missing.txt")

    skill = DirectorySkill(root)
    # Internal file links are listed; directory links are never traversed;
    # external and dangling links are not resources of this Skill.
    assert skill.list_resources() == ["alias.txt", "real/data.txt"]
    assert skill.read_text("alias.txt") == "internal"
    assert skill.read_text("dir-alias/data.txt") == "internal"
    assert skill.read_text("loop/real/data.txt") == "internal"
    with pytest.raises(ValueError, match="outside the Skill"):
        skill.read_text("external.txt")
    with pytest.raises(ValueError, match="outside the Skill"):
        skill.read_text("external-dir/x.txt")
    with pytest.raises(FileNotFoundError):
        skill.read_text("dangling.txt")

    # A Skill directory reached through a link resolves to its real location.
    linked = tmp_path / "linked-skill"
    _symlink(linked, root, directory=True)
    linked_skill = DirectorySkill(linked)
    assert linked_skill.directory == root.resolve()
    assert linked_skill.list_resources() == ["alias.txt", "real/data.txt"]

    # SKILL.md linked outside the Skill is not followed.
    escaped = tmp_path / "escaped"
    escaped.mkdir()
    _write_skill(tmp_path / "real-doc", name="real-doc")
    _symlink(escaped / "SKILL.md", tmp_path / "real-doc" / "SKILL.md")
    with pytest.raises(ValueError, match="outside the Skill"):
        DirectorySkill(escaped)


@_REQUIRES_YAML
def test_resources_reject_root_replaced_with_external_link(tmp_path: Path) -> None:
    root = _write_skill(tmp_path / "skill", name="skill")
    outside = _write_skill(tmp_path / "outside", name="outside")
    (outside / "external.txt").write_text("external", encoding="utf-8")
    skill = DirectorySkill(root)
    root.rename(tmp_path / "previous")
    _symlink(root, outside, directory=True)

    with pytest.raises(ValueError, match="outside the Skill"):
        skill.read_bytes("external.txt")
    with pytest.raises(ValueError, match="outside the Skill"):
        skill.list_resources()


@_REQUIRES_YAML
@pytest.mark.parametrize(
    ("scalar", "cause"),
    [("!!bool maybe", KeyError), ('!!int ""', IndexError), ('!!float ""', IndexError)],
)
def test_invalid_explicit_yaml_tags_are_reported_by_discovery(
    tmp_path: Path, scalar: str, cause: type[Exception]
) -> None:
    bad = _write_skill(tmp_path / "a-invalid", name="bad", extra=f"value: {scalar}\n")
    _write_skill(
        tmp_path / "z-valid",
        name="good",
        extra='enabled: !!bool true\ncount: !!int "10"\nratio: !!float "1.5"\n',
    )
    source = str(bad.resolve() / "SKILL.md")

    with pytest.raises(ValueError, match="Invalid Skill YAML") as exc_info:
        DirectorySkill(bad)
    assert source in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, cause)
    with pytest.raises(ValueError, match="Invalid Skill YAML"):
        discover_skills([tmp_path])

    reported: list[tuple[Path, Exception]] = []
    skills = discover_skills(
        [tmp_path], on_error=lambda path, exc: reported.append((path, exc))
    )
    [(path, error)] = reported
    assert path == bad.resolve()
    assert isinstance(error, ValueError) and source in str(error)
    assert isinstance(error.__cause__, cause)
    [skill] = skills
    assert skill.name == "good"
    assert skill.metadata.extensions == {"enabled": True, "count": 10, "ratio": 1.5}


@_REQUIRES_YAML
def test_discovery_ordering_duplicates_and_errors(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write_skill(first / "b-skill", name="beta")
    _write_skill(first / "a-skill", name="alpha")
    (first / "not-a-skill").mkdir()
    (first / "notes.txt").write_text("ignored", encoding="utf-8")
    _write_skill(first / "a-skill" / "nested", name="nested-is-not-discovered")
    _write_skill(second / "c-skill", name="gamma")

    skills = discover_skills([first, str(second), first])
    assert [s.name for s in skills] == ["alpha", "beta", "gamma"]
    assert all(isinstance(s, DirectorySkill) for s in skills)
    assert discover_skills([]) == []
    with pytest.raises(TypeError):
        discover_skills(str(first))  # type: ignore[arg-type]

    # Same name from a different directory is a conflict.
    conflict = tmp_path / "conflict"
    _write_skill(conflict / "other", name="alpha")
    with pytest.raises(ValueError, match="Duplicate Skill name 'alpha'"):
        discover_skills([first, conflict])

    # Invalid candidates and missing roots raise by default.
    broken = tmp_path / "broken"
    _write_skill(broken / "ok", name="ok")
    (broken / "bad").mkdir()
    (broken / "bad" / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    with pytest.raises(ValueError, match="frontmatter"):
        discover_skills([broken])
    with pytest.raises(FileNotFoundError):
        discover_skills([tmp_path / "missing-root"])

    # With on_error, failures are reported and discovery continues.
    reported: list[tuple[Path, type[Exception]]] = []
    skills = discover_skills(
        [tmp_path / "missing-root", broken, first, conflict],
        on_error=lambda path, exc: reported.append((path, type(exc))),
    )
    assert [s.name for s in skills] == ["ok", "alpha", "beta"]
    assert [error for _, error in reported] == [
        FileNotFoundError,
        ValueError,
        ValueError,
    ]
    assert reported[0][0] == tmp_path / "missing-root"
    assert reported[1][0].resolve() == (broken / "bad").resolve()
    assert reported[2][0] == (conflict / "other").resolve()

    # Callback exceptions propagate.
    def fail(path: Path, exc: Exception) -> None:
        raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        discover_skills([broken], on_error=fail)


@_REQUIRES_YAML
def test_discovery_deduplicates_directories_reached_through_links(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    good = _write_skill(first / "good", name="good")
    bad = first / "bad"
    bad.mkdir()
    (bad / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    second = tmp_path / "second"
    second.mkdir()
    _symlink(second / "good-alias", good, directory=True)
    _symlink(second / "bad-alias", bad, directory=True)

    failures: list[Path] = []
    skills = discover_skills(
        [first, second], on_error=lambda path, exc: failures.append(path)
    )
    assert [skill.name for skill in skills] == ["good"]
    assert failures == [bad.resolve()]


def test_discovery_does_not_scan_default_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_skill(tmp_path / "skills" / "home-skill", name="home-skill")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert discover_skills([]) == []


@_REQUIRES_YAML
def test_missing_yaml_dependency_is_not_swallowed_by_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    _write_skill(tmp_path / "root" / "one", name="one")
    real_import = builtins.__import__

    def blocked(name: str, *args: object, **kwargs: object) -> object:
        if name == "yaml":
            raise ImportError("blocked")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(ImportError, match=r"autoagent-agent\[skills\]"):
        discover_skills([tmp_path / "root"], on_error=lambda path, exc: None)


class _MemorySkill:
    """Minimal non-directory Skill used to verify Protocol composition."""

    def __init__(self, name: str, description: str, location: str) -> None:
        self.metadata = SkillMetadata(name=name, description=description)
        self.location = location
        self._files = {"SKILL.md": b"body", "notes.md": b"notes"}

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def description(self) -> str:
        return self.metadata.description

    def read(self) -> str:
        return "body"

    def list_resources(self) -> list[str]:
        return ["notes.md"]

    def read_text(self, path: str) -> str:
        return self._files[path].decode()

    def read_bytes(self, path: str) -> bytes:
        return self._files[path]


def _instructions(skill: Skill) -> str:
    return (
        skill.read()
        + "\n"
        + "\n".join(skill.read_text(path) for path in skill.list_resources())
    )


@_REQUIRES_YAML
def test_catalog_rendering_and_protocol_composition(tmp_path: Path) -> None:
    assert render_skill_catalog([]) == ""
    assert render_skill_catalog(iter(())) == ""

    directory = DirectorySkill(
        _write_skill(tmp_path / "pdf", name="pdf-processing", body="Read PDFs.\n")
    )
    memory = _MemorySkill(
        "z<&>\"'", 'Uses <tags> & "quotes"', "https://example.test/s?a=1&b=2"
    )

    class _NoBodyReads(_MemorySkill):
        def read(self) -> str:
            raise AssertionError("catalog must not read bodies")

        def read_text(self, path: str) -> str:
            raise AssertionError("catalog must not read resources")

    catalog = render_skill_catalog(
        [memory, directory, _NoBodyReads("n", "d", "memory:n")]
    )
    assert catalog.startswith("<available_skills>\n  <skill>\n    <name>")
    parsed = ElementTree.fromstring(catalog)
    assert [
        (s.findtext("name"), s.findtext("description"), s.findtext("location"))
        for s in parsed.findall("skill")
    ] == [
        ("z<&>\"'", 'Uses <tags> & "quotes"', "https://example.test/s?a=1&b=2"),
        ("pdf-processing", "Demo skill.", directory.location),
        ("n", "d", "memory:n"),
    ]
    assert _instructions(memory) == "body\nnotes"
    assert _instructions(directory) == "Read PDFs.\n\n"


def test_catalog_preserves_xml_text_and_rejects_unrepresentable_characters() -> None:
    skill = _MemorySkill("n", "d\r\n", "memory:n")
    catalog = ElementTree.fromstring(render_skill_catalog([skill, skill]))
    assert [item.text for item in catalog.findall("./skill/description")] == [
        "d\r\n",
        "d\r\n",
    ]
    with pytest.raises(ValueError, match="XML cannot represent"):
        render_skill_catalog([_MemorySkill("n", "d", "memory:\x00")])
