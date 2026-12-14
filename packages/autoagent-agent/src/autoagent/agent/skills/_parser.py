"""Lazy PyYAML frontmatter parsing for SKILL.md documents."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from pydantic import ValidationError

from autoagent.agent.skills.models import SkillMetadata

_INSTALL_HINT = (
    "Skill YAML frontmatter parsing requires the optional 'skills' extra; "
    "install 'autoagent-agent[skills]' (for example `uv sync --extra skills`)."
)
_STANDARD_FIELDS = frozenset(
    {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
)


def _is_delimiter(line: str) -> bool:
    return line.rstrip(" \t\r\n") == "---"


def split_frontmatter(data: bytes, *, source: Path) -> tuple[str, str]:
    """Decode UTF-8 (optional BOM) and split raw YAML frontmatter from the body."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{source}: SKILL.md must be valid UTF-8 text.") from exc
    lines = text.splitlines(keepends=True)
    if not lines or not _is_delimiter(lines[0]):
        raise ValueError(
            f"{source}: SKILL.md must start with YAML frontmatter delimited by '---'."
        )
    end = next((i for i in range(1, len(lines)) if _is_delimiter(lines[i])), None)
    if end is None:
        raise ValueError(
            f"{source}: SKILL.md frontmatter is missing its closing '---' delimiter."
        )
    return "".join(lines[1:end]), "".join(lines[end + 1 :])


def parse_skill_metadata(data: bytes, *, source: Path) -> SkillMetadata:
    """Parse SKILL.md frontmatter into SkillMetadata with a duplicate-key SafeLoader."""
    frontmatter, _ = split_frontmatter(data, source=source)
    try:
        import yaml
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc

    checked: set[yaml.MappingNode] = set()

    class _Loader(yaml.SafeLoader):
        def flatten_mapping(self, node: yaml.MappingNode) -> None:
            # Check each original mapping before PyYAML expands YAML merges.
            if node not in checked:
                checked.add(node)
                keys: set[str | None] = set()
                for key_node, _ in node.value:
                    if key_node.tag == "tag:yaml.org,2002:merge":
                        key = None
                    else:
                        if key_node.tag == "tag:yaml.org,2002:value":
                            key_node.tag = "tag:yaml.org,2002:str"
                        key = self.construct_object(key_node)
                        if not isinstance(key, str):
                            raise yaml.constructor.ConstructorError(
                                problem="Skill YAML mapping keys must be strings",
                                problem_mark=key_node.start_mark,
                            )
                    if key in keys:
                        label = "<<" if key is None else key
                        raise yaml.constructor.ConstructorError(
                            problem=f"Duplicate Skill YAML key {label!r}",
                            problem_mark=key_node.start_mark,
                        )
                    keys.add(key)
            super().flatten_mapping(node)

    def construct_timestamp(loader: _Loader, node: yaml.ScalarNode) -> date:
        # SafeLoader assumes explicitly tagged timestamps matched its resolver.
        if loader.timestamp_regexp.match(loader.construct_scalar(node)) is None:
            raise yaml.constructor.ConstructorError(
                problem="Invalid YAML timestamp", problem_mark=node.start_mark
            )
        return loader.construct_yaml_timestamp(node)

    _Loader.add_constructor("tag:yaml.org,2002:timestamp", construct_timestamp)
    try:
        raw = yaml.load(frontmatter, Loader=_Loader)  # SafeLoader subclass
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 2})" if mark is not None else ""
        raise ValueError(f"{source}: Invalid Skill YAML{where}: {exc}") from exc
    except (ValueError, OverflowError, RecursionError, KeyError, IndexError) as exc:
        # Malformed scalars with explicit tags can fail inside PyYAML constructors.
        raise ValueError(f"{source}: Invalid Skill YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(  # noqa: TRY004
            f"{source}: SKILL.md YAML frontmatter must be a mapping."
        )

    values = {k: v for k, v in raw.items() if k in _STANDARD_FIELDS}
    if "allowed-tools" in values:
        values["allowed_tools"] = values.pop("allowed-tools")
    values["extensions"] = {k: v for k, v in raw.items() if k not in _STANDARD_FIELDS}
    try:
        return SkillMetadata.model_validate(values, strict=True)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'metadata'}: {err['msg']}"
            for err in exc.errors(include_input=False, include_url=False)
        )
        raise ValueError(f"{source}: Invalid Skill metadata: {details}") from exc
