"""DirectorySkill, explicit local discovery, and XML catalog rendering."""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Callable, Iterable
from pathlib import Path, PureWindowsPath
from xml.sax.saxutils import escape

from autoagent.agent.skills._parser import parse_skill_metadata, split_frontmatter
from autoagent.agent.skills.models import Skill, SkillMetadata

_DOCUMENT = "SKILL.md"
_INVALID_XML_TEXT = re.compile(
    r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)


def _resolve(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except RuntimeError as exc:
        # Python 3.12 reports symlink loops from Path.resolve as RuntimeError.
        raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path)) from exc


def _resource_file(root: Path, path: str) -> Path:
    """Resolve a Skill-relative resource to a regular file that stays inside ``root``."""
    relative = Path(path)
    if relative.anchor or PureWindowsPath(path).drive:
        raise ValueError(f"Skill resource path must be relative: {path!r}")
    resolved = _resolve(root / relative)
    if not resolved.is_relative_to(root):
        raise ValueError(f"Skill resource resolves outside the Skill: {path!r}")
    mode = resolved.stat().st_mode
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(resolved))
    if not stat.S_ISREG(mode):
        raise ValueError(f"Skill resource is not a regular file: {path!r}")
    return resolved


class DirectorySkill:
    """Local directory implementation of the Skill Protocol."""

    def __init__(self, directory: str | Path) -> None:
        root = _resolve(Path(directory))
        if not root.is_dir():
            raise NotADirectoryError(
                errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(root)
            )
        self._directory = root
        self._path = root / _DOCUMENT
        self._metadata = parse_skill_metadata(
            _resource_file(root, _DOCUMENT).read_bytes(), source=self._path
        )

    @property
    def directory(self) -> Path:
        """Resolved absolute Skill directory."""
        return self._directory

    @property
    def path(self) -> Path:
        """Absolute path of the main SKILL.md document."""
        return self._path

    @property
    def metadata(self) -> SkillMetadata:
        """Metadata parsed once at construction."""
        return self._metadata.model_copy(deep=True)

    @property
    def name(self) -> str:
        """Skill name from metadata."""
        return self._metadata.name

    @property
    def description(self) -> str:
        """Skill description from metadata."""
        return self._metadata.description

    @property
    def location(self) -> str:
        """String reference to the main SKILL.md document."""
        return str(self._path)

    def read(self) -> str:
        """Return the current Markdown body of SKILL.md without YAML frontmatter."""
        _, body = split_frontmatter(self.read_bytes(_DOCUMENT), source=self._path)
        return body

    def list_resources(self) -> list[str]:
        """Return sorted Skill-relative POSIX paths of resource files (excluding SKILL.md)."""
        if _resolve(self._directory) != self._directory:
            raise ValueError(
                f"Skill directory resolves outside the Skill: {self._directory}"
            )
        found: list[str] = []
        pending = [self._directory]
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    if path == self._path:
                        continue
                    if entry.is_symlink() or entry.is_junction():
                        # Only internal file links are resources. Never descend into links.
                        try:
                            target = _resolve(path)
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                        except OSError as exc:
                            if exc.errno != errno.ELOOP:
                                raise
                            continue
                        if (
                            not target.is_relative_to(self._directory)
                            or not target.is_file()
                        ):
                            continue
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                        continue
                    elif not entry.is_file(follow_symlinks=False):
                        continue
                    relative = path.relative_to(self._directory).as_posix()
                    # Disambiguate POSIX names that look like Windows drive paths.
                    if PureWindowsPath(relative).drive:
                        relative = f"./{relative}"
                    found.append(relative)
        return sorted(found)

    def read_bytes(self, path: str) -> bytes:
        """Read the raw bytes of a Skill-relative resource file."""
        return _resource_file(self._directory, path).read_bytes()

    def read_text(self, path: str) -> str:
        """Read a Skill-relative resource file as UTF-8 text (BOM accepted)."""
        return self.read_bytes(path).decode("utf-8-sig")


def discover_skills(
    roots: Iterable[str | Path],
    *,
    on_error: Callable[[Path, Exception], None] | None = None,
) -> list[DirectorySkill]:
    """Load DirectorySkills from the direct child directories of explicit roots."""
    if isinstance(roots, (str, Path)):
        raise TypeError("roots must be an iterable of directories, not a single path")

    def report(path: Path, exc: Exception) -> None:
        if on_error is None:
            raise exc
        on_error(path, exc)

    skills: list[DirectorySkill] = []
    seen_roots: set[Path] = set()
    seen_directories: set[Path] = set()
    names: dict[str, Path] = {}

    for configured in roots:
        root = Path(configured)
        try:
            resolved_root = _resolve(root)
            if resolved_root in seen_roots:
                continue
            with os.scandir(resolved_root) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError as exc:
            report(root, exc)
            continue
        seen_roots.add(resolved_root)

        for entry in entries:
            candidate = Path(entry.path)
            try:
                if not entry.is_dir():
                    continue
                try:
                    (candidate / _DOCUMENT).lstat()
                except FileNotFoundError:
                    continue
                resolved_candidate = _resolve(candidate)
                if resolved_candidate in seen_directories:
                    continue
                seen_directories.add(resolved_candidate)
                skill = DirectorySkill(resolved_candidate)
            except (OSError, ValueError) as exc:
                report(candidate, exc)
                continue
            if skill.name in names:
                report(
                    skill.directory,
                    ValueError(
                        f"Duplicate Skill name {skill.name!r}: {skill.directory} "
                        f"conflicts with {names[skill.name]}"
                    ),
                )
                continue
            names[skill.name] = skill.directory
            skills.append(skill)
    return skills


def _escape_xml(text: str) -> str:
    if _INVALID_XML_TEXT.search(text):
        raise ValueError(
            "Skill catalog text contains a character that XML cannot represent"
        )
    return escape(text, {"\r": "&#13;"})


def render_skill_catalog(skills: Iterable[Skill]) -> str:
    """Render an XML catalog from each Skill's name, description, and location."""
    blocks = [
        "  <skill>\n"
        f"    <name>{_escape_xml(skill.name)}</name>\n"
        f"    <description>{_escape_xml(skill.description)}</description>\n"
        f"    <location>{_escape_xml(skill.location)}</location>\n"
        "  </skill>"
        for skill in skills
    ]
    if not blocks:
        return ""
    return "<available_skills>\n" + "\n".join(blocks) + "\n</available_skills>"
